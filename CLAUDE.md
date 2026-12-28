# Regler för Claude i detta repo
- Projektet körs i Claude Code i molnet via schemalagda uppgifter, inte på en egen dator. Ingen process får förväntas leva mellan körningar.
- All konfiguration finns i config/config.toml. Hemligheter läses ALLTID från miljövariabler (FRED_API_KEY, SEC_CONTACT_EMAIL, NTFY_TOPIC, ev. EMAIL_*). Skriv aldrig nycklar, lösenord eller e-postadresser i filer som committas.
- Ändra inte strategireglerna i strategy/liquidity.py, s1_intraday.py, s2_swing.py, s3_fundamental.py utan att jag uttryckligen ber om det. Reglerna: svep med veke där kroppen inte stänger bortom nivån, SMT-divergens mot korrelerat par, entry på IFVG. Ingen framtidsläcka får införas.
- Efter varje kodändring: kör `python -m pytest -q`. Alla tester måste vara gröna innan du committar.
- Systemet ger beslutsunderlag, inte finansiell rådgivning, och lägger aldrig order.
- Tillstånd (databasen) sparas mellan körningar på grenen `data-state`, aldrig på main.
- Svara mig på svenska.

# Snabbstart för Claude Code i molnet
Allt är redan byggt och testat. Bygg inte om något – kör kommandona nedan.

## Vanliga uppgifter
| Uppgift | Kommando |
|---|---|
| Installera | `pip install -r requirements.txt` |
| Testa (ska ge 235 gröna) | `python -m pytest -q` |
| Prova utan nätverk (använder data/demo.db) | `python main.py --demo run` |
| Kontrollera alla API:er | `python main.py kontroll` |
| **En schemalagd körning** | `python main.py cloud-run` |
| Veckorapport direkt | `python main.py veckorapport --skicka` |
| Dagsrapport direkt | `python main.py dagsrapport --skicka` |
| Morgonanalys direkt | `python main.py morgonrapport --skicka` |
| Terminalen som fil | `python main.py export-terminal` |
| Nya outlooks i inkorgen | `python main.py outlook-status` |
| Importera vyer ur en outlook | `python main.py outlook-import outlooks/vyer/<fil>.json` |

## Vad `cloud-run` gör
1. Hämtar databasen från grenen `data-state` (`state/agents.db.gz.*`). Finns den inte laddas all historik ner (15–30 min första gången).
2. Kör agenterna 02 → 03 → 05 → 01 → 04 → 00. Varje datajobb har eget intervall i `config/config.toml` ([data.refresh_minutes]).
3. Kör agent 06 (veckorapport) om det är söndag efter 10:00 och den inte redan skickats.
   Skriver morgonanalysen (`reports/morgon_ÅÅÅÅ-MM-DD.html`: gårdagens handel för NQ/ES/Mag7, natten, makro och nyheter sedan i går morse – måndag sedan fredag – och vad vi kan förvänta i dag) vid första körningen efter 09:00 på vardagar (normalt 09:07) och skickar notis.
   Skriver dagsrapporten (`reports/dagsrapport_ÅÅÅÅ-MM-DD.html`) och skickar notis om det är vardag efter 22:00 och den inte redan skickats i dag; annars uppdateras bara dagsanalysen i terminalen.
   Dags- och veckorapporten skriver också `reports/analys_<dag|vecka>_ÅÅÅÅ-MM-DD.html` (omfattande analys) och `reports/sammanfattning_ÅÅÅÅ-MM-DD.html` (vecka/månad/kvartal); notisen bär sammanfattningens nyckelpunkter och länkar till båda.
4. Bygger terminalen som en fristående fil och skickar notiser via ntfy.
5. Sparar databas + `index.html` + `reports/` som EN commit på `data-state` (force-push). Pusha aldrig data till main.
Avslutas med en SAMMANFATTNING (inkl. "datafel": Yahoo-spärr, reservkällor, misslyckade symboler). Exitkod 1 = någon agent eller sparningen fallerade; läs då `logs/agents.log`.
`cloud-run` vägrar köra (exitkod 1) med `--demo` eller om databasen innehåller rader med källan DEMO.

## Rapporterna och prognos mot utfall
- Morgonanalysen och dagsrapporten börjar med "Kort sagt", sedan fokus: NQ, ES, guld (GC), silver (SI) och Mag7, därefter övrigt och sist "Vill du läsa mer?" med länkar (omfattande analys, sammanfattning, terminalen).
- `analysis/forecast_check.py`: morgonanalysen sparar dagens köp-/säljläge (kv `prognos:dag:<datum>`), söndagens rapport veckans (`prognos:vecka:<datum>`). Utfallet räknas mot stängningen och jämförs alltid med "alltid köp". Neutralt räknas inte som träff. Prisdelen spelas upp bakåt i tiden en gång i veckan (`prognos:historik`).
- Läget är en sammanvägning, inte en strategi. Ändra inte vikterna för att få bättre träffsäkerhet utan att användaren ber om det.

