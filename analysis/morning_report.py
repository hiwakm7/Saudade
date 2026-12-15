"""Morgonanalys (vardagar, första körningen efter [schedule.morning_report], normalt 07:00 svensk tid).

Avsnitt:
  0. Kort sagt och gårdagens prognos mot utfall (analysis/forecast_check.py) – dagens läge sparas och
     utvärderas i nästa morgonanalys.
  1. Gårdagen på börsen – NQ, ES, guld, silver, Mag7 och marknadsmåtten: förändring, dagsspann, stängningens läge i
     spannet, volym mot 20-dagarssnitt, bredd i S&P 500.
  2. Över natten – terminernas rörelse från gårdagens stängning till senaste 5m-stapeln.
  3. Makro sedan i går morse – publicerade USA-händelser (utfall från FRED där det finns, prognos och
     föregående från ForexFactory) och hur NQ/ES rörde sig samma dag.
  4. Nyheter vi kan ha missat – rubriker för Mag7, NQ, ES och marknadsflödet sedan i går morse, viktigast först.
  5. Vad kan vi förvänta i dag – dagens kalender med historisk reaktion, rapporter, köp-/säljläge för dagen,
     bevakade nivåer och strategiernas aktuella signaler.

Alla tal kommer ur databasen; inga prognoser hittas på. Beslutsunderlag, inte rådgivning.
"""
from __future__ import annotations

import logging
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from analysis.bias import assess_all, short_label, sv, svp
from analysis.market_story import DISCLAIMER, _list, _local, _table, _text
from analysis.reports import STRAT, render_html, report_url
from core.notifier import notify

log = logging.getLogger(__name__)
JOB = "morgonrapport"
TZ = "Europe/Stockholm"
NY = "America/New_York"
MAG7 = ["AAPL", "MSFT", "GOOGL", "AMZN", "NVDA", "META", "TSLA"]
FUT = ["NQ=F", "ES=F", "GC=F", "SI=F"]          # terminerna i fokus (NQ, ES, guld, silver)
INDEX_FUT = ["NQ=F", "ES=F"]
MARKET = [("^VIX", "VIX"), ("DX-Y.NYB", "Dollarindex"), ("CL=F", "Olja (WTI)"), ("BTC-USD", "Bitcoin")]
IMPACT_ORDER = {"high": 0, "mid": 1, "low": 2}
IMPACT_SV = {"high": "hög", "mid": "medel", "low": "låg"}
DAYS_SV = ["mån", "tis", "ons", "tor", "fre", "lör", "sön"]
MONTHS_SV = ["januari", "februari", "mars", "april", "maj", "juni", "juli", "augusti", "september", "oktober",
             "november", "december"]


def _hm(ts) -> str:
    t = _local(pd.Timestamp(ts))
    return f"{DAYS_SV[t.weekday()]} {t:%H:%M}"


def morning_due(cfg, store, now: pd.Timestamp | None = None) -> bool:
    s = cfg.get_path("schedule.morning_report", {})
    if not s.get("enabled", True):
        return False
    tz = ZoneInfo(s.get("timezone", TZ))
    now = pd.Timestamp(now or pd.Timestamp.now(tz="UTC"))
    now = (now.tz_localize("UTC") if now.tzinfo is None else now).tz_convert(tz)
    if now.weekday() not in s.get("weekdays", [0, 1, 2, 3, 4]):
        return False
    target = now.normalize() + pd.Timedelta(hours=s.get("hour", 7), minutes=s.get("minute", 0))
    if now < target or now >= now.normalize() + pd.Timedelta(hours=s.get("latest_hour", 15)):
        return False                                   # för sent på dagen – då är det inte en morgonanalys
    with store.conn() as c:
        row = c.execute("SELECT last_run FROM jobs WHERE name=?", (JOB,)).fetchone()
    if not row or not row[0]:
        return True
    last = pd.Timestamp(row[0])
    return (last.tz_localize("UTC") if last.tzinfo is None else last).tz_convert(tz) < target


# ------------------------------------------------------------ hjälp
def _daily(store, sym: str) -> pd.DataFrame:
    px = store.get_prices(sym)
    if px.empty:
        return px
    d = px[["open", "high", "low", "close", "volume"]].astype(float).dropna(subset=["close"])
    d.index = pd.DatetimeIndex(d.index)
    return d


