"""Agent 00 – Projektledare.

Sammanställer det de andra agenterna rapporterar till en rapport:
  * reports/senaste_rapport.html  (skrivs över varje körning)
  * reports/rapport_ÅÅÅÅ-MM-DD.html + .md + .json (en per dag, sparas)
Rapporten visar förslagen EFTER riskgranskning (agent 01), inte råförslagen.
Avsnittet "Datafel" listar jobb/symboler som misslyckades, Yahoo-spärren och vilka reservkällor som användes.
Är Yahoo spärrat i mer än 2 körningar i rad skickas EN notis (inte vid varje körning).
"""
from __future__ import annotations

import base64
import html
import json
from pathlib import Path

import pandas as pd

from core.base_agent import BaseAgent
from core.bus import ANALYSIS, DATA_UPDATE, OPS_HEALTH, REPORT, RISK_REVIEW, SIGNALS
from core.notifier import notify
from data_sources.yahoo_guard import YahooGuard

VOLUME_ALERT, INSIDER_NEW, SIGNAL_APPROVED = "volume.alert", "insider.new", "signal.approved"

DISCLAIMER = ("Rapporten är framtagen automatiskt av ett analysverktyg och utgör inte finansiell "
              "rådgivning. Historisk avkastning är ingen garanti för framtida avkastning. "
              "Fatta egna beslut och kontrollera alltid uppgifterna.")


def pct(x, d=1):
    return "–" if x is None else f"{x * 100:+.{d}f} %"


def num(x, d=2):
    return "–" if x is None else f"{x:,.{d}f}".replace(",", " ")


