"""Marknadsläge: KÖPLÄGE, SÄLJLÄGE eller NEUTRALT per instrument – med skäl, möjliga utfall och avgörande nivåer.

Läget väger ihop allt systemet samlat in och räknat fram, och varje del redovisas med sitt bidrag:
  trend (pris mot 50/200-dagars medel), momentum (20 dagar mot normal rörelse, RSI), dina strategiers
  signaler efter riskgranskning, likviditet (nyliga svep av otestade nivåer), riskaptit (VIX, för aktier),
  säsong för perioden, institutionell konsensus och historiska analoger (hur det gick när läget var som nu).

Möjliga utfall (upp / sidled / ned) tas ur historiken: perioder med samma trendläge, med n och period.
Nivåerna är de otestade likviditetsnivåer som strategierna bevakar (samma som i terminalen), med vad
som bekräftar uppgång eller nedgång enligt reglerna: stängning med kroppen bortom nivån = brott,
veke bortom men stängning tillbaka = svep.

Inga påhittade sannolikheter: varje andel kommer ur datan och visas med n. Beslutsunderlag, inte rådgivning.
Strategireglerna ändras inte – läget är en sammanvägning ovanpå dem.
"""
from __future__ import annotations

import math

import numpy as np
import pandas as pd

from analysis.indicators import rsi
from analysis.market_data import is_rate, series_of

TRADING_DAYS = {"vecka": 5, "manad": 21, "kvartal": 63}
HORIZON_TXT = {"vecka": "kommande vecka", "manad": "kommande månad", "kvartal": "kommande kvartal"}
SEASON_KEY = {"vecka": "vecka", "manad": "manad", "kvartal": "kvartal"}
EQUITY = {"NQ=F", "ES=F", "^OMX", "QQQ", "SPY", "AAPL", "MSFT", "NVDA", "GOOGL", "AMZN", "META", "TSLA"}
BUY, SELL, NEUTRAL = "KÖPLÄGE", "SÄLJLÄGE", "NEUTRALT"
STRONG_BUY, STRONG_SELL = "STARKT KÖPLÄGE", "STARKT SÄLJLÄGE"
THRESHOLD, STRONG = 2.0, 5.0      # summa av bidragen för köp-/säljläge respektive starkt läge
BREADTH = {"NQ=F": "nasdaq100", "QQQ": "nasdaq100", "ES=F": "sp500", "SPY": "sp500", "^OMX": "omxs30"}
INDEX_MEMBERS = {"NQ=F": ("AAPL", "MSFT", "NVDA", "GOOGL", "AMZN", "META", "TSLA")}


def sv(x: float, dec: int = 2) -> str:
    """Svenskt talformat: mellanslag som tusentalsavgränsare, komma som decimaltecken."""
    return f"{x:,.{dec}f}".replace(",", "\u00a0").replace(".", ",")


def svp(x: float, dec: int = 1, sign: bool = True) -> str:
    return (f"{x * 100:+.{dec}f}" if sign else f"{x * 100:.{dec}f}").replace(".", ",").replace("-", "−") + "\u00a0%"


def lage_of(total: float) -> str:
    return STRONG_BUY if total >= STRONG else BUY if total >= THRESHOLD else \
        STRONG_SELL if total <= -STRONG else SELL if total <= -THRESHOLD else NEUTRAL


def direction(lage: str) -> int:
    return 1 if "KÖP" in lage else -1 if "SÄLJ" in lage else 0


def _f(x):
    try:
        x = float(x)
    except (TypeError, ValueError):
        return None
    return x if math.isfinite(x) else None


def _factor(name: str, score: float, text: str) -> dict:
    return {"namn": name, "poang": round(float(score), 2), "text": text}


# ------------------------------------------------------------ delbedömningar
def trend_factor(s: pd.Series) -> dict | None:
    if len(s) < 200:
        return None
    last, m50, m200 = float(s.iloc[-1]), s.rolling(50).mean(), float(s.rolling(200).mean().iloc[-1])
    rising = m50.iloc[-1] > m50.iloc[-21]
    sc = (1 if last > m200 else -1) + (1 if (m50.iloc[-1] > m200 and rising) else -1 if (m50.iloc[-1] < m200 and not rising) else 0)
    where = "över" if last > m200 else "under"
    t = f"Priset {where} 200-dagars medel; 50-dagars medel {'stiger' if rising else 'faller'} och ligger " \
        f"{'över' if m50.iloc[-1] > m200 else 'under'} 200-dagars"
    return _factor("Trend", sc, t)


