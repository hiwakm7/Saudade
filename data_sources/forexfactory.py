"""ForexFactorys ekonomiska kalender (veckoflödet från faireconomy.media).

ForexFactory har inget officiellt API. Det publika veckoflödet
  https://nfs.faireconomy.media/ff_calendar_thisweek.json
uppdateras ungefär en gång i timmen och ger per händelse: title, country, date (ISO med
tidszon), impact (High/Medium/Low/Holiday), forecast och previous. Utfall finns inte i flödet –
utfallet för KPI/NFP/Fed-räntan kommer från FRED som tidigare.

Regler:
* Hämta högst en gång i timmen (flödet spärrar täta anrop). 429/403 → paus 2 h (kv "ff:spärrad_till").
* Bara de länder som står i [forexfactory].countries sparas (USD).
* Tidigare veckors händelser ligger kvar i tabellen ff_calendar. Samma händelse uppdateras när
  prognosen ändras.
"""
from __future__ import annotations

import pandas as pd

URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
BLOCK_KEY = "ff:spärrad_till"
IMPACT = {"High": "HIGH", "Medium": "MID", "Low": "LOW", "Holiday": "HELGDAG"}
# FF-rubriker som motsvarar händelser vi redan har (utfall från FRED) → prognosen läggs på den raden
SAME_AS = {"CPI": ("CPI m/m",), "NFP": ("Non-Farm Employment Change",), "FOMC": ("Federal Funds Rate",)}
SV = {"CPI m/m": "KPI m/m", "CPI y/y": "KPI å/å", "Core CPI m/m": "Kärn-KPI m/m", "PPI m/m": "PPI m/m",
      "Core PPI m/m": "Kärn-PPI m/m", "Retail Sales m/m": "Detaljhandel m/m",
      "Core Retail Sales m/m": "Kärndetaljhandel m/m", "Unemployment Claims": "Nya arbetslösa",
      "Non-Farm Employment Change": "Jobbrapport (NFP)", "Unemployment Rate": "Arbetslöshet",
      "Average Hourly Earnings m/m": "Timlön m/m", "Federal Funds Rate": "Fed-räntebesked",
      "FOMC Statement": "FOMC-uttalande", "FOMC Press Conference": "FOMC-presskonferens",
      "FOMC Meeting Minutes": "FOMC-protokoll", "Advance GDP q/q": "BNP q/q (första)",
      "Prelim GDP q/q": "BNP q/q (andra)", "Final GDP q/q": "BNP q/q (slutlig)",
      "Core PCE Price Index m/m": "Kärn-PCE m/m", "ISM Manufacturing PMI": "ISM industri",
      "ISM Services PMI": "ISM tjänster", "JOLTS Job Openings": "JOLTS lediga jobb",
      "ADP Non-Farm Employment Change": "ADP-sysselsättning", "Prelim UoM Consumer Sentiment": "Michigan-sentiment",
      "CB Consumer Confidence": "Konsumentförtroende (CB)", "Bank Holiday": "Helgdag (bankerna stängda)"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS ff_calendar (
    id TEXT PRIMARY KEY, title TEXT, country TEXT, ts TEXT, impact TEXT, forecast TEXT, previous TEXT,
    fetched TEXT);
CREATE INDEX IF NOT EXISTS ix_ff_calendar_ts ON ff_calendar(ts);
"""


def ensure_table(store) -> None:
    with store.conn() as c:
        c.executescript(SCHEMA)


def blocked_until(store, now: pd.Timestamp | None = None) -> pd.Timestamp | None:
    v = store.kv_get(BLOCK_KEY)
    if not v:
        return None
    t = pd.Timestamp(v)
    now = now or pd.Timestamp.now(tz="UTC")
    return t if t > now else None


def parse(items: list[dict], countries: list[str]) -> list[dict]:
    """Rader för de valda länderna; tiden i UTC. Poster utan giltigt datum hoppas över."""
    out = []
    for it in items or []:
        if str(it.get("country", "")).upper() not in countries:
            continue
        ts = pd.to_datetime(it.get("date"), errors="coerce", utc=True)
        title = str(it.get("title") or "").strip()
        if pd.isna(ts) or not title:
            continue
        out.append({"title": title, "country": it["country"].upper(), "ts": ts.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "impact": IMPACT.get(str(it.get("impact")), "LOW"),
                    "forecast": (str(it.get("forecast") or "").strip() or None),
                    "previous": (str(it.get("previous") or "").strip() or None)})
    return out


def save(store, rows: list[dict], now: pd.Timestamp | None = None) -> int:
    ensure_table(store)
    ts = (now or pd.Timestamp.now(tz="UTC")).strftime("%Y-%m-%dT%H:%M:%SZ")
    with store.conn() as c:
        c.executemany("INSERT OR REPLACE INTO ff_calendar VALUES (?,?,?,?,?,?,?,?)",
                      [(f"{r['country']}|{r['title']}|{r['ts']}", r["title"], r["country"], r["ts"], r["impact"],
                        r["forecast"], r["previous"], ts) for r in rows])
    store.kv_set("ff:senast_hamtad", ts)
    return len(rows)


def fetch(session, store, countries: list[str], timeout: int = 20) -> dict:
    """Hämtar veckoflödet en gång. Spärr vid 429/403 respekteras och förlängs aldrig."""
    now = pd.Timestamp.now(tz="UTC")
    b = blocked_until(store, now)
    if b is not None:
        return {"hoppad": f"spärrad till {b:%Y-%m-%d %H:%M} UTC"}
    r = session.get(URL, timeout=timeout)
    if r.status_code in (403, 429):
        store.kv_set(BLOCK_KEY, (now + pd.Timedelta(hours=2)).isoformat())
        raise RuntimeError(f"ForexFactory svarade {r.status_code} – pausar i 2 h")
    r.raise_for_status()
    rows = parse(r.json(), countries)
    return {"sparade": save(store, rows, now), "hogt": sum(x["impact"] == "HIGH" for x in rows)}


def load(store, start: pd.Timestamp | None = None, end: pd.Timestamp | None = None) -> pd.DataFrame:
    ensure_table(store)
    with store.conn() as c:
        df = pd.read_sql_query("SELECT * FROM ff_calendar ORDER BY ts", c)
    if df.empty:
        return df
    df["ts"] = pd.to_datetime(df["ts"], utc=True)
    if start is not None:
        df = df[df["ts"] >= start]
    if end is not None:
        df = df[df["ts"] <= end]
    return df.reset_index(drop=True)


def name_sv(title: str) -> str:
    return SV.get(title, title)


def last_fetched(store) -> pd.Timestamp | None:
    v = store.kv_get("ff:senast_hamtad")
    return pd.Timestamp(v) if v else None
