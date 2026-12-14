"""STRATEGI 6 – Statistisk (agent 05), framtagen ur 20 års dagsdata med låsta regler.

Reglerna valdes på 2005–2018 och utvärderades på 2019–2026 (data som inte användes vid valet).

Del A – Rekyl i trend (hög träffsäkerhet), NQ och ES, bara köp:
  * Huvudtrend upp: stängning över 200-dagars glidande medelvärde.
  * Kort rekyl: RSI(2) under 10 vid stängning.
  * Entry nästa dags öppning. Stopp 2,5 × ATR(10). Exit nästa öppning efter en stängning över
    5-dagars medelvärdet, eller efter högst 10 dagar.
  Utfall 2019–2026: 148 affärer, 73 % träffsäkerhet, +0,14 R per affär (små, täta vinster).

Del B – Trendswing (högre R), NQ, ES, GC, SI, CL, köp och sälj:
  * Trend: 50-dagars medel över 200-dagars och stängning över 50-dagars (köp) – spegelvänt för sälj.
  * Entry nästa dags öppning efter en stängning över 55-dagarshögsta (köp) / under 55-dagarslägsta (sälj).
  * Stopp 2 × ATR(20), som sedan följer 20-dagarslägsta (köp) / -högsta (sälj). Inget fast mål –
    vinnarna får löpa.
  Utfall 2019–2026: 110 affärer, 40 % träffsäkerhet, +0,62 R per affär, snittvinst 2,8 R.

Makro (KPI/NFP/FOMC, VIX, dollarn) testades som filter men förbättrade inte resultatet 2005–2018 och
används därför inte i reglerna – kommande högvolatila nyheter och VIX visas som upplysning i skälen.

Ingen framtidsläcka: signalen bygger på stängningen dag t, handeln sker på öppningen dag t+1.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from core.storage import Storage

SPLIT = pd.Timestamp("2019-01-01")


def rsi(c: pd.Series, n: int) -> pd.Series:
    d = c.diff()
    up = d.clip(lower=0).ewm(alpha=1 / n, adjust=False).mean()
    dn = (-d.clip(upper=0)).ewm(alpha=1 / n, adjust=False).mean()
    return 100 - 100 / (1 + up / dn)


def atr(d: pd.DataFrame, n: int) -> pd.Series:
    tr = pd.concat([d["high"] - d["low"], (d["high"] - d["close"].shift()).abs(),
                    (d["low"] - d["close"].shift()).abs()], axis=1).max(axis=1)
    return tr.rolling(n).mean()


def _daily(store: Storage, symbol: str) -> pd.DataFrame:
    px = store.get_prices(symbol)
    if px.empty:
        return px
    d = px[["open", "high", "low", "close"]].astype(float).dropna()
    d.index = pd.DatetimeIndex(d.index)
    return d


def rekyl(d: pd.DataFrame, p: dict) -> tuple[list[dict], dict | None]:
    """Del A. Returnerar (avslutade + ev. öppen affär, signal för nästa öppning eller None)."""
    c = d["close"]
    s200, s5 = c.rolling(int(p.get("trend_days", 200))).mean(), c.rolling(5).mean()
    r2, a = rsi(c, 2), atr(d, 10)
    lo_rsi, stop_atr, max_days = float(p.get("rsi_entry", 10)), float(p.get("stop_atr_a", 2.5)), int(p.get("max_days_a", 10))
    o, h, l, cl, idx = d["open"].to_numpy(), d["high"].to_numpy(), d["low"].to_numpy(), c.to_numpy(), d.index
    trades: list[dict] = []
    i, n = 200, len(d)
    while i < n:
        if not (cl[i] > s200.iloc[i] and r2.iloc[i] < lo_rsi) or np.isnan(a.iloc[i]):
            i += 1
            continue
        if i + 1 >= n:                                           # signal i dag → entry nästa öppning
            return trades, {"riktning": 1, "entry": cl[i], "stop": cl[i] - stop_atr * a.iloc[i], "mal": s5.iloc[i],
                            "signal": idx[i], "rsi2": r2.iloc[i], "sma200": s200.iloc[i]}
        e = o[i + 1]
        stop = e - stop_atr * a.iloc[i]
        t = {"riktning": 1, "entry_ts": idx[i + 1], "entry": e, "stop": stop, "mal": s5.iloc[i]}
        j = i + 1
        while j < n:
            if l[j] <= stop:
                t.update(exit_ts=idx[j], exit=stop, utgang="stopp")
                break
            if cl[j] > s5.iloc[j] or j - i >= max_days:
                if j + 1 < n:
                    t.update(exit_ts=idx[j + 1], exit=o[j + 1], utgang="mål" if cl[j] > s5.iloc[j] else "tid")
                else:
                    t.update(utgang_nasta="stängs vid nästa öppning")
                break
            j += 1
        trades.append(t)
        if "exit" not in t:
            return trades, None
        i = j + 1
    return trades, None


def trendswing(d: pd.DataFrame, p: dict) -> tuple[list[dict], dict | None]:
    """Del B. Returnerar (avslutade + ev. öppen affär med aktuellt följande stopp, signal eller None)."""
    c = d["close"]
    s50, s200 = c.rolling(50).mean(), c.rolling(200).mean()
    brk, trail, stop_atr = int(p.get("breakout_days", 55)), int(p.get("trail_days", 20)), float(p.get("stop_atr_b", 2.0))
    a = atr(d, 20)
    hi, lo = d["high"].rolling(brk).max().shift(1), d["low"].rolling(brk).min().shift(1)
    th, tl = d["high"].rolling(trail).max(), d["low"].rolling(trail).min()
    o, h, l, cl, idx = d["open"].to_numpy(), d["high"].to_numpy(), d["low"].to_numpy(), c.to_numpy(), d.index
    trades: list[dict] = []
    i, n = 200, len(d)
    while i < n:
        sig = 1 if (cl[i] > hi.iloc[i] and s50.iloc[i] > s200.iloc[i] and cl[i] > s50.iloc[i]) else \
            -1 if (cl[i] < lo.iloc[i] and s50.iloc[i] < s200.iloc[i] and cl[i] < s50.iloc[i]) else 0
        if not sig or np.isnan(a.iloc[i]):
            i += 1
            continue
        if i + 1 >= n:
            return trades, {"riktning": sig, "entry": cl[i], "stop": cl[i] - sig * stop_atr * a.iloc[i], "mal": None,
                            "signal": idx[i], "niva": hi.iloc[i] if sig > 0 else lo.iloc[i]}
        e = o[i + 1]
        stop = e - sig * stop_atr * a.iloc[i]
        t = {"riktning": sig, "entry_ts": idx[i + 1], "entry": e, "stop0": stop, "mal": None}
        j = i + 1
        while j < n:
            if (sig > 0 and l[j] <= stop) or (sig < 0 and h[j] >= stop):
                t.update(exit_ts=idx[j], exit=stop, utgang="stopp")
                break
            stop = max(stop, tl.iloc[j]) if sig > 0 else min(stop, th.iloc[j])
            j += 1
        t["stop"] = stop
        trades.append(t)
        if "exit" not in t:
            return trades, None
        i = j + 1
    return trades, None


def _r(t: dict, cost: float) -> float | None:
    if "exit" not in t:
        return None
    risk = abs(t["entry"] - t.get("stop0", t["stop"]))
    return round(((t["exit"] - t["entry"]) * t["riktning"] - cost * t["entry"] * 2) / risk, 4) if risk > 0 else None


def stats(trades: list[dict], cost: float, start: pd.Timestamp | None = None) -> dict:
    def one(ts: list[dict]) -> dict:
        r = pd.Series([x["r"] for x in ts if x.get("r") is not None], dtype=float)
        if r.empty:
            return {"antal_affarer": 0}
        w = r[r > 0]
        cum = r.cumsum()
        return {"antal_affarer": int(len(r)), "traffsakerhet": float((r > 0).mean()), "snitt_r": float(r.mean()),
                "total_r": float(r.sum()), "snittvinst_r": float(w.mean()) if len(w) else 0.0,
                "max_drawdown_r": float((cum - cum.cummax()).min()),
                "profit_factor": float(w.sum() / -r[r < 0].sum()) if (r < 0).any() else None}
    for t in trades:
        t["r"] = _r(t, cost)
    out = {"alla": one(trades), "is": one([t for t in trades if t["entry_ts"] < SPLIT]),
           "oos": one([t for t in trades if t["entry_ts"] >= SPLIT])}
    if start is not None:
        out["framat"] = one([t for t in trades if t["entry_ts"] >= start])
    return out


class Strategi6Statistisk:
    name = "s6_statistisk"
    description = "Statistisk (agent 05): rekyl i trend (NQ/ES, hög träffsäkerhet) och trendswing (högre R)"

    def __init__(self, params: dict):
        self.p = params

    def parts_for(self, symbol: str) -> list[str]:
        out = []
        if symbol in self.p.get("rekyl_instruments", ["NQ=F", "ES=F"]):
            out.append("rekyl")
        if symbol in self.p.get("trend_instruments", ["NQ=F", "ES=F", "GC=F", "SI=F", "CL=F"]):
            out.append("trend")
        return out

    def evaluate(self, store: Storage, symbol: str) -> list[dict]:
        d = _daily(store, symbol)
        if len(d) < 260:
            return []
        cost = float(self.p.get("cost_pct", 0.0002))
        start = pd.Timestamp(self.p.get("forward_start", "2026-12-15"))
        out = []
        for part in self.parts_for(symbol):
            trades, sig = (rekyl if part == "rekyl" else trendswing)(d, self.p)
            st = stats(trades, cost, start)
            open_t = trades[-1] if trades and "exit" not in trades[-1] else None
            out.append({"del": part, "tidsram": "1d rekyl" if part == "rekyl" else "1d trend",
                        "historik_dagar": int((d.index[-1] - d.index[0]).days), "stats": st, "signal": sig,
                        "oppen": open_t, "senaste_kurs": float(d["close"].iloc[-1]), "data_till": str(d.index[-1].date()),
                        "senaste_affarer": [{k: (str(v) if isinstance(v, pd.Timestamp) else v) for k, v in t.items()}
                                            for t in trades[-8:]]})
        return out
