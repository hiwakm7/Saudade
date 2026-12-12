# Institutionella outlooks – så läser Claude in dem

Användaren lägger bankers och förvaltares outlooks (PDF, txt eller md) i `outlooks/inkorg/`.
Originalen får ligga kvar: varje fil känns igen på sin SHA-256 och importeras bara en gång.

## Arbetsgång (vid varje schemalagd körning)
1. `python main.py outlook-status` – listar filer i inkorgen som inte importerats.
2. För varje ny fil: läs dokumentet och skriv vyerna som JSON enligt schemat nedan,
   t.ex. till `outlooks/vyer/<filnamn>.json` (mappen är git-ignorerad).
3. `python main.py outlook-import outlooks/vyer/<filnamn>.json` – validerar och sparar vyerna i databasen
   (tabellen `outlook_views`) med priset vid publiceringen. Fel i en vy → inget importeras; rätta och kör igen.
4. Kör sedan `python main.py cloud-run` som vanligt. Databasen sparas på grenen `data-state` – inga commits
   till main behövs. Importerade JSON-filer läses in igen efter återställningen (dubbletter stoppas av SHA-256).

## Regler när du läser ett dokument
- Ta bara med **konkreta, utvärderbara vyer**: riktning, kursmål, räntebana eller makrosiffra med en tidpunkt.
- `sammanfattning`: högst två meningar **med egna ord**. Kopiera aldrig längre stycken ur dokumentet.
- Hitta inte på något. Saknas horisont, tillgång eller riktning – hoppa över vyn.
- `riktning` är relativt priset/nivån **vid publiceringen** (UPP, NED eller NEUTRAL).
  Ett kursmål över dagens kurs = UPP; en räntebana med sänkningar = NED.
- `horisont_slut` som datum: "slutet av 2027" → `2027-12-31`, "om 12 månader" → publicerad + 12 mån,
  "H1 2027" → `2027-06-30`, "Q3" → sista dagen i kvartalet.
- `sida`: sidnumret där vyn står (om det finns).

## Schema
```json
{
  "dokument": "bank_outlook_2027.pdf",
  "vyer": [
    {
      "institution": "Exempelbanken",
      "publicerad": "2026-11-20",
      "dokument": "bank_outlook_2027.pdf",
      "tillgang": "^GSPC",
      "typ": "kursmal",
      "varde": 7200,
      "enhet": "indexpunkter",
      "horisont_slut": "2027-12-31",
      "riktning": "UPP",
      "sammanfattning": "Banken räknar med fortsatt vinsttillväxt och ser S&P 500 något högre vid slutet av 2027.",
      "sida": 4
    }
  ]
}
```
`typ`: `riktning` | `kursmal` | `rantebana` | `makro`. `varde` krävs för kursmål och räntebana.
Om dokumentet inte ligger i inkorgen måste JSON ha fältet `"sha256"` (dokumentets SHA-256).

## Mappning till våra symboler
| I dokumentet | `tillgang` |
|---|---|
| S&P 500 (indexnivå) | `^GSPC` (räknas ihop med `ES=F`) |
| S&P 500-terminen | `ES=F` |
| Nasdaq 100 (indexnivå) | `^NDX` (räknas ihop med `NQ=F`) |
| Nasdaq 100-terminen | `NQ=F` |
| Guld | `GC=F` |
| Olja (WTI/Brent) | `CL=F` |
| USA 10 år | `DGS10` |
| USA 2 år | `DGS2` |
| Fed-räntan (övre gränsen) | `DFEDTARU` |
| Riksbankens styrränta | `SECBREPOEFF` |
| Dollarn (DXY) | `DX-Y.NYB` |
| Bitcoin / Ether | `BTC-USD` / `ETH-USD` |
| OMXS30 | `^OMX` |
| Apple, Microsoft, Alphabet, Amazon, Nvidia, Meta, Tesla | `AAPL`, `MSFT`, `GOOGL`, `AMZN`, `NVDA`, `META`, `TSLA` |
| USA KPI / arbetslöshet | `CPIAUCSL` / `UNRATE` (typ `makro`) |

Andra symboler godtas om de redan finns i databasen.

## Hur systemet lär sig
- När horisonten passerats jämförs vyn med utfallet: rätt/fel riktning och fel i % mot kursmålet
  (räntor i procentenheter). Vyer äldre än 30 dagar utvärderas dessutom delvis (preliminärt) varje körning.
- Per institution och tillgångsklass: träffsäkerhet, medelfel och antal utvärderade, med krympning mot 50 %:
  `vikt = (träffar + 2) / (utvärderade + 4)`.
- Konsensus per tillgång och horisont (vecka/månad/kvartal/år) = viktat medel av riktning och kursmål.
- Agent 01 lägger en NOTERING (ingen invändning) när ett godkänt förslag går emot minst tre institutioner
  med vikt över 0,55.

Beslutsunderlag – inte finansiell rådgivning.
