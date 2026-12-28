"""Två rapportversioner som bygger på analysunderlaget i del A.

1. "Omfattande analys"  → reports/analys_<dag|vecka>_ÅÅÅÅ-MM-DD.html
   Marknaden i stort → Price action och nivåer → Strategierna → Säsongsmönster → Reaktioner på
   makrohändelser och rapporter → Historiska rörelser och analogier → Makroekonomi → Jämförelser och
   korrelationer → Institutionella outlooks → Så agerar vi → Mest aktuella. Diagram inbäddade (base64).
2. "Sammanfattning – vad kan vi förvänta oss" → reports/sammanfattning_ÅÅÅÅ-MM-DD.html
   Bara tre avsnitt: kommande vecka, månad och kvartal.

Regler för texten: svenska, varje tal kommer ur databasen via funktionerna i del A, historik redovisas
alltid som historik med n och period, för litet underlag (n < 8) skrivs ut, inga påhittade sannolikheter.
Strukturen är densamma som i market_story ({titel, skapad, period, period_text, avsnitt, disclaimer})
med ett extra blockslag {"typ": "bild", "data": "data:image/png;base64,…"} i den omfattande analysen.
"""
from __future__ import annotations

import base64
import html
import logging
import tempfile
from pathlib import Path

import numpy as np
import pandas as pd

from analysis import charts
from analysis.event_study import EVENT_INSTRUMENTS, MACRO_EVENTS, earnings_study, event_reaction
from analysis.expected_range import LABEL as RANGE_LABEL
from analysis.expected_range import expected_ranges
from analysis.history_stats import history_stats
from analysis.market_data import focus_list, is_rate, returns, series_of
from analysis.market_story import (special_block, DISCLAIMER, EVENT_NAMES, MAG7, MINUS, REPORT_CSS, _cell, _list, _local, _ok,
                                   _section_act, _section_ahead, _section_moved, _section_relevant, _signals,
                                   _table, _text, _when, build_market_analysis, fnum, fpct, s1_levels)
from analysis.price_action import _ohlc, _period_hl, position, price_action, strategy_view
from analysis.seasonality import HORIZON_DAYS, MIN_N, seasonal_outlook, seasonality
from data_sources.events import opex_dates

log = logging.getLogger(__name__)
HORIZONS = ("vecka", "manad", "kvartal")
HORIZON_TITLE = {"vecka": "Kommande vecka", "manad": "Kommande månad", "kvartal": "Kommande kvartal"}
HORIZON_LVL = {"vecka": ("W-FRI", "föregående veckas"), "manad": ("ME", "föregående månads"),
               "kvartal": ("QE", "föregående kvartals")}
STRAT = {"s1_intraday": "Strategi 1", "s2_swing": "Strategi 2", "s3_fundamental": "Strategi 3",
         "s4_regim": "Strategi 4 (agent 05)", "s5_aggressiv": "Strategi 5 (aggressiv)", "s7_entry": "Strategi 7 (passiv/aggressiv entry)",
         "s6_statistisk": "Strategi 6 (statistisk)"}
SHORT = {"NQ=F": "NQ", "ES=F": "ES", "GC=F": "Guld", "CL=F": "Olja", "BTC-USD": "Bitcoin", "^OMX": "OMXS30",
         "DX-Y.NYB": "DXY", "DGS10": "USA 10 år"}
COMPARISONS = [("Mag7 mot NQ", ["NQ=F", *MAG7]), ("NQ mot ES", ["NQ=F", "ES=F"]),
               ("Guld mot dollarn", ["GC=F", "DX-Y.NYB"]), ("Bitcoin mot NQ", ["BTC-USD", "NQ=F"])]
KEY_PAIRS = [("NQ=F", "ES=F"), ("NQ=F", "GC=F"), ("GC=F", "DX-Y.NYB"), ("BTC-USD", "NQ=F"),
             ("NQ=F", "DGS10"), ("ES=F", "DX-Y.NYB"), ("CL=F", "DX-Y.NYB"), ("^OMX", "ES=F")]
FUTURE_KINDS = ("CPI", "NFP", "FOMC")


# ------------------------------------------------------------ formatering
def name(sym: str) -> str:
    return SHORT.get(sym, sym)


def fmove(x, rate: bool, dec: int = 1) -> str:
    """Förändring: procent för priser, procentenheter för räntor."""
    if not _ok(x):
        return "saknas"
    if rate:
        v = float(x)
        s = f"{abs(v):.2f}".replace(".", ",")
        return ("+" if v > 0 else MINUS if v < 0 else "") + s + " pe"
    return fpct(x, dec)


def flevel(x, rate: bool) -> str:
    return (fnum(x, 2) + " %") if rate and _ok(x) else fnum(x)


def fshare(x) -> str:
    return fpct(x, 0, sign=False) if _ok(x) else "saknas"


def fn_period(n, period) -> str:
    return f"n {n}, {period}" if n else "n 0"


def _clean(d):
    """Tar bort interna Series (t.ex. _varden) så att resultatet går att spara som JSON."""
    if isinstance(d, dict):
        return {k: _clean(v) for k, v in d.items() if not k.startswith("_")}
    if isinstance(d, list):
        return [_clean(v) for v in d]
    if isinstance(d, (np.floating, float)):
        return float(d) if np.isfinite(d) else None
    return d


def _safe(fn, *a, default=None, **k):
    try:
        return fn(*a, **k)
    except Exception as e:  # noqa: BLE001 – ett instrument som fallerar ska inte stoppa rapporten
        log.warning("%s misslyckades för %s: %s", getattr(fn, "__name__", fn), a[1:2], e)
        return default


# ------------------------------------------------------------ institutionella outlooks (del C)
def consensus(store, sym: str, horisont: str, now=None) -> dict | None:
    """Viktad konsensus från importerade outlooks, eller None om modulen/underlaget saknas."""
    try:
        from analysis.outlooks import consensus_for
    except ImportError:
        return None
    return _safe(consensus_for, store, sym, horisont, now=now)


def consensus_text(c: dict | None) -> str:
    if not c or not c.get("n_institutioner"):
        return "ingen"
    parts = [c.get("riktning_text") or c.get("riktning") or ""]
    if _ok(c.get("kursmal")):
        parts.append(f"mål {fnum(c['kursmal'])}")
    parts.append(f"{c['n_institutioner']} inst.")
    return " · ".join(p for p in parts if p)


