"""STRATEGI 5 – Aggressiv: 4h-riktning + svep av 4h-topp/-botten + 5m-svep med SMT + MSS.

Regler (enligt användarens beskrivning):
  1. 4h ger riktningen och nivåerna. Trend: senaste 4h-stängning bortom senast bekräftade svängtopp
     (upptrend) eller svängbotten (nedtrend). Nivåer: bekräftade 4h-toppar/-bottnar och 4h-FVG/IFVG.
  2. Nedtrend: en 4h-topp sveps (priset handlas över den). Stänger en 4h-stapel med kroppen över
     toppen är den bruten i stället – setupen ogiltig. Upptrend: spegelvänt med 4h-botten.
  3. På 5m: ett nytt svep – en bekräftad 5m-topp tas med en veke (stängningen över toppen räknas
     inte) – samtidigt som det korrelerade paret INTE gör en högre topp (SMT).
  4. MSS: en befintlig bullish 5m-FVG från uppgången bryts – en hel stapelkropp stänger under dess
     lägsta nivå. Entry vid den stapelns stängning.
  5. Stopp på den gamla toppen (det högsta priset under svepen) plus en liten buffert.
  6. Mål: närmaste gamla botten (4h eller 5m) eller 4h-FVG/IFVG som ger minst 1:2; finns ingen
     sådan nivå används 2R.
Köp är samma regler spegelvända i en upptrend.

Två varianter (körs och redovisas var för sig):
  intradag  terminer: entry i London-sessionen (02:00–05:00 NY) eller New York AM (09:30–12:00 NY),
            stängs senast 22:30 svensk tid. Aktier: entry bara under ordinarie handel (09:30–16:00 NY),
            stängs vid börsens stängning. Målen kan vara 5m- eller 4h-nivåer.
  swing     terminer: entry när som helst; aktier: bara under ordinarie handel. Positionen ligger kvar
            tills målet eller stoppet nås. Bara 4h-nivåer (eller 2R) som mål.
Högvolatila nyheter (KPI/NFP/FOMC och ForexFactorys HIGH-händelser för USD): ingen entry från 15 min
före till 15 min efter. Intradagspositioner stängs före publiceringen; swingpositioner ligger kvar.

Ingen framtidsläcka: en 4h-stapel används först när den har stängt, svängpunkter först när de är
bekräftade (n staplar efter), och varje beslut på 5m-stapel i bygger bara på staplar till och med i.
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd

from core.storage import Storage
from .liquidity import Trade, find_fvgs, trade_stats
from .s2_swing import htf_bars

H4 = pd.Timedelta(hours=4)
NY = "America/New_York"


def _hm(s: str) -> int:
    hh, mm = s.split(":")
    return int(hh) * 60 + int(mm)


def news_times(store: Storage, kinds: list[str]) -> np.ndarray:
    """Tidpunkter (UTC, ns) för högvolatila USA-nyheter: KPI/NFP/FOMC och ForexFactorys HIGH (USD)."""
    ts = list(store.get_events(kinds)["ts"]) if kinds else []
    try:
        from data_sources import forexfactory as ff
        fx = ff.load(store)
        if not fx.empty:
            ts += list(fx.loc[fx["impact"] == "HIGH", "ts"])
    except Exception:  # noqa: BLE001 – kalendern är ett tillägg
        pass
    return np.array(sorted({pd.Timestamp(t).value for t in ts}), dtype=np.int64)


@dataclass
class _Level:
    price: float
    known_ts: pd.Timestamp
    side: str              # "high" | "low"
    used: bool = False


@dataclass
class _Setup:
    direction: int
    level: float
    i0: int
    ts0: pd.Timestamp
    extreme: float
    phase: str = "ltf"          # "ltf" = väntar på 5m-svep + SMT, "mss" = väntar på FVG-brott
    ltf_i: int = -1
    smt: str = ""
    fvg: tuple[float, float] | None = None


def _swings(h: np.ndarray, l: np.ndarray, n: int) -> tuple[list[int], list[int]]:
    """Svängtoppar/-bottnar: strikt högst/lägst bland n staplar på varje sida. Bekräftas vid k + n."""
    hi, lo = [], []
    for k in range(n, len(h) - n):
        wh, wl = np.r_[h[k - n:k], h[k + 1:k + n + 1]], np.r_[l[k - n:k], l[k + 1:k + n + 1]]
        if h[k] > wh.max():
            hi.append(k)
        if l[k] < wl.min():
            lo.append(k)
    return hi, lo


class _HTF:
    """4h-läget som det såg ut vid en viss tidpunkt (bara stängda staplar)."""

    def __init__(self, b4: pd.DataFrame, n: int, max_age: int):
        self.idx = b4.index
        self.o, self.h, self.l, self.c = (b4[k].to_numpy(float) for k in ("open", "high", "low", "close"))
        self.n, self.max_age = n, max_age
        hi, lo = _swings(self.h, self.l, n)
        self.hi, self.lo = set(hi), set(lo)
        self.j = 0                                  # nästa 4h-stapel att behandla
        self.trend = 0
        self.last_sh: float | None = None
        self.last_sl: float | None = None
        self.levels: list[_Level] = []
        self.fvgs: list[dict] = []                  # {"bot","top","kind","inv","known"}

    def advance(self, until: pd.Timestamp) -> list[float]:
        """Behandlar 4h-staplar som stängt senast `until`. Returnerar nivåer som bröts (kroppsstängning)."""
        broken = []
        while self.j < len(self.idx) and self.idx[self.j] + H4 <= until:
            j, known = self.j, self.idx[self.j] + H4
            c, top, bot = self.c[j], max(self.o[j], self.c[j]), min(self.o[j], self.c[j])
            k = j - self.n                           # svängpunkt som bekräftas av denna stapel
            if k >= 0 and k in self.hi:
                self.last_sh = self.h[k]
                self.levels.append(_Level(self.h[k], known, "high"))
            if k >= 0 and k in self.lo:
                self.last_sl = self.l[k]
                self.levels.append(_Level(self.l[k], known, "low"))
            if self.last_sh is not None and c > self.last_sh:
                self.trend = 1
            elif self.last_sl is not None and c < self.last_sl:
                self.trend = -1
            for lv in self.levels:                   # kroppen stängde bortom nivån = bruten
                if not lv.used and ((lv.side == "high" and top > lv.price) or (lv.side == "low" and bot < lv.price)):
                    lv.used = True
                    broken.append(lv.price)
            for f in self.fvgs:                      # FVG som stängs igenom med kroppen blir IFVG
                if not f["inv"] and ((f["kind"] == "bull" and top < f["bot"]) or (f["kind"] == "bear" and bot > f["top"])):
                    f["inv"] = True
            if j >= 2 and self.l[j] > self.h[j - 2]:
                self.fvgs.append({"bot": self.h[j - 2], "top": self.l[j], "kind": "bull", "inv": False, "known": known})
            elif j >= 2 and self.h[j] < self.l[j - 2]:
                self.fvgs.append({"bot": self.h[j], "top": self.l[j - 2], "kind": "bear", "inv": False, "known": known})
            cutoff = known - H4 * self.max_age
            self.levels = [lv for lv in self.levels if lv.known_ts >= cutoff]
            self.fvgs = [f for f in self.fvgs if f["known"] >= cutoff]
            self.j += 1
        return broken


def _target(direction: int, entry: float, risk: float, min_rr: float, htf: _HTF,
            ltf_lows: list[float], ltf_highs: list[float]) -> tuple[float, str]:
    """(Swing anropar med tomma 5m-listor – då är det bara 4h-nivåer.)"""
    """Närmaste likviditetsnivå i riktningen som ger minst min_rr; annars min_rr × risken."""
    cands: list[tuple[float, str]] = []
    side = "low" if direction < 0 else "high"
    cands += [(lv.price, f"gammal {'botten' if direction < 0 else 'topp'} 4h") for lv in htf.levels
              if lv.side == side and not lv.used]
    cands += [(p, f"gammal {'botten' if direction < 0 else 'topp'} 5m") for p in (ltf_lows if direction < 0 else ltf_highs)]
    for f in htf.fvgs:
        name = "4h-IFVG" if f["inv"] else "4h-FVG"
        cands.append((f["top"] if direction < 0 else f["bot"], name))
    best = None
    for price, why in cands:
        dist = (price - entry) * direction
        if dist >= min_rr * risk and (best is None or dist < (best[0] - entry) * direction):
            best = (price, why)
    if best is None:
        return entry + direction * min_rr * risk, f"{min_rr:g}R"
    return best[0], f"{best[1]} ({(best[0] - entry) * direction / risk:.1f}R)"


def run_s5(b5: pd.DataFrame, p5: pd.DataFrame | None, b4: pd.DataFrame, p: dict,
           pair_name: str = "paret", mode: str = "intradag",
           news: np.ndarray | None = None) -> tuple[list[Trade], _Setup | None, int]:
    """Går igenom 5m-staplarna en i taget. Returnerar (affärer, väntande setup, 4h-trend vid slutet)."""
    if p5 is not None and not p5.empty:
        common = b5.index.intersection(p5.index)
        b5, p5 = b5.loc[common], p5.loc[common]
    n = len(b5)
    if n < 50 or len(b4) < 10:
        return [], None, 0
    idx = b5.index
    o, h, l, c = (b5[k].to_numpy(float) for k in ("open", "high", "low", "close"))
    ph = p5["high"].to_numpy(float) if p5 is not None and not p5.empty else None
    pl = p5["low"].to_numpy(float) if p5 is not None and not p5.empty else None
    ns, nl = int(p.get("swing_n_htf", 2)), int(p.get("swing_n_ltf", 2))
    htf = _HTF(b4, ns, int(p.get("htf_level_max_age_bars", 60)))
    hi5, lo5 = _swings(h, l, nl)
    hi5_conf = {k + nl: k for k in hi5}             # bekräftelsestapel → svängtopp
    lo5_conf = {k + nl: k for k in lo5}
    body_rule = p.get("body_rule", "close")
    require_smt = bool(p.get("require_smt", True)) and ph is not None
    max_htf, max_mss = int(p.get("max_bars_after_htf_sweep", 48)), int(p.get("max_bars_to_mss", 24))
    sw_lb, fvg_lb = int(p.get("ltf_swing_lookback", 36)), int(p.get("fvg_lookback_bars", 30))
    min_rr, buf = float(p.get("min_rr", 2.0)), float(p.get("stop_buffer_pct", 0.0005))
    cost = float(p.get("cost_pct", 0.0002))
    intraday = mode == "intradag"
    bar = (idx[1:] - idx[:-1]).min() if n > 1 else pd.Timedelta(minutes=5)
    end_ns = (idx + bar).as_unit("ns").asi8         # när stapeln stängt (entry sker vid stängningen)
    start_ns = idx.as_unit("ns").asi8               # alltid nanosekunder (pandas 3 kan lagra µs)
    end_ny = (idx + bar).tz_convert(NY)
    end_min = end_ny.hour * 60 + end_ny.minute
    windows = [(_hm(a), _hm(b)) for a, b in (p.get("sessions") or {"london": ["02:00", "05:00"],
                                                                   "ny_am": ["09:30", "12:00"]}).values()]
    in_window = np.zeros(n, bool)
    for a, b in windows:
        in_window |= (end_min > a) & (end_min <= b)
    close_min = _hm(p.get("intraday_close", "12:00"))
    close_tz = p.get("intraday_close_tz", NY)
    window_all = bool(p.get("window_all_variants", False))   # aktier: ordinarie handel även för swing
    news = news if news is not None else np.array([], dtype=np.int64)
    before = int(p.get("news_block_before_min", 15)) * 60_000_000_000
    after = int(p.get("news_block_after_min", 15)) * 60_000_000_000

    def news_block(i: int) -> bool:
        """Någon högvolatil nyhet inom [stapelns start − före, stapelns slut + efter]."""
        if not len(news):
            return False
        k = np.searchsorted(news, start_ns[i] - after)
        return k < len(news) and news[k] <= end_ns[i] + before

    def news_ahead(i: int) -> bool:
        """En nyhet publiceras innan nästa stapel har stängt (minus marginalen) → stäng före."""
        if not len(news):
            return False
        k = np.searchsorted(news, end_ns[i])
        return k < len(news) and news[k] - before <= end_ns[i] + (end_ns[i] - start_ns[i])

    def cutoff_after(ts_ns: int) -> int:
        """Nästa tidpunkt kl. intraday_close (NY) efter ts."""
        t = pd.Timestamp(ts_ns, tz="UTC").tz_convert(close_tz)
        cut = t.normalize() + pd.Timedelta(minutes=close_min)
        if cut <= t:
            cut += pd.Timedelta(days=1)
        return cut.tz_convert("UTC").value

    trades: list[Trade] = []
    setup: _Setup | None = None
    open_tr: Trade | None = None
    hold = 0
    known_hi: list[int] = []                         # bekräftade 5m-toppar/-bottnar (index)
    known_lo: list[int] = []

    for i in range(n):
        ts = idx[i]
        broken = htf.advance(ts)                     # bara 4h-staplar som stängt före denna stapel
        if setup is not None and any(abs(b - setup.level) < 1e-12 for b in broken):
            setup = None                             # 4h-kroppen stängde bortom nivån → brott, inte svep
        if i in hi5_conf:
            known_hi.append(hi5_conf[i])
        if i in lo5_conf:
            known_lo.append(lo5_conf[i])

        # --- öppen affär (stopp först = försiktigt)
        if open_tr is not None and start_ns[i] > open_tr.entry_ts.value:
            t = open_tr
            hold += 1
            exit_px, why = None, ""
            if intraday and start_ns[i] >= t.context["_cut"]:
                exit_px, why = o[i], "sessionsslut"          # ingen stapel innan stängningstiden (lucka)
            else:
                hit_stop = (l[i] <= t.stop) if t.direction > 0 else (h[i] >= t.stop)
                hit_tgt = (h[i] >= t.target) if t.direction > 0 else (l[i] <= t.target)
                if hit_stop or hit_tgt:
                    exit_px, why = (t.stop, "stopp") if hit_stop else (t.target, "mål")
                elif intraday and end_ns[i] >= t.context["_cut"]:
                    exit_px, why = c[i], "sessionsslut"
                elif intraday and news_ahead(i):
                    exit_px, why = c[i], "nyheter"
            if exit_px is not None:
                t.exit_ts, t.exit, t.exit_reason = ts, exit_px, why
                t.r = round(((t.exit - t.entry) * t.direction - cost * t.entry * 2) / abs(t.entry - t.stop), 4)
                t.context.pop("_cut", None)
                open_tr = None

        # --- aktiv setup
        if setup is not None:
            d = setup.direction
            if (setup.phase == "ltf" and i - setup.i0 > max_htf) or (setup.phase == "mss" and i - setup.ltf_i > max_mss):
                setup = None
        if setup is not None:
            d = setup.direction
            new_ext = (h[i] > setup.extreme) if d < 0 else (l[i] < setup.extreme)
            if new_ext:
                setup.extreme = h[i] if d < 0 else l[i]
                if setup.phase == "mss":             # nytt extremvärde: kräv ett nytt 5m-svep
                    setup.phase, setup.fvg = "ltf", None
            # MSS → entry
            if setup.phase == "mss" and open_tr is None and setup.fvg is not None and i > setup.ltf_i:
                bot, top = setup.fvg
                fire = (max(o[i], c[i]) < bot) if d < 0 else (min(o[i], c[i]) > top)
                allowed = not news_block(i) and (not intraday or not news_ahead(i)) \
                    and (in_window[i] or (not intraday and not window_all))
                if fire and not allowed:
                    setup = None                      # MSS utanför tillåten tid → ingen order
                    fire = False
                if fire:
                    entry = c[i]
                    stop = setup.extreme * (1 + buf) if d < 0 else setup.extreme * (1 - buf)
                    risk = abs(entry - stop)
                    if risk > 0:
                        lows = [l[k] for k in known_lo if k >= i - sw_lb * 4 and l[k] < entry] if intraday else []
                        highs = [h[k] for k in known_hi if k >= i - sw_lb * 4 and h[k] > entry] if intraday else []
                        target, why = _target(d, entry, risk, min_rr, htf, lows, highs)
                        open_tr = Trade(d, ts, entry, stop, target,
                                        f"4h-{'topp' if d < 0 else 'botten'} {setup.level:.6g}", setup.smt,
                                        setup.fvg, setup.ts0)
                        open_tr.context = {"mal": why, "trend_4h": "ned" if d < 0 else "upp", "variant": mode}
                        if intraday:
                            open_tr.context["_cut"] = cutoff_after(end_ns[i])
                        trades.append(open_tr)
                        hold = 0
                    setup = None
            # 5m-svep + SMT
            elif setup.phase == "ltf" and i > setup.i0:
                pool = [k for k in (known_hi if d < 0 else known_lo) if k >= i - sw_lb and k > setup.i0 - sw_lb]
                for k in reversed(pool):
                    lvl = h[k] if d < 0 else l[k]
                    took = (h[i] > lvl) if d < 0 else (l[i] < lvl)
                    first = (k + 1 >= i) or ((h[k + 1:i].max() <= lvl) if d < 0 else (l[k + 1:i].min() >= lvl))
                    if not (took and first):
                        continue
                    beyond = ((c[i] if body_rule == "close" else max(o[i], c[i])) > lvl) if d < 0 else \
                             ((c[i] if body_rule == "close" else min(o[i], c[i])) < lvl)
                    if beyond:
                        break                         # kroppen stängde bortom 5m-toppen → inget svep
                    smt = "ej krav"
                    if ph is not None:
                        a, b = max(k - nl, 0), k + nl + 1
                        if d < 0:
                            ref, now_p = ph[a:b].max(), ph[k + 1:i + 1].max()
                            ok = now_p <= ref
                        else:
                            ref, now_p = pl[a:b].min(), pl[k + 1:i + 1].min()
                            ok = now_p >= ref
                        if not ok and require_smt:
                            break
                        if ok:
                            smt = f"{pair_name} gjorde ingen {'högre topp' if d < 0 else 'lägre botten'} ({ref:.6g})"
                    fv = find_fvgs(h, l, i - fvg_lb, i, "bull" if d < 0 else "bear")
                    if fv:
                        _, fb, ft = fv[-1]
                        setup.phase, setup.ltf_i, setup.smt, setup.fvg = "mss", i, smt, (fb, ft)
                    break

        # --- nytt 4h-svep i trendens riktning
        if open_tr is None:
            for lv in htf.levels:
                if lv.used:
                    continue
                if lv.side == "high" and h[i] > lv.price:
                    lv.used = True
                    if htf.trend < 0:
                        setup = _Setup(-1, lv.price, i, ts, h[i])
                elif lv.side == "low" and l[i] < lv.price:
                    lv.used = True
                    if htf.trend > 0:
                        setup = _Setup(1, lv.price, i, ts, l[i])
    return trades, setup, htf.trend


def live_status(trades: list[Trade], setup: _Setup | None, bars: pd.DataFrame, window: int, trend: int,
                pair: str | None) -> dict:
    tr = {1: "upp", -1: "ned", 0: "oklar"}[trend]
    if bars.empty:
        return {"action": "BEHÅLL", "status": "INGEN DATA"}
    recent = bars.index[-window] if len(bars) >= window else bars.index[0]
    open_tr = [t for t in trades if t.exit is None]
    if open_tr:
        t = open_tr[-1]
        fresh = t.entry_ts >= recent
        return {"action": ("KÖP" if t.direction > 0 else "SÄLJ") if fresh else "BEHÅLL",
                "status": "NY SIGNAL" if fresh else "ÖPPEN POSITION", "riktning": "LÅNG" if t.direction > 0 else "KORT",
                "entry": round(t.entry, 6), "stop": round(t.stop, 6), "mal": round(t.target, 6),
                "signaltid": str(t.entry_ts), "niva": f"{t.level} · mål: {t.context.get('mal', '')}", "smt": t.smt,
                "fvg": [round(x, 6) for x in t.fvg], "trend_4h": tr}
    if setup is not None:
        d = setup.direction
        if setup.phase == "mss" and setup.fvg is not None:
            trig = (f"MSS: stängning med hela kroppen {'under' if d < 0 else 'över'} "
                    f"{(setup.fvg[0] if d < 0 else setup.fvg[1]):.6g}")
        else:
            trig = f"nytt 5m-svep av en {'topp' if d < 0 else 'botten'} med SMT mot {pair or 'paret'}"
        return {"action": "BEHÅLL", "status": "BEVAKA", "riktning": "LÅNG" if d > 0 else "KORT",
                "niva": f"4h-{'topp' if d < 0 else 'botten'} {setup.level:.6g} svept", "svept": str(setup.ts0),
                "smt": setup.smt or None, "trigger": trig, "trend_4h": tr}
    return {"action": "BEHÅLL", "status": "INGEN SETUP", "trend_4h": tr}


class Strategi5Aggressiv:
    name = "s5_aggressiv"
    kind = "trade"
    description = "Aggressiv: 4h-riktning, svep av 4h-topp/-botten, 5m-svep + SMT, MSS (FVG-brott)"

    def __init__(self, params: dict, pairs: dict, train_fraction: float = 0.7):
        self.p, self.train_fraction = params, train_fraction
        stock_pair = params.get("smt_pair_stocks", "NQ=F")
        self.pairs = {**{t: stock_pair for t in params.get("stocks", [])}, **pairs}

    def params_for(self, symbol: str) -> dict:
        """Aktier: bara ordinarie handel (båda varianterna), intradag stängs vid börsens stängning.
        Terminer: London/NY AM, intradag stängs vid [intraday_close] i [intraday_close_tz]."""
        if symbol in set(self.p.get("stocks", [])):
            st = self.p.get("stock_session", ["09:30", "16:00"])
            return {**self.p, "sessions": {"ordinarie": st}, "intraday_close": self.p.get("stock_intraday_close", st[1]),
                    "intraday_close_tz": NY, "window_all_variants": True}
        return self.p

    def evaluate(self, store: Storage, symbol: str) -> list[dict]:
        tf = self.p.get("ltf", "5m")
        b5 = store.get_bars(symbol, tf)
        b4 = htf_bars(store, symbol, "4h")
        if len(b5) < 300 or len(b4) < 20:
            return []
        pair = self.pairs.get(symbol)
        p5 = store.get_bars(pair, tf) if pair else None
        news = news_times(store, self.p.get("news_events", ["CPI", "NFP", "FOMC"]))
        out = []
        for mode in self.p.get("variants", ["intradag", "swing"]):
            trades, setup, trend = run_s5(b5, p5, b4, self.params_for(symbol), pair or "paret", mode, news)
            split = b5.index[int(len(b5) * self.train_fraction)]
            st = trade_stats(trades, self.p.get("risk_per_trade", 0.01), split)
            closed = [t for t in trades if t.exit_reason]
            st["utgangar"] = {k: sum(t.exit_reason == k for t in closed)
                              for k in ("mål", "stopp", "sessionsslut", "nyheter")}
            out.append({"tidsram": f"{tf} {mode}", "variant": mode, "par": pair,
                        "historik_dagar": (b5.index[-1] - b5.index[0]).days, "stats": st,
                        "live": live_status(trades, setup, b5, int(self.p.get("live_window_bars", 2)), trend, pair),
                        "senaste_affarer": [t.as_dict() for t in trades[-10:]],
                        "senaste_kurs": float(b5["close"].iloc[-1]), "data_till": str(b5.index[-1])})
        return out
