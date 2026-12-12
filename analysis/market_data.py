"""Gemensamma uppslag för agent 01, 03 och 05: makroserier och indikatorinstrument."""
from __future__ import annotations

import numpy as np
import pandas as pd

from core.storage import Storage
from strategy.base import MarketContext

INDICATOR_SYMBOLS = ("^VIX", "DX-Y.NYB", "^GSPC", "^NDX", "^OMX")


def load_macro(store: Storage) -> dict[str, pd.Series]:
    meta = store.list_series()
    return {r.series_id: store.get_series(r.source, r.series_id) for r in meta.itertuples()}


def load_indicators(store: Storage) -> dict[str, pd.Series]:
    out = {}
    for sym in INDICATOR_SYMBOLS:
        px = store.get_prices(sym)
        if not px.empty:
            out[sym] = px["close"]
    return out


def market_context(store: Storage, symbol: str = "", kind: str = "",
                   macro: dict | None = None, indicators: dict | None = None) -> MarketContext:
    return MarketContext(macro=macro if macro is not None else load_macro(store),
                         indicators=indicators if indicators is not None else load_indicators(store),
                         symbol=symbol, kind=kind)


def close_of(px: pd.DataFrame) -> pd.Series:
    return px["adj_close"].fillna(px["close"]).astype(float)


# ---------------------------------------------------------------- fokusinstrument (kurser och räntor)
RATE_SERIES = {"DGS10", "DGS2", "DGS5", "DGS30", "DGS3MO", "DFEDTARU", "DFEDTARL", "T10Y2Y"}
FOCUS_DEFAULT = ["NQ=F", "ES=F", "AAPL", "MSFT", "GOOGL", "AMZN", "NVDA", "META", "TSLA", "GC=F", "CL=F",
                 "BTC-USD", "^OMX", "DX-Y.NYB", "DGS10"]


def is_rate(sym: str) -> bool:
    return sym in RATE_SERIES


def series_of(store: Storage, sym: str) -> pd.Series:
    """Daglig serie för ett fokusinstrument: justerad stängning för kurser, nivå i procent för räntor.
    Tom serie om data saknas. Index utan tidszon, sorterat."""
    if is_rate(sym):
        meta = store.list_series()
        src = meta.loc[meta["series_id"] == sym, "source"] if not meta.empty else []
        if len(src) == 0:
            return pd.Series(dtype=float, name=sym)
        s = store.get_series(src.iloc[0], sym).dropna().astype(float)
    else:
        px = store.get_prices(sym)
        if px.empty:
            return pd.Series(dtype=float, name=sym)
        s = close_of(px).dropna()
    s.index = pd.DatetimeIndex(s.index).tz_localize(None) if getattr(s.index, "tz", None) else pd.DatetimeIndex(s.index)
    s = s[~s.index.duplicated(keep="last")].sort_index()
    s.name = sym
    return s


def change(s: pd.Series, a, b, rate: bool) -> float | None:
    """Förändring från a till b: andel för kurser, procentenheter för räntor."""
    if a is None or b is None or not np.isfinite(a) or not np.isfinite(b) or (not rate and a == 0):
        return None
    return float(b - a) if rate else float(b / a - 1)


def returns(s: pd.Series, rate: bool) -> pd.Series:
    return (s.diff() if rate else s.pct_change()).dropna()


def focus_list(cfg) -> list[str]:
    return list(cfg.get_path("reports.fokus", FOCUS_DEFAULT) or FOCUS_DEFAULT)