def momentum_factor(s: pd.Series, rate: bool) -> dict | None:
    if len(s) < 80:
        return None
    r = s.diff() if rate else np.log(s).diff()
    vol = float(r.iloc[-60:].std())
    if not vol:
        return None
    ch = float(s.iloc[-1] - s.iloc[-21]) if rate else float(np.log(s.iloc[-1] / s.iloc[-21]))
    z = ch / (vol * math.sqrt(20))
    sc = max(-1.0, min(1.0, z))
    rv = _f(rsi(s).iloc[-1]) if not rate else None
    note = ""
    if rv is not None and rv >= 70:
        sc -= 0.5
        note = f"; RSI {rv:.0f} = överköpt"
    elif rv is not None and rv <= 30:
        sc += 0.5
        note = f"; RSI {rv:.0f} = översålt"
    chtxt = f"{sv(ch * 100)} %-enheter" if rate else svp(math.exp(ch) - 1)
    return _factor("Momentum", sc, f"Senaste 20 handelsdagarna {chtxt}, {sv(abs(z), 1)} gånger en normal rörelse "
                                   f"{'uppåt' if z > 0 else 'nedåt'}{note}")


def strategy_factor(bus, sym: str) -> dict | None:
    """Dina strategier efter riskmanagerns granskning (senaste omgången)."""
    from core.bus import RISK_REVIEW
    m = bus.latest(RISK_REVIEW)
    if not m:
        return None
    rows = [r for r in m.payload.get("signalgranskning", []) if r.get("ticker") == sym]
    if not rows:
        return None
    best, sc = None, 0.0
    for r in rows:
        f, beslut = r.get("slutligt_forslag"), r.get("beslut")
        v = {"KÖP": 2.0, "SÄLJ": -2.0}.get(f, 0.0) if beslut != "AVVISAD" else 0.0
        if f == "BEVAKA":                       # riktning ur entry/stopp: stopp under entry = lång
            e, st = _f(r.get("entry")), _f(r.get("stop"))
            v = 0.0 if e is None or st is None else (0.5 if st < e else -0.5)
        if abs(v) > abs(sc):
            sc, best = v, r
    if best is None:
        best = rows[0]
    strat = {"s1_intraday": "strategi 1", "s2_swing": "strategi 2", "s3_fundamental": "strategi 3"}.get(
        best.get("strategi"), best.get("strategi") or "strategi")
    t = f"{strat}{(' ' + best['tidsram']) if best.get('tidsram') else ''}: {best.get('slutligt_forslag')} " \
        f"({(best.get('beslut') or '').lower()} av riskmanagern)"
    return _factor("Dina strategier", sc, t)


def liquidity_factor(store, cfg, sym: str, days: int = 5) -> tuple[dict | None, list[dict], float | None]:
    """Nyliga svep av likviditetsnivåer (veke bortom, kroppen tillbaka) + de nivåer som bevakas."""
    from terminal.saudade import chart_levels
    levels, px = [], None
    for iv in ("1d", "4h"):
        try:
            for lv in chart_levels(store, cfg, sym, iv, max_levels=12):
                lv["tidsram"] = {"1d": "dag", "4h": "4 timmar"}[iv]
                if not any(abs(x["pris"] - lv["pris"]) <= abs(lv["pris"]) * 0.0005 and x["sida"] == lv["sida"] for x in levels):
                    levels.append(lv)
        except Exception:  # noqa: BLE001 – ingen nivådata för instrumentet
            continue
    s = series_of(store, sym)
    if not s.empty:
        px = float(s.iloc[-1])
    if not levels:
        return None, [], px
    cutoff = pd.Timestamp.now(tz="UTC") - pd.Timedelta(days=days + 2)
    recent = [lv for lv in levels if lv["status"] == "svept" and lv.get("svep_t")
              and pd.Timestamp(lv["svep_t"], unit="s", tz="UTC") >= cutoff]
    if not recent:
        f = _factor("Likviditet", 0, "Inga svep av bevakade nivåer de senaste dagarna")
    else:
        last = max(recent, key=lambda x: x["svep_t"])               # det senaste svepet avgör riktningen
        when = pd.Timestamp(last["svep_t"], unit="s", tz="UTC").tz_convert("Europe/Stockholm")
        hi = last["sida"] == "high"
        others = len(recent) - 1
        f = _factor("Likviditet", -1.0 if hi else 1.0,
                    f"Senaste svepet: {last['namn']} {sv(last['pris'])} ({when:%-d/%-m}) – likviditet togs "
                    f"{'ovanför' if hi else 'under'} och priset stängde tillbaka, talar för "
                    f"{'nedgång' if hi else 'uppgång'}" + (f" ({others} svep till de senaste dagarna)" if others else ""))
    return f, levels, px


