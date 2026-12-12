"""Händelsestudier: hur instrumenten historiskt rörde sig kring CPI, NFP, FOMC och kvartalsrapporter.

Händelsedatum kommer från events-tabellen (FRED/config för makro, yfinance för rapporter).
Mått per händelse (dagliga stängningar):
  * samma dag:  stängning reaktionsdagen mot stängningen dagen före
  * nästa dag:  stängning dagen efter mot reaktionsdagen
  * 5 dagar:    stängning 5 handelsdagar efter reaktionsdagen mot stängningen dagen före
Reaktionsdag: makro = publiceringsdagen. Rapporter publiceras oftast efter stängning: klockslag efter 16:00
New York-tid → nästa handelsdag; okänt klockslag (00:00) → nästa handelsdag (försiktigt antagande).
Räntor (DGS10) mäts i procentenheter. Allt är historik, inte förutsägelser.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from analysis.market_data import change, is_rate, series_of

MIN_N = 8
MACRO_EVENTS = ("CPI", "NFP", "FOMC")
EVENT_INSTRUMENTS = ("NQ=F", "ES=F", "GC=F", "DX-Y.NYB", "DGS10")
NY = "America/New_York"
HORIZONS = {"samma_dag": "Samma dag", "nasta_dag": "Nästa dag", "fem_dagar": "5 dagar"}


def _reaction_day(ts: pd.Timestamp, idx: pd.DatetimeIndex, earnings: bool) -> int | None:
    t = pd.Timestamp(ts)
    t = t.tz_localize("UTC") if t.tzinfo is None else t
    local = t.tz_convert(NY)
    day = local.tz_localize(None).normalize()
    if earnings and (local.hour >= 16 or (local.hour == 0 and local.minute == 0)):
        day = day + pd.Timedelta(days=1)
    pos = idx.searchsorted(day)                 # första handelsdag på eller efter dagen
    return int(pos) if pos < len(idx) else None


def reactions(s: pd.Series, event_ts, rate: bool, earnings: bool = False,
              now: pd.Timestamp | None = None) -> pd.DataFrame:
    """En rad per (passerad) händelse med rörelse samma dag, nästa dag och 5 dagar."""
    rows = []
    if len(s) < 10:
        return pd.DataFrame(columns=["datum", *HORIZONS])
    now = pd.Timestamp(now or pd.Timestamp.now(tz="UTC"))
    now = now.tz_localize("UTC") if now.tzinfo is None else now
    idx, v = s.index, s.to_numpy(dtype=float)
    for ts in event_ts:
        t = pd.Timestamp(ts)
        t = t.tz_localize("UTC") if t.tzinfo is None else t
        if t > now:
            continue
        i = _reaction_day(t, idx, earnings)
        if i is None or i < 1:
            continue
        r = {"datum": idx[i], "samma_dag": change(s, v[i - 1], v[i], rate),
             "nasta_dag": change(s, v[i], v[i + 1], rate) if i + 1 < len(v) else None,
             "fem_dagar": change(s, v[i - 1], v[i + 5], rate) if i + 5 < len(v) else None}
        rows.append(r)
    return pd.DataFrame(rows, columns=["datum", *HORIZONS]).drop_duplicates("datum")


def summarize(df: pd.DataFrame) -> dict:
    out = {"n": int(len(df)), "period": (f"{df['datum'].min():%Y-%m-%d} – {df['datum'].max():%Y-%m-%d}"
                                         if len(df) else "saknas"), "for_lite": len(df) < MIN_N}
    for k in HORIZONS:
        x = pd.to_numeric(df[k], errors="coerce").dropna() if len(df) else pd.Series(dtype=float)
        if x.empty:
            out[k] = {"n": 0, "median": None, "spridning": None, "andel_upp": None, "storsta": None,
                      "storsta_datum": None}
            continue
        j = x.abs().idxmax()
        out[k] = {"n": int(len(x)), "median": float(x.median()),
                  "spridning": float(x.std()) if len(x) > 1 else None,
                  "andel_upp": float((x > 0).mean()), "storsta": float(x.loc[j]),
                  "storsta_datum": f"{df.loc[j, 'datum']:%Y-%m-%d}"}
    return out


def event_reaction(store, sym: str, kind: str, now: pd.Timestamp | None = None) -> dict:
    ev = store.get_events([kind])
    s = series_of(store, sym)
    df = reactions(s, list(ev["ts"]) if not ev.empty else [], is_rate(sym), kind.startswith("RAPPORT "), now)
    return {"ticker": sym, "handelse": kind, "ranta": is_rate(sym), **summarize(df),
            "senaste": [{"datum": f"{r.datum:%Y-%m-%d}", "samma_dag": r.samma_dag} for r in df.tail(6).itertuples()]}


def macro_event_study(store, instruments=EVENT_INSTRUMENTS, events=MACRO_EVENTS, now=None) -> list[dict]:
    return [event_reaction(store, t, k, now) for k in events for t in instruments]


def earnings_study(store, tickers, now=None) -> list[dict]:
    """Mag7:s reaktion på egna kvartalsrapporter (events "RAPPORT <ticker>")."""
    return [event_reaction(store, t, f"RAPPORT {t}", now) for t in tickers]


def finite(x) -> bool:
    return x is not None and np.isfinite(x)
