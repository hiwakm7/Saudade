# Investeringsagenter

Sju samarbetande agenter samlar in marknads-, makro-, flödes- och insynsdata. De kör dina tre
strategier, granskar varje förslag kritiskt och meddelar dig: notiser i realtid, en dagsrapport
varje vardag kl. 22:00 och en veckorapport varje söndag kl. 10:00.

> Systemet ger **beslutsunderlag, inte råd**, och lägger inga order. Du fattar alla beslut själv.

## Agenterna

| Agent | Roll | Gör |
|---|---|---|
| **00** Projektledare | Tillsyn + sammanställning | Kontrollerar efter varje körning att alla agenter kört, lyckats och lämnat rimliga resultat (tidsgräns mot loopar, datakontroller, signallogik, riskgranskning, upprepade fel); rapport varje timme + notiser (volym, signaler, insyn, tillsyn) |
| **01** Riskmanager | Djävulens advokat | Ramkontroll, datakvalitet, makroregim, motargument mot varje förslag, positionsstorlek |
| **02** Datainsamlare | Data | Kurser, 5m/1h-staplar, nyckeltal, nyheter, makro, kalender, optioner, mörkpool, insynshandel |
| **03** Analytiker | Analys | Volymlarm var 5:e min; teknisk bild, marknadsbredd, makro, prognoser och diagram varje timme |
| **04** Drift | Underhåll | Kör allt dygnet runt, omförsök, kretsbrytare, hälsokontroll, larm |
| **05** Strategi | Backtest + signaler | Strategi 1–3, backtest (in-/out-of-sample) och facit-journal |
| **06** Veckorapportör | E-post | Veckans arbete varje söndag 10:00 |

## Dina strategier (agent 05)

| | Strategi 1 – Intradag | Strategi 2 – Swing | Strategi 3 – Fundamental |
|---|---|---|---|
| Tidsram | 5 min | 4H, dag, vecka | dag |
| Nivåer / urval | Asien/London/NY-session, PDH/PDL, CPI/NFP/FOMC | föreg. dag/vecka/månad/kvartal + nyhetsstaplar | undervärdering mot sektor och egen historik |
| Bekräftelse | svep med veke (kroppen får inte stänga bortom), SMT mot korrelerat par, IFVG | samma | ovanliga optioner + mörkpool/insyn/13F |
| Kontext | – | OPEX, gamma-nivåer, 0DTE, geopolitik, makrokalender | värdefälla eller katalysator i nyheterna |
| Backtest | ja (gratisdata ≈ 60 dagar 5m, växer över tid) | ja (4H ≈ 2 år, dag/vecka sedan 2005) | nej → följs framåt i facit |

### Strategi 5 – aggressiv (intradag och swing)
4h-riktning och 4h-nivåer → svep av 4h-topp (nedtrend) eller 4h-botten (upptrend) → nytt svep på 5m med
SMT mot paret → MSS (hel kropp stänger bortom en befintlig FVG) → entry vid stängningen. Stopp på den gamla
toppen/botten, mål närmaste gamla botten/topp eller 4h-FVG/IFVG med minst 1:2. Intradag: terminer i London och
NY AM, stängs senast 22:30 svensk tid; aktier bara under ordinarie handel, stängs vid börsens stängning.
Swing ligger kvar till mål eller stopp (aktier tar entry bara under ordinarie handel). Ingen entry runt högvolatila nyheter.
Backtestas på 5m-historiken och följs framåt i facit. Se `strategy/s5_aggressiv.py`.

### Strategi 6 – statistisk (agent 05)
Två delar på dagsdata, reglerna valda på 2005–2018 och utvärderade på 2019–2026:
rekyl i trend på NQ/ES (bara köp; 73 % träffsäkerhet, +0,13 R per affär) och trendswing på NQ/ES/GC/SI/CL
(40 % träffsäkerhet men snittvinst 2,8 R, +0,62 R per affär). Se `strategy/s6_statistisk.py`.

### Strategi 4 – agent 05:s egen regimstrategi
Agent 05 väger ihop trend, momentum, riskaptit (VIX), räntor, dollarn, säsong och interna
prognoser till ett läge per instrument och dag (summa av sju delar, in vid ±3). Backtestas på
dagsdata utan framtidsläcka och visas med och utan prognosfaktorn. Se `strategy/s4_regim.py`.

