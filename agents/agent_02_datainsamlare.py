"""Agent 02 – Datainsamlare.

Körs var 5:e minut; varje deljobb har ett eget intervall ([data.refresh_minutes] i config):
  * indexlistor (S&P 500, Nasdaq 100, OMXS30) – varje vecka
  * dagskurser och volym för alla symboler – varje timme
  * 5-minutersstaplar (strategi 1 + volymlarm) och 60-minutersstaplar (strategi 2)
  * makro: Fed/Riksbanken/räntor/KPI/arbetslöshet (FRED, Riksbanken, SCB, Eurostat)
  * händelsekalender: KPI, NFP, FOMC (FRED) och OPEX
  * optioner: gamma-nivåer för index-/råvaru-ETF:er, ovanligt optionsflöde för kandidater (strategi 3)
  * mörkpool-proxy (FINRA), insynshandel USA (SEC Form 4) och Sverige (Finansinspektionen), 13F
  * nyckeltal, nyheter, geopolitiska rubriker
Ett deljobb som fallerar stoppar inte de andra; felen rapporteras till agent 01 och 04.

Yahoo: vid första 429-svaret spärras alla Yahoo-anrop (data_sources/yahoo_guard.py) resten av
körningen och tills spärren löpt ut. 5m/60m-staplar hämtas då från reservkällor där sådana finns
(data_sources/fallback.py); övriga symboler hoppas över och markeras som gamla.
Intradagsstaplarna hämtas före dagskurserna så att de ~560 dagskursanropen inte hinner utlösa spärren först.
"""
from __future__ import annotations

import time

import pandas as pd

from core.base_agent import BaseAgent
from core.bus import DATA_UPDATE, SIGNALS
from core.http import make_session
from core.storage import utcnow
from data_sources import demo, events, fallback, flows, insider, macro, market, news, news_impact, options
from data_sources.yahoo_guard import YahooBlocked, YahooGuard

INSIDER_NEW = "insider.new"


