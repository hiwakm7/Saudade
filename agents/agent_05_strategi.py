"""Agent 05 – Strategi, backtest och signaler.

Kör de aktiva strategierna ([strategy].active):
  s1_intraday     Strategi 1 – intradag svep/SMT/IFVG (5m)                 → backtest + live-signal
  s2_swing        Strategi 2 – samma regler på 4H/D/W + OPEX/gamma/geopolitik → backtest + live-signal
  s3_fundamental  Strategi 3 – värdering + smart money + nyheter            → skanning (framåttest)
  s7_entry        Strategi 7 – din passiva och aggressiva entry (svep, SMT, MSS/IFVG eller dubbelsvep);
  s5_aggressiv    Strategi 5 – aggressiv: 4h-riktning + svep av 4h-topp/-botten, 5m-svep + SMT, MSS;
                  varianterna intradag (London/NY AM, stängs 12:00 NY) och swing → backtest + live-signal
  s6_statistisk   Strategi 6 – agentens statistiska: rekyl i trend (NQ/ES, hög träffsäkerhet) och
                  trendswing (NQ/ES/GC/SI/CL, högre R) på dagsdata → backtest IS/OOS + dagssignal
  s4_regim        Strategi 4 – agentens egen regimstrategi (trend, momentum, riskaptit, räntor,
                  dollarn, säsong och interna prognoser)                    → backtest + dagssignal
  exempel_sma     (valfri jämförelse)

Varje ny KÖP/SÄLJ läggs i facit-journalen och följs upp automatiskt (träff på mål/stopp/tid),
så att du ser hur förslagen faktiskt hade gått.
Förslagen är beslutsunderlag – inget handlas automatiskt.
"""
from __future__ import annotations

import pandas as pd

from analysis import charts
from analysis.market_data import load_indicators, load_macro, market_context
from core.base_agent import BaseAgent
from core.bus import SIGNALS
from strategy import load_strategy
from strategy.backtester import run_backtest
from strategy.s1_intraday import Strategi1Intraday
from strategy.s2_swing import Strategi2Swing
from strategy.s3_fundamental import Strategi3Fundamental
from strategy.s4_regim import Strategi4Regim, atr
from strategy.s5_aggressiv import Strategi5Aggressiv
from strategy.s7_entry import Strategi7Entry
from strategy.s6_statistisk import Strategi6Statistisk


def _clean(d):
    if isinstance(d, dict):
        return {k: _clean(v) for k, v in d.items()}
    if isinstance(d, list):
        return [_clean(v) for v in d]
    if isinstance(d, float):
        return round(d, 4) if d == d and abs(d) != float("inf") else None
    if hasattr(d, "item"):
        return _clean(d.item())
    return d


