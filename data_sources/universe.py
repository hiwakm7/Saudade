"""Investeringsuniversum: huvudinstrument + aktierna i S&P 500, Nasdaq 100 och OMXS30.

Indexlistorna hämtas automatiskt från Wikipedia och uppdateras regelbundet, eftersom bolag
åker in och ut ur indexen. Om hämtningen misslyckas eller ser orimlig ut behålls den senast
sparade listan. Listan sparas både i universe.json och i databasen (kv "universe:data"), så att den
följer med mellan molnkörningarna på data-state. Finns ingen sparad lista används reservlistan
universe_snapshot.json i repot – universumet blir alltså aldrig tomt för att Wikipedia inte svarar.
I demoläge används en liten påhittad lista.
"""
from __future__ import annotations

import io
import json
import logging
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd
import requests

log = logging.getLogger("källa.universum")

INDEX_SOURCES = {
    # namn: (url, möjliga kolumnnamn för symbol, rimligt antal bolag)
    "sp500": ("https://en.wikipedia.org/wiki/List_of_S%26P_500_companies", ("Symbol", "Ticker"), (480, 520)),
    "nasdaq100": ("https://en.wikipedia.org/wiki/List_of_NASDAQ-100_companies", ("Ticker", "Symbol"), (95, 110)),
    "omxs30": ("https://en.wikipedia.org/wiki/OMX_Stockholm_30", ("Ticker", "Symbol"), (28, 32)),
}
NAME_COLS = ("Security", "Company", "Bolag")
SECTOR_COLS = ("GICS Sector", "GICS sector", "ICB Industry", "Sector")

DEMO_MEMBERS = {
    "sp500": ["AAPL", "MSFT", "JPM", "XOM", "JNJ"],
    "nasdaq100": ["AAPL", "MSFT", "NVDA", "AMZN"],
    "omxs30": ["VOLV-B.ST", "ERIC-B.ST", "INVE-B.ST", "ATCO-A.ST"],
}


def to_yahoo(symbol: str, index: str) -> str:
    s = symbol.strip().upper()
    if index == "omxs30":
        return s if s.endswith(".ST") else re.sub(r"\s+", "-", s) + ".ST"   # "VOLV B" -> "VOLV-B.ST"
    return s.replace(".", "-")                                             # "BRK.B" -> "BRK-B"


def fetch_constituents(session: requests.Session, index: str) -> pd.DataFrame:
    url, sym_cols, (lo, hi) = INDEX_SOURCES[index]
    r = session.get(url, timeout=30)
    r.raise_for_status()
    for t in pd.read_html(io.StringIO(r.text)):
        # Ta bort fotnoter som "[2]" ur kolumnnamn, t.ex. "ICB Industry[2]" -> "ICB Industry"
        t.columns = [re.sub(r"\[[^\]]*\]", "", str(c[-1] if isinstance(c, tuple) else c)).strip()
                     for c in t.columns]
        sym = next((c for c in sym_cols if c in t.columns), None)
        if sym and lo <= len(t) <= hi:
            name = next((c for c in NAME_COLS if c in t.columns), None)
            sector = next((c for c in SECTOR_COLS if c in t.columns), None)
            df = pd.DataFrame({
                "ticker": [to_yahoo(str(x), index) for x in t[sym]],
                "name": t[name].astype(str).values if name else "",
                "sector": t[sector].astype(str).values if sector else "",
            })
            return df.drop_duplicates("ticker").reset_index(drop=True)
    raise ValueError(f"Hittade ingen rimlig bolagstabell för {index} ({lo}-{hi} rader)")


SNAPSHOT = Path(__file__).with_name("universe_snapshot.json")
KV_KEY = "universe:data"


