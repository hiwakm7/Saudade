"""Dagliga och veckovisa marknadsanalyser i fyra avsnitt.

Allt bygger på data som redan finns i databasen. Saknas något skrivs det ut.
Framåtblickar formuleras som villkorade scenarier, aldrig som förutsägelser,
och samtidiga nyheter beskrivs som "sammanföll med" (utom schemalagda händelser).

Strukturen är generisk så att terminalen (fliken Rapporter), dagsrapporten och
veckorapporten kan rendera den likadant:
    {titel, skapad, period, period_text, avsnitt:[{id, rubrik, block:[...]}], disclaimer, notis}
Ett block är {typ:"text"|"lista"|"tabell", rubrik, text | punkter | kolumner+rader, saknas}.
"""
from __future__ import annotations

import html
import math
import re
from datetime import datetime, timezone

import numpy as np
import pandas as pd

from analysis.market_data import close_of, load_macro
from data_sources.events import opex_dates

DISCLAIMER = "Beslutsunderlag – inte finansiell rådgivning"
MINUS = "−"
TZ = "Europe/Stockholm"

# Instrument i "Vad rörde marknaden" (ticker eller FRED-serie, visningsnamn)
MOVERS = [("NQ=F", "Nasdaq 100-termin (NQ)"), ("ES=F", "S&P 500-termin (ES)"), ("QQQ", "QQQ"), ("SPY", "SPY"),
          ("^VIX", "VIX"), ("DX-Y.NYB", "Dollarindex (DXY)"), ("DGS10", "USA 10 år"), ("GC=F", "Guld"),
          ("CL=F", "Olja (WTI)"), ("BTC-USD", "Bitcoin"), ("^OMX", "OMXS30")]
MAG7 = ["AAPL", "MSFT", "GOOGL", "AMZN", "NVDA", "META", "TSLA"]
SCHEDULED = ("CPI", "NFP", "FOMC")
EVENT_NAMES = {"CPI": "KPI (USA)", "NFP": "Jobbrapport (NFP)", "FOMC": "Fed-räntebesked (FOMC)"}
HORIZON = {"s1_intraday": "Intradag: samma dag", "s2_swing": "Swing: dagar–veckor",
           "s3_fundamental": "Fundamental: veckor–månader",
           "s4_regim": "Regim: veckor–månader", "s5_aggressiv": "Aggressiv: intradag (London/NY AM) eller swing", "s7_entry": "Passiv eller aggressiv entry, intradag (London/NY AM)",
           "s6_statistisk": "Statistisk: dagar (rekyl) till veckor (trendswing)"}
STRAT_NAME = {"s1_intraday": "Strategi 1 (intradag)", "s2_swing": "Strategi 2 (swing)",
              "s3_fundamental": "Strategi 3 (fundamental)",
              "s4_regim": "Strategi 4 (agent 05:s regimstrategi)", "s5_aggressiv": "Strategi 5 (aggressiv)", "s7_entry": "Strategi 7 (passiv/aggressiv entry)",
              "s6_statistisk": "Strategi 6 (agent 05:s statistiska)"}


# ------------------------------------------------------------ formatering (svenska)
def _ok(x) -> bool:
    return x is not None and not (isinstance(x, float) and not math.isfinite(x))


def fnum(x, dec: int | None = None) -> str:
    if not _ok(x):
        return "saknas"
    x = float(x)
    if dec is None:
        dec = 0 if abs(x) >= 10000 else 1 if abs(x) >= 1000 else 2 if abs(x) >= 1 else 4
    s = f"{abs(x):,.{dec}f}".replace(",", "\u00a0").replace(".", ",")   # hårt mellanslag: talet bryts inte
    return (MINUS if x < 0 else "") + s


def _exact(m) -> str:
    """Talet i en trigger med svensk decimal och tusental, utan avrundning."""
    whole, _, dec = m.group().partition(".")
    return f"{int(whole):,}".replace(",", "\u00a0") + ("," + dec if dec else "")


def fpct(x, dec: int = 1, sign: bool = True) -> str:
    if not _ok(x):
        return "saknas"
    v = float(x) * 100
    s = f"{abs(v):.{dec}f}".replace(".", ",")
    return ("+" if v > 0 and sign else MINUS if v < 0 else "") + s + "\u00a0%"


def fchg(x, unit: str = "", dec: int = 2) -> str:
    if not _ok(x):
        return "saknas"
    s = f"{abs(float(x)):.{dec}f}".replace(".", ",")
    return ("+" if x > 0 else MINUS if x < 0 else "") + s + unit


def _local(ts) -> pd.Timestamp:
    return pd.Timestamp(ts).tz_convert(TZ) if pd.Timestamp(ts).tzinfo else pd.Timestamp(ts).tz_localize("UTC").tz_convert(TZ)


def _when(ts, date_only: bool = False) -> str:
    t = _local(ts)
    days = ["mån", "tis", "ons", "tors", "fre", "lör", "sön"]
    return f"{days[t.weekday()]} {t.day}/{t.month}" + ("" if date_only else f" {t:%H:%M}")


def _event_name(kind: str) -> str:
    if kind.startswith("RAPPORT "):
        return f"Kvartalsrapport {kind.split(' ', 1)[1]}"
    return EVENT_NAMES.get(kind, kind)