# ------------------------------------------------------------ gemensamt underlag (beräknas en gång)
def gather(store, cfg, now: pd.Timestamp | None = None) -> dict:
    """Allt analysunderlag per fokusinstrument från funktionerna i del A."""
    now = pd.Timestamp(now or pd.Timestamp.now(tz="UTC"))
    now = now.tz_localize("UTC") if now.tzinfo is None else now.tz_convert("UTC")
    lookback = int(cfg.get_path("reports.range_lookback_days", 60) or 60)
    out = {"now": now, "fokus": [], "data": {}}
    for sym in focus_list(cfg):
        s = series_of(store, sym)
        rate = is_rate(sym)
        d = {"ticker": sym, "namn": name(sym), "ranta": rate, "dagar": int(len(s))}
        if len(s) < 30:
            d["saknas"] = True
            out["fokus"].append(sym)
            out["data"][sym] = d
            continue
        d["intervall"] = _safe(expected_ranges, store, sym, lookback, default={})
        d["sasong"] = {h: _safe(seasonal_outlook, store, sym, h, today=now, default=None) for h in HORIZONS}
        d["sasong_tabell"] = _safe(seasonality, store, sym, default={})
        d["historik"] = _safe(history_stats, store, sym, default={})
        d["pa"] = _safe(price_action, store, sym, default={})
        ohlc = _safe(_ohlc, store, sym, default=pd.DataFrame())
        d["kvartal_hl"] = _period_hl(ohlc, "QE") if ohlc is not None and len(ohlc) > 70 else None
        out["fokus"].append(sym)
        out["data"][sym] = d
    out["lage"] = market_bias(store, cfg, out["fokus"])
    return out


MONTHS_SV = ["jan", "feb", "mars", "april", "maj", "juni", "juli", "aug", "sep", "okt", "nov", "dec"]


def _month_sv(d) -> str:
    t = pd.Timestamp(d)
    return f"{MONTHS_SV[t.month - 1]} {t.year}"


def data_asof(store, now: pd.Timestamp) -> str:
    """En rad om hur färsk datan är: kurser, intradag, nyheter och makro (med tid och ålder)."""
    from core import freshness
    loc = lambda t: _local(pd.Timestamp(t))
    age = lambda t: freshness.age_text((now - (pd.Timestamp(t).tz_localize("UTC") if pd.Timestamp(t).tzinfo is None
                                                else pd.Timestamp(t))).total_seconds() / 60)
    parts = []
    with store.conn() as c:
        d = c.execute("SELECT MAX(date) FROM prices WHERE ticker IN ('NQ=F','ES=F','^OMX')").fetchone()[0]
        b = c.execute("SELECT MAX(ts) FROM bars WHERE ticker IN ('NQ=F','ES=F') AND interval='5m'").fetchone()[0]
        n = c.execute("SELECT MAX(published) FROM news").fetchone()[0]
        cpi = c.execute("SELECT MAX(date) FROM series WHERE series_id='CPIAUCSL'").fetchone()[0]
        kpif = c.execute("SELECT MAX(date) FROM series WHERE series_id='SE_KPIF'").fetchone()[0]
    if d:
        parts.append(f"dagskurser t.o.m. {pd.Timestamp(d):%-d/%-m}")
    if b:
        open_now = freshness.in_trading_hours("NQ=F", now)
        parts.append(f"NQ/ES 5m {loc(b):%-d/%-m %H:%M} ({age(b)} sedan{', marknaden öppen' if open_now else ', marknaden stängd'})")
    if n:
        parts.append(f"senaste nyhet {loc(n):%-d/%-m %H:%M} ({age(n)} sedan)")
    if cpi:
        parts.append(f"KPI USA {_month_sv(cpi)}")
    if kpif:
        parts.append(f"KPIF {_month_sv(kpif)}")
    return f"Datans aktualitet vid {_local(now):%-d/%-m %H:%M}: " + " · ".join(parts) + "."


def market_bias(store, cfg, symbols: list[str]) -> dict:
    """Köp-/säljläge per horisont för fokusinstrumenten (analysis/bias.py). Tom dict om något fallerar."""
    from analysis.bias import assess_all
    from core.bus import MessageBus
    bus, cache, names = MessageBus(store), {}, {s: name(s) for s in symbols}
    out = {}
    for h in HORIZONS:
        out[h] = _safe(assess_all, store, cfg, bus, symbols, h, names, cache, default=[]) or []
    return out


def _trend_regime(d: dict) -> str:
    pa, hs = d.get("pa") or {}, d.get("historik") or {}
    t = (pa.get("trend") or {})
    tr = "upptrend" if t.get("upptrend") else "nedtrend" if t.get("nedtrend") else \
        ("blandad" if t.get("toppar") else "saknas")
    v = (hs.get("volatilitet") or {})
    vr = v.get("regim")
    return f"{tr} · vol {vr}" if vr else tr


def _short_period(p: str) -> str:
    """'2005–2025' → '05–25' (kompakt i sammanfattningens tabell)."""
    a, _, b = (p or "").partition("–")
    return f"{a.strip()[-2:]}–{b.strip()[-2:]}" if b else p


def _season_cell(so: dict | None, rate: bool, compact: bool = False) -> str:
    if not so or not so.get("n"):
        return "saknas"
    if compact:
        return (f"{fmove(so['median'], rate)} · upp {fshare(so['andel_pos'])} · n\u00a0{so['n']} "
                f"({_short_period(so['period'])})" + (" ⚠" if so.get("for_lite") else ""))
    txt = f"{fmove(so['median'], rate)} median, upp {fshare(so['andel_pos'])} ({fn_period(so['n'], so['period'])})"
    return txt + (" – för litet underlag" if so.get("for_lite") else "")


def _range_cells(r: dict | None, rate: bool) -> tuple[str, str]:
    if not r or not _ok(r.get("lag1")):
        return "saknas", "saknas"
    return (f"{flevel(r['lag1'], rate)}–{flevel(r['hog1'], rate)}",
            f"{flevel(r['lag2'], rate)}–{flevel(r['hog2'], rate)}")


# ------------------------------------------------------------ händelser i en period
def period_end(now: pd.Timestamp, horisont: str) -> pd.Timestamp:
    return now + pd.Timedelta(days=HORIZON_DAYS[horisont])