SMT-par: NQ↔ES, QQQ↔SPY, GC↔SI, Brent↔WTI, BTC↔ETH. Stopp, mål och tidsgräns finns inte i din
beskrivning. Standardvärdena (stopp bortom veken, mål 2R/3R) ändrar du i `config/config.toml`.

## Data och API:er

| Källa | Data | Nyckel |
|---|---|---|
| Yahoo Finance (+ yfinance) | kurser, 5m/1h-staplar, nyckeltal, optionskedjor, 13F | nej |
| Coinbase Exchange | reserv: 5m/1h-staplar BTC-USD, ETH-USD när Yahoo är spärrat | nej |
| Twelve Data | reserv: 5m/1h-staplar QQQ, SPY när Yahoo är spärrat (8/min, 800/dag) | ja (gratis) |
| Wikipedia | S&P 500, Nasdaq 100, OMXS30 (uppdateras varje vecka) | nej |
| FRED | Fed-ränta, KPI, PCE, arbetslöshet, NFP, statsräntor; datum för KPI/NFP (FOMC-datum kommer från federalreserve.gov via `events.fomc_decision_days`) | **gratis nyckel rekommenderas** |
| Riksbanken SWEA | styrränta, statsobligationer, STIBOR | valfri |
| SCB PxWebApi 2 / Eurostat | KPIF, arbetslöshet och HIKP för Sverige | nej |
| SEC EDGAR | insynshandel USA (Form 4), historiskt P/E | nej (kontaktadress krävs) |
| Finansinspektionen | insynshandel Sverige | nej |
| FINRA | mörkpool-proxy (blankningsvolym utanför börs) | nej |
| Google News, Fed RSS | nyheter, geopolitik | nej |
| Gmail SMTP / ntfy | e-post och push-notiser | applösenord |

## Terminalen (Saudade)
En fristående webbsida (en enda HTML-fil, inga externa bibliotek eller typsnitt) som visar agenternas underlag.
I serverläge hämtas nytt underlag varje minut; i molnet exporteras den som ögonblicksbild (`export-terminal`).
```
python main.py terminal            # bara terminalen  -> http://localhost:8050
python main.py daemon --terminal   # agenterna dygnet runt + terminalen
```
Huvudet visar tid för senaste hämtning och en statuspunkt (*Data aktuell* / *Data fördröjd*, samma
färskhetslogik som riskmanagern). Sidor (på mobil: bottenmeny med Mer för Rapporter):
**Översikt** (egen canvasgraf 5m/1H/4H/Dag/Vecka med likviditetsnivåer ur `strategy/liquidity.py` –
otestad, svept med SVEP, brutna döljs – E-markörer där toppar/bottnar sammanfaller med makro, rapporter
och HIGH-nyheter, marknadsstatus; *Förslag att agera på* (bara godkända av agent 01 samt BEVAKA);
makrokalender och nyheter; *Vad kan vi förvänta oss* för vecka/månad/kvartal) · **Signaler** (mest
aktuella, alla signaler med status, volymlarm med z-värde, insynshandel) · **Marknad** (sök, instrumentkort,
SMT-par och korrelation, största rörelser) · **Makro** (nyckeltal USA/SE, räntekurvor 2/5/10 år, kommande
14 dagar) · **Rapporter** (sammanfattning, omfattande analys,
arkiv och facit). Valt instrument, tidsram och flikar sparas i webbläsaren (localStorage).
Agentstatus, logg och datatäckning finns kvar i API:t (`/api/overview`, `/api/logs`, `/api/coverage`) men
visas inte i gränssnittet.

### Dags- och veckoanalys
Varje analys har fyra avsnitt: **Vad rörde marknaden** (huvudinstrument, Mag7, bredd per sektor,
HIGH-nyheter och makrohändelser, de största 15-minutersrörelserna i NQ/ES och vad som sammanföll
med dem, volymlarm, insyn) · **Vad kan vi förvänta oss framåt** (kalender 7 dagar inkl. OPEX och
Mag7-rapporter, orörda likviditetsnivåer och gammanivåer, villkorade scenarier, riskregim,
makroprognoser) · **Så agerar vi** (godkända signaler med entry, stopp, mål, storlek, horisont och
invändningar; BEVAKA med exakt trigger; öppna poster i facit-journalen) · **Mest aktuella** (topp 10).
Allt bygger på data i databasen; saknas något står det så. Scenarier är villkor, inte prognoser.
Dagsrapporten sparas som `reports/dagsrapport_ÅÅÅÅ-MM-DD.html` och notisen länkar till
`[report].public_url`. Veckoanalysen ligger överst i veckorapporten.