def _text(text: str, rubrik: str | None = None) -> dict:
    return {"typ": "text", "text": text, **({"rubrik": rubrik} if rubrik else {})}


def _list(punkter: list[str], rubrik: str | None = None, saknas: str = "Ingen data för perioden.") -> dict:
    return {"typ": "lista", "rubrik": rubrik, "punkter": punkter, **({} if punkter else {"saknas": saknas})}


def _table(kolumner: list[str], rader: list[list], rubrik: str | None = None, saknas: str = "Ingen data.") -> dict:
    return {"typ": "tabell", "rubrik": rubrik, "kolumner": kolumner, "rader": rader, **({} if rader else {"saknas": saknas})}


# ------------------------------------------------------------ hjälp för data
def _change(store, sym: str, n: int, macro: dict) -> tuple[float | None, float | None, str | None]:
    """(senaste, förändring, datum). Räntor anges i procentenheter, övriga i andel."""
    if sym in macro:
        s = macro[sym].dropna()
        if len(s) > n:
            return float(s.iloc[-1]), float(s.iloc[-1] - s.iloc[-1 - n]), s.index[-1].strftime("%Y-%m-%d")
        return (float(s.iloc[-1]) if len(s) else None), None, None
    px = store.get_prices(sym)
    if len(px) <= n:
        return None, None, None
    c = close_of(px).dropna()
    return float(c.iloc[-1]), float(c.iloc[-1] / c.iloc[-1 - n] - 1), c.index[-1].strftime("%Y-%m-%d")


SESSION_NAMES = {"asia": "Asiensessionens", "london": "Londonsessionens", "new_york": "New York-sessionens"}
PERIOD_LEVEL = {"pd": "Föregående dags", "pw": "Föregående veckas", "pm": "Föregående månads", "pq": "Föregående kvartals"}


def level_label(name: str, period: str = "") -> str:
    """Läsbart namn på en likviditetsnivå, t.ex. "pdl" → "Föregående dags lägsta"."""
    side = "högsta" if name.endswith(("h", "_high")) else "lägsta"
    if name[:2] in PERIOD_LEVEL and len(name) == 3:
        return f"{PERIOD_LEVEL[name[:2]]} {side}"
    base = name.rsplit("_", 1)[0]
    if base in SESSION_NAMES:
        day = f" ({period[:10]})" if period else ""
        return f"{SESSION_NAMES[base]} {side}{day}"
    ev = {"cpi": "KPI", "nfp": "NFP", "fomc": "FOMC"}.get(base, base.upper())
    return f"{ev}-nivåns {side}"


def s1_levels(store, cfg, t: str) -> dict:
    """Orörda likviditetsnivåer och väntande setups från strategi 1:s motor (samma som terminalens diagram)."""
    from strategy.liquidity import intraday_levels, run_engine
    p = cfg.get_path("strategies.s1_intraday", {})
    bars = store.get_bars(t, p.get("timeframe", "5m"))
    if len(bars) < 100:
        return {}
    pair = cfg.get_path("strategies.smt_pairs", {}).get(t)
    pb = store.get_bars(pair, p.get("timeframe", "5m")) if pair else None
    ev = store.get_events(p.get("news_events", list(SCHEDULED)))
    lv = intraday_levels(bars, p, ev)
    plv = intraday_levels(pb, p, ev) if pb is not None and not pb.empty else None
    _, pending = run_engine(bars, lv, pb, plv, p)
    now = bars.index[-1]
    active = [{"namn": level_label(l.name, l.period), "pris": float(l.price), "sida": l.side} for l in lv
              if l.active_from <= now < l.expires and not l.consumed]
    return {"senaste": float(bars["close"].iloc[-1]), "tid": now, "nivaer": active,
            "vantande": [{"riktning": "LÅNG" if s.direction > 0 else "KORT", "niva": s.level.name} for s in pending]}


def gamma_levels(store, cfg, t: str, price: float | None) -> dict:
    proxy = cfg.get_path("options.proxies", {}).get(t)
    g = store.kv_get(f"gex:{proxy}") if proxy else None
    if not g or not g.get("spot") or not _ok(price):
        return {}
    k = price / g["spot"]
    return {"proxy": proxy, "regim": g.get("regim"),
            **{n: (round(g[n] * k, 2) if g.get(n) else None) for n in ("call_wall", "put_wall", "gamma_flip")}}


def _label(universe, t: str) -> str:
    n = universe.name(t)
    if not n or n == t:
        return t
    return n if f"({t})" in n else f"{n}, {t}" if n.endswith(")") else f"{n} ({t})"


def _signals(bus) -> list[dict]:
    sig = bus.latest("signal.proposal")
    risk = bus.latest("risk.review")
    rv = {(r["ticker"], r.get("strategi"), r.get("tidsram")): r
          for r in (risk.payload.get("signalgranskning", []) if risk else [])}
    out = []
    for s in (sig.payload.get("signals", []) if sig else []):
        r = rv.get((s["ticker"], s.get("strategi"), s.get("tidsram")), {})
        out.append({**s, "_risk": r})
    return out


