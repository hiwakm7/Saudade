"""Dagsrapport: marknadsanalysen (period "dag") som HTML-fil + notis.

Körs från `cloud-run` när klockslaget i [schedule.daily_report] passerats en vardag och
dagens rapport inte redan skickats (jobs-tabellen "dagsrapport"). Kan också köras
direkt med `python main.py dagsrapport [--skicka]`.
"""
from __future__ import annotations

import logging
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd

from analysis.market_story import DISCLAIMER, build_market_analysis, render_report_html
from analysis.reports import write_reports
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


def write_daily_report(ctx, send: bool = False, now: pd.Timestamp | None = None) -> dict:
    """Skriver dagsrapport_, analys_dag_ och sammanfattning_ÅÅÅÅ-MM-DD.html och skickar (om send)."""
    a = build_market_analysis(ctx.store, ctx.universe, ctx.bus, "dag", now=now)
    ctx.store.kv_set("analys:dag", a)
    day = pd.Timestamp(a["skapad"]).tz_convert("Europe/Stockholm").strftime("%Y-%m-%d")
    path = ctx.reports_dir / f"dagsrapport_{day}.html"
    page = render_report_html(a)
    path.write_text(page, encoding="utf-8")
    url = report_url(ctx.config, path.name)
    # båda rapportversionerna: omfattande analys + sammanfattning (notisen bygger på sammanfattningen)
    rep = write_reports(ctx, "dag", now=now)
    lines = rep["notis"]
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
