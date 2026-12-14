"""SQLite-lagring som delas av alla agenter (tidsserier, kurser, nyckeltal, nyheter, hälsa)."""
from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

SCHEMA = """
CREATE TABLE IF NOT EXISTS series (
    source TEXT, series_id TEXT, date TEXT, value REAL,
    PRIMARY KEY (source, series_id, date));
CREATE TABLE IF NOT EXISTS series_meta (
    source TEXT, series_id TEXT, name TEXT, last_fetch TEXT,
    PRIMARY KEY (source, series_id));
CREATE TABLE IF NOT EXISTS prices (
    ticker TEXT, date TEXT, open REAL, high REAL, low REAL, close REAL,
    adj_close REAL, volume REAL, PRIMARY KEY (ticker, date));
CREATE TABLE IF NOT EXISTS fundamentals (
    ticker TEXT, metric TEXT, value REAL, asof TEXT, source TEXT,
    PRIMARY KEY (ticker, metric, asof));
CREATE TABLE IF NOT EXISTS news (
    id TEXT PRIMARY KEY, ticker TEXT, published TEXT, title TEXT,
    link TEXT, source TEXT, sentiment REAL, fetched TEXT, impact TEXT, kategori TEXT);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, sender TEXT, recipient TEXT,
    topic TEXT, severity TEXT, payload TEXT, consumed INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS heartbeats (
    agent TEXT PRIMARY KEY, last_run TEXT, last_ok TEXT, status TEXT,
    consecutive_failures INTEGER DEFAULT 0, last_error TEXT, next_run TEXT,
    last_duration REAL);
CREATE TABLE IF NOT EXISTS reports (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, path TEXT, summary TEXT);
CREATE TABLE IF NOT EXISTS jobs (name TEXT PRIMARY KEY, last_run TEXT);
CREATE TABLE IF NOT EXISTS bars (
    ticker TEXT, interval TEXT, ts TEXT, open REAL, high REAL, low REAL, close REAL, volume REAL,
    PRIMARY KEY (ticker, interval, ts));
CREATE TABLE IF NOT EXISTS events (
    kind TEXT, ts TEXT, source TEXT, PRIMARY KEY (kind, ts));
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, ts TEXT, value TEXT);
CREATE TABLE IF NOT EXISTS insider (
    id TEXT PRIMARY KEY, ticker TEXT, land TEXT, datum TEXT, person TEXT, roll TEXT, typ TEXT,
    antal REAL, pris REAL, varde REAL, valuta TEXT, kalla TEXT, fetched TEXT);
CREATE INDEX IF NOT EXISTS idx_insider_ticker ON insider(ticker, datum);
CREATE TABLE IF NOT EXISTS daily_metrics (
    ticker TEXT, metric TEXT, date TEXT, value REAL, PRIMARY KEY (ticker, metric, date));
CREATE TABLE IF NOT EXISTS journal (
    id TEXT PRIMARY KEY, strategy TEXT, ticker TEXT, direction TEXT, opened TEXT,
    entry REAL, stop REAL, target REAL, status TEXT, closed TEXT, exit REAL, r REAL, info TEXT);
CREATE INDEX IF NOT EXISTS idx_msg_topic ON messages(topic, id);
"""


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Storage:
    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        with self.conn() as c:
            c.executescript(SCHEMA)
            self._migrate(c)

    @staticmethod
    def _migrate(c) -> None:
        """Lägger till kolumner som saknas i en äldre databas (t.ex. den på grenen data-state)."""
        cols = {r[1] for r in c.execute("PRAGMA table_info(news)")}
        for col in ("impact", "kategori"):
            if col not in cols:
                c.execute(f"ALTER TABLE news ADD COLUMN {col} TEXT")
        c.execute("CREATE INDEX IF NOT EXISTS idx_news_ticker ON news(ticker, published)")

    @contextmanager
    def conn(self):
        with self._lock:
            c = sqlite3.connect(self.db_path, timeout=30)
            c.execute("PRAGMA journal_mode=WAL")
            try:
                yield c
                c.commit()
            finally:
                c.close()

    # ---------- tidsserier (makro) ----------
    def upsert_series(self, source: str, series_id: str, s: pd.Series, name: str = "") -> int:
        s = s.dropna()
        rows = [(source, series_id, pd.Timestamp(d).strftime("%Y-%m-%d"), float(v)) for d, v in s.items()]
        with self.conn() as c:
            c.executemany("INSERT OR REPLACE INTO series VALUES (?,?,?,?)", rows)
            c.execute("INSERT OR REPLACE INTO series_meta VALUES (?,?,?,?)",
                      (source, series_id, name, utcnow()))
        return len(rows)

    def get_series(self, source: str, series_id: str) -> pd.Series:
        with self.conn() as c:
            df = pd.read_sql_query(
                "SELECT date, value FROM series WHERE source=? AND series_id=? ORDER BY date",
                c, params=(source, series_id))
        s = pd.Series(df["value"].values, index=pd.to_datetime(df["date"]), name=series_id)
        return s

    def last_series_date(self, source: str, series_id: str) -> str | None:
        with self.conn() as c:
            r = c.execute("SELECT MAX(date) FROM series WHERE source=? AND series_id=?",
                          (source, series_id)).fetchone()
        return r[0] if r else None

    def list_series(self) -> pd.DataFrame:
        with self.conn() as c:
            return pd.read_sql_query("SELECT * FROM series_meta", c)

    # ---------- kurser ----------
    def upsert_prices(self, ticker: str, df: pd.DataFrame) -> int:
        df = df.dropna(subset=["close"])
        rows = [(ticker, pd.Timestamp(i).strftime("%Y-%m-%d"),
                 *(float(r[k]) if pd.notna(r.get(k)) else None
                   for k in ("open", "high", "low", "close", "adj_close", "volume")))
                for i, r in df.iterrows()]
        with self.conn() as c:
            c.executemany("INSERT OR REPLACE INTO prices VALUES (?,?,?,?,?,?,?,?)", rows)
        return len(rows)

    def get_prices(self, ticker: str) -> pd.DataFrame:
        with self.conn() as c:
            df = pd.read_sql_query("SELECT * FROM prices WHERE ticker=? ORDER BY date", c,
                                   params=(ticker,))
        if df.empty:
            return df
        df["date"] = pd.to_datetime(df["date"])
        return df.set_index("date").drop(columns=["ticker"])

    def last_price_date(self, ticker: str) -> str | None:
        with self.conn() as c:
            r = c.execute("SELECT MAX(date) FROM prices WHERE ticker=?", (ticker,)).fetchone()
        return r[0] if r else None

    # ---------- nyckeltal ----------
    def upsert_fundamentals(self, ticker: str, metrics: dict, asof: str, source: str) -> int:
        rows = [(ticker, k, float(v), asof, source) for k, v in metrics.items()
                if v is not None and pd.notna(v)]
        with self.conn() as c:
            c.executemany("INSERT OR REPLACE INTO fundamentals VALUES (?,?,?,?,?)", rows)
        return len(rows)

    def get_fundamentals(self, ticker: str) -> dict:
        """Senaste värdet per nyckeltal."""
        with self.conn() as c:
            rows = c.execute(
                """SELECT metric, value, asof, source FROM fundamentals f
                   WHERE ticker=? AND asof=(SELECT MAX(asof) FROM fundamentals
                                            WHERE ticker=f.ticker AND metric=f.metric)""",
                (ticker,)).fetchall()
        return {m: {"value": v, "asof": a, "source": s} for m, v, a, s in rows}

    # ---------- nyheter ----------
    def insert_news(self, items: list[dict]) -> int:
        rows = [(i["id"], i.get("ticker"), i.get("published"), i.get("title"), i.get("link"),
                 i.get("source"), i.get("sentiment"), utcnow(), i.get("impact"), i.get("kategori")) for i in items]
        with self.conn() as c:
            before = c.total_changes
            c.executemany("INSERT OR IGNORE INTO news (id, ticker, published, title, link, source, sentiment, "
                          "fetched, impact, kategori) VALUES (?,?,?,?,?,?,?,?,?,?)", rows)
            return c.total_changes - before

    def get_news(self, ticker: str | None = None, limit: int = 20, impact: str | list[str] | None = None,
                 since: str | None = None) -> pd.DataFrame:
        q, p = "SELECT * FROM news WHERE 1=1", []
        if ticker:
            q += " AND ticker=?"; p.append(ticker)
        if impact:
            imp = [impact] if isinstance(impact, str) else list(impact)
            q += f" AND impact IN ({','.join('?' * len(imp))})"; p += imp
        if since:
            q += " AND published>=?"; p.append(since)
        q += " ORDER BY published DESC LIMIT ?"
        with self.conn() as c:
            return pd.read_sql_query(q, c, params=(*p, limit))

    def news_titles_since(self, ticker: str, since: str) -> list[str]:
        """Rubriker för en ticker hämtade eller publicerade efter 'since' (för dubblettkontroll)."""
        with self.conn() as c:
            return [r[0] for r in c.execute(
                "SELECT title FROM news WHERE ticker=? AND (published>=? OR fetched>=?)", (ticker, since, since))]

    def news_count_on(self, ticker: str, day: str) -> int:
        with self.conn() as c:
            return c.execute("SELECT COUNT(*) FROM news WHERE ticker=? AND substr(fetched,1,10)=?",
                             (ticker, day)).fetchone()[0]

    def all_news(self) -> pd.DataFrame:
        with self.conn() as c:
            return pd.read_sql_query("SELECT id, ticker, title, source, impact FROM news", c)

    def update_news(self, rows: list[tuple]) -> None:
        """rows = [(ticker, impact, kategori, id), …]"""
        with self.conn() as c:
            c.executemany("UPDATE news SET ticker=?, impact=?, kategori=? WHERE id=?", rows)

    def delete_news(self, ids: list[str]) -> int:
        with self.conn() as c:
            n = 0
            for i in range(0, len(ids), 500):
                chunk = ids[i:i + 500]
                n += c.execute(f"DELETE FROM news WHERE id IN ({','.join('?' * len(chunk))})", chunk).rowcount
            return n

    # ---------- intradagsstaplar (5m, 1h …), tidsstämplar i UTC ----------
    def upsert_bars(self, ticker: str, interval: str, df: pd.DataFrame) -> int:
        df = df.dropna(subset=["close"])
        idx = pd.DatetimeIndex(df.index)
        idx = idx.tz_localize("UTC") if idx.tz is None else idx.tz_convert("UTC")
        rows = [(ticker, interval, t.strftime("%Y-%m-%dT%H:%M:%SZ"), *(float(r[k]) if pd.notna(r[k]) else None
                 for k in ("open", "high", "low", "close", "volume")))
                for t, (_, r) in zip(idx, df.iterrows())]
        with self.conn() as c:
            c.executemany("INSERT OR REPLACE INTO bars VALUES (?,?,?,?,?,?,?,?)", rows)
        return len(rows)

    def get_bars(self, ticker: str, interval: str, since: str | None = None) -> pd.DataFrame:
        q, p = "SELECT ts, open, high, low, close, volume FROM bars WHERE ticker=? AND interval=?", [ticker, interval]
        if since:
            q += " AND ts>=?"; p.append(since)
        with self.conn() as c:
            df = pd.read_sql_query(q + " ORDER BY ts", c, params=p)
        if df.empty:
            return df
        df["ts"] = pd.to_datetime(df["ts"], utc=True)
        return df.set_index("ts")

    def last_bar_ts(self, ticker: str, interval: str) -> str | None:
        with self.conn() as c:
            r = c.execute("SELECT MAX(ts) FROM bars WHERE ticker=? AND interval=?", (ticker, interval)).fetchone()
        return r[0] if r else None

    # ---------- händelser (CPI/NFP/FOMC) ----------
    def upsert_events(self, kind: str, ts_list: list, source: str) -> int:
        rows = [(kind, pd.Timestamp(t).tz_convert("UTC").strftime("%Y-%m-%dT%H:%M:%SZ"), source) for t in ts_list]
        with self.conn() as c:
            c.executemany("INSERT OR REPLACE INTO events VALUES (?,?,?)", rows)
        return len(rows)

    def get_events(self, kinds: list[str] | None = None) -> pd.DataFrame:
        with self.conn() as c:
            df = pd.read_sql_query("SELECT * FROM events ORDER BY ts", c)
        if kinds:
            df = df[df.kind.isin(kinds)]
        df["ts"] = pd.to_datetime(df["ts"], utc=True)
        return df

    # ---------- nyckel/värde (JSON-ögonblicksbilder, t.ex. optionsnivåer) ----------
    def kv_set(self, key: str, value) -> None:
        with self.conn() as c:
            c.execute("INSERT OR REPLACE INTO kv VALUES (?,?,?)",
                      (key, utcnow(), json.dumps(value, ensure_ascii=False, default=str)))

    def kv_get(self, key: str, default=None):
        with self.conn() as c:
            r = c.execute("SELECT value, ts FROM kv WHERE key=?", (key,)).fetchone()
        return (json.loads(r[0]) if r else default)

    def kv_keys(self, prefix: str) -> list[str]:
        with self.conn() as c:
            return [r[0] for r in c.execute("SELECT key FROM kv WHERE key LIKE ?", (prefix + "%",))]

    # ---------- insynshandel ----------
    def insert_insider(self, rows: list[dict]) -> list[dict]:
        """Sparar nya affärer och returnerar de som var nya (för notiser)."""
        new = []
        with self.conn() as c:
            for r in rows:
                cur = c.execute("INSERT OR IGNORE INTO insider VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                (r["id"], r["ticker"], r["land"], r["datum"], r["person"], r["roll"], r["typ"],
                                 r["antal"], r["pris"], r["varde"], r["valuta"], r["kalla"], utcnow()))
                if cur.rowcount:
                    new.append(r)
        return new

    def get_insider(self, ticker: str | None = None, since: str | None = None) -> pd.DataFrame:
        q, p = "SELECT * FROM insider WHERE 1=1", []
        if ticker:
            q += " AND ticker=?"; p.append(ticker)
        if since:
            q += " AND datum>=?"; p.append(since)
        with self.conn() as c:
            return pd.read_sql_query(q + " ORDER BY datum DESC", c, params=p)

    # ---------- dagliga mått per aktie (mörkpool, optionsflöde …) ----------
    def upsert_daily_metric(self, rows: list[tuple]) -> int:
        """rows = [(ticker, metric, 'YYYY-MM-DD', value), …]"""
        with self.conn() as c:
            c.executemany("INSERT OR REPLACE INTO daily_metrics VALUES (?,?,?,?)", rows)
        return len(rows)

    def get_daily_metric(self, ticker: str, metric: str) -> pd.Series:
        with self.conn() as c:
            df = pd.read_sql_query("SELECT date, value FROM daily_metrics WHERE ticker=? AND metric=? ORDER BY date",
                                   c, params=(ticker, metric))
        return pd.Series(df["value"].values, index=pd.to_datetime(df["date"]), dtype=float)

    # ---------- facit-journal (framåttest av signaler) ----------
    def journal_add(self, row: dict) -> bool:
        with self.conn() as c:
            cur = c.execute("INSERT OR IGNORE INTO journal (id, strategy, ticker, direction, opened, entry, stop, "
                            "target, status, info) VALUES (?,?,?,?,?,?,?,?,?,?)",
                            (row["id"], row["strategy"], row["ticker"], row["direction"], row["opened"],
                             row.get("entry"), row.get("stop"), row.get("target"), "ÖPPEN",
                             json.dumps(row.get("info", {}), ensure_ascii=False, default=str)))
            return cur.rowcount > 0

    def journal(self, status: str | None = None) -> pd.DataFrame:
        q, p = "SELECT * FROM journal", ()
        if status:
            q, p = q + " WHERE status=?", (status,)
        with self.conn() as c:
            return pd.read_sql_query(q + " ORDER BY opened", c, params=p)

    def journal_close(self, jid: str, status: str, closed: str, exit_: float, r: float) -> None:
        with self.conn() as c:
            c.execute("UPDATE journal SET status=?, closed=?, exit=?, r=? WHERE id=?", (status, closed, exit_, r, jid))

    # ---------- jobbtider (för olika uppdateringsintervall) ----------
    def job_due(self, name: str, hours: float) -> bool:
        with self.conn() as c:
            r = c.execute("SELECT last_run FROM jobs WHERE name=?", (name,)).fetchone()
        if not r or not r[0]:
            return True
        # Marginal: körningarna startar ungefär varje timme (:07–:11) och jobbet räknar från när det blev
        # klart – utan marginal hoppas ett timjobb över varannan körning. 10 % av intervallet, 5–15 min.
        slack = min(max(hours * 0.10, 5 / 60), 0.25, hours * 0.5)
        return pd.Timestamp.now(tz="UTC") - pd.Timestamp(r[0]) >= pd.Timedelta(hours=max(hours - slack, 0))

    def job_done(self, name: str) -> None:
        with self.conn() as c:
            c.execute("INSERT OR REPLACE INTO jobs VALUES (?,?)", (name, utcnow()))

    # ---------- hälsa ----------
    def heartbeat(self, agent: str, status: str, ok: bool, error: str | None = None,
                  duration: float | None = None, next_run: str | None = None) -> None:
        now = utcnow()
        with self.conn() as c:
            row = c.execute("SELECT consecutive_failures, last_ok FROM heartbeats WHERE agent=?",
                            (agent,)).fetchone()
            fails = 0 if ok else ((row[0] if row else 0) + 1)
            last_ok = now if ok else (row[1] if row else None)
            c.execute("INSERT OR REPLACE INTO heartbeats VALUES (?,?,?,?,?,?,?,?)",
                      (agent, now, last_ok, status, fails, error, next_run, duration))

    def get_heartbeats(self) -> pd.DataFrame:
        with self.conn() as c:
            return pd.read_sql_query("SELECT * FROM heartbeats ORDER BY agent", c)

    def add_report(self, path: str, summary: dict) -> None:
        with self.conn() as c:
            c.execute("INSERT INTO reports (ts, path, summary) VALUES (?,?,?)",
                      (utcnow(), path, json.dumps(summary, ensure_ascii=False, default=str)))
