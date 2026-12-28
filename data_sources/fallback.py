"""Reservkällor för 5m- och 60m-staplar när Yahoo är spärrat (429) eller misslyckas.

Bara SAMMA instrument – aldrig ett annat instrument som ersättning:
  * Coinbase Exchange (öppet API, ingen nyckel): BTC-USD, ETH-USD
  * Twelve Data (miljövariabeln TWELVEDATA_API_KEY): QQQ, SPY och Mag7-aktierna
    Gratisgräns 8 anrop/min och 800/dag – anropen räknas i kv-tabellen. Vid minutgränsen väntar
    anropet (högst ~65 s) i stället för att hoppas över; vid dagsgränsen hoppas källan över.
Terminskontrakt (=F), index (^…) och DX-Y.NYB har ingen reservkälla; de markeras bara som gamla.

Staplarna sparas i samma bars-tabell (UTC, stapelns starttid, bara avslutade staplar).
Källan sparas i kv-nyckeln "källa:{ticker}:{interval}".
"""
from __future__ import annotations

import logging
import os
import time

import pandas as pd
import requests

log = logging.getLogger("källa.reserv")

COINBASE_URL = "https://api.exchange.coinbase.com/products/{product}/candles"
TWELVEDATA_URL = "https://api.twelvedata.com/time_series"
COINBASE_PRODUCTS = {"BTC-USD": "BTC-USD", "ETH-USD": "ETH-USD"}
TWELVEDATA_SYMBOLS = {s: s for s in ("QQQ", "SPY", "AAPL", "MSFT", "GOOGL", "AMZN", "NVDA", "META", "TSLA")}
COINBASE_GRAN = {"5m": 300, "60m": 3600, "1h": 3600}
TWELVEDATA_IV = {"5m": "5min", "60m": "1h", "1h": "1h"}
COINBASE_MAX = 300                       # staplar per anrop
COLS = ["open", "high", "low", "close", "volume"]


def _empty() -> pd.DataFrame:
    return pd.DataFrame(columns=COLS, index=pd.DatetimeIndex([], tz="UTC"), dtype=float)


def step_of(interval: str) -> pd.Timedelta:
    return {"1m": pd.Timedelta(minutes=1), "5m": pd.Timedelta(minutes=5)}.get(interval, pd.Timedelta(hours=1))


def source_name(ticker: str) -> str | None:
    if ticker in COINBASE_PRODUCTS:
        return "Coinbase"
    if ticker in TWELVEDATA_SYMBOLS:
        return "Twelve Data"
    return None


def _finished(df: pd.DataFrame, interval: str, now: pd.Timestamp) -> pd.DataFrame:
    df = df[~df.index.duplicated(keep="last")].sort_index().dropna(subset=["open", "high", "low", "close"])
    return df[df.index + step_of(interval) <= now]


# ---------------------------------------------------------------- Coinbase
def parse_coinbase(rows: list) -> pd.DataFrame:
    """Coinbase svarar [tid, low, high, open, close, volym] med nyaste först.
    Volymen är i basvalutan (BTC); Yahoo anger volym i USD, så den räknas om till USD (volym × close)."""
    if not rows:
        return _empty()
    df = pd.DataFrame(rows, columns=["time", "low", "high", "open", "close", "volume"]).astype(float)
    df.index = pd.to_datetime(df.pop("time").astype("int64"), unit="s", utc=True)
    df["volume"] = df["volume"] * df["close"]
    return df[COLS].sort_index()


def fetch_coinbase(session: requests.Session, ticker: str, interval: str = "5m",
                   since: pd.Timestamp | None = None, max_calls: int = 10, pause: float = 0.15) -> pd.DataFrame:
    product = COINBASE_PRODUCTS[ticker]
    gran = COINBASE_GRAN[interval]
    now = pd.Timestamp.now(tz="UTC")
    span = pd.Timedelta(seconds=gran * COINBASE_MAX)
    start = since if since is not None else now - pd.Timedelta(days=3 if interval == "5m" else 30)
    start = max(start, now - span * max_calls)
    frames = []
    while start < now:
        end = min(start + span, now)
        r = session.get(COINBASE_URL.format(product=product), timeout=30,
                        params={"granularity": gran, "start": start.isoformat(), "end": end.isoformat()})
        r.raise_for_status()
        frames.append(parse_coinbase(r.json()))
        start = end
        if start < now and pause:
            time.sleep(pause)
    if not frames:
        return _empty()
    return _finished(pd.concat(frames), interval, now)


