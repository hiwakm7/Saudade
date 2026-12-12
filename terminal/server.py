"""Terminalen – en lokal webbpanel som visar allt agenterna gör.

    python main.py terminal                 # öppna http://localhost:8050
    python main.py daemon --terminal        # agenterna + terminalen i samma process

Inga extra paket behövs (Pythons inbyggda webbserver). Panelen läser samma databas som
agenterna och uppdateras automatiskt. Som standard nås den bara från din egen dator
(127.0.0.1). Vill du nå den från mobilen i hemnätverket startar du med --host 0.0.0.0 och
sätter TERMINAL_TOKEN i .env – då krävs ?token=... i adressen.
"""
from __future__ import annotations

import json
import logging
import math
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import numpy as np
import pandas as pd

from core.base_agent import Context

log = logging.getLogger("terminal")
STATIC = Path(__file__).parent / "index.html"
NY = "America/New_York"


def epoch_s(idx) -> np.ndarray:
    """Sekunder sedan 1970 – fungerar oavsett om pandas lagrar ns (pandas 2) eller µs (pandas 3)."""
    idx = pd.DatetimeIndex(idx)
    idx = idx.tz_localize("UTC") if idx.tz is None else idx.tz_convert("UTC")
    return ((idx - pd.Timestamp("1970-01-01", tz="UTC")) // pd.Timedelta(seconds=1)).to_numpy()


# ------------------------------------------------------------------ JSON-säker konvertering
def clean(o):
    if isinstance(o, dict):
        return {str(k): clean(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [clean(v) for v in o]
    if isinstance(o, (np.integer,)):
        return int(o)
    if isinstance(o, (float, np.floating)):
        return None if math.isnan(o) or math.isinf(o) else float(o)
    if isinstance(o, (pd.Timestamp,)):
        return o.isoformat()
    if o is pd.NaT:
        return None
    return o


def records(df: pd.DataFrame) -> list[dict]:
    return [] if df is None or df.empty else clean(df.to_dict("records"))


# ------------------------------------------------------------------ API
class Api:
    def __init__(self, ctx: Context):
        self.ctx, self.store, self.bus, self.cfg = ctx, ctx.store, ctx.bus, ctx.config

    def _latest(self, topic: str) -> dict:
        m = self.bus.latest(topic)
        return {"ts": m.ts, **m.payload} if m else {}

    # översikt
    def overview(self, q) -> dict:
        hb = self.store.get_heartbeats()
        risk = self._latest("risk.review")
        sig = self._latest("signal.proposal")
        names = {"00": "Projektledare", "01": "Riskmanager", "02": "Datainsamlare", "03": "Analytiker",
                 "04": "Drift", "05": "Strategi", "06": "Veckorapportör"}
        hb["namn"] = hb["agent"].map(names)
        since = (pd.Timestamp.now(tz="UTC") - pd.Timedelta(days=2)).isoformat()
        return {
            "agenter": records(hb), "demo": self.ctx.demo,
            "risk": risk.get("total_risk"), "makroflaggor": risk.get("makroregim", {}).get("flaggor", []),
            "strategikritik": risk.get("strategikritik", []),
            "sammanfattning": sig.get("sammanfattning", {}), "facit": sig.get("facit", {}),
            "oversikt": sig.get("oversikt", {}),
            "godkanda": [{"ts": m.ts, **m.payload} for m in self.bus.recent("signal.approved", since=since, limit=30)],
            "volymlarm": [dict(ts=m.ts, **a) for m in self.bus.recent("volume.alert", since=since, limit=50)
                          for a in m.payload.get("larm", [])][:40],
            "fel": [{"ts": m.ts, "agent": m.payload.get("agent"), "fel": m.payload.get("error")}
                    for m in self.bus.recent("ops.error", since=since, limit=20)],
            "drift": self._latest("ops.health"),
            "server_tid": pd.Timestamp.now(tz="Europe/Stockholm").isoformat(timespec="seconds"),
        }

    # signaler + riskgranskning
    def signals(self, q) -> dict:
        sig = self._latest("signal.proposal")
        risk = {(r["ticker"], r.get("strategi"), r.get("tidsram")): r
                for r in self._latest("risk.review").get("signalgranskning", [])}
        rows = []
        for s in sig.get("signals", []):
            r = risk.get((s["ticker"], s.get("strategi"), s.get("tidsram")), {})
            bt = s.get("backtest", {})
            rows.append({k: s.get(k) for k in ("ticker", "namn", "strategi", "tidsram", "action", "status", "lage",
                                                "entry", "stop", "mal", "senaste_kurs", "skal", "kontext", "filter_historik",
                                                "senaste_affarer", "steg1_vardering", "steg2_smart_money",
                                                "steg3_nyheter", "historik_dagar")}
                        | {"slutligt": r.get("slutligt_forslag"), "beslut": r.get("beslut"),
                           "max_position": r.get("max_positionsstorlek"), "invandningar": r.get("invandningar", []),
                           "bt_affarer": bt.get("antal_affarer"), "bt_traff": bt.get("traffsakerhet"),
                           "bt_snitt_r": bt.get("snitt_r"), "bt_maxdd": bt.get("max_drawdown"),
                           "bt_sharpe": bt.get("sharpe"), "oos_sharpe": s.get("backtest_oos", {}).get("sharpe"),
                           "ej_backtestbar": bt.get("ej_backtestbar", False)})
        return {"ts": sig.get("ts"), "signaler": clean(rows), "kandidater": sig.get("s3_kandidater", [])}

    # kursdata + likviditetsnivåer för diagrammet
    def bars(self, q) -> dict:
        t = q.get("ticker", ["NQ=F"])[0]
        iv = q.get("interval", ["5m"])[0]
        n = int(q.get("n", [400])[0])
        if iv in ("1d", "1wk"):
            df = self.store.get_prices(t)
            if df.empty:
                return {"ticker": t, "bars": []}
            df = df[["open", "high", "low", "close", "volume"]]
            if iv == "1wk":
                df = df.resample("W-FRI").agg({"open": "first", "high": "max", "low": "min", "close": "last",
                                               "volume": "sum"}).dropna()
            ts = epoch_s(df.index)
        else:
            src = "60m" if iv in ("60m", "4h") else iv
            since = (pd.Timestamp.now(tz="UTC") - pd.Timedelta(days=5 if src == "5m" else 400)).strftime("%Y-%m-%dT%H:%M:%SZ")
            df = self.store.get_bars(t, src, since=since)
            if df.empty:
                return {"ticker": t, "bars": []}
            if iv == "4h":
                df = df.tz_convert(NY).resample("4h", offset="2h").agg(
                    {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"}).dropna().tz_convert("UTC")
            ts = epoch_s(df.index)
        df = df.assign(t=ts).tail(n)
        out = {"ticker": t, "namn": self.ctx.universe.name(t), "interval": iv,
               "bars": clean(df[["t", "open", "high", "low", "close", "volume"]].values.tolist())}
        if iv == "5m":
            out.update(self._levels(t))
        from terminal.saudade import chart_extras            # nivåstatus, händelsemarkörer, kurs (Saudade)
        out.update(clean(chart_extras(self.store, self.cfg, t, iv, df)))
        return out

    def _levels(self, t: str) -> dict:
        """Kör strategi 1:s motor och returnerar orörda nivåer, väntande setups och senaste affärer."""
        from strategy.liquidity import intraday_levels, run_engine
        p = self.cfg.get_path("strategies.s1_intraday", {})
        bars = self.store.get_bars(t, p.get("timeframe", "5m"))
        if len(bars) < 100:
            return {}
        pair = self.cfg.get_path("strategies.smt_pairs", {}).get(t)
        pb = self.store.get_bars(pair, p.get("timeframe", "5m")) if pair else None
        ev = self.store.get_events(p.get("news_events", ["CPI", "NFP", "FOMC"]))
        lv = intraday_levels(bars, p, ev)
        plv = intraday_levels(pb, p, ev) if pb is not None and not pb.empty else None
        trades, pending = run_engine(bars, lv, pb, plv, p)
        now = bars.index[-1]
        active = [{"namn": l.name, "pris": l.price, "sida": l.side} for l in lv
                  if l.active_from <= now < l.expires and not l.consumed]
        return {"nivaer": clean(active[-12:]),
                "affarer": clean([{"in": int(x.entry_ts.timestamp()), "ut": int(x.exit_ts.timestamp()) if x.exit_ts else None,
                                   "riktning": x.direction, "entry": x.entry, "stop": x.stop, "mal": x.target,
                                   "r": x.r, "niva": x.level} for x in trades[-20:]]),
                "vantande": clean([{"riktning": s.direction, "niva": s.level.name, "fvg": list(s.fvg)} for s in pending])}

    def macro(self, q) -> dict:
        meta = self.store.list_series()
        sid = q.get("serie", [None])[0]
        out = {"serier": records(meta[["source", "series_id", "name"]])}
        if sid:
            row = meta[meta.series_id == sid]
            if not row.empty:
                s = self.store.get_series(row.source.iloc[0], sid)
                s = s[s.index >= s.index[-1] - pd.DateOffset(years=int(q.get("ar", [10])[0]))] if not s.empty else s
                out["data"] = clean([[int(pd.Timestamp(d).timestamp()), v] for d, v in s.items()])
                out["namn"] = row.name.iloc[0]
        ana = self._latest("analysis.report").get("makro", {})
        out.update({k: ana.get(k) for k in ("senaste", "inflation", "rantebesked", "prognoser", "realranta_usa",
                                            "realranta_sverige", "rantekurva_usa", "rantekurva_sverige", "usa_10y_2y")})
        ev = self.store.get_events()
        nxt = ev[ev["ts"] >= pd.Timestamp.now(tz="UTC")].head(10)
        out["kalender"] = [{"typ": k, "tid": t.tz_convert("America/New_York" if k.startswith("RAPPORT ") else
                                                      "Europe/Stockholm").strftime("%a %d %b" if k.startswith("RAPPORT ")
                                                                                   else "%a %d %b %H:%M")}
                           for k, t in zip(nxt["kind"], nxt["ts"])]
        return clean(out)

    def market(self, q) -> dict:
        ana = self._latest("analysis.report")
        assets = ana.get("tillgangar", {})
        rows = [{"ticker": t, **{k: a.get(k) for k in ("namn", "senaste", "avk_1d", "avk_1m", "avk_3m", "avk_12m",
                                                        "rsi14", "vol_20d", "avstand_sma200", "drawdown_fran_topp",
                                                        "nyheter_sentiment", "index")}} for t, a in assets.items()]
        return clean({"ts": ana.get("ts"), "huvudinstrument": ana.get("huvudinstrument", []), "rader": rows,
                      "bredd": ana.get("bredd", {}), "topplistor": ana.get("topplistor", {})})

    def news(self, q) -> dict:
        t = q.get("ticker", [None])[0] or None
        imp = q.get("impact", [None])[0] or None
        df = self.store.get_news(t, limit=int(q.get("n", [150])[0]), impact=imp)
        return {"nyheter": records(df[["ticker", "published", "title", "link", "source", "sentiment", "impact", "kategori"]]
                                   if not df.empty else df)}

    def insider(self, q) -> dict:
        land = q.get("land", [None])[0]
        df = self.store.get_insider(since=(pd.Timestamp.today() - pd.Timedelta(days=int(q.get("dagar", [30])[0]))).strftime("%Y-%m-%d"))
        if land and not df.empty:
            df = df[df["land"] == land]
        return {"affarer": records(df.head(300))}

    def journal(self, q) -> dict:
        j = self.store.journal()
        return {"poster": records(j.sort_values("opened", ascending=False).head(300) if not j.empty else j),
                "sammanfattning": self._latest("signal.proposal").get("facit", {})}

    def logs(self, q) -> dict:
        p = self.cfg.path("general.log_dir") / "agents.log"
        lines = []
        if p.exists():
            with open(p, "rb") as f:
                f.seek(max(0, p.stat().st_size - 60_000))
                lines = f.read().decode("utf-8", "replace").splitlines()[-int(q.get("n", [250])[0]):]
        return {"rader": lines}

    def reports(self, q) -> dict:
        d = self.ctx.reports_dir
        files = sorted([f.name for f in d.glob("*.html")], reverse=True)    # nyast först inom varje slag
        pre = ("sammanfattning_", "analys_", "dagsrapport_", "veckorapport_")
        files = [f for p in pre for f in [x for x in files if x.startswith(p)][:12]] + \
            [f for f in files if not f.startswith(pre)][:12]
        return {"filer": files}

    def coverage(self, q) -> dict:
        """Datatäckning: hur långt bakåt varje källa går och att den fylls på framåt."""
        Q = [
            ("Dagskurser", "SELECT MIN(date), MAX(date), COUNT(*), COUNT(DISTINCT ticker) FROM prices"),
            ("5-minutersstaplar", "SELECT MIN(ts), MAX(ts), COUNT(*), COUNT(DISTINCT ticker) FROM bars WHERE interval='5m'"),
            ("60-minutersstaplar", "SELECT MIN(ts), MAX(ts), COUNT(*), COUNT(DISTINCT ticker) FROM bars WHERE interval='60m'"),
            ("Makroserier", "SELECT MIN(date), MAX(date), COUNT(*), COUNT(DISTINCT series_id) FROM series"),
            ("Nyhetskalender (CPI/NFP/FOMC)", "SELECT MIN(ts), MAX(ts), COUNT(*), COUNT(DISTINCT kind) FROM events"),
            ("Insynshandel USA", "SELECT MIN(datum), MAX(datum), COUNT(*), COUNT(DISTINCT ticker) FROM insider WHERE land='USA'"),
            ("Insynshandel Sverige", "SELECT MIN(datum), MAX(datum), COUNT(*), COUNT(DISTINCT ticker) FROM insider WHERE land='Sverige'"),
            ("Mörkpool-proxy (FINRA)", "SELECT MIN(date), MAX(date), COUNT(*), COUNT(DISTINCT ticker) FROM daily_metrics WHERE metric='dp_short_ratio'"),
            ("Gamma-nivåer (sparas dagligen)", "SELECT MIN(date), MAX(date), COUNT(*), COUNT(DISTINCT ticker) FROM daily_metrics WHERE metric LIKE 'gex_%'"),
            ("Optionsflöden (sparas dagligen)", "SELECT MIN(date), MAX(date), COUNT(*), COUNT(DISTINCT ticker) FROM daily_metrics WHERE metric LIKE 'opt_%'"),
            ("Nyckeltal (ögonblicksbilder)", "SELECT MIN(asof), MAX(asof), COUNT(*), COUNT(DISTINCT ticker) FROM fundamentals"),
            ("Nyheter", "SELECT MIN(published), MAX(published), COUNT(*), COUNT(DISTINCT ticker) FROM news"),
            ("Facit-journal (framåttest)", "SELECT MIN(opened), MAX(opened), COUNT(*), COUNT(DISTINCT ticker) FROM journal"),
        ]
        rows = []
        with self.store.conn() as c:
            for name, sql in Q:
                a, b, n, k = c.execute(sql).fetchone()
                rows.append({"data": name, "fran": (a or "")[:10], "till": (b or "")[:16].replace("T", " "),
                             "rader": n, "symboler": k})
        fc = self._latest("analysis.report").get("makro", {}).get("prognosuppfoljning", {})
        return {"tackning": rows, "prognosuppfoljning": fc}

    def relevance(self, q) -> dict:
        """Aktualitetsrankning (agent 03): topp-listan med poäng 0–100 och skäl."""
        r = self.store.kv_get("aktualitet") or self._latest("analysis.report").get("aktualitet") or {}
        return clean({"ts": r.get("ts"), "rankning": r.get("rankning", []), "vikter": r.get("vikter", {})})

    def analyses(self, q) -> dict:
        """Senaste dags- och veckoanalys (block för terminalens Rapporter-flik)."""
        return clean({"dag": self.store.kv_get("analys:dag"), "vecka": self.store.kv_get("analys:vecka"),
                      "sammanfattning": self.store.kv_get("rapport:sammanfattning"),
                      "filer": self.store.kv_get("rapport:filer") or {}})

    def outlooks(self, q) -> dict:
        """Institutionella outlooks: konsensus per fokusinstrument, vyer och track record (fliken Marknad)."""
        from analysis.market_data import focus_list
        from analysis.outlooks import api_payload
        return clean(api_payload(self.store, focus_list(self.ctx.config)))

    def datastatus(self, q) -> dict:
        """Ålder och källa för 5m-data per huvudinstrument + när Yahoo-spärren upphör.
        I Saudade visas bara sammanfattningen (statuspunkten i huvudet)."""
        from core import freshness
        from data_sources.yahoo_guard import YahooGuard
        from terminal.saudade import data_summary
        rows = freshness.data_status(self.store, list(self.ctx.universe.instruments), "5m")
        rows = [{k: r[k] for k in ("ticker", "senaste_stapel", "minuter", "kalla", "farg", "handelstid")} for r in rows]
        return {"rader": rows, "status": data_summary(rows),
                "yahoo": YahooGuard(self.store).status(),
                "skapad": pd.Timestamp.now(tz="UTC").isoformat(timespec="seconds")}

    # ------------------------------------------------------------ Saudade
    def meta(self, q) -> dict:
        """Instrumentgrupper för grafen, tidsramar och risk per affär ur config."""
        from terminal.saudade import CHART_GROUPS, INTERVALS
        u = self.ctx.universe
        st = self.cfg.get_path("strategies", {}) or {}
        return clean({"grupper": {g: [{"ticker": t, "namn": u.name(t)} for t in ts] for g, ts in CHART_GROUPS.items()},
                      "tidsramar": INTERVALS, "demo": self.ctx.demo,
                      "risk_per_affar": {k: (v or {}).get("risk_per_trade") for k, v in st.items()
                                         if isinstance(v, dict) and "risk_per_trade" in v},
                      "server_tid": pd.Timestamp.now(tz="UTC").isoformat(timespec="seconds")})

    def proposals(self, q) -> dict:
        """Förslag att agera på: bara KÖP/SÄLJ som agent 01 godkänt, samt BEVAKA."""
        from terminal.saudade import proposals
        return clean({"ts": self._latest("signal.proposal").get("ts"),
                      **proposals(self.signals({})["signaler"], self.cfg)})

    def calendar(self, q) -> dict:
        from terminal.saudade import CHART_TICKERS, calendar
        return clean(calendar(self.store, CHART_TICKERS))

    def expect(self, q) -> dict:
        from terminal.saudade import expectations
        return clean(expectations(self.store, self.cfg, q.get("ticker", ["NQ=F"])[0]))

    def instruments(self, q) -> dict:
        from terminal.saudade import instrument_cards, movers, pair_table
        return clean({"kort": instrument_cards(self.store, self.ctx.universe), "par": pair_table(self.store, self.bus),
                      "rorelser": movers(self.store, self.bus)})

    def alerts(self, q) -> dict:
        """Volymlarm (multipel mot 20-dagarssnitt och z-värde) för Signaler-sidan."""
        from terminal.saudade import volume_alerts
        return clean({"volymlarm": volume_alerts(self.store, self.bus)})

    def macrokeys(self, q) -> dict:
        """Nyckeltal USA/SE och räntekurvor 2/5/10 år."""
        from terminal.saudade import macro_keys
        return clean(macro_keys(self.store))

    def facit(self, q) -> dict:
        from terminal.saudade import facit
        return clean(facit(self.store))

    def symbols(self, q) -> dict:
        u = self.ctx.universe
        return {"instrument": [{"ticker": t, "namn": v.get("name", t)} for t, v in u.instruments.items()],
                "aktier": u.stocks()}


ROUTES = {"/api/overview": "overview", "/api/signals": "signals", "/api/bars": "bars", "/api/macro": "macro",
          "/api/market": "market", "/api/news": "news", "/api/insider": "insider", "/api/journal": "journal",
          "/api/logs": "logs", "/api/reports": "reports", "/api/symbols": "symbols", "/api/coverage": "coverage", "/api/outlooks": "outlooks",
          "/api/relevance": "relevance", "/api/analyses": "analyses", "/api/datastatus": "datastatus",
          "/api/meta": "meta", "/api/proposals": "proposals", "/api/calendar": "calendar", "/api/expect": "expect",
          "/api/instruments": "instruments", "/api/facit": "facit", "/api/alerts": "alerts",
          "/api/macrokeys": "macrokeys"}


def make_handler(api: Api, token: str):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):  # tyst – agenternas logg räcker
            pass

        def _send(self, code: int, body: bytes, ctype: str):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            u = urlparse(self.path)
            q = parse_qs(u.query)
            if token and q.get("token", [""])[0] != token:
                return self._send(401, "Fel eller saknad token".encode(), "text/plain; charset=utf-8")
            try:
                if u.path in ("/", "/index.html"):
                    return self._send(200, STATIC.read_bytes(), "text/html; charset=utf-8")
                if u.path.startswith("/rapporter/"):
                    f = (api.ctx.reports_dir / Path(u.path).name)
                    if f.exists() and f.suffix in (".html", ".png"):
                        return self._send(200, f.read_bytes(), "text/html; charset=utf-8" if f.suffix == ".html" else "image/png")
                    return self._send(404, b"saknas", "text/plain")
                if u.path in ROUTES:
                    data = getattr(api, ROUTES[u.path])(q)
                    return self._send(200, json.dumps(data, ensure_ascii=False, default=str).encode(), "application/json")
                return self._send(404, b"saknas", "text/plain")
            except Exception as e:  # noqa: BLE001
                log.exception("Terminal-API-fel")
                return self._send(500, json.dumps({"fel": f"{type(e).__name__}: {e}"}).encode(), "application/json")
    return Handler


def serve(ctx: Context, host: str = "127.0.0.1", port: int = 8050, background: bool = False):
    token = os.environ.get("TERMINAL_TOKEN", "")
    if host not in ("127.0.0.1", "localhost") and not token:
        log.warning("Terminalen nås från nätverket utan TERMINAL_TOKEN – sätt en token i .env")
    httpd = ThreadingHTTPServer((host, port), make_handler(Api(ctx), token))
    url = f"http://{'localhost' if host in ('127.0.0.1', '0.0.0.0') else host}:{port}" + (f"/?token={token}" if token else "")
    log.info("Terminalen körs på %s", url)
    print(f"\n  Terminalen: {url}\n")
    if background:
        threading.Thread(target=httpd.serve_forever, daemon=True, name="terminal").start()
        return httpd
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    return httpd
