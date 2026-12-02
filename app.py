"""Web server per le giornate LBA e LNP A2 e l'esportazione Excel."""
import json
import os
import re
import threading
import time
import traceback
from uuid import uuid4
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from urllib.request import Request, urlopen

from a2_tabellini import date_iso, read_boxscore
from excel_export import make_xlsx, make_xlsx_range
from lba_tabellini import fetch_game
from euroleague_tabellini import games_for_round, game_from_schedule, schedule as euro_schedule, _round as euro_round
from eurocup_tabellini import games_for_round as eurocup_games_for_round, game_from_schedule as eurocup_game_from_schedule, schedule as eurocup_schedule, _round as eurocup_round

ROOT = Path(__file__).parent
HTML = (ROOT / 'index.html').read_bytes()
CALENDAR = json.loads((ROOT / 'calendar.json').read_text())
A2_CALENDAR = json.loads((ROOT / 'a2_calendar.json').read_text())
CACHE = {}
LOCK = threading.Lock()
# Un solo export cumulativo attivo alla volta evita troppe richieste ai feed.
EXPORT_EXECUTOR = ThreadPoolExecutor(max_workers=1)
EXPORT_JOBS = {}
EXPORT_LOCK = threading.Lock()
JOB_TTL_SECONDS = 30 * 60
LEAGUE_NAMES = {'lba': 'LBA', 'a2': 'LNP_A2', 'euro': 'EUROLEAGUE', 'eurocup': 'EUROCUP'}


def match_status(match):
    code = str(match.get('game_status', ''))
    return {'0': 'DA GIOCARE', '1': 'IN CORSO', '2': 'TERMINATA'}.get(code, 'STATO NON NOTO')


def fetch_match(game_id):
    url = f'https://www.legabasket.it/api/championships/get-championships-matches-by-id?id={game_id}'
    request = Request(url, headers={'User-Agent': 'Mozilla/5.0', 'Accept': 'application/json', 'Cache-Control': 'no-cache'})
    with urlopen(request, timeout=25) as response:
        return json.load(response)['match']


def score_data(match):
    status = match_status(match)
    if status not in ('IN CORSO', 'TERMINATA'):
        return '0 - 0', []
    score = f"{match.get('home_final_score', 0)} - {match.get('visitor_final_score', 0)}"
    periods = []
    current = int(match.get('quarter') or 0)
    if status == 'TERMINATA':
        current = 4
    for n in range(1, min(current, 4) + 1):
        periods.append({'name': f'{n}°Q', 'home': match.get(f'q{n}_hs', 0),
                        'away': match.get(f'q{n}_vs', 0)})
    if match.get('ot_hs') or match.get('ot_vs'):
        periods.append({'name': 'OT', 'home': match.get('ot_hs', 0), 'away': match.get('ot_vs', 0)})
    if status == 'IN CORSO' and periods:
        home = sum(int(p['home'] or 0) for p in periods)
        away = sum(int(p['away'] or 0) for p in periods)
        if home or away:
            score = f'{home} - {away}'
    return score, periods


def load_game(item):
    result = dict(item)
    try:
        match = fetch_match(item['id'])
        status = match_status(match)
        score, periods = score_data(match)
        players = []
        result.update(status=status, datetime=match.get('match_datetime') or '',
                      score=score, periods=periods, quarter=match.get('quarter') or '',
                      players=players, error='')
    except Exception as exc:
        result.update(status='DATI NON DISPONIBILI', datetime='', score='', periods=[], quarter='', players=[], error=str(exc))
    return result


def get_lba_day(day):
    with LOCK:
        cached = CACHE.get(('lba', day))
        if cached and time.monotonic() - cached[0] < (10 if any(g['status'] == 'IN CORSO' for g in cached[1]['games']) else 60):
            return cached[1]
    with ThreadPoolExecutor(max_workers=8) as pool:
        games = list(pool.map(load_game, CALENDAR[day]))
    result = {'day': int(day), 'games': games}
    with LOCK:
        CACHE[('lba', day)] = (time.monotonic(), result)
    return result


