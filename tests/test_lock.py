"""Kodlåset (SAUDADE_KOD): sidor och databas krypteras, fel/ingen kod stoppar i stället för att skriva över."""
import sqlite3
import subprocess

import pytest

from core import lock as L

CODE = "rätt-häst-batteri-häfta"


def test_page_roundtrip_and_no_plaintext():
    lk = L.Lock(CODE, L.new_params())
    html = "<html><body>HEMLIG terminal 26455,0 Fidelity</body></html>"
    page = lk.lock_html(html)
    assert L.is_locked(page) and "HEMLIG" not in page and "Fidelity" not in page
    assert lk.unlock_html(page) == html
    with pytest.raises(L.LockError):
        L.Lock("fel kod", lk.params).unlock_html(page)


def test_same_params_give_same_key():
    p = L.new_params()
    assert L.Lock(CODE, p).key == L.Lock(CODE, p).key != L.Lock(CODE, L.new_params()).key


def _git(*a, cwd):
    subprocess.run(["git", *a], cwd=cwd, check=True, capture_output=True)


def _repo(tmp_path):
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
    con = sqlite3.connect(db); con.execute("CREATE TABLE x (v TEXT)"); con.execute("INSERT INTO x VALUES ('hemligt')")
    con.commit(); con.close()
    site = work / "site" / "index.html"; site.parent.mkdir(); site.write_text("<html>terminal HEMLIG</html>")
    rep = work / "reports"; rep.mkdir(); (rep / "rapport_2026-12-14.html").write_text("<html>rapport HEMLIG</html>")
    return remote, work, db, site, rep


def _show(remote, path):
    return subprocess.run(["git", "--git-dir", str(remote), "show", f"data-state:{path}"],
                          capture_output=True).stdout


def test_locked_state_roundtrip(tmp_path, monkeypatch):
    from core.state import restore_state, save_state
    monkeypatch.setenv("SAUDADE_KOD", CODE)
    remote, work, db, site, rep = _repo(tmp_path)
    assert save_state(work, db, site, rep)["last"] is True
    files = subprocess.run(["git", "--git-dir", str(remote), "ls-tree", "-r", "--name-only", "data-state"],
                           capture_output=True, text=True).stdout.split()
    assert "state/lock.json" in files and any(f.startswith("state/agents.db.enc.") for f in files)
    assert not any(f.startswith("state/agents.db.gz") for f in files)
    for f in ("index.html", "reports/rapport_2026-12-14.html"):
        assert b"HEMLIG" not in _show(remote, f) and L.MARK.encode() in _show(remote, f)
    salt = _show(remote, "state/lock.json")
    save_state(work, db, site, rep)                                  # andra körningen: samma salt, inget dubbellås
    assert _show(remote, "state/lock.json") == salt
    lk = L.Lock(CODE, __import__("json").loads(salt))
    assert lk.unlock_html(_show(remote, "reports/rapport_2026-12-14.html").decode()) == "<html>rapport HEMLIG</html>"
    work2 = tmp_path / "w2"
    _git("clone", "-q", str(remote), str(work2), cwd=tmp_path)
    db2 = work2 / "data" / "agents.db"
    assert restore_state(work2, db2)["last"] is True
    assert sqlite3.connect(db2).execute("SELECT v FROM x").fetchone()[0] == "hemligt"


@pytest.mark.parametrize("env", [None, "fel-kod-som-inte-stammer"])
def test_restore_without_right_code_stops(tmp_path, monkeypatch, env):
    from core.state import restore_state, save_state
    monkeypatch.setenv("SAUDADE_KOD", CODE)
    remote, work, db, site, rep = _repo(tmp_path)
    save_state(work, db, site, rep)
    if env:
        monkeypatch.setenv("SAUDADE_KOD", env)
    else:
        monkeypatch.delenv("SAUDADE_KOD")
    work2 = tmp_path / "w2"
    _git("clone", "-q", str(remote), str(work2), cwd=tmp_path)
    with pytest.raises(L.LockError):
        restore_state(work2, work2 / "data" / "agents.db")


def test_code_change_with_old_code(tmp_path, monkeypatch):
    from core.state import restore_state, save_state
    monkeypatch.setenv("SAUDADE_KOD", CODE)
    remote, work, db, site, rep = _repo(tmp_path)
    save_state(work, db, site, rep)
    monkeypatch.setenv("SAUDADE_KOD", "ny-lång-kod-2027")
    monkeypatch.setenv("SAUDADE_KOD_GAMMAL", CODE)
    work2 = tmp_path / "w2"
    _git("clone", "-q", str(remote), str(work2), cwd=tmp_path)
    restore_state(work2, work2 / "data" / "agents.db")               # öppnas med den gamla koden
    save_state(work2, work2 / "data" / "agents.db", None, None)      # sparas med den nya
    monkeypatch.delenv("SAUDADE_KOD_GAMMAL")
    work3 = tmp_path / "w3"
    _git("clone", "-q", str(remote), str(work3), cwd=tmp_path)
    assert restore_state(work3, work3 / "data" / "agents.db")["status"] == "återställd"


def test_cloud_run_refuses_when_locked_db_cannot_open(tmp_path, monkeypatch, capsys):
    import core.state
    import main
    monkeypatch.setattr(core.state, "restore_state", lambda *a, **k: (_ for _ in ()).throw(L.LockError("låst")))
    monkeypatch.setattr(core.state, "save_state", lambda *a, **k: pytest.fail("save får inte köras"))
    assert main.main(["cloud-run"]) == 1
    assert "låst" in capsys.readouterr().err