## Tillsyn av agenterna (agent 00)
- cloud-run kör varje agent med tidsgräns (`[ops.timeout_seconds]`) – en agent som hänger sig eller loopar stoppas och markeras FEL. Vid annat fel görs ett nytt försök.
- Agent 00 kontrollerar sedan (core/supervision.py) att varje agent kört och lyckats, normal körtid, inga meddelandeflöden (loop), rimlig data (t.ex. högst 12 FOMC-datum per år, inga framtida kurser), att signalerna har stopp/mål på rätt sida utan framtidsdata, och att riskmanagern granskat varje förslag. Samma fel tre körningar i rad eskaleras.
- Resultatet står under "tillsyn" i SAMMANFATTNINGEN och i rapporten, och skickas som notis (en gång per dygn och fynd). Status FEL ger exitkod 1.
- Aktualitet: under handelstid får 5m-data vara högst 45 min gammal (FEL över 3 h), nyheter högst 6 h dagtid vardagar (FEL över 36 h), och publicerad KPI/NFP ska finnas i databasen inom 2 dygn. Terminalen räknar själv ut om datan är fördröjd när sidan visas, och rapporterna börjar med "Datans aktualitet".

## Kodlås (SAUDADE_KOD)
- Är miljövariabeln `SAUDADE_KOD` satt krypterar `save_state` (core/lock.py) terminalen (`index.html`), alla `reports/*.html` och databasen (`state/agents.db.enc.*`) på data-state. Saltet står i `state/lock.json`. Sidan frågar efter koden och dekrypterar i webbläsaren.
- Behörighetsnivåer: `SAUDADE_KOD` = allt (nivå 3, krävs för låset), `SAUDADE_KOD_RAPPORTER` = Översikt + veckovisa rapporter (`analys_vecka_*` och söndagens `sammanfattning_*`), `SAUDADE_KOD_OVERSIKT` = bara Översikt. Varje nivå får en egen version av terminalen med bara sin data (`terminal/export.py` `subset`, filerna `site/index.niva1/2.html`), krypterad för just den nivån. Ge aldrig en lägre nivå mer data för att "fixa" något – ändra i så fall `subset`.
- Koderna ska vara olika; en kod som är lika med en högre nivås hoppas över.
- Skriv aldrig koden i en fil, en commit eller en logg.
- `driftstatus.json` på data-state är MED FLIT okrypterad (core/health.py): körningens tid, agenternas status, tillsynens fynd, datafel och datatäckning – så att driften kan kontrolleras utan koderna (`git show origin/data-state:driftstatus.json`). Lägg aldrig in kurser, nivåer, signalriktningar, förslag, rapporttext eller outlooks där. Adressers frågedelar, nyckel=värde och tal maskas.
- Kan databasen inte låsas upp (koden saknas eller är fel) stoppar cloud-run med exitkod 1. Börja ALDRIG om med en tom databas i det läget – det skulle skriva över historiken. Vid kodbyte: lägg den gamla koden i `SAUDADE_KOD_GAMMAL` under en körning.

## Ekonomisk kalender (ForexFactory)
- Agent 02 hämtar ForexFactorys veckoflöde (`data_sources/forexfactory.py`, `nfs.faireconomy.media`) högst en gång i timmen och sparar bara USD-händelser (tabellen `ff_calendar`). 429/403 → paus 2 h (`ff:spärrad_till`); kringgå aldrig pausen.
- Terminalens kalender visar bara USA: KPI/NFP/FOMC (utfall från FRED, prognos från ForexFactory), övriga USD-händelser från ForexFactory och Mag7-rapporter. Rapporterna listar ForexFactorys HIGH-händelser under "Schemalagda händelser".
- Flödet har inga utfall och inga nyheter. Nyheterna kommer som tidigare bara för Mag7, NQ/ES och marknadsflödet.

## Rapporthistorik för Mag7
- Historiska rapporttider (med klockslag) hämtas från SEC EDGAR: 8-K med punkt 2.02 (`market.fetch_earnings_history_sec`, `data.sec.gov`). yfinance `get_earnings_dates` (kräver finance.yahoo.com) är bara reserv. Nästa rapportdatum kommer som tidigare från yfinance.

## Aktieuniversumet
- S&P 500, Nasdaq-100 och OMXS30 hämtas från Wikipedia (`en.wikipedia.org` måste vara tillåten). Listan sparas i databasen (kv `universe:data`) och följer med på data-state. Finns ingen sparad lista används reservlistan `data_sources/universe_snapshot.json`, så universumet blir aldrig tomt. Misslyckad hämtning syns i datafel och driftstatus.

