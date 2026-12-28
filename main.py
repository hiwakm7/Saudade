"""Investeringsagenter – startpunkt.

    python main.py run                 # en hel cykel: 02 → 03 → 05 → 01 → 04 → 00
    python main.py daemon              # dygnet runt (agent 04 schemalägger, veckomejl söndag 10:00)
    python main.py agent 05            # kör en enskild agent
    python main.py veckorapport        # bygg veckorapporten nu (skickar mejl om --skicka)
    python main.py dagsrapport         # bygg dagens marknadsanalys nu (skickar notis/mejl om --skicka)
    python main.py morgonrapport       # morgonanalysen: gårdagen, natten, missade nyheter, dagen (--skicka = notis)
    python main.py testmejl            # kontrollera e-postinställningarna
    python main.py status              # visa agenternas hälsa
    python main.py kontroll            # testa alla API:er och inställningar
    python main.py terminal            # öppna terminalen på http://localhost:8050
    python main.py daemon --terminal   # agenterna dygnet runt + terminalen
    python main.py cloud-run           # EN körning i Claude Code i molnet (hämtar/sparar tillstånd på grenen data-state)
    python main.py export-terminal     # terminalen som fristående fil: site/index.html
    python main.py outlook-status      # filer i outlooks/inkorg som inte importerats
    python main.py outlook-import F    # validera och importera vyer (JSON, se outlooks/INSTRUKTION.md)
    Lägg till --demo för syntetisk data utan nätverk. Demoläget använder data/demo.db, reports_demo/ och
    logs_demo/ – aldrig data/agents.db. cloud-run vägrar köra med --demo.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from agents import AGENTS
from agents.agent_04_drift import PIPELINE, Supervisor
from core.base_agent import Context
from core.bus import MessageBus
from core.config import load_config
from core.logging_setup import setup_logging
from core.storage import Storage

OUTLOOK_INBOX = Path(__file__).resolve().parent / "outlooks" / "inkorg"
OUTLOOK_ARCHIVE = Path(__file__).resolve().parent / "outlooks" / "vyer"


def load_dotenv(path=None) -> None:
    """Läser .env (EMAIL_USER, EMAIL_APP_PASSWORD …) utan extra beroenden."""
    import os
    from core.config import PROJECT_ROOT
    p = path or PROJECT_ROOT / ".env"
    if not p.exists():
        return
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def build_context(args) -> Context:
    load_dotenv()
    cfg = load_config(args.config, demo=True if args.demo else None)
    setup_logging(cfg.path("general.log_dir"))
    store = Storage(cfg.path("general.db_path"))
    return Context(cfg, store, MessageBus(store))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Investeringsagenter")
    ap.add_argument("--config", default=None)
    ap.add_argument("--demo", action="store_true", help="syntetisk data, inget nätverk")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("run")
    d = sub.add_parser("daemon")
    d.add_argument("--terminal", action="store_true", help="starta även terminalen")
    d.add_argument("--host", default="127.0.0.1")
    d.add_argument("--port", type=int, default=8050)
    t = sub.add_parser("terminal")
    t.add_argument("--host", default="127.0.0.1", help="0.0.0.0 = nåbar från andra enheter (sätt TERMINAL_TOKEN)")
    t.add_argument("--port", type=int, default=8050)
    a = sub.add_parser("agent"); a.add_argument("id", choices=sorted(AGENTS))
    v = sub.add_parser("veckorapport"); v.add_argument("--skicka", action="store_true")
    dr = sub.add_parser("dagsrapport"); dr.add_argument("--skicka", action="store_true")
    mr = sub.add_parser("morgonrapport"); mr.add_argument("--skicka", action="store_true")
    sub.add_parser("testmejl")
    sub.add_parser("status")
    sub.add_parser("kontroll")
    sub.add_parser("export-terminal")
    sub.add_parser("outlook-status", help="lista filer i outlooks/inkorg som inte importerats")
    oi = sub.add_parser("outlook-import", help="validera och importera vyer (JSON enligt outlooks/INSTRUKTION.md)")
    oi.add_argument("fil")
    c = sub.add_parser("cloud-run")
    c.add_argument("--no-push", action="store_true", help="spara inte tillståndet till GitHub (för test)")
    args = ap.parse_args(argv)
    state_info = None
    if args.cmd in ("outlook-status", "outlook-import") and not args.demo:
        _restore_if_missing(args)                     # nytt moln-container: hämta databasen från data-state först
    if args.cmd == "cloud-run":                       # hämta databasen INNAN något öppnar den
        from core.config import PROJECT_ROOT
        from core.state import DemoDataError, assert_no_demo, repo_root, restore_state
        cfg0 = load_config(args.config, demo=True if args.demo else None)
        if cfg0.get_path("general.demo_mode", False):
            print("FEL: cloud-run vägrar köra i demoläge (--demo eller general.demo_mode = true). "
                  "Demodata får aldrig hamna på grenen data-state. Kör: python main.py cloud-run", file=sys.stderr)
            return 1
        try:
            state_info = restore_state(repo_root(PROJECT_ROOT), cfg0.path("general.db_path"),
                                       cfg0.path("general.reports_dir"))
        except Exception as e:  # noqa: BLE001
            from core.lock import LockError
            if isinstance(e, LockError):            # låst databas utan rätt kod: stoppa, skriv aldrig över
                print(f"FEL: {e}", file=sys.stderr)
                return 1
            state_info = {"status": f"kunde inte återställa: {e}"}
        try:
            assert_no_demo(cfg0.path("general.db_path"))
        except DemoDataError as e:
            print(f"FEL: {e}", file=sys.stderr)
            return 1
    ctx = build_context(args)

    if args.cmd == "run":
        results = [AGENTS[aid](ctx).run() for aid in PIPELINE]
        for r in results:
            print(f"Agent {r.agent_id}: {'OK ' if r.ok else 'FEL'} {r.duration:6.1f}s  {r.error or ''}")
        print(f"\nRapport: {ctx.reports_dir / 'senaste_rapport.html'}")
        return 0 if all(r.ok for r in results) else 1
    if args.cmd == "daemon":
        if args.terminal:
            from terminal.server import serve
            serve(ctx, args.host, args.port, background=True)
        Supervisor(ctx, AGENTS).run_forever()
        return 0
    if args.cmd == "terminal":
        from terminal.server import serve
        serve(ctx, args.host, args.port)
        return 0
    if args.cmd == "agent":
        r = AGENTS[args.id](ctx).run()
        print(r.summary if r.ok else r.error)
        return 0 if r.ok else 1
    if args.cmd == "veckorapport":
        agent = AGENTS["06"](ctx)
        res = agent.step(send=args.skicka)
        if args.skicka:
            ctx.store.job_done("veckorapport")
        print(res)
        return 0
    if args.cmd == "morgonrapport":
        from analysis.morning_report import write_morning_report
        print(write_morning_report(ctx, send=args.skicka))
        return 0
    if args.cmd == "dagsrapport":
        from analysis.daily_report import write_daily_report
        print(write_daily_report(ctx, send=args.skicka))
        return 0
    if args.cmd == "testmejl":
        from core.mailer import send_mail
        to = send_mail(ctx.config, "Test från investeringsagenterna",
                       "<p>E-posten fungerar. Veckorapporten kommer varje söndag kl. 10:00.</p>")
        print(f"Testmejl skickat till {to}")
        return 0
    if args.cmd == "export-terminal":
        from core.config import PROJECT_ROOT
        from terminal.export import export_terminal
        print(export_terminal(ctx, PROJECT_ROOT / ("site_demo" if ctx.demo else "site") / "index.html"))
        return 0
    if args.cmd == "cloud-run":
        return cloud_run(ctx, state_info, push=not args.no_push)
    if args.cmd == "outlook-status":
        from analysis.outlooks import inbox_status
        rows = inbox_status(ctx.store, OUTLOOK_INBOX)
        new = [r for r in rows if not r["importerad"]]
        for r in rows:
            print(f"{'NY       ' if not r['importerad'] else 'importerad'}  {r['fil']}  "
                  f"(sha256 {r['sha256'][:12]}…{', ' + str(r['antal_vyer']) + ' vyer' if r['importerad'] else ''})")
        print(f"\n{len(new)} nya av {len(rows)} filer i {OUTLOOK_INBOX}."
              + (" Läs dem enligt outlooks/INSTRUKTION.md och kör outlook-import." if new else ""))
        return 0
    if args.cmd == "outlook-import":
        from analysis.outlooks import evaluate, import_file
        try:
            res = import_file(ctx.store, Path(args.fil), OUTLOOK_INBOX, archive=OUTLOOK_ARCHIVE)
        except (ValueError, OSError) as e:
            print(f"FEL: {e}", file=sys.stderr)
            return 1
        res["utvardering"] = evaluate(ctx.store)
        print(res)
        return 0
    if args.cmd == "kontroll":
        from core.healthcheck import run_checks
        from core.http import make_session
        return run_checks(ctx.config, make_session(ctx.config.user_agent(), retries=1))
    if args.cmd == "status":
        print(ctx.store.get_heartbeats().to_string(index=False))
        return 0
    return 1


def _restore_if_missing(args) -> None:
    from core.config import PROJECT_ROOT
    from core.state import repo_root, restore_state
    cfg0 = load_config(args.config)
    db = cfg0.path("general.db_path")
    if not Path(db).exists():
        try:
            print(f"Tillstånd: {restore_state(repo_root(PROJECT_ROOT), db, cfg0.path('general.reports_dir'))}")
        except Exception as e:  # noqa: BLE001
            print(f"Tillstånd: kunde inte återställa: {e}")


def _reimport_outlooks(ctx) -> dict:
    """Vyer som importerats i denna container före cloud-run läses in igen efter återställningen."""
    from analysis.outlooks import reimport_archive
    try:
        res = reimport_archive(ctx.store, OUTLOOK_ARCHIVE, OUTLOOK_INBOX) if OUTLOOK_ARCHIVE.exists() else []
    except Exception as e:  # noqa: BLE001
        return {"fel": f"{type(e).__name__}: {e}"}
    return {"importerade": sum(r.get("status") == "importerad" for r in res), "filer": len(res)}


def cloud_run(ctx, state_info, push: bool = True) -> int:
    """En komplett körning i molnet: agenterna → ev. veckorapport → terminal → spara tillstånd."""
    import json
    from core.config import PROJECT_ROOT
    from core.state import repo_root, save_state
    from terminal.export import export_terminal
    print(f"Tillstånd: {state_info}")
    from core.supervision import SUPERVISION, mark_run_start, run_guarded
    outlooks = _reimport_outlooks(ctx)
    mark_run_start(ctx.store)
    # tidsgräns per agent (stoppar en agent som hänger sig/loopar) + ett nytt försök vid tillfälligt fel
    results = [run_guarded(AGENTS[aid], ctx, aid) for aid in PIPELINE]
    sup = Supervisor(ctx, AGENTS)
    weekly = None
    if sup.weekly_due():
        r = run_guarded(AGENTS["06"], ctx, "06")
        weekly = r.ok
        if r.ok:
            ctx.store.job_done("veckorapport")
    morning = _morning_report(ctx)
    daily = _daily_report(ctx)
    site = PROJECT_ROOT / "site" / "index.html"
    try:
        exp = export_terminal(ctx, site)
    except Exception as e:  # noqa: BLE001
        exp = {"fel": f"{type(e).__name__}: {e}"}
    tillsyn, datafel = _tillsyn_summary(ctx, SUPERVISION), _datafel_summary(ctx)
    status_file = PROJECT_ROOT / "site" / "driftstatus.json"
    try:                                        # okrypterad hälsodata (inga kurser/signaler) för kontroll utan koder
        from core.health import build_status
        status_file.parent.mkdir(parents=True, exist_ok=True)
        status_file.write_text(json.dumps(build_status(ctx, results, tillsyn, datafel, weekly, daily, exp),
                                          ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    except Exception as e:  # noqa: BLE001
        print(f"Driftstatus kunde inte skrivas: {e}")
    try:
        saved = save_state(repo_root(PROJECT_ROOT), ctx.config.path("general.db_path"), site,
                           ctx.reports_dir, push=push, demo_mode=ctx.demo,
                           public_files=[status_file] if status_file.exists() else None)
    except Exception as e:  # noqa: BLE001
        saved = {"fel": f"{type(e).__name__}: {e}"}
    sig = ctx.bus.latest("signal.proposal")
    since = (__import__("pandas").Timestamp.now(tz="UTC") - __import__("pandas").Timedelta(hours=2)).isoformat()
    summary = {
        "agenter": {r.agent_id: ("OK" if r.ok else f"FEL: {r.error}") for r in results},
        "veckorapport": weekly,
        "dagsrapport": daily,
        "morgonrapport": morning,
        "signaler": sig.payload.get("sammanfattning") if sig else None,
        "godkanda_senaste_2h": [m.payload.get("ticker") + " " + str(m.payload.get("slutligt_forslag"))
                                for m in ctx.bus.recent("signal.approved", since=since)],
        "volymlarm_senaste_2h": sum(len(m.payload.get("larm", [])) for m in ctx.bus.recent("volume.alert", since=since)),
        "datafel": datafel,
        "tillsyn": tillsyn,
        "outlooks": outlooks,
        "terminal": exp, "tillstand": saved,
    }
    print("\n=== SAMMANFATTNING ===\n" + json.dumps(summary, ensure_ascii=False, indent=1, default=str))
    ok = all(r.ok for r in results) and "fel" not in saved and summary["tillsyn"].get("status") != "FEL"
    return 0 if ok else 1


def _tillsyn_summary(ctx, topic) -> dict:
    """Agent 00:s kontroll av agenterna i den här körningen."""
    m = ctx.bus.latest(topic)
    if not m:
        return {"status": "saknas"}
    p = m.payload
    return {"status": p.get("status"), "fel": p.get("antal_fel"), "varningar": p.get("antal_varningar"),
            "fynd": [f"[{f['niva']}] {f['agent']}: {f['text']}" for f in p.get("fynd", [])[:20]]}


def _datafel_summary(ctx) -> dict:
    """Kort version av agent 00:s Datafel för sammanfattningen."""
    from agents.agent_00_projektledare import data_errors
    try:
        d = data_errors(ctx.store, ctx.bus)
    except Exception as e:  # noqa: BLE001
        return {"fel": f"{type(e).__name__}: {e}"}
    y = d["yahoo"]
    return {"yahoo": f"spärrad till {y['sparrad_till_lokal']} (429 nr {y['429_i_rad']} i rad)" if y["sparrad"] else "OK",
            "reservkallor": {k: v["kalla"] for k, v in d["reservkallor"].items()},
            "gamla_utan_reserv": d["gamla"],
            "orsaker": d.get("orsaker", [])[:15], "pausade_domaner": d.get("pausade_domaner", {}),
            "historik_7d": d.get("historik_7d", {}),
            "misslyckade": d["misslyckade"][:20], "antal_misslyckade": d["antal_misslyckade"]}


def _morning_report(ctx):
    """Morgonanalysen en gång per vardag (första körningen efter [schedule.morning_report])."""
    from analysis.morning_report import morning_due, write_morning_report
    try:
        return write_morning_report(ctx, send=True) if morning_due(ctx.config, ctx.store) else None
    except Exception as e:  # noqa: BLE001 – en rapport som fallerar ska inte stoppa sparningen
        return {"fel": f"{type(e).__name__}: {e}"}


def _daily_report(ctx):
    """Dagsanalysen uppdateras varje körning (terminalens Rapporter-flik); rapport + notis när den är due."""
    from analysis.daily_report import daily_due, write_daily_report
    from analysis.market_story import build_market_analysis
    try:
        if daily_due(ctx.config, ctx.store):
            return write_daily_report(ctx, send=True)
        ctx.store.kv_set("analys:dag", build_market_analysis(ctx.store, ctx.universe, ctx.bus, "dag"))
        return None
    except Exception as e:  # noqa: BLE001 – en rapport som fallerar ska inte stoppa sparningen
        return {"fel": f"{type(e).__name__}: {e}"}


if __name__ == "__main__":
    sys.exit(main())