def risk_factor(store, sym: str) -> dict | None:
    """Riskaptit via VIX – bara för aktier och aktieindex."""
    if sym not in EQUITY:
        return None
    v = series_of(store, "^VIX")
    if len(v) < 60:
        return None
    now, avg = float(v.iloc[-1]), float(v.iloc[-50:].mean())
    if now > 1.2 * avg:
        return _factor("Riskaptit", -1, f"VIX {sv(now, 1)} är {svp(now / avg - 1, 0)} över sitt 50-dagarssnitt – oro i marknaden")
    if now < 0.9 * avg:
        return _factor("Riskaptit", 0.5, f"VIX {sv(now, 1)} ({svp(now / avg - 1, 0)} mot 50-dagarssnittet) – lugn marknad")
    return _factor("Riskaptit", 0, f"VIX {sv(now, 1)} nära sitt 50-dagarssnitt")


def breadth_factor(bus, sym: str) -> dict | None:
    """Marknadsbredd för index: hur stor andel av bolagen som ligger över sitt 200-dagars medel."""
    from core.bus import ANALYSIS
    key = BREADTH.get(sym)
    m = bus.latest(ANALYSIS) if key else None
    b = (m.payload.get("bredd") or {}).get(key) if m else None
    if not b or b.get("andel_over_sma200") is None:
        return None
    a = float(b["andel_over_sma200"])
    sc = 0.5 if a >= 0.6 else -0.5 if a <= 0.4 else 0
    return _factor("Bredd", sc, f"{svp(a, 0, sign=False)} av indexets {b.get('antal')} bolag över sitt 200-dagars medel; "
                                f"median senaste månaden {svp(b.get('median_avk_1m') or 0)}")


def insider_factor(store, sym: str, days: int = 30) -> dict | None:
    """Insynshandel senaste månaden (SEC/FI): köp mot sälj i värde. För index: Mag7 sammantaget."""
    members = INDEX_MEMBERS.get(sym, (sym,))
    since = (pd.Timestamp.today() - pd.Timedelta(days=days)).strftime("%Y-%m-%d")
    ins = store.get_insider(since=since)
    if ins is None or ins.empty:
        return None
    ins = ins[ins["ticker"].isin(members)]
    if ins.empty:
        return None
    buy = float(ins.loc[ins["typ"] == "KÖP", "varde"].sum())
    sell = float(ins.loc[ins["typ"] == "SÄLJ", "varde"].sum())
    if buy + sell <= 0:
        return None
    sc = 0.5 if buy > sell else -0.5 if sell > 3 * max(buy, 1) else 0
    who = "Mag7" if sym in INDEX_MEMBERS else "bolaget"
    return _factor("Insynshandel", sc, f"Insynspersoner i {who} senaste {days} dagarna: köp {sv(buy / 1e6, 1)} mn, "
                                       f"sälj {sv(sell / 1e6, 1)} mn (stora sälj är ofta planerade och väger lätt)")


def dollar_factor(store, sym: str) -> dict | None:
    """Guld, silver och olja prissätts i dollar: en stark dollar är motvind."""
    if sym not in ("GC=F", "SI=F", "CL=F", "BZ=F"):
        return None
    d = series_of(store, "DX-Y.NYB")
    if len(d) < 80:
        return None
    r = np.log(d).diff()
    z = float(np.log(d.iloc[-1] / d.iloc[-21])) / (float(r.iloc[-60:].std()) * math.sqrt(20))
    sc = -0.5 if z >= 1 else 0.5 if z <= -1 else 0
    return _factor("Dollarn", sc, f"Dollarindex {svp(float(d.iloc[-1] / d.iloc[-21] - 1))} senaste 20 dagarna – "
                                  f"{'motvind' if sc < 0 else 'medvind' if sc > 0 else 'neutral påverkan'}")