class Universe:
    def __init__(self, config, cache_path: Path, demo: bool = False, store=None):
        self.cfg = config
        self.cache_path = Path(cache_path)
        self.demo = demo
        self.store = store
        self.source = "fil"
        self.instruments: dict[str, dict] = dict(config.get_path("universe.instruments", {}))
        self._data = self._load()

    # ------------------------------------------------------------ cache
    def _load(self) -> dict:
        if self.cache_path.exists():
            try:
                d = json.loads(self.cache_path.read_text(encoding="utf-8"))
                if d.get("members"):
                    return d
            except (OSError, json.JSONDecodeError):
                log.warning("Kunde inte läsa %s – försöker databasen", self.cache_path)
        if self.store is not None and not self.demo:
            try:
                d = self.store.kv_get(KV_KEY)
                if d and d.get("members"):
                    self.source = "databas"
                    return d
            except Exception:  # noqa: BLE001 – databasen kanske inte finns än
                pass
        if not self.demo and SNAPSHOT.exists():
            try:
                snap = json.loads(SNAPSHOT.read_text(encoding="utf-8"))
                self.source = "reservlista"
                return {"updated": None, "members": snap["members"], "reserv": snap.get("skapad")}
            except (OSError, json.JSONDecodeError, KeyError):
                log.warning("Reservlistan %s kunde inte läsas", SNAPSHOT)
        return {"updated": None, "members": {}}

    def _save(self) -> None:
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        self.cache_path.write_text(json.dumps(self._data, ensure_ascii=False, indent=1), encoding="utf-8")
        if self.store is not None and not self.demo:
            self.store.kv_set(KV_KEY, self._data)

    def _due(self) -> bool:
        upd = self._data.get("updated")
        if not upd or not self._data.get("members"):
            return True
        # Ett index som saknas (t.ex. för att hämtningen fallerade förra gången) ska hämtas direkt
        members = self._data.get("members", {})
        if any(not members.get(idx) for idx in self.cfg.get_path("universe.index_members", [])):
            return True
        days = self.cfg.get_path("universe.refresh_members_days", 7)
        return datetime.now(timezone.utc) - datetime.fromisoformat(upd) >= timedelta(days=days)

    # ------------------------------------------------------------ uppdatering
    def refresh(self, session: requests.Session, force: bool = False) -> dict:
        lists = self.cfg.get_path("universe.index_members", [])
        result = {"uppdaterad": False, "fel": []}
        if force or self._due():
            for idx in lists:
                try:
                    if self.demo:
                        rows = [{"ticker": t, "name": t, "sector": ""} for t in DEMO_MEMBERS[idx]]
                    else:
                        rows = fetch_constituents(session, idx).to_dict("records")
                    old = {r["ticker"] for r in self._data["members"].get(idx, [])}
                    new = {r["ticker"] for r in rows}
                    if old and old != new:
                        result.setdefault("andringar", {})[idx] = {
                            "in": sorted(new - old), "ut": sorted(old - new)}
                        log_ = self._data.setdefault("historik", [])
                        log_.append({"datum": datetime.now(timezone.utc).date().isoformat(), "index": idx,
                                     "in": sorted(new - old), "ut": sorted(old - new)})
                    self._data["members"][idx] = rows
                except Exception as e:  # noqa: BLE001 – behåll gammal lista
                    log.warning("Indexlista %s kunde inte uppdateras: %s", idx, e)
                    result["fel"].append(f"{idx}: {type(e).__name__}: {e}")
            if len(result["fel"]) < len(lists):
                self._data["updated"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
                result["uppdaterad"] = True
                self._save()
        result["antal"] = {idx: len(self._data["members"].get(idx, [])) for idx in lists}
        result["senast_uppdaterad"] = self._data.get("updated")
        result["kalla"] = "Wikipedia" if result["uppdaterad"] else self.source
        return result

    # ------------------------------------------------------------ uppslag
    def members(self, index: str) -> list[str]:
        return [r["ticker"] for r in self._data["members"].get(index, [])]

    def stocks(self) -> list[str]:
        out: list[str] = []
        for idx in self.cfg.get_path("universe.index_members", []):
            out += self.members(idx)
        out += list(self.cfg.get_path("universe.extra_tickers", []))
        return list(dict.fromkeys(out))

    def all_symbols(self) -> list[str]:
        return list(dict.fromkeys(list(self.instruments) + self.stocks()))

    def tradable(self) -> list[str]:
        return [t for t in self.all_symbols()
                if self.instruments.get(t, {}).get("tradable", True)]

    def is_instrument(self, t: str) -> bool:
        return t in self.instruments

    def indexes_for(self, t: str) -> list[str]:
        return [idx for idx, rows in self._data["members"].items()
                if any(r["ticker"] == t for r in rows)]

    def name(self, t: str) -> str:
        if t in self.instruments:
            return self.instruments[t].get("name", t)
        for rows in self._data["members"].values():
            for r in rows:
                if r["ticker"] == t and r.get("name"):
                    return r["name"]
        return t

    def sector(self, t: str) -> str:
        for rows in self._data["members"].values():
            for r in rows:
                if r["ticker"] == t and r.get("sector"):
                    return r["sector"]
        return self.instruments.get(t, {}).get("kind", "")