def scheduled_events(store, focus: list[str], now: pd.Timestamp, end: pd.Timestamp) -> list[dict]:
    """CPI/NFP/FOMC, OPEX och rapporter för fokusbolagen mellan now och end (ur databasen)."""
    ev = store.get_events()
    rows = []
    if not ev.empty:
        ev = ev[(ev["ts"] > now) & (ev["ts"] <= end)]
        for r in ev.itertuples():
            if r.kind in FUTURE_KINDS:
                rows.append({"typ": r.kind, "namn": EVENT_NAMES.get(r.kind, r.kind), "ts": r.ts})
            elif r.kind.startswith("RAPPORT "):
                t = r.kind.split(" ", 1)[1]
                if t in focus:
                    rows.append({"typ": "RAPPORT", "namn": f"Rapport {t}", "ticker": t, "ts": r.ts})
    try:                                           # ForexFactorys viktiga USD-siffror (prognos i namnet)
        from data_sources import forexfactory as ff
        dup = {t for v in ff.SAME_AS.values() for t in v}
        fx = ff.load(store, now, end)
        for r in fx.itertuples():
            if r.impact == "HIGH" and r.title not in dup:
                fc = f" (prognos {r.forecast})" if r.forecast else ""
                rows.append({"typ": "FF", "namn": f"{ff.name_sv(r.title)}{fc}", "ts": r.ts})
    except Exception:  # noqa: BLE001 – kalendern från ForexFactory är ett tillägg
        pass
    op = opex_dates(str((now - pd.Timedelta(days=1)).date()), months_ahead=4)
    for dd in op["datum"]:
        ts = pd.Timestamp(dd).tz_localize("America/New_York") + pd.Timedelta(hours=16)
        if now < ts <= end:
            rows.append({"typ": "OPEX", "namn": "OPEX (optionslösen)", "ts": ts.tz_convert("UTC")})
    return sorted(rows, key=lambda x: x["ts"])


def event_lines(rows: list[dict]) -> list[str]:
    """En rad per typ: 'KPI (USA): 13/1, 10/2'. Rapporter samlas på en rad."""
    order = ["CPI", "NFP", "FOMC", "FF", "OPEX", "RAPPORT"]
    by: dict[str, list] = {}
    for r in rows:
        by.setdefault(r["typ"], []).append(r)
    out = []
    for k in order:
        if k not in by:
            continue
        if k == "RAPPORT":
            out.append("Rapporter: " + ", ".join(f"{r['ticker']} {_local(r['ts']):%-d/%-m}" for r in by[k]))
        elif k == "FF":
            out.append("Övriga viktiga USA-siffror (ForexFactory): "
                       + ", ".join(f"{r['namn']} {_local(r['ts']):%-d/%-m %H:%M}" for r in by[k][:12]))
        else:
            out.append(f"{by[k][0]['namn']}: " + ", ".join(f"{_local(r['ts']):%-d/%-m}" for r in by[k]))
    return out


# ------------------------------------------------------------ SAMMANFATTNING
def build_summary(store, cfg, now: pd.Timestamp | None = None, base: dict | None = None) -> dict:
    """Tre avsnitt: kommande vecka, månad och kvartal. Inga andra historiska detaljer."""
    g = base or gather(store, cfg, now)
    now = g["now"]
    sections = []
    for h in HORIZONS:
        end = period_end(now, h)
        rows = []
        from analysis.bias import short_label
        lage = {r["ticker"]: r for r in (g.get("lage") or {}).get(h, [])}
        for sym in g["fokus"]:
            d = g["data"][sym]
            lg = short_label(lage[sym]) if sym in lage and not lage[sym].get("saknas") else "–"
            if d.get("saknas"):
                rows.append([d["namn"], "saknas", "saknas", "saknas", "saknas", "saknas", lg])
                continue
            r = (d.get("intervall") or {}).get(h)
            r1, r2 = _range_cells(r, d["ranta"])
            rows.append([d["namn"], flevel((r or {}).get("senaste"), d["ranta"]), r1, r2,
                         _season_cell(d["sasong"].get(h), d["ranta"], compact=True),
                         _trend_regime(d), lg])
        so = next((g["data"][s]["sasong"].get(h) for s in g["fokus"] if g["data"][s].get("sasong", {}).get(h)), None)
        span = f"{_local(now):%Y-%m-%d} – {_local(end):%Y-%m-%d}"
        blocks = [
            _text(f"Period: {span}. Intervallen är {RANGE_LABEL.lower()} (senaste "
                  f"{int(cfg.get_path('reports.range_lookback_days', 60) or 60)} handelsdagarna). "
                  f"Säsong = hur samma kalenderperiod ({(so or {}).get('fran', '–')}–{(so or {}).get('till', '–')}) "
                  f"utvecklades tidigare år (median · andel år upp · n år); historik, inte en prognos. "
                  f"⚠ = färre än {MIN_N} år, för litet underlag."),
            _table(["Instrument", "Senaste", "±1σ (≈68 %)", "±2σ (≈95 %)", "Säsong (historik)",
                    "Trend / regim", "Läge"], rows, "Per fokusinstrument"),
            _list(event_lines(scheduled_events(store, g["fokus"], now, end)), "Schemalagda händelser",
                  "Inga schemalagda händelser i databasen för perioden."),
            _list(change_lines(g, h), "Vad skulle ändra bilden", "Underlag för nivåer saknas."),
        ]
        sections.append({"id": h, "rubrik": HORIZON_TITLE[h], "block": blocks})
    if (g.get("lage") or {}).get("vecka"):
        from analysis.bias import section as bias_section
        sec = bias_section(g["lage"]["vecka"], "vecka")
        sec["block"].insert(0, _text(_safe(data_asof, store, now, default="") or "Datans aktualitet okänd."))
        sections.insert(0, sec)
    loc = _local(now)
    return {"titel": f"Sammanfattning – vad kan vi förvänta oss ({loc:%Y-%m-%d})",
            "skapad": now.isoformat(timespec="seconds"), "period": "sammanfattning",
            "period_text": f"Framåt från {loc:%Y-%m-%d %H:%M} (svensk tid): kommande vecka, månad och kvartal.",
            "avsnitt": sections, "disclaimer": DISCLAIMER, "_lage": (g.get("lage") or {}).get("vecka", [])}


CHANGE_SYMS = ["NQ=F", "ES=F", "GC=F", "BTC-USD", "DX-Y.NYB", "DGS10"]


def change_lines(g: dict, h: str) -> list[str]:
    rule, label = HORIZON_LVL[h]
    out = []
    for sym in CHANGE_SYMS:
        d = g["data"].get(sym)
        if not d or d.get("saknas"):
            continue
        pa = d.get("pa") or {}
        lvl = d.get("kvartal_hl") if h == "kvartal" else (pa.get("niva") or {}).get(h)
        if not lvl or not _ok(lvl.get("hog")):
            continue
        rate = d["ranta"]
        lage = position(pa.get("senaste"), lvl) if _ok(pa.get("senaste")) else "saknas"
        out.append(f"{d['namn']}: stängning över {flevel(lvl['hog'], rate)} eller under {flevel(lvl['lag'], rate)} "
                   f"({label} högsta/lägsta; i dag {lage})")
    out.append("Utfallet i de schemalagda händelserna ovan (KPI, jobbrapport, Fed, rapporter).")
    regs = [f"{g['data'][s]['namn']} {g['data'][s]['historik']['volatilitet']['regim']}"
            for s in ("NQ=F", "ES=F") if (g["data"].get(s, {}).get("historik") or {}).get("volatilitet", {}).get("regim")]
    if regs:
        out.append("Ett skifte i volatilitetsregim (i dag: " + ", ".join(regs) + ").")
    return out