def season_factor(store, sym: str, h: str) -> dict | None:
    from analysis.seasonality import MIN_N, seasonal_outlook
    so = seasonal_outlook(store, sym, SEASON_KEY[h])
    if not so or not so.get("n") or so.get("n", 0) < MIN_N:
        return None
    share, med = so.get("andel_pos"), so.get("median")
    sc = 1 if (share or 0) >= 0.65 and (med or 0) > 0 else -1 if (share or 1) <= 0.35 and (med or 0) < 0 else 0
    return _factor("Säsong", sc, f"Samma period tidigare år: upp {svp(share, 0, sign=False)} av åren, median {svp(med)} "
                                 f"(n {so['n']}, {so.get('period', '')})")


def consensus_factor(store, sym: str, h: str) -> dict | None:
    from analysis.reports import consensus
    c = consensus(store, sym, h)
    if not c or not c.get("n_institutioner"):
        return None
    d = (c.get("riktning") or "").lower()
    sc = 1 if d.startswith("upp") else -1 if d.startswith("ned") else 0
    return _factor("Konsensus", sc, f"Institutionella outlooks: {c.get('riktning_text') or d} "
                                    f"({c['n_institutioner']} institut, viktat efter träffsäkerhet)")


def analogs(s: pd.Series, h: str, rate: bool) -> dict | None:
    """Hur det gick under motsvarande period när trendläget var som nu (pris mot SMA200, SMA50 mot SMA200).
    Bara historiska utfall som var kända vid varje tidpunkt används – ingen framtidsdata."""
    n = TRADING_DAYS[h]
    if len(s) < 260 + n:
        return None
    m50, m200 = s.rolling(50).mean(), s.rolling(200).mean()
    state = (s > m200).astype(int) * 2 + (m50 > m200).astype(int)
    fwd = (s.shift(-n) - s) if rate else (s.shift(-n) / s - 1)
    df = pd.DataFrame({"state": state, "fwd": fwd, "ok": m200.notna()}).iloc[:-n]
    df = df[df["ok"]]
    now_state = int(state.iloc[-1])
    same = df[df["state"] == now_state]["fwd"].dropna()
    base = df["fwd"].dropna()
    sample, cond = (same, True) if len(same) >= 60 else (base, False)
    if len(sample) < 60:
        return None
    r = (s.diff() if rate else np.log(s).diff()).dropna()
    band = 0.5 * float(r.iloc[-250:].std()) * math.sqrt(n)        # "tydlig rörelse" = mer än ½ σ för perioden
    up, down = float((sample > band).mean()), float((sample < -band).mean())
    q = sample.quantile([0.2, 0.5, 0.8])
    return {"villkorad": cond, "n": int(len(sample)), "fran": f"{sample.index[0]:%Y}", "till": f"{sample.index[-1]:%Y}",
            "p_upp": up, "p_ned": down, "p_sidled": max(0.0, 1 - up - down), "band": band,
            "q20": float(q.loc[0.2]), "q50": float(q.loc[0.5]), "q80": float(q.loc[0.8]),
            "andel_positiv": float((sample > 0).mean())}