class Agent00Projektledare(BaseAgent):
    agent_id = "00"
    name = "Projektledare"
    role = "Sammanställer rapporter från alla agenter"

    def step(self) -> dict:
        tillsyn = self._supervise()                       # kontrollera först att alla agenter gjort sitt jobb
        sent = self._notifications()                      # var 5:e minut
        if tillsyn.get("notis"):
            sent["tillsyn"] = tillsyn["notis"]
        yn = self._yahoo_block_notice()
        if yn:
            sent["yahoo_sparr"] = yn
        if not self.store.job_due("00:rapport", 1):       # full rapport en gång i timmen
            return {"notiser": sent}
        res = self._report()
        self.store.job_done("00:rapport")
        return {**res, "notiser": sent}

    # ------------------------------------------------------------ tillsyn
    def _supervise(self) -> dict:
        """Kontrollerar agenterna 02, 03, 05, 01 och 04 (se core/supervision.py) och larmar vid FEL/VARNING."""
        from agents.agent_04_drift import PIPELINE
        from core import supervision
        res = supervision.audit(self.ctx, [a for a in PIPELINE if a != self.agent_id])
        self.send("*", supervision.SUPERVISION, res,
                  severity="error" if res["status"] == "FEL" else "warning" if res["status"] == "VARNING" else "info")
        lines = supervision.to_notify(self.store, res) if self.cfg.get_path("notify.supervision", True) else []
        if lines:
            notify(self.cfg, f"Tillsyn: {res['antal_fel']} fel, {res['antal_varningar']} varningar", lines[:20])
        return {"status": res["status"], "notis": len(lines)}

    # ------------------------------------------------------------ notiser
    def _notifications(self) -> dict:
        n = self.cfg.get_path("notify", {})
        out = {}
        if n.get("volume_alerts", True):
            lines = []
            for m in self.bus.inbox("00", VOLUME_ALERT):
                for a in m.payload.get("larm", []):
                    chg = f", kurs {a['kursforandring']:+.1%}" if a.get("kursforandring") is not None else ""
                    lines.append(f"{a['ticker']} ({a['namn']}): {a['typ']} {a['ganger_normalt']}× normalt "
                                 f"({a['volym']:,.0f} mot {a.get('snitt', a.get('normalt')):,.0f}){chg}".replace(",", " "))
            if lines:
                notify(self.cfg, f"Ovanlig volym: {len(lines)} st", lines)
                out["volym"] = len(lines)
        if n.get("insider_alerts", True):
            lines = []
            for m in self.bus.inbox("00", INSIDER_NEW):
                for a in m.payload.get("affarer", []):
                    lim = n.get("insider_min_value_sek", 5e6) if a["valuta"] == "SEK" else n.get("insider_min_value_usd", 1e6)
                    if a["varde"] >= lim:
                        lines.append(f"{a['ticker']}: {a['typ']} av {a['person']} ({a['roll']}) – {a['antal']:,.0f} st à "
                                     f"{a['pris']:.2f} {a['valuta']} = {a['varde']/1e6:.1f} M {a['valuta']} ({a['datum']}, {a['kalla']})"
                                     .replace(",", " "))
            if lines:
                notify(self.cfg, f"Insynshandel: {len(lines)} större affärer", lines)
                out["insyn"] = len(lines)
        risk = self.bus.latest(RISK_REVIEW)
        lines = []
        for r in (risk.payload.get("signalgranskning", []) if risk else []):
            if r.get("status") != "NY SIGNAL" or r["slutligt_forslag"] not in ("KÖP", "SÄLJ"):
                continue
            if r.get("typ") == "scanner":     # strategi 3: samma bolag högst en notis per vecka
                key = f"notis:s3:{r['ticker']}:{r['slutligt_forslag']}"
                prev = self.store.kv_get(key)
                if prev and pd.Timestamp.now(tz="UTC") - pd.Timestamp(prev) < pd.Timedelta(days=7):
                    continue
            else:
                key = f"notis:sig:{r['ticker']}|{r.get('strategi')}|{r.get('tidsram')}|{r.get('signaltid') or r.get('entry')}"
                if self.store.kv_get(key):
                    continue
            self.store.kv_set(key, pd.Timestamp.now(tz="UTC").isoformat())
            # litet meddelande som veckorapporten och terminalen läser
            self.send("*", SIGNAL_APPROVED, {k: r.get(k) for k in (
                "ticker", "namn", "strategi", "tidsram", "ursprungligt_forslag", "slutligt_forslag", "beslut",
                "entry", "stop", "mal", "max_positionsstorlek", "signaltid")})
            lvl = f" entry {r['entry']:.6g}, stopp {r['stop']:.6g}, mål {r['mal']:.6g}" if r.get("stop") else ""
            inv = "; ".join(o["text"] for o in r["invandningar"] if o["niva"] != "NOTERING")[:200]
            lines.append(f"{r['slutligt_forslag']} {r['ticker']} [{r.get('strategi')} {r.get('tidsram') or ''}]{lvl}"
                         f", max position {r['max_positionsstorlek']:.1%}" + (f" – OBS: {inv}" if inv else ""))
        if lines and n.get("signal_alerts", True):
            notify(self.cfg, f"Nya signaler: {len(lines)}", lines, priority="high")
            out["signaler"] = len(lines)
        return out

    def _yahoo_block_notice(self) -> int | None:
        """Räknar körningar i rad med Yahoo spärrat; notis en gång när det blir fler än 2."""
        key, sent_key = "yahoo:spärrade_körningar", "yahoo:spärrnotis_skickad"
        guard = YahooGuard.from_config(self.store, self.cfg)
        if not guard.is_blocked():
            if self.store.kv_get(key):
                self.store.kv_set(key, 0)
                self.store.kv_set(sent_key, False)
            return None
        n = int(self.store.kv_get(key, 0) or 0) + 1
        self.store.kv_set(key, n)
        if n > 2 and not self.store.kv_get(sent_key):
            d = data_errors(self.store, self.bus)
            lines = [f"Yahoo har svarat 429 och varit spärrat {n} körningar i rad (nu till {guard.until_text()}).",
                     "Reservkällor: " + (", ".join(f"{k} ({v['kalla']})" for k, v in d["reservkallor"].items()) or "inga"),
                     "Utan reservkälla (gamla data): " + (", ".join(d["gamla"]) or "–"),
                     "Strategi 1-signaler med för gammal 5m-data avvisas av riskmanagern."]
            notify(self.cfg, "Yahoo spärrat – datan kan vara gammal", lines)
            self.store.kv_set(sent_key, True)
        return n

    # ------------------------------------------------------------ rapport
    def _report(self) -> dict:
        msgs = {k: self.bus.latest(t) for k, t in (
            ("data", DATA_UPDATE), ("analys", ANALYSIS), ("signaler", SIGNALS),
            ("risk", RISK_REVIEW), ("drift", OPS_HEALTH))}
        p = {k: (m.payload if m else {}) for k, m in msgs.items()}
        ts = {k: (m.ts if m else None) for k, m in msgs.items()}
        sections = build_sections(p, ts, extra_sections(self.store, self.bus))
        title = f"Investeringsrapport {pd.Timestamp.now(tz='Europe/Stockholm'):%Y-%m-%d %H:%M}"
        md = render_markdown(title, sections)
        page = render_html(title, sections, embed_images=True)

        out = self.ctx.reports_dir
        day = pd.Timestamp.now(tz="Europe/Stockholm").strftime("%Y-%m-%d")
        (out / f"rapport_{day}.md").write_text(md, encoding="utf-8")
        (out / f"rapport_{day}.html").write_text(page, encoding="utf-8")
        (out / "senaste_rapport.html").write_text(page, encoding="utf-8")
        summary = sections["sammanfattning"]
        (out / f"rapport_{day}.json").write_text(json.dumps(
            {"sammanfattning": summary, "forslag": sections["forslag"]}, ensure_ascii=False, indent=1,
            default=str), encoding="utf-8")
        self.store.add_report(str(out / f"rapport_{day}.html"), summary)
        self.send("*", REPORT, {"fil": str(out / f"rapport_{day}.html"), "sammanfattning": summary})
        return summary


