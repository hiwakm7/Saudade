"""STRATEGI 4 – Agent 05:s egen regimstrategi (dagsdata).

Agent 05 väger ihop allt systemet samlar in till ett läge per instrument och dag:

  Trend        stängning över/under 200-dagars glidande medelvärde
  Momentum     avkastning senaste 63 handelsdagarna (±1 % räknas som neutralt)
  Riskaptit    VIX-nivå och 20-dagars riktning (aktier, krypto, olja ↔ guld omvänt)
  Räntor       USA 10 år, förändring 20 dagar (stigande räntor = motvind för aktier, guld, krypto)
  Dollarn      DXY, förändring 20 dagar (stark dollar = motvind för guld, olja, krypto)
  Säsong       kalendermånadens historik – bara år FÖRE det aktuella året
  Prognoser    interna institutionella vyer (tabellen outlook_views) som gällde den dagen:
               direkta vyer på instrumentet och makrovyer (räntor, Fed, dollarn) översatta
               till instrumentets klass. En vy räknas först dagen EFTER publiceringen och
               bara fram till horisonten. Källornas namn och innehåll visas aldrig.

Varje del ger −1, 0 eller +1. Summan styr positionen med hysteres: in vid ±entry_score,
ut när summan går till 0 eller förbi. Kort position bara för terminer och krypto.

Ingen framtidsläcka: allt för dag t bygger på data till och med stängning t, och
backtestet handlar på nästa dags kurs (strategy/backtester.py förskjuter positionen).
Prognosfaktorn har bara några månaders historik – backtestet visas därför både med och
utan den, så att det framgår vad den faktiskt har bidragit med.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from .base import MarketContext, Strategy

EQUITY = {"NQ=F", "ES=F", "QQQ", "SPY", "^OMX", "^GSPC", "^NDX", "AAPL", "MSFT", "GOOGL", "AMZN", "NVDA",
          "META", "TSLA"}
GOLD = {"GC=F", "SI=F"}
OIL = {"CL=F", "BZ=F"}
CRYPTO = {"BTC-USD", "ETH-USD"}
SHORTABLE = {"NQ=F", "ES=F", "GC=F", "SI=F", "CL=F", "BZ=F", "BTC-USD", "ETH-USD"}
# direkta vyer på närliggande underliggande räknas för instrumentet
DIRECT = {"ES=F": {"ES=F", "^GSPC", "SPY"}, "SPY": {"ES=F", "^GSPC", "SPY"},
          "NQ=F": {"NQ=F", "^NDX", "QQQ"}, "QQQ": {"NQ=F", "^NDX", "QQQ"},
          "CL=F": {"CL=F", "BZ=F"}, "BZ=F": {"CL=F", "BZ=F"}, "SI=F": {"SI=F"}}
# makrovyer: vyns riktning (UPP=+1) gånger tecknet nedan = bidrag till klassen
MACRO_MAP = {
    "DGS10": {"aktie": -1, "guld": -1, "krypto": -1},
    "DFEDTARU": {"aktie": -1, "guld": -1, "krypto": -1},
    "DX-Y.NYB": {"guld": -1, "olja": -1, "krypto": -1},
}
DIR = {"UPP": 1, "NED": -1, "NEUTRAL": 0}
FACTORS = ("Trend", "Momentum", "Riskaptit", "Räntor", "Dollarn", "Säsong", "Prognoser")


def asset_kind(sym: str) -> str:
    if sym in GOLD:
        return "guld"
    if sym in OIL:
        return "olja"
    if sym in CRYPTO:
        return "krypto"
    return "aktie"


def _on(s: pd.Series | None, idx: pd.DatetimeIndex) -> pd.Series:
    """Serien på instrumentets datum, bara med värden som var kända då (framåtfyllt, aldrig bakåt)."""
    if s is None or len(s) == 0:
        return pd.Series(np.nan, index=idx)
    s = s.astype(float).copy()
    s.index = pd.DatetimeIndex(s.index).tz_localize(None) if getattr(s.index, "tz", None) else pd.DatetimeIndex(s.index)
    s = s[~s.index.duplicated(keep="last")].sort_index()
    return s.reindex(s.index.union(idx)).ffill().reindex(idx)


def seasonal_factor(close: pd.Series, min_years: int = 5) -> pd.Series:
    """+1/−1 om kalendermånaden historiskt (bara tidigare år) varit klart stark/svag."""
    m = close.resample("ME").last().pct_change().dropna()
    out = pd.Series(0.0, index=close.index)
    if m.empty:
        return out
    by = pd.DataFrame({"y": m.index.year, "mo": m.index.month, "r": m.values})
    score = {}
    for y in sorted(set(close.index.year)):
        prev = by[by["y"] < y]
        for mo, g in prev.groupby("mo"):
            if len(g) >= min_years:
                mean, hit = g["r"].mean(), (g["r"] > 0).mean()
                score[(y, mo)] = 1.0 if mean > 0.01 and hit >= 0.6 else -1.0 if mean < -0.01 and hit <= 0.4 else 0.0
    keys = list(zip(close.index.year, close.index.month))
    return pd.Series([score.get(k, 0.0) for k in keys], index=close.index)


def outlook_factor(views: pd.DataFrame | None, sym: str, idx: pd.DatetimeIndex, min_abs: float = 0.34) -> pd.Series:
    """Medelriktning för vyer som gällde dag t (publicerad < t ≤ horisont_slut), som −1/0/+1."""
    out = pd.Series(0.0, index=idx)
    if views is None or views.empty:
        return out
    kind, direct = asset_kind(sym), DIRECT.get(sym, {sym})
    tot, n = np.zeros(len(idx)), np.zeros(len(idx))
    for v in views.itertuples():
        d = DIR.get(str(v.riktning).upper(), 0)
        if v.tillgang in direct:
            c = d
        elif v.tillgang in MACRO_MAP and kind in MACRO_MAP[v.tillgang]:
            c = d * MACRO_MAP[v.tillgang][kind]
        else:
            continue
        start, end = pd.Timestamp(v.publicerad), pd.Timestamp(v.horisont_slut)
        mask = (idx > start) & (idx <= end)
        tot[mask] += c
        n[mask] += 1
    mean = np.divide(tot, n, out=np.zeros_like(tot), where=n > 0)
    return pd.Series(np.where(mean >= min_abs, 1.0, np.where(mean <= -min_abs, -1.0, 0.0)), index=idx)


class Strategi4Regim(Strategy):
    name = "s4_regim"
    description = "Agent 05:s egen regimstrategi: trend, momentum, riskaptit, räntor, dollarn, säsong och prognoser"

    def __init__(self, views: pd.DataFrame | None = None, use_outlooks: bool = True, **params):
        super().__init__(**params)
        self.views, self.use_outlooks = views, use_outlooks

    def factors(self, px: pd.DataFrame, mctx: MarketContext) -> pd.DataFrame:
        close = px["adj_close"].fillna(px["close"]).astype(float)
        idx = close.index
        kind = asset_kind(mctx.symbol)
        p = self.params
        f = pd.DataFrame(index=idx)
        sma = close.rolling(int(p.get("trend_days", 200)), min_periods=int(p.get("trend_days", 200))).mean()
        f["Trend"] = np.where(sma.isna(), 0.0, np.where(close > sma, 1.0, -1.0))
        mom = close.pct_change(int(p.get("momentum_days", 63)))
        f["Momentum"] = np.where(mom > 0.01, 1.0, np.where(mom < -0.01, -1.0, 0.0))

        vix = _on(mctx.indicators.get("^VIX"), idx)
        vchg = vix - vix.shift(20)
        calm = (vix < p.get("vix_calm", 20)) & (vchg <= 0)
        stress = (vix > p.get("vix_stress", 25)) & (vchg > 0)
        risk = np.where(calm, 1.0, np.where(stress, -1.0, 0.0))
        f["Riskaptit"] = -risk if kind == "guld" else risk

        y10 = _on(mctx.macro.get("DGS10"), idx)
        ych = y10 - y10.shift(20)
        lim = p.get("rate_change_pp", 0.25)
        rate = np.where(ych > lim, -1.0, np.where(ych < -lim, 1.0, 0.0))
        f["Räntor"] = 0.0 if kind == "olja" else rate

        dxy = _on(mctx.indicators.get("DX-Y.NYB"), idx)
        dch = dxy / dxy.shift(20) - 1
        dl = p.get("dollar_change_pct", 0.02)
        dol = np.where(dch > dl, -1.0, np.where(dch < -dl, 1.0, 0.0))
        f["Dollarn"] = 0.0 if kind == "aktie" else dol

        f["Säsong"] = seasonal_factor(close, int(p.get("season_min_years", 5)))
        f["Prognoser"] = outlook_factor(self.views, mctx.symbol, idx) if self.use_outlooks else 0.0
        return f.fillna(0.0)

    def generate_positions(self, px: pd.DataFrame, mctx: MarketContext) -> pd.Series:
        score = self.factors(px, mctx).sum(axis=1)
        entry = float(self.params.get("entry_score", 3))
        short = bool(self.params.get("allow_short", True)) and mctx.symbol in SHORTABLE
        pos, cur = [], 0.0
        for s in score.to_numpy():
            if cur > 0 and s <= 0:
                cur = 0.0
            elif cur < 0 and s >= 0:
                cur = 0.0
            if cur == 0:
                if s >= entry:
                    cur = 1.0
                elif s <= -entry and short:
                    cur = -1.0
            pos.append(cur)
        return pd.Series(pos, index=px.index)

    def explain(self, px: pd.DataFrame, mctx: MarketContext) -> list[str]:
        f = self.factors(px, mctx).iloc[-1]
        word = {1.0: "stödjer köp", -1.0: "stödjer sälj", 0.0: "neutral"}
        out = [f"{k}: {word.get(float(f[k]), 'neutral')}" for k in FACTORS if k != "Prognoser"]
        if self.use_outlooks:   # bara riktningen – källor och innehåll är interna
            out.append(f"Intern prognosbild: {word.get(float(f['Prognoser']), 'neutral')}")
        out.append(f"Summa {int(f.sum()):+d} av ±{len(FACTORS)} (in vid ±{int(self.params.get('entry_score', 3))})")
        return out


def atr(px: pd.DataFrame, n: int = 14) -> float | None:
    h, l, c = px["high"].astype(float), px["low"].astype(float), px["close"].astype(float)
    tr = pd.concat([h - l, (h - c.shift()).abs(), (l - c.shift()).abs()], axis=1).max(axis=1)
    v = tr.rolling(n).mean().iloc[-1]
    return float(v) if pd.notna(v) and v > 0 else None
