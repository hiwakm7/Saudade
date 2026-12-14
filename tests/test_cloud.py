"""Tester för molndriften: terminal som fil och tillstånd på grenen data-state (helt offline)."""
import json
import re
import sqlite3
import subprocess

import pytest

from agents import AGENTS
from agents.agent_04_drift import PIPELINE
from core.base_agent import Context
from core.bus import MessageBus
from core.config import load_config
from core.storage import Storage


@pytest.fixture()
def ctx(tmp_path):
    cfg = load_config(demo=True)
    cfg["general"]["db_path"] = str(tmp_path / "db" / "agents.db")
    cfg["general"]["reports_dir"] = str(tmp_path / "reports")
    store = Storage(cfg["general"]["db_path"])
    return Context(cfg, store, MessageBus(store))


def test_export_terminal_is_standalone(ctx, tmp_path):
    from terminal.export import export_terminal, read_static
    for aid in PIPELINE:
        assert AGENTS[aid](ctx).run().ok
    res = export_terminal(ctx, tmp_path / "site" / "index.html")
    html = (tmp_path / "site" / "index.html").read_text(encoding="utf-8")
    data = read_static(html)                                  # giltig JSON (inga NaN)
    assert "window.STATIC_DATA=JSON.parse(" in html
    assert "NQ=F|5m" in data["bars"] and "/api/overview" in data
    assert "/api/macrokeys" in data and "macro_series" not in data and res["storlek_mb"] < 15
    t, o, h, l, c, v = data["bars"]["NQ=F|5m"]["bars"][-1]   # kompakt: heltalstid, högst 4 decimaler
    assert isinstance(t, int) and all(round(x, 4) == x for x in (o, h, l, c))


def _git(*a, cwd):
    subprocess.run(["git", *a], cwd=cwd, check=True, capture_output=True)


def test_state_roundtrip_via_data_state_branch(tmp_path):
    from core.state import restore_state, save_state
    remote = tmp_path / "remote.git"
    _git("init", "--bare", "-q", str(remote), cwd=tmp_path)
    work = tmp_path / "work"
    _git("clone", "-q", str(remote), str(work), cwd=tmp_path)
    (work / "main.py").write_text("print(1)")
    _git("add", ".", cwd=work)
    _git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init", cwd=work)
    _git("push", "-q", "origin", "HEAD", cwd=work)
    db = work / "data" / "agents.db"
    db.parent.mkdir()
    con = sqlite3.connect(db); con.execute("CREATE TABLE x (v INT)"); con.execute("INSERT INTO x VALUES (42)"); con.commit(); con.close()
    site = work / "site" / "index.html"; site.parent.mkdir(); site.write_text("<html>terminal</html>")
    for _ in range(2):                                       # två körningar – grenen ska ändå ha en commit
        assert "pushad" in save_state(work, db, site, None)["status"]
    log = subprocess.run(["git", "--git-dir", str(remote), "log", "--oneline", "data-state"], capture_output=True, text=True).stdout
    assert len(log.strip().splitlines()) == 1
    # ny "maskin": klona igen och återställ
    work2 = tmp_path / "work2"
    _git("clone", "-q", str(remote), str(work2), cwd=tmp_path)
    db2 = work2 / "data" / "agents.db"
    assert restore_state(work2, db2)["status"] == "återställd"
    assert sqlite3.connect(db2).execute("SELECT v FROM x").fetchone()[0] == 42
    # huvudgrenen (main/master) ska vara orörd
    files = subprocess.run(["git", "--git-dir", str(remote), "ls-tree", "--name-only", "HEAD"], capture_output=True, text=True).stdout
    assert files.split() == ["main.py"]


# ---------------------------------------------------------------- demoläget isolerat
def _isolated_root(tmp_path, monkeypatch):
    import core.config
    monkeypatch.setattr(core.config, "PROJECT_ROOT", tmp_path)
    real = tmp_path / "data" / "agents.db"
    real.parent.mkdir(parents=True)
    real.write_bytes(b"riktig databas")
    return real


def test_demo_run_uses_demo_db_and_never_touches_agents_db(tmp_path, monkeypatch):
    import logging
    import main
    real = _isolated_root(tmp_path, monkeypatch)
    before = (real.read_bytes(), real.stat().st_mtime_ns)
    try:
        assert main.main(["--demo", "run"]) == 0
    finally:
        for h in list(logging.getLogger().handlers):      # släpp loggfilen i tmp_path
            logging.getLogger().removeHandler(h)
            h.close()
    assert (tmp_path / "data" / "demo.db").exists()
    assert (tmp_path / "reports_demo" / "senaste_rapport.html").exists()
    assert (tmp_path / "logs_demo" / "agents.log").exists()
    assert (real.read_bytes(), real.stat().st_mtime_ns) == before
    assert not (tmp_path / "reports").exists() and not (tmp_path / "logs").exists()