class Agent02Datainsamlare(BaseAgent):
    agent_id = "02"
    name = "Datainsamlare"
    role = "Hämtar kurser, bolagsrapporter, nyckeltal, nyheter, insynshandel och makrodata"

    # intraday och hourly_bars FÖRE daily_prices: staplarna till strategi 1/2 ska hämtas innan Yahoo hinner spärra
    JOBS = ["universe", "intraday", "hourly_bars", "daily_prices", "macro", "events", "fundamentals",
            "options", "darkpool", "insider", "news", "geopolitics", "forexfactory"]
    DEFAULT_MIN = {"universe": 60 * 24, "daily_prices": 60, "intraday": 5, "hourly_bars": 60, "macro": 720,
                   "events": 720, "fundamentals": 60, "options": 240, "darkpool": 720, "insider": 60,
                   "news": 60, "geopolitics": 60, "forexfactory": 60}

    def step(self, force: bool = False, only: list[str] | None = None) -> dict:
        self.session = make_session(self.cfg.user_agent())
        self.ysession = make_session(self.cfg.user_agent(), retry_429=False)   # Yahoo: 429 ska inte göras om
        self.yahoo = YahooGuard.from_config(self.store, self.cfg)
        self.yahoo_skipped: dict[str, list[str]] = {}
        self.used_fallback: dict[str, dict] = {}      # "BTC-USD:5m" -> källa och orsak
        self.stale: dict[str, list[str]] = {}         # symboler utan reservkälla som inte kunde uppdateras
        self.errors: list[dict] = []
        self.pause = 0 if self.ctx.demo else self.cfg.get_path("market.pause_between_calls", 0.3)
        mins = {**self.DEFAULT_MIN, **self.cfg.get_path("data.refresh_minutes", {})}
        results: dict = {}
        if not self.ctx.demo:
            try:
                self._fomc_events()
            except Exception as e:  # noqa: BLE001
                self._err("kalender", "FOMC", e)
        low = set(self.cfg.get_path("market.yahoo_block.low_priority_jobs", ["fundamentals", "options"]) or [])
        rest_h = float(self.cfg.get_path("market.yahoo_block.low_priority_pause_hours", 24))
        for job in only or self.JOBS:
            if not force and not self.store.job_due(f"02:{job}", mins[job] / 60):
                continue
            if job in low and not self.ctx.demo and self.yahoo.recently_limited(rest_h):
                # tunga Yahoo-jobb pausas efter en 429 så att kurserna (5m, 60m, dag) får företräde
                self.log.info("Jobb %s pausas – Yahoo svarade 429 de senaste %.0f h", job, rest_h)
                results[job] = {"pausad": f"Yahoo 429 de senaste {rest_h:.0f} h"}
                continue
            t0 = time.time()
            try:
                results[job] = getattr(self, f"_job_{job}")()
                if job not in self.yahoo_skipped:      # spärrat jobb görs om nästa körning
                    self.store.job_done(f"02:{job}")
            except Exception as e:  # noqa: BLE001 – ett jobb får inte stoppa de andra
                self._err(job, "jobb", e)
            self.log.info("Jobb %s klart på %.1fs", job, time.time() - t0)
        for job, items in self.yahoo_skipped.items():
            self.errors.append({"typ": "yahoo-spärr", "objekt": job,
                                "fel": f"Yahoo spärrad till {self.yahoo.until_text()} – {len(items)} anrop hoppades över"
                                       f" ({', '.join(items[:8])}{' …' if len(items) > 8 else ''})"})
        from core import source_health
        pauses = {} if self.ctx.demo else source_health.apply_pauses(self.store, self.errors)
        if not self.ctx.demo:
            source_health.record_history(self.store, self.errors)
        summary = {"jobb": results, "fel": self.errors[:100], "antal_fel": len(self.errors),
                   "felsammanfattning": source_health.summarize(self.errors), "pausade_domaner": pauses,
                   "yahoo": self.yahoo.status(), "yahoo_hoppade_over": self.yahoo_skipped,
                   "reservkallor": self.used_fallback, "gamla": self.stale}
        if results:
            self.send("*", DATA_UPDATE, summary, severity="warning" if self.errors else "info")
        if results and self.errors and all(e["typ"] == "jobb" for e in self.errors) and len(self.errors) >= len(results):
            raise RuntimeError("Alla datajobb misslyckades – kontrollera nätverk/källor")
        return {"korda_jobb": list(results), "antal_fel": len(self.errors),
                "yahoo_sparrad_till": self.yahoo.status()["sparrad_till_lokal"]}

    # ------------------------------------------------------------------ hjälp
    def _start_for(self, last: str | None, overlap_days: int = 10) -> str:
        if not last:
            return self.cfg.get_path("universe.history_start", "2005-01-01")
        return (pd.Timestamp(last) - pd.Timedelta(days=overlap_days)).strftime("%Y-%m-%d")

    def _err(self, kind: str, item: str, e: Exception) -> None:
        self.log.warning("%s %s misslyckades: %s", kind, item, e)
        self.errors.append({"typ": kind, "objekt": item, "fel": f"{type(e).__name__}: {e}"[:300]})

    def _y(self, job: str, item: str, fn, *args, **kwargs):
        """Yahoo-anrop genom spärren. Spärrad → noteras som överhoppat och YahooBlocked kastas vidare."""
        try:
            return self.yahoo.call(fn, *args, **kwargs)
        except YahooBlocked:
            self.yahoo_skipped.setdefault(job, []).append(item)
            raise

    def _sleep(self):
        if self.pause:
            time.sleep(self.pause)

    def _intraday_symbols(self) -> list[str]:
        s1 = self.cfg.get_path("strategies.s1_intraday.instruments", [])
        pairs = self.cfg.get_path("strategies.smt_pairs", {})
        syms = list(self.ctx.universe.instruments) + s1 + [pairs[t] for t in s1 if t in pairs]
        return list(dict.fromkeys(syms))

    def _s3_candidates(self) -> list[str]:
        last = self.bus.latest(SIGNALS)
        return (last.payload.get("s3_kandidater", []) if last else [])[:self.cfg.get_path(
            "strategies.s3_fundamental.max_candidates", 40)]

    # ------------------------------------------------------------------ jobb
    def _job_universe(self) -> dict:
        res = self.ctx.universe.refresh(self.session)
        for f in res.get("fel", []):                     # syns i datafel, driftstatus och SAMMANFATTNING
            idx, _, msg = f.partition(": ")
            self._err("universum", idx, RuntimeError(msg))
        if res.get("kalla") == "reservlista":
            self._err("universum", "lista", RuntimeError(
                "Wikipedia kunde inte nås – reservlistan i repot används (lägg till en.wikipedia.org i Allowed domains)"))
        return res

    def _job_daily_prices(self) -> dict:
        syms = self.ctx.universe.all_symbols()
        ok = 0
        if not self.ctx.demo and market.yf is not None:
            fresh = [t for t in syms if self.store.last_price_date(t)]
            for i in range(0, len(fresh), 100):           # snabb uppdatering i grupper om 100
                try:
                    for t, df in self._y("daily_prices", f"grupp {i}", market.fetch_prices_batch,
                                         fresh[i:i + 100], "1mo").items():
                        self.store.upsert_prices(t, df); ok += 1
                except YahooBlocked:
                    continue
                except Exception as e:  # noqa: BLE001
                    self._err("kurs", f"grupp {i}", e)
            syms = [t for t in syms if not self.store.last_price_date(t)]   # nya symboler: full historik
        provider = self.cfg.get_path("market.provider", "auto")
        stock_start = (pd.Timestamp.today() - pd.DateOffset(
            years=int(self.cfg.get_path("universe.stock_history_years", 3)))).strftime("%Y-%m-%d")
        for t in syms:
            try:
                last = self.store.last_price_date(t)
                start = self._start_for(last)
                if not last and not self.ctx.universe.is_instrument(t):
                    start = max(start, stock_start)     # aktier: kortare historik, instrument: från 2005
                df = (demo.demo_prices(t, start) if self.ctx.demo
                      else self._y("daily_prices", t, market.fetch_prices, self.ysession, t, start, provider))
                self.store.upsert_prices(t, df); ok += 1
            except YahooBlocked:
                continue                                  # inget anrop gjordes – ingen paus behövs
            except Exception as e:  # noqa: BLE001
                self._err("kurs", t, e)
            self._sleep()
        return {"symboler_ok": ok, "totalt": len(self.ctx.universe.all_symbols())}

    def _bars(self, interval: str, symbols: list[str]) -> dict:
        out = {}
        for t in symbols:
            try:
                last = self.store.last_bar_ts(t, interval)
                since = pd.Timestamp(last) - pd.Timedelta(hours=2) if last else None
                if self.ctx.demo:
                    df, src = demo.demo_bars(t, interval, str(since.tz_localize(None)) if since is not None else None), "DEMO"
                else:
                    df, src = self._bars_live(t, interval, since)
                if df is None:
                    continue
                out[t] = self.store.upsert_bars(t, interval, df)
                self.store.kv_set(f"källa:{t}:{interval}", {"kalla": src, "hamtad": utcnow(),
                                                             "senaste_stapel": self.store.last_bar_ts(t, interval)})
            except Exception as e:  # noqa: BLE001
                self._err(f"staplar {interval}", t, e)
            self._sleep()
        return out

    def _bars_live(self, t: str, interval: str, since) -> tuple[pd.DataFrame | None, str | None]:
        """Yahoo i första hand. Spärrat eller fel → reservkälla för SAMMA instrument, annars markeras symbolen som gammal."""
        job = self._bars_job(interval)
        yerr = None
        try:
            return self._y(job, t, market.fetch_intraday, self.ysession, t, interval, since), "Yahoo"
        except YahooBlocked:
            reason = f"Yahoo spärrad till {self.yahoo.until_text()}"
        except Exception as e:  # noqa: BLE001
            reason, yerr = f"Yahoo misslyckades: {type(e).__name__}", e
        if fallback.source_name(t) is None:
            self.stale.setdefault(job, []).append(t)
            if yerr is not None:
                raise yerr
            return None, None
        if yerr is not None:
            self._err(f"staplar {interval}", t, yerr)
        try:
            df, src = fallback.fetch_fallback(self.ysession, self.store, t, interval, since, self.cfg)
        except Exception as e:  # noqa: BLE001 – även TwelveDataLimit
            self.stale.setdefault(job, []).append(t)
            self._err(f"reservkälla {interval}", t, e)
            return None, None
        self.used_fallback[f"{t}:{interval}"] = {"kalla": src, "orsak": reason, "staplar": int(len(df))}
        self.log.info("%s %s: %d staplar från reservkällan %s (%s)", t, interval, len(df), src, reason)
        return df, src

    def _bars_job(self, interval: str) -> str:
        return "hourly_bars" if interval in ("60m", "1h") else "intraday"

    def _job_intraday(self) -> dict:
        interval = self.cfg.get_path("strategies.s1_intraday.timeframe", "5m")
        syms = self._intraday_symbols()
        out = self._bars(interval, syms + [t for t in self._chart_symbols(interval) if t not in syms])
        # 1-minutersstaplar för strategi 7 (Yahoo ger bara de senaste ~30 dagarna – de sparas från och med nu)
        one = self.cfg.get_path("strategies.s7_entry.instruments_1m", []) or []
        if one and "s7_entry" in (self.cfg.get_path("strategies.active", []) or []):
            out["1m"] = self._bars("1m", list(one))
        return out

    def _job_hourly_bars(self) -> dict:
        s2 = self.cfg.get_path("strategies.s2_swing.instruments", [])
        pairs = self.cfg.get_path("strategies.smt_pairs", {})
        syms = list(dict.fromkeys(s2 + [pairs[t] for t in s2 if t in pairs]))
        return self._bars("60m", syms + [t for t in self._chart_symbols("60m") if t not in syms])

    def _chart_symbols(self, interval: str, now: pd.Timestamp | None = None) -> list[str]:
        """Extra staplar för terminalens graf ([[market.chart_intraday]]): bara inom börsens handelstid
        (vardagar, lokal tid) – utom när symbolen saknar staplar helt, då hämtas historiken en gång."""
        now = now if now is not None else pd.Timestamp.now(tz="UTC")
        out = []
        for g in self.cfg.get_path("market.chart_intraday", []) or []:
            local = now.tz_convert(g.get("tz", "UTC"))
            start, end = g.get("session", ["00:00", "23:59"])
            hm = local.strftime("%H:%M")
            open_now = local.dayofweek < 5 and start <= hm <= end
            for t in g.get("tickers", []):
                if open_now or self.ctx.demo or self.store.last_bar_ts(t, interval) is None:
                    out.append(t)
        return list(dict.fromkeys(out))

    def _job_macro(self) -> dict:
        out = {}
        fred_key = self.cfg.secret("macro.fred.api_key_env")
        for sid, name in self.cfg.get_path("macro.fred.series", {}).items():
            out[sid] = self._one_series("FRED", sid, name,
                                        lambda s, sid=sid: macro.fetch_fred(self.session, sid, s, fred_key))
        rb_key = self.cfg.secret("macro.riksbank.api_key_env")
        pause = 0 if self.ctx.demo else self.cfg.get_path("macro.riksbank.min_seconds_between_calls", 13)
        for i, (sid, name) in enumerate(self.cfg.get_path("macro.riksbank.series", {}).items()):
            if i and pause and not rb_key:
                time.sleep(pause)
            out[sid] = self._one_series("RIKSBANK", sid, name,
                                        lambda s, sid=sid: macro.fetch_riksbank(self.session, sid, s, api_key=rb_key))
        for sid, spec in self.cfg.get_path("macro.url_series", {}).items():
            def fetch(_s, spec=spec):
                s = macro.fetch_scb(self.session, spec["url"])
                if spec.get("transform") == "yoy":
                    s = ((s / s.shift(12) - 1) * 100).dropna()
                return s
            out[sid] = self._one_series(spec.get("source", "URL"), sid, spec.get("name", sid), fetch)
        return out

    def _one_series(self, source: str, sid: str, name: str, fetch) -> dict | None:
        try:
            start = self._start_for(self.store.last_series_date(source, sid), overlap_days=60)
            s = demo.demo_series(sid, start) if self.ctx.demo else fetch(start)
            n = self.store.upsert_series(source, sid, s, name)
            return {"kalla": source, "rader": n, "senaste": self.store.last_series_date(source, sid)}
        except Exception as e:  # noqa: BLE001
            self._err("makro", f"{source}:{sid}", e)
            return None

    def _job_events(self) -> dict:
        out = {}
        times = self.cfg.get_path("events.times_new_york", {})
        if self.ctx.demo:
            tick = self._earnings_tickers()
            hist = demo.demo_earnings_history(tick)
            for kind, ts in {**demo.demo_events(), **demo.demo_earnings(tick)}.items():
                out[kind] = self.store.upsert_events(kind, ts + hist.get(kind, []), "DEMO")
            return out
        out.update(self._earnings_dates())
        tick = self._earnings_tickers()
        if tick:                                   # tyst fel blir synligt: inga rapportdatum alls i databasen
            with self.store.conn() as c:
                n = c.execute("SELECT COUNT(*) FROM events WHERE kind LIKE 'RAPPORT %' AND ts>=?",
                              (pd.Timestamp.now(tz="UTC").strftime("%Y-%m-%dT%H:%M:%SZ"),)).fetchone()[0]
            if not n and "events" not in self.yahoo_skipped:
                self.errors.append({"typ": "kalender", "objekt": "Mag7-rapporter",
                                    "fel": "Inga kommande rapportdatum kunde hämtas (yfinance) – rapportmarkörer "
                                           "och rapportreaktioner för Mag7 saknas"})
        key = self.cfg.secret("macro.fred.api_key_env")
        if key:
            for kind, rid in self.cfg.get_path("events.fred_release_ids", {}).items():
                try:
                    days = events.fred_release_dates(self.session, int(rid), key,
                                                     self.cfg.get_path("universe.history_start", "2005-01-01"))
                    out[kind] = self.store.upsert_events(kind, events.at_ny_time(days, times.get(kind, "08:30")), "FRED")
                except Exception as e:  # noqa: BLE001
                    self._err("kalender", kind, e)
        out["FOMC"] = self._fomc_events()
        if "NFP" not in out:
            days = events.first_fridays(self.cfg.get_path("universe.history_start", "2005-01-01"))
            out["NFP"] = self.store.upsert_events("NFP", events.at_ny_time(days, times.get("NFP", "08:30")),
                                                  "uppskattning (första fredagen)")
        if "CPI" not in out:
            self.errors.append({"typ": "kalender", "objekt": "CPI",
                                "fel": "KPI-datum kräver FRED_API_KEY i .env – CPI-nivåer används inte"})
        return out

    def _job_forexfactory(self) -> dict:
        """ForexFactorys veckokalender (bara USD): alla siffror och tal med prognos och föregående värde."""
        from data_sources import forexfactory as ff
        if self.ctx.demo:
            return {"hoppad": "demo"}
        countries = [c.upper() for c in self.cfg.get_path("forexfactory.countries", ["USD"])]
        s = make_session(self.cfg.user_agent(), retries=1, retry_429=False)   # täta omförsök spärrar flödet
        try:
            return ff.fetch(s, self.store, countries)
        except Exception as e:  # noqa: BLE001
            self._err("kalender", "ForexFactory", e)
            return {"fel": str(e)[:200]}

    def _fomc_events(self) -> int:
        """FOMC = bara beslutsdagarna i config (federalreserve.gov). Tidigare felaktiga FOMC-rader
        (t.ex. dagliga FRED-publiceringsdatum) tas bort så att de inte skapar falska nyhetsnivåer."""
        times = self.cfg.get_path("events.times_new_york", {})
        days = sorted({pd.Timestamp(d).date() for d in self.cfg.get_path("events.fomc_decision_days", [])})
        keep = {t.tz_convert("UTC").strftime("%Y-%m-%dT%H:%M:%SZ")
                for t in events.at_ny_time(days, times.get("FOMC", "14:00"))}
        with self.store.conn() as c:
            stored = [r[0] for r in c.execute("SELECT ts FROM events WHERE kind='FOMC'")]
            wrong = [t for t in stored if t not in keep]
            c.executemany("DELETE FROM events WHERE kind='FOMC' AND ts=?", [(t,) for t in wrong])
        if wrong:
            self.log.info("FOMC: %d felaktiga datum borttagna", len(wrong))
        return self.store.upsert_events("FOMC", events.at_ny_time(days, times.get("FOMC", "14:00")),
                                        "federalreserve.gov (config)")

    def _earnings_tickers(self) -> list[str]:
        return list(self.cfg.get_path("news.focus_tickers", []) or [])

    def _earnings_dates(self) -> dict:
        """Nästa rapportdatum för Mag7 via yfinance, sparas som events med kind "RAPPORT AAPL" osv."""
        out = {}
        for t in self._earnings_tickers():
            try:
                days = self._y("events", f"RAPPORT {t}", market.fetch_earnings_dates, t)
                if days:
                    with self.store.conn() as c:     # ersätt tidigare uppskattningar framåt i tiden
                        c.execute("DELETE FROM events WHERE kind=? AND ts>=?",
                                  (f"RAPPORT {t}", pd.Timestamp.now(tz="UTC").strftime("%Y-%m-%dT%H:%M:%SZ")))
                    out[f"RAPPORT {t}"] = self.store.upsert_events(f"RAPPORT {t}", days, "yfinance (datum, tid okänd)")
            except YahooBlocked:
                continue
            except Exception as e:  # noqa: BLE001
                self._err("kalender", f"RAPPORT {t}", e)
            # historiska rapporttider (med klockslag) för händelsestudien – en gång per vecka och bolag
            key = f"rapporthistorik:{t}"
            last = self.store.kv_get(key)
            if last and pd.Timestamp.now(tz="UTC") - pd.Timestamp(last) < pd.Timedelta(days=7):
                continue
            # källa 1: SEC EDGAR (8-K punkt 2.02, med klockslag) – kräver bara sec.gov, som fundamenta.
            # Källa 2 (reserv): yfinance get_earnings_dates (kräver finance.yahoo.com).
            past, src, errs = [], "", []
            now_utc = pd.Timestamp.now(tz="UTC")
            try:
                past = [d for d in market.fetch_earnings_history_sec(self.session, t) if d < now_utc]
                src = "SEC 8-K 2.02"
            except Exception as e:  # noqa: BLE001
                errs.append(f"SEC: {e}")
            if not past:
                try:
                    past = [d for d in self._y("events", f"RAPPORTHISTORIK {t}", market.fetch_earnings_history, t)
                            if d < now_utc]
                    src = "yfinance get_earnings_dates"
                except YahooBlocked:
                    pass
                except Exception as e:  # noqa: BLE001
                    errs.append(f"Yahoo: {e}")
            if past:
                with self.store.conn() as c:     # passerade uppskattningar utan klockslag ersätts av utfallet
                    c.execute("DELETE FROM events WHERE kind=? AND ts<? AND source LIKE 'yfinance (datum%'",
                              (f"RAPPORT {t}", now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")))
                self.store.upsert_events(f"RAPPORT {t}", past, src)
                self.store.kv_set(key, now_utc.isoformat())
            elif errs:
                self._err("kalender", f"RAPPORTHISTORIK {t}", RuntimeError("; ".join(errs)))
        return out

    def _job_fundamentals(self) -> dict:
        refresh_days = self.cfg.get_path("market.fundamentals_refresh_days", 7)
        per_run = self.cfg.get_path("market.fundamentals_per_run", 60)
        cutoff = (pd.Timestamp.today() - pd.Timedelta(days=refresh_days)).strftime("%Y-%m-%d")
        with self.store.conn() as c:
            last = dict(c.execute("SELECT ticker, MAX(asof) FROM fundamentals GROUP BY ticker").fetchall())
        due = sorted((t for t in self.ctx.universe.stocks() if last.get(t, "") < cutoff), key=lambda t: last.get(t, ""))
        asof = pd.Timestamp.today().strftime("%Y-%m-%d")
        done = 0
        for t in due[:per_run]:
            try:
                if self.ctx.demo:
                    m, src = demo.demo_fundamentals(t), "DEMO"
                else:
                    try:
                        m, src = self._y("fundamentals", t, market.fetch_fundamentals, self.session, t)
                    except YahooBlocked:              # spärrad: SEC EDGAR för USA, övriga väntar
                        m, src = market.fetch_fundamentals(self.session, t, use_yahoo=False)
                        if not m:
                            continue
                if m:
                    self.store.upsert_fundamentals(t, m, asof, src)
                done += 1
            except Exception as e:  # noqa: BLE001
                self._err("nyckeltal", t, e)
            self._sleep()
        # historiskt P/E för kandidater i strategi 3 (USA, SEC)
        for t in self._s3_candidates():
            if self.ctx.demo or "." in t or self.store.kv_get(f"pehist:{t}") is not None:
                continue
            try:
                self.store.kv_set(f"pehist:{t}", market.pe_history(self.session, t, self.store.get_prices(t)) or {})
            except Exception as e:  # noqa: BLE001
                self._err("P/E-historik", t, e)
            self._sleep()
        return {"uppdaterade": done, "kvar_i_ko": max(0, len(due) - per_run)}

    def _job_options(self) -> dict:
        out = {"gamma": {}, "flode": {}}
        maxexp = self.cfg.get_path("options.max_expirations", 6)
        for proxy in sorted(set(self.cfg.get_path("options.proxies", {}).values())):
            try:
                if self.ctx.demo:
                    px = self.store.get_prices(proxy)
                    spot = float(px["close"].iloc[-1]) if not px.empty else 100.0
                    g = demo.demo_gex(proxy, spot)
                else:
                    spot, chains = self._y("options", proxy, options.load_chains, proxy, maxexp)
                    g = options.gamma_levels(spot, chains)
                self.store.kv_set(f"gex:{proxy}", g)
                day = pd.Timestamp.today().strftime("%Y-%m-%d")
                self.store.upsert_daily_metric([(proxy, f"gex_{k}", day, float(g[k])) for k in
                                                ("total_gex_mdr", "call_wall", "put_wall", "gamma_flip", "spot")
                                                if g.get(k) is not None])
                out["gamma"][proxy] = g.get("regim")
            except YahooBlocked:
                continue
            except Exception as e:  # noqa: BLE001
                self._err("optioner", proxy, e)
            self._sleep()
        p3 = self.cfg.get_path("strategies.s3_fundamental", {})
        for t in self._s3_candidates():
            if t.endswith(".ST"):
                continue                       # inga svenska optionsdata från Yahoo
            try:
                if self.ctx.demo:
                    f = demo.demo_flow(t)
                else:
                    spot, chains = self._y("options", t, options.load_chains, t, 4)
                    f = options.unusual_activity(spot, chains, p3.get("unusual_vol_oi_ratio", 2.0),
                                                 p3.get("min_option_volume", 500), p3.get("block_premium_usd", 250000))
                    try:
                        inst = self._y("options", f"13F {t}", flows.institutional_change, t)
                    except YahooBlocked:
                        inst = None
                    if inst:
                        self.store.kv_set(f"inst:{t}", inst)
                self.store.kv_set(f"flow:{t}", f)
                day = pd.Timestamp.today().strftime("%Y-%m-%d")
                self.store.upsert_daily_metric([(t, "opt_nettoriktning", day, float(f.get("nettoriktning") or 0)),
                                                (t, "opt_ovanliga", day, float(f.get("antal_ovanliga") or 0))])
                out["flode"][t] = f.get("riktning")
            except YahooBlocked:
                continue
            except Exception as e:  # noqa: BLE001
                self._err("optionsflöde", t, e)
            self._sleep()
        return out

    def _job_darkpool(self) -> dict:
        us = {t for t in self.ctx.universe.stocks() if "." not in t} | {"SPY", "QQQ"}
        stored = 0
        recent = list(pd.bdate_range(end=pd.Timestamp.today().normalize(), periods=8))
        # bakåtfyllning: 15 äldre filer per körning tills ett år finns (FINRA har data sedan 2018)
        cursor = pd.Timestamp(self.store.kv_get("finra:backfill", recent[0].strftime("%Y-%m-%d")))
        limit = pd.Timestamp.today().normalize() - pd.Timedelta(days=self.cfg.get_path("history.darkpool_days", 365))
        older = [d for d in pd.bdate_range(end=cursor - pd.Timedelta(days=1), periods=15) if d >= limit]
        if older:
            self.store.kv_set("finra:backfill", older[0].strftime("%Y-%m-%d"))
        for d in recent + older[::-1]:
            key = f"finra:{d:%Y%m%d}"
            if self.store.kv_get(key):
                continue
            try:
                if self.ctx.demo:
                    import numpy as np
                    rng = np.random.default_rng(int(d.strftime("%Y%m%d")))
                    df = pd.DataFrame({"symbol": sorted(us), "short_ratio": rng.uniform(0.35, 0.6, len(us))})
                else:
                    df = flows.finra_short_volume(self.session, d)
                if df.empty:
                    continue
                df = df[df["symbol"].isin(us)]
                stored += self.store.upsert_daily_metric(
                    [(s, "dp_short_ratio", d.strftime("%Y-%m-%d"), float(v)) for s, v in zip(df["symbol"], df["short_ratio"])])
                self.store.kv_set(key, True)
            except Exception as e:  # noqa: BLE001
                self._err("mörkpool", d.strftime("%Y-%m-%d"), e)
        return {"rader": stored}

    def _job_insider(self) -> dict:
        new: list[dict] = []
        universe = set(self.ctx.universe.stocks()) | set(self.ctx.universe.instruments)
        if self.ctx.demo:
            rows = [{"id": f"demo-{t}-{pd.Timestamp.today():%Y%m%d}", "ticker": t,
                     "land": "Sverige" if t.endswith(".ST") else "USA", "datum": pd.Timestamp.today().strftime("%Y-%m-%d"),
                     "person": "Demo Person", "roll": "VD", "typ": "KÖP", "antal": 50000.0, "pris": 100.0,
                     "varde": 5_000_000.0, "valuta": "SEK" if t.endswith(".ST") else "USD", "kalla": "DEMO"}
                    for t in sorted(self.ctx.universe.stocks())[:2]]
            new += self.store.insert_insider(rows)
        else:
            # USA: SEC:s löpande Form 4-flöde, bara bolag i universumet
            try:
                cik_to_t = {c: t for t, c in market.sec_cik_map(self.session).items() if t in universe}
                seen = set(self.store.kv_get("sec:seen", []))
                for f in insider.sec_recent_form4(self.session, self.cfg.get_path("insider.sec_feed_pages", 4)):
                    if f["cik"] not in cik_to_t or f["acc"] in seen:
                        continue
                    try:
                        rows = insider.sec_parse_form4(self.session, f["cik"], f["acc"])
                        for r in rows:
                            r["ticker"] = cik_to_t[f["cik"]]
                        new += self.store.insert_insider(rows)
                        seen.add(f["acc"])
                    except Exception as e:  # noqa: BLE001
                        self._err("insyn USA", f["acc"], e)
                    time.sleep(0.15)                  # SEC: max 10 anrop/sekund
                # bakåtfyllning: några bolag per körning tills alla har ett års historik
                since = (pd.Timestamp.today() - pd.Timedelta(days=self.cfg.get_path("history.insider_days", 365))).strftime("%Y-%m-%d")
                done = set(self.store.kv_get("sec:backfilled", []))
                todo = [t for t in sorted(universe) if "." not in t and not t.startswith("^") and "=" not in t
                        and t not in done and t in market.sec_cik_map(self.session)]
                for t in todo[: self.cfg.get_path("history.insider_backfill_per_run", 15)]:
                    try:
                        cik = market.sec_cik_map(self.session)[t]
                        for f in insider.sec_company_form4(self.session, cik, since)[:40]:
                            if f["acc"] in seen:
                                continue
                            rows = insider.sec_parse_form4(self.session, cik, f["acc"])
                            for r in rows:
                                r["ticker"] = t
                            self.store.insert_insider(rows)       # historik – ingen notis
                            seen.add(f["acc"])
                            time.sleep(0.15)
                        done.add(t)
                    except Exception as e:  # noqa: BLE001
                        self._err("insyn USA historik", t, e)
                self.store.kv_set("sec:backfilled", sorted(done))
                self.store.kv_set("sec:seen", list(seen)[-20000:])
            except Exception as e:  # noqa: BLE001
                self._err("insyn USA", "SEC-flöde", e)
            # Sverige: Finansinspektionen (hoppas över medan domänen är pausad – se core/source_health.py)
            from core import source_health
            fi_pause = None if self.ctx.demo else source_health.paused(self.store, "marknadssok.fi.se")
            if fi_pause is not None:
                self.log.info("Insyn Sverige pausad till %s (domänen svarade inte)", fi_pause.isoformat())
                if new:
                    self.send("00", INSIDER_NEW, {"affarer": new})
                return {"nya_affarer": len(new), "sverige": "pausad"}
            se = {t: self.ctx.universe.name(t) for t in universe if t.endswith(".ST")}
            overrides = self.cfg.get_path("insider.fi_name_overrides", {})
            recent = list(pd.bdate_range(end=pd.Timestamp.today().normalize(),
                                         periods=self.cfg.get_path("insider.fi_days_per_run", 3)))
            cursor = pd.Timestamp(self.store.kv_get("fi:backfill", recent[0].strftime("%Y-%m-%d")))
            limit = pd.Timestamp.today().normalize() - pd.Timedelta(days=self.cfg.get_path("history.insider_days", 365))
            older = [d for d in pd.bdate_range(end=cursor - pd.Timedelta(days=1), periods=5) if d >= limit]
            fails = 0
            for d in recent + older[::-1]:
                if fails >= 2:                           # källan svarar inte – försök inte resten av dagarna nu
                    break
                try:
                    df = insider.fi_transactions(self.session, d)
                    fails = 0
                    if not df.empty:
                        rows = self.store.insert_insider(insider.fi_to_rows(df, se, overrides))
                        if d in recent:
                            new += rows                  # bara färska affärer ger notis
                except Exception as e:  # noqa: BLE001
                    fails += 1
                    self._err("insyn Sverige", d.strftime("%Y-%m-%d"), e)
            if older:
                self.store.kv_set("fi:backfill", older[0].strftime("%Y-%m-%d"))
        if new:
            self.send("00", INSIDER_NEW, {"affarer": new})
        return {"nya_affarer": len(new)}

    # ------------------------------------------------------------------ nyheter (bara Mag7 + NQ/ES + MARKNAD)
    def _news_targets(self) -> list[str]:
        n = self.cfg.get_path("news", {})
        return list(dict.fromkeys(n.get("focus_tickers", []) + n.get("market_tickers", [])))

    def _keep_news(self, items: list[dict], ticker: str) -> list[dict]:
        """Klassar rubrikerna, släpper LOW, dubbletter (48 h) och allt över dagstaket. HIGH prioriteras."""
        n = self.cfg.get_path("news", {})
        min_impact = n.get("min_impact", "mid")
        since = (pd.Timestamp.now(tz="UTC") - pd.Timedelta(hours=n.get("dedupe_hours", 48))).isoformat()
        seen = self.store.news_titles_since(ticker, since)
        room = max(0, int(n.get("max_per_ticker_per_day", 8)) - self.store.news_count_on(
            ticker, pd.Timestamp.now(tz="UTC").strftime("%Y-%m-%d")))
        keep = []
        for it in items:
            c = news_impact.classify(it["title"], it.get("source"), ticker)
            if not news_impact.meets(c["impact"], min_impact) or news_impact.is_duplicate(it["title"], seen):
                continue
            seen.append(it["title"])
            keep.append({**it, "ticker": ticker, "impact": c["impact"], "kategori": c["kategori"],
                         "source": news_impact.publisher(it["title"], it.get("source")) or it.get("source")})
        keep.sort(key=lambda x: news_impact.IMPACT_RANK[x["impact"]], reverse=True)
        return keep[:room]

    def _cleanup_news_once(self) -> int:
        """Första körningen efter uppgraderingen: klassa om sparade nyheter och ta bort det som inte uppfyller kraven."""
        if self.store.kv_get("news:rensad_v1"):
            return 0
        allowed = set(self._news_targets()) | {"MARKNAD"}
        min_impact = self.cfg.get_path("news.min_impact", "mid")
        df = self.store.all_news()
        upd, drop = [], []
        for r in df.itertuples(index=False):
            ticker = "MARKNAD" if r.ticker in ("GEO", None) else r.ticker
            c = news_impact.classify(r.title or "", r.source, ticker)
            if ticker in allowed and news_impact.meets(c["impact"], min_impact):
                upd.append((ticker, c["impact"], c["kategori"], r.id))
            else:
                drop.append(r.id)
        self.store.update_news(upd)
        removed = self.store.delete_news(drop)
        self.store.kv_set("news:rensad_v1", {"behollna": len(upd), "borttagna": removed})
        return removed

    def _job_news(self) -> dict:
        out = {"rensade": self._cleanup_news_once()}
        limit = self.cfg.get_path("news.max_per_ticker", 15)
        queries = self.cfg.get_path("news.queries", {})
        for t in self._news_targets():
            try:
                items = (demo.demo_news(t) if self.ctx.demo
                         else news.fetch_ticker_news(self.session, t, queries.get(t) or self.ctx.universe.name(t), limit,
                                                     yahoo_guard=self.yahoo, yahoo_session=self.ysession))
                out[t] = self.store.insert_news(self._keep_news(items, t))
            except Exception as e:  # noqa: BLE001
                self._err("nyheter", t, e)
            self._sleep()
        feeds = [] if self.ctx.demo else self.cfg.get_path("news.macro_feeds", [])
        for url in feeds:
            try:
                items = news.fetch_feed(self.session, url, "federalreserve.gov")
                out["MARKNAD:fed"] = self.store.insert_news(self._keep_news(items, "MARKNAD"))
            except Exception as e:  # noqa: BLE001
                self._err("nyheter", url, e)
        return out

    def _job_geopolitics(self) -> dict:
        if self.ctx.demo:
            items = demo.demo_market_news()
        else:
            items = news.fetch_geopolitics(self.session)
        return {"nya": self.store.insert_news(self._keep_news(items, "MARKNAD"))}
