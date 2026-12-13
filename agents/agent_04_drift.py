"""Agent 04 – Drift & underhåll.

* Schemaläggare: kör agenterna i rätt ordning (02 → 03 → 05 → 01 → 04 → 00) dygnet runt,
  var och en enligt sitt intervall, samt agent 06 varje söndag 10:00.
* Felhantering: omförsök med växande väntetid, "kretsbrytare" som pausar en agent som
  fallerar gång på gång, larm via webhook och/eller e-post.
* Underhåll: kontrollerar hjärtslag, databasens integritet, diskutrymme, rensar gamla
  meddelanden och kör VACUUM en gång per vecka.
Om hela processen dör startas den om av systemd/Docker (se deploy/).
"""
from __future__ import annotations

import logging
import shutil
import signal
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pandas as pd
import requests

from core.base_agent import BaseAgent, Context
from core.bus import OPS_ERROR, OPS_HEALTH
from core.mailer import MailNotConfigured, send_mail
from core.storage import utcnow

PIPELINE = ["02", "03", "05", "01", "04", "00"]
log = logging.getLogger("agent.04")


class Agent04Drift(BaseAgent):
    agent_id = "04"
    name = "Drift & underhåll"
    role = "Håller systemet igång dygnet runt"

    def step(self) -> dict:
        warnings: list[str] = []
        intervals = self.cfg.get_path("ops.intervals_seconds", {})
        hb = self.store.get_heartbeats()
        # Jämför mot senaste körningen, inte klockan: i molnet körs agenterna bara vid schemalagda körningar
        # (inte på nätter/helger), så "ingen körning sedan i går kväll" är normalt och inget fel.
        runs = [pd.Timestamp(x) for x in hb["last_run"].dropna()] if len(hb) else []
        now = pd.Timestamp.now(tz="UTC")
        ref = max(runs) if runs else now
        later = set(PIPELINE[PIPELINE.index(self.agent_id) + 1:]) | {self.agent_id} if self.agent_id in PIPELINE else {self.agent_id}
        for r in hb.itertuples():
            if r.agent in later:                      # körs efter 04 i samma körning (00) eller är 04 själv
                continue
            limit = 3 * intervals.get(r.agent, 3600) if r.agent != "06" else 8 * 86400
            if r.last_ok and (ref - pd.Timestamp(r.last_ok)).total_seconds() > limit:
                warnings.append(f"Agent {r.agent} har inte lyckats sedan {r.last_ok}")
            if r.consecutive_failures >= 2:
                warnings.append(f"Agent {r.agent} har misslyckats {r.consecutive_failures} gånger i rad: {r.last_error}")

        # databas och disk
        with self.store.conn() as c:
            integrity = c.execute("PRAGMA quick_check").fetchone()[0]
        if integrity != "ok":
            warnings.append(f"Databasens integritetskontroll: {integrity}")
        free_mb = shutil.disk_usage(self.store.db_path.parent).free / 1e6
        if free_mb < self.cfg.get_path("ops.min_free_disk_mb", 500):
            warnings.append(f"Lite diskutrymme kvar: {free_mb:.0f} MB")

        # städning
        keep = self.cfg.get_path("ops.keep_messages_days", 30)
        heavy = ["data.update", "analysis.report", "signal.proposal", "risk.review", "ops.health", "report.published"]
        pruned = self.bus.prune((now - pd.Timedelta(days=2)).isoformat(), heavy)       # stora ögonblicksbilder
        pruned += self.bus.prune((now - pd.Timedelta(days=keep)).isoformat())          # allt annat
        with self.store.conn() as c:
            c.execute("DELETE FROM kv WHERE ts < ? AND (key LIKE 'vol:%' OR key LIKE 'notis:%')",
                      ((now - pd.Timedelta(days=keep)).isoformat(),))
            keep5 = int(self.cfg.get_path("history.intraday_keep_days", 365))
            c.execute("DELETE FROM bars WHERE interval='5m' AND ts < ?",
                      ((now - pd.Timedelta(days=keep5)).strftime("%Y-%m-%dT%H:%M:%SZ"),))
        if self.store.job_due("vacuum", 24 * 7):
            with self.store.conn() as c:
                c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            import sqlite3
            con = sqlite3.connect(self.store.db_path)
            con.execute("VACUUM")
            con.close()
            self.store.job_done("vacuum")
        errors_24h = len(self.bus.recent(OPS_ERROR, since=(now - pd.Timedelta(hours=24)).isoformat()))

        status = "OK" if not warnings else "VARNING"
        payload = {"status": status, "varningar": warnings, "fel_senaste_24h": errors_24h,
                   "ledigt_disk_mb": round(free_mb), "rensade_meddelanden": pruned,
                   "databas": integrity, "agenter": hb.fillna("").to_dict("records")}
        self.send("00", OPS_HEALTH, payload, severity="warning" if warnings else "info")
        return {"status": status, "varningar": len(warnings), "fel_24h": errors_24h}


