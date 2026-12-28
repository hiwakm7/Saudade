"""Aktiekurser och nyckeltal.

Kurser:     yfinance om installerat, annars Yahoos öppna diagram-API (inofficiellt).
Nyckeltal:  yfinance om installerat; för amerikanska bolag även SEC EDGAR (officiellt, gratis).
"""
from __future__ import annotations

import logging
from contextlib import contextmanager
from datetime import datetime, timezone

import numpy as np
import pandas as pd
import requests

log = logging.getLogger("källa.marknad")
YAHOO_CHART = "https://query1.finance.yahoo.com/v8/finance/chart/{ticker}"
SEC_TICKERS = "https://www.sec.gov/files/company_tickers.json"
SEC_FACTS = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json"

try:
    import yfinance as yf  # type: ignore
except ImportError:  # pragma: no cover
    yf = None


class YahooRateLimited(RuntimeError):
    """yfinance fick 429 (Too Many Requests) – yfinance sväljer felet, så det fångas från dess logg."""


class _YfErrors(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.hits: list[str] = []

    def emit(self, record):
        msg = record.getMessage()
        if "RateLimit" in msg or "Too Many Requests" in msg or "429" in msg:
            self.hits.append(msg[:200])


@contextmanager
def yf_rate_limit_check():
    """Kastar YahooRateLimited om yfinance loggade ett 429 under blocket (yf.download returnerar då bara tomt)."""
    h = _YfErrors()
    lg = logging.getLogger("yfinance")
    lg.addHandler(h)
    try:
        yield
    finally:
        lg.removeHandler(h)
    if h.hits:
        raise YahooRateLimited(f"429 Too Many Requests från Yahoo (yfinance): {h.hits[0]}")


# ---------------------------------------------------------------- kurser
def fetch_prices(session: requests.Session, ticker: str, start: str,
                 provider: str = "auto") -> pd.DataFrame:
    if provider in ("auto", "yfinance") and yf is not None:
        with yf_rate_limit_check():
            df = yf.download(ticker, start=start, auto_adjust=False, progress=False,
                             multi_level_index=False)
        if not df.empty:
            df = df.rename(columns=str.lower).rename(columns={"adj close": "adj_close"})
            df.index = pd.to_datetime(df.index).tz_localize(None)
            return df[["open", "high", "low", "close", "adj_close", "volume"]]
        if provider == "yfinance":
            raise RuntimeError(f"yfinance gav ingen data för {ticker}")
    return _fetch_yahoo_chart(session, ticker, start)


def fetch_prices_batch(tickers: list[str], period: str = "1mo") -> dict[str, pd.DataFrame]:
    """Snabb uppdatering av många symboler i ett anrop (kräver yfinance)."""
    if yf is None or not tickers:
        return {}
    with yf_rate_limit_check():
        raw = yf.download(tickers, period=period, auto_adjust=False, progress=False, group_by="ticker", threads=True)
    out = {}
    for t in tickers:
        try:
            df = raw[t] if len(tickers) > 1 else raw
        except KeyError:
            continue
        df = df.rename(columns=str.lower).rename(columns={"adj close": "adj_close"}).dropna(subset=["close"])
        if not df.empty:
            df.index = pd.to_datetime(df.index).tz_localize(None)
            out[t] = df[["open", "high", "low", "close", "adj_close", "volume"]]
    return out


def _fetch_yahoo_chart(session: requests.Session, ticker: str, start: str) -> pd.DataFrame:
    p1 = int(pd.Timestamp(start, tz="UTC").timestamp())
    p2 = int(datetime.now(timezone.utc).timestamp())
    r = session.get(YAHOO_CHART.format(ticker=ticker),
                    params={"period1": p1, "period2": p2, "interval": "1d",
                            "events": "div,splits", "includeAdjustedClose": "true"},
                    timeout=30)
    r.raise_for_status()
    res = r.json()["chart"]["result"][0]
    ts = pd.to_datetime(res["timestamp"], unit="s").normalize()
    q = res["indicators"]["quote"][0]
    adj = res["indicators"].get("adjclose", [{}])[0].get("adjclose", q["close"])
    df = pd.DataFrame({"open": q["open"], "high": q["high"], "low": q["low"],
                       "close": q["close"], "adj_close": adj, "volume": q["volume"]}, index=ts)
    return df[~df.index.duplicated(keep="last")].dropna(subset=["close"])


# ---------------------------------------------------------------- intradag
# Yahoo ger begränsad intradagshistorik: 5m/15m ≈ 60 dagar, 60m ≈ 730 dagar.
# Systemet sparar staplarna, så historiken växer för varje dag det körs.
YAHOO_RANGE = {"1m": "7d", "2m": "60d", "5m": "60d", "15m": "60d", "30m": "60d", "60m": "730d", "1h": "730d"}


def fetch_intraday(session: requests.Session, ticker: str, interval: str = "5m",
                   since: pd.Timestamp | None = None) -> pd.DataFrame:
    """Returnerar OHLCV med UTC-tidsstämplar (stapelns starttid)."""
    params = {"interval": interval, "includePrePost": "true"}
    if since is not None:
        back = {"1m": 7, "60m": 729, "1h": 729}.get(interval, 59)     # Yahoo: 1m högst 7 dagar per anrop
        p1 = int(max(since, pd.Timestamp.now(tz="UTC") - pd.Timedelta(days=back)).timestamp())
        params.update(period1=p1, period2=int(pd.Timestamp.now(tz="UTC").timestamp()))
    else:
        params["range"] = YAHOO_RANGE.get(interval, "60d")
    r = session.get(YAHOO_CHART.format(ticker=ticker), params=params, timeout=30)
    r.raise_for_status()
    res = r.json()["chart"]["result"][0]
    if not res.get("timestamp"):
        return pd.DataFrame(columns=["open", "high", "low", "close", "volume"])
    q = res["indicators"]["quote"][0]
    df = pd.DataFrame({k: q[k] for k in ("open", "high", "low", "close", "volume")},
                      index=pd.to_datetime(res["timestamp"], unit="s", utc=True))
    df = df[~df.index.duplicated(keep="last")].dropna(subset=["open", "high", "low", "close"])
    # Den sista stapeln är oftast inte färdig – ta bara med avslutade staplar
    step = pd.Timedelta(interval.replace("m", "min")) if interval.endswith("m") else pd.Timedelta(hours=1)
    return df[df.index + step <= pd.Timestamp.now(tz="UTC")]


# ---------------------------------------------------------------- nyckeltal
YF_KEYS = {
    "marketCap": "borsvarde", "trailingPE": "pe_ttm", "forwardPE": "pe_framat",
    "priceToBook": "p_b", "priceToSalesTrailing12Months": "p_s", "enterpriseToEbitda": "ev_ebitda",
    "dividendYield": "direktavkastning", "payoutRatio": "utdelningsandel",
    "returnOnEquity": "roe", "returnOnAssets": "roa", "profitMargins": "vinstmarginal",
    "operatingMargins": "rorelsemarginal", "grossMargins": "bruttomarginal",
    "revenueGrowth": "omsattningstillvaxt", "earningsGrowth": "vinsttillvaxt",
    "debtToEquity": "skuld_eget_kapital", "currentRatio": "kassalikviditet",
    "beta": "beta", "trailingEps": "eps_ttm", "freeCashflow": "fritt_kassaflode",
}


def fetch_fundamentals(session: requests.Session, ticker: str, use_yahoo: bool = True) -> tuple[dict, str]:
    """Returnerar (nyckeltal, källa). use_yahoo=False (Yahoo spärrad): bara SEC EDGAR för USA."""
    if use_yahoo and yf is not None:
        info = yf.Ticker(ticker).info or {}
        m = {sv: info.get(en) for en, sv in YF_KEYS.items() if isinstance(info.get(en), (int, float))}
        if m:
            return m, "yfinance"
    if "." not in ticker and not ticker.startswith("^"):
        return _sec_edgar(session, ticker), "SEC EDGAR"
    return {}, "ingen"


def fetch_earnings_dates(ticker: str) -> list[pd.Timestamp]:
    """Nästa rapportdatum enligt yfinance (Ticker.calendar). Klockslag är okänt – datumet sparas kl 00:00 New York."""
    if yf is None:
        raise RuntimeError("yfinance saknas")
    cal = yf.Ticker(ticker).calendar
    raw = cal.get("Earnings Date") if isinstance(cal, dict) else None
    if raw is None and hasattr(cal, "loc"):
        try:
            raw = list(cal.loc["Earnings Date"])
        except KeyError:
            raw = None
    days = raw if isinstance(raw, (list, tuple)) else [raw] if raw is not None else []
    out = []
    for d in days[:1]:                       # yfinance ger ibland ett intervall; första dagen räcker
        ts = pd.Timestamp(d)
        out.append(ts.tz_localize("America/New_York") if ts.tzinfo is None else ts)
    return out


def fetch_earnings_history(ticker: str, limit: int = 24) -> list[pd.Timestamp]:
    """Historiska (och kommande) rapporttidpunkter via yfinance get_earnings_dates, med klockslag (New York)."""
    if yf is None:
        raise RuntimeError("yfinance saknas")
    with yf_rate_limit_check():
        df = yf.Ticker(ticker).get_earnings_dates(limit=limit)
    if df is None or len(df) == 0:
        return []
    out = []
    for ts in df.index:
        t = pd.Timestamp(ts)
        out.append(t.tz_localize("America/New_York") if t.tzinfo is None else t)
    return sorted(set(out))


SEC_SUBMISSIONS = "https://data.sec.gov/submissions/CIK{cik:010d}.json"


def fetch_earnings_history_sec(session: requests.Session, ticker: str, years: int = 6) -> list[pd.Timestamp]:
    """Historiska rapporttidpunkter ur SEC EDGAR: 8-K med punkt 2.02 ("Results of Operations and
    Financial Condition") är bolagets resultatpressmeddelande. Tidpunkten är när SEC tog emot
    filen (acceptanceDateTime). EDGAR skriver den med "Z" men den är i amerikansk östkusttid,
    så den tolkas som New York. Kräver bara sec.gov/data.sec.gov (samma som fundamenta)."""
    sec_cik_map(session)
    cik = _SEC_CIK.get(ticker.upper())
    if cik is None:
        return []
    r = session.get(SEC_SUBMISSIONS.format(cik=cik), timeout=30)
    r.raise_for_status()
    rec = r.json().get("filings", {}).get("recent", {})
    forms, items = rec.get("form", []), rec.get("items", [])
    acc = rec.get("acceptanceDateTime", [])
    cutoff = pd.Timestamp.now(tz="America/New_York") - pd.DateOffset(years=years)
    out = set()
    for f, it, ts in zip(forms, items, acc):
        if f != "8-K" or "2.02" not in str(it):
            continue
        t = pd.Timestamp(str(ts).replace("Z", "").replace(".000", "")).tz_localize("America/New_York")
        if t >= cutoff:
            out.add(t)
    return sorted(out)


_SEC_CIK: dict[str, int] = {}
SEC_CONCEPTS = {
    "Revenues": "omsattning", "RevenueFromContractWithCustomerExcludingAssessedTax": "omsattning",
    "NetIncomeLoss": "nettoresultat", "OperatingIncomeLoss": "rorelseresultat",
    "EarningsPerShareDiluted": "eps_utspadd", "StockholdersEquity": "eget_kapital",
    "Liabilities": "skulder", "Assets": "tillgangar",
    "NetCashProvidedByUsedInOperatingActivities": "operativt_kassaflode",
}


def sec_cik_map(session: requests.Session) -> dict[str, int]:
    """ticker -> CIK för alla bolag registrerade hos SEC."""
    if not _SEC_CIK:
        r = session.get(SEC_TICKERS, timeout=30)
        r.raise_for_status()
        for v in r.json().values():
            _SEC_CIK[v["ticker"].upper().replace(".", "-")] = int(v["cik_str"])
    return _SEC_CIK


def pe_history(session: requests.Session, ticker: str, prices: pd.DataFrame, years: int = 5) -> dict | None:
    """Historiskt P/E (pris vid räkenskapsårets slut / utspädd vinst per aktie från 10-K) – bara USA."""
    cik = sec_cik_map(session).get(ticker.upper())
    if cik is None or prices.empty:
        return None
    r = session.get(SEC_FACTS.format(cik=cik), timeout=60)
    r.raise_for_status()
    eps = r.json().get("facts", {}).get("us-gaap", {}).get("EarningsPerShareDiluted", {}).get("units", {})
    vals = [v for v in eps.get("USD/shares", []) if v.get("form") == "10-K" and v.get("fp") == "FY"]
    by_end = {v["end"]: v["val"] for v in sorted(vals, key=lambda v: v.get("filed", ""))}
    close = prices["close"]
    pes = []
    for end, e in sorted(by_end.items())[-years:]:
        p = close[close.index <= pd.Timestamp(end)]
        if e and e > 0 and not p.empty:
            pes.append(float(p.iloc[-1] / e))
    return {"snitt_pe_5ar": float(np.median(pes)), "ar": len(pes)} if pes else None


def _sec_edgar(session: requests.Session, ticker: str) -> dict:
    sec_cik_map(session)
    cik = _SEC_CIK.get(ticker.upper())
    if cik is None:
        return {}
    r = session.get(SEC_FACTS.format(cik=cik), timeout=60)
    r.raise_for_status()
    facts = r.json().get("facts", {}).get("us-gaap", {})
    out: dict = {}
    for concept, sv in SEC_CONCEPTS.items():
        if sv in out or concept not in facts:
            continue
        units = facts[concept]["units"]
        vals = units.get("USD") or units.get("USD/shares") or next(iter(units.values()))
        # senaste rapporterade värdet (10-K eller 10-Q)
        vals = [v for v in vals if v.get("form") in ("10-K", "10-Q")]
        if vals:
            latest = max(vals, key=lambda v: (v["end"], v.get("filed", "")))
            out[sv] = latest["val"]
    return out