### Två rapportversioner (dagsrapport och veckorapport)
Både dagsrapporten (vardagar efter 22:00) och veckorapporten (söndag) skriver två filer:
* **Omfattande analys** – `reports/analys_<dag|vecka>_ÅÅÅÅ-MM-DD.html`, med innehållsförteckning och
  diagram inbäddade: Marknaden i stort → Price action och nivåer → Strategierna → Säsongsmönster →
  Reaktioner på makrohändelser och rapporter → Historiska rörelser och analogier → Makroekonomi →
  Jämförelser och korrelationer → Så agerar vi → Mest aktuella.
* **Sammanfattning – vad kan vi förvänta oss** – `reports/sammanfattning_ÅÅÅÅ-MM-DD.html`, bara tre
  avsnitt (kommande vecka, månad, kvartal): per fokusinstrument statistiskt intervall ±1σ/±2σ,
  historiskt säsongsmönster och trend/regim, plus schemalagda händelser
  och vad som skulle ändra bilden.

Notisen (ntfy/e-post, under 3 500 tecken) innehåller sammanfattningens nyckelpunkter och länkar till
båda filerna. Fokusinstrumenten står i `[reports].fokus`. Regler för texten: alla tal kommer ur
databasen, historisk statistik visas som historik med n och period, underlag under 8 observationer
markeras, och intervallen från realiserad volatilitet är statistiska – inte prognoser.

Analysunderlaget finns i `analysis/`: `seasonality.py` (månad, vecka, veckodag, OPEX-vecka),
`event_study.py` (reaktion på KPI/NFP/FOMC och Mag7-rapporter), `history_stats.py` (fördelningar,
percentiler, volregim, nedgång, analogier), `price_action.py`, `expected_range.py` och `charts.py`.

### Institutionella outlooks (internt underlag)
Outlooks visas inte i terminalen eller i rapporterna. De används bara internt av strategi 4 och av
riskmanagerns anonyma notering.
Lägg bankers och förvaltares outlooks (PDF/txt/md) i `outlooks/inkorg/`. Claude läser dem enligt
`outlooks/INSTRUKTION.md` och importerar vyerna:
```
python main.py outlook-status              # filer som inte importerats (SHA-256, originalen får ligga kvar)
python main.py outlook-import vyer.json    # validera och importera till tabellen outlook_views
```
Varje körning jämförs vyerna med utfallet (slutgiltigt när horisonten passerats, delvis för vyer äldre
än 30 dagar). Vikt per institution och tillgångsklass = (träffar + 2) / (utvärderade + 4). Konsensus
per tillgång och horisont är viktat medel av riktning och kursmål. Agent 01 lägger en NOTERING när ett
godkänt förslag går emot minst tre institutioner med vikt över 0,55.

### Aktualitetspoäng (0–100)
Summan av vikterna i `[relevance]`: ny godkänd signal 40, BEVAKA 20, volymlarm 10 × gånger normalt
(max 30), HIGH-nyhet 15 st (max 30), MID-nyhet 5, dagsrörelse 5 × standardavvikelser (max 20),
insynsaffär 7 d 10 (20 över 1 M), inom 0,5 % från orörd likviditets- eller gammanivå 10,
S3-kandidat 10. Poängen visar var det händer något – den är ingen köprekommendation.

Terminalen behöver inga extra paket och fungerar utan internet. Den nås bara från din egen dator.
Vill du nå den från mobilen i hemnätverket startar du med `--host 0.0.0.0` och sätter
`TERMINAL_TOKEN` i `.env`.

## Historik bakåt och framåt
Alla agenter arbetar på samma databas, som fylls bakåt i tiden vid start och sedan byggs på framåt:

| Data | Bakåt vid start | Framåt |
|---|---|---|
| Dagskurser och makro | sedan 2005 | varje timme / var 12:e timme |
| 5-minutersstaplar / 60-minutersstaplar | 60 dagar / 2 år (Yahoos gräns) | sparas för alltid, så historiken växer |
| CPI/NFP-kalender / FOMC-beslutsdagar | sedan 2005 (FRED-nyckel) / sedan 2021 (Feds kalender i config) | inklusive kommande datum |
| Insynshandel USA + Sverige | 1 år (fylls på gradvis) | varje timme |
| Mörkpool-proxy (FINRA) | 1 år (15 dagar per körning) | dagligen |
| Gamma-nivåer, optionsflöden | – (finns inte gratis) | sparas dagligen och används i backtestet när de finns |
| Prognoser | – | sparas varje månad och jämförs mot utfallet |
| Signaler | backtest på all historik | facit-journal; riskmanagern väger in hur strategin går i verkligheten |