class Agent05Strategi(BaseAgent):
    agent_id = "05"
    name = "Strategi & backtest"
    role = "Backtestar strategierna och föreslår köp/behåll/sälj"

    def step(self) -> dict:
        active = self.cfg.get_path("strategy.active", ["exempel_sma"])
        pairs = self.cfg.get_path("strategies.smt_pairs", {})
        tf = self.cfg.get_path("backtest.train_fraction", 0.7)
        signals: list[dict] = []
        overview: dict = {}
        s3_cands: list[str] = []
        for name in active:
            p = self.cfg.get_path(f"strategies.{name}", {})
            cache_key = f"strat:{name}"
            due = self.store.job_due(f"05:{name}", p.get("refresh_minutes", 60) / 60)
            cached = self.store.kv_get(cache_key)
            if not due and cached:
                res = cached
            else:
                try:
                    if name == "s1_intraday":
                        res = self._run_trade(Strategi1Intraday(p, pairs, tf), p)
                    elif name == "s2_swing":
                        res = self._run_trade(Strategi2Swing(p, pairs, tf, self.cfg.get_path("options.proxies", {})),
                                              p, swing=True)
                    elif name == "s3_fundamental":
                        # Nyhetsbevakning finns bara för Mag7 ([news] focus_tickers)
                        res = self._run_s3(Strategi3Fundamental(
                            {**p, "news_tickers": self.cfg.get_path("news.focus_tickers", [])}))
                    elif name == "s5_aggressiv":
                        res = self._run_trade(Strategi5Aggressiv(
                            {**p, "stocks": self.cfg.get_path("news.focus_tickers", [])}, pairs, tf), p)
                    elif name == "s7_entry":
                        res = self._run_trade(Strategi7Entry(
                            {**p, "stocks": self.cfg.get_path("news.focus_tickers", [])}, pairs, tf), p)
                    elif name == "s6_statistisk":
                        res = self._run_s6(p)
                    elif name == "s4_regim":
                        res = self._run_s4(p)
                    else:
                        res = self._run_position(name)
                    res = _clean(res)
                    self.store.kv_set(cache_key, res)
                    self.store.job_done(f"05:{name}")
                except Exception as e:  # noqa: BLE001
                    self.log.exception("Strategi %s misslyckades", name)
                    res = {"fel": f"{type(e).__name__}: {e}", "signals": []}
            signals += res.get("signals", [])
            overview[name] = res.get("oversikt", {"fel": res.get("fel")})
            s3_cands += res.get("kandidater", [])

        journal = self._journal(signals)
        payload = {"strategi": ", ".join(active), "beskrivning": "Strategi 1–3, 5 och 7 enligt din beskrivning, strategi 4 agentens egen",
                   "parametrar": {n: self.cfg.get_path(f"strategies.{n}", {}) for n in active if n.startswith("s")},
                   "signals": signals, "oversikt": overview, "s3_kandidater": s3_cands,
                   "facit": journal, "sammanfattning": self._summary(signals)}
        self.send("*", SIGNALS, payload)
        return payload["sammanfattning"]

    # ------------------------------------------------------------ strategi 1 och 2
    def _run_trade(self, strat, p: dict, swing: bool = False) -> dict:
        signals, rows = [], {}
        proxies = self.cfg.get_path("options.proxies", {})
        for t in p.get("instruments", []):
            results = strat.evaluate(self.store, t)
            results = results if isinstance(results, list) else ([results] if results else [])
            for r in results:
                live, st = r["live"], r["stats"]
                sig = {"ticker": t, "namn": self.ctx.universe.name(t), "strategi": strat.name, "typ": "trade",
                       "tidsram": r["tidsram"], "huvudinstrument": True,
                       "action": live["action"], "status": live["status"],
                       "malexponering": 1.0 if live["action"] == "KÖP" else -1.0 if live["action"] == "SÄLJ" else 0.0,
                       "lage": live.get("riktning") or "UTANFÖR",
                       "entry": live.get("entry"), "stop": live.get("stop"), "mal": live.get("mal"),
                       "skal": self._reasons(live), "backtest": st["alla"], "backtest_is": st.get("is", {}),
                       "backtest_oos": st.get("oos", {}), "historik_dagar": r["historik_dagar"],
                       "senaste_kurs": r["senaste_kurs"], "data_till": r["data_till"],
                       "dagar_i_lage": 0 if live["status"] == "NY SIGNAL" else 99,
                       "signaltid": live.get("signaltid"),
                       "senaste_affarer": r["senaste_affarer"][-5:]}
                if swing:
                    sig["med_opex_filter"] = st.get("med_opex_filter")
                    sig["filter_historik"] = {k: st.get(k) for k in ("positiv_gamma", "negativ_gamma", "forhojd_geopolitik")}
                    sig["kontext"] = strat.context(self.store, t, r["senaste_kurs"], proxies)
                signals.append(sig)
                rows[f"{t} {r['tidsram']}"] = {"affarer": st["alla"].get("antal_affarer", 0),
                                                "traffsakerhet": st["alla"].get("traffsakerhet"),
                                                "snitt_r": st["alla"].get("snitt_r"), "status": live["status"]}
        return {"signals": signals, "oversikt": rows}

    @staticmethod
    def _reasons(live: dict) -> list[str]:
        out = []
        if live.get("niva"):
            out.append(f"Likviditetsnivå: {live['niva']}")
        if live.get("smt"):
            out.append(f"SMT: {live['smt']}")
        if live.get("fvg"):
            out.append(f"IFVG: kroppen stängde bortom FVG {live['fvg'][0]:.6g}–{live['fvg'][1]:.6g}")
        if live.get("trigger"):
            out.append(f"Väntar på trigger: {live['trigger']}")
        return out

    # ------------------------------------------------------------ strategi 3
    def _run_s3(self, strat: Strategi3Fundamental) -> dict:
        res = strat.scan(self.store, self.ctx.universe)
        signals = []
        for s in res["signaler"]:
            px = self.store.get_prices(s["ticker"])
            last = float(px["close"].iloc[-1]) if not px.empty else None
            signals.append({**s, "namn": self.ctx.universe.name(s["ticker"]), "strategi": strat.name, "typ": "scanner",
                            "huvudinstrument": False, "lage": s.get("riktning") or "UTANFÖR",
                            "malexponering": 1.0 if s["action"] == "KÖP" else -1.0 if s["action"] == "SÄLJ" else 0.0,
                            "senaste_kurs": last, "entry": last,
                            "backtest": {"ej_backtestbar": True}, "backtest_is": {}, "backtest_oos": {},
                            "dagar_i_lage": 0 if s["status"] == "NY SIGNAL" else 99,
                            "skal": s["steg1_vardering"]["skal"] + s["steg2_smart_money"]["noteringar"]
                            + ([s["steg3_nyheter"]["notering"]] if s["steg3_nyheter"].get("notering") else
                               [f"katalysatorer: {', '.join(s['steg3_nyheter']['katalysatorer']) or 'inga'}"])})
        return {"signals": signals, "kandidater": res["kandidater"],
                "oversikt": {"screenade": res["screenade"], "undervarderade": len(res["kandidater"]),
                             "signaler": sum(s["status"] == "NY SIGNAL" for s in signals)}}

    # ------------------------------------------------------------ strategi 4 (agentens egen)
    def _run_s4(self, p: dict) -> dict:
        try:
            from analysis.outlooks import views_df
            views = views_df(self.store)
        except Exception:  # noqa: BLE001 – utan prognoser körs strategin på övriga data
            views = None
        bt = self.cfg.get_path("backtest", {})
        macro, ind = load_macro(self.store), load_indicators(self.store)
        rf = macro.get(bt.get("risk_free_series", "DGS3MO"))
        params = {k: v for k, v in p.items() if k not in ("instruments", "refresh_minutes")}
        strat = Strategi4Regim(views=views, **params)
        base = Strategi4Regim(views=None, use_outlooks=False, **params)
        args = (bt.get("commission_pct", 0.0005), bt.get("slippage_pct", 0.0005), bt.get("train_fraction", 0.7), rf)
        signals, rows = [], {}
        for t in p.get("instruments", []):
            px = self.store.get_prices(t)
            if len(px) < 260:
                continue
            mctx = market_context(self.store, t, "", macro, ind)
            fac = strat.factors(px, mctx)
            target = strat.generate_positions(px, mctx)
            res = run_backtest(px, target, *args)
            res0 = run_backtest(px, base.generate_positions(px, mctx), *args)
            now, prev = float(target.iloc[-1]), float(target.iloc[-2])
            changed = target.ne(target.shift()).to_numpy().nonzero()[0]
            days_in = int(len(target) - 1 - changed[-1]) if len(changed) else len(target)
            last = float(px["close"].iloc[-1])
            day = px.index[-1]
            sig = {"ticker": t, "namn": self.ctx.universe.name(t), "strategi": "s4_regim", "typ": "regim",
                   "tidsram": "1d", "huvudinstrument": t in self.ctx.universe.instruments,
                   "malexponering": now, "lage": "LÅNG" if now > 0 else "KORT" if now < 0 else "UTANFÖR",
                   "skal": strat.explain(px, mctx), "poang": int(fac.iloc[-1].sum()),
                   "backtest": res.metrics, "backtest_is": res.metrics_is, "backtest_oos": res.metrics_oos,
                   "backtest_utan_prognoser": res0.metrics,
                   "prognos_dagar": int((fac["Prognoser"] != 0).sum()),
                   "historik_dagar": int((px.index[-1] - px.index[0]).days),
                   "senaste_kurs": last, "entry": last, "data_till": str(day),
                   "dagar_i_lage": 0 if now != prev else days_in,
                   "_target_tail": [float(x) for x in target.tail(5)],
                   "_pos_tail": [float(x) for x in res.positions.tail(5)]}
            if now != prev and now != 0:
                a = atr(px)
                d = 1 if now > 0 else -1
                dist = (a or last * 0.02) * float(p.get("stop_atr", 2.0))
                sig.update(action="KÖP" if d > 0 else "SÄLJ", status="NY SIGNAL", signaltid=str(day),
                           stop=last - d * dist, mal=last + d * dist * float(p.get("rr", 2.0)))
            elif now != prev:
                sig.update(action="BEHÅLL", status="STÄNG", signaltid=str(day))
                sig["skal"] = ["Läget har vänt till neutralt – stäng positionen"] + sig["skal"]
            else:
                sig.update(action="BEHÅLL", status="AKTIV" if now != 0 else "INGEN SETUP")
            signals.append(sig)
            rows[t] = {"lage": sig["lage"], "poang": sig["poang"], "sharpe": res.metrics.get("sharpe"),
                       "sharpe_utan_prognoser": res0.metrics.get("sharpe"), "status": sig["status"]}
        return {"signals": signals, "oversikt": rows}

    # ------------------------------------------------------------ strategi 6 (agentens statistiska)
    def _run_s6(self, p: dict) -> dict:
        from analysis.market_data import load_indicators
        strat = Strategi6Statistisk(p)
        ind = load_indicators(self.store)
        vix = ind.get("^VIX")
        now = pd.Timestamp.now(tz="UTC")
        ev = self.store.get_events(["CPI", "NFP", "FOMC"])
        nxt = ev[(ev["ts"] > now) & (ev["ts"] <= now + pd.Timedelta(days=3))]
        context = [f"Kommande högvolatila nyheter: {', '.join(nxt['kind'])}" if not nxt.empty else ""]
        if vix is not None and len(vix):
            context.append(f"VIX {float(vix.iloc[-1]):.1f}")
        signals, rows = [], {}
        for t in p.get("instruments", ["NQ=F", "ES=F", "GC=F", "SI=F", "CL=F"]):
            for r in strat.evaluate(self.store, t):
                sig, op, st = r["signal"], r["oppen"], r["stats"]
                part = "Rekyl i trend" if r["del"] == "rekyl" else "Trendswing"
                base = {"ticker": t, "namn": self.ctx.universe.name(t), "strategi": "s6_statistisk", "typ": "regim",
                        "tidsram": r["tidsram"], "huvudinstrument": True, "backtest": st["alla"],
                        "backtest_is": st["is"], "backtest_oos": st["oos"], "framat": st.get("framat"),
                        "historik_dagar": r["historik_dagar"], "senaste_kurs": r["senaste_kurs"],
                        "data_till": r["data_till"], "senaste_affarer": r["senaste_affarer"][-5:]}
                oos = st["oos"]
                facts = f"{part}: 2019–nu {oos.get('antal_affarer', 0)} affärer, {oos.get('traffsakerhet', 0):.0%} träff, " \
                        f"{oos.get('snitt_r', 0):+.2f} R per affär"
                if sig is not None:
                    d = sig["riktning"]
                    why = (f"RSI(2) {sig['rsi2']:.0f} under 10 i upptrend (över SMA200 {sig['sma200']:.6g})"
                           if r["del"] == "rekyl" else
                           f"Stängning {'över 55-dagarshögsta' if d > 0 else 'under 55-dagarslägsta'} {sig['niva']:.6g} i trend")
                    exit_txt = ("Exit: nästa öppning efter stängning över 5-dagars medel (nu ≈ "
                                f"{sig['mal']:.6g}), senast efter 10 dagar" if r["del"] == "rekyl" else
                                "Exit: stoppet flyttas med 20-dagars " + ("lägsta" if d > 0 else "högsta") + ", inget fast mål")
                    signals.append({**base, "action": "KÖP" if d > 0 else "SÄLJ", "status": "NY SIGNAL",
                                    "malexponering": float(d), "lage": "LÅNG" if d > 0 else "KORT",
                                    "entry": float(sig["entry"]), "stop": float(sig["stop"]),
                                    "mal": float(sig["mal"]) if sig.get("mal") is not None else None,
                                    "signaltid": str(sig["signal"].date()), "dagar_i_lage": 0,
                                    "skal": [why, "Entry vid nästa öppning", exit_txt, facts] + [c for c in context if c]})
                elif op is not None:
                    d = op["riktning"]
                    signals.append({**base, "action": "BEHÅLL", "status": "ÖPPEN POSITION",
                                    "malexponering": float(d), "lage": "LÅNG" if d > 0 else "KORT",
                                    "entry": float(op["entry"]), "stop": float(op["stop"]), "mal": op.get("mal"),
                                    "signaltid": str(op["entry_ts"].date()), "dagar_i_lage": 99,
                                    "skal": [f"Öppen sedan {op['entry_ts'].date()}, stopp nu {op['stop']:.6g}", facts]})
                else:
                    signals.append({**base, "action": "BEHÅLL", "status": "INGEN SETUP", "malexponering": 0.0,
                                    "lage": "UTANFÖR", "dagar_i_lage": 99, "skal": [facts]})
                rows[f"{t} {r['del']}"] = {"oos_affarer": oos.get("antal_affarer"), "oos_traff": oos.get("traffsakerhet"),
                                           "oos_snitt_r": oos.get("snitt_r"), "status": signals[-1]["status"]}
        return {"signals": signals, "oversikt": rows}

    # ------------------------------------------------------------ exempelstrategi (dagliga positioner)
    def _run_position(self, name: str) -> dict:
        params = dict(self.cfg.get_path("strategy.params", {}))
        strat = load_strategy(name, params)
        bt = self.cfg.get_path("backtest", {})
        macro, ind = load_macro(self.store), load_indicators(self.store)
        rf = macro.get(bt.get("risk_free_series", "DGS3MO"))
        signals = []
        for t in self.ctx.universe.tradable():
            px = self.store.get_prices(t)
            if len(px) < 260:
                continue
            mctx = market_context(self.store, t, "", macro, ind)
            target = strat.generate_positions(px, mctx)
            res = run_backtest(px, target, bt.get("commission_pct", 0.0005), bt.get("slippage_pct", 0.0005),
                               bt.get("train_fraction", 0.7), rf)
            now, prev = float(target.iloc[-1]), float(target.iloc[-2])
            action = "KÖP" if now > prev and now > 0 else "SÄLJ" if now < prev else "BEHÅLL"
            signals.append({"ticker": t, "namn": self.ctx.universe.name(t), "strategi": name, "typ": "position",
                            "action": action, "status": "NY SIGNAL" if action != "BEHÅLL" else "INGEN SETUP",
                            "malexponering": now, "lage": "LÅNG" if now > 0 else "UTANFÖR",
                            "huvudinstrument": t in self.ctx.universe.instruments, "skal": strat.explain(px, mctx),
                            "backtest": res.metrics, "backtest_is": res.metrics_is, "backtest_oos": res.metrics_oos,
                            "senaste_kurs": float(px["close"].iloc[-1]), "dagar_i_lage": 0 if action != "BEHÅLL" else 99,
                            "_target_tail": [float(x) for x in target.tail(5)],
                            "_pos_tail": [float(x) for x in res.positions.tail(5)]})
            if t in self.ctx.universe.instruments:
                safe = "".join(ch if ch.isalnum() else "_" for ch in t)
                charts.equity_chart(res.equity, res.benchmark, f"Backtest {t} – {name}",
                                    self.ctx.reports_dir / "diagram" / f"backtest_{safe}.png", res.split_date)
        return {"signals": signals, "oversikt": {"instrument": len(signals)}}

    # ------------------------------------------------------------ facit-journal
    def _journal(self, signals: list[dict]) -> dict:
        p3 = self.cfg.get_path("strategies.s3_fundamental", {})
        for s in signals:
            if s.get("status") != "NY SIGNAL" or s["action"] not in ("KÖP", "SÄLJ") or not s.get("entry"):
                continue
            if s.get("strategi") == "s6_statistisk":     # följs framåt i strategins egen motor (inget fast mål)
                continue
            stop, target = s.get("stop"), s.get("mal")
            if s.get("typ") == "scanner":
                d = 1 if s["action"] == "KÖP" else -1
                stop = s["entry"] * (1 - d * p3.get("journal_stop_pct", 0.15))
                target = s["entry"] * (1 + d * p3.get("journal_target_pct", 0.30))
            if s.get("typ") == "scanner":
                j = self.store.journal("ÖPPEN")
                if not j.empty and ((j["strategy"] == s["strategi"]) & (j["ticker"] == s["ticker"])).any():
                    continue                             # redan en öppen post för samma bolag
                jid = f"{s['strategi']}|{s['ticker']}|{pd.Timestamp.today().date()}"
            else:
                jid = f"{s['strategi']}|{s['ticker']}|{s.get('tidsram', '')}|{s.get('signaltid')}"
            self.store.journal_add({"id": jid, "strategy": s["strategi"], "ticker": s["ticker"],
                                    "direction": "LÅNG" if s["action"] == "KÖP" else "KORT",
                                    "opened": pd.Timestamp.now(tz="UTC").isoformat(timespec="seconds"),
                                    "entry": s["entry"], "stop": stop, "target": target,
                                    "info": {"tidsram": s.get("tidsram")}})
        # följ upp öppna poster mot senare kurser
        max_days = p3.get("journal_max_days", 60)
        for r in self.store.journal("ÖPPEN").itertuples():
            opened = pd.Timestamp(r.opened)
            bars = self.store.get_bars(r.ticker, "5m", since=opened.strftime("%Y-%m-%dT%H:%M:%SZ"))
            if bars.empty:
                px = self.store.get_prices(r.ticker)
                bars = px[px.index >= opened.tz_localize(None).normalize()] if not px.empty else px
            if bars.empty or r.stop is None or r.target is None:
                continue
            d = 1 if r.direction == "LÅNG" else -1
            risk = abs(r.entry - r.stop) or 1e-9
            for ts, b in bars.iterrows():
                hit_stop = b["low"] <= r.stop if d > 0 else b["high"] >= r.stop
                hit_tgt = b["high"] >= r.target if d > 0 else b["low"] <= r.target
                if hit_stop or hit_tgt:
                    ex = r.stop if hit_stop else r.target
                    self.store.journal_close(r.id, "STOPP" if hit_stop else "MÅL", str(ts), ex, (ex - r.entry) * d / risk)
                    break
            else:
                age = (pd.Timestamp.now(tz="UTC") - opened).days
                if age > max_days:
                    ex = float(bars["close"].iloc[-1])
                    self.store.journal_close(r.id, "TID", str(bars.index[-1]), ex, (ex - r.entry) * d / risk)
        j = self.store.journal()
        closed = j[j["status"] != "ÖPPEN"]
        per = {}
        for name, g in closed.groupby("strategy"):
            per[name] = {"stangda": int(len(g)), "traffsakerhet": round(float((g["r"] > 0).mean()), 3),
                         "snitt_r": round(float(g["r"].mean()), 3), "total_r": round(float(g["r"].sum()), 2)}
        return {"oppna": int((j["status"] == "ÖPPEN").sum()) if not j.empty else 0, "per_strategi": per}

    @staticmethod
    def _summary(signals: list[dict]) -> dict:
        new = [s for s in signals if s.get("status") == "NY SIGNAL"]
        return {"antal": len(signals), "kop": sum(s["action"] == "KÖP" for s in new),
                "salj": sum(s["action"] == "SÄLJ" for s in new),
                "bevaka": sum(s.get("status") == "BEVAKA" for s in signals),
                "behall": sum(s["action"] == "BEHÅLL" for s in signals)}