# ------------------------------------------------------------ huvudfunktion
def build_market_analysis(store, universe, bus, period: str = "dag", now: pd.Timestamp | None = None) -> dict:
    if period not in ("dag", "vecka"):
        raise ValueError("period måste vara 'dag' eller 'vecka'")
    cfg = universe.cfg
    now = pd.Timestamp(now or pd.Timestamp.now(tz="UTC"))
    now = now.tz_localize("UTC") if now.tzinfo is None else now.tz_convert("UTC")
    start = now - pd.Timedelta(days=1 if period == "dag" else 7)
    n = 1 if period == "dag" else 5
    macro = load_macro(store)
    ana_msg = bus.latest("analysis.report")
    ana = ana_msg.payload if ana_msg else {}
    risk_msg = bus.latest("risk.review")
    risk = risk_msg.payload if risk_msg else {}
    ctx = {"cfg": cfg, "store": store, "universe": universe, "bus": bus, "now": now, "start": start, "n": n,
           "macro": macro, "ana": ana, "risk": risk, "period": period,
           "mag7": cfg.get_path("news.focus_tickers", MAG7) or MAG7}
    ctx["signals"] = _signals(bus)
    ctx["levels"] = {}
    for t in ("NQ=F", "ES=F"):
        try:
            ctx["levels"][t] = s1_levels(store, cfg, t)
        except Exception:  # noqa: BLE001 – nivåer är ett tillägg, inte ett krav
            ctx["levels"][t] = {}

    a, drivers = _section_moved(ctx)
    b, ahead = _section_ahead(ctx)
    c, actions = _section_act(ctx)
    d = _section_relevant(ctx)
    lbl = "Dagsanalys" if period == "dag" else "Veckoanalys"
    loc = _local(now)
    return {
        "titel": f"{lbl} {loc:%Y-%m-%d}",
        "skapad": now.isoformat(timespec="seconds"),
        "period": period,
        "period_text": (f"{_when(start)} – {_when(now)} (svensk tid). Kursförändringar: senaste stängning mot "
                        f"{'föregående' if n == 1 else 'fem handelsdagar tidigare'}."),
        "avsnitt": [a, b, c, d],
        "disclaimer": DISCLAIMER,
        "notis": {"drivkrafter": drivers[:3], "framat": ahead[:3], "atgarder": actions},
    }