# ---------------------------------------------------------------- Twelve Data
class TwelveDataBudget:
    """Gratisgränsen räknas i kv-tabellen (överlever mellan körningar): 8/min och 800/dag (UTC-dygn)."""
    KEY_MIN, KEY_DAY = "twelvedata:anrop_minut", "twelvedata:anrop_dag"

    def __init__(self, store, per_minute: int = 8, per_day: int = 800):
        self.store, self.per_minute, self.per_day = store, int(per_minute), int(per_day)

    def _state(self, now: pd.Timestamp) -> tuple[list[str], dict]:
        recent = [t for t in self.store.kv_get(self.KEY_MIN, []) or []
                  if now - pd.Timestamp(t) < pd.Timedelta(minutes=1)]
        day = self.store.kv_get(self.KEY_DAY) or {}
        if day.get("datum") != now.strftime("%Y-%m-%d"):
            day = {"datum": now.strftime("%Y-%m-%d"), "antal": 0}
        return recent, day

    def allow(self) -> tuple[bool, str]:
        recent, day = self._state(pd.Timestamp.now(tz="UTC"))
        if day["antal"] >= self.per_day:
            return False, f"dagsgränsen {self.per_day} anrop är nådd"
        if len(recent) >= self.per_minute:
            return False, f"minutgränsen {self.per_minute} anrop är nådd"
        return True, ""

    def register(self) -> None:
        now = pd.Timestamp.now(tz="UTC")
        recent, day = self._state(now)
        self.store.kv_set(self.KEY_MIN, recent + [now.isoformat()])
        self.store.kv_set(self.KEY_DAY, {**day, "antal": day["antal"] + 1})

    def wait_for_minute(self, max_wait: float = 65.0, sleep=time.sleep) -> None:
        """Väntar tills minutgränsen tillåter ett nytt anrop (dagsgränsen väntar man inte på)."""
        now = pd.Timestamp.now(tz="UTC")
        recent, day = self._state(now)
        if day["antal"] >= self.per_day or len(recent) < self.per_minute:
            return
        oldest = min(pd.Timestamp(t) for t in recent)
        wait = (oldest + pd.Timedelta(minutes=1) - now).total_seconds() + 1
        if 0 < wait <= max_wait:
            log.info("Twelve Data: minutgränsen nådd – väntar %.0f s", wait)
            sleep(wait)

    def used_today(self) -> int:
        return self._state(pd.Timestamp.now(tz="UTC"))[1]["antal"]


class TwelveDataLimit(RuntimeError):
    """Gratisgränsen är nådd – källan hoppas över."""


def parse_twelvedata(j: dict) -> pd.DataFrame:
    """{"values": [{"datetime": "2026-01-02 14:30:00", "open": "…", …}], "status": "ok"} – nyaste först, UTC."""
    if j.get("status") == "error":
        raise RuntimeError(f"Twelve Data {j.get('code')}: {j.get('message')}")
    vals = j.get("values") or []
    if not vals:
        return _empty()
    df = pd.DataFrame(vals)
    df.index = pd.to_datetime(df.pop("datetime"), utc=True)
    if "volume" not in df:
        df["volume"] = 0.0
    return df[COLS].astype(float).sort_index()


def fetch_twelvedata(session: requests.Session, ticker: str, interval: str = "5m",
                     since: pd.Timestamp | None = None, api_key: str | None = None,
                     budget: TwelveDataBudget | None = None) -> pd.DataFrame:
    api_key = api_key if api_key is not None else os.environ.get("TWELVEDATA_API_KEY", "")
    if not api_key:
        raise RuntimeError("TWELVEDATA_API_KEY saknas – ingen reservkälla för QQQ/SPY/Mag7")
    if budget is not None:
        budget.wait_for_minute()
        ok, why = budget.allow()
        if not ok:
            raise TwelveDataLimit(f"Twelve Data hoppas över: {why}")
    now = pd.Timestamp.now(tz="UTC")
    step = step_of(interval)
    size = 5000 if since is None else int(min(5000, max(10, (now - since) / step + 2)))
    if budget is not None:
        budget.register()                      # räknas även om anropet misslyckas
    r = session.get(TWELVEDATA_URL, timeout=30,
                    params={"symbol": TWELVEDATA_SYMBOLS[ticker], "interval": TWELVEDATA_IV[interval],
                            "outputsize": size, "timezone": "UTC", "apikey": api_key})
    r.raise_for_status()
    return _finished(parse_twelvedata(r.json()), interval, now)


# ---------------------------------------------------------------- gemensamt
def fetch_fallback(session: requests.Session, store, ticker: str, interval: str,
                   since: pd.Timestamp | None, cfg=None) -> tuple[pd.DataFrame, str]:
    """Hämtar staplar från reservkällan för just detta instrument. Returnerar (staplar, källa)."""
    fb = (cfg.get_path("market.fallback", {}) if cfg is not None else {}) or {}
    name = source_name(ticker)
    if name == "Coinbase":
        return fetch_coinbase(session, ticker, interval, since, int(fb.get("coinbase_max_calls", 10))), name
    if name == "Twelve Data":
        key_env = fb.get("twelvedata_api_key_env", "TWELVEDATA_API_KEY")
        budget = TwelveDataBudget(store, fb.get("twelvedata_per_minute", 8), fb.get("twelvedata_per_day", 800))
        return fetch_twelvedata(session, ticker, interval, since, os.environ.get(key_env, ""), budget), name
    raise LookupError(f"{ticker} har ingen reservkälla")
