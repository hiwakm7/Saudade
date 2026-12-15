"""Driftstatus som sparas OKRYPTERAD på data-state (driftstatus.json) – så att drift och datatäckning kan
kontrolleras utan koderna.

Innehåller bara hälsodata: när körningen gick, agenternas status, tillsynens fynd (siffror maskade),
datafel, hur aktuell datan är per marknad och hur mycket data som finns. Inga kurser, nivåer, signalriktningar,
förslag, rapporttexter eller outlooks.
"""
from __future__ import annotations

import re

import pandas as pd

URLQ = re.compile(r"\?[^\s'\")]*")                     # frågedelen av en adress kan bära API-nycklar
KEYS = re.compile(r"(?i)(api[_-]?key|token|apikey|password|passwd|secret|kod)\s*[=:]\s*\S+")
NUM = re.compile(r"\d[\d\s.,]{3,}\d|\d+[.,]\d+")       # tal med decimaler eller fler än 4 siffror maskas
TABLES = {"prices": "dagskurser", "bars": "intradagsstaplar", "news": "nyheter", "insider": "insynsaffärer",
          "events": "kalenderhändelser", "ff_calendar": "ForexFactory-händelser", "outlook_views": "outlook-vyer",
          "journal": "facit-poster", "series": "makroserier"}


def _mask(text, limit: int = 240) -> str:
    """Inga hemligheter (frågedelar i adresser, nyckel=värde) och inga tal; kortat."""
    t = KEYS.sub(r"\1=…", URLQ.sub("?…", str(text)))
    t = NUM.sub("#", t)
    return t if len(t) <= limit else t[:limit] + " …"


def _clean(v):
    if isinstance(v, str):
        return _mask(v)
    if isinstance(v, list):
        return [_clean(x) for x in v]
    if isinstance(v, dict):
        return {k: _clean(x) for k, x in v.items()}
    return v


def _count(store, table: str) -> int | None:
    try:
        with store.conn() as c:
            return int(c.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])   # noqa: S608 – fast tabellnamn
    except Exception:  # noqa: BLE001
        return None


def data_coverage(store, now: pd.Timestamp) -> dict:
    out: dict = {"antal_rader": {TABLES[t]: _count(store, t) for t in TABLES}}
    try:
        with store.conn() as c:
            out["dagskurser"] = dict(zip(("symboler", "fran", "till"), c.execute(
                "SELECT COUNT(DISTINCT ticker), MIN(date), MAX(date) FROM prices").fetchone()))
            out["intradag"] = {iv: dict(zip(("symboler", "fran", "till"), c.execute(
                "SELECT COUNT(DISTINCT ticker), MIN(ts), MAX(ts) FROM bars WHERE interval=?", (iv,)).fetchone()))
                for iv in ("5m", "60m")}
            out["kommande_rapporter_mag7"] = int(c.execute(
                "SELECT COUNT(*) FROM events WHERE kind LIKE 'RAPPORT %' AND ts>=?",
                (now.strftime("%Y-%m-%dT%H:%M:%SZ"),)).fetchone()[0])
    except Exception as e:  # noqa: BLE001
        out["fel"] = f"{type(e).__name__}"
    try:
        from data_sources.forexfactory import last_fetched
        ff = last_fetched(store)
        out["forexfactory_senast"] = ff.isoformat() if ff is not None else None
    except Exception:  # noqa: BLE001
        out["forexfactory_senast"] = None
    try:
        from terminal.export import _latest_by_market
        out["senaste_5m_per_marknad"] = {k: v["t"] for k, v in _latest_by_market(store).items()}
    except Exception:  # noqa: BLE001
        pass
    return out


def _report_state(ctx) -> str | None:
    try:
        m = ctx.store.kv_get("rapport:morgon") or {}
        return m.get("skapad")
    except Exception:  # noqa: BLE001
        return None


def _universe(ctx) -> dict:
    try:
        u = ctx.universe
        return {"aktier": len(u.stocks()), "symboler_totalt": len(u.all_symbols()), "kalla": u.source,
                "senast_uppdaterad": u._data.get("updated")}
    except Exception as e:  # noqa: BLE001
        return {"fel": type(e).__name__}


def build_status(ctx, results, tillsyn: dict, datafel: dict, weekly, daily, export: dict) -> dict:
    now = pd.Timestamp.now(tz="UTC")
    sig = ctx.bus.latest("signal.proposal")
    per_strat: dict = {}
    for s in (sig.payload.get("signals", []) if sig else []):
        d = per_strat.setdefault(s.get("strategi") or "?", {"signaler": 0, "nya": 0, "bevaka": 0})
        d["signaler"] += 1
        d["nya"] += s.get("status") == "NY SIGNAL"
        d["bevaka"] += s.get("status") == "BEVAKA"
    return {
        "skapad_utc": now.isoformat(timespec="seconds"),
        "agenter": {r.agent_id: ("OK" if r.ok else f"FEL: {_mask(r.error)}") for r in results},
        "tillsyn": {"status": tillsyn.get("status"), "fel": tillsyn.get("fel"), "varningar": tillsyn.get("varningar"),
                    "fynd": [_mask(f) for f in tillsyn.get("fynd", [])]},
        "datafel": _clean(datafel or {}),
        "veckorapport": weekly if isinstance(weekly, (bool, type(None))) else "körd",
        "dagsrapport": None if daily is None else ("fel" if isinstance(daily, dict) and daily.get("fel") else "skriven"),
        "morgonrapport": _report_state(ctx),
        "terminal": {"kursserier": (export or {}).get("kursserier"), "storlek_mb": (export or {}).get("storlek_mb"),
                     "fel": bool((export or {}).get("fel"))},
        "strategier": per_strat,
        "universum": _universe(ctx),
        "data": data_coverage(ctx.store, now),
    }
