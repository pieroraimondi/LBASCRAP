# LBASCRAP — solo risultati e tabellini 2026/27

Versione alleggerita derivata da `LBASCRAP_EUROCUP_TEST_V4_STATUS.zip`.

Include esclusivamente consultazione e scarico dei risultati/tabellini per:

- LBA Serie A
- LNP Serie A2
- EuroLeague 2026/27
- EuroCup 2026/27

Sono stati rimossi completamente il motore Fantabasket, PCF/FBL, roster, alias, formazioni e relativi test/API.

La pagina permette di scegliere campionato e giornata, visualizzare stato/data/ora/punteggio/tabellino e scaricare il file Excel. Restano invariate le logiche di scraping della V4, compresa la gestione stato EuroLeague/EuroCup e la normalizzazione dei minuti.

Per una prova locale: `python app.py`, poi apri `http://localhost:10000`.

## V5
- Parser LNP A2 reso tollerante alle righe aggregate/footer aggiuntive introdotte nei tabellini: associa ai giocatori le rispettive righe statistiche e ignora i riepiloghi successivi.
- Nessuna modifica ai parser LBA, EuroLeague ed EuroCup o alla logica di stato/esportazione.

## V7 - elenco risultati + tabellini a richiesta
- La giornata mostra subito tutte le partite con data/ora, stato e punteggio.
- Le gare non ancora giocate mostrano `0 - 0`.
- Il tabellino non viene scaricato all'apertura della giornata: cliccando su un punteggio diverso da `0 - 0` viene caricato e aperto; un secondo clic lo richiude.
- EuroLeague/EuroCup: `played` determina la gara conclusa; gli stati live espliciti determinano `IN CORSO`; la presenza del punteggio non viene usata per dichiarare una gara conclusa.
- L'export Excel continua a caricare i boxscore completi al momento dell'esportazione.
- Conservata la conversione minuti V6: ogni frazione positiva di minuto viene arrotondata per eccesso (es. 00:47 -> 1).


## V8 — export cumulativo Excel (novità)
- A fianco di **Scarica Excel** compare il pulsante **Excel cumulativo (1ª → scelta)**.
- Dopo aver selezionato campionato e giornata N, un clic genera un unico `.xlsx` con tutte le giornate **1, 2, …, N** dello stesso campionato. Non serve prima premere «Mostra partite».
- Il foglio **Statistiche** ha una colonna iniziale **GIORNATA**, numerica, ripetuta per ogni riga giocatore. Il foglio **Partite** riporta **GIORNATA** per ogni incontro. Il valore proviene dalla giornata richiesta, non dal testo del sito sorgente.
- Si conservano tutte le colonne statistiche, i filtri e i due fogli della versione precedente; l'export di una singola giornata rimane disponibile e invariato.
- Le partite non ancora disputate figurano nel foglio *Partite*, ma non creano righe di statistiche inesistenti.
- L'elaborazione cumulativa prosegue sul server; la pagina mostra le giornate completate e fa partire automaticamente il download al termine. Gli export sono elaborati uno per volta per non sovraccaricare i siti sorgenti.
- Per evitare file incompleti o ingannevoli, in caso di errore su un tabellino di una partita terminata la generazione si interrompe e visualizza la giornata e la partita coinvolta. In quel caso si può riprovare.
- Nome file per esempio: `EUROCUP_2026-27_giornate_01-03.xlsx`.
- L'esportazione usa una memoria temporanea del server: un suo riavvio durante l'operazione obbliga a ripeterla. Il file pronto resta scaricabile per 30 minuti.
- Corretto inoltre il `buildCommand` in `render.yaml`, che nella V7 citava `fantasy.py` non presente nel pacchetto senza calcolo.