# ------------------------------------------------------------ a) Vad rörde marknaden
def _section_moved(ctx) -> tuple[dict, list[str]]:
    store, n, macro, ana = ctx["store"], ctx["n"], ctx["macro"], ctx["ana"]
    blocks, drivers = [], []

    rows = []
    for sym, label in MOVERS:
        last, chg, day = _change(store, sym, n, macro)
        if last is None:
            rows.append([label, "saknas", "saknas", "–"])
        elif sym in macro:
            rows.append([label, fnum(last, 2) + " %", fchg(chg * 100 if _ok(chg) else None, " bp", 0), day or "–"])
        else:
            rows.append([label, fnum(last), fpct(chg), day])
    blocks.append(_table(["Instrument", "Senaste", "Förändring", "Datum"], rows, "Huvudinstrument"))

    mag = []
    for t in ctx["mag7"]:
        last, chg, _ = _change(store, t, n, macro)
        if last is not None:
            mag.append((t, last, chg))
    mag.sort(key=lambda x: -abs(x[2]) if _ok(x[2]) else 0)
    missing = [t for t in ctx["mag7"] if t not in {m[0] for m in mag}]
    blocks.append(_table(["Bolag", "Kurs", "Förändring"], [[_label(ctx["universe"], t), fnum(l), fpct(c)]
                                                           for t, l, c in mag], "Mag7, sorterade efter rörelse",
                         "Kursdata för Mag7 saknas."))
    if missing and mag:
        blocks.append(_text("Kursdata saknas i databasen för: " + ", ".join(missing) + "."))

    # marknadsbredd
    stocks = ctx["universe"].stocks()
    assets = ana.get("tillgangar", {})
    chg_by: dict[str, float] = {}
    for t in stocks:
        _, chg, _ = _change(store, t, n, macro)
        if _ok(chg):
            chg_by[t] = chg
    pts = []
    if chg_by:
        up = np.mean([v > 0 for v in chg_by.values()])
        pts.append(f"Andel stigande aktier: {fpct(up, 0, sign=False)} av {len(chg_by)}.")
    sma = [assets[t]["avstand_sma200"] for t in stocks if t in assets and _ok(assets[t].get("avstand_sma200"))]
    if sma:
        pts.append(f"Andel över SMA200: {fpct(np.mean([v > 0 for v in sma]), 0, sign=False)} av {len(sma)}.")
    blocks.append(_list(pts, "Marknadsbredd", "Bredd kan inte beräknas – aktiekurser saknas."))
    sec: dict[str, list[float]] = {}
    for t, v in chg_by.items():
        sec.setdefault(ctx["universe"].sector(t) or "Okänd sektor", []).append(v)
    srows = sorted(([s, len(v), fpct(float(np.median(v)))] for s, v in sec.items()),
                   key=lambda r: -float(np.median(sec[r[0]])))
    blocks.append(_table(["GICS-sektor", "Antal", "Median"], srows, "Median per sektor", "Sektordata saknas."))

    # drivkrafter: HIGH-nyheter + schemalagda händelser
    since = ctx["start"].strftime("%Y-%m-%dT%H:%M:%S")
    news = store.get_news(limit=400, impact="high", since=since)
    if not news.empty:
        news = news.copy()
        news["ts"] = pd.to_datetime(news["published"], utc=True, errors="coerce")
        news = news[news["ts"] <= ctx["now"]].dropna(subset=["ts"])
    ev = store.get_events()
    ev_p = ev[(ev["ts"] >= ctx["start"].normalize()) & (ev["ts"] <= ctx["now"])] if not ev.empty else ev
    dpts = []
    for k, ts in zip(ev_p.get("kind", []), ev_p.get("ts", [])):
        if k in SCHEDULED or k.startswith("RAPPORT "):
            line = f"{_event_name(k)} publicerades {_when(ts, k.startswith('RAPPORT '))} (schemalagd händelse)."
            dpts.append(line)
            drivers.append(line)
    if not news.empty:
        for r in news.head(12).itertuples():
            who = "Marknaden" if r.ticker == "MARKNAD" else r.ticker
            line = f"{who}: {r.title} ({_when(r.ts)}, {r.kategori or 'HIGH'})"
            dpts.append(line)
            if len(drivers) < 6:
                drivers.append(line)
    blocks.append(_list(dpts, "Drivkrafter: HIGH-nyheter och makrohändelser",
                        "Inga HIGH-nyheter eller schemalagda makrohändelser i databasen för perioden."))

    # tidsmatchning NQ/ES
    tm = []
    for t in ("NQ=F", "ES=F"):
        bars = store.get_bars(t, "5m", since=ctx["start"].strftime("%Y-%m-%dT%H:%M:%SZ"))
        if bars.empty or len(bars) < 3:
            tm.append(f"{t}: 5-minutersdata saknas för perioden.")
            continue
        b15 = bars.resample("15min").agg({"open": "first", "close": "last"}).dropna()
        b15["chg"] = b15["close"] / b15["open"] - 1
        top = b15.reindex(b15["chg"].abs().sort_values(ascending=False).index).head(3)
        for ts, r in top.iterrows():
            mid = ts + pd.Timedelta(minutes=7, seconds=30)
            win = pd.Timedelta(minutes=30)
            hits = []
            for k, ets in zip(ev.get("kind", []), ev.get("ts", [])):
                if k in SCHEDULED and abs(ets - mid) <= win:
                    hits.append(f"kom i samband med {_event_name(k)} kl {_local(ets):%H:%M}")
            if not news.empty:
                near = news[(news["ts"] - mid).abs() <= win]
                hits += [f"sammanföll med nyheten \"{x}\"" for x in near["title"].head(2)]
            what = "; ".join(hits) if hits else "ingen HIGH-nyhet eller schemalagd händelse inom ±30 min i databasen"
            tm.append(f"{t} {_when(ts)}–{_local(ts + pd.Timedelta(minutes=15)):%H:%M}: {fpct(r['chg'], 2)} – {what}.")
    blocks.append(_list(tm, "Största 15-minutersrörelserna i NQ och ES"))

    # volymlarm och insynsaffärer
    vl = []
    for m in ctx["bus"].recent("volume.alert", since=ctx["start"].isoformat(timespec="seconds"), limit=50):
        for x in m.payload.get("larm", []):
            vl.append(f"{x.get('namn') or x['ticker']} ({x['ticker']}): {x.get('typ', 'volymlarm')}, "
                      f"{fnum(x.get('ganger_normalt'), 1)}× normal volym, kurs {fpct(x.get('kursforandring'))}.")
    blocks.append(_list(vl[:10], "Volymlarm", "Inga volymlarm under perioden."))
    ins = store.get_insider(since=(ctx["start"] - pd.Timedelta(days=3)).strftime("%Y-%m-%d"))
    il = []
    if not ins.empty:
        ins = ins.sort_values("varde", ascending=False, key=lambda s: s.abs().fillna(0))
        for r in ins.head(6).itertuples():
            il.append(f"{r.ticker}: {r.person or 'okänd'} ({r.roll or 'roll okänd'}) {r.typ or ''} för "
                      f"{fnum(r.varde, 0)} {r.valuta or ''}, {r.datum}.".replace("  ", " "))
    blocks.append(_list(il, "Större insynsaffärer", "Inga insynsaffärer registrerade under perioden."))
    if not drivers:
        drivers = ["Inga HIGH-nyheter eller schemalagda makrohändelser registrerades under perioden."]
    return {"id": "rorde", "rubrik": "Vad rörde marknaden", "block": blocks}, drivers


# ------------------------------------------------------------ b) Vad kan vi förvänta oss framåt
def _nearest(levels: list[dict], price: float) -> tuple[dict | None, dict | None]:
    above = sorted((l for l in levels if l["pris"] > price), key=lambda l: l["pris"])
    below = sorted((l for l in levels if l["pris"] < price), key=lambda l: -l["pris"])
    return (above[0] if above else None), (below[0] if below else None)


