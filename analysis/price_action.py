"""Price action på dagsnivå + vad strategierna ser just nu.

* Trendstruktur: de två senaste svängtopparna och -bottnarna (fraktaler, ±3 dagar) senaste ~6 månaderna
* ATR 14 dagar, dagens och veckans range, gap mot föregående stängning
* Läget mot föregående dags/veckas/månads högsta och lägsta
* Orörda likviditetsnivåer och väntande setups från strategi 1:s motor (5m), samma som i terminalen
* Strategiernas läge: svep under perioden, BEVAKA-triggers och facit per strategi
Strategireglerna anropas bara – de ändras inte.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from analysis.market_data import is_rate, series_of


def _ohlc(store, sym: str) -> pd.DataFrame:
    if is_rate(sym):
        s = series_of(store, sym)
        return pd.DataFrame({"open": s.shift(1), "high": s, "low": s, "close": s}).dropna()
    px = store.get_prices(sym)
    if px.empty:
        return px
    d = px[["open", "high", "low", "close"]].dropna().astype(float)
    d.index = pd.DatetimeIndex(d.index)
    return d


def pivots(d: pd.DataFrame, w: int = 3, lookback: int = 126) -> tuple[list, list]:
    x = d.iloc[-lookback:]
    hi, lo = x["high"].to_numpy(), x["low"].to_numpy()
    highs, lows = [], []
    for i in range(w, len(x) - w):
        if hi[i] == hi[i - w:i + w + 1].max():
            highs.append((x.index[i], float(hi[i])))
        if lo[i] == lo[i - w:i + w + 1].min():
            lows.append((x.index[i], float(lo[i])))
    return highs, lows


def trend_structure(d: pd.DataFrame) -> dict:
    highs, lows = pivots(d)
    if len(highs) < 2 or len(lows) < 2:
        return {"struktur": "för lite data", "toppar": [], "bottnar": []}
    hh, hl = highs[-1][1] > highs[-2][1], lows[-1][1] > lows[-2][1]
    text = ("högre toppar och högre bottnar (upptrend)" if hh and hl else
            "lägre toppar och lägre bottnar (nedtrend)" if not hh and not hl else
            "högre toppar men lägre bottnar (vidgande)" if hh else "lägre toppar men högre bottnar (sammandragning)")
    f = lambda pts: [{"datum": f"{t:%Y-%m-%d}", "pris": p} for t, p in pts[-2:]]   # noqa: E731
    return {"struktur": text, "upptrend": hh and hl, "nedtrend": (not hh) and (not hl),
            "toppar": f(highs), "bottnar": f(lows)}


def atr(d: pd.DataFrame, n: int = 14) -> float | None:
    if len(d) < n + 1:
        return None
    pc = d["close"].shift(1)
    tr = pd.concat([d["high"] - d["low"], (d["high"] - pc).abs(), (d["low"] - pc).abs()], axis=1).max(axis=1)
    return float(tr.iloc[-n:].mean())


def _period_hl(d: pd.DataFrame, rule: str) -> dict | None:
    """Högsta/lägsta för föregående AVSLUTADE dag/vecka/månad."""
    if rule == "D":
        if len(d) < 2:
            return None
        prev = d.iloc[[-2]]
    else:
        g = d.resample(rule).agg({"high": "max", "low": "min"}).dropna()
        if len(g) < 2:
            return None
        prev = g.iloc[[-2]]
    return {"hog": float(prev["high"].iloc[0]), "lag": float(prev["low"].iloc[0]), "period": f"{prev.index[0]:%Y-%m-%d}"}


def position(price: float, hl: dict | None) -> str:
    if not hl:
        return "saknas"
    return "över högsta" if price > hl["hog"] else "under lägsta" if price < hl["lag"] else "inom intervallet"


def price_action(store, sym: str) -> dict:
    d = _ohlc(store, sym)
    out = {"ticker": sym, "ranta": is_rate(sym), "dagar": int(len(d))}
    if len(d) < 30:
        return {**out, "saknas": True}
    last = float(d["close"].iloc[-1])
    a = atr(d)
    wk = d.iloc[-5:]
    out.update({
        "senaste": last, "datum": f"{d.index[-1]:%Y-%m-%d}",
        "trend": trend_structure(d), "atr14": a, "atr_andel": (a / last) if a and not is_rate(sym) and last else None,
        "range_dag": float(d["high"].iloc[-1] - d["low"].iloc[-1]),
        "range_vecka": float(wk["high"].max() - wk["low"].min()),
        "gap": float(d["open"].iloc[-1] - d["close"].iloc[-2]),
        "gap_andel": (float(d["open"].iloc[-1] / d["close"].iloc[-2] - 1) if not is_rate(sym) else None),
        "niva": {}})
    for key, rule, name in (("dag", "D", "Föregående dag"), ("vecka", "W-FRI", "Föregående vecka"),
                            ("manad", "ME", "Föregående månad")):
        hl = _period_hl(d, rule)
        out["niva"][key] = {"namn": name, **(hl or {}), "lage": position(last, hl)}
    return out


def strategy_view(store, cfg, signals: list[dict], sym: str, since: pd.Timestamp) -> dict:
    """Vad strategierna ser för instrumentet: status, triggers, svep i perioden, facit och orörda nivåer."""
    from analysis.market_story import s1_levels
    rows, sweeps = [], []
    for s in signals:
        if s.get("ticker") != sym:
            continue
        r = s.get("_risk", {})
        trig = [x.split(": ", 1)[1] for x in s.get("skal", []) if x.startswith("Väntar på trigger")]
        rows.append({"strategi": s.get("strategi"), "tidsram": s.get("tidsram"), "status": s.get("status"),
                     "forslag": r.get("slutligt_forslag") or s.get("action"), "beslut": r.get("beslut"),
                     "trigger": trig[0] if trig else None,
                     "bt_affarer": (s.get("backtest") or {}).get("antal_affarer"),
                     "bt_traff": (s.get("backtest") or {}).get("traffsakerhet"),
                     "bt_snitt_r": (s.get("backtest") or {}).get("snitt_r")})
        for t in s.get("senaste_affarer", []) or []:
            ts = pd.Timestamp(t.get("sweep_ts")) if t.get("sweep_ts") else None
            if ts is not None:
                ts = ts.tz_localize("UTC") if ts.tzinfo is None else ts
                if ts >= since:
                    sweeps.append({"strategi": s.get("strategi"), "tid": str(ts), "niva": t.get("level"),
                                   "riktning": "LÅNG" if t.get("direction", 0) > 0 else "KORT", "r": t.get("r")})
    j = store.journal()
    facit = {}
    if not j.empty:
        jj = j[(j["ticker"] == sym) & (j["status"] != "ÖPPEN")]
        for name, g in jj.groupby("strategy"):
            facit[name] = {"stangda": int(len(g)), "traffsakerhet": float((g["r"] > 0).mean()),
                           "snitt_r": float(g["r"].mean())}
    try:
        lv = s1_levels(store, cfg, sym)
    except Exception:  # noqa: BLE001 – nivåerna är ett tillägg
        lv = {}
    return {"ticker": sym, "signaler": rows, "svep": sweeps, "facit": facit,
            "nivaer": lv.get("nivaer", []), "vantande": lv.get("vantande", [])}


def finite(x) -> bool:
    return x is not None and np.isfinite(x)
