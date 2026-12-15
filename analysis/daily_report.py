"""Dagsrapport: fokus först (NQ, ES, guld, silver och Mag7), sedan övrigt, som HTML-fil + notis.

Ordning: Kort sagt → Fokus (dagens handel och läget inför i morgon) → Dagens prognos mot utfall →
I morgon (kalender och signaler) → Övrigt i marknaden → Vill du läsa mer? (länkar till den omfattande
analysen, sammanfattningen och terminalen).

Körs från `cloud-run` när klockslaget i [schedule.daily_report] passerats en vardag och
dagens rapport inte redan skickats (jobs-tabellen "dagsrapport"). Kan också köras
direkt med `python main.py dagsrapport [--skicka]`.
"""
from __future__ import annotations

import logging
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd

from analysis.market_story import DISCLAIMER, _list, _local, _table, _text, build_market_analysis
from analysis.reports import STRAT, render_html, write_reports
from core.mailer import MailNotConfigured, send_mail
from core.notifier import notify

log = logging.getLogger(__name__)
JOB = "dagsrapport"


def daily_due(cfg, store, now: pd.Timestamp | None = None) -> bool:
    """True om dagens rapport ska skrivas: vardag, efter klockslaget och inte redan skickad i dag."""
    s = cfg.get_path("schedule.daily_report", {})
    if not s.get("enabled", True):
        return False
    tz = ZoneInfo(s.get("timezone", "Europe/Stockholm"))
    now = pd.Timestamp(now or pd.Timestamp.now(tz="UTC"))
    now = (now.tz_localize("UTC") if now.tzinfo is None else now).tz_convert(tz)
    if now.weekday() not in s.get("weekdays", [0, 1, 2, 3, 4]):
        return False
    target = now.normalize() + pd.Timedelta(hours=s.get("hour", 22), minutes=s.get("minute", 0))
    if now < target:
        return False
    with store.conn() as c:
        row = c.execute("SELECT last_run FROM jobs WHERE name=?", (JOB,)).fetchone()
    if not row or not row[0]:
        return True
    last = pd.Timestamp(row[0])
    last = (last.tz_localize("UTC") if last.tzinfo is None else last).tz_convert(tz)
    return last < target


def report_url(cfg, filename: str) -> str | None:
    base = (cfg.get_path("report.public_url", "") or "").rstrip("/")
    return f"{base}/reports/{filename}" if base else None