def _session_day(d: pd.DataFrame, today_ny: pd.Timestamp) -> int | None:
    """Index för senaste avslutade handelsdag (före dagens datum i New York)."""
    pos = np.where(d.index.normalize() < today_ny)[0]
    return int(pos[-1]) if len(pos) and pos[-1] >= 1 else None


def _name(universe, sym: str) -> str:
    try:
        return universe.name(sym)
    except Exception:  # noqa: BLE001
        return sym


def yesterday_rows(store, universe, syms: list[str], today_ny: pd.Timestamp) -> list[dict]:
    out = []
    for s in syms:
        d = _daily(store, s)
        if d.empty:
            continue
        i = _session_day(d, today_ny)
        if i is None:
            continue
        r, p = d.iloc[i], d.iloc[i - 1]
        rng = r.high - r.low
        vol20 = d["volume"].iloc[max(0, i - 20):i].mean()
        out.append({"ticker": s, "namn": _name(universe, s), "datum": d.index[i].date(), "stang": r.close,
                    "forandring": r.close / p.close - 1, "spann": rng / p.close if p.close else np.nan,
                    "lage_i_spann": (r.close - r.low) / rng if rng > 0 else np.nan,
                    "volym_mot_snitt": (r.volume / vol20) if vol20 and vol20 > 0 and r.volume > 0 else np.nan})
    return out


SHORT_NAMES = {"NQ=F": "NQ", "ES=F": "ES", "GC=F": "Guld (GC)", "SI=F": "Silver (SI)"}
COLS = ["Instrument", "Stängning", "Förändring", "Spann", "Stängde", "Volym mot snitt"]


def _fmt_row(x: dict) -> list[str]:
    pos = x["lage_i_spann"]
    place = "–" if np.isnan(pos) else ("nära högsta" if pos >= 0.8 else "nära lägsta" if pos <= 0.2 else "mitt i spannet")
    vol = "–" if np.isnan(x["volym_mot_snitt"]) else f"{sv(x['volym_mot_snitt'], 1)}×"
    name = SHORT_NAMES.get(x["ticker"]) or (x["ticker"] if x["ticker"] in MAG7 else x["namn"])
    return [name, sv(x["stang"]), svp(x["forandring"]), svp(x["spann"], sign=False), place, vol]


def short(ticker: str) -> str:
    return SHORT_NAMES.get(ticker, ticker)


def day_label(rows: list[dict]) -> str:
    """Handelsdagen i rubriken (en gång) i stället för en kolumn per rad."""
    days = sorted({str(x["datum"]) for x in rows})
    return "" if not days else f" · {days[-1]}" if len(days) == 1 else f" · {days[0]} – {days[-1]}"


def breadth(store, universe, today_ny: pd.Timestamp) -> dict | None:
    try:
        members = [t for t in universe.stocks() if not t.endswith(".ST")]
    except Exception:  # noqa: BLE001
        return None
    up = dn = 0
    with store.conn() as c:
        for t in members:
            rows = c.execute("SELECT date, close FROM prices WHERE ticker=? AND date<? ORDER BY date DESC LIMIT 2",
                             (t, today_ny.strftime("%Y-%m-%d"))).fetchall()
            if len(rows) == 2 and rows[0][1] and rows[1][1]:
                up += rows[0][1] > rows[1][1]
                dn += rows[0][1] < rows[1][1]
    n = up + dn
    return {"upp": up, "ned": dn, "andel_upp": up / n} if n else None


def overnight(store, syms: list[str], now: pd.Timestamp, today_ny: pd.Timestamp) -> list[list[str]]:
    rows = []
    for s in syms:
        d = _daily(store, s)
        b = store.get_bars(s, "5m")
        if d.empty or b.empty:
            continue
        i = _session_day(d, today_ny)
        if i is None:
            continue
        ref = d["close"].iloc[i]
        since = b[(b.index > (pd.Timestamp(d.index[i]).tz_localize(NY) + pd.Timedelta(hours=16)).tz_convert("UTC"))
                  & (b.index <= now)]
        if since.empty:
            continue
        last = since["close"].iloc[-1]
        if not ref or abs(last / ref - 1) > 0.25:      # dags- och 5m-data stämmer inte överens → visa inte
            continue
        age = (now - since.index[-1]).total_seconds() / 60
        rows.append([short(s), sv(ref), sv(last), svp(last / ref - 1), sv(since["high"].max()), sv(since["low"].min()),
                     f"{int(age)} min" if age < 120 else f"{age / 60:.0f} h"])
    return rows