# ====================================================================== innehåll
def data_errors(store, bus) -> dict:
    """Datafel från senaste datainsamlingen: misslyckade jobb/symboler, Yahoo-spärr och använda reservkällor."""
    m = bus.latest(DATA_UPDATE)
    p = m.payload if m else {}
    from core import source_health
    fel = [f"{e.get('typ')} {e.get('objekt')}: {e.get('fel')}" for e in p.get("fel", [])]
    gamla = sorted({t for lst in (p.get("gamla") or {}).values() for t in lst})
    groups = p.get("felsammanfattning") or source_health.summarize(p.get("fel", []))
    return {"tid": m.ts if m else None,
            "orsaker": [source_health.line(g) for g in groups],
            "pausade_domaner": p.get("pausade_domaner") or {},
            "historik_7d": source_health.history_summary(store),
            "yahoo": YahooGuard(store).status(),
            "reservkallor": p.get("reservkallor") or {},
            "gamla": gamla,
            "misslyckade": fel[:60], "antal_misslyckade": len(fel)}


def extra_sections(store, bus) -> dict:
    since = (pd.Timestamp.today() - pd.Timedelta(days=7)).strftime("%Y-%m-%d")
    ins = store.get_insider(since=since)
    vol = [a for m in bus.recent(VOLUME_ALERT, since=(pd.Timestamp.now(tz="UTC") - pd.Timedelta(days=2)).isoformat())
           for a in m.payload.get("larm", [])]
    j = store.journal()
    from core.supervision import SUPERVISION
    sup = bus.latest(SUPERVISION)
    return {"datafel": data_errors(store, bus),
            "tillsyn": sup.payload if sup else {},
            "insyn": ins.head(60).to_dict("records") if not ins.empty else [],
            "volymlarm": vol[:60],
            "facit": j.tail(40).to_dict("records") if not j.empty else []}


def build_sections(p: dict, ts: dict, extra: dict | None = None) -> dict:
    extra = extra or {}
    risk, sig, ana, drift = p["risk"], p["signaler"], p["analys"], p["drift"]
    reviews = risk.get("signalgranskning", [])
    by_key = {(s["ticker"], s.get("strategi"), s.get("tidsram")): s for s in sig.get("signals", [])}
    actionable = [r for r in reviews if r["slutligt_forslag"] in ("KÖP", "SÄLJ")]
    downgraded = [r for r in reviews if r["beslut"] in ("NEDGRADERAD", "AVVISAD")]
    instruments = ana.get("huvudinstrument", [])
    assets = ana.get("tillgangar", {})

    forslag = []
    for r in sorted(actionable, key=lambda r: (r["slutligt_forslag"], r["ticker"])):
        s = by_key.get((r["ticker"], r.get("strategi"), r.get("tidsram")), {})
        forslag.append({**r, "skal": s.get("skal", []), "senaste_kurs": s.get("senaste_kurs"),
                        "oos_sharpe": s.get("backtest_oos", {}).get("sharpe"),
                        "maxdd": s.get("backtest", {}).get("max_drawdown")})
    summary = {
        "total_risk": risk.get("total_risk", "OKÄND"),
        "strategi": sig.get("strategi"),
        "antal_kop": sum(r["slutligt_forslag"] == "KÖP" for r in actionable),
        "antal_salj": sum(r["slutligt_forslag"] == "SÄLJ" for r in actionable),
        "nedgraderade_av_risk": len(downgraded),
        "makroflaggor": risk.get("makroregim", {}).get("flaggor", []),
        "systemstatus": drift.get("status", "OKÄND"),
        "dataproblem": risk.get("antal_dataproblem", 0),
    }
    return {
        "sammanfattning": summary,
        "forslag": forslag,
        "nedgraderade": downgraded,
        "huvudinstrument": [{"ticker": t, **assets[t], "signal": _best_review(reviews, t)}
                            for t in instruments if t in assets],
        "bredd": ana.get("bredd", {}),
        "topplistor": ana.get("topplistor", {}),
        "makro": ana.get("makro", {}),
        "risk": risk,
        "strategi": {k: sig.get(k) for k in ("strategi", "beskrivning", "parametrar", "sammanfattning")},
        "drift": drift,
        "bevaka": [x for x in sig.get("signals", []) if x.get("status") == "BEVAKA"][:40],
        "strategioversikt": sig.get("oversikt", {}),
        "facit_sammanfattning": sig.get("facit", {}),
        **extra,
        "diagram": ana.get("diagram", []) + _backtest_charts(sig, ana),
        "tidsstamplar": ts,
    }


