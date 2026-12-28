"""STRATEGI 7 – användarens passiva och aggressiva entry (likviditetssvep, SMT, MSS/IFVG).

Likviditetszoner (som tidigare beskrivits): 4h-svängtoppar/-bottnar, sessionernas högsta/lägsta
(Asien, London, NY AM, NY PM), föregående dags och föregående veckas högsta/lägsta. En zon räknas
först när den är känd (sessionen/dagen/veckan är slut, 4h-svängen är bekräftad).

Svep = priset handlas igenom zonen med en veke men stapelns stängning hamnar inte bortom zonen.
Stänger kroppen bortom är zonen bruten – inget svep. Ett svep av en topp ger en säljaffär, ett svep
av en botten en köpaffär.

PASSIV ENTRY
  1. En likviditetszon sveps (veke).
  2. SMT mot paret är ett plus men inget krav: paret når inte sin motsvarande nivå.
  3. MSS: en FVG från rörelsen in i svepet blir ogiltig – en hel stapelkropp stänger på andra sidan
     den. Zonen blir då en IFVG.
  4. Limitorder i mitten av IFVG:n. Den makuleras om priset når 1:2 utan att fylla ordern, om stoppet
     nås först eller när entryfönstret (sessionen) stänger.

AGGRESSIV ENTRY
  1. SMT är ett krav.
  2. En likviditetszon sveps med en veke på en högre tidsram (15 min).
  3. Samma zon sveps igen på den lägre tidsramen (5m/1m), åter bara med en veke.
  4. Entry vid stängningen av stapeln som gjorde det andra svepet.

Båda: stopp på svepets extremnivå (plus en liten buffert). Mål = nästa extrema zon i riktningen som
ger minst 1:2 (annars 2R). Vid 1:2 tas en delvinst (`partial_fraction`) och stoppet flyttas till
breakeven; resten ligger kvar till målet. Sessioner, stängningstider och nyhetsfilter som strategi 5:
terminer tar entry i London (02:00–05:00 NY) och NY AM (09:30–12:00 NY) och stängs senast 22:30 svensk
tid; aktier bara under ordinarie handel och stängs vid börsens stängning; ingen entry från 15 min före
till 15 min efter högvolatila nyheter, och öppna affärer stängs före nyheten.

Ingen framtidsläcka: varje beslut på stapel i bygger bara på staplar till och med i, zoner används
först när de är kända, och den högre tidsramens stapel först när den har stängt.
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd

from core.storage import Storage
from .liquidity import Trade, find_fvgs, trade_stats
from .s2_swing import htf_bars
from .s5_aggressiv import NY, _hm, _swings, news_times

H4 = pd.Timedelta(hours=4)
DAY_NS = 86_400_000_000_000


@dataclass
class Zone:
    price: float
    side: str              # "high" | "low"
    name: str
    known: int             # ns – när zonen blev känd
    start: int             # ns – perioden som definierar zonen (för SMT mot paret)
    end: int
    expire: int
    taken: bool = False


def _session_mask(minutes: np.ndarray, a: int, b: int) -> np.ndarray:
    return (minutes >= a) & (minutes < b) if a < b else (minutes >= a) | (minutes < b)


def build_zones(b: pd.DataFrame, b4: pd.DataFrame | None, p: dict) -> list[Zone]:
    """Alla likviditetszoner för staplarna b (UTC, stapelns starttid), sorterade efter när de blev kända."""
    if b.empty:
        return []
    idx = b.index
    step = pd.Series(idx[1:] - idx[:-1]).median() if len(idx) > 2 else pd.Timedelta(minutes=5)
    st = idx.as_unit("ns").asi8
    en = (idx + step).as_unit("ns").asi8
    ny = idx.tz_convert(NY)
    mins = np.asarray(ny.hour * 60 + ny.minute)
    h, l = b["high"].to_numpy(float), b["low"].to_numpy(float)
    zones: list[Zone] = []
    keep_days = float(p.get("session_zone_days", 2))

    def add(mask: np.ndarray, keys, name: str, days: float):
        if not mask.any():
            return
        df = pd.DataFrame({"k": np.asarray(keys)[mask], "h": h[mask], "l": l[mask], "s": st[mask], "e": en[mask]})
        for _, g in df.groupby("k", sort=True):
            known, start = int(g["e"].max()), int(g["s"].min())
            exp = known + int(days * DAY_NS)
            zones.append(Zone(float(g["h"].max()), "high", f"{name} högsta", known, start, known, exp))
            zones.append(Zone(float(g["l"].min()), "low", f"{name} lägsta", known, start, known, exp))

    tday = (ny + pd.Timedelta(hours=6)).normalize()                # CME-dagen börjar 18:00 NY
    tday_key = np.asarray(tday.strftime("%Y-%m-%d"))
    for nm, (a, z) in (p.get("zone_sessions") or {}).items():
        a, z = _hm(a), _hm(z) % 1440
        add(_session_mask(mins, a, z), tday_key, {"asien": "Asien", "london": "London", "ny_am": "NY AM",
                                                  "ny_pm": "NY PM"}.get(nm, nm), keep_days)
    if p.get("zone_prev_day", True):
        add(np.ones(len(idx), bool), tday_key, "Föregående dag", float(p.get("day_zone_days", 1.5)))
    if p.get("zone_prev_week", True):
        wk = np.asarray(tday.tz_localize(None).to_period("W-FRI").astype(str))
        add(np.ones(len(idx), bool), wk, "Föregående vecka", float(p.get("week_zone_days", 7)))
    if b4 is not None and len(b4) > 10:
        n = int(p.get("swing_n_htf", 2))
        hh, ll = b4["high"].to_numpy(float), b4["low"].to_numpy(float)
        i4 = b4.index
        hi, lo = _swings(hh, ll, n)
        age = int(p.get("htf_level_max_age_bars", 60))
        for ks, side, arr in ((hi, "high", hh), (lo, "low", ll)):
            for k in ks:
                known = (i4[k + n] + H4).value
                zones.append(Zone(float(arr[k]), side, f"4h-{'topp' if side == 'high' else 'botten'}", known,
                                  i4[max(k - n, 0)].value, (i4[k] + H4).value, known + age * H4.value))
    zones.sort(key=lambda z: z.known)
    return zones


def _pair_extreme(pt: np.ndarray, pv: np.ndarray, a: int, b: int, side: str) -> float | None:
    i, j = np.searchsorted(pt, a), np.searchsorted(pt, b)
    if j <= i:
        return None
    return float(pv[i:j].max() if side == "high" else pv[i:j].min())


def _smt(z: Zone, upto_ns: int, pair: tuple[np.ndarray, np.ndarray, np.ndarray] | None) -> tuple[bool | None, str]:
    """SMT: paret har inte tagit sin motsvarande nivå (perioden som definierar zonen) fram till nu."""
    if pair is None:
        return None, "inget par"
    pt, ph, pl = pair
    pv = ph if z.side == "high" else pl
    ref = _pair_extreme(pt, pv, z.start, z.end, z.side)
    now = _pair_extreme(pt, pv, z.end, upto_ns, z.side)
    if ref is None or now is None:
        return None, "parets data saknas"
    ok = now <= ref if z.side == "high" else now >= ref
    return ok, (f"paret gjorde ingen {'högre topp' if z.side == 'high' else 'lägre botten'} ({ref:.6g})" if ok
                else "ingen SMT")


@dataclass
class _Setup:
    kind: str              # "passiv" | "aggressiv"
    direction: int
    zone: Zone
    i0: int
    extreme: float
    smt: str
    phase: str             # passiv: "mss" → "limit"; aggressiv: "second"
    fvg: tuple[float, float] | None = None
    i_mss: int = -1
    limit: float | None = None
    stop: float | None = None
    target: float | None = None
    target_why: str = ""
    htf_ready: int = 0     # aggressiv: ns då första svepets högre-tidsramsstapel stängt


def _target(d: int, entry: float, risk: float, min_rr: float, zones: list[Zone]) -> tuple[float, str]:
    """Nästa extrema zon i riktningen som ger minst min_rr; annars min_rr × risken."""
    side = "low" if d < 0 else "high"
    best = None
    for z in zones:
        if z.side != side or z.taken:
            continue
        dist = (z.price - entry) * d
        if dist >= min_rr * risk and (best is None or dist < (best.price - entry) * d):
            best = z
    if best is None:
        return entry + d * min_rr * risk, f"{min_rr:g}R"
    return best.price, f"{best.name} ({(best.price - entry) * d / risk:.1f}R)"


def run_s7(b: pd.DataFrame, pb: pd.DataFrame | None, b4: pd.DataFrame | None, p: dict, kind: str = "passiv",
           news: np.ndarray | None = None) -> tuple[list[Trade], _Setup | None]:
    """Går igenom staplarna en i taget. kind = "passiv" eller "aggressiv"."""
    n = len(b)
    if n < 100:
        return [], None
    idx = b.index
    o, h, l, c = (b[k].to_numpy(float) for k in ("open", "high", "low", "close"))
    step = pd.Series(idx[1:] - idx[:-1]).median()
    st = idx.as_unit("ns").asi8
    en = (idx + step).as_unit("ns").asi8
    end_ny = (idx + step).tz_convert(NY)
    end_min = np.asarray(end_ny.hour * 60 + end_ny.minute)
    windows = [(_hm(a), _hm(z)) for a, z in (p.get("sessions") or {"london": ["02:00", "05:00"],
                                                                  "ny_am": ["09:30", "12:00"]}).values()]
    in_window = np.zeros(n, bool)
    for a, z in windows:
        in_window |= (end_min > a) & (end_min <= z)
    close_min, close_tz = _hm(p.get("intraday_close", "22:30")), p.get("intraday_close_tz", "Europe/Stockholm")
    news = news if news is not None else np.array([], dtype=np.int64)
    before = int(p.get("news_block_before_min", 15)) * 60_000_000_000
    after = int(p.get("news_block_after_min", 15)) * 60_000_000_000
    min_rr, buf = float(p.get("min_rr", 2.0)), float(p.get("stop_buffer_pct", 0.0005))
    frac, cost = float(p.get("partial_fraction", 0.5)), float(p.get("cost_pct", 0.0002))
    bar_min = max(1, int(step / pd.Timedelta(minutes=1)))
    max_mss = int(p.get("max_minutes_to_mss", 120)) // bar_min
    max_second = int(p.get("max_minutes_to_second_sweep", 60)) // bar_min
    fvg_lb = int(p.get("fvg_lookback_minutes", 150)) // bar_min
    require_smt = kind == "aggressiv" or bool(p.get("passive_require_smt", False))
    htf_rule = p.get("aggressive_first_sweep_tf", "15min")
    htf_ns = pd.Timedelta(htf_rule).value

    pair = None
    if pb is not None and not pb.empty:
        pair = (pb.index.as_unit("ns").asi8, pb["high"].to_numpy(float), pb["low"].to_numpy(float))

    def news_block(i: int) -> bool:
        if not len(news):
            return False
        k = np.searchsorted(news, st[i] - after)
        return k < len(news) and news[k] <= en[i] + before

    def news_ahead(i: int) -> bool:
        if not len(news):
            return False
        k = np.searchsorted(news, en[i])
        return k < len(news) and news[k] - before <= en[i] + (en[i] - st[i])

    def allowed(i: int) -> bool:
        return bool(in_window[i]) and not news_block(i) and not news_ahead(i)

    def cutoff_after(ts_ns: int) -> int:
        t = pd.Timestamp(ts_ns, tz="UTC").tz_convert(close_tz)
        cut = t.normalize() + pd.Timedelta(minutes=close_min)
        if cut <= t:
            cut += pd.Timedelta(days=1)
        return cut.tz_convert("UTC").value

    all_zones = build_zones(b, b4, p)
    zk = 0
    active: list[Zone] = []
    trades: list[Trade] = []
    setup: _Setup | None = None
    open_tr: Trade | None = None

    def open_trade(i: int, s: _Setup, entry: float, stop: float, target: float, why: str) -> Trade:
        t = Trade(s.direction, idx[i], entry, stop, target, f"{s.zone.name} {s.zone.price:.6g}", s.smt,
                  s.fvg or (s.zone.price, s.zone.price), pd.Timestamp(st[s.i0], tz="UTC"))
        risk = abs(entry - stop)
        t.context = {"mal": why, "entry_typ": kind, "_tp1": entry + s.direction * min_rr * risk,
                     "_risk": risk, "_stop": stop, "_cut": cutoff_after(en[i]), "delvinst": False}
        trades.append(t)
        return t

    def close_trade(t: Trade, i: int, px: float, why: str):
        risk = t.context.pop("_risk")
        rest = (px - t.entry) * t.direction / risk
        r = (frac * min_rr + (1 - frac) * rest) if t.context["delvinst"] else rest
        t.exit_ts, t.exit, t.exit_reason = idx[i], px, why
        t.r = round(r - cost * t.entry * 2 / risk, 4)
        for k in ("_tp1", "_cut", "_stop"):
            t.context.pop(k, None)

    for i in range(n):
        # zoner som blivit kända före denna stapel
        while zk < len(all_zones) and all_zones[zk].known <= st[i]:
            active.append(all_zones[zk])
            zk += 1
        if i % 50 == 0:
            active = [z for z in active if z.expire > st[i] and not z.taken]

        # --- öppen affär: stopp först (försiktigt), sedan delvinst vid 1:2, sedan mål
        if open_tr is not None and st[i] > open_tr.entry_ts.value:
            t, d = open_tr, open_tr.direction
            if st[i] >= t.context["_cut"]:
                close_trade(t, i, o[i], "sessionsslut")
            elif (l[i] <= t.context["_stop"]) if d > 0 else (h[i] >= t.context["_stop"]):
                close_trade(t, i, t.context["_stop"], "breakeven" if t.context["delvinst"] else "stopp")
            else:
                tp1 = t.context["_tp1"]
                if not t.context["delvinst"] and ((h[i] >= tp1) if d > 0 else (l[i] <= tp1)):
                    if abs(t.target - tp1) < 1e-12 * max(1.0, abs(tp1)):
                        t.context["delvinst"] = False
                        close_trade(t, i, t.target, "mål")
                    else:
                        t.context["delvinst"] = True
                        t.context["_stop"] = t.entry       # stoppet till breakeven (t.stop = ursprungligt)
                if t.exit is None and ((h[i] >= t.target) if d > 0 else (l[i] <= t.target)):
                    close_trade(t, i, t.target, "mål")
                elif t.exit is None and en[i] >= t.context["_cut"]:
                    close_trade(t, i, c[i], "sessionsslut")
                elif t.exit is None and news_ahead(i):
                    close_trade(t, i, c[i], "nyheter")
            if t.exit is not None:
                open_tr = None

        # --- väntande setup
        if setup is not None and open_tr is None:
            s, d, z = setup, setup.direction, setup.zone
            body_beyond = (max(o[i], c[i]) > z.price) if d < 0 else (min(o[i], c[i]) < z.price)
            if i > s.i0 and body_beyond and s.phase in ("mss", "second"):
                setup = None                               # kroppen stängde bortom zonen = brott
            elif s.kind == "passiv":
                if s.phase == "mss":
                    if (h[i] > s.extreme) if d < 0 else (l[i] < s.extreme):
                        s.extreme = h[i] if d < 0 else l[i]
                    if i - s.i0 > max_mss:
                        setup = None
                    elif i > s.i0 and s.fvg is not None:
                        fb, ft = s.fvg
                        if (max(o[i], c[i]) < fb) if d < 0 else (min(o[i], c[i]) > ft):   # MSS: FVG → IFVG
                            mid = (fb + ft) / 2
                            stop = s.extreme * (1 + buf) if d < 0 else s.extreme * (1 - buf)
                            risk = abs(stop - mid)
                            if risk <= 0 or (mid - stop) * d <= 0:
                                setup = None
                            else:
                                s.limit, s.stop, s.phase, s.i_mss = mid, stop, "limit", i
                                s.target, s.target_why = _target(d, mid, risk, min_rr, active)
                elif s.phase == "limit":
                    risk = abs(s.stop - s.limit)
                    tp1 = s.limit + d * min_rr * risk
                    filled = (h[i] >= s.limit) if d < 0 else (l[i] <= s.limit)
                    if (h[i] >= s.stop) if d < 0 else (l[i] <= s.stop):
                        if filled and allowed(i):            # fylld och stoppad i samma stapel = förlust
                            t = open_trade(i, s, s.limit, s.stop, s.target, s.target_why)
                            close_trade(t, i, s.stop, "stopp")
                        setup = None
                    elif filled and allowed(i):
                        open_tr = open_trade(i, s, s.limit, s.stop, s.target, s.target_why)
                        setup = None
                    elif ((l[i] <= tp1) if d < 0 else (h[i] >= tp1)) or not in_window[i]:
                        setup = None                       # nådde 1:2 utan fyll, eller sessionen stängde
            else:                                          # aggressiv: andra svepet på lägre tidsram
                if (h[i] > s.extreme) if d < 0 else (l[i] < s.extreme):
                    s.extreme = h[i] if d < 0 else l[i]
                if st[i] < s.htf_ready:
                    pass
                elif i - s.i0 > max_second + htf_ns // (step.value or 1):
                    setup = None
                else:
                    took = (h[i] > z.price) if d < 0 else (l[i] < z.price)
                    if took and not body_beyond:
                        if allowed(i):
                            entry = c[i]
                            stop = s.extreme * (1 + buf) if d < 0 else s.extreme * (1 - buf)
                            risk = abs(stop - entry)
                            if risk > 0 and (entry - stop) * d > 0:
                                tgt, why = _target(d, entry, risk, min_rr, active)
                                open_tr = open_trade(i, s, entry, stop, tgt, why)
                        setup = None

        # --- nya svep av kända zoner
        for z in active:
            if z.taken:
                continue
            if not ((z.side == "high" and h[i] > z.price) or (z.side == "low" and l[i] < z.price)):
                continue
            z.taken = True
            if setup is not None or open_tr is not None:
                continue
            d = -1 if z.side == "high" else 1
            ok, why = _smt(z, en[i], pair)
            if require_smt and not ok:
                continue
            if kind == "passiv":
                if ((c[i] > z.price) if d < 0 else (c[i] < z.price)):
                    continue                               # stängning bortom = brott, inte svep
                fv = find_fvgs(h, l, max(i - fvg_lb, 2), i, "bull" if d < 0 else "bear")
                if not fv:
                    continue
                _, fb, ft = fv[-1]
                setup = _Setup("passiv", d, z, i, h[i] if d < 0 else l[i], why if ok else "SMT saknas (inget krav)",
                               "mss", fvg=(fb, ft))
            else:
                # Första svepet på den högre tidsramen: dess stapel måste stänga innanför zonen. Beslutet
                # tas först när den stapeln har stängt (htf_ready) – innan dess görs ingenting med setupen,
                # så stängningen och extremen som används här är kända när de används (ingen framtidsläcka).
                hs = (st[i] // htf_ns) * htf_ns
                he = hs + htf_ns
                j = int(np.searchsorted(st, he)) - 1
                if j >= n or en[min(j, n - 1)] < he:
                    continue                               # den högre stapeln är inte färdig i datan
                seg = slice(int(np.searchsorted(st, hs)), j + 1)
                hc = c[j]
                if (hc > z.price) if d < 0 else (hc < z.price):
                    continue
                ext = float(h[seg].max() if d < 0 else l[seg].min())
                setup = _Setup("aggressiv", d, z, j, ext, why, "second", htf_ready=he)
            break
    return trades, setup


def live_status(trades: list[Trade], setup: _Setup | None, bars: pd.DataFrame, window: int, kind: str) -> dict:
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
                "fvg": [round(x, 6) for x in t.fvg], "entry_typ": kind,
                "delvinst_tagen": bool(t.context.get("delvinst")),
                **({"forvaltning": f"delvinst tagen vid 1:2, stoppet flyttat till breakeven {t.entry:.6g}"}
                   if t.context.get("delvinst") else {})}
    if setup is not None:
        d = setup.direction
        if setup.kind == "passiv" and setup.phase == "limit":
            trig = (f"limitorder {'sälj' if d < 0 else 'köp'} i mitten av IFVG {setup.limit:.6g}, stopp {setup.stop:.6g},"
                    f" mål {setup.target:.6g}")
        elif setup.kind == "passiv":
            trig = f"MSS: hel kropp {'under' if d < 0 else 'över'} FVG {setup.fvg[0 if d < 0 else 1]:.6g}"
        else:
            trig = f"andra svepet av {setup.zone.price:.6g} på lägre tidsram (bara veke)"
        return {"action": "BEHÅLL", "status": "BEVAKA", "riktning": "LÅNG" if d > 0 else "KORT",
                "niva": f"{setup.zone.name} {setup.zone.price:.6g} svept", "smt": setup.smt, "trigger": trig,
                "entry_typ": kind}
    return {"action": "BEHÅLL", "status": "INGEN SETUP", "entry_typ": kind}


class Strategi7Entry:
    name = "s7_entry"
    kind = "trade"
    description = "Din passiva och aggressiva entry: likviditetssvep, SMT, MSS/IFVG eller dubbelsvep"

    def __init__(self, params: dict, pairs: dict, train_fraction: float = 0.7):
        self.p, self.train_fraction = params, train_fraction
        stock_pair = params.get("smt_pair_stocks", "NQ=F")
        self.pairs = {**{t: stock_pair for t in params.get("stocks", [])}, **pairs}

    def params_for(self, symbol: str) -> dict:
        if symbol in set(self.p.get("stocks", [])):
            s = self.p.get("stock_session", ["09:30", "16:00"])
            return {**self.p, "sessions": {"ordinarie": s}, "intraday_close": self.p.get("stock_intraday_close", s[1]),
                    "intraday_close_tz": NY}
        return self.p

    def _one(self, store: Storage, symbol: str, tf: str, news: np.ndarray) -> list[dict]:
        b = store.get_bars(symbol, tf)
        min_days = float(self.p.get("min_days_1m", 5)) if tf == "1m" else 0
        if len(b) < 300 or (min_days and (b.index[-1] - b.index[0]).days < min_days):
            return []
        b4 = htf_bars(store, symbol, "4h")
        pair = self.pairs.get(symbol)
        pb = store.get_bars(pair, tf) if pair else None
        if tf == "1m" and (pb is None or pb.empty) and pair:
            pb = store.get_bars(pair, "5m")              # parets 1m saknas – SMT mot 5m
        out = []
        p = self.params_for(symbol)
        for kind in self.p.get("variants", ["passiv", "aggressiv"]):
            trades, setup = run_s7(b, pb, b4, p, kind, news)
            split = b.index[int(len(b) * self.train_fraction)]
            stt = trade_stats(trades, self.p.get("risk_per_trade", 0.01), split)
            closed = [t for t in trades if t.exit_reason]
            stt["utgangar"] = {k: sum(t.exit_reason == k for t in closed)
                               for k in ("mål", "stopp", "breakeven", "sessionsslut", "nyheter")}
            stt["delvinster"] = sum(bool(t.context.get("delvinst")) for t in closed)
            out.append({"tidsram": f"{tf} {kind}", "variant": kind, "par": pair,
                        "historik_dagar": (b.index[-1] - b.index[0]).days, "stats": stt,
                        "live": live_status(trades, setup, b, int(self.p.get("live_window_bars", 2)), kind),
                        "senaste_affarer": [t.as_dict() for t in trades[-10:]],
                        "senaste_kurs": float(b["close"].iloc[-1]), "data_till": str(b.index[-1])})
        return out

    def evaluate(self, store: Storage, symbol: str) -> list[dict]:
        news = news_times(store, self.p.get("news_events", ["CPI", "NFP", "FOMC"]))
        out = self._one(store, symbol, self.p.get("ltf", "5m"), news)
        if symbol in set(self.p.get("instruments_1m", [])):
            out += self._one(store, symbol, "1m", news)
        return out