# ------------------------------------------------------------ bygg
def build_morning(ctx, now: pd.Timestamp | None = None) -> dict:
    store, universe, cfg = ctx.store, ctx.universe, ctx.config
    now = pd.Timestamp(now or pd.Timestamp.now(tz="UTC"))
    now = now.tz_localize("UTC") if now.tzinfo is None else now
    today_ny = now.tz_convert(NY).normalize().tz_localize(None)
    loc_now = _local(now)
    back = 72 if loc_now.weekday() == 0 else 24          # måndag: sedan fredag morgon
    since = now - pd.Timedelta(hours=back)
    mag7 = cfg.get_path("news.focus_tickers", MAG7) or MAG7
    sections, notis = [], []

    # 1 – gårdagen
    fut = yesterday_rows(store, universe, FUT, today_ny)
    m7 = yesterday_rows(store, universe, mag7, today_ny)
    mk = yesterday_rows(store, universe, [s for s, _ in MARKET], today_ny)
    names = dict(MARKET)
    for x in mk:
        x["namn"] = names.get(x["ticker"], x["namn"])
    br = breadth(store, universe, today_ny)
    cols = COLS
    blocks = [_table(cols, [_fmt_row(x) for x in fut], "Terminerna: NQ, ES, guld och silver" + day_label(fut))]
    m7s = sorted(m7, key=lambda x: -x["forandring"])
    blocks.append(_table(cols, [_fmt_row(x) for x in m7s], "Mag7, bäst först" + day_label(m7s)))
    blocks.append(_table(cols, [_fmt_row(x) for x in mk], "Marknadsmått" + day_label(mk)))
    pts = []
    if fut:
        pts.append("Terminerna: " + ", ".join(f"{x['ticker'].replace('=F', '')} {svp(x['forandring'])}" for x in fut))
    if m7s:
        pts.append(f"Mag7: bäst {m7s[0]['ticker']} {svp(m7s[0]['forandring'])}, sämst {m7s[-1]['ticker']} "
                   f"{svp(m7s[-1]['forandring'])}; {sum(x['forandring'] > 0 for x in m7s)} av {len(m7s)} steg")
    if br:
        pts.append(f"Bredd i USA-universumet: {br['upp']} upp, {br['ned']} ned ({svp(br['andel_upp'], 0, sign=False)} steg)")
    notis += pts[:3]
    sections.append({"id": "gardagen", "rubrik": "Gårdagen på börsen", "block": blocks})

    # 2 – över natten
    on = overnight(store, FUT + ["CL=F", "BTC-USD"], now, today_ny)
    sections.append({"id": "natten", "rubrik": "Över natten", "block": [_table(
        ["Instrument", "Stängning i går", "Senast", "Sedan stängning", "Högsta i natt", "Lägsta i natt", "Data ålder"],
        on, "Från gårdagens stängning (16:00 New York) till senaste 5m-stapeln",
        saknas="Ingen intradagsdata efter gårdagens stängning ännu.")]})

    # 3 + 5 – kalendern (utfall/prognos) och reaktion
    from terminal.saudade import calendar
    cal = calendar(store, INDEX_FUT, now=now, days_back=2, days_ahead=2, mag7=mag7)
    start_s = since.timestamp()
    end_today = (now.tz_convert(TZ).normalize() + pd.Timedelta(days=1)).timestamp()

    def evrow(r: dict, published: bool) -> list[str]:
        re = r.get("reaktion") or {}
        if published:
            mv = ", ".join(f"{k.replace('=F', '')} {svp(v['rorelse'])}" for k, v in re.items()
                           if v and v.get("rorelse") is not None)
        else:
            mv = ", ".join(f"{k.replace('=F', '')} ±{svp(v['snitt_abs'], sign=False)} (n {v['n']})" for k, v in re.items()
                           if v and v.get("snitt_abs") is not None)
        return [_hm(r["tid"]), r["handelse"], r["paverkan"], str(r.get("utfall") or "–"),
                str(r.get("prognos") or "–"), str(r.get("tidigare") or "–"), mv or "–"]

    pub = [r for r in cal["rader"] if r["status"] == "publicerad" and r["t"] >= start_s and r["kod"] != "RAPPORT"
           and r["paverkan"] != "LOW"]
    sections.append({"id": "makro", "rubrik": "Makro sedan " + ("fredag morgon" if back == 72 else "i går morse"), "block": [
        _table(["Tid", "Händelse", "Påverkan", "Utfall", "Prognos", "Föregående", "NQ/ES samma dag"],
               [evrow(r, True) for r in pub], saknas="Inga USA-siffror med hög eller medelhög påverkan publicerades."),
        _text("Utfall finns för KPI, jobbrapporten och Fed-räntan (FRED). ForexFactorys flöde har inga utfall – "
              "övriga visas med prognos och föregående värde.")]})
    for r in pub:
        if r["paverkan"] == "HIGH":
            notis.append(f"Publicerat: {r['handelse']}" + (f" utfall {r['utfall']}" if r.get("utfall") else "")
                         + (f" (prognos {r['prognos']})" if r.get("prognos") else ""))

    # 4 – nyheter
    rows = []
    for t in [*mag7, *FUT, "MARKNAD"]:
        df = store.get_news(t, limit=30, since=since.strftime("%Y-%m-%dT%H:%M:%S"))
        for n in df.itertuples():
            rows.append((IMPACT_ORDER.get(str(n.impact), 3), -pd.Timestamp(n.published).timestamp(), n))
    seen, news = set(), []
    for _, _, n in sorted(rows, key=lambda x: (x[0], x[1])):
        key = str(n.title).split(" - ")[0].strip().lower()[:90]
        if key in seen:
            continue
        seen.add(key)
        title = str(n.title)
        if n.source and title.endswith(f" - {n.source}"):
            title = title[: -len(f" - {n.source}")]
        news.append([_hm(n.published), "Marknad" if n.ticker == "MARKNAD" else short(n.ticker),
                     IMPACT_SV.get(str(n.impact), "–"), str(n.kategori or "–"), title[:160], str(n.source or "–")])
    sections.append({"id": "nyheter", "rubrik": f"Nyheter vi kan ha missat (senaste {back} h)", "block": [
        _list([f"{x[0]} · {x[1]} · vikt {x[2]}: {x[4]} ({x[5]})" for x in news[:12]],
              saknas=f"Inga nya rubriker för Mag7, NQ, ES eller marknaden de senaste {back} timmarna.")]})
    hi = [x for x in news if x[2] == "hög"][:3]
    notis += [f"Nyhet ({x[1]}): {x[4][:90]}" for x in hi]

    # 5 – i dag
    up = [r for r in cal["rader"] if r["status"] == "kommande" and r["t"] < end_today and r["paverkan"] != "LOW"]
    blocks = [_table(["Tid", "Händelse", "Påverkan", "Utfall", "Prognos", "Föregående", "Historisk rörelse samma dag"],
                     [evrow(r, False) for r in up], "Kalendern i dag (svensk tid)",
                     saknas="Inga USA-siffror med hög eller medelhög påverkan i dag.")]
    for r in up:
        if r["paverkan"] in ("HIGH", "HELGDAG") or r["kod"] == "RAPPORT":
            notis.append(f"I dag {_local(pd.Timestamp(r['tid'])):%H:%M}: {r['handelse']}"
                         + (f" (prognos {r['prognos']})" if r.get("prognos") else ""))
    res = assess_all(store, cfg, ctx.bus, FUT + list(mag7), "dag", {s: _name(universe, s) for s in FUT + list(mag7)})
    lr = []
    for r in res:
        if r.get("saknas"):
            lr.append([short(r["ticker"]), "saknas", "", ""])
            continue
        nv = r.get("nivaer", [])
        pick = [x for x in (next((l for l in nv if l["sida"] == "ovanför"), None),
                            next((l for l in nv if l["sida"] == "under"), None)) if x]
        lv = " / ".join(f"{'↑' if l['sida'] == 'ovanför' else '↓'} {sv(l['pris'])}" for l in pick) or "–"
        lr.append([short(r["ticker"]), short_label(r), r["sakerhet"], lv])
    blocks.append(_table(["Instrument", "Läge i dag", "Säkerhet", "Bevakade nivåer"], lr,
                         "Köp- eller säljläge för dagen"))
    for r in res[:2]:
        if not r.get("saknas"):
            notis.append(f"{r['namn']}: {short_label(r)} ({r['sakerhet']} säkerhet)")
    rev = ctx.bus.latest("risk.review")
    act = []
    for s in (rev.payload.get("signalgranskning", []) if rev else []):
        if s.get("ticker") in set(FUT + list(mag7)) and s.get("status") in ("NY SIGNAL", "BEVAKA"):
            act.append([short(s["ticker"]), STRAT.get(s.get("strategi"), s.get("strategi", "–")), s.get("tidsram", "–"), s.get("status", "–"),
                        s.get("slutligt_forslag") or s.get("action", "–")])
    blocks.append(_table(["Instrument", "Strategi", "Tidsram", "Status", "Riskmanagerns förslag"], act[:12],
                         "Strategiernas signaler att bevaka", saknas="Inga nya signaler eller upplägg att bevaka just nu."))
    blocks.append(_text("Historisk rörelse = genomsnittlig absolut rörelse samma dag vid tidigare publiceringar (n anges). "
                        "Läget bygger på trend, momentum, strategierna, likviditet, VIX, bredd, insyn, dollarn, säsong "
                        "och historiska analoger – inte en prognos."))
    sections.append({"id": "idag", "rubrik": "Vad kan vi förvänta i dag", "block": blocks})

    # 0 – prognos mot utfall: gårdagens läge utvärderas, dagens sparas (utvärderas i nästa morgonanalys)
    from analysis import forecast_check as fc
    day = fc.trade_day(now)
    prev = fc.previous_day(store, "dag", day)
    head = []
    try:
        ps = fc.section(store, "dag", prev, ("Fredagens" if back == 72 else "Gårdagens") + " prognos mot utfall", now)
        if ps:
            head.append(ps)
            e = fc.evaluate(store, "dag", prev, now) if prev else None
            if e:
                notis.insert(0, "Prognos mot utfall: " + fc.summary_line(e))
        fc.record(store, [r for r in res if r["ticker"] in set(FUT + list(mag7))], "dag", now)
    except Exception as e:  # noqa: BLE001 – uppföljningen får inte stoppa morgonanalysen
        log.warning("Prognos mot utfall misslyckades: %s", e)
    kort = {"id": "kort", "rubrik": "Kort sagt", "block": [{"typ": "kort", "punkter": notis[:7]}]}
    base = (cfg.get_path("report.public_url", "") or "").rstrip("/")
    last = store.kv_get("rapport:filer") or {}
    more = {"id": "mer", "rubrik": "Vill du läsa mer?", "block": [{"typ": "lankar", "text":
            "Mer om nivåerna, strategierna, säsong och historik finns här:", "lankar": [
                *([["Terminalen (kräver kod)", base + "/"]] if base else []),
                *([["Senaste omfattande analysen", (base + "/reports/" if base else "") + last["analys"]]]
                  if last.get("analys") else [])]}]}
    sections = [kort, *head, *sections, more]

    loc = loc_now
    day_txt = ["måndag", "tisdag", "onsdag", "torsdag", "fredag", "lördag", "söndag"][loc.weekday()]
    return {"titel": f"Morgonanalys {loc:%Y-%m-%d}", "skapad": now.isoformat(),
            "period_text": f"{'Fredagens' if back == 72 else 'Gårdagens'} handel, natten och dagen som kommer · "
                           f"{day_txt} {loc.day} {MONTHS_SV[loc.month - 1]} {loc.year}",
            "avsnitt": sections, "notis": notis}


def write_morning_report(ctx, send: bool = False, now: pd.Timestamp | None = None) -> dict:
    a = build_morning(ctx, now)
    day = _local(pd.Timestamp(a["skapad"])).strftime("%Y-%m-%d")
    ctx.reports_dir.mkdir(parents=True, exist_ok=True)
    path = ctx.reports_dir / f"morgon_{day}.html"
    path.write_text(render_html(a, toc=False), encoding="utf-8")
    ctx.store.kv_set("rapport:morgon", {"fil": path.name, "skapad": a["skapad"]})
    url = report_url(ctx.config, path.name)
    res = {"fil": str(path), "url": url, "skickad": False, "punkter": len(a["notis"])}
    if not send:
        return res
    lines = a["notis"][:12] + ([f"Hela analysen: {url}"] if url else []) + [DISCLAIMER]
    sent = notify(ctx.config, f"Morgonanalys {day}", lines, bullets=True)
    if sent:
        res.update(skickad=True, kanal=", ".join(sent))
        ctx.store.job_done(JOB)
    else:
        res["fel"] = "ntfy är inte konfigurerat"
        ctx.store.job_done(JOB)                     # filen är skriven – skriv inte om den varje körning
    return res
