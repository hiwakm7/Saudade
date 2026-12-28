"""Handelstider och dataålder – skydd mot att strategierna räknar på gamla staplar.

Används av agent 01 (hård invändning), agent 00/cloud-run (Datafel) och terminalen (Datastatus).
Ändrar inget i strategierna – bara hur gammal datan är när en signal granskas.

Handelstid (svensk tid, helgdagar ignoreras):
  * CME-terminer (=F) och DX-Y.NYB: söndag 23:00 – fredag 22:00, daglig paus 22–23
  * aktie-ETF:er/aktier/index i USA: vardagar 15:30–22:00
  * svenska aktier och ^OMX: vardagar 09:00–17:30
  * krypto (-USD): alltid
"""
from __future__ import annotations

import pandas as pd

LOCAL_TZ = "Europe/Stockholm"
INTERVAL_STEP = {"5m": pd.Timedelta(minutes=5), "60m": pd.Timedelta(hours=1), "1h": pd.Timedelta(hours=1)}


def now_utc() -> pd.Timestamp:
    """Separat funktion så att testerna kan styra klockan."""
    return pd.Timestamp.now(tz="UTC")


def market_class(ticker: str) -> str:
    if ticker.endswith("-USD"):
        return "krypto"
    if ticker.endswith("=F") or ticker == "DX-Y.NYB":
        return "cme"
    if ticker.endswith(".ST") or ticker == "^OMX":
        return "sverige"
    return "usa_aktie"


def in_trading_hours(ticker: str, ts: pd.Timestamp | None = None) -> bool:
    ts = ts if ts is not None else now_utc()
    ts = ts.tz_localize("UTC") if ts.tzinfo is None else ts
    local = ts.tz_convert(LOCAL_TZ)
    wd, minute = local.dayofweek, local.hour * 60 + local.minute     # 0 = måndag
    kind = market_class(ticker)
    if kind == "krypto":
        return True
    if kind == "cme":
        if wd == 5:                                   # lördag
            return False
        if wd == 6:                                   # söndag: öppnar 23:00
            return minute >= 23 * 60
        if wd == 4 and minute >= 22 * 60:             # fredag: stänger 22:00
            return False
        return not (22 * 60 <= minute < 23 * 60)      # daglig paus 22–23
    if wd >= 5:
        return False
    if kind == "sverige":
        return 9 * 60 <= minute < 17 * 60 + 30
    return 15 * 60 + 30 <= minute < 22 * 60


def source_of(store, ticker: str, interval: str) -> str:
    v = store.kv_get(f"källa:{ticker}:{interval}")
    return (v or {}).get("kalla") or "okänd"


def bar_age(store, ticker: str, interval: str, now: pd.Timestamp | None = None) -> dict:
    """Ålder på senaste stapeln räknat från stapelns sluttid (start + intervall)."""
    now = now if now is not None else now_utc()
    last = store.last_bar_ts(ticker, interval)
    if not last:
        return {"ticker": ticker, "interval": interval, "senaste_stapel": None, "minuter": None,
                "kalla": source_of(store, ticker, interval)}
    end = pd.Timestamp(last) + INTERVAL_STEP.get(interval, pd.Timedelta(0))
    end = end.tz_localize("UTC") if end.tzinfo is None else end
    return {"ticker": ticker, "interval": interval, "senaste_stapel": last,
            "minuter": max(0.0, (now - end).total_seconds() / 60), "kalla": source_of(store, ticker, interval)}


def age_text(minutes: float | None) -> str:
    if minutes is None:
        return "saknas"
    if minutes < 120:
        return f"{minutes:.0f} min"
    if minutes < 48 * 60:
        return f"{minutes / 60:.1f} h".replace(".", ",")
    return f"{minutes / 1440:.0f} dygn"


def stale_objection(store, tickers: list[str], interval: str, max_minutes: float,
                    now: pd.Timestamp | None = None) -> str | None:
    """Text för en HÅRD invändning om någon av symbolerna (instrument + SMT-par) har för gammal data
    under handelstid. Utanför handelstid: None."""
    now = now if now is not None else now_utc()
    bad = []
    for t in dict.fromkeys(x for x in tickers if x):
        if not in_trading_hours(t, now):
            continue
        a = bar_age(store, t, interval, now)
        if a["minuter"] is None or a["minuter"] > max_minutes:
            bad.append(a)
    if not bad:
        return None
    worst = max(bad, key=lambda a: float("inf") if a["minuter"] is None else a["minuter"])
    m = worst["minuter"]
    if interval in ("1m", "5m"):
        label, age = "Intradagsdata", (f"{m:.0f} min" if m is not None else None)
    else:
        label, age = f"Timdata ({interval})", (f"{m / 60:.1f} h".replace(".", ",") if m is not None else None)
    src = f"källa: {worst['kalla']}" + (f", {worst['ticker']}" if len(tickers) > 1 else "")
    if age is None:
        return f"{label} saknas ({src}) – signalen kan inte användas"
    return f"{label} är {age} gammal ({src}) – signalen kan inte användas"


def data_status(store, tickers: list[str], interval: str = "5m", now: pd.Timestamp | None = None) -> list[dict]:
    """Ålder och källa per symbol för terminalens Datastatus (grön < 30 min, gul 30–120, röd äldre)."""
    now = now if now is not None else now_utc()
    rows = []
    for t in tickers:
        a = bar_age(store, t, interval, now)
        m = a["minuter"]
        a["farg"] = "rod" if m is None or m > 120 else "gul" if m >= 30 else "gron"
        a["handelstid"] = in_trading_hours(t, now)
        a["alder_text"] = age_text(m)
        rows.append(a)
    return rows
