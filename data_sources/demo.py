"""Syntetisk data för demoläge och tester – inget nätverk krävs."""
from __future__ import annotations

import hashlib

import numpy as np
import pandas as pd


def _rng(key: str) -> np.random.Generator:
    return np.random.default_rng(int(hashlib.md5(key.encode()).hexdigest()[:8], 16))


ORIGIN = "2003-01-01"   # fast startpunkt så att inkrementell hämtning ger samma historik


def demo_prices(ticker: str, start: str = "2010-01-01") -> pd.DataFrame:
    rng = _rng(ticker)
    idx = pd.bdate_range(ORIGIN, pd.Timestamp.today().normalize())
    n = len(idx)
    # regimbyten ger trender så att en trendstrategi har något att jobba med
    regime = np.repeat(rng.choice([0.0006, -0.0004, 0.0002], size=n // 120 + 1), 120)[:n]
    ret = regime + rng.normal(0, 0.017, n)
    close = 100 * np.exp(np.cumsum(ret))
    high = close * (1 + np.abs(rng.normal(0, 0.006, n)))
    low = close * (1 - np.abs(rng.normal(0, 0.006, n)))
    open_ = np.r_[close[0], close[:-1]] * (1 + rng.normal(0, 0.003, n))
    vol = rng.integers(1e5, 5e6, n).astype(float)
    return pd.DataFrame({"open": open_, "high": high, "low": low, "close": close,
                         "adj_close": close, "volume": vol}, index=idx).loc[start:]


def demo_series(series_id: str, start: str = "2005-01-01") -> pd.Series:
    rng = _rng(series_id)
    sid = series_id.upper()
    monthly = sid in {"CPIAUCSL", "CPILFESL", "PCEPILFE", "UNRATE", "FEDFUNDS"} or sid.startswith("SE_")
    idx = pd.date_range(ORIGIN, pd.Timestamp.today(), freq="MS" if monthly else "B")
    n = len(idx)
    if sid.startswith("CPI") or sid.startswith("PCE"):
        vals = 200 * np.exp(np.cumsum(rng.normal(0.0022, 0.002, n)))
    elif "UNRATE" in sid or "ARBETSLOS" in sid:
        vals = np.clip(5 + np.cumsum(rng.normal(0, 0.15, n)), 2.5, 12)
    elif "KPIF" in sid:
        vals = np.clip(2 + np.cumsum(rng.normal(0, 0.25, n)), -1, 10)
    else:  # räntor
        level = {"DGS30": 3.5, "DGS10": 3.0, "SEGVB10YC": 2.0, "DGS5": 2.6, "DGS2": 2.2,
                 "T10Y2Y": 0.8, "T10YIE": 2.2}.get(sid, 1.5)
        steps = rng.choice([-0.25, 0, 0, 0, 0, 0.25], n) if sid in {
            "DFEDTARU", "DFEDTARL", "SECBREPOEFF"} and not monthly else rng.normal(0, 0.03, n)
        if sid in {"DFEDTARU", "DFEDTARL", "SECBREPOEFF"}:
            steps = np.where(rng.random(n) < 0.01, steps, 0)
        vals = np.clip(level + np.cumsum(steps), -0.5, 8)
    return pd.Series(vals, index=idx, name=series_id).loc[start:]


PAIR_GROUP = {"NQ=F": "idx", "ES=F": "idx", "QQQ": "idx", "SPY": "idx", "GC=F": "met", "SI=F": "met",
              "BZ=F": "oil", "CL=F": "oil", "BTC-USD": "kry", "ETH-USD": "kry"}
BASE = {"NQ=F": 21000, "ES=F": 6000, "QQQ": 520, "SPY": 600, "GC=F": 2600, "SI=F": 31, "BZ=F": 74,
        "CL=F": 70, "BTC-USD": 95000, "ETH-USD": 3500}


def demo_bars(ticker: str, interval: str = "5m", start: str | None = None) -> pd.DataFrame:
    """Korrelerade intradagsstaplar (par delar en gemensam faktor så att SMT-divergenser uppstår)."""
    step = pd.Timedelta(interval.replace("m", "min")) if interval.endswith("m") else pd.Timedelta(hours=1)
    days = 8 if step < pd.Timedelta(minutes=5) else 58 if step < pd.Timedelta(hours=1) else 700
    end = pd.Timestamp.now(tz="UTC").floor(step) - step
    idx = pd.date_range(end - pd.Timedelta(days=days), end, freq=step)
    idx = idx[idx.dayofweek < 5] if ticker not in ("BTC-USD", "ETH-USD") else idx
    n = len(idx)
    g = _rng(PAIR_GROUP.get(ticker, ticker) + interval)
    own = _rng(ticker + interval)
    scale = np.sqrt(step / pd.Timedelta(days=1)) * 0.012
    common = g.normal(0, scale, n)
    ret = 0.85 * common + 0.53 * own.normal(0, scale, n)
    close = BASE.get(ticker, 100) * np.exp(np.cumsum(ret))
    open_ = np.r_[close[0], close[:-1]]
    wick = np.abs(own.normal(0, scale * 0.8, (2, n)))
    high = np.maximum(open_, close) * (1 + wick[0])
    low = np.minimum(open_, close) * (1 - wick[1])
    df = pd.DataFrame({"open": open_, "high": high, "low": low, "close": close,
                       "volume": own.integers(100, 5000, n).astype(float)}, index=idx)
    return df if start is None else df[df.index >= pd.Timestamp(start, tz="UTC")]


def demo_events() -> dict[str, list[pd.Timestamp]]:
    """Ungefärliga datum: NFP första fredagen, KPI runt den 12:e, FOMC var sjätte vecka."""
    months = pd.date_range(pd.Timestamp.today() - pd.DateOffset(years=3), pd.Timestamp.today() + pd.DateOffset(months=2), freq="MS")
    nfp = [m + pd.Timedelta(days=(4 - m.weekday()) % 7) for m in months]
    cpi = [m + pd.Timedelta(days=11) for m in months]
    fomc = [m + pd.Timedelta(days=17) for m in months[::2]]
    tz = "America/New_York"
    return {"NFP": [pd.Timestamp(d.year, d.month, d.day, 8, 30, tz=tz) for d in nfp],
            "CPI": [pd.Timestamp(d.year, d.month, d.day, 8, 30, tz=tz) for d in cpi],
            "FOMC": [pd.Timestamp(d.year, d.month, d.day, 14, 0, tz=tz) for d in fomc]}


def demo_earnings(tickers: list[str]) -> dict[str, list[pd.Timestamp]]:
    """Påhittade men stabila rapportdatum (2–40 dagar fram) för demoläget."""
    today = pd.Timestamp.today().normalize()
    return {f"RAPPORT {t}": [(today + pd.Timedelta(days=int(_rng("rapport" + t).integers(2, 40)))).tz_localize("America/New_York")]
            for t in tickers}


def demo_earnings_history(tickers: list[str], years: int = 3) -> dict[str, list[pd.Timestamp]]:
    """Påhittade kvartalsrapporter bakåt i tiden (efter stängning, 16:05 New York) för händelsestudien."""
    out = {}
    today = pd.Timestamp.today().normalize()
    for t in tickers:
        off = int(_rng("rapporthist" + t).integers(20, 35))
        days = [q + pd.Timedelta(days=off) for q in pd.date_range(today - pd.DateOffset(years=years), today, freq="QS")]
        days = [d + pd.Timedelta(days=(0 - d.weekday()) % 7 + 1) for d in days]       # en tisdag
        out[f"RAPPORT {t}"] = [pd.Timestamp(d.year, d.month, d.day, 16, 5, tz="America/New_York")
                               for d in days if d < today]
    return out


def demo_gex(proxy: str, spot: float) -> dict:
    r = _rng("gex" + proxy)
    return {"spot": spot, "total_gex_mdr": float(r.normal(1, 2)), "call_wall": round(spot * 1.03, 2),
            "put_wall": round(spot * 0.96, 2), "gamma_flip": round(spot * 0.99, 2),
            "odte_kluster": [{"strike": round(spot, 0), "open_interest": 50000}], "regim": "positiv gamma (DEMO)"}


def demo_flow(ticker: str) -> dict:
    r = _rng("flow" + ticker)
    net = float(r.uniform(-1, 1))
    return {"antal_ovanliga": int(r.integers(0, 6)), "nettoriktning": round(net, 2),
            "riktning": "UPP" if net > 0.25 else "NED" if net < -0.25 else "NEUTRAL",
            "iv_skew_put_minus_call": round(float(r.normal(0.03, 0.02)), 3), "storsta": []}


def demo_fundamentals(ticker: str) -> dict:
    rng = _rng("f" + ticker)
    return {"pe_ttm": float(rng.uniform(8, 35)), "p_b": float(rng.uniform(1, 12)),
            "direktavkastning": float(rng.uniform(0, 0.05)), "roe": float(rng.uniform(0.05, 0.4)),
            "vinstmarginal": float(rng.uniform(0.03, 0.3)),
            "skuld_eget_kapital": float(rng.uniform(10, 200)),
            "omsattningstillvaxt": float(rng.normal(0.05, 0.08))}


DEMO_TITLES = {
    "AAPL": ["Apple beats quarterly revenue estimates on iPhone demand", "Apple unveils new AI features for iPhone",
             "Analyst raises Apple price target to $260"],
    "MSFT": ["Microsoft raises cloud revenue guidance", "Microsoft signs multiyear AI contract with US agency",
             "Microsoft invests $10 billion in new data centers"],
    "GOOGL": ["Alphabet faces DOJ antitrust ruling on search business", "Google launches new Gemini model",
              "Alphabet upgraded to buy at major bank"],
    "AMZN": ["Amazon misses profit forecast as costs rise", "Amazon announces layoffs in devices unit",
             "Amazon expands partnership with chipmaker"],
    "NVDA": ["US tightens export controls on Nvidia AI chips to China", "Nvidia beats earnings estimates, lifts outlook",
             "Nvidia supplier warns of chip supply shortage"],
    "META": ["EU fines Meta over data rules", "Meta unveils new smart glasses", "Meta CFO says capex will rise next year"],
    "TSLA": ["Tesla recalls 200,000 vehicles over software issue", "Tesla price target cut by analyst",
             "Tesla CEO says new model launch on track"],
    "NQ=F": ["Nasdaq futures fall as Treasury yields jump ahead of CPI report", "Tech stocks rise as Fed signals rate cut"],
    "ES=F": ["S&P 500 futures slip after hotter-than-expected inflation data", "Stock futures rise ahead of jobs report"],
}


def demo_news(ticker: str) -> list[dict]:
    """Syntetiska rubriker (källa DEMO) som täcker HIGH- och MID-kategorierna."""
    from .news import sentiment
    now = pd.Timestamp.now(tz="UTC")
    day = now.strftime("%Y-%m-%d")
    titles = DEMO_TITLES.get(ticker, [f"{ticker} reports quarterly results", f"Analyst upgrades {ticker}"])
    return [{"id": hashlib.sha1((ticker + t + day).encode()).hexdigest(), "ticker": ticker,
             "published": (now - pd.Timedelta(hours=1 + i * 5)).isoformat(), "title": t,
             "link": "", "source": "DEMO", "sentiment": sentiment(t)}
            for i, t in enumerate(titles)]


def demo_market_news() -> list[dict]:
    """Syntetiska marknadsrubriker (Fed + geopolitik) som sparas under ticker MARKNAD."""
    now = pd.Timestamp.now(tz="UTC")
    day = now.strftime("%Y-%m-%d")
    items = [("Federal Reserve issues FOMC statement, holds rates steady", 0.0),
             ("Missile attack escalates conflict, oil jumps", 1.0),
             ("New tariffs and sanctions announced on chip imports", 1.0)]
    return [{"id": hashlib.sha1(("MARKNAD" + t + day).encode()).hexdigest(), "ticker": "MARKNAD",
             "published": (now - pd.Timedelta(hours=2 + 3 * i)).isoformat(), "title": t, "link": "",
             "source": "DEMO", "sentiment": sev} for i, (t, sev) in enumerate(items)]