## Yahoo 429 och gammal data
- Vid första 429 från Yahoo spärras alla Yahoo-anrop (`yahoo:spärrad_till` i kv-tabellen, 30 min → dubblering till max 4 h). Kringgå aldrig spärren.
- Reservkällor för 5m/60m: Coinbase (BTC-USD, ETH-USD) och Twelve Data (QQQ, SPY och Mag7, kräver `TWELVEDATA_API_KEY`; vid minutgränsen 8/min väntar anropet, vid dagsgränsen 800 hoppas källan över). Terminer/index har ingen gratis reserv.
- Efter en 429 pausas de tunga Yahoo-jobben (`fundamentals`, `options`) i 24 h (`[market.yahoo_block] low_priority_*`, kv `yahoo:senaste_429`) så att kurserna får Yahoos kvot.
- Agent 01 avvisar strategi 1-signaler om 5m-data (instrument eller SMT-par) är > 30 min gammal under handelstid, och strategi 2 4h om 60m-data är > 6 h.

## Outlooks (institutionella vyer) – INTERNT underlag
- Outlooks visas ALDRIG i terminalen eller i rapporterna (ingen sida, ingen konsensuskolumn, inga institutionsnamn). De används bara internt: av strategi 4 (agent 05) och av agent 01:s anonyma NOTERING. Lägg inte tillbaka dem i UI, export (`terminal/export.py` ENDPOINTS) eller rapporter.
- Committa aldrig outlook-dokumenten eller `outlooks/vyer/` (repot är publikt).
- Användaren lägger outlooks (PDF/txt/md) i `outlooks/inkorg/`. Läs `outlooks/INSTRUKTION.md` innan du extraherar något.
- Vid varje schemalagd körning: kör `python main.py outlook-status` FÖRE `cloud-run`. Finns nya filer: läs dem enligt INSTRUKTION.md, skriv vyerna som JSON i `outlooks/vyer/` (git-ignorerad) och kör `python main.py outlook-import outlooks/vyer/<fil>.json` för varje. Kör sedan `cloud-run` – den läser in vyerna igen efter att databasen hämtats och sparar allt på `data-state`. Inga commits till main behövs.
- Sammanfattningar med egna ord, högst två meningar; kopiera aldrig längre stycken. Hitta aldrig på vyer, kursmål eller datum.
- Samma fil importeras bara en gång (SHA-256). Ett valideringsfel importerar ingenting – rätta JSON och försök igen.
- Utvärdering, track record (vikt = (träffar + 2) / (utvärderade + 4)) och konsensus räknas av systemet varje körning. Agent 01 lägger bara en NOTERING vid stark motsatt konsensus – ändra inte strategireglerna för att följa konsensus.

## Strategi 5 – användarens aggressiva strategi
- `strategy/s5_aggressiv.py`, `[strategies.s5_aggressiv]`. NQ, ES, GC, SI och Mag7 (SMT mot NQ). 4h ger riktning (stängning bortom senast bekräftade svängtopp/-botten) och nivåer (toppar/bottnar, FVG/IFVG). Nedtrend: 4h-topp sveps → nytt 5m-svep av en topp med SMT → MSS (hel kropp stänger under en befintlig bullish 5m-FVG) → entry vid stängningen, stopp på den gamla toppen, mål närmaste gamla botten/4h-FVG/IFVG med minst 1:2 (annars 2R). Upptrend spegelvänt.
- Variant intradag: terminer – entry London (02:00–05:00 NY) och NY AM (09:30–12:00 NY), stängs senast 22:30 svensk tid; aktier (Mag7) – entry bara under ordinarie handel (09:30–16:00 NY), stängs vid börsens stängning. Variant swing: ligger kvar tills mål eller stopp; aktier tar entry bara under ordinarie handel. Ingen entry 15 min före–15 min efter högvolatila nyheter (KPI/NFP/FOMC + ForexFactory HIGH); intradag stängs före nyheten.
- Ändra inte reglerna i s5 utan att användaren uttryckligen ber om det (samma regel som för strategi 1–3).