def get_lba_scores(day):
    def refresh(item):
        match = fetch_match(item['id'])
        score, periods = score_data(match)
        return {'id': item['id'], 'status': match_status(match), 'score': score,
                'periods': periods, 'quarter': match.get('quarter') or '',
                'datetime': match.get('match_datetime') or ''}
    with ThreadPoolExecutor(max_workers=8) as pool:
        return list(pool.map(refresh, CALENDAR[day]))


def a2_status(code):
    code = str(code or '').lower()
    if code == 'finished':
        return 'TERMINATA'
    if code == 'ready':
        return 'DA GIOCARE'
    if code in ('live', 'started', 'playing', 'in_progress', 'ongoing', 'running'):
        return 'IN CORSO'
    return 'STATO NON NOTO'


def a2_schedule(day):
    url = f'https://lnpstat.domino.it/getstatisticsfiles?task=schedule&year=x2627&league=ita2&round={day}'
    request = Request(url, headers={'User-Agent': 'Mozilla/5.0', 'Accept': 'application/json', 'Cache-Control': 'no-cache'})
    with urlopen(request, timeout=25) as response:
        rows = json.load(response)
    by_id = {r['gameid']: r for r in rows}
    expected = A2_CALENDAR[day]
    if len(rows) != len(expected) or set(by_id) != set(expected):
        raise ValueError('Il calendario A2 non corrisponde ai link forniti.')
    return [by_id[game_id] for game_id in expected]


def a2_game(row, day, with_players=True):
    status = a2_status(row.get('game_status'))
    game = {'id': row['gameid'], 'home': row.get('teamname_home') or 'Casa',
            'away': row.get('teamname_away') or 'Ospite', 'status': status,
            'datetime': date_iso(row.get('date'), row.get('time')),
            'score': '0 - 0' if status == 'DA GIOCARE' else '', 'periods': [], 'quarter': '', 'players': [], 'error': ''}
    if status in ('IN CORSO', 'TERMINATA'):
        if row.get('score_home') is not None and row.get('score_away') is not None:
            game['score'] = f"{row['score_home']} - {row['score_away']}"
        if with_players or status == 'IN CORSO':
            try:
                box = read_boxscore(game['id'], game['home'], game['away'], int(day), game['datetime'], allow_empty=status == 'IN CORSO')
                game['periods'] = box['periods']
                game['quarter'] = len(box['periods'])
                game['players'] = box['players'] if with_players else []
                if not game['score']:
                    game['score'] = box['score']
            except Exception as exc:
                if with_players:
                    game['error'] = str(exc)
    return game


def get_a2_day(day):
    with LOCK:
        cached = CACHE.get(('a2', day))
        if cached and time.monotonic() - cached[0] < (10 if any(g['status'] == 'IN CORSO' for g in cached[1]['games']) else 60):
            return cached[1]
    rows = a2_schedule(day)
    with ThreadPoolExecutor(max_workers=10) as pool:
        games = list(pool.map(lambda row: a2_game(row, day, with_players=False), rows))
    result = {'day': int(day), 'games': games}
    with LOCK:
        CACHE[('a2', day)] = (time.monotonic(), result)
    return result


def get_a2_scores(day):
    rows = a2_schedule(day)
    with ThreadPoolExecutor(max_workers=4) as pool:
        games = list(pool.map(lambda row: a2_game(row, day, with_players=False), rows))
    return [{key: g[key] for key in ('id', 'status', 'score', 'periods', 'quarter', 'datetime')}
            for g in games]


def get_euro_day(day):
    with LOCK:
        cached = CACHE.get(('euro', day))
        if cached and time.monotonic() - cached[0] < 60:
            return cached[1]
    schedule_rows = games_for_round(day)
    # Intenzionalmente sequenziale: il feed EuroLeague applica rate limiting.
    games = [game_from_schedule(row, day, with_players=False) for row in schedule_rows]
    result = {'day': int(day), 'games': games}
    with LOCK:
        CACHE[('euro', day)] = (time.monotonic(), result)
    return result


def get_euro_scores(day):
    return [{key: g[key] for key in ('id','status','score','periods','quarter','datetime')}
            for g in [game_from_schedule(row, day, with_players=False) for row in games_for_round(day)]]