`/api/coverage` (serverläget) visar exakt hur långt bakåt varje källa går just nu.

## Kom igång

```bash
python -m venv .venv && source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env            # fyll i e-post, applösenord, SEC-kontakt och FRED-nyckel
python main.py kontroll         # testar alla API:er och visar vad som saknas
python main.py --demo run       # testkör allt med påhittad data
python -m pytest -q             # 153 tester
python main.py run              # första riktiga körningen (laddar ner historik, ca 10–15 min)
python main.py daemon           # dygnet runt
```

### Notiser
Du får notis om:
* **ovanlig volym** i någon av dina symboler: dagens volym ≥ 2,5× normalt för alla bolag, och för
  huvudinstrumenten även intradag (≥ 3× normalt vid samma klockslag, eller en 5-minutersspik ≥ 6×)
* **nya köp-/säljsignaler** som passerat riskgranskningen, med entry, stopp och mål
* **dagsrapporten** vardagar efter 22:00: sammanfattningens nyckelpunkter (vecka/månad/kvartal) och
  länkar till sammanfattningen och den omfattande analysen
* **större insynsaffärer** i bevakade bolag (≥ 1 M USD / 5 M SEK)

Notiserna går till e-post (`EMAIL_TO` i `.env`). För push till mobilen installerar du appen
**ntfy**, hittar på ett hemligt ämnesnamn och skriver in det i `[notify].ntfy_topic`.

## Köra i Claude Code i molnet (inget att installera)
1. **Miljö** (claude.ai/code → miljöns inställningar):
   * *Setup script*: `pip install -r requirements.txt`
   * *Network access*: **Custom**, kryssa i rutan som behåller standardlistan (paketinstallationer) och
     skriv in en adress per rad under *Allowed domains*:
     ```
     query1.finance.yahoo.com
     query2.finance.yahoo.com
     finance.yahoo.com
     fc.yahoo.com
     guce.yahoo.com
     consent.yahoo.com
     feeds.finance.yahoo.com
     fred.stlouisfed.org
     api.stlouisfed.org
     api.riksbank.se
     statistikdatabasen.scb.se
     ec.europa.eu
     www.sec.gov
     data.sec.gov
     cdn.finra.org
     marknadssok.fi.se
     en.wikipedia.org
     news.google.com
     www.federalreserve.gov
     ntfy.sh
     api.twelvedata.com
     api.exchange.coinbase.com
     nfs.faireconomy.media
     ```
     Saknas en adress syns det i `driftstatus.json` (datafel med "403"/"CONNECT tunnel failed"/"ProxyError").
   * *Environment variables*: `SAUDADE_KOD` (kodlås – full behörighet, minst 10 tecken), valfritt `SAUDADE_KOD_RAPPORTER` (Översikt + veckorapporter) och `SAUDADE_KOD_OVERSIKT` (bara Översikt), `FRED_API_KEY`, `SEC_CONTACT_EMAIL`, `NTFY_TOPIC`, `TWELVEDATA_API_KEY` (gratis på twelvedata.com –
     reservkälla för QQQ/SPY när Yahoo svarar 429)
2. Starta en session och skriv: *"Följ CLAUDE.md. Kör python -m pytest -q, python main.py kontroll och sedan python main.py cloud-run."*
3. Schemalägg `python main.py cloud-run` (t.ex. varje timme vardagar 08–22) och en söndagskörning kl. 10:00.
4. Terminalen: grenen **data-state** → `index.html` (ladda ner, eller slå på GitHub Pages för grenen data-state, mapp `/ (root)`).
   Rapporterna ligger i `reports/` på samma gren. Notiser kommer i appen **ntfy**.