# ------------------------------------------------------------ sammanvägning
def assess(store, cfg, bus, sym: str, h: str = "vecka", name: str | None = None, cache: dict | None = None) -> dict:
    s = series_of(store, sym)
    rate = is_rate(sym)
    out = {"ticker": sym, "namn": name or sym, "horisont": h, "ranta": rate}
    if len(s) < 200:
        return {**out, "lage": NEUTRAL, "sakerhet": "låg", "poang": 0.0, "faktorer": [], "saknas": True,
                "sammanfattning": "För lite historik för en bedömning."}
    cache = cache if cache is not None else {}
    if ("liq", sym) not in cache:                # nivåerna är desamma för alla horisonter
        cache[("liq", sym)] = liquidity_factor(store, cfg, sym) if not rate else (None, [], None)
    liq, levels, px = cache[("liq", sym)]
    px = px if px is not None else float(s.iloc[-1])
    an = analogs(s, h, rate)
    factors = [f for f in (trend_factor(s), momentum_factor(s, rate), strategy_factor(bus, sym), liq,
                           risk_factor(store, sym), breadth_factor(bus, sym), insider_factor(store, sym),
                           dollar_factor(store, sym), season_factor(store, sym, h), consensus_factor(store, sym, h)) if f]
    if an and an["villkorad"]:
        tilt = an["p_upp"] - an["p_ned"]
        sc = 1 if tilt >= 0.15 else -1 if tilt <= -0.15 else 0
        factors.append(_factor("Historiska analoger", sc,
                               f"När trendläget var som nu: tydligt upp {svp(an['p_upp'], 0, sign=False)}, ned "
                               f"{svp(an['p_ned'], 0, sign=False)} av perioderna (n {an['n']}, {an['fran']}–{an['till']})"))
    total = round(sum(f["poang"] for f in factors), 2)
    lage = lage_of(total)
    nz = [f["poang"] for f in factors if f["poang"]]
    agree = abs(sum(np.sign(nz))) / len(nz) if nz else 0
    sak = "hög" if agree >= 0.7 and abs(total) >= STRONG else "medel" if agree >= 0.5 and abs(total) >= THRESHOLD else "låg"
    strat = next((f for f in factors if f["namn"] == "Dina strategier"), None)
    dirn = direction(lage)
    conflict = bool(strat and strat["poang"] and dirn and np.sign(strat["poang"]) != dirn)

    lv_above = sorted([x for x in levels if x["pris"] > px and x["status"] == "otestad"], key=lambda x: x["pris"])[:2]
    lv_below = sorted([x for x in levels if x["pris"] < px and x["status"] == "otestad"], key=lambda x: -x["pris"])[:2]
    if not rate and (not lv_above or not lv_below):
        # inga otestade nivåer på ena sidan: senaste veckans högsta/lägsta (5 handelsdagar) som avgörande nivå
        from analysis.price_action import _ohlc
        d = _ohlc(store, sym)
        if len(d) >= 6:
            wk = d.iloc[-5:]
            hi_, lo_ = float(wk["high"].max()), float(wk["low"].min())
            if not lv_above and hi_ > px:
                lv_above = [{"namn": "Senaste veckans högsta", "pris": hi_, "sida": "high", "status": "otestad", "tidsram": "dag"}]
            if not lv_below and lo_ < px:
                lv_below = [{"namn": "Senaste veckans lägsta", "pris": lo_, "sida": "low", "status": "otestad", "tidsram": "dag"}]
    scen = scenarios(px, an, lv_above, lv_below, rate)
    watch = watch_levels(px, lv_above, lv_below, lage, rate)
    pro = sorted([f for f in factors if f["poang"] > 0], key=lambda f: -f["poang"])
    con = sorted([f for f in factors if f["poang"] < 0], key=lambda f: f["poang"])
    main = (pro if dirn > 0 or total >= 1 else con if dirn < 0 or total <= -1
            else sorted(pro + con, key=lambda f: -abs(f["poang"])))[:2]
    lean = "" if dirn else (", lutar åt köp" if total >= 1 else ", lutar åt sälj" if total <= -1 else "")
    summ = {STRONG_BUY: "Starkt köpläge", BUY: "Köpläge", STRONG_SELL: "Starkt säljläge", SELL: "Säljläge",
            NEUTRAL: "Neutralt"}[lage] + lean
    if main:
        summ += ". Främst: " + "; ".join(f["text"][0].lower() + f["text"][1:] for f in main)
    up_l, dn_l = (lv_above[0] if lv_above else None), (lv_below[0] if lv_below else None)
    decide = []
    if up_l:
        decide.append(f"kroppen stänger över {sv(up_l['pris'])} ({up_l['namn']}) → uppgång bekräftad")
    if dn_l:
        decide.append(f"kroppen stänger under {sv(dn_l['pris'])} ({dn_l['namn']}) → nedgång bekräftad")
    beslut = ("Avgör: " + "; ".join(decide) + ". Veke bortom men stängning tillbaka = svep, då gäller motsatt håll.") \
        if decide else "Inga otestade nivåer nära priset – följ föregående dags och veckas högsta/lägsta."
    if conflict:
        summ += ". OBS: dina strategier pekar åt motsatt håll – strategins nivåer och stopp gäller."
    return {**out, "senaste": px, "lage": lage, "sakerhet": sak, "poang": total, "faktorer": factors,
            "for": [f["namn"] for f in pro], "emot": [f["namn"] for f in con], "konflikt": conflict,
            "analoger": an, "utfall": scen, "nivaer": watch, "sammanfattning": summ, "avgor": beslut}