def test_cloud_run_with_demo_is_refused(tmp_path, monkeypatch, capsys):
    import core.state
    import main
    real = _isolated_root(tmp_path, monkeypatch)
    monkeypatch.setattr(core.state, "restore_state", lambda *a, **k: pytest.fail("restore får inte köras"))
    monkeypatch.setattr(core.state, "save_state", lambda *a, **k: pytest.fail("save får inte köras"))
    assert main.main(["--demo", "cloud-run", "--no-push"]) == 1
    assert "demoläge" in capsys.readouterr().err
    assert real.read_bytes() == b"riktig databas" and not (tmp_path / "data" / "demo.db").exists()


def test_save_state_refuses_demo(ctx, tmp_path):
    from core.state import DemoDataError, demo_rows, save_state
    AGENTS["02"](ctx).run()                                   # demo skriver källan DEMO
    db = ctx.config.path("general.db_path")
    assert demo_rows(db)
    with pytest.raises(DemoDataError, match="demodata"):
        save_state(tmp_path, db, push=False)
    clean = tmp_path / "ren.db"
    Storage(clean)
    with pytest.raises(DemoDataError, match="Demoläget"):
        save_state(tmp_path, clean, push=False, demo_mode=True)


def test_cloud_run_refuses_restored_db_with_demo_rows(tmp_path, monkeypatch, capsys):
    import core.state
    import main
    _isolated_root(tmp_path, monkeypatch)

    def fake_restore(root, db_path, reports_dir=None):        # data-state innehåller demorader
        db_path.unlink(missing_ok=True)
        Storage(db_path).upsert_events("CPI", [__import__("pandas").Timestamp("2026-01-01", tz="UTC")], "DEMO")
        return {"status": "återställd"}

    monkeypatch.setattr(core.state, "repo_root", lambda p: tmp_path)
    monkeypatch.setattr(core.state, "restore_state", fake_restore)
    monkeypatch.setattr(core.state, "save_state", lambda *a, **k: pytest.fail("save får inte köras"))
    assert main.main(["cloud-run", "--no-push"]) == 1
    assert "demodata" in capsys.readouterr().err


def test_reports_survive_across_runs(tmp_path):
    """Varje körning startar i en tom miljö: tidigare rapporter ska återställas och finnas kvar på data-state."""
    from core.state import restore_state, save_state
    remote = tmp_path / "remote.git"
    _git("init", "--bare", "-q", str(remote), cwd=tmp_path)
    work = tmp_path / "work"
    _git("clone", "-q", str(remote), str(work), cwd=tmp_path)
    (work / "main.py").write_text("print(1)")
    _git("add", ".", cwd=work)
    _git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init", cwd=work)
    _git("push", "-q", "origin", "HEAD", cwd=work)
    db = work / "data" / "agents.db"
    db.parent.mkdir()
    con = sqlite3.connect(db); con.execute("CREATE TABLE x (v INT)"); con.commit(); con.close()
    rep = work / "reports"; rep.mkdir()
    (rep / "veckorapport_2026-V50.html").write_text("vecka")
    (rep / "analys_vecka_2026-12-13.html").write_text("analys")
    save_state(work, db, None, rep)                           # söndagens körning
    # måndag: ny tom miljö som bara skriver dagens rapport
    work2 = tmp_path / "work2"
    _git("clone", "-q", str(remote), str(work2), cwd=tmp_path)
    db2, rep2 = work2 / "data" / "agents.db", work2 / "reports"
    info = restore_state(work2, db2, rep2)
    assert info["rapporter"] == 2 and (rep2 / "analys_vecka_2026-12-13.html").read_text() == "analys"
    (rep2 / "rapport_2026-12-14.html").write_text("dag")
    save_state(work2, db2, None, rep2)
    # även en körning som INTE återställt rapporterna får inte radera dem
    work3 = tmp_path / "work3"
    _git("clone", "-q", str(remote), str(work3), cwd=tmp_path)
    restore_state(work3, work3 / "data" / "agents.db")
    rep3 = work3 / "reports"; rep3.mkdir()
    (rep3 / "rapport_2026-12-15.html").write_text("dag2")
    save_state(work3, work3 / "data" / "agents.db", None, rep3)
    files = subprocess.run(["git", "--git-dir", str(remote), "ls-tree", "--name-only", "data-state", "reports/"],
                           capture_output=True, text=True).stdout.split()
    assert {"reports/veckorapport_2026-V50.html", "reports/analys_vecka_2026-12-13.html",
            "reports/rapport_2026-12-14.html", "reports/rapport_2026-12-15.html"} <= set(files)