**Yahoo 429 i molnet:** Yahoo svarar ofta *429 Too Many Requests* till molnets IP-adresser. Vid första 429
stoppas alla Yahoo-anrop och spärren sparas i databasen (30 min, sedan 60, 120 … högst 4 h; ett lyckat anrop
återställer). Under spärren hämtas 5m/60m-staplar för BTC-USD/ETH-USD från Coinbase och för QQQ/SPY från
Twelve Data (`TWELVEDATA_API_KEY`). Terminskontrakt och index har ingen reservkälla och blir gamla – då avvisar
riskmanagern strategi 1-signaler vars 5m-data är äldre än 30 min under handelstid. Terminalens statuspunkt
visar *Data fördröjd* när något instrument under handelstid har gammal data (`/api/datastatus` har detaljerna).

**Demoläget** (`--demo`) använder `data/demo.db`, `reports_demo/` och `logs_demo/` och rör aldrig `data/agents.db`.
`cloud-run` vägrar köra i demoläge.

Begränsningar i molnet: körningar högst en gång i timmen (5-minutersstrategin och volymlarm i realtid blir
fördröjda), ingen levande terminal (en ögonblicksbild per körning) och e-post via SMTP är ofta blockerad.

## Köra med Claude på egen dator
Claude-chatten kan inte köra systemet dygnet runt: miljön där har inget internet, och program
stängs av efter några minuter. Kör det i stället på din egen dator, med Claude Code som hjälp:

1. Installera **Python 3.11 eller nyare** från python.org. På Windows: kryssa i *Add python.exe to PATH*.
2. Installera **Claude Desktop** och öppna fliken **Code** (kräver betalplan). Du kan också installera
   Claude Code i terminalen: `curl -fsSL https://claude.ai/install.sh | bash` (macOS/Linux) eller
   `irm https://claude.ai/install.ps1 | iex` (Windows PowerShell).
3. Packa upp `investeringsagenter.zip`, till exempel till `Dokument/investeringsagenter`.
4. Välj mappen i Claude Code (eller kör `cd` till mappen och skriv `claude`).
5. Be Claude: *"Skapa en virtuell miljö, installera requirements.txt och kör python -m pytest -q."*
6. Kopiera `.env.example` till `.env` och fyll i nycklarna själv: e-post, Gmail-applösenord,
   SEC-kontaktadress och FRED-nyckel.
7. Be Claude: *"Kör python main.py kontroll och hjälp mig rätta det som är FEL."*
8. Be Claude: *"Kör python main.py run"*. Första körningen laddar ner historiken och tar 10–20 minuter.
9. Be Claude: *"Starta python main.py daemon --terminal i bakgrunden"* och öppna http://localhost:8050.
10. För dygnet runt-drift utan att din dator är igång: be Claude sätta upp Docker
    (`deploy/docker-compose.yml`) på en server, NAS eller Raspberry Pi.

## Köra dygnet runt
Datorn måste vara igång: använd en server, NAS, Raspberry Pi eller molnmaskin.
* Docker: `docker compose -f deploy/docker-compose.yml up -d --build`
* Linux: `deploy/investeringsagenter.service`

## Kommandon
```
python main.py run | daemon [--terminal] | terminal | cloud-run | export-terminal | status | kontroll | testmejl
python main.py agent 05
python main.py veckorapport [--skicka]
python main.py dagsrapport [--skicka]     # dagsrapport_ + analys_dag_ + sammanfattning_ÅÅÅÅ-MM-DD.html
python main.py outlook-status             # nya filer i outlooks/inkorg/
python main.py outlook-import <fil.json>  # importera vyer (se outlooks/INSTRUKTION.md)
```

## Viktiga begränsningar
* **Fördröjd data:** Yahoos terminsdata kan vara fördröjd ca 10–15 min. För att faktiskt handla
  intradagssignaler (strategi 1) behövs realtidsdata från din mäklare (t.ex. IBKR) eller en betald källa.
* **Optionsflöden:** sweeps, block och mörkpoolsaffärer i realtid kräver betalda källor (Unusual
  Whales, Polygon, Cboe). Här används gratisproxys: volym/OI, FINRA-fil och 13F.
* **Svenska bolag i strategi 3:** Yahoo har inga svenska optionsdata, så strategi 3 kan i praktiken
  bara ge signaler för amerikanska bolag. Svensk insynshandel används ändå som bekräftelse.
* **Matchning av FI-namn:** emittentnamn matchas automatiskt mot OMXS30. Missade bolag lägger du
  till under `[insider].fi_name_overrides`.
* **Överlevnadsbias:** backtest på dagens indexmedlemmar. Agent 01 påpekar det i varje rapport.
