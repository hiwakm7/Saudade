"""Spärr för Yahoo Finance vid 429 (Too Many Requests).

Yahoo svarar ofta 429 till molnets IP-adresser. Vid FÖRSTA 429-svaret avbryts alla fler
Yahoo-anrop (yfinance, diagram-API och RSS) resten av körningen, och spärren sparas i
kv-tabellen så att senare jobb och körningar hoppar över Yahoo tills den löpt ut:

    yahoo:spärrad_till   ISO-tid (UTC) då Yahoo får anropas igen
    yahoo:429_i_rad      antal 429-spärrar i rad (30 min, 60, 120, 240 = tak 4 h)

Ett lyckat anrop återställer räknaren. Spärren kringgås aldrig (ingen annan User-Agent e.d.);
istället används reservkällorna i data_sources/fallback.py där sådana finns.
"""
from __future__ import annotations

import logging

import pandas as pd

log = logging.getLogger("källa.yahoo")
KEY_UNTIL = "yahoo:spärrad_till"
KEY_STREAK = "yahoo:429_i_rad"
KEY_LAST = "yahoo:senaste_429"
LOCAL_TZ = "Europe/Stockholm"


class YahooBlocked(RuntimeError):
    """Yahoo är spärrad (429) – anropet gjordes inte."""


def is_rate_limited(e: BaseException) -> bool:
    """Känner igen 429 från requests (även efter omförsök) och från yfinance."""
    resp = getattr(e, "response", None)
    if resp is not None and getattr(resp, "status_code", None) is not None:
        return resp.status_code == 429
    if type(e).__name__ in ("YFRateLimitError", "RateLimitError"):
        return True
    text = str(e)
    return "429" in text or "Too Many Requests" in text or "Rate limited" in text


def now_utc() -> pd.Timestamp:
    return pd.Timestamp.now(tz="UTC")


class YahooGuard:
    def __init__(self, store, first_minutes: float = 30, max_minutes: float = 240):
        self.store = store
        self.first_minutes, self.max_minutes = float(first_minutes), float(max_minutes)

    @classmethod
    def from_config(cls, store, cfg) -> "YahooGuard":
        b = cfg.get_path("market.yahoo_block", {}) or {}
        return cls(store, b.get("first_minutes", 30), b.get("max_minutes", 240))

    # ------------------------------------------------------------ läge
    def blocked_until(self) -> pd.Timestamp | None:
        v = self.store.kv_get(KEY_UNTIL)
        if not v:
            return None
        ts = pd.Timestamp(v)
        ts = ts.tz_localize("UTC") if ts.tzinfo is None else ts
        return ts if ts > now_utc() else None

    def recently_limited(self, hours: float = 24) -> bool:
        """Har Yahoo svarat 429 de senaste `hours` timmarna? Då skonas Yahoo från de tunga,
        lågprioriterade jobben (optioner, fundamenta) så att kurserna får företräde."""
        v = self.store.kv_get(KEY_LAST)
        if not v:
            return False
        ts = pd.Timestamp(v)
        ts = ts.tz_localize("UTC") if ts.tzinfo is None else ts
        return now_utc() - ts < pd.Timedelta(hours=hours)

    def is_blocked(self) -> bool:
        return self.blocked_until() is not None

    def until_text(self) -> str:
        u = self.blocked_until()
        return u.tz_convert(LOCAL_TZ).strftime("%H:%M") if u is not None else "–"

    def status(self) -> dict:
        u = self.blocked_until()
        return {"sparrad": u is not None,
                "sparrad_till": u.isoformat() if u is not None else None,
                "sparrad_till_lokal": u.tz_convert(LOCAL_TZ).strftime("%Y-%m-%d %H:%M") if u is not None else None,
                "429_i_rad": int(self.store.kv_get(KEY_STREAK, 0) or 0)}

    # ------------------------------------------------------------ händelser
    def record_429(self) -> pd.Timestamp:
        streak = int(self.store.kv_get(KEY_STREAK, 0) or 0) + 1
        minutes = min(self.first_minutes * 2 ** (streak - 1), self.max_minutes)
        until = now_utc() + pd.Timedelta(minutes=minutes)
        self.store.kv_set(KEY_STREAK, streak)
        self.store.kv_set(KEY_UNTIL, until.isoformat())
        self.store.kv_set(KEY_LAST, now_utc().isoformat())
        log.warning("Yahoo spärrad till %s – använder reservkällor (429 nr %d i rad, %d min)",
                    until.tz_convert(LOCAL_TZ).strftime("%H:%M"), streak, minutes)
        return until

    def record_success(self) -> None:
        if self.store.kv_get(KEY_STREAK, 0):
            self.store.kv_set(KEY_STREAK, 0)

    def check(self) -> None:
        if self.is_blocked():
            raise YahooBlocked(f"Yahoo spärrad till {self.until_text()} (429) – anropet hoppades över")

    def call(self, fn, *args, **kwargs):
        """Kör ett Yahoo-anrop. Spärrad → YahooBlocked utan anrop. 429 → spärr + YahooBlocked."""
        self.check()
        try:
            out = fn(*args, **kwargs)
        except YahooBlocked:
            raise
        except Exception as e:  # noqa: BLE001
            if is_rate_limited(e):
                self.record_429()
                raise YahooBlocked(f"Yahoo svarade 429 – spärrad till {self.until_text()}") from e
            raise
        self.record_success()
        return out