def summary_notify_lines(summary: dict, urls: dict, limit: int = 3500) -> list[str]:
    """Nyckelpunkter ur sammanfattningen (±1σ per instrument, händelser) + länkar. Under limit tecken."""
    lines = []
    lage = summary.get("_lage") or []
    if lage:
        from analysis.bias import notify_lines
        lines += ["Köp- eller säljläge (vecka):"] + notify_lines(lage, limit=15) + [""]
    for sec in summary["avsnitt"]:
        if sec["id"] == "lage":
            continue
        tab = next(b for b in sec["block"] if b["typ"] == "tabell")
        ev = next(b for b in sec["block"] if b["typ"] == "lista")
        lines.append(f"{sec['rubrik']} (±1σ):")
        lines.append(" · ".join(f"{r[0]} {r[2]}" for r in tab["rader"] if r[2] != "saknas"))
        if ev.get("punkter"):
            lines += [f"• {x}" for x in ev["punkter"]]
        lines.append("")
    tail = [f"Sammanfattning: {urls['sammanfattning']}" if urls.get("sammanfattning") else "",
            f"Omfattande analys: {urls['analys']}" if urls.get("analys") else "",
            "Intervallen är statistiska (realiserad volatilitet), inte prognoser.", DISCLAIMER]
    tail = [t for t in tail if t]
    out, size = [], sum(len(x) + 1 for x in tail)
    for ln in lines:
        ln = ln if len(ln) <= 600 else ln[:597] + "…"
        if size + len(ln) + 1 > limit:
            break
        out.append(ln)
        size += len(ln) + 1
    return out + tail


# ------------------------------------------------------------ OMFATTANDE ANALYS
def _img(path: str | None, rubrik: str, alt: str) -> dict | None:
    if not path or not Path(path).exists():
        return None
    from analysis.charts import png_data_uri
    return {"typ": "bild", "rubrik": rubrik, "alt": alt, "data": png_data_uri(path)}


def _chart(tmp: Path, key: str, rubrik: str, fn) -> dict | None:
    try:
        return _img(fn(tmp / f"{key}.png"), rubrik, rubrik)
    except Exception as e:  # noqa: BLE001 – ett diagram som fallerar ska inte stoppa rapporten
        log.warning("Diagram %s misslyckades: %s", key, e)
        return None


def _blocks(*bs) -> list[dict]:
    return [b for b in bs if b]


def build_comprehensive(ctx, period: str = "dag", now: pd.Timestamp | None = None, base: dict | None = None) -> dict:
    store, cfg, bus, uni = ctx.store, ctx.config, ctx.bus, ctx.universe
    g = base or gather(store, cfg, now)
    now = g["now"]
    story = build_market_analysis(store, uni, bus, period, now=now)
    since = now - pd.Timedelta(days=1 if period == "dag" else 7)
    sig = _signals(bus)
    ana_msg = bus.latest("analysis.report")
    ana = ana_msg.payload if ana_msg else {}
    sec = {s["id"]: s for s in story["avsnitt"]}
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        from analysis.bias import section as bias_section
        lage = (g.get("lage") or {}).get("vecka")
        avsnitt = [
            *([bias_section(lage, "vecka")] if lage else []),
            *(forecast_sections(store, lage, now) if period == "vecka" else []),
            {"id": "marknaden", "rubrik": "Marknaden i stort",
             "block": sec["rorde"]["block"] + sec["framat"]["block"]},
            _sec_price_action(g, store, cfg, tmp),
            _sec_strategies(g, store, cfg, sig, since),
            _sec_seasonality(g, tmp),
            _sec_events(g, store, now, tmp),
            _sec_history(g, tmp),
            _sec_macro(ana, store, g, now),
            _sec_comparisons(g, store, tmp),
            {**sec["agera"], "id": "agera"},
            {**sec["aktuella"], "id": "aktuella"},
        ]
    lbl = "Omfattande analys – dag" if period == "dag" else "Omfattande analys – vecka"
    return {"titel": f"{lbl} {_local(now):%Y-%m-%d}", "skapad": now.isoformat(timespec="seconds"),
            "period": period, "period_text": story["period_text"], "avsnitt": avsnitt, "disclaimer": DISCLAIMER}


def _sec_price_action(g, store, cfg, tmp) -> dict:
    rows = []
    for sym in g["fokus"]:
        d = g["data"][sym]
        pa = d.get("pa") or {}
        if d.get("saknas") or pa.get("saknas") or not pa:
            rows.append([d["namn"], "saknas", "saknas", "saknas", "saknas", "saknas", "saknas", "saknas", "saknas"])
            continue
        r = d["ranta"]
        nv = pa.get("niva", {})
        rows.append([d["namn"], flevel(pa["senaste"], r), pa["trend"]["struktur"],
                     (fmove(pa["atr14"], True).lstrip("+") if r else
                      fnum(pa["atr14"]) + (f" ({fpct(pa['atr_andel'], 1, False)})" if _ok(pa.get("atr_andel")) else ""))
                     if _ok(pa.get("atr14")) else "saknas",
                     fmove(pa["range_vecka"], True).lstrip("+") if r else fnum(pa["range_vecka"]),
                     fmove(pa.get("gap"), True) if r else fmove(pa.get("gap_andel"), False),
                     nv.get("dag", {}).get("lage", "saknas"), nv.get("vecka", {}).get("lage", "saknas"),
                     nv.get("manad", {}).get("lage", "saknas")])
    lvl_rows = []
    for sym in g["fokus"]:
        pa = g["data"][sym].get("pa") or {}
        r = g["data"][sym]["ranta"]
        for k in ("dag", "vecka", "manad"):
            x = (pa.get("niva") or {}).get(k)
            if x and _ok(x.get("hog")):
                lvl_rows.append([g["data"][sym]["namn"], x["namn"], flevel(x["hog"], r), flevel(x["lag"], r), x["lage"]])
    blocks = [_text("Dagsdata. Trendstruktur = de två senaste svängtopparna och -bottnarna (±3 dagar, senaste ~6 "
                    "månaderna). ATR 14 dagar i pris (andel av kursen). Läge = senaste stängning mot föregående "
                    "avslutade periods högsta/lägsta."),
              _table(["Instrument", "Senaste", "Trendstruktur", "ATR 14", "Range 5 dagar", "Gap i dag",
                      "Mot dag", "Mot vecka", "Mot månad"], rows, "Struktur och läge"),
              _table(["Instrument", "Period", "Högsta", "Lägsta", "Läge"], lvl_rows, "Föregående dag/vecka/månad")]
    for sym in ("NQ=F", "ES=F"):
        try:
            lv = s1_levels(store, cfg, sym)
        except Exception:  # noqa: BLE001
            lv = {}
        nivaer = lv.get("nivaer", [])
        blocks.append(_list([f"{x['namn']}: {fnum(x['pris'])}" for x in nivaer[:10]],
                            f"Orörda likviditetsnivåer {name(sym)} (strategi 1, 5m)",
                            "Inga orörda nivåer – 5m-data saknas eller alla nivåer är tagna."))
        d = _ohlc(store, sym)
        if len(d) > 60:
            blocks.append(_chart(tmp, f"pa_{name(sym)}", f"{name(sym)} – kurs, SMA 50/200, nivåer och volym",
                                 lambda p, d=d, lv=nivaer, s=sym: charts.price_levels_chart(
                                     name(s), d.join(store.get_prices(s)[["volume"]]) if "volume" in store.get_prices(s) else d,
                                     [(x["namn"], float(x["pris"])) for x in lv], p)))
    return {"id": "priceaction", "rubrik": "Price action och nivåer", "block": _blocks(*blocks)}


