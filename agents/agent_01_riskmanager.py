"""Agent 01 – Riskmanager & djävulens advokat.

1. Ramkontroll: håller sig agenterna inom ramarna? (universum, positionsstorlek,
   obligatoriska fält, ingen framtidsläcka i backtestet, färsk analys)
2. Datakvalitet: gammal data, luckor, orimliga hopp, för kort historik, källfel.
3. Djävulens advokat: varje KÖP/SÄLJ-förslag möts av motargument. Allvarliga
   invändningar nedgraderar förslaget; brott mot hårda gränser avvisar det.
4. Gammal data: strategi 1 (5m) och strategi 2 på 4h (60m) granskas mot åldern på senaste stapeln
   för instrumentet OCH SMT-paret. För gammal data under handelstid = HÅRD invändning → AVVISAD.
Resultatet skickas till agent 00 som 'risk.review'.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from analysis.market_data import close_of, load_macro
from core import freshness
from core.base_agent import BaseAgent
from core.bus import ANALYSIS, DATA_UPDATE, RISK_REVIEW, SIGNALS

HARD, SEVERE, NOTE = "HÅRD", "ALLVARLIG", "NOTERING"


class Agent01Riskmanager(BaseAgent):
    agent_id = "01"
    name = "Riskmanager"
    role = "Ramkontroll, datakvalitet och djävulens advokat"

    def step(self) -> dict:
        self.r = self.cfg.get_path("risk", {})
        sig_msg, ana_msg, data_msg = (self.bus.latest(SIGNALS), self.bus.latest(ANALYSIS),
                                      self.bus.latest(DATA_UPDATE))
        analysis = ana_msg.payload if ana_msg else {}
        self._facit = (sig_msg.payload.get("facit", {}) if sig_msg else {}).get("per_strategi", {})
        macro = load_macro(self.store)

        framework = self._framework(sig_msg, ana_msg, data_msg)
        if self.store.job_due("01:datakvalitet", 1):
            quality = self._data_quality(data_msg)
            self.store.kv_set("01:datakvalitet", quality)
            self.store.job_done("01:datakvalitet")
        else:
            quality = self.store.kv_get("01:datakvalitet", [])
        regime = self._macro_regime(macro, analysis)
        reviews = [self._review(s, analysis.get("tillgangar", {}).get(s["ticker"], {}), regime)
                   for s in (sig_msg.payload["signals"] if sig_msg else [])]
        for r in reviews:
            self._consensus_note(self.store, r)
        strategy_critique = self._strategy_critique(reviews)

        hard = sum(1 for f in framework + quality if f["niva"] == HARD)
        level = "HÖG" if hard or regime["risk_off"] >= 2 else "MEDEL" if quality or regime["risk_off"] else "LÅG"
        payload = {
            "total_risk": level,
            "ramkontroll": framework,
            "datakvalitet": quality[:200],
            "antal_dataproblem": len(quality),
            "makroregim": regime,
            "strategikritik": strategy_critique,
            "signalgranskning": reviews,
            "godkanda": [r for r in reviews if r["beslut"] == "GODKÄND" and r["slutligt_forslag"] != "BEHÅLL"],
        }
        self.send("00", RISK_REVIEW, payload, severity="warning" if level == "HÖG" else "info")
        return {"total_risk": level, "granskade": len(reviews),
                "nedgraderade": sum(r["beslut"] == "NEDGRADERAD" for r in reviews),
                "avvisade": sum(r["beslut"] == "AVVISAD" for r in reviews)}

    # ------------------------------------------------------------ 1. ramkontroll
    def _framework(self, sig, ana, data) -> list[dict]:
        out = []
        allowed = set(self.ctx.universe.all_symbols())
        if sig:
            for s in sig.payload["signals"]:
                if s["ticker"] not in allowed:
                    out.append(_f(HARD, "05", f"{s['ticker']} ligger utanför universum"))
                if abs(s.get("malexponering", 0)) > 1:
                    out.append(_f(HARD, "05", f"{s['ticker']}: exponering {s['malexponering']} > 100 %"))
                for k in ("action", "backtest", "backtest_oos"):
                    if k not in s:
                        out.append(_f(SEVERE, "05", f"{s['ticker']}: fält '{k}' saknas"))
                # framtidsläcka: positionen ska vara målet förskjutet en dag
                t, p = s.get("_target_tail", []), s.get("_pos_tail", [])
                if len(t) == 5 and len(p) == 5 and not np.allclose(t[:-1], p[1:]):
                    out.append(_f(HARD, "05", f"{s['ticker']}: möjlig framtidsläcka i backtestet"))
        else:
            out.append(_f(NOTE, "05", "Inga signaler att granska ännu"))
        if sig and ana and ana.ts < sig.ts and (pd.Timestamp(sig.ts) - pd.Timestamp(ana.ts)).total_seconds() > 6 * 3600:
            out.append(_f(SEVERE, "03", "Analysen är mer än 6 h äldre än signalerna"))
        if data and ana and ana.ts < data.ts:
            out.append(_f(NOTE, "03", "Ny data har kommit in efter senaste analysen"))
        return out

    # ------------------------------------------------------------ 2. datakvalitet
    def _data_quality(self, data) -> list[dict]:
        out = []
        today = pd.Timestamp.today().normalize()
        stale_d = self.r.get("stale_days_daily", 6)
        for t in self.ctx.universe.all_symbols():
            px = self.store.get_prices(t)
            if px.empty:
                out.append(_f(SEVERE, "02", f"{t}: ingen kursdata"))
                continue
            age = (today - px.index[-1]).days
            if age > stale_d:
                out.append(_f(SEVERE, "02", f"{t}: senaste kurs är {age} dagar gammal"))
            c = close_of(px)
            r = np.log(c).diff().dropna().iloc[-500:]
            if len(r) > 50:
                z = (r - r.mean()) / r.std()
                jumps = z[z.abs() > self.r.get("max_jump_sigma", 10)]
                pair = (self.cfg.get_path("strategies.smt_pairs", {}) or {}).get(t)
                pr = None
                if pair and jumps.size:
                    pp = self.store.get_prices(pair)
                    if not pp.empty:
                        pc = close_of(pp)
                        pr = np.log(pc.where(pc > 0)).diff()
                        pr = (pr - pr.mean()) / pr.std()
                for d, v in jumps.items():
                    pz = pr.get(d) if pr is not None else None
                    if pz is not None and np.isfinite(pz) and abs(pz) >= 4 and np.sign(pz) == np.sign(v):
                        # korrelerat instrument rörde sig kraftigt samma dag och åt samma håll = verklig marknadshändelse
                        out.append(_f(NOTE, "02", f"{t}: extremt hopp {v:+.1f} sigma {d.date()} – även {pair} "
                                                   f"{pz:+.1f} sigma samma dag, verklig marknadsrörelse"))
                        continue
                    hint = " (rullning av terminskontrakt?)" if t.endswith("=F") else " (split/datafel?)"
                    out.append(_f(SEVERE, "02", f"{t}: extremt hopp {v:+.1f} sigma {d.date()}{hint}"))
            if (c <= 0).any():
                if t.endswith("=F") and (c != 0).all():
                    # terminer kan faktiskt handlas negativt (WTI april 2020) – verklig historik, inte datafel
                    out.append(_f(NOTE, "02", f"{t}: negativa kurser i historiken ({(c < 0).sum()} dagar, senast "
                                               f"{c[c < 0].index[-1].date()}) – verkliga terminspriser, inget datafel"))
                else:
                    out.append(_f(HARD, "02", f"{t}: negativa/noll-kurser i data"))
            if len(c) < 260:
                out.append(_f(NOTE, "02", f"{t}: bara {len(c)} dagars historik – backtest saknar tyngd"))
        meta = self.store.list_series()
        configured = set(self.cfg.get_path("macro.fred.series", {}) or {}) | \
            set(self.cfg.get_path("macro.riksbank.series", {}) or {}) | set(self.cfg.get_path("macro.url_series", {}) or {})
        for m in meta.itertuples():
            if configured and m.series_id not in configured:
                continue                                   # borttagen ur config (t.ex. nedlagd serie) – granskas inte
            s = self.store.get_series(m.source, m.series_id)
            if s.empty:
                continue
            age = (today - s.index[-1]).days
            monthly = s.index.to_series().diff().median() > pd.Timedelta(days=20)
            limit = self.r.get("stale_days_monthly", 75) if monthly else stale_d + 4
            if age > limit:
                out.append(_f(SEVERE, "02", f"{m.source}:{m.series_id} senaste värde {age} dagar gammalt"))
        if data:
            for e in data.payload.get("fel", [])[:30]:
                out.append(_f(NOTE, "02", f"Källfel {e.get('typ')} {e.get('objekt')}: {e.get('fel')}"))
        return out

    # ------------------------------------------------------------ makroregim
    def _macro_regime(self, macro: dict, analysis: dict) -> dict:
        flags, n = [], 0
        vix = self.store.get_prices("^VIX")
        if not vix.empty and vix["close"].iloc[-1] > 30:
            flags.append(f"VIX högt ({vix['close'].iloc[-1]:.1f}) – stressad marknad"); n += 1
        curve = macro.get("T10Y2Y")
        if curve is not None and not curve.empty and curve.iloc[-1] < 0:
            flags.append(f"Inverterad räntekurva USA ({curve.iloc[-1]:+.2f}) – historisk recessionssignal"); n += 1
        dxy = self.store.get_prices("DX-Y.NYB")
        if len(dxy) > 63 and dxy["close"].iloc[-1] / dxy["close"].iloc[-63] - 1 > 0.05:
            flags.append("Dollarn har stärkts >5 % på 3 mån – motvind för råvaror och tillväxtmarknader"); n += 1
        fed = macro.get("DFEDTARU")
        if fed is not None and len(fed) > 260 and fed.iloc[-1] - fed.iloc[-260] >= 1:
            flags.append("Fed har höjt räntan ≥1 %-enhet senaste året"); n += 1
        breadth = analysis.get("bredd", {})
        for idx, b in breadth.items():
            if b.get("andel_over_sma200") is not None and b["andel_over_sma200"] < 0.4:
                flags.append(f"Svag bredd i {idx}: bara {b['andel_over_sma200']:.0%} över SMA200")
        return {"risk_off": n, "flaggor": flags}

    # ------------------------------------------------------------ 3. djävulens advokat
    def _review(self, s: dict, a: dict, regime: dict) -> dict:
        objections: list[dict] = []
        action = s["action"]
        bt, oos, is_ = s.get("backtest", {}), s.get("backtest_oos", {}), s.get("backtest_is", {})
        r = self.r

        typ = s.get("typ", "position")
        short_ok = typ in ("trade", "scanner", "regim")  # SÄLJ = blankning/kort position i strategi 1–4
        if bt.get("ej_backtestbar"):
            objections.append(_o(NOTE, "Strategin kan inte backtestas med gratisdata (flöden saknar historik) – "
                                       "följs i facit; positionen halveras tills facit finns"))
        hist_days = s.get("historik_dagar")
        if typ == "trade" and hist_days is not None and hist_days < r.get("min_history_days_intraday", 20):
            objections.append(_o(SEVERE, f"Bara {hist_days} dagars data för backtestet – för lite för slutsatser"))
        elif typ == "trade" and hist_days is not None and hist_days < 120:
            objections.append(_o(NOTE, f"Backtestet bygger på {hist_days} dagar (gratisdata ger ~60 dagar 5m / 2 år 1h; växer över tid)"))
        ctx = s.get("kontext") or {}
        if ctx.get("geopolitik", {}).get("forhojd"):
            objections.append(_o(NOTE, "Förhöjd geopolitisk risk i nyhetsflödet – onormal volatilitet möjlig, halverad position"))
        if ctx.get("nara_opex"):
            objections.append(_o(NOTE, f"{'Kvartals-' if ctx.get('kvartals_opex') else 'Månads-'}OPEX om "
                                       f"{ctx.get('dagar_till_opex')} dagar – pinning/vändning kring stora lösenpriser"))
        if ctx.get("nara_gamma_niva"):
            objections.append(_o(NOTE, f"Priset nära gamma-nivå: {', '.join(ctx['nara_gamma_niva'])} (konfluens)"))
        if ctx.get("kommande_handelser"):
            objections.append(_o(NOTE, "Kommande högvolatila händelser: " + ", ".join(ctx["kommande_handelser"][:3])))
        if typ == "scanner" and action == "SÄLJ" and s.get("steg1_vardering", {}).get("poang", 0) >= 3:
            objections.append(_o(SEVERE, "Motsägelse: bolaget klassas som undervärderat men optionsflödet pekar nedåt"))

        # framåt (facit) mot bakåt (backtest): håller strategin i verkligheten?
        f = getattr(self, "_facit", {}).get(s.get("strategi"))
        if f and f.get("stangda", 0) >= r.get("min_forward_trades", 10):
            if f["total_r"] < 0:
                objections.append(_o(SEVERE, f"Framåttest: {s.get('strategi')} har {f['total_r']:+.1f} R på "
                                             f"{f['stangda']} avslutade förslag – fungerar sämre i verkligheten än i backtestet"))
            elif bt.get("snitt_r") and f["snitt_r"] < bt["snitt_r"] / 2:
                objections.append(_o(NOTE, f"Framåttest snitt {f['snitt_r']:+.2f} R mot backtest {bt['snitt_r']:+.2f} R"))
        elif f is None or f.get("stangda", 0) < r.get("min_forward_trades", 10):
            objections.append(_o(NOTE, f"Framåttestet har för få avslutade förslag ({(f or {}).get('stangda', 0)}) – "
                                       f"bedömningen vilar än så länge på backtestet"))

        # gäller strategin på detta instrument överhuvudtaget?
        mdd = bt.get("max_drawdown")
        if mdd is not None and abs(mdd) > r.get("max_backtest_drawdown", 0.35):
            objections.append(_o(HARD, f"Historisk maxdrawdown {mdd:.0%} överskrider ramen {r.get('max_backtest_drawdown'):.0%}"))
        if not bt.get("ej_backtestbar") and bt.get("antal_affarer", 0) < r.get("min_trades_backtest", 10):
            objections.append(_o(SEVERE, f"Bara {bt.get('antal_affarer', 0)} affärer – statistiskt svagt underlag"))
        if (bt.get("sharpe") or 0) > r.get("suspicious_sharpe", 3.0):
            objections.append(_o(SEVERE, f"Sharpe {bt['sharpe']:.1f} är misstänkt hög – kontrollera överanpassning/datafel"))
        if is_.get("sharpe") and oos.get("sharpe") is not None and is_["sharpe"] > 0:
            if oos["sharpe"] < is_["sharpe"] * r.get("oos_sharpe_min_ratio", 0.5):
                objections.append(_o(SEVERE, f"Out-of-sample Sharpe {oos['sharpe']:.2f} mot in-sample {is_['sharpe']:.2f} – tecken på överanpassning"))
        bh = bt.get("kop_och_behall", {})
        if bh.get("sharpe") is not None and bt.get("sharpe") is not None and bt["sharpe"] < bh["sharpe"]:
            objections.append(_o(NOTE, f"Strategin har sämre Sharpe ({bt['sharpe']:.2f}) än köp & behåll ({bh['sharpe']:.2f})"))

        # motargument mot just denna signal
        if action == "KÖP":
            if a.get("rsi14") and a["rsi14"] > r.get("rsi_overbought", 75):
                objections.append(_o(SEVERE, f"RSI {a['rsi14']:.0f} – överköpt, risk för rekyl"))
            if a.get("avstand_sma200") and a["avstand_sma200"] > r.get("extended_above_sma200", 0.25):
                objections.append(_o(SEVERE, f"Kursen ligger {a['avstand_sma200']:.0%} över SMA200 – utsträckt"))
            if a.get("nyheter_sentiment") is not None and a["nyheter_sentiment"] < -0.3:
                objections.append(_o(SEVERE, f"Negativt nyhetsflöde (sentiment {a['nyheter_sentiment']:+.2f})"))
            if regime["risk_off"] >= 2:
                objections.append(_o(SEVERE, "Flera makroflaggor pekar på risk-off: " + "; ".join(regime["flaggor"][:3])))
            elif regime["risk_off"] == 1:
                objections.append(_o(NOTE, regime["flaggor"][0]))
            if a.get("vol_20d") and a.get("vol_1y") and a["vol_20d"] > 1.5 * a["vol_1y"]:
                objections.append(_o(NOTE, "Volatiliteten är kraftigt förhöjd – överväg mindre position"))
            if s["ticker"].endswith("=F"):
                objections.append(_o(NOTE, "Terminskontrakt: hävstång, rullningskostnader och marginalkrav ingår inte i backtestet"))
            if s["ticker"] == "BTC-USD":
                objections.append(_o(NOTE, "Bitcoin: mycket hög volatilitet och handel dygnet runt – helgrörelser syns först på måndag"))
        elif action == "SÄLJ":
            if a.get("rsi14") and a["rsi14"] < r.get("rsi_oversold", 25):
                objections.append(_o(SEVERE, f"RSI {a['rsi14']:.0f} – översåld, risk att sälja i botten"))
            if a.get("avk_12m") and a["avk_12m"] > 0.2:
                objections.append(_o(NOTE, f"Långsiktig trend fortfarande stark (+{a['avk_12m']:.0%} på 12 mån)"))
            if short_ok:
                objections.append(_o(NOTE, "Kort position (blankning/terminer/säljoption) – teoretiskt obegränsad förlustrisk"))
                if regime["risk_off"] == 0 and (a.get("avk_12m") or 0) > 0.3:
                    objections.append(_o(NOTE, "Blankning mot en stark upptrend"))
            else:
                objections.append(_o(NOTE, "Försäljning kan utlösa skatt och courtage – kontrollera ditt konto (ISK/AF/KF)"))
        if s.get("dagar_i_lage", 99) <= 1 and action != "BEHÅLL":
            objections.append(_o(NOTE, "Signalen är helt färsk – vänta gärna en dag för bekräftelse"))

        stale = self._stale_data(s)
        if stale:
            objections.insert(0, _o(HARD, stale))

        # beslut
        final, decision = action, "GODKÄND"
        if stale:                                        # gammal data: signalen kan inte användas alls
            final, decision = "BEHÅLL", "AVVISAD"
        elif action == "BEHÅLL":
            decision = "INGEN ÅTGÄRD"
        elif any(o["niva"] == HARD for o in objections):
            final, decision = "BEHÅLL", "AVVISAD"
        elif action == "KÖP" and sum(o["niva"] == SEVERE for o in objections) >= 1:
            final, decision = "BEHÅLL", "NEDGRADERAD"
        elif action == "SÄLJ" and sum(o["niva"] == SEVERE for o in objections) >= (1 if short_ok else 2):
            final, decision = "BEHÅLL", "NEDGRADERAD"
        size = min(abs(s.get("malexponering", 0)), 1) * r.get("max_position_pct", 0.10)
        if typ in ("trade", "regim") and s.get("entry") and s.get("stop"):
            stop_dist = abs(s["entry"] - s["stop"]) / s["entry"]
            risk_pct = self.cfg.get_path(f"strategies.{s.get('strategi')}.risk_per_trade", 0.005)
            if stop_dist > 0:
                size = min(size, risk_pct / stop_dist)
        if bt.get("ej_backtestbar") or ctx.get("geopolitik", {}).get("forhojd"):
            size *= 0.5
        if a.get("vol_20d") and a.get("vol_1y") and a["vol_20d"] > 1.5 * a["vol_1y"]:
            size *= 0.5
        return {"ticker": s["ticker"], "namn": s.get("namn"), "ursprungligt_forslag": action,
                "slutligt_forslag": final, "beslut": decision, "strategi": s.get("strategi"),
                "tidsram": s.get("tidsram"), "status": s.get("status"), "typ": typ,
                "entry": s.get("entry"), "stop": s.get("stop"), "mal": s.get("mal"),
                "signaltid": s.get("signaltid"),
                "max_positionsstorlek": round(size if final in ("KÖP", "SÄLJ") and (final == "KÖP" or short_ok) else 0.0, 4),
                "invandningar": objections}

    @staticmethod
    def _consensus_note(store, review: dict, now=None) -> None:
        """NOTERING (inte invändning) när ett godkänt förslag går emot stark institutionell konsensus:
        minst tre institutioner med vikt > 0,55 vars gällande vy pekar åt andra hållet."""
        if review.get("beslut") != "GODKÄND" or review.get("slutligt_forslag") not in ("KÖP", "SÄLJ"):
            return
        try:
            from analysis.outlooks import opposing_strong
            names = opposing_strong(store, review["ticker"], review["slutligt_forslag"], now)
        except Exception:  # noqa: BLE001 – outlooks är ett tillägg och får aldrig stoppa granskningen
            return
        if names:
            mot = "NED" if review["slutligt_forslag"] == "KÖP" else "UPP"
            review.setdefault("invandningar", []).append(_o(NOTE, (
                f"Går emot den interna prognosbilden ({mot}, {len(names)} källor med hög träffsäkerhet). "
                f"Källorna är internt underlag och visas inte. Beslutsunderlag, inte en invändning.")))

    def _stale_data(self, s: dict) -> str | None:
        """HÅRD invändning om intradags-/timdata (instrument + SMT-par) är för gammal under handelstid."""
        if s.get("typ") != "trade":
            return None
        pair = self.cfg.get_path("strategies.smt_pairs", {}).get(s["ticker"])
        if s.get("strategi") == "s1_intraday":
            return freshness.stale_objection(self.store, [s["ticker"], pair], s.get("tidsram") or "5m",
                                             self.r.get("max_age_minutes_intraday", 30))
        if s.get("strategi") == "s7_entry":                # 5m/1m-entry: samma krav som strategi 1
            tf = "1m" if str(s.get("tidsram", "")).startswith("1m") else "5m"
            pair = pair or self.cfg.get_path("strategies.s7_entry.smt_pair_stocks", "NQ=F")
            return freshness.stale_objection(self.store, [s["ticker"], pair], tf,
                                             self.r.get("max_age_minutes_intraday", 30))
        if s.get("strategi") == "s5_aggressiv":            # 5m-entry: samma krav som strategi 1
            pair = pair or self.cfg.get_path("strategies.s5_aggressiv.smt_pair_stocks", "NQ=F")
            return freshness.stale_objection(self.store, [s["ticker"], pair], "5m",
                                             self.r.get("max_age_minutes_intraday", 30))
        if s.get("strategi") == "s2_swing" and s.get("tidsram") == "4h":
            return freshness.stale_objection(self.store, [s["ticker"], pair], "60m",
                                             self.r.get("max_age_hours_4h", 6) * 60)
        return None

    @staticmethod
    def _strategy_critique(reviews: list[dict]) -> list[str]:
        if not reviews:
            return []
        out = []
        over = sum(any("överanpassning" in o["text"] for o in r["invandningar"]) for r in reviews)
        worse = sum(any("sämre Sharpe" in o["text"] for o in r["invandningar"]) for r in reviews)
        if over / len(reviews) > 0.3:
            out.append(f"Överanpassning misstänks på {over} av {len(reviews)} instrument – parametrarna kan vara för specifika.")
        if worse / len(reviews) > 0.5:
            out.append(f"Strategin slår inte köp & behåll (Sharpe) på {worse} av {len(reviews)} instrument.")
        out.append("Backtestet bygger på dagens indexmedlemmar – bolag som åkt ur indexen saknas (överlevnadsbias), "
                   "vilket gör historiken för aktier bättre än verkligheten.")
        return out


def _f(level: str, agent: str, text: str) -> dict:
    return {"niva": level, "agent": agent, "text": text}


def _o(level: str, text: str) -> dict:
    return {"niva": level, "text": text}