def _best_review(reviews: list[dict], t: str) -> dict | None:
    """Visar den viktigaste signalen för instrumentet: ny signal > öppen position > övrigt."""
    rank = {"NY SIGNAL": 0, "ÖPPEN POSITION": 1, "BEVAKA": 2}
    rs = [r for r in reviews if r["ticker"] == t]
    return min(rs, key=lambda r: rank.get(r.get("status"), 3)) if rs else None


def _backtest_charts(sig: dict, ana: dict) -> list[dict]:
    if not ana.get("diagram"):
        return []
    folder = Path(ana["diagram"][0]["fil"]).parent
    return [{"titel": f"Backtest {s['namn']}", "grupp": "backtest", "fil": str(f)}
            for s in sig.get("signals", []) if s.get("huvudinstrument")
            for f in [folder / f"backtest_{''.join(ch if ch.isalnum() else '_' for ch in s['ticker'])}.png"]
            if f.exists()]


# ====================================================================== markdown
def render_markdown(title: str, S: dict) -> str:
    s = S["sammanfattning"]
    L = [f"# {title}", "", "## Sammanfattning",
         f"- Total risk (agent 01): **{s['total_risk']}**",
         f"- Strategi: {s['strategi']}",
         f"- Förslag efter riskgranskning: {s['antal_kop']} köp, {s['antal_salj']} sälj "
         f"({s['nedgraderade_av_risk']} nedgraderade/avvisade)",
         f"- Systemstatus (agent 04): {s['systemstatus']}, dataproblem: {s['dataproblem']}"]
    for f in s["makroflaggor"]:
        L.append(f"- ⚠ {f}")
    L += ["", "## Förslag (efter riskgranskning)", ""]
    if S["forslag"]:
        L += ["| Ticker | Namn | Förslag | Max position | Kurs | OOS Sharpe | Invändningar |", "|---|---|---|---|---|---|---|"]
        for f in S["forslag"]:
            inv = "; ".join(o["text"] for o in f["invandningar"]) or "–"
            L.append(f"| {f['ticker']} | {f['namn']} | **{f['slutligt_forslag']}** | {f['max_positionsstorlek']:.1%} | "
                     f"{num(f['senaste_kurs'])} | {num(f['oos_sharpe'])} | {inv} |")
    else:
        L.append("Inga köp- eller säljförslag idag.")
    df = S.get("datafel") or {}
    if df.get("yahoo", {}).get("sparrad") or df.get("misslyckade") or df.get("reservkallor"):
        L += ["", "## Datafel"]
        if df["yahoo"].get("sparrad"):
            L.append(f"- Yahoo spärrad (429) till {df['yahoo']['sparrad_till_lokal']}")
        L += [f"- Reservkälla: {k} från {v['kalla']} ({v.get('orsak', '')})" for k, v in df.get("reservkallor", {}).items()]
        if df.get("gamla"):
            L.append(f"- Ingen reservkälla, gamla data: {', '.join(df['gamla'])}")
        L += [f"- {x}" for x in (df.get("orsaker") or df.get("misslyckade", []))[:15]]
    ti = S.get("tillsyn") or {}
    if ti:
        L += ["", f"## Tillsyn av agenterna: {ti.get('status')}"]
        L += [f"- [{f['niva']}] agent {f['agent']} ({f['kontroll']}): {f['text']}" for f in ti.get("fynd", [])[:40]] \
            or ["- Alla agenter körde, lyckades och lämnade rimliga resultat."]
    L += ["", "## Huvudinstrument", "", "| Instrument | Kurs | 1 mån | 12 mån | RSI | Läge |", "|---|---|---|---|---|---|"]
    for a in S["huvudinstrument"]:
        sg = a.get("signal") or {}
        L.append(f"| {a['namn']} | {num(a['senaste'])} | {pct(a['avk_1m'])} | {pct(a['avk_12m'])} | "
                 f"{num(a['rsi14'], 0)} | {sg.get('slutligt_forslag', 'indikator')} |")
    m = S["makro"]
    L += ["", "## Makro"]
    for k, v in m.get("inflation", {}).items():
        L.append(f"- {k}: {v['varde']} % ({v['datum']})")
    for bank, dec in m.get("rantebesked", {}).items():
        if dec:
            d = dec[-1]
            L.append(f"- Senaste räntebesked {bank}: {d['datum']} → {d['ny_ranta']} % ({d['forandring']:+.2f})")
    if m.get("usa_10y_2y") is not None:
        L.append(f"- USA räntekurva 10 år − 2 år: {m['usa_10y_2y']:+.2f} %-enheter")
    L += ["", "## Riskmanagerns kritik (djävulens advokat)"]
    L += [f"- {c}" for c in S["risk"].get("strategikritik", [])]
    L += [f"- [{f['niva']}] agent {f['agent']}: {f['text']}" for f in S["risk"].get("ramkontroll", [])]
    L += ["", "---", f"*{DISCLAIMER}*"]
    return "\n".join(L)