def _section_ahead(ctx) -> tuple[dict, list[str]]:
    store, now, cfg = ctx["store"], ctx["now"], ctx["cfg"]
    blocks, ahead = [], []

    ev = store.get_events()
    nxt = ev[(ev["ts"] >= now) & (ev["ts"] <= now + pd.Timedelta(days=7))] if not ev.empty else ev
    pts = [f"{_when(ts, k.startswith('RAPPORT '))}: {_event_name(k)}" for k, ts in zip(nxt.get("kind", []), nxt.get("ts", []))
           if k in SCHEDULED or k.startswith("RAPPORT ")]
    op = opex_dates(str((now - pd.Timedelta(days=40)).date()), months_ahead=2)
    for d in op.itertuples(index=False):
        day = pd.Timestamp(d[0]).tz_localize(TZ) if pd.Timestamp(d[0]).tzinfo is None else pd.Timestamp(d[0])
        if now.tz_convert(TZ).normalize() <= day <= now.tz_convert(TZ) + pd.Timedelta(days=7):
            pts.append(f"{_when(day, True)}: {'Kvartals-OPEX' if d[1] else 'OPEX'} (optioner löper ut)")
    ahead += [f"Kalender: {p}" for p in pts[:2]]
    blocks.append(_list(pts, "Händelser kommande 7 dagar",
                        "Inga kända CPI/NFP/FOMC-, OPEX- eller Mag7-rapportdatum de kommande 7 dagarna i databasen."))

    # nivåer + scenarier
    rows, scen = [], []
    for t, short in (("NQ=F", "NQ"), ("ES=F", "ES")):
        lv = ctx["levels"].get(t) or {}
        price = lv.get("senaste")
        if price is None:
            last, _, _ = _change(store, t, 1, {})
            price = last
        g = gamma_levels(store, cfg, t, price)
        for l in sorted(lv.get("nivaer", []), key=lambda l: -l["pris"]):
            rows.append([short, l["namn"], fnum(l["pris"]), "ovanför" if l["pris"] > (price or 0) else "under",
                         "Orörd likviditet"])
        for k, lbl in (("call_wall", "Call wall"), ("gamma_flip", "Gamma flip"), ("put_wall", "Put wall")):
            if g.get(k):
                rows.append([short, lbl, fnum(g[k]), "ovanför" if g[k] > (price or 0) else "under",
                             f"Gamma via {g['proxy']} (omskalad)"])
        if not _ok(price):
            scen.append(f"{short}: kursdata saknas – inga scenarier kan byggas.")
            continue
        up, dn = _nearest(lv.get("nivaer", []), price)
        cw, pw = g.get("call_wall"), g.get("put_wall")
        if up:
            nxt_up = [l for l in lv["nivaer"] if l["pris"] > up["pris"]]
            tgt = (f"nästa orörda nivå ovanför är {fnum(min(nxt_up, key=lambda l: l['pris'])['pris'])}" if nxt_up
                   else f"call wall ligger vid {fnum(cw)}" if cw and cw > up["pris"] else "ingen ytterligare nivå ovanför i data")
            scen.append(f"Om {short} stänger med hela kroppen över {fnum(up['pris'])} ({up['namn']}) → nivån är bruten "
                        f"uppåt (inget svep enligt strategi 1); {tgt}. Går kursen över nivån med bara veken och kroppen "
                        f"stänger under → svep av likviditet ovanför, som strategi 1 kräver SMT och IFVG för att agera på.")
        if dn:
            nxt_dn = [l for l in lv["nivaer"] if l["pris"] < dn["pris"]]
            tgt = (f"nästa orörda nivå nedanför är {fnum(max(nxt_dn, key=lambda l: l['pris'])['pris'])}" if nxt_dn
                   else f"put wall ligger vid {fnum(pw)}" if pw and pw < dn["pris"] else "ingen ytterligare nivå nedanför i data")
            scen.append(f"Om {short} stänger med hela kroppen under {fnum(dn['pris'])} ({dn['namn']}) → nivån är bruten "
                        f"nedåt (inget svep enligt strategi 1); {tgt}. Går kursen under nivån med bara veken och kroppen "
                        f"stänger över → svep av likviditet nedanför, som strategi 1 kräver SMT och IFVG för att agera på.")
        if up and dn:
            scen.append(f"Om {short} stannar mellan {fnum(dn['pris'])} och {fnum(up['pris'])} → ingen av de närmaste "
                        f"nivåerna nås och strategi 1 har inget nytt svep att agera på.")
        elif not up and not dn:
            scen.append(f"{short}: inga orörda likviditetsnivåer i data just nu (senaste {fnum(price)}).")
        if g.get("gamma_flip"):
            side = "över" if price > g["gamma_flip"] else "under"
            scen.append(f"{short} handlas {side} gamma flip ({fnum(g['gamma_flip'])}); gammaregim enligt "
                        f"{g['proxy']}: {g.get('regim') or 'okänd'}.")
    blocks.append(_table(["Instrument", "Nivå", "Pris", "Läge", "Källa"], rows, "Nivåer för NQ och ES",
                         "Inga nivåer – 5-minutersdata eller optionsdata saknas."))
    blocks.append(_list(scen[:6], "Villkorade scenarier (inga prognoser)"))
    ahead += [x.split(". Går kursen")[0] + "." if ". Går kursen" in x else x for x in scen if x.startswith("Om ")][:2]

    # riskregim
    reg = ctx["risk"].get("makroregim", {}) or {}
    rp = list(reg.get("flaggor", []))
    vix, _, vday = _change(store, "^VIX", 1, {})
    if _ok(vix):
        rp.append(f"VIX: {fnum(vix, 1)} ({vday}).")
    spread = ctx["ana"].get("makro", {}).get("usa_10y_2y")
    if _ok(spread):
        rp.append(f"Räntekurvan USA 10 år − 2 år: {fchg(spread, ' %-enheter')} "
                  f"({'inverterad' if spread < 0 else 'positiv lutning'}).")
    if ctx["risk"].get("total_risk"):
        rp.insert(0, f"Riskmanagerns samlade risknivå: {ctx['risk']['total_risk']} "
                     f"(antal risk-off-flaggor: {reg.get('risk_off', 0)}).")
    blocks.append(_list(rp, "Riskregim", "Riskmanagerns granskning och VIX saknas i databasen."))
    if rp:
        ahead.append(rp[0])

    fc = ctx["ana"].get("makro", {}).get("prognoser", {}) or {}
    fp = []
    for label, rows_ in fc.items():
        if rows_:
            f0, fl = rows_[0], rows_[-1]
            fp.append(f"{label}: {fnum(f0.get('prognos'), 2)} ({f0.get('manad')}) → {fnum(fl.get('prognos'), 2)} "
                      f"({fl.get('manad')}), 80 %-intervall {fnum(fl.get('lag_80'), 2)}–{fnum(fl.get('hog_80'), 2)}.")
    blocks.append(_list(fp, "Agent 03:s makroprognoser (statistisk modell, Holt)",
                        "Inga makroprognoser – makroserier saknas."))
    return {"id": "framat", "rubrik": "Vad kan vi förvänta oss framåt", "block": blocks}, ahead


