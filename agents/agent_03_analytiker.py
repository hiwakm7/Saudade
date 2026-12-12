"""Agent 03 – Analytiker.

Analyserar data från agent 02 och skickar en analysrapport med prognoser och diagram
till agent 00 (och till agent 01 för granskning):

* Nyckeltal och teknisk bild för varje instrument/aktie (avkastning, volatilitet, RSI, trend)
* Marknadsbredd: andel aktier över 200-dagars medelvärde per index
* Makro: räntebesked USA/Sverige, inflation (årstakt), arbetslöshet, räntekurvor
* Prognoser: dämpad Holt-modell för makroserier, statistiska kursintervall för instrument
* Diagram (PNG) som bäddas in i rapporten
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from analysis import charts
from analysis import indicators as ind
from analysis.market_data import close_of, load_macro
from core.base_agent import BaseAgent
from analysis.relevance import compute_relevance
from analysis.volume import daily_volume_alert, intraday_volume_alerts
from core.bus import ANALYSIS

VOLUME_ALERT = "volume.alert"
from data_sources.macro import rate_decisions

CURVE_US = {"3m": "DGS3MO", "2y": "DGS2", "5y": "DGS5", "10y": "DGS10", "30y": "DGS30"}
CURVE_SE = {"2y": "SEGVB2YC", "5y": "SEGVB5YC", "10y": "SEGVB10YC"}


def _r(x, n=4):
    return None if x is None or (isinstance(x, float) and not np.isfinite(x)) else round(float(x), n)


class Agent03Analytiker(BaseAgent):
    agent_id = "03"
    name = "Analytiker"
    role = "Analyserar data, gör prognoser och diagram"

    def step(self) -> dict:
        vol = self._volume_alerts()                       # var 5:e minut
        rel = self._relevance()                           # aktualitetsrankning varje körning
        ol = self._outlooks()                             # institutionella outlooks mot utfallet varje körning
        if not self.store.job_due("03:analys", 1):        # full analys en gång i timmen
            return {"volymlarm": len(vol), "aktualitet_topp": rel, "outlooks": ol}
        res = self._full_analysis()
        self.store.job_done("03:analys")
        return {**res, "volymlarm": len(vol), "aktualitet_topp": rel, "outlooks": ol}

    def _outlooks(self) -> dict:
        from analysis.outlooks import evaluate
        try:
            return evaluate(self.store)
        except Exception as e:  # noqa: BLE001 – outlooks får aldrig stoppa analysen
            self.log.warning("Utvärdering av outlooks misslyckades: %s", e)
            return {"fel": str(e)}

    # ------------------------------------------------------------ aktualitet
    def _relevance(self) -> list[str]:
        self._aktualitet = compute_relevance(self.store, self.ctx.universe, self.bus)
        self.store.kv_set("aktualitet", self._aktualitet)
        return [f"{r['ticker']} {r['poang']:.0f}" for r in self._aktualitet["rankning"][:3] if r["poang"] > 0]

    # ------------------------------------------------------------ ovanlig volym
    def _volume_alerts(self) -> list[dict]:
        va = self.cfg.get_path("volume_alerts", {})
        uni = self.ctx.universe
        new = []
        for t in uni.all_symbols():
            px = self.store.get_prices(t)
            if len(px) < 25:
                continue
            a = daily_volume_alert(px, va.get("daily_ratio", 2.5), va.get("daily_min_avg", 10000),
                                   va.get("lookback_days", 20))
            if a:
                new += self._dedupe(t, a, a["datum"])
        tf = self.cfg.get_path("strategies.s1_intraday.timeframe", "5m")
        for t in uni.instruments:
            bars = self.store.get_bars(t, tf, since=(pd.Timestamp.now(tz="UTC") - pd.Timedelta(days=35)).strftime("%Y-%m-%dT%H:%M:%SZ"))
            for a in intraday_volume_alerts(bars, va.get("intraday_ratio", 3.0), va.get("bar_spike_ratio", 6.0),
                                            va.get("lookback_days", 20)):
                key = a["tid"][:13] if a["typ"].startswith("volymspik") else a["tid"][:10]
                new += self._dedupe(t, a, key)
        if new:
            self.send("00", VOLUME_ALERT, {"larm": new}, severity="warning")
        return new

    def _dedupe(self, t: str, a: dict, key: str) -> list[dict]:
        k = f"vol:{t}:{a['typ']}:{key}"
        if self.store.kv_get(k):
            return []
        self.store.kv_set(k, True)
        return [{"ticker": t, "namn": self.ctx.universe.name(t), **a}]

    # ------------------------------------------------------------ full analys
    def _full_analysis(self) -> dict:
        self.chart_dir = self.ctx.reports_dir / "diagram"
        self.charts: list[dict] = []
        uni = self.ctx.universe   # listorna uppdateras av agent 02

        assets = {t: self._asset(t) for t in uni.all_symbols()}
        assets = {t: a for t, a in assets.items() if a}
        macro = self._macro()
        payload = {
            "tillgangar": assets,
            "huvudinstrument": [t for t in uni.instruments if t in assets],
            "bredd": self._breadth(assets),
            "topplistor": self._toplists(assets),
            "makro": macro,
            "diagram": self.charts,
            "aktualitet": getattr(self, "_aktualitet", None) or self.store.kv_get("aktualitet"),
        }
        self.send("*", ANALYSIS, payload)
        return {"analyserade": len(assets), "diagram": len(self.charts),
                "makroserier": len(macro.get("senaste", {}))}

    # ------------------------------------------------------------ per tillgång
    def _asset(self, t: str) -> dict | None:
        px = self.store.get_prices(t)
        if len(px) < 30:
            return None
        c = close_of(px)
        r = c.pct_change().dropna()
        s50, s200 = ind.sma(c, 50).iloc[-1], ind.sma(c, 200).iloc[-1]
        a = {
            "namn": self.ctx.universe.name(t),
            "index": self.ctx.universe.indexes_for(t),
            "senaste_datum": c.index[-1].strftime("%Y-%m-%d"),
            "senaste": _r(c.iloc[-1], 4),
            "avk_1d": _r(ind.period_return(c, 1)), "avk_1m": _r(ind.period_return(c, 21)),
            "avk_3m": _r(ind.period_return(c, 63)), "avk_12m": _r(ind.period_return(c, 252)),
            "vol_20d": _r(ind.ann_vol(r.iloc[-20:])), "vol_1y": _r(ind.ann_vol(r.iloc[-252:])),
            "rsi14": _r(ind.rsi(c).iloc[-1], 1),
            "sma50": _r(s50), "sma200": _r(s200),
            "avstand_sma200": _r(c.iloc[-1] / s200 - 1) if pd.notna(s200) else None,
            "drawdown_fran_topp": _r(ind.drawdown(c).iloc[-1]),
            "historik_ar": _r(len(c) / 252, 1),
        }
        if self.ctx.universe.is_instrument(t):
            a["kursintervall_3m"] = {k: _r(v) for k, v in ind.price_cone(c).items()}
            self._chart(f"kurs_{_safe(t)}", f"{a['namn']}", "instrument",
                        lambda p: charts.price_chart(a["namn"], px, p))
        else:
            f = self.store.get_fundamentals(t)
            a["nyckeltal"] = {k: _r(v["value"]) for k, v in f.items()}
            a["nyckeltal_datum"] = max((v["asof"] for v in f.values()), default=None)
        news = self.store.get_news(t, limit=10)
        if not news.empty:
            a["nyheter_sentiment"] = _r(news["sentiment"].mean(), 2)
            a["nyheter"] = news[["published", "title", "link", "sentiment"]].head(5).to_dict("records")
        return a

    # ------------------------------------------------------------ marknadsbredd
    def _breadth(self, assets: dict) -> dict:
        out = {}
        for idx in self.cfg.get_path("universe.index_members", []):
            members = [assets[t] for t in self.ctx.universe.members(idx) if t in assets]
            vals = [m["avstand_sma200"] for m in members if m.get("avstand_sma200") is not None]
            if vals:
                out[idx] = {"antal": len(vals), "andel_over_sma200": _r(np.mean([v > 0 for v in vals]), 3),
                            "median_avk_1m": _r(np.median([m["avk_1m"] for m in members if m.get("avk_1m") is not None]))}
        return out

    def _toplists(self, assets: dict, n: int = 10) -> dict:
        stocks = {t: a for t, a in assets.items() if not self.ctx.universe.is_instrument(t)}
        df = pd.DataFrame(stocks).T
        out = {}
        for col, label in (("avk_3m", "momentum_3m"), ("avk_12m", "momentum_12m")):
            if col in df and df[col].notna().any():
                s = df[col].dropna().astype(float).sort_values()
                out[f"basta_{label}"] = [{"ticker": t, "namn": stocks[t]["namn"], col: _r(v)} for t, v in s.iloc[::-1][:n].items()]
                out[f"samsta_{label}"] = [{"ticker": t, "namn": stocks[t]["namn"], col: _r(v)} for t, v in s.iloc[:n].items()]
        return out

    # ------------------------------------------------------------ makro
    def _macro(self) -> dict:
        m = load_macro(self.store)
        out: dict = {"senaste": {}, "prognoser": {}, "rantebesked": {}}
        meta = self.store.list_series().set_index("series_id")["name"].to_dict()

        for sid, s in m.items():
            if s.empty:
                continue
            out["senaste"][sid] = {"namn": meta.get(sid, sid), "varde": _r(s.iloc[-1]),
                                   "datum": s.index[-1].strftime("%Y-%m-%d"),
                                   "forandring_1ar": _r(s.iloc[-1] - s[s.index <= s.index[-1] - pd.DateOffset(years=1)].iloc[-1])
                                   if (s.index <= s.index[-1] - pd.DateOffset(years=1)).any() else None}

        # inflation (årstakt) av indexserier
        infl = {}
        for sid, label in (("CPIAUCSL", "USA KPI"), ("CPILFESL", "USA kärn-KPI"), ("PCEPILFE", "USA kärn-PCE")):
            if sid in m and len(m[sid]) > 24:
                infl[label] = ind.yoy(m[sid]).dropna()
        for sid, s in m.items():
            if "KPIF" in sid.upper() and len(s) > 24:
                infl["Sverige KPIF"] = s.resample("MS").last().dropna()
            if "HIKP" in sid.upper() and len(s) > 24:
                infl["Sverige HIKP"] = s.resample("MS").last().dropna()
        out["inflation"] = {k: {"varde": _r(v.iloc[-1], 2), "datum": v.index[-1].strftime("%Y-%m")}
                            for k, v in infl.items() if not v.empty}

        # räntebesked
        for sid, label in (("DFEDTARU", "Fed"), ("SECBREPOEFF", "Riksbanken")):
            if sid in m and not m[sid].empty:
                dec = rate_decisions(m[sid]).tail(12)
                out["rantebesked"][label] = [
                    {"datum": d.strftime("%Y-%m-%d"), "ny_ranta": _r(n, 2), "forandring": _r(f, 2)}
                    for d, n, f in dec.itertuples(index=False)]

        # realränta och kurvor
        if "DFEDTARU" in m and "USA KPI" in infl:
            out["realranta_usa"] = _r(m["DFEDTARU"].iloc[-1] - infl["USA KPI"].iloc[-1], 2)
        if "SECBREPOEFF" in m and "Sverige KPIF" in infl:
            out["realranta_sverige"] = _r(m["SECBREPOEFF"].iloc[-1] - infl["Sverige KPIF"].iloc[-1], 2)
        out["rantekurva_usa"] = self._curve(m, CURVE_US)
        out["rantekurva_sverige"] = self._curve(m, CURVE_SE)
        if "DGS10" in m and "DGS2" in m:
            spread = (m["DGS10"] - m["DGS2"]).dropna()
            if not spread.empty:
                out["usa_10y_2y"] = _r(spread.iloc[-1], 2)

        # prognoser (6 månader)
        targets = {**{k: v for k, v in infl.items()},
                   **{meta.get(s, s): to for s, to in ((s, ind.to_monthly(m[s])) for s in ("UNRATE", "DGS10", "SEGVB10YC") if s in m)}}
        for sid in m:
            if "ARBETSLOS" in sid.upper():
                targets[meta.get(sid, sid)] = ind.to_monthly(m[sid])
        out["prognosuppfoljning"] = {}
        for label, s in targets.items():
            try:
                fc = ind.holt_forecast(s.iloc[-180:], steps=6)
                # spara månadens prognos (framåt) och utvärdera tidigare prognoser mot utfallet (bakåt)
                made = s.index[-1].strftime("%Y-%m")
                key = f"fc:{label}:{made}"
                if self.store.kv_get(key) is None:
                    self.store.kv_set(key, [[d.strftime("%Y-%m"), float(r.prognos), float(r.lag_80), float(r.hog_80)]
                                            for d, r in fc.iterrows()])
                out["prognosuppfoljning"][label] = self._forecast_accuracy(label, s)
                out["prognoser"][label] = [{"manad": d.strftime("%Y-%m"), "prognos": _r(r.prognos, 2),
                                            "lag_80": _r(r.lag_80, 2), "hog_80": _r(r.hog_80, 2)}
                                           for d, r in fc.iterrows()]
                self._chart(f"prognos_{_safe(label)}", f"Prognos: {label}", "makro",
                            lambda p, s=s, fc=fc, label=label: charts.forecast_chart(s, fc, f"{label} – utfall och 6 mån prognos", p))
            except ValueError:
                continue

        # makrodiagram
        rates = {lbl: m[s] for s, lbl in (("DFEDTARU", "Fed styrränta (övre)"), ("SECBREPOEFF", "Riksbanken styrränta")) if s in m}
        if rates:
            self._chart("styrrantor", "Styrräntor USA och Sverige", "makro",
                        lambda p: charts.multi_line(rates, "Styrräntor", p, "%"))
        if infl:
            self._chart("inflation", "Inflation", "makro",
                        lambda p: charts.multi_line(infl, "Inflation, årstakt", p, "%"))
        bonds = {lbl: m[s] for s, lbl in (("DGS2", "USA 2 år"), ("DGS10", "USA 10 år"), ("SEGVB10YC", "Sverige 10 år")) if s in m}
        if bonds:
            self._chart("statsobligationer", "Statsobligationsräntor", "makro",
                        lambda p: charts.multi_line(bonds, "Statsobligationsräntor", p, "%"))
        if out["rantekurva_usa"].get("nu"):
            self._chart("rantekurva_usa", "Räntekurva USA", "makro",
                        lambda p: charts.yield_curve_chart(
                            {"Nu": out["rantekurva_usa"]["nu"], "För 1 år sedan": out["rantekurva_usa"]["for_1_ar_sedan"]},
                            "Räntekurva USA (statspapper)", p))
        return out

    def _forecast_accuracy(self, label: str, s: pd.Series) -> dict:
        actual = {d.strftime("%Y-%m"): float(v) for d, v in s.resample("MS").last().dropna().items()}
        errs, inside = [], []
        for key in self.store.kv_keys(f"fc:{label}:"):
            for month, f, lo, hi in self.store.kv_get(key, []):
                if month in actual:
                    errs.append(abs(actual[month] - f))
                    inside.append(lo <= actual[month] <= hi)
        if not errs:
            return {"utvarderade": 0}
        return {"utvarderade": len(errs), "medelfel": _r(float(np.mean(errs)), 3),
                "inom_80_intervall": _r(float(np.mean(inside)), 3)}

    @staticmethod
    def _curve(m: dict, spec: dict) -> dict:
        now, ago = {}, {}
        for lbl, sid in spec.items():
            s = m.get(sid)
            if s is None or s.empty:
                continue
            now[lbl] = _r(s.iloc[-1], 2)
            old = s[s.index <= s.index[-1] - pd.DateOffset(years=1)]
            if not old.empty:
                ago[lbl] = _r(old.iloc[-1], 2)
        return {"nu": now, "for_1_ar_sedan": ago}

    # ------------------------------------------------------------ diagram
    def _chart(self, key: str, title: str, group: str, fn) -> None:
        try:
            path = fn(self.chart_dir / f"{key}.png")
            self.charts.append({"titel": title, "grupp": group, "fil": str(path)})
        except Exception as e:  # noqa: BLE001 – ett trasigt diagram ska inte stoppa analysen
            self.log.warning("Diagram %s misslyckades: %s", key, e)


def _safe(s: str) -> str:
    return "".join(ch if ch.isalnum() else "_" for ch in s)