# ====================================================================== schemaläggare
class Supervisor:
    """Kör hela systemet dygnet runt. Startas med:  python main.py daemon"""

    def __init__(self, ctx: Context, agents: dict):
        self.ctx, self.agents = ctx, agents
        self.cfg = ctx.config
        self.intervals = self.cfg.get_path("ops.intervals_seconds", {})
        self.next_run: dict[str, float] = {a: 0.0 for a in PIPELINE}
        self.circuit_until: dict[str, float] = {}
        self.running = True
        self.last_alert: dict[str, float] = {}

    # --------------------------------------------------------------
    def stop(self, *_):
        log.info("Stoppsignal mottagen – avslutar efter pågående agent")
        self.running = False

    def run_forever(self):
        signal.signal(signal.SIGTERM, self.stop)
        signal.signal(signal.SIGINT, self.stop)
        sleep = self.cfg.get_path("ops.loop_sleep_seconds", 30)
        log.info("Agent 04 startar dygnet-runt-drift. Agenter: %s + 06 (veckorapport)", PIPELINE)
        while self.running:
            try:
                self.tick()
            except Exception as e:  # noqa: BLE001 – schemaläggaren får aldrig dö
                log.exception("Oväntat fel i schemaläggaren: %s", e)
                self.alert(f"Oväntat fel i schemaläggaren: {e}")
            for _ in range(int(sleep)):
                if not self.running:
                    break
                time.sleep(1)
        log.info("Drift avslutad")

    def tick(self):
        now = time.time()
        for aid in PIPELINE:
            if not self.running:
                return
            if now < self.next_run.get(aid, 0) or now < self.circuit_until.get(aid, 0):
                continue
            self.run_with_retry(aid)
            self.next_run[aid] = time.time() + self.intervals.get(aid, 3600)
        if self.weekly_due():
            if self.run_with_retry("06"):
                self.ctx.store.job_done("veckorapport")

    # --------------------------------------------------------------
    def run_with_retry(self, aid: str) -> bool:
        retries = self.cfg.get_path("ops.max_retries", 3)
        base = self.cfg.get_path("ops.backoff_base_seconds", 30)
        for attempt in range(retries + 1):
            res = self.agents[aid](self.ctx).run()
            if res.ok:
                return True
            if attempt < retries and self.running:
                wait = base * 2 ** attempt
                log.warning("Agent %s misslyckades (%s). Nytt försök om %ss", aid, res.error, wait)
                time.sleep(wait)
        fails = self._failures(aid)
        if fails >= self.cfg.get_path("ops.circuit_breaker_failures", 5):
            cool = self.cfg.get_path("ops.circuit_cooldown_seconds", 1800)
            self.circuit_until[aid] = time.time() + cool
            self.alert(f"Agent {aid} har misslyckats {fails} gånger i rad och pausas {cool // 60} min. "
                       f"Senaste fel: {res.error}")
        return False

    def _failures(self, aid: str) -> int:
        hb = self.ctx.store.get_heartbeats()
        row = hb[hb.agent == aid]
        return int(row.consecutive_failures.iloc[0]) if not row.empty else 0

    # --------------------------------------------------------------
    def weekly_due(self, now: datetime | None = None) -> bool:
        w = self.cfg.get_path("schedule.weekly_report", {})
        if not w.get("enabled", True):
            return False
        tz = ZoneInfo(w.get("timezone", "Europe/Stockholm"))
        now = now or datetime.now(tz)
        target = now.replace(hour=w.get("hour", 10), minute=w.get("minute", 0), second=0, microsecond=0)
        target -= timedelta(days=(now.weekday() - w.get("weekday", 6)) % 7)   # senaste söndag 10:00
        if target > now:
            target -= timedelta(days=7)
        if now - target > timedelta(hours=w.get("catch_up_hours", 24)):
            return False                       # för sent – vänta till nästa vecka
        with self.ctx.store.conn() as c:
            r = c.execute("SELECT last_run FROM jobs WHERE name='veckorapport'").fetchone()
        last = pd.Timestamp(r[0]).to_pydatetime() if r and r[0] else None
        return last is None or last < target.astimezone(last.tzinfo)

    def alert(self, text: str):
        key = text[:60]
        if time.time() - self.last_alert.get(key, 0) < 3600:   # max ett larm per timme och typ
            return
        self.last_alert[key] = time.time()
        log.error("LARM: %s", text)
        url = self.cfg.get_path("ops.alert_webhook", "")
        if url:
            try:
                requests.post(url, json={"text": f"[Investeringsagenter] {text}",
                                         "content": f"[Investeringsagenter] {text}"}, timeout=15)
            except requests.RequestException as e:
                log.warning("Kunde inte skicka webhook-larm: %s", e)
        if self.cfg.get_path("ops.alert_email", False):
            try:
                send_mail(self.cfg, "⚠ Larm från investeringsagenterna",
                          f"<p>{text}</p><p><small>{utcnow()}</small></p>", text)
            except (MailNotConfigured, OSError) as e:
                log.warning("Kunde inte skicka larm via e-post: %s", e)