# ------------------------------------------------------------ c) Så agerar vi
def _section_act(ctx) -> tuple[dict, list[str]]:
    cfg, store = ctx["cfg"], ctx["store"]
    blocks, actions = [], []
    approved, watch = [], []
    p3 = cfg.get_path("strategies.s3_fundamental", {})
    ev = store.get_events()
    for s in ctx["signals"]:
        r = s["_risk"]
        final = r.get("slutligt_forslag")
        name = _label(ctx["universe"], s["ticker"]) + (f", {s['tidsram']}" if s.get("tidsram") else "")
        strat = s.get("strategi", "")
        if r.get("beslut") == "GODKÄND" and final in ("KÖP", "SÄLJ") and s.get("status") == "NY SIGNAL":
            entry, stop, mal = s.get("entry"), s.get("stop"), s.get("mal")
            if strat == "s3_fundamental" and _ok(entry):
                d = 1 if final == "KÖP" else -1
                stop = stop or entry * (1 - d * p3.get("journal_stop_pct", 0.15))
                mal = mal or entry * (1 + d * p3.get("journal_target_pct", 0.30))
            rpt = cfg.get_path(f"strategies.{strat}.risk_per_trade")
            size = r.get("max_positionsstorlek")
            horizon = HORIZON.get(strat, "enligt strategins regler")
            days = 1 if strat == "s1_intraday" else 21 if strat == "s2_swing" else 7
            upcoming = ev[(ev["ts"] >= ctx["now"]) & (ev["ts"] <= ctx["now"] + pd.Timedelta(days=days))] if not ev.empty else ev
            mon = [f"{_event_name(k)} {_when(t, k.startswith('RAPPORT '))}" for k, t in
                   zip(upcoming.get("kind", []), upcoming.get("ts", []))
                   if k in SCHEDULED or k == f"RAPPORT {s['ticker']}"][:3]
            obj = [o["text"] for o in r.get("invandningar", [])]
            pts = [f"Åtgärd: {final} enligt {STRAT_NAME.get(strat, strat)}.",
                   f"Entry {fnum(entry)} · stopp {fnum(stop)} · mål {fnum(mal)}.",
                   f"Positionsstorlek: högst {fpct(size, 1, sign=False)} av portföljen enligt riskmanagern"
                   + (f" (risk per affär {fpct(rpt, 1, sign=False)})." if _ok(rpt) else "."),
                   f"Idén är ogiltig om kursen når stoppet {fnum(stop)}"
                   + (" eller efter tidsgränsen i facit-journalen "
                      f"({p3.get('journal_max_days', 60)} dagar)." if strat == "s3_fundamental" else "."),
                   f"Tidshorisont: {horizon}.",
                   "Bevaka: " + ("; ".join(mon) if mon else "inga schemalagda händelser inom horisonten i databasen") + ".",
                   "Riskmanagerns invändningar: " + ("; ".join(obj) if obj else "inga") + "."]
            approved.append(_list(pts, name))
            actions.append(f"{final} {s['ticker']}{' ' + s['tidsram'] if s.get('tidsram') else ''}: entry {fnum(entry)}, "
                           f"stopp {fnum(stop)}, mål {fnum(mal)}")
        elif s.get("status") == "BEVAKA":
            trig = [re.sub(r"\d+\.\d+|\d{4,}", _exact, x.split(": ", 1)[1])
                    for x in s.get("skal", []) if x.startswith("Väntar på trigger")]
            if strat == "s3_fundamental":
                miss = []
                if not (s.get("steg2_smart_money") or {}).get("uppfyllt"):
                    miss.append("steg 2 (smart money) uppfyllt")
                if not (s.get("steg3_nyheter") or {}).get("uppfyllt"):
                    miss.append("steg 3 (nyheter/värdefälla) uppfyllt")
                trig = ["att " + " och ".join(miss)] if miss else trig
            watch.append(f"{name}: {STRAT_NAME.get(strat, strat)} – trigger: "
                         + (trig[0] if trig else "enligt strategins regler (ingen exakt trigger angiven)") + ".")
    if approved:
        blocks += approved
    else:
        blocks.append(_text("Inga godkända KÖP- eller SÄLJ-signaler från riskmanagern just nu. Ingen ny position "
                            "enligt systemet.", "Godkända signaler"))
    blocks.append(_list(watch[:12], "BEVAKA – väntar på trigger", "Inga setups i bevakningsläge."))
    if watch:
        actions.append(f"Bevaka {len(watch)} setup(s) – se rapporten")

    j = store.journal("ÖPPEN")
    jp = []
    for r in j.itertuples():
        extra = (f"; tidsgräns {p3.get('journal_max_days', 60)} dagar från {str(r.opened)[:10]}"
                 if r.strategy == "s3_fundamental" else "")
        jp.append(f"{r.ticker} ({STRAT_NAME.get(r.strategy, r.strategy)}, {r.direction}): Behåll enligt plan – "
                  f"entry {fnum(r.entry)}, stopp {fnum(r.stop)}, mål {fnum(r.target)}. Bedömningen ändras om stoppet "
                  f"eller målet nås{extra}.")
    blocks.append(_list(jp, "Öppna poster i facit-journalen", "Inga öppna poster i facit-journalen."))
    if jp:
        actions.append(f"Behåll {len(jp)} öppen(na) post(er) enligt plan")
    if not actions:
        actions = ["Ingen ny åtgärd – inga godkända signaler eller öppna poster."]
    return {"id": "agera", "rubrik": "Så agerar vi", "block": blocks}, actions