def _sec_strategies(g, store, cfg, sig, since) -> dict:
    rows, sweeps, trig, facit_rows = [], [], [], []
    for sym in g["fokus"]:
        v = _safe(strategy_view, store, cfg, sig, sym, since, default=None)
        if not v:
            continue
        nm = g["data"][sym]["namn"]
        for s in v["signaler"]:
            bt = (f"{s['bt_affarer']} affärer, träff {fshare(s['bt_traff'])}, snitt {fnum(s['bt_snitt_r'], 2)} R"
                  if s.get("bt_affarer") else "saknas")
            rows.append([nm, STRAT.get(s["strategi"], s["strategi"] or "–"), s.get("tidsram") or "–",
                         s.get("status") or "–", s.get("forslag") or "–", s.get("beslut") or "–", bt])
            if s.get("trigger"):
                trig.append(f"{nm} {STRAT.get(s['strategi'], '')} {s.get('tidsram') or ''}: {s['trigger']}".replace("  ", " "))
        for w in v["svep"]:
            sweeps.append(f"{nm} {_when(w['tid'])}: svep av {w['niva']} → {w['riktning']}"
                          + (f", utfall {fnum(w['r'], 2)} R" if _ok(w.get("r")) else ""))
        for st, f in v["facit"].items():
            facit_rows.append([nm, STRAT.get(st, st), str(f["stangda"]), fshare(f["traffsakerhet"]), fnum(f["snitt_r"], 2)])
    return {"id": "strategier", "rubrik": "Strategierna", "block": [
        _text("Strategireglerna är oförändrade: svep med veke där kroppen inte stänger bortom nivån, SMT-divergens "
              "mot korrelerat par och entry på IFVG. Backtest och facit är historik, inte en prognos."),
        _table(["Instrument", "Strategi", "Tidsram", "Status", "Förslag", "Riskbeslut", "Backtest"], rows,
               "Setups och riskmanagerns beslut", "Inga strategisignaler för fokusinstrumenten i senaste körningen."),
        _list(trig, "BEVAKA – väntande triggers", "Inga väntande triggers."),
        _list(sweeps[-15:], "Svep under perioden (strategi 1)", "Inga svep under perioden."),
        _table(["Instrument", "Strategi", "Stängda", "Träffsäkerhet", "Snitt R"], facit_rows, "Facit (journalen)",
               "Inga stängda affärer i journalen för fokusinstrumenten."),
    ]}


def _sec_seasonality(g, tmp) -> dict:
    now = _local(g["now"])
    cur, nxt = now.month, now.month % 12 + 1
    rows, opex_rows = [], []
    for sym in g["fokus"]:
        d = g["data"][sym]
        st = d.get("sasong_tabell") or {}
        if d.get("saknas") or not st.get("manad"):
            rows.append([d["namn"], "saknas", "saknas", "saknas", "saknas", "saknas"])
            continue
        r = d["ranta"]
        m = {x["nyckel"]: x for x in st["manad"]}

        def mc(x):
            if not x["n"]:
                return "saknas"
            return (f"{fmove(x['median'], r)}, upp {fshare(x['andel_pos'])} (n {x['n']})"
                    + (" – för litet underlag" if x["for_lite"] else ""))
        so = {h: d["sasong"].get(h) for h in HORIZONS}
        rows.append([d["namn"], mc(m[cur]), mc(m[nxt]), _season_cell(so["vecka"], r), _season_cell(so["manad"], r),
                     _season_cell(so["kvartal"], r)])
        op = {x["nyckel"]: x for x in st.get("opex", [])}
        if op:
            opex_rows.append([d["namn"], mc(op["opex"]), mc(op["ovriga"]), st.get("period", "")])
    from analysis.seasonality import MONTHS
    blocks = [_text(f"Historiska utfall, inte prognoser. Månad = median av månadsförändringen och andel år med "
                    f"uppgång; n = antal år. Under {MIN_N} observationer markeras som för litet underlag. Kommande "
                    "vecka/månad/kvartal = samma kalenderperiod från dagens datum tidigare år."),
              _table(["Instrument", f"{MONTHS[cur - 1]} (historik)", f"{MONTHS[nxt - 1]} (historik)",
                      "Kommande vecka", "Kommande månad", "Kommande kvartal"], rows, "Kalendermånad och kommande period"),
              _table(["Instrument", "OPEX-vecka", "Övriga veckor", "Period"], opex_rows, "OPEX-veckor mot övriga veckor")]
    for sym in ("NQ=F", "ES=F", "GC=F"):
        st = (g["data"].get(sym) or {}).get("sasong_tabell") or {}
        if st.get("manad"):
            blocks.append(_chart(tmp, f"sasong_{name(sym)}", f"{name(sym)} – median per månad ({st['period']})",
                                 lambda p, st=st, s=sym: charts.seasonal_chart(st["manad"], f"{name(s)} – median per månad", p,
                                                                                is_rate(s))))
    return {"id": "sasong", "rubrik": "Säsongsmönster", "block": _blocks(*blocks)}


def _reaction_cells(x: dict | None, rate: bool) -> str:
    if not x or not x.get("n"):
        return "saknas"
    return (f"{fmove(x['median'], rate, 2)} (spridn. {fmove(x['spridning'], rate, 2).lstrip('+')}, "
            f"upp {fshare(x['andel_upp'])})")