def _move(px: float, x: float | None, rate: bool) -> float | None:
    if x is None:
        return None
    return px + x if rate else px * (1 + x)


def scenarios(px: float, an: dict | None, above: list, below: list, rate: bool) -> list[dict]:
    """Tre möjliga utfall med historisk frekvens och mål i form av bevakade nivåer och percentiler."""
    if not an:
        return []
    up_t = above[0] if above else None
    dn_t = below[0] if below else None
    pct = (lambda v: f"{sv(v * 100)} %-enheter") if rate else svp
    return [
        {"utfall": "Upp", "andel": an["p_upp"], "mal_niva": up_t["pris"] if up_t else None,
         "mal_namn": up_t["namn"] if up_t else None, "typiskt": _move(px, an["q80"], rate),
         "text": (f"Mot {up_t['namn']} {sv(up_t['pris'])}" if up_t else "Ingen otestad nivå ovanför")
                 + f"; historiskt 80:e percentil {pct(an['q80'])}"},
        {"utfall": "Sidled", "andel": an["p_sidled"], "mal_niva": None, "mal_namn": None, "typiskt": _move(px, an["q50"], rate),
         "text": f"Inom ±{sv(an['band'] * 100, 1)} {'%-enheter' if rate else '%'}; median {pct(an['q50'])}"},
        {"utfall": "Ned", "andel": an["p_ned"], "mal_niva": dn_t["pris"] if dn_t else None,
         "mal_namn": dn_t["namn"] if dn_t else None, "typiskt": _move(px, an["q20"], rate),
         "text": (f"Mot {dn_t['namn']} {sv(dn_t['pris'])}" if dn_t else "Ingen otestad nivå under")
                 + f"; historiskt 20:e percentil {pct(an['q20'])}"},
    ]


def watch_levels(px: float, above: list, below: list, lage: str, rate: bool) -> list[dict]:
    """De bevakade nivåerna med vad som bekräftar upp eller ned (strategiernas regel för svep och brott)."""
    out = []
    fmt = sv
    for i, lv in enumerate(above):
        nxt = above[i + 1] if i + 1 < len(above) else None
        out.append({"namn": lv["namn"], "pris": lv["pris"], "sida": "ovanför", "tidsram": lv.get("tidsram"),
                    "avstand": (lv["pris"] - px) if rate else lv["pris"] / px - 1,
                    "upp": f"Stängning ({lv.get('tidsram', 'dag')}) med kroppen över {fmt(lv['pris'])} = brott uppåt"
                           + (f", nästa mål {fmt(nxt['pris'])}" if nxt else ""),
                    "ned": f"Veke över {fmt(lv['pris'])} men stängning under = svep av likviditet, talar för nedgång "
                           "(strategin kräver SMT och IFVG för att agera)"})
    for i, lv in enumerate(below):
        nxt = below[i + 1] if i + 1 < len(below) else None
        out.append({"namn": lv["namn"], "pris": lv["pris"], "sida": "under", "tidsram": lv.get("tidsram"),
                    "avstand": (lv["pris"] - px) if rate else lv["pris"] / px - 1,
                    "ned": f"Stängning ({lv.get('tidsram', 'dag')}) med kroppen under {fmt(lv['pris'])} = brott nedåt"
                           + (f", nästa mål {fmt(nxt['pris'])}" if nxt else ""),
                    "upp": f"Veke under {fmt(lv['pris'])} men stängning över = svep av likviditet, talar för uppgång "
                           "(strategin kräver SMT och IFVG för att agera)"})
    return out


def assess_all(store, cfg, bus, symbols: list[str], h: str = "vecka", names: dict | None = None,
               cache: dict | None = None) -> list[dict]:
    out = []
    for sym in symbols:
        if is_rate(sym):
            continue
        try:
            out.append(assess(store, cfg, bus, sym, h, (names or {}).get(sym), cache))
        except Exception as e:  # noqa: BLE001 – ett instrument får inte stoppa rapporten
            out.append({"ticker": sym, "namn": (names or {}).get(sym, sym), "lage": NEUTRAL, "sakerhet": "låg",
                        "poang": 0.0, "faktorer": [], "saknas": True, "sammanfattning": f"Kunde inte bedömas: {e}"})
    return out


# ------------------------------------------------------------ rapportavsnitt
ARROW = {STRONG_BUY: "▲▲", BUY: "▲", NEUTRAL: "◆", SELL: "▼", STRONG_SELL: "▼▼"}