def get_eurocup_day(day):
    with LOCK:
        cached = CACHE.get(('eurocup', day))
        if cached and time.monotonic() - cached[0] < 60:
            return cached[1]
    schedule_rows = eurocup_games_for_round(day)
    games = [eurocup_game_from_schedule(row, day, with_players=False) for row in schedule_rows]
    result = {'day': int(day), 'games': games}
    with LOCK:
        CACHE[('eurocup', day)] = (time.monotonic(), result)
    return result


def get_eurocup_scores(day):
    return [{key: g[key] for key in ('id','status','score','periods','quarter','datetime')}
            for g in [eurocup_game_from_schedule(row, day, with_players=False) for row in eurocup_games_for_round(day)]]


def get_single_game(league, day, game_id):
    """Load one boxscore lazily after the user opens a played/live game."""
    if league == 'lba':
        item = next((x for x in CALENDAR[day] if str(x['id']) == str(game_id)), None)
        if not item: raise ValueError('Partita non trovata.')
        result = load_game(item)
        if result['status'] in ('IN CORSO', 'TERMINATA'):
            result['players'] = fetch_game(str(item['id']))['players']
        return result
    if league == 'a2':
        row = next((x for x in a2_schedule(day) if str(x['gameid']) == str(game_id)), None)
        if not row: raise ValueError('Partita non trovata.')
        return a2_game(row, day, with_players=True)
    if league == 'euro':
        row = next((x for x in games_for_round(day) if str(x.get('gameCode','')) == str(game_id)), None)
        if not row: raise ValueError('Partita non trovata.')
        return game_from_schedule(row, day, with_players=True)
    if league == 'eurocup':
        row = next((x for x in eurocup_games_for_round(day) if str(x.get('gameCode','')) == str(game_id)), None)
        if not row: raise ValueError('Partita non trovata.')
        return eurocup_game_from_schedule(row, day, with_players=True)
    raise ValueError('Campionato non valido.')



def valid_day(league, day):
    if league not in LEAGUE_NAMES or not re.fullmatch(r'\d{1,2}', str(day)):
        return False
    number = int(day)
    if league == 'lba':
        return str(number) in CALENDAR
    if league == 'a2':
        return str(number) in A2_CALENDAR
    return 1 <= number <= (38 if league == 'euro' else 18)


def export_is_played(game):
    return (game['status'] in ('IN CORSO', 'TERMINATA') and
            str(game.get('score', '0 - 0')).replace(' ', '') != '0-0')


def export_day_games(league, day, schedule_rows=None):
    """Recupera le partite e i tabellini UNA VOLTA per turno.

    Nei feed EuroLeague/EuroCup il calendario e' condiviso tra tutti i turni,
    senza richieste ripetute per singola partita; i boxscore Euro restano
    sequenziali per rispettare la limitazione del feed.
    """
    day_str = str(day)
    if league == 'lba':
        overview = get_lba_day(day_str)['games']

        def load(game):
            result = dict(game)  # Non alterare la cache della vista giornata.
            if export_is_played(result):
                result['players'] = fetch_game(str(result['id']))['players']
            return result

        with ThreadPoolExecutor(max_workers=4) as pool:
            games = list(pool.map(load, overview))
    elif league == 'a2':
        rows = a2_schedule(day_str)
        with ThreadPoolExecutor(max_workers=4) as pool:
            games = list(pool.map(lambda row: a2_game(row, day_str, with_players=True), rows))
    elif league in ('euro', 'eurocup'):
        extractor = euro_round if league == 'euro' else eurocup_round
        reader = game_from_schedule if league == 'euro' else eurocup_game_from_schedule
        rows = [row for row in schedule_rows if extractor(row) == day]
        rows.sort(key=lambda row: int(row.get('gameCode') or 0))
        if not rows:
            raise ValueError(f'Nessuna partita trovata per la giornata {day}.')
        games = []
        for row in rows:
            # Il feed puo' avere 0-0 anche quando segnala LIVE.
            preview = reader(row, day_str, with_players=False)
            games.append(reader(row, day_str, with_players=True) if export_is_played(preview) else preview)
    else:
        raise ValueError('Campionato non valido.')

    for game in games:
        if game.get('error') or game['status'] in ('DATI NON DISPONIBILI', 'STATO NON NOTO'):
            raise RuntimeError(f'Giornata {day}, partita {game["id"]}: '
                               f'{game.get("error") or "stato non disponibile"}')
        if export_is_played(game) and game['status'] == 'TERMINATA' and not game.get('players'):
            raise RuntimeError(f'Giornata {day}, partita {game["id"]}: tabellino vuoto o non disponibile.')
    return games