def _sec_events(g, store, now, tmp) -> dict:
    rows, chart_rows = [], []
    for sym in EVENT_INSTRUMENTS:
        rate = is_rate(sym)
        for kind in MACRO_EVENTS:
            r = _safe(event_reaction, store, sym, kind, now, default=None)
            if not r:
                continue
            chart_rows.append(r)
            big = r.get("samma_dag") or {}
            rows.append([name(sym), EVENT_NAMES.get(kind, kind), fn_period(r["n"], r.get("period", "")) +
                         (" – för litet underlag" if r.get("for_lite") else ""),
                         _reaction_cells(r.get("samma_dag"), rate), _reaction_cells(r.get("nasta_dag"), rate),
                         _reaction_cells(r.get("fem_dagar"), rate),
                         (f"{fmove(big['storsta'], rate, 2)} ({big['storsta_datum']})" if big.get("n") else "saknas")])
    mag = [t for t in g["fokus"] if t in MAG7]
    e_rows = []
    for r in _safe(earnings_study, store, mag, now, default=[]) or []:
        big = r.get("samma_dag") or {}
        e_rows.append([r["ticker"], fn_period(r["n"], r.get("period", "")) + (" – för litet underlag" if r.get("for_lite") else ""),
                       _reaction_cells(r.get("samma_dag"), False), _reaction_cells(r.get("fem_dagar"), False),
                       (f"{fpct(big['storsta'])} ({big['storsta_datum']})" if big.get("n") else "saknas")])
    upcoming = event_lines(scheduled_events(store, g["fokus"], now, now + pd.Timedelta(days=30)))
    blocks = [_text("Median, spridning (standardavvikelse) och andel uppgångar efter tidigare utfall. Samma dag = "
                    "stängning före → stängning på reaktionsdagen; rapporter efter börsens stängning räknas på nästa "
                    "dag. Räntor i procentenheter (pe). Historik, inte en prognos."),
              _table(["Instrument", "Händelse", "Underlag", "Samma dag", "Nästa dag", "5 dagar", "Största (samma dag)"],
                     rows, "Makrohändelser (KPI, jobbrapport, Fed)", "Händelsekalendern eller kursdata saknas."),
              _table(["Bolag", "Underlag", "Reaktionsdagen", "5 dagar", "Största"], e_rows,
                     "Mag7 – reaktion på egna rapporter", "Historiska rapportdatum saknas."),
              _list(upcoming, "Kommande 30 dagar", "Inga schemalagda händelser i databasen."),
              _chart(tmp, "reaktioner", "Median samma dag per händelse",
                     lambda p: charts.reaction_chart([r for r in chart_rows if r.get("n")],
                                                     "Reaktion samma dag – median", p)) if chart_rows else None]
    return {"id": "handelser", "rubrik": "Reaktioner på makrohändelser och rapporter", "block": _blocks(*blocks)}


def _sec_history(g, tmp) -> dict:
    rows, vol_rows = [], []
    for sym in g["fokus"]:
        d = g["data"][sym]
        hs = d.get("historik") or {}
        if d.get("saknas") or not hs.get("fordelning"):
            rows.append([d["namn"], "saknas", "saknas", "saknas", "saknas"])
            continue
        r = d["ranta"]
        cells = []
        for h in HORIZONS:
            f = hs["fordelning"][h]
            cells.append("saknas" if not f.get("n") else
                         f"{fmove(f.get('nu'), r)} → percentil {fnum(f.get('nu_percentil'), 0)} "
                         f"(median {fmove(f['median'], r)}, 5–95 %: {fmove(f['p05'], r)} till {fmove(f['p95'], r)}; "
                         f"n {f['n']})" + (" – för litet underlag" if f.get("for_lite") else ""))
        rows.append([d["namn"], *cells, hs.get("period", "")])
        v, dd = hs.get("volatilitet") or {}, hs.get("nedgang") or {}
        vol_rows.append([d["namn"], (fpct(v["nu"], 1, False) if not r else fnum(v["nu"], 2) + " pe") if _ok(v.get("nu")) else "saknas",
                         fnum(v.get("percentil"), 0) if _ok(v.get("percentil")) else "saknas", v.get("regim") or "saknas",
                         (fpct(dd["max"]) + f" ({dd.get('max_datum')})") if not r and _ok(dd.get("max")) else "–",
                         fpct(dd["nu"]) if not r and _ok(dd.get("nu")) else "–"])
    blocks = [_text("Fördelningen av alla tidigare veckor, månader och kvartal. Percentil = hur stor andel av "
                    "historiken som var lägre än den senaste perioden. Volatilitet = realiserad, 20 dagar, årstakt. "
                    "Allt är historik, inte prognoser."),
              _table(["Instrument", "Vecka", "Månad", "Kvartal", "Period"], rows, "Senaste rörelsen mot historiken"),
              _table(["Instrument", "Vol nu", "Percentil", "Regim", "Största nedgång", "Från toppen nu"], vol_rows,
                     "Volatilitetsregim och nedgångar")]
    for sym in ("NQ=F", "ES=F"):
        a = ((g["data"].get(sym) or {}).get("historik") or {}).get("analogier") or {}
        if not a.get("analogier"):
            blocks.append(_text("För lite historik för analogier.", f"Analogier {name(sym)}"))
            continue
        r = is_rate(sym)
        arow = [[x["datum"], fnum(x["avstand"], 2), fpct(x["trend20"]), fpct(x["trend60"]), fpct(x["vol20"], 1, False),
                 fpct(x["sma200"]), fmove(x.get("efter_vecka"), r), fmove(x.get("efter_manad"), r),
                 fmove(x.get("efter_kvartal"), r)] for x in a["analogier"]]
        e = a.get("efter", {})
        summ = "; ".join(f"{h}: median {fmove(e[h]['median'], r)}, upp {e[h]['upp']} av {e[h]['n']}"
                         for h in HORIZONS if e.get(h, {}).get("n"))
        blocks.append(_table(["Datum", "Avstånd", "Trend 20 d", "Trend 60 d", "Vol 20 d", "Mot SMA200", "1 v efter",
                              "1 m efter", "1 kv efter"], arow,
                             f"De 5 mest lika dagarna för {name(sym)} ({a.get('period', '')}, "
                             f"{a.get('n_kandidater', 0)} kandidater)"))
        blocks.append(_text(f"Vad som hände efter de {len(arow)} analogierna – {summ}. Fem fall är ett mycket "
                            "litet underlag och ska läsas som exempel, inte som en förväntan."))
    for sym in ("NQ=F", "ES=F"):
        f = ((((g["data"].get(sym) or {}).get("historik") or {}).get("fordelning") or {}).get("manad")) or {}
        vals = f.get("_varden")
        if f.get("n") and vals is not None and len(vals):
            blocks.append(_chart(tmp, f"fordelning_{name(sym)}",
                                 f"{name(sym)} – fördelning av månadsförändringar (n {f['n']}, {f['period']}); röd linje = nu",
                                 lambda p, v=vals, f=f, s=sym: charts.distribution_chart(
                                     pd.Series(v, dtype=float), f.get("nu"), f"{name(s)} – månadsförändringar", p, is_rate(s))))
    return {"id": "historik", "rubrik": "Historiska rörelser och analogier", "block": _blocks(*blocks)}