def build_daily(ctx, story: dict, now: pd.Timestamp | None = None) -> dict:
    """Dagsrapporten: fokusinstrumenten först, sedan övrigt och var man läser mer."""
    from analysis import forecast_check as fc
    from analysis.bias import assess_all, short_label, sv, svp
    from analysis.morning_report import FUT, INDEX_FUT, MAG7, MARKET, COLS, _fmt_row, _hm, day_label, _name, yesterday_rows
    store, uni, cfg = ctx.store, ctx.universe, ctx.config
    now = pd.Timestamp(now or pd.Timestamp.now(tz="UTC"))
    now = now.tz_localize("UTC") if now.tzinfo is None else now.tz_convert("UTC")
    day_ny = now.tz_convert("America/New_York").normalize().tz_localize(None)
    loc = _local(now)
    mag7 = list(cfg.get_path("news.focus_tickers", MAG7) or MAG7)
    focus = FUT + mag7
    kort, sections = [], []

    # Fokus: dagens handel + läget inför nästa handelsdag
    fut = yesterday_rows(store, uni, FUT, day_ny + pd.Timedelta(days=1))
    m7 = sorted(yesterday_rows(store, uni, mag7, day_ny + pd.Timedelta(days=1)), key=lambda x: -x["forandring"])
    stale = [x["namn"] for x in fut + m7 if pd.Timestamp(x["datum"]) < day_ny]
    cols = COLS
    res = assess_all(store, cfg, ctx.bus, focus, "dag", {s: _name(uni, s) for s in focus})
    lr = []
    for r in res:
        if r.get("saknas"):
            lr.append([fc.SHORT.get(r["ticker"], r["ticker"]), "saknas", "–", "–"])
            continue
        nv = r.get("nivaer", [])
        pick = [x for x in (next((l for l in nv if l["sida"] == "ovanför"), None),
                            next((l for l in nv if l["sida"] == "under"), None)) if x]
        lr.append([fc.SHORT.get(r["ticker"], r["ticker"]), short_label(r), r["sakerhet"],
                   " / ".join(f"{'↑' if l['sida'] == 'ovanför' else '↓'} {sv(l['pris'])}" for l in pick) or "–"])
    blocks = [_table(cols, [_fmt_row(x) for x in fut], "Terminerna: NQ, ES, guld och silver" + day_label(fut)),
              _table(cols, [_fmt_row(x) for x in m7], "Mag7, bäst först" + day_label(m7)),
              _table(["Instrument", "Läge", "Säkerhet", "Bevakade nivåer"], lr,
                     "Läget inför nästa handelsdag")]
    if stale:
        blocks.append(_text("Senaste dagsstapeln är äldre än i dag för: " + ", ".join(stale) + "."))
    sections.append({"id": "fokus", "rubrik": "Fokus: NQ, ES, guld, silver och Mag7", "block": blocks})
    if fut:
        kort.append("Terminerna i dag: " + ", ".join(f"{fc.SHORT.get(x['ticker'], x['ticker'])} {svp(x['forandring'])}"
                                                     for x in fut))
    if m7:
        kort.append(f"Mag7: {sum(x['forandring'] > 0 for x in m7)} av {len(m7)} steg; bäst {m7[0]['ticker']} "
                    f"{svp(m7[0]['forandring'])}, sämst {m7[-1]['ticker']} {svp(m7[-1]['forandring'])}")
    strong = [r for r in res if not r.get("saknas") and r["sakerhet"] in ("hög", "medel") and "NEUTRAL" not in r["lage"]]
    kort.append("Läget inför nästa handelsdag: " + ("; ".join(
        f"{fc.SHORT.get(r['ticker'], r['namn'])} {r['lage'].lower()} ({r['sakerhet']})" for r in strong[:4])
        if strong else "inget fokusinstrument har ett tydligt läge med medel eller hög säkerhet"))

    # Dagens prognos mot utfall (morgonanalysens läge)
    try:
        today = fc.trade_day(now)
        ps = fc.section(store, "dag", today if store.kv_get(f"prognos:dag:{today}") else None,
                        "Dagens prognos mot utfall", now)
        if ps:
            sections.append(ps)
            e = fc.evaluate(store, "dag", today, now)
            if e:
                kort.insert(0, "Morgonens prognos: " + fc.summary_line(e))
    except Exception as e:  # noqa: BLE001 – uppföljningen får inte stoppa rapporten
        log.warning("Prognos mot utfall misslyckades: %s", e)

    # I morgon: kalender och signaler för fokusinstrumenten
    from terminal.saudade import calendar
    cal = calendar(store, INDEX_FUT, now=now, days_back=0, days_ahead=3, mag7=mag7)
    nxt = loc.normalize() + pd.Timedelta(days=1)
    while nxt.weekday() >= 5:
        nxt += pd.Timedelta(days=1)
    lo, hi = nxt.timestamp(), (nxt + pd.Timedelta(days=1)).timestamp()
    ev = [r for r in cal["rader"] if r["status"] == "kommande" and lo <= r["t"] < hi and r["paverkan"] != "LOW"]
    evr = [[_hm(r["tid"]), r["handelse"], r["paverkan"], str(r.get("prognos") or "–"), str(r.get("tidigare") or "–")]
           for r in ev]
    rev = ctx.bus.latest("risk.review")
    act = [[fc.SHORT.get(s["ticker"], s["ticker"]), STRAT.get(s.get("strategi"), s.get("strategi", "–")), s.get("tidsram", "–"),
            s.get("status", "–"), s.get("slutligt_forslag") or s.get("action", "–")]
           for s in (rev.payload.get("signalgranskning", []) if rev else [])
           if s.get("ticker") in set(focus) and s.get("status") in ("NY SIGNAL", "BEVAKA")]
    sections.append({"id": "imorgon", "rubrik": f"Nästa handelsdag ({['måndag', 'tisdag', 'onsdag', 'torsdag', 'fredag'][nxt.weekday()]})",
                     "block": [_table(["Tid", "Händelse", "Påverkan", "Prognos", "Föregående"], evr, "USA-kalendern",
                                      saknas="Inga USA-siffror med hög eller medelhög påverkan."),
                               _table(["Instrument", "Strategi", "Tidsram", "Status", "Riskmanagerns förslag"], act[:10],
                                      "Signaler att bevaka", saknas="Inga nya signaler eller upplägg för fokusinstrumenten.")]})
    hi_ev = [r for r in ev if r["paverkan"] in ("HIGH", "HELGDAG") or r["kod"] == "RAPPORT"]
    if hi_ev:
        kort.append("Nästa handelsdag: " + "; ".join(f"{_hm(r['tid'])} {r['handelse']}" for r in hi_ev[:3]))
    if act:
        kort.append(f"{len(act)} signal(er) eller upplägg att bevaka för fokusinstrumenten")

    # Övrigt i marknaden
    mk = yesterday_rows(store, uni, [s for s, _ in MARKET] + ["^OMX"], day_ny + pd.Timedelta(days=1))
    names = {**dict(MARKET), "^OMX": "OMXS30"}
    for x in mk:
        x["namn"] = names.get(x["ticker"], x["namn"])
    n = story.get("notis", {})
    other = [x for x in n.get("atgarder", []) if not any(t.replace("=F", "") in x for t in focus)]
    sections.append({"id": "ovrigt", "rubrik": "Övrigt i marknaden", "block": [
        _table(cols, [_fmt_row(x) for x in mk], "Marknadsmått" + day_label(mk)),
        _list(n.get("drivkrafter", [])[:4], "Vad rörde marknaden"),
        _list(n.get("framat", [])[:4], "Framåt"),
        _list(other[:5], "Övriga åtgärder enligt systemet", "Inga åtgärder utanför fokusinstrumenten.")]})

    base = (cfg.get_path("report.public_url", "") or "").rstrip("/")
    day = f"{loc:%Y-%m-%d}"
    link = (lambda f: f"{base}/reports/{f}") if base else (lambda f: f)
    sections.append({"id": "mer", "rubrik": "Vill du läsa mer?", "block": [{"typ": "lankar", "text":
                     "Nivåer, strategier, säsong, historik, makro och jämförelser finns i den omfattande analysen:",
                     "lankar": [["Omfattande analys", link(f"analys_dag_{day}.html")],
                                ["Sammanfattning dag/vecka/månad", link(f"sammanfattning_{day}.html")],
                                *([["Terminalen (kräver kod)", base + "/"]] if base else [])]}]})
    sections.insert(0, {"id": "kort", "rubrik": "Kort sagt", "block": [{"typ": "kort", "punkter": kort}]})
    wd = ["måndag", "tisdag", "onsdag", "torsdag", "fredag", "lördag", "söndag"][loc.weekday()]
    return {"titel": f"Dagsrapport {day}", "skapad": now.isoformat(timespec="seconds"),
            "period_text": f"Fokus först: NQ, ES, guld, silver och Mag7 · {wd} {day}", "avsnitt": sections,
            "notis": kort}