# ------------------------------------------------------------ d) Mest aktuella
def _section_relevant(ctx) -> dict:
    rel = ctx["store"].kv_get("aktualitet") or ctx["ana"].get("aktualitet") or {}
    rows = [[r["ticker"] if (r.get("namn") or r["ticker"]) == r["ticker"] else f"{r['namn']} ({r['ticker']})", str(int(round(r.get("poang", 0)))),
             ", ".join(r.get("skal", [])) or "–"] for r in rel.get("rankning", [])[:10] if r.get("poang", 0) > 0]
    return {"id": "aktuella", "rubrik": "Mest aktuella",
            "block": [_table(["Ticker", "Poäng (0–100)", "Skäl"], rows, "Topp 10 efter aktualitetspoäng",
                             "Aktualitetsrankningen saknas i senaste analysen.")]}


# ------------------------------------------------------------ text för notiser
def notify_lines(analysis: dict, url: str | None, limit: int = 3500) -> list[str]:
    n = analysis.get("notis", {})
    lines = ["Vad rörde marknaden:"] + [f"• {x}" for x in n.get("drivkrafter", [])[:3]]
    lines += ["", "Framåt:"] + [f"• {x}" for x in n.get("framat", [])[:3]]
    lines += ["", "Så agerar vi:"] + [f"• {x}" for x in n.get("atgarder", [])[:6]]
    tail = ([f"Rapport: {url}"] if url else []) + [DISCLAIMER]
    out, size = [], sum(len(x) + 1 for x in tail) + 2
    for ln in lines:
        ln = ln if len(ln) <= 300 else ln[:297] + "…"
        if size + len(ln) + 1 > limit:
            break
        out.append(ln)
        size += len(ln) + 1
    return out + [""] + tail