def _sec_macro(ana, store, g, now) -> dict:
    m = ana.get("makro") or {}
    blocks = []
    sen = m.get("senaste") or {}
    rate_ids = ["DFEDTARU", "SECBREPOEFF", "DGS3MO", "DGS2", "DGS5", "DGS10", "DGS30", "SEGVB10YC", "T10Y2Y"]
    rows = [[v["namn"], fnum(v["varde"], 2), v["datum"],
             (f"{v['forandring_1ar']:+.2f}".replace(".", ",").replace("-", MINUS) + " pe") if _ok(v.get("forandring_1ar")) else "saknas"]
            for sid, v in sen.items() if sid in rate_ids]
    blocks.append(_table(["Serie", "Senaste (%)", "Datum", "Förändring 1 år"], rows, "Räntor", "Räntedata saknas."))
    inf = m.get("inflation") or {}
    blocks.append(_table(["Mått", "Årstakt (%)", "Månad"], [[k, fnum(v["varde"], 2), v["datum"]] for k, v in inf.items()],
                         "Inflation", "Inflationsdata saknas."))
    curve = []
    if _ok(m.get("usa_10y_2y")):
        curve.append(f"USA 10 år − 2 år: {fnum(m['usa_10y_2y'], 2)} pe ({'inverterad' if m['usa_10y_2y'] < 0 else 'positiv'} lutning)")
    for k, lbl in (("realranta_usa", "Realränta USA (styrränta − KPI)"), ("realranta_sverige", "Realränta Sverige (styrränta − KPIF)")):
        if _ok(m.get(k)):
            curve.append(f"{lbl}: {fnum(m[k], 2)} %")
    for key, lbl in (("rantekurva_usa", "USA"), ("rantekurva_sverige", "Sverige")):
        c = m.get(key) or {}
        if c.get("nu"):
            curve.append(f"Räntekurva {lbl}: " + ", ".join(f"{k} {fnum(v, 2)} %" for k, v in c["nu"].items())
                         + (" (för 1 år sedan: " + ", ".join(f"{k} {fnum(v, 2)}" for k, v in c["for_1_ar_sedan"].items()) + ")"
                            if c.get("for_1_ar_sedan") else ""))
    blocks.append(_list(curve, "Kurva och realränta", "Kurvdata saknas."))
    dec = []
    for bank, lst in (m.get("rantebesked") or {}).items():
        for x in (lst or [])[-4:]:
            dec.append([bank, x["datum"], fnum(x["ny_ranta"], 2) + " %",
                        (f"{x['forandring']:+.2f}".replace(".", ",").replace("-", MINUS) + " pe") if _ok(x.get("forandring")) else "–"])
    blocks.append(_table(["Bank", "Datum", "Ny ränta", "Förändring"], dec, "Senaste räntebesked", "Inga räntebesked i data."))
    blocks.append(_list(event_lines(scheduled_events(store, g["fokus"], now, now + pd.Timedelta(days=45))),
                        "Kalender – kommande 45 dagar", "Inga schemalagda händelser."))
    fc_rows = []
    for lbl, fc in (m.get("prognoser") or {}).items():
        if not fc:
            continue
        last = fc[-1]
        acc = (m.get("prognosuppfoljning") or {}).get(lbl) or {}
        fc_rows.append([lbl, f"{fnum(last['prognos'], 2)} ({fnum(last['lag_80'], 2)} – {fnum(last['hog_80'], 2)})",
                        last["manad"], str(acc.get("utvarderade", 0)),
                        fnum(acc.get("medelfel"), 2) if _ok(acc.get("medelfel")) else "–",
                        fshare(acc.get("inom_80_intervall")) if _ok(acc.get("inom_80_intervall")) else "–"])
    blocks.append(_table(["Serie", "Modellprognos (80 %-intervall)", "Månad", "Utvärderade", "Medelfel", "Inom intervallet"],
                         fc_rows, "Prognosuppföljning (dämpad Holt-modell, agent 03)",
                         "Inga modellprognoser i senaste analysen."))
    blocks.append(_text("Modellprognoserna är en enkel tidsseriemodell med 80 %-intervall; uppföljningen visar hur "
                        "tidigare prognoser träffade utfallet."))
    return {"id": "makro", "rubrik": "Makroekonomi", "block": blocks}


def _sec_comparisons(g, store, tmp) -> dict:
    ser = {s: series_of(store, s) for s in g["fokus"]}
    ser = {s: v for s, v in ser.items() if len(v) > 30}
    perf = []
    for s, v in ser.items():
        r = is_rate(s)
        cells = []
        for days in (5, 21, 63, 252):
            if len(v) > days:
                a, b = float(v.iloc[-days - 1]), float(v.iloc[-1])
                cells.append(fmove(b - a if r else b / a - 1, r))
            else:
                cells.append("saknas")
        perf.append([name(s), *cells])
    rets = pd.DataFrame({name(s): returns(v, is_rate(s)) for s, v in ser.items()}).dropna(how="all")
    c60 = rets.iloc[-60:].corr(min_periods=40) if len(rets) >= 60 else pd.DataFrame()
    c1y = rets.iloc[-252:].corr(min_periods=150) if len(rets) >= 252 else pd.DataFrame()
    pair_rows = []
    for a, b in KEY_PAIRS:
        na, nb = name(a), name(b)
        if na in c60 and nb in c60:
            v60 = c60.loc[na, nb]
            v1 = c1y.loc[na, nb] if na in c1y and nb in c1y else None
            pair_rows.append([f"{na} – {nb}", fnum(v60, 2) if _ok(v60) else "saknas",
                              fnum(v1, 2) if _ok(v1) else "saknas"])
    blocks = [_table(["Instrument", "1 vecka", "1 månad", "1 kvartal", "1 år"], perf, "Utveckling (räntor i pe)"),
              _table(["Par", "Korrelation 60 d", "Korrelation 1 år"], pair_rows, "Korrelation i dagliga förändringar",
                     "För lite gemensam data.")]
    if not c60.empty:
        blocks.append(_chart(tmp, "korrelation", "Korrelationsmatris, 60 handelsdagar",
                             lambda p: charts.correlation_chart(c60.round(2), "Korrelation 60 dagar", p)))
    for title, syms in COMPARISONS:
        s = {name(x): ser[x] for x in syms if x in ser}
        if len(s) >= 2:
            blocks.append(_chart(tmp, f"jmf_{title}", f"{title} – normaliserat (100 = för ett år sedan)",
                                 lambda p, s=s, t=title: charts.normalized_chart(s, t, p)))
    return {"id": "jamforelser", "rubrik": "Jämförelser och korrelationer", "block": _blocks(*blocks)}