def write_daily_report(ctx, send: bool = False, now: pd.Timestamp | None = None) -> dict:
    """Skriver dagsrapport_, analys_dag_ och sammanfattning_ÅÅÅÅ-MM-DD.html och skickar (om send)."""
    a = build_market_analysis(ctx.store, ctx.universe, ctx.bus, "dag", now=now)
    ctx.store.kv_set("analys:dag", a)
    day = pd.Timestamp(a["skapad"]).tz_convert("Europe/Stockholm").strftime("%Y-%m-%d")
    path = ctx.reports_dir / f"dagsrapport_{day}.html"
    ctx.reports_dir.mkdir(parents=True, exist_ok=True)
    d = build_daily(ctx, a, now)
    page = render_html(d, toc=False)
    path.write_text(page, encoding="utf-8")
    url = report_url(ctx.config, path.name)
    # båda rapportversionerna: omfattande analys + sammanfattning (notisen bygger på sammanfattningen)
    rep = write_reports(ctx, "dag", now=now)
    lines = [f"• {x}" for x in d["notis"]] + [""] + rep["notis"]
    res = {"fil": str(path), "analys": rep["analys"], "sammanfattning": rep["sammanfattning"],
           "skickad": False, "tecken_notis": rep["tecken_notis"], "url": url, "urls": rep["urls"]}
    if not send:
        return res
    sent = notify(ctx.config, f"Dagsrapport {day} – vad kan vi förvänta oss", lines, bullets=False)
    if sent:
        res.update(skickad=True, kanal=", ".join(sent))
    try:
        body = Path(rep["sammanfattning"]).read_text(encoding="utf-8")
        to = send_mail(ctx.config, f"📊 Dagsrapport {day}", body, "\n".join(lines),
                       attachments=[Path(rep["analys"]), Path(rep["sammanfattning"]), path])
        res.update(skickad=True, epost=to)
    except MailNotConfigured:
        pass
    except OSError as e:
        res["epost_fel"] = str(e)
    if res["skickad"]:
        ctx.store.job_done(JOB)
    else:
        res["fel"] = "varken ntfy eller e-post är konfigurerat"
    return res


__all__ = ["daily_due", "write_daily_report", "report_url", "DISCLAIMER", "JOB"]