def cleanup_export_jobs():
    now = time.monotonic()
    with EXPORT_LOCK:
        for job_id, job in list(EXPORT_JOBS.items()):
            if job['state'] in ('done', 'error') and now - job['finished_at'] > JOB_TTL_SECONDS:
                del EXPORT_JOBS[job_id]


def run_export_range(job_id):
    with EXPORT_LOCK:
        job = EXPORT_JOBS[job_id]
        league, last_day = job['league'], job['last_day']
        job.update(state='working', current_day=1)
    try:
        # EuroLeague / EuroCup: una sola lettura del calendario per l'intero range.
        schedule_rows = (euro_schedule() if league == 'euro' else
                         eurocup_schedule() if league == 'eurocup' else None)
        all_days = []
        for day in range(1, last_day + 1):
            with EXPORT_LOCK:
                job['current_day'] = day
            games = export_day_games(league, day, schedule_rows)
            all_days.append((day, games))
            with EXPORT_LOCK:
                job['completed_days'] = day
                job['total_games'] += len(games)
                job['total_players'] += sum(len(g.get('players', [])) for g in games)
        data = make_xlsx_range(all_days)
        with EXPORT_LOCK:
            job.update(state='done', content=data, finished_at=time.monotonic())
    except Exception as exc:
        traceback.print_exc()
        with EXPORT_LOCK:
            job.update(state='error', error=str(exc), finished_at=time.monotonic())


def start_export_range(league, last_day):
    cleanup_export_jobs()
    with EXPORT_LOCK:
        pending = sum(job['state'] in ('queued', 'working') for job in EXPORT_JOBS.values())
        if pending >= 5:
            raise RuntimeError('Troppi export in corso. Riprova tra poco.')
        job_id = uuid4().hex
        EXPORT_JOBS[job_id] = {
            'id': job_id, 'state': 'queued', 'league': league, 'last_day': last_day,
            'current_day': 0, 'completed_days': 0, 'total_games': 0,
            'total_players': 0, 'error': '', 'content': None, 'finished_at': None,
        }
    EXPORT_EXECUTOR.submit(run_export_range, job_id)
    return job_id