# ------------------------------------------------------------ HTML
REPORT_CSS = """
:root{--bg:#0b0f14;--panel:#121821;--line:#223041;--txt:#e6edf3;--mut:#8b9bb0;--acc:#4ea1ff;--up:#2ecc71;--dn:#ff5c5c}
@media (prefers-color-scheme: light){:root{--bg:#f5f7fa;--panel:#fff;--line:#dde3ea;--txt:#16202b;--mut:#5b6b7e;--acc:#1f6fd1;--up:#138a4b;--dn:#c62828}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--txt);font:15px/1.5 system-ui,-apple-system,Segoe UI,Roboto,sans-serif}
.wrap{max-width:980px;margin:0 auto;padding:16px}h1{font-size:22px;margin:4px 0}h2{font-size:18px;margin:0 0 8px;color:var(--acc)}
h3{font-size:14px;margin:12px 0 6px;color:var(--mut);text-transform:uppercase;letter-spacing:.04em}
.meta{color:var(--mut);font-size:13px}.ma-card{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:14px 16px;margin:14px 0}
ul{margin:4px 0;padding-left:20px}li{margin:3px 0}.saknas{color:var(--mut);font-style:italic}
.tw{overflow-x:auto}table{border-collapse:collapse;width:100%;font-size:14px}th,td{padding:6px 8px;border-bottom:1px solid var(--line);text-align:left;white-space:nowrap}
th{color:var(--mut);font-weight:600}td.up{color:var(--up)}td.dn{color:var(--dn)}
.disc{margin:18px 0;padding:10px 14px;border-left:3px solid var(--acc);color:var(--mut);font-size:13px}
.kort{background:linear-gradient(0deg,var(--panel),var(--panel));border-left:4px solid var(--acc);padding:4px 0 4px 4px}
.kort ul{padding-left:18px}.kort li{font-size:15.5px;margin:6px 0;line-height:1.45}
.lankar a{display:inline-block;margin:4px 8px 4px 0;padding:7px 12px;border:1px solid var(--acc);border-radius:8px;
color:var(--acc);text-decoration:none;font-weight:600}
td.up,td.dn{font-weight:600}tr:nth-child(even) td{background:rgba(127,127,127,.05)}
th:first-child,td:first-child{position:sticky;left:0;background:var(--panel)}
@media (max-width:640px){body{font-size:14.5px}.wrap{padding:8px}h1{font-size:19px}h2{font-size:16.5px}
.ma-card{padding:10px 11px;margin:10px 0;border-radius:10px}table{font-size:13px}th,td{padding:5px 6px}}
"""


def _cell(v) -> str:
    s = html.escape(str(v))
    up = s.startswith(("+", "▲", "✓", "sidled ✓"))
    dn = s.startswith((MINUS, "▼", "✗", "rörde sig ✗"))
    cls = ' class="up"' if up else ' class="dn"' if dn else ""
    return f"<td{cls}>{s}</td>"


def special_block(b: dict) -> str | None:
    """Block som är gemensamma för alla rapporter: "kort" (sammanfattning överst), "lankar" (läs mer)."""
    if b["typ"] == "kort":
        return '<div class="kort"><ul>' + "".join(f"<li>{html.escape(p)}</li>" for p in b["punkter"]) + "</ul></div>"
    if b["typ"] == "lankar":
        return (f"<p>{html.escape(b.get('text', ''))}</p><div class=\"lankar\">"
                + "".join(f'<a href="{html.escape(u)}">{html.escape(t)}</a>' for t, u in b["lankar"]) + "</div>")
    return None


def blocks_html(analysis: dict) -> str:
    out = []
    for sec in analysis.get("avsnitt", []):
        out.append(f'<div class="ma-card" id="{html.escape(sec.get("id", ""))}"><h2>{html.escape(sec["rubrik"])}</h2>')
        for b in sec.get("block", []):
            sp = special_block(b)
            if sp is not None:
                out.append(sp)
                continue
            if b.get("rubrik"):
                out.append(f"<h3>{html.escape(b['rubrik'])}</h3>")
            if b.get("saknas"):
                out.append(f'<p class="saknas">{html.escape(b["saknas"])}</p>')
            elif b["typ"] == "text":
                out.append(f"<p>{html.escape(b['text'])}</p>")
            elif b["typ"] == "lista":
                out.append("<ul>" + "".join(f"<li>{html.escape(p)}</li>" for p in b["punkter"]) + "</ul>")
            elif b["typ"] == "tabell":
                out.append('<div class="tw"><table><tr>' + "".join(f"<th>{html.escape(k)}</th>" for k in b["kolumner"])
                           + "</tr>" + "".join("<tr>" + "".join(_cell(c) for c in r) + "</tr>" for r in b["rader"])
                           + "</table></div>")
        out.append("</div>")
    return "\n".join(out)


def render_report_html(analysis: dict) -> str:
    t = html.escape(analysis["titel"])
    return (f'<!DOCTYPE html><html lang="sv"><head><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width,initial-scale=1"><title>{t}</title>'
            f"<style>{REPORT_CSS}</style></head><body><div class=\"wrap\"><h1>{t}</h1>"
            f'<div class="meta">Period: {html.escape(analysis["period_text"])}<br>Skapad '
            f'{_local(analysis["skapad"]):%Y-%m-%d %H:%M} (svensk tid)</div>'
            f'<div class="disc">{DISCLAIMER}. Scenarierna är villkorade och bygger bara på data i databasen.</div>'
            f"{blocks_html(analysis)}<div class=\"disc\">{DISCLAIMER}</div></div></body></html>")


INTRO_CSS = (".ma-card{border:1px solid #e3e6ec;border-radius:10px;padding:10px 14px;margin:14px 0}"
             ".ma-card h3{font-size:13px;color:#6b7280;text-transform:uppercase;margin:10px 0 4px}"
             ".saknas{color:#6b7280;font-style:italic}td.up{color:#1c7a45}td.dn{color:#b42d2d}.tw{overflow-x:auto}")


def intro_html(analysis: dict) -> str:
    """Analysen som inledning i en annan rapport (veckorapporten)."""
    return (f"<style>{INTRO_CSS}</style><p class=\"muted\">{html.escape(analysis['titel'])} – "
            f"{html.escape(analysis['period_text'])}</p>{blocks_html(analysis)}"
            f"<p class=\"warn\">{DISCLAIMER}</p>")


def utc_now() -> datetime:
    return datetime.now(timezone.utc)