def short_label(r: dict) -> str:
    lean = "" if direction(r["lage"]) else (" ↗" if r["poang"] >= 1 else " ↘" if r["poang"] <= -1 else "")
    return f"{ARROW[r['lage']]} {r['lage'].capitalize()}{lean}"


def _score(x: float) -> str:
    return f"{x:+.1f}".replace(".", ",").replace("-", "−")


def section(results: list[dict], h: str = "vecka") -> dict:
    """Avsnittet "Köp- eller säljläge" för rapporterna (samma blockformat som övriga avsnitt)."""
    from analysis.market_story import _list, _table, _text
    rows = []
    for r in results:
        if r.get("saknas"):
            rows.append([r["namn"], "saknas", "", "", "", r.get("sammanfattning", "")])
            continue
        ut = {u["utfall"]: u["andel"] for u in r.get("utfall", [])}
        odds = " / ".join(svp(ut[k], 0, sign=False) for k in ("Upp", "Sidled", "Ned")) if ut else "saknas"
        up = next((l for l in r["nivaer"] if l["sida"] == "ovanför"), None)
        dn = next((l for l in r["nivaer"] if l["sida"] == "under"), None)
        lv = " · ".join(x for x in ((f"över {sv(up['pris'])}" if up else ""), (f"under {sv(dn['pris'])}" if dn else "")) if x)
        rows.append([r["namn"], short_label(r), _score(r["poang"]), r["sakerhet"], odds, lv or "–"])
    blocks = [
        _text(f"Sammanvägning av allt systemet samlat in för {HORIZON_TXT[h]}: trend, momentum, dina strategier efter "
              "riskgranskning, likviditetssvep, riskaptit (VIX), marknadsbredd, insynshandel, dollarn, säsong, "
              "institutionell konsensus och hur det historiskt gick när läget var som nu. Varje del ger poäng åt köp (+) "
              f"eller sälj (−). Summa ≥ +{sv(THRESHOLD, 0)} = köpläge, ≤ −{sv(THRESHOLD, 0)} = säljläge, "
              f"±{sv(STRONG, 0)} = starkt. Upp/sidled/ned = andel av historiska perioder med samma trendläge där "
              "kursen rörde sig mer än en halv normal rörelse. Nivåerna är de otestade likviditetsnivåer som strategierna "
              "bevakar: stängning med kroppen bortom = brott, veke bortom men stängning tillbaka = svep."),
        _table(["Instrument", "Läge", "Poäng", "Säkerhet", "Upp / sidled / ned", "Avgörande nivåer"], rows,
               "Översikt"),
    ]
    for r in results:
        if r.get("saknas"):
            continue
        pts = [r["sammanfattning"], r["avgor"]]
        pts += [f"Möjligt utfall {u['utfall'].lower()} ({svp(u['andel'], 0, sign=False)} av liknande perioder): {u['text']}"
                for u in r.get("utfall", [])]
        pts += [f"Bevakad nivå {l['sida']} {sv(l['pris'])} – {l['namn']} "
                f"({svp(l['avstand']) if not r['ranta'] else sv(l['avstand'])}): "
                f"{l['upp'] if l['sida'] == 'ovanför' else l['ned']}. {l['ned'] if l['sida'] == 'ovanför' else l['upp']}."
                for l in r["nivaer"]]
        pts += [f"Underlag {_score(f['poang'])} {f['namn']}: {f['text']}" for f in r["faktorer"]]
        blocks.append(_list(pts, f"{r['namn']} – {short_label(r)} ({_score(r['poang'])}, säkerhet {r['sakerhet']})"))
    return {"id": "lage", "rubrik": f"Köp- eller säljläge – {HORIZON_TXT[h]}", "block": blocks}


def notify_lines(results: list[dict], limit: int = 10) -> list[str]:
    out = []
    for r in results[:limit]:
        if r.get("saknas"):
            continue
        up = next((l for l in r["nivaer"] if l["sida"] == "ovanför"), None)
        dn = next((l for l in r["nivaer"] if l["sida"] == "under"), None)
        lv = ", ".join(x for x in ((f"över {sv(up['pris'])}" if up else ""), (f"under {sv(dn['pris'])}" if dn else "")) if x)
        out.append(f"{r['namn']}: {short_label(r)} ({_score(r['poang'])})" + (f" – avgör {lv}" if lv else ""))
    return out
