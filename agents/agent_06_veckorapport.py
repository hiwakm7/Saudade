"""Agent 06 – Veckorapportör.

Varje söndag kl. 10:00 (svensk tid) sammanställs veckans arbete från alla agenter och
skickas som e-post:
  * veckans marknadsutveckling för huvudinstrumenten
  * alla köp-/säljförslag under veckan och hur riskmanagern bedömde dem
  * nya räntebesked och makrosiffror som kommit under veckan
  * systemets drift: körningar, fel, upptid
  * senaste fullständiga rapporten från agent 00 (diagram inbäddade)
Rapporten sparas också som reports/veckorapport_ÅÅÅÅ-Vxx.html.
"""
from __future__ import annotations

import html
from collections import Counter
from pathlib import Path

import pandas as pd

from agents.agent_00_projektledare import (DISCLAIMER, build_sections, extra_sections, num,
                                           pct, render_html)
from analysis.market_data import close_of
from analysis.market_story import INTRO_CSS, blocks_html, build_market_analysis, intro_html
from analysis.reports import summary_notify_lines, write_reports
from core.base_agent import BaseAgent
from core.bus import (ANALYSIS, DATA_UPDATE, OPS_ERROR, OPS_HEALTH, RISK_REVIEW,
                      SIGNALS)
from core.mailer import MailNotConfigured, send_mail
from core.notifier import notify

WEEKLY_SENT = "weekly.sent"


def lage_html(lage: list[dict]) -> str:
    """Avsnittet "Köp- eller säljläge" överst i veckorapporten."""
    from analysis.bias import section
    return f"<style>{INTRO_CSS}</style>" + blocks_html({"avsnitt": [section(lage, "vecka")]})