## Strategi 7 – användarens passiva och aggressiva entry
- `strategy/s7_entry.py`, `[strategies.s7_entry]`. Samma instrument, entryfönster, stängningstider och nyhetsfilter som strategi 5. Likviditetszoner: 4h-toppar/-bottnar, sessionernas högsta/lägsta (Asien, London, NY AM, NY PM), föregående dag och vecka – används först när de är kända.
- Passiv: svep med veke → SMT ett plus (inget krav) → MSS där en FVG blir IFVG → limitorder i IFVG:ns mitt (makuleras vid 1:2 utan fyll, vid stoppet eller när entryfönstret stänger). Aggressiv: SMT krav → svep med veke på 15 min → samma zon sveps igen på lägre tidsram → entry vid stängningen.
- Båda: stopp på svepets extrem, mål nästa extrema zon med minst 1:2 (annars 2R), delvinst vid 1:2 (`partial_fraction`) och stoppet till breakeven. `Trade.stop` är alltid det ursprungliga stoppet.
- 1-minutersstaplar hämtas för `instruments_1m` (NQ, ES, GC, SI) och sparas från och med nu (Yahoo ger bara ~30 dagar bakåt). Strategin körs även på 1m när det finns minst `min_days_1m` dagar; resultaten redovisas separat från 5m.
- Ändra inte reglerna i s7 utan att användaren uttryckligen ber om det.

## Strategi 6 – agent 05:s statistiska strategi
- `strategy/s6_statistisk.py`, `[strategies.s6_statistisk]`. Dagsdata, regler valda på 2005–2018 och utvärderade på 2019– (SPLIT). Del A rekyl i trend (NQ/ES, bara köp): stängning över SMA200 och RSI(2) < 10 → entry nästa öppning, stopp 2,5 × ATR(10), exit nästa öppning efter stängning över SMA5 eller efter 10 dagar. Del B trendswing (NQ/ES/GC/SI/CL): SMA50 > SMA200 och stängning över 55-dagarshögsta (spegelvänt för sälj) → entry nästa öppning, stopp 2 × ATR(20) som följer 20-dagarslägsta/-högsta.
- Följs framåt i strategins egen motor från `forward_start` (inte i facit-journalen, eftersom del B saknar fast mål). Justera inte parametrarna efter utfallet på 2019– – det vore överanpassning.

## Strategi 4 – agent 05:s egen regimstrategi
- `strategy/s4_regim.py`, `[strategies.s4_regim]`. Dagsdata: trend (SMA200), momentum (63 d), riskaptit (VIX), räntor (USA 10 år), dollarn (DXY), säsong (bara tidigare år) och interna prognoser (vyer räknas först dagen efter publicering och bara till horisonten). Summa av sju delar, in vid ±3, ut vid 0; kort bara för terminer och krypto.
- Backtestet visas med och utan prognosfaktorn (`backtest_utan_prognoser`). Strategi 4 är agentens egen – den ändrar inte och påverkas inte av reglerna i strategi 1–3, och räknas inte in i faktorn "Dina strategier" i köp-/säljläget.

## Miljövariabler (sätts i molnmiljön, inte i repot)
`SAUDADE_KOD` (kodlås), `FRED_API_KEY` (KPI/NFP/FOMC-tider), `SEC_CONTACT_EMAIL` (krävs av SEC), `NTFY_TOPIC` (push-notiser).
Valfritt: `TWELVEDATA_API_KEY` (reservkälla QQQ/SPY), `EMAIL_TO`, `EMAIL_USER`, `EMAIL_APP_PASSWORD` (SMTP är ofta blockerat i molnet – då används ntfy).

## Datakällornas hälsa (core/source_health.py)
- Råa fel översätts till orsak + åtgärd och grupperas per källa: "domän ej tillåten" (proxyn svarar 403 → lägg till domänen i Allowed domains), "tidsgräns/avbrott" (tillfälligt), "spärr (429)". Rapporternas Datafel visar orsakerna; råtexten ligger under Detaljer.
- En domän som inte nås pausas: 12 h vid 403 från proxyn, 2 h efter 3 tidsgränser i samma körning (kv `värd:pausad:<domän>`). Yahoo och ForexFactory har egna spärrar och pausas inte här. Insyn Sverige slutar försöka efter 2 misslyckade dagar i rad.
- Felhistorik per dag, källa och orsak de senaste 14 dagarna (kv `drift:felhistorik`) syns i driftstatus.json under `datafel.historik_7d` – så kan felen följas utan koderna.

## Felsökning
- `kontroll` visar FEL med ProxyError/403 → domänen saknas i miljöns Allowed domains (listan finns i README).
- En datakälla som fallerar stoppar inte körningen; felet syns i cloud-run-sammanfattningen, i `logs/agents.log` och via ntfy (agentstatus, logg och datatäckning finns bara i backend/API, inte i terminalens UI).
- Mag7 och ^OMX får extra 5m/60m-staplar enbart för grafen (`[[market.chart_intraday]]`). De hämtas bara inom respektive börs handelstid, så att inga nya staplar kommer utanför handelstid är normalt.
- Ändra aldrig strategireglerna för att få bort fel – rätta datainsamlingen eller konfigurationen.