def _sec_outlooks(store, g, now) -> dict:
    try:
        from analysis.outlooks import report_blocks
    except ImportError:
        return {"id": "outlooks", "rubrik": "Institutionella outlooks",
                "block": [_text("Inga institutionella outlooks är importerade ännu.")]}
    return {"id": "outlooks", "rubrik": "Institutionella outlooks",
            "block": report_blocks(store, g["fokus"], now, {s: g["data"][s] for s in g["fokus"]})}


# ------------------------------------------------------------ HTML
EXTRA_CSS = (".toc{columns:2;font-size:14px}.toc a{color:var(--acc);text-decoration:none}"
             "figure{margin:10px 0}figure img{max-width:100%;height:auto;border-radius:8px;background:#fff}"
             "figcaption{color:var(--mut);font-size:12px}td{white-space:normal}"
             "@media print{.ma-card{break-inside:avoid}}")


def forecast_sections(store, lage: list[dict] | None, now: pd.Timestamp) -> list[dict]:
    """Veckans prognos mot utfall (förra veckans läge), träffsäkerheten för dags- och veckoprognoserna
    och prisdelen bakåt i tiden (räknas om högst en gång i veckan). Sparar veckans nya läge."""
    from analysis import forecast_check as fc
    out = []
    try:
        day = fc.trade_day(now)
        prev = fc.previous_day(store, "vecka", day)
        ps = fc.section(store, "vecka", prev, "Förra veckans prognos mot utfall", now)
        if ps:
            out.append(ps)
        pd_ = fc.section(store, "dag", None, "Dagsprognoserna (morgonanalysen) över tid", now)
        if pd_:
            out.append(pd_)
        hc = store.kv_get("prognos:historik") or {}
        if not hc.get("skapad") or pd.Timestamp(hc["skapad"]) < now - pd.Timedelta(days=6):
            hc = {"skapad": now.isoformat(), "dag": fc.historical_check(store, h="dag"),
                  "vecka": fc.historical_check(store, h="vecka")}
            store.kv_set("prognos:historik", hc)
        for h, lbl in (("dag", "dagen"), ("vecka", "veckan")):
            if hc.get(h, {}).get("per_instrument"):
                sec = fc.historical_section(hc[h])
                out.append({**sec, "id": f"prognos_historik_{h}", "rubrik": f"{sec['rubrik']} – {lbl}"})
        if lage:
            fc.record(store, [r for r in lage if r.get("ticker") in set(fc.FOCUS)], "vecka", now)
    except Exception as e:  # noqa: BLE001 – uppföljningen får inte stoppa rapporten
        log.warning("Prognos mot utfall (vecka) misslyckades: %s", e)
    return out


def _blocks_html(sections: list[dict]) -> str:
    out = []
    for sec in sections:
        out.append(f'<div class="ma-card" id="{html.escape(sec["id"])}"><h2>{html.escape(sec["rubrik"])}</h2>')
        for b in sec.get("block", []):
            sp = special_block(b)
            if sp is not None:
                out.append(sp)
                continue
            if b["typ"] == "bild":
                out.append(f'<figure><img src="{b["data"]}" alt="{html.escape(b.get("alt", ""))}">'
                           f'<figcaption>{html.escape(b.get("rubrik", ""))}</figcaption></figure>')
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


COMPACT_CSS = ("body{font-size:13px}.wrap{max-width:1100px}.ma-card{padding:8px 12px;margin:8px 0}"
               "th,td{padding:3px 6px;font-size:12.5px;white-space:nowrap}li{margin:1px 0}p{margin:4px 0}")


def render_html(a: dict, toc: bool = True, links: dict | None = None, compact: bool = False) -> str:
    t = html.escape(a["titel"])
    nav = ""
    if toc:
        nav = ('<div class="ma-card"><h2>Innehåll</h2><ol class="toc">' + "".join(
            f'<li><a href="#{html.escape(s["id"])}">{html.escape(s["rubrik"])}</a></li>' for s in a["avsnitt"]) + "</ol></div>")
    ln = ""
    if links:
        ln = '<div class="meta">' + " · ".join(f'<a href="{html.escape(u)}">{html.escape(k)}</a>' for k, u in links.items()) + "</div>"
    return (f'<!DOCTYPE html><html lang="sv"><head><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width,initial-scale=1"><title>{t}</title>'
            f"<style>{REPORT_CSS}{EXTRA_CSS}{COMPACT_CSS if compact else ''}</style></head><body><div class=\"wrap\"><h1>{t}</h1>"
            f'<div class="meta">{html.escape(a["period_text"])}<br>Skapad {_local(a["skapad"]):%Y-%m-%d %H:%M} '
            f"(svensk tid)</div>{ln}"
            f'<div class="disc">{DISCLAIMER}. Alla tal kommer ur databasen. Historisk statistik är historik, '
            f"inte en prognos; n och period anges.</div>{nav}"
            f'{_blocks_html(a["avsnitt"])}<div class="disc">{DISCLAIMER}</div></div></body></html>')


# ------------------------------------------------------------ skriv båda versionerna
def report_url(cfg, filename: str) -> str | None:
    base = (cfg.get_path("report.public_url", "") or "").rstrip("/")
    return f"{base}/reports/{filename}" if base else None


def write_reports(ctx, period: str = "dag", now: pd.Timestamp | None = None) -> dict:
    """Skriver analys_<period>_DAG.html och sammanfattning_DAG.html. Returnerar filer, url:er och notisrader."""
    g = gather(ctx.store, ctx.config, now)
    day = _local(g["now"]).strftime("%Y-%m-%d")
    summary = build_summary(ctx.store, ctx.config, base=g)
    full = build_comprehensive(ctx, period, base=g)
    ctx.reports_dir.mkdir(parents=True, exist_ok=True)
    p_full = ctx.reports_dir / f"analys_{period}_{day}.html"
    p_sum = ctx.reports_dir / f"sammanfattning_{day}.html"
    urls = {"analys": report_url(ctx.config, p_full.name), "sammanfattning": report_url(ctx.config, p_sum.name)}
    p_full.write_text(render_html(full, toc=True, links={"Sammanfattning": p_sum.name}), encoding="utf-8")
    p_sum.write_text(render_html(summary, toc=False, links={"Omfattande analys": p_full.name}, compact=True), encoding="utf-8")
    lines = summary_notify_lines(summary, urls)
    ctx.store.kv_set("rapport:sammanfattning", summary)
    ctx.store.kv_set("rapport:filer", {"analys": p_full.name, "sammanfattning": p_sum.name, "period": period,
                                       "skapad": summary["skapad"], **{f"url_{k}": v for k, v in urls.items()}})
    return {"analys": str(p_full), "sammanfattning": str(p_sum), "urls": urls, "notis": lines,
            "tecken_notis": len("\n".join(lines)), "_summary": summary, "_full": full}