# ====================================================================== html
CSS = """
body{font-family:-apple-system,Segoe UI,Roboto,Helvetica,Arial,sans-serif;max-width:1050px;margin:24px auto;
padding:0 16px;color:#1d2330;line-height:1.45;font-size:14px}
h1{font-size:24px;margin-bottom:4px}h2{font-size:18px;margin-top:32px;border-bottom:1px solid #e3e6ec;padding-bottom:4px}
table{border-collapse:collapse;width:100%;margin:8px 0}th,td{padding:6px 8px;border-bottom:1px solid #eceef2;text-align:left;vertical-align:top}
th{background:#f6f7f9;font-weight:600}td.n{text-align:right;font-variant-numeric:tabular-nums}
.k{display:inline-block;padding:2px 8px;border-radius:10px;font-weight:600;font-size:12px}
.KÖP{background:#e3f4ea;color:#1c7a45}.SÄLJ{background:#fbe6e6;color:#b42d2d}.BEHÅLL{background:#eef0f4;color:#4a5160}
.cards{display:flex;gap:12px;flex-wrap:wrap}.card{flex:1;min-width:150px;background:#f6f7f9;border-radius:8px;padding:10px 12px}
.card b{display:block;font-size:20px}.HÖG{color:#b42d2d}.MEDEL{color:#b26b00}.LÅG{color:#1c7a45}
.warn{background:#fff6e5;border-left:3px solid #e8a33a;padding:6px 10px;margin:4px 0}
img{max-width:100%;border:1px solid #eceef2;border-radius:6px;margin:6px 0}.grid{display:grid;grid-template-columns:1fr 1fr;gap:10px}
small,.muted{color:#6b7280}ul{margin:4px 0}
"""


def _img(path: str, embed: bool, cid_map: dict | None = None) -> str:
    p = Path(path)
    if cid_map is not None:
        cid = f"img{len(cid_map)}"
        cid_map[cid] = p
        return f'<img src="cid:{cid}" alt="{html.escape(p.stem)}">'
    if embed and p.exists():
        from analysis.charts import png_data_uri
        return f'<img src="{png_data_uri(p)}" alt="{html.escape(p.stem)}">'
    return f'<img src="diagram/{p.name}" alt="{html.escape(p.stem)}">'