class Handler(BaseHTTPRequestHandler):
    def respond(self, status, body, content_type, attachment=None):
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Cache-Control', 'no-store')
        # Fantabasket-PCF: lettura dei tabellini pubblici dal dominio Firebase.
        origin = self.headers.get('Origin', '')
        if origin in ('https://fantabasket-pcf.web.app', 'https://fantabasket-pcf.firebaseapp.com'):
            self.send_header('Access-Control-Allow-Origin', origin)
            self.send_header('Vary', 'Origin')

        self.send_header('X-Content-Type-Options', 'nosniff')
        if attachment:
            self.send_header('Content-Disposition', f'attachment; filename="{attachment}"')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def json_response(self, status, data):
        self.respond(status, json.dumps(data, ensure_ascii=False).encode(), 'application/json; charset=utf-8')

    def do_GET(self):
        url = urlsplit(self.path)
        if url.path in ('/', '/index.html'):
            return self.respond(200, HTML, 'text/html; charset=utf-8')
        if url.path == '/health':
            return self.json_response(200, {'ok': True})
        if url.path == '/api/calendar':
            return self.json_response(200, CALENDAR)
        if url.path in ('/api/excel-range/start', '/api/excel-range/status', '/api/excel-range/file'):
            params = parse_qs(url.query)
            if url.path == '/api/excel-range/start':
                day = params.get('day', [''])[0]
                league = params.get('league', [''])[0]
                if not valid_day(league, day):
                    return self.json_response(400, {'error': 'Campionato o giornata non validi.'})
                try:
                    job_id = start_export_range(league, int(day))
                except Exception as exc:
                    return self.json_response(429, {'error': str(exc)})
                return self.json_response(202, {'id': job_id, 'state': 'queued'})
            job_id = params.get('id', [''])[0]
            if not re.fullmatch(r'[0-9a-f]{32}', job_id):
                return self.json_response(400, {'error': 'Identificativo export non valido.'})
            cleanup_export_jobs()
            with EXPORT_LOCK:
                job = EXPORT_JOBS.get(job_id)
                if not job:
                    return self.json_response(404, {'error': 'Export non trovato o scaduto. Riavvia lo scarico.'})
                state = job['state']
                if url.path.endswith('/status'):
                    fields = ('state', 'league', 'last_day', 'current_day', 'completed_days',
                              'total_games', 'total_players', 'error')
                    snapshot = {key: job[key] for key in fields}
                elif state == 'done':
                    content = job['content']
                    name = f'{LEAGUE_NAMES[job["league"]]}_2026-27_giornate_01-{job["last_day"]:02d}.xlsx'
                else:
                    error = job['error'] if state == 'error' else 'Excel ancora in preparazione.'
            if url.path.endswith('/status'):
                return self.json_response(200, snapshot)
            if state != 'done':
                return self.json_response(409, {'error': error})
            return self.respond(200, content,
                                'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet', name)
        if url.path == '/api/game':
            params = parse_qs(url.query)
            day = params.get('day', [''])[0]; league = params.get('league', [''])[0]; game_id = params.get('id', [''])[0]
            if league not in ('lba','a2','euro','eurocup') or not re.fullmatch(r'\d{1,2}', day) or not game_id:
                return self.json_response(400, {'error':'Parametri partita non validi.'})
            try:
                return self.json_response(200, get_single_game(league, day, game_id))
            except Exception as exc:
                return self.json_response(502, {'error':str(exc)})
        if url.path in ('/api/day', '/api/excel', '/api/scores'):
            params = parse_qs(url.query)
            day = params.get('day', [''])[0]
            league = params.get('league', ['lba'])[0]
            if not valid_day(league, day):
                return self.json_response(400, {'error': 'Giornata non valida.'})
            if url.path == '/api/scores':
                try:
                    score_fun = {'lba': get_lba_scores, 'a2': get_a2_scores, 'euro': get_euro_scores, 'eurocup': get_eurocup_scores}[league]
                    return self.json_response(200, {'games': score_fun(day)})
                except Exception as exc:
                    return self.json_response(502, {'error': str(exc)})
            try:
                day_fun = {'lba': get_lba_day, 'a2': get_a2_day, 'euro': get_euro_day, 'eurocup': get_eurocup_day}[league]
                result = day_fun(day)
            except Exception as exc:
                return self.json_response(502, {'error': str(exc)})
            if url.path == '/api/day':
                return self.json_response(200, result)
            # Excel remains a full export: load boxscores only at export time.
            full_games = []
            for g in result['games']:
                if g['status'] in ('IN CORSO', 'TERMINATA') and g.get('score','0 - 0').replace(' ','') != '0-0':
                    full_games.append(get_single_game(league, day, g['id']))
                else:
                    full_games.append(g)
            if any(g['error'] for g in full_games):
                return self.json_response(502, {'error': 'Alcune partite non sono state lette: riprova prima di esportare.'})
            content = make_xlsx(int(day), full_games)
            name = {'lba':'LBA','a2':'LNP_A2','euro':'EUROLEAGUE','eurocup':'EUROCUP'}[league]
            return self.respond(200, content, 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet', f'{name}_2026-27_giornata_{int(day):02d}.xlsx')
        self.json_response(404, {'error': 'Pagina non trovata.'})


if __name__ == '__main__':
    port = int(os.environ.get('PORT', '10000'))
    print(f'Server LBA / LNP A2 / EuroLeague / EuroCup in ascolto sulla porta {port}', flush=True)
    ThreadingHTTPServer(('0.0.0.0', port), Handler).serve_forever()