class Agent06Veckorapport(BaseAgent):
    agent_id = "06"
    name = "Veckorapportör"
    role = "Sammanställer veckans arbete och mejlar det varje söndag 10:00"

    def step(self, send: bool = True) -> dict:
        now = pd.Timestamp.now(tz="Europe/Stockholm")
        since = (now - pd.Timedelta(days=7)).tz_convert("UTC").isoformat(timespec="seconds")
        week = f"{now.isocalendar().year}-V{now.isocalendar().week:02d}"

        weekly = self._weekly_summary(since)
        latest = {k: self.bus.latest(t) for k, t in (
            ("data", DATA_UPDATE), ("analys", ANALYSIS), ("signaler", SIGNALS),
            ("risk", RISK_REVIEW), ("drift", OPS_HEALTH))}
        sections = build_sections({k: (m.payload if m else {}) for k, m in latest.items()},
                                  {k: (m.ts if m else None) for k, m in latest.items()},
                                  extra_sections(self.store, self.bus))
        title = f"Veckorapport {week}"
        story = build_market_analysis(self.store, self.ctx.universe, self.bus, "vecka")
        self.store.kv_set("analys:vecka", story)
        rep = write_reports(self.ctx, "vecka")          # omfattande analys + sammanfattning (+ köp-/säljläge)
        lage = rep["_summary"].get("_lage") or []
        # först: tydligt köp-/säljläge per instrument med möjliga utfall och de nivåer vi bevakar
        prog = [x for x in rep["_full"]["avsnitt"] if str(x.get("id", "")).startswith("prognos")]
        intro = ((lage_html(lage) if lage else "") + (blocks_html({"avsnitt": prog}) if prog else "")
                 + intro_html(story) + self._intro_html(weekly))

        cid_map: dict = {}
        mail_html = render_html(title, sections, embed_images=False, cid_map=cid_map, intro=intro)
        file_html = render_html(title, sections, embed_images=True, intro=intro)
        path = self.ctx.reports_dir / f"veckorapport_{week}.html"
        path.write_text(file_html, encoding="utf-8")

        result = {"vecka": week, "fil": str(path), "skickad": False, "analys": rep["analys"],
                  "sammanfattning": rep["sammanfattning"], "urls": rep["urls"],
                  "forslag_under_veckan": len(weekly["forslag"])}
        if send:
            try:
                to = send_mail(self.cfg, f"📈 {title} – {weekly['rubrik']}", mail_html,
                               self._text(weekly, sections) + "\n\n" + "\n".join(rep["notis"]),
                               inline_images=cid_map,
                               attachments=[path, Path(rep["analys"]),
                                            Path(rep["sammanfattning"])])
                result.update(skickad=True, mottagare=to)
                self.send("*", WEEKLY_SENT, result)
            except (MailNotConfigured, OSError) as e:
                # i molnet blockeras ofta SMTP – skicka då sammanfattningen som push-notis i stället
                head = [f"Godkända förslag: {weekly['rubrik']} · Fel under veckan: {sum(weekly['fel'].values())}"]
                if weekly["basta"]:
                    head.insert(0, f"Bäst: {weekly['basta']['namn']} {weekly['basta']['vecka']:+.1%} · "
                                   f"Sämst: {weekly['samsta']['namn']} {weekly['samsta']['vecka']:+.1%}")
                # sammanfattningens nyckelpunkter + länkar till båda filerna (under 3 500 tecken totalt)
                lines = head + [""] + summary_notify_lines(rep["_summary"], rep["urls"],
                                                           limit=3500 - sum(len(x) + 1 for x in head) - 2)
                sent = notify(self.cfg, f"Veckorapport {week}", lines, bullets=False)
                if not sent:
                    result["fel"] = str(e)
                    raise
                result.update(skickad=True, kanal=", ".join(sent), notering=f"e-post ej möjlig: {e}")
                self.send("*", WEEKLY_SENT, result)
        return result

    # ------------------------------------------------------------------
    def _weekly_summary(self, since: str) -> dict:
        approved = list(reversed(self.bus.recent("signal.approved", since=since, limit=5000)))
        errors = self.bus.recent(OPS_ERROR, since=since, limit=1000)
        cycles = self.bus.count(SIGNALS, since)

        # förslag som passerade riskgranskningen under veckan (skickade som notiser)
        forslag = []
        for m in approved:
            r = m.payload
            forslag.append({"dag": pd.Timestamp(m.ts).tz_convert("Europe/Stockholm").strftime("%a %d/%m %H:%M"),
                            **{k: r.get(k) for k in ("ticker", "namn", "strategi", "tidsram", "ursprungligt_forslag",
                                                    "slutligt_forslag", "beslut", "entry", "stop", "mal")}})
        # alla strategiförslag (även de som stoppades) och hur det gick – från facit-journalen
        j = self.store.journal()
        week_j = j[pd.to_datetime(j["opened"], utc=True) >= pd.Timestamp(since)] if not j.empty else j
        stoppade = max(0, len(week_j) - len(forslag))

        # veckans utveckling för huvudinstrument
        perf = []
        for t, inst in self.ctx.universe.instruments.items():
            px = self.store.get_prices(t)
            if len(px) < 6:
                continue
            c = close_of(px)
            wk = c[c.index <= c.index[-1] - pd.Timedelta(days=7)]
            if wk.empty:
                continue
            perf.append({"namn": inst.get("name", t), "senaste": float(c.iloc[-1]),
                         "vecka": float(c.iloc[-1] / wk.iloc[-1] - 1)})

        # nya makrosiffror under veckan
        cutoff = (pd.Timestamp.today() - pd.Timedelta(days=7)).normalize()
        macro_new = []
        for m in self.store.list_series().itertuples():
            s = self.store.get_series(m.source, m.series_id)
            new = s[s.index >= cutoff]
            if len(s) > 1 and not new.empty and s.index.to_series().diff().median() > pd.Timedelta(days=20):
                macro_new.append(f"{m.name}: {new.iloc[-1]:.2f} ({new.index[-1]:%Y-%m})")
            if m.series_id in ("DFEDTARU", "SECBREPOEFF") and len(s) > 8:
                ch = s[s.index >= cutoff].iloc[-1] - s[s.index < cutoff].iloc[-1] if (s.index >= cutoff).any() else 0
                if abs(ch) >= 0.01:
                    macro_new.append(f"RÄNTEBESKED {m.name}: {ch:+.2f} %-enheter till {s.iloc[-1]:.2f} %")

        hb = self.store.get_heartbeats()
        err_by_agent = Counter(e.payload.get("agent", e.sender) for e in errors)
        best = max(perf, key=lambda p: p["vecka"]) if perf else None
        worst = min(perf, key=lambda p: p["vecka"]) if perf else None
        rubrik = (f"{sum(f['slutligt_forslag'] == 'KÖP' for f in forslag)} köp, "
                  f"{sum(f['slutligt_forslag'] == 'SÄLJ' for f in forslag)} sälj")
        closed = j[(j["status"] != "ÖPPEN") & (pd.to_datetime(j["closed"], utc=True, errors="coerce") >= pd.Timestamp(since))] \
            if not j.empty else j
        return {"forslag": forslag, "utveckling": sorted(perf, key=lambda p: -p["vecka"]),
                "stoppade_av_risk": stoppade,
                "facit_vecka": closed[["strategy", "ticker", "direction", "status", "r"]].to_dict("records") if not closed.empty else [],
                "makro_nytt": macro_new, "korningar": cycles, "fel": dict(err_by_agent),
                "agenter": hb.to_dict("records"), "basta": best, "samsta": worst, "rubrik": rubrik}

    def _intro_html(self, w: dict) -> str:
        e = html.escape
        H = ["<h2>Veckan i korthet</h2><ul>"]
        if w["basta"]:
            H.append(f"<li>Bäst: <b>{e(w['basta']['namn'])}</b> {pct(w['basta']['vecka'])} · "
                     f"Sämst: <b>{e(w['samsta']['namn'])}</b> {pct(w['samsta']['vecka'])}</li>")
        H.append(f"<li>Analyscykler körda: {w['korningar']} · Fel under veckan: {sum(w['fel'].values())}"
                 + (f" ({', '.join(f'agent {a}: {n}' for a, n in w['fel'].items())})" if w["fel"] else "") + "</li>")
        H += [f"<li>{e(x)}</li>" for x in w["makro_nytt"]]
        H.append("</ul>")
        if w["utveckling"]:
            H.append("<table><tr><th>Instrument</th><th>Kurs</th><th>Vecka</th></tr>" + "".join(
                f"<tr><td>{e(p['namn'])}</td><td class='n'>{num(p['senaste'])}</td><td class='n'>{pct(p['vecka'])}</td></tr>"
                for p in w["utveckling"]) + "</table>")
        H.append("<h2>Veckans godkända förslag</h2>")
        if w["forslag"]:
            H.append("<table><tr><th>Tid</th><th>Instrument</th><th>Strategi</th><th>Förslag</th><th>Entry / stopp / mål</th></tr>"
                     + "".join(f"<tr><td>{f['dag']}</td><td>{e(f['ticker'])} <small>{e(str(f['namn']))}</small></td>"
                               f"<td>{e(str(f.get('strategi')))} {e(str(f.get('tidsram') or ''))}</td>"
                               f"<td><span class='k {f['slutligt_forslag']}'>{f['slutligt_forslag']}</span></td>"
                               f"<td>{num(f.get('entry'), 4)} / {num(f.get('stop'), 4)} / {num(f.get('mal'), 4)}</td></tr>"
                               for f in w["forslag"][:150]) + "</table>")
        else:
            H.append("<p class='muted'>Inga förslag passerade riskgranskningen under veckan.</p>")
        H.append(f"<p class='muted'>Förslag som stoppades av riskmanagern: {w['stoppade_av_risk']}</p>")
        if w["facit_vecka"]:
            H.append("<h2>Facit – affärer som avslutades i veckan</h2><table><tr><th>Strategi</th><th>Instrument</th>"
                     "<th>Riktning</th><th>Utfall</th><th>R</th></tr>" + "".join(
                         f"<tr><td>{e(str(x['strategy']))}</td><td>{e(str(x['ticker']))}</td><td>{x['direction']}</td>"
                         f"<td>{x['status']}</td><td class='n'>{(x['r'] or 0):+.2f}</td></tr>" for x in w["facit_vecka"]) + "</table>")
        H.append("<h2>Senaste dagsrapporten</h2>")
        return "\n".join(H)

    @staticmethod
    def _text(w: dict, S: dict) -> str:
        L = [f"Veckorapport – {w['rubrik']}", ""]
        L += [f"{p['namn']}: {pct(p['vecka'])}" for p in w["utveckling"]]
        L += ["", "Godkända förslag under veckan:"] + [
            f"{f['dag']} {f['ticker']} [{f.get('strategi')}]: {f['slutligt_forslag']}" for f in w["forslag"][:50]]
        L += ["", f"Total risk just nu: {S['sammanfattning']['total_risk']}", "", DISCLAIMER]
        return "\n".join(L)