def render_html(title: str, S: dict, embed_images: bool = True, cid_map: dict | None = None,
                intro: str = "") -> str:
    e = html.escape
    s = S["sammanfattning"]
    H = [f"<!DOCTYPE html><html lang='sv'><head><meta charset='utf-8'><title>{e(title)}</title>"
         f"<style>{CSS}</style></head><body><h1>{e(title)}</h1>", intro]
    H.append("<div class='cards'>"
             f"<div class='card'>Total risk<b class='{s['total_risk']}'>{e(s['total_risk'])}</b></div>"
             f"<div class='card'>Köpförslag<b>{s['antal_kop']}</b></div>"
             f"<div class='card'>Säljförslag<b>{s['antal_salj']}</b></div>"
             f"<div class='card'>Stoppade av risk<b>{s['nedgraderade_av_risk']}</b></div>"
             f"<div class='card'>System<b>{e(str(s['systemstatus']))}</b></div></div>")
    for f in s["makroflaggor"]:
        H.append(f"<div class='warn'>⚠ {e(f)}</div>")

    H.append("<h2>Förslag efter riskgranskning</h2>")
    if S["forslag"]:
        H.append("<table><tr><th>Instrument</th><th>Förslag</th><th>Strategi</th><th>Entry / stopp / mål</th>"
                 "<th>Max position</th><th>Skäl</th><th>Riskmanagerns invändningar</th></tr>")
        for f in S["forslag"]:
            inv = "".join(f"<li>{e(o['text'])}</li>" for o in f["invandningar"]) or "–"
            why = "".join(f"<li>{e(x)}</li>" for x in f["skal"]) or "–"
            lv = (f"{num(f.get('entry'), 4)} / {num(f.get('stop'), 4)} / {num(f.get('mal'), 4)}"
                  if f.get("stop") else num(f.get("senaste_kurs")))
            H.append(f"<tr><td><b>{e(f['ticker'])}</b><br><small>{e(str(f['namn']))}</small></td>"
                     f"<td><span class='k {f['slutligt_forslag']}'>{f['slutligt_forslag']}</span></td>"
                     f"<td>{e(str(f.get('strategi') or ''))}<br><small>{e(str(f.get('tidsram') or ''))}</small></td>"
                     f"<td class='n'>{lv}</td><td class='n'>{f['max_positionsstorlek']:.1%}</td>"
                     f"<td><ul>{why}</ul></td><td><ul>{inv}</ul></td></tr>")
        H.append("</table>")
    else:
        H.append("<p class='muted'>Inga köp- eller säljförslag passerade riskgranskningen.</p>")
    if S["nedgraderade"]:
        H.append(f"<details><summary>{len(S['nedgraderade'])} förslag stoppades eller nedgraderades av agent 01</summary><table>"
                 "<tr><th>Instrument</th><th>Ursprungligt</th><th>Beslut</th><th>Skäl</th></tr>")
        for r in S["nedgraderade"][:100]:
            why = "; ".join(o["text"] for o in r["invandningar"] if o["niva"] != "NOTERING")
            H.append(f"<tr><td>{e(r['ticker'])}</td><td>{r['ursprungligt_forslag']}</td><td>{r['beslut']}</td><td>{e(why)}</td></tr>")
        H.append("</table></details>")

    df = S.get("datafel") or {}
    if df.get("yahoo", {}).get("sparrad") or df.get("misslyckade") or df.get("reservkallor"):
        H.append("<h2>Datafel</h2>")
        if df["yahoo"].get("sparrad"):
            H.append(f"<div class='warn'>Yahoo svarade 429 och är spärrat till {e(str(df['yahoo']['sparrad_till_lokal']))} – "
                     "reservkällor används där de finns.</div>")
        if df.get("reservkallor"):
            H.append("<p><b>Reservkällor:</b> " + ", ".join(f"{e(k)} ({e(v['kalla'])})" for k, v in df["reservkallor"].items()) + "</p>")
        if df.get("gamla"):
            H.append(f"<p><b>Ingen reservkälla – gamla data:</b> {e(', '.join(df['gamla']))}</p>")
        if df.get("orsaker"):
            H.append("<p><b>Orsak och åtgärd:</b></p><ul>" + "".join(f"<li>{e(x)}</li>" for x in df["orsaker"][:15]) + "</ul>")
        hist = (df.get("historik_7d") or {}).get("per_kalla") or {}
        if hist:
            H.append("<p><b>Senaste 7 dagarna:</b> " + "; ".join(
                f"{e(k)} {v['antal']} st ({v['dagar']} dagar)" for k, v in list(hist.items())[:8]) + "</p>")
        if df.get("misslyckade"):
            H.append("<details><summary>" + f"Detaljer: {df['antal_misslyckade']} misslyckade jobb/symboler</summary><ul>"
                     + "".join(f"<li><small>{e(x)}</small></li>" for x in df["misslyckade"][:60]) + "</ul></details>")
    ti = S.get("tillsyn") or {}
    if ti:
        H.append(f"<h2>Tillsyn av agenterna: {e(str(ti.get('status')))}</h2>")
        if ti.get("fynd"):
            H.append("<ul>" + "".join(f"<li><b>{e(f['niva'])}</b> agent {e(f['agent'])} ({e(f['kontroll'])}): "
                                      f"{e(f['text'])}</li>" for f in ti["fynd"][:40]) + "</ul>")
        else:
            H.append("<p>Alla agenter körde, lyckades och lämnade rimliga resultat.</p>")
    H.append("<h2>Huvudinstrument</h2><table><tr><th>Instrument</th><th>Kurs</th><th>1 dag</th><th>1 mån</th>"
             "<th>12 mån</th><th>RSI</th><th>Vol 20d</th><th>3 mån intervall (5–95 %)</th><th>Läge</th></tr>")
    for a in S["huvudinstrument"]:
        sg = a.get("signal")
        lage = f"<span class='k {sg['slutligt_forslag']}'>{sg['slutligt_forslag']}</span>" if sg else "<small>indikator</small>"
        cone = a.get("kursintervall_3m") or {}
        H.append(f"<tr><td>{e(a['namn'])}</td><td class='n'>{num(a['senaste'])}</td><td class='n'>{pct(a['avk_1d'])}</td>"
                 f"<td class='n'>{pct(a['avk_1m'])}</td><td class='n'>{pct(a['avk_12m'])}</td><td class='n'>{num(a['rsi14'], 0)}</td>"
                 f"<td class='n'>{pct(a['vol_20d'], 0)}</td><td class='n'>{num(cone.get('p05'))} – {num(cone.get('p95'))}</td><td>{lage}</td></tr>")
    H.append("</table>")

    if S.get("bevaka"):
        H.append("<h2>Bevakning – setups som väntar på trigger</h2><table><tr><th>Instrument</th><th>Strategi</th>"
                 "<th>Riktning</th><th>Detaljer</th></tr>")
        for b in S["bevaka"]:
            H.append(f"<tr><td>{e(b['ticker'])}</td><td>{e(str(b.get('strategi')))} {e(str(b.get('tidsram') or ''))}</td>"
                     f"<td>{e(str(b.get('lage')))}</td><td><small>{e('; '.join(b.get('skal', [])))[:300]}</small></td></tr>")
        H.append("</table>")
    if S.get("volymlarm"):
        H.append("<h2>Ovanlig volym (senaste 2 dygnen)</h2><table><tr><th>Ticker</th><th>Typ</th><th>× normalt</th><th>Volym</th></tr>")
        for a in S["volymlarm"]:
            H.append(f"<tr><td>{e(a['ticker'])} <small>{e(str(a['namn']))}</small></td><td>{e(a['typ'])}</td>"
                     f"<td class='n'>{a['ganger_normalt']}</td><td class='n'>{num(a['volym'], 0)}</td></tr>")
        H.append("</table>")
    if S.get("insyn"):
        H.append("<h2>Insynshandel senaste 7 dagarna (SEC Form 4 + Finansinspektionen)</h2><table><tr><th>Datum</th>"
                 "<th>Ticker</th><th>Person</th><th>Typ</th><th>Antal</th><th>Pris</th><th>Värde</th></tr>")
        for a in S["insyn"]:
            H.append(f"<tr><td>{a['datum']}</td><td>{e(a['ticker'])}</td><td>{e(str(a['person']))}<br><small>{e(str(a['roll']))}</small></td>"
                     f"<td><span class='k {'KÖP' if a['typ'] == 'KÖP' else 'SÄLJ'}'>{a['typ']}</span></td>"
                     f"<td class='n'>{num(a['antal'], 0)}</td><td class='n'>{num(a['pris'])}</td>"
                     f"<td class='n'>{num(a['varde'] / 1e6, 2)} M {e(str(a['valuta']))}</td></tr>")
        H.append("</table>")
    fs = S.get("facit_sammanfattning") or {}
    if fs.get("per_strategi") or S.get("facit"):
        H.append(f"<h2>Facit – hur förslagen faktiskt gick</h2><p>Öppna: {fs.get('oppna', 0)}</p><table>"
                 "<tr><th>Strategi</th><th>Stängda</th><th>Träffsäkerhet</th><th>Snitt R</th><th>Total R</th></tr>")
        for name, v in fs.get("per_strategi", {}).items():
            H.append(f"<tr><td>{e(name)}</td><td class='n'>{v['stangda']}</td><td class='n'>{v['traffsakerhet']:.0%}</td>"
                     f"<td class='n'>{v['snitt_r']:+.2f}</td><td class='n'>{v['total_r']:+.1f}</td></tr>")
        H.append("</table>")
    if S["bredd"]:
        H.append("<h2>Marknadsbredd</h2><table><tr><th>Index</th><th>Bolag</th><th>Andel över SMA200</th><th>Median 1 mån</th></tr>")
        for idx, b in S["bredd"].items():
            H.append(f"<tr><td>{e(idx)}</td><td class='n'>{b['antal']}</td><td class='n'>{b['andel_over_sma200']:.0%}</td>"
                     f"<td class='n'>{pct(b['median_avk_1m'])}</td></tr>")
        H.append("</table>")
    tl = S["topplistor"]
    if tl.get("basta_momentum_3m"):
        H.append("<div class='grid'>")
        for key, label in (("basta_momentum_3m", "Starkast 3 mån"), ("samsta_momentum_3m", "Svagast 3 mån")):
            H.append(f"<div><b>{label}</b><table>" + "".join(
                f"<tr><td>{e(x['ticker'])}</td><td>{e(str(x['namn']))}</td><td class='n'>{pct(x['avk_3m'])}</td></tr>"
                for x in tl[key]) + "</table></div>")
        H.append("</div>")

    m = S["makro"]
    H.append("<h2>Makro</h2><table><tr><th>Serie</th><th>Senaste</th><th>Datum</th><th>Förändring 1 år</th></tr>")
    for sid, v in m.get("senaste", {}).items():
        ch = v.get("forandring_1ar")
        H.append(f"<tr><td>{e(v['namn'])}</td><td class='n'>{num(v['varde'])}</td><td>{v['datum']}</td>"
                 f"<td class='n'>{'–' if ch is None else f'{ch:+.2f}'}</td></tr>")
    H.append("</table>")
    for k, v in m.get("inflation", {}).items():
        H.append(f"<div>Inflation {e(k)}: <b>{v['varde']} %</b> <small>({v['datum']})</small></div>")
    for k in ("realranta_usa", "realranta_sverige"):
        if m.get(k) is not None:
            H.append(f"<div>{'Realränta USA' if 'usa' in k else 'Realränta Sverige'}: <b>{m[k]:+.2f} %</b></div>")
    for bank, dec in m.get("rantebesked", {}).items():
        if dec:
            H.append(f"<p><b>Räntebesked {e(bank)}</b> (senaste {min(len(dec), 6)}): " + ", ".join(
                f"{d['datum']}: {d['ny_ranta']} % ({d['forandring']:+.2f})" for d in dec[-6:]) + "</p>")
    if m.get("prognoser"):
        H.append("<p><b>Prognoser 6 mån</b> <small>(dämpad Holt-modell, 80 % intervall – osäkra, se diagram)</small></p><ul>")
        for label, fc in m["prognoser"].items():
            last = fc[-1]
            H.append(f"<li>{e(label)}: {last['prognos']} ({last['lag_80']} – {last['hog_80']}) i {last['manad']}</li>")
        H.append("</ul>")

    if S["diagram"]:
        H.append("<h2>Diagram</h2><div class='grid'>")
        for d in S["diagram"]:
            H.append(f"<div><small>{e(d['titel'])}</small>{_img(d['fil'], embed_images, cid_map)}</div>")
        H.append("</div>")

    r = S["risk"]
    H.append("<h2>Riskmanagerns granskning (agent 01)</h2>")
    for c in r.get("strategikritik", []):
        H.append(f"<div class='warn'>{e(c)}</div>")
    items = r.get("ramkontroll", []) + r.get("datakvalitet", [])[:40]
    if items:
        H.append("<table><tr><th>Nivå</th><th>Agent</th><th>Observation</th></tr>" + "".join(
            f"<tr><td>{x['niva']}</td><td>{x['agent']}</td><td>{e(x['text'])}</td></tr>" for x in items) + "</table>")

    st = S["strategi"]
    H.append(f"<h2>Strategi (agent 05)</h2><p><b>{e(str(st.get('strategi')))}</b> – {e(str(st.get('beskrivning') or ''))}<br>"
             f"<small>Parametrar: {e(json.dumps(st.get('parametrar'), ensure_ascii=False))} · "
             f"{e(json.dumps(st.get('sammanfattning'), ensure_ascii=False))}</small></p>")
    d = S["drift"]
    if d:
        H.append("<h2>Systemhälsa (agent 04)</h2><table><tr><th>Agent</th><th>Status</th><th>Senast OK</th><th>Fel i rad</th><th>Senaste fel</th></tr>")
        for a in d.get("agenter", []):
            H.append(f"<tr><td>{e(a['agent'])}</td><td>{e(str(a['status']))}</td><td>{e(str(a['last_ok']))}</td>"
                     f"<td class='n'>{a['consecutive_failures']}</td><td><small>{e(str(a.get('last_error') or ''))[:200]}</small></td></tr>")
        H.append("</table>")
        for w in d.get("varningar", []):
            H.append(f"<div class='warn'>{e(w)}</div>")
    H.append(f"<hr><p class='muted'><small>{e(DISCLAIMER)}</small></p></body></html>")
    return "\n".join(H)
