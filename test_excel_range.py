"""Test locali per l'export cumulativo V8; non contattano i siti esterni."""
import io
import json
import threading
import time
import unittest
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from http.server import ThreadingHTTPServer
from unittest.mock import patch
from zipfile import ZipFile

import app
from excel_export import make_xlsx, make_xlsx_range

NS = {'x': 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'}


def sample_game(day, player=True):
    return {
        'id': f'{day}001', 'home': 'Squadra A', 'away': 'Squadra B',
        'status': 'TERMINATA' if player else 'DA GIOCARE',
        'datetime': '2026-10-10T17:00:00+02:00',
        'score': '85 - 73' if player else '0 - 0',
        'periods': [], 'error': '',
        'players': [dict(GameID=f'{day}001', Giornata='TESTO DAL FEED',
                         Data='2026-10-10T17:00:00+02:00', Squadra='Squadra A',
                         Avversaria='Squadra B', Giocatore='Giocatore Test',
                         Valutazione=26, Minuti=29)] if player else []
    }


def table_data(content, sheet):
    with ZipFile(io.BytesIO(content)) as z:
        root = ET.fromstring(z.read(f'xl/worksheets/sheet{sheet}.xml'))
        out = []
        for row in root.findall('./x:sheetData/x:row', NS):
            values = []
            for cell in row.findall('./x:c', NS):
                node = cell.find('x:v', NS)
                if node is not None:
                    values.append(float(node.text) if '.' in node.text else int(node.text))
                else:
                    values.append(''.join(cell.itertext()))
            out.append(values)
        return out


class ExcelRangeTests(unittest.TestCase):
    def test_range_headers_rounds_and_two_sheets(self):
        binary = make_xlsx_range([(1, [sample_game(1)]),
                                  (2, [sample_game(2)]),
                                  (3, [sample_game(3, player=False)])])
        stats = table_data(binary, 1)
        matches = table_data(binary, 2)
        self.assertEqual(stats[0][0], 'GIORNATA')
        self.assertEqual(stats[1][0], 1)
        self.assertEqual(stats[2][0], 2)
        self.assertNotIn('Giornata', stats[0])
        self.assertEqual(stats[0].count('GIORNATA'), 1)
        self.assertIn('Valutazione', stats[0])
        self.assertIn('Minuti', stats[0])
        self.assertEqual(matches[0][0], 'GIORNATA')
        self.assertEqual([r[0] for r in matches[1:]], [1, 2, 3])
        self.assertEqual(len(stats), 3)  # Nessun giocatore per la giornata da giocare.

    def test_single_day_excel_unchanged(self):
        stats = table_data(make_xlsx(1, [sample_game(1)]), 1)
        self.assertEqual(stats[0][:4], ['Stato', 'Data e ora', 'GameID', 'Giornata'])
        self.assertEqual(stats[1][3], 'TESTO DAL FEED')

    def test_lba_loads_only_finished_boxscores_without_mutating_cached_games(self):
        first, second = sample_game(1), sample_game(2, player=False)
        first['players'] = []
        with patch.object(app, 'get_lba_day', return_value={'games': [first, second]}), \
             patch.object(app, 'fetch_game', return_value={'players': sample_game(1)['players']}) as fetch:
            out = app.export_day_games('lba', 1)
        self.assertEqual(len(out[0]['players']), 1)
        self.assertEqual(len(first['players']), 0)
        fetch.assert_called_once()

    def test_range_error_is_explicit(self):
        g = sample_game(1)
        g['players'] = []
        with patch.object(app, 'get_lba_day', return_value={'games': [g]}), \
             patch.object(app, 'fetch_game', return_value={'players': []}):
            with self.assertRaisesRegex(RuntimeError, 'Giornata 1, partita 1001'):
                app.export_day_games('lba', 1)

    def test_a2_calls_each_parser_once(self):
        rows = [{'gameid': '2001'}, {'gameid': '2002'}]
        with patch.object(app, 'a2_schedule', return_value=rows) as schedule, \
             patch.object(app, 'a2_game', side_effect=lambda row, day, with_players: sample_game(int(row['gameid'][-1]))) as box:
            games = app.export_day_games('a2', 3)
        self.assertEqual(len(games), 2)
        schedule.assert_called_once_with('3')
        self.assertEqual(box.call_count, 2)
        self.assertTrue(all(call.kwargs['with_players'] for call in box.call_args_list))

    def test_euroleague_and_eurocup_reuse_supplied_schedule(self):
        rows = [{'round': 1, 'gameCode': '123'}, {'round': 2, 'gameCode': '124'}]
        for league, func_name in [('euro', 'game_from_schedule'), ('eurocup', 'eurocup_game_from_schedule')]:
            def reader(game, day, with_players):
                row = sample_game(int(day))
                if not with_players:
                    row['players'] = []
                return row
            with self.subTest(league=league), patch.object(app, func_name, side_effect=reader) as parser:
                games = app.export_day_games(league, 1, rows)
                self.assertEqual(len(games), 1)
                self.assertEqual(len(games[0]['players']), 1)
                self.assertEqual(parser.call_count, 2)  # Anteprima + boxscore

    def test_job_and_http_download(self):
        with patch.object(app, 'export_day_games', side_effect=lambda league, day, rows: [sample_game(day)]):
            server = ThreadingHTTPServer(('127.0.0.1', 0), app.Handler)
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                root = f'http://127.0.0.1:{port}'
                with urllib.request.urlopen(root + '/api/excel-range/start?league=lba&day=3') as r:
                    self.assertEqual(r.status, 202)
                    job_id = json.load(r)['id']
                for _ in range(60):
                    with urllib.request.urlopen(root + f'/api/excel-range/status?id={job_id}') as r:
                        state = json.load(r)
                    if state['state'] in ('done', 'error'):
                        break
                    time.sleep(.05)
                self.assertEqual(state['state'], 'done', state['error'])
                self.assertEqual(state['completed_days'], 3)
                self.assertEqual(state['total_players'], 3)
                with urllib.request.urlopen(root + f'/api/excel-range/file?id={job_id}') as r:
                    self.assertIn('giornate_01-03.xlsx', r.headers['Content-Disposition'])
                    stats = table_data(r.read(), 1)
                self.assertEqual([row[0] for row in stats[1:]], [1, 2, 3])
                with self.assertRaises(urllib.error.HTTPError) as exc:
                    urllib.request.urlopen(root + '/api/excel-range/start?league=lba&day=99')
                self.assertEqual(exc.exception.code, 400)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)


if __name__ == '__main__':
    unittest.main()
