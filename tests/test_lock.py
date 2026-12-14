"""Kodlåset (SAUDADE_KOD): sidor och databas krypteras, fel/ingen kod stoppar i stället för att skriva över."""
import sqlite3
import subprocess

import pytest

from core import lock as L

CODE = "rätt-häst-batteri-häfta"


def test_page_roundtrip_and_no_plaintext():
    lk = L.Keyring({3: CODE}, L.new_params())
    html = "<html><body>HEMLIG terminal 26455,0 Fidelity</body></html>"
    page = lk.lock_html([(html, [3])])
    assert L.is_locked(page) and "HEMLIG" not in page and "Fidelity" not in page
    assert lk.unlock_html(page) == (html, 3)
    with pytest.raises(L.LockError):
        L.Keyring({3: "fel kod"}, lk.params).unlock_html(page)


def test_same_params_give_same_key():
    p = L.new_params()
    assert L.Keyring({3: CODE}, p).key == L.Keyring({3: CODE}, p).key != L.Keyring({3: CODE}, L.new_params()).key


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
    lk = L.Keyring({3: CODE}, __import__("json").loads(salt))
    assert lk.unlock_html(_show(remote, "reports/rapport_2026-12-14.html").decode())[0] == "<html>rapport HEMLIG</html>"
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


# ---------------------------------------------------------------- behörighetsnivåer
C2, C1 = "rapportkod-veckovis-123", "oversiktskod-bara-456"


def test_levels_each_open_only_their_part():
    kr = L.Keyring({3: CODE, 2: C2, 1: C1}, L.new_params())
    page = kr.lock_html([("ALLT", [3]), ("OVERSIKT+RAPPORTER", [2]), ("OVERSIKT", [1])])
    for c, lvl, want in ((CODE, 3, "ALLT"), (C2, 2, "OVERSIKT+RAPPORTER"), (C1, 1, "OVERSIKT")):
        got = L.Keyring({3: c}, kr.params)                  # en besökare har bara sin egen kod
        assert got.unlock_html(page)[0] == want
    weekly = kr.lock_html([("VECKA", [2, 3])])
    assert L.Keyring({3: C2}, kr.params).unlock_html(weekly)[0] == "VECKA"
    with pytest.raises(L.LockError):
        L.Keyring({3: C1}, kr.params).unlock_html(weekly)    # översiktskoden öppnar inga rapporter


def test_level_codes_need_main_code_and_must_differ(monkeypatch):
    for k in L.LEVEL_ENV.values():
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("SAUDADE_KOD_OVERSIKT", C1)
    assert L.level_codes() == {}                            # utan huvudkod inget lås
    monkeypatch.setenv("SAUDADE_KOD", CODE)
    monkeypatch.setenv("SAUDADE_KOD_RAPPORTER", CODE)       # samma som huvudkoden → hoppas över
    assert L.level_codes() == {3: CODE, 1: C1}


def test_subset_levels():
    from terminal.export import is_weekly_report, subset
    D = {"/api/signals": {"signaler": [1]}, "/api/facit": {"x": 1}, "/api/overview": {"demo": False, "agenter": [1]},
         "/api/calendar": {"rader": []}, "/api/proposals": {"forslag": []}, "news": [], "expect": {}, "meta": {},
         "/api/reports": {"filer": ["analys_vecka_2026-12-13.html", "analys_dag_2026-12-11.html",
                                    "sammanfattning_2026-12-13.html", "sammanfattning_2026-12-11.html",
                                    "dagsrapport_2026-12-11.html"]},
         "/api/analyses": {"dag": {"x": 1}, "vecka": {"y": 1}, "sammanfattning": {"z": 1}},
         "bars": {"NQ=F|1d": {}, "CF|1d": {}}, "insider": [1]}
    s1, s2, s3 = subset(D, 1), subset(D, 2), subset(D, 3)
    assert s1["_access"]["sidor"] == ["oversikt"] and "/api/signals" not in s1 and "/api/reports" not in s1
    assert "insider" not in s1 and s1["/api/overview"] == {"demo": False} and list(s1["bars"]) == ["NQ=F|1d"]
    assert s2["/api/reports"]["filer"] == ["analys_vecka_2026-12-13.html", "sammanfattning_2026-12-13.html"]
    assert s2["/api/analyses"] == {"vecka": {"y": 1}, "filer": {}} and "/api/facit" not in s2
    assert s3["/api/signals"] and s3["_access"] == {"niva": 3}
    assert is_weekly_report("sammanfattning_2026-12-13.html") and not is_weekly_report("dagsrapport_2026-12-13.html")


def test_save_state_locks_levels(tmp_path, monkeypatch):
    import json
    from core.state import save_state
    monkeypatch.setenv("SAUDADE_KOD", CODE)
    monkeypatch.setenv("SAUDADE_KOD_RAPPORTER", C2)
    monkeypatch.setenv("SAUDADE_KOD_OVERSIKT", C1)
    remote, work, db, site, rep = _repo(tmp_path)
    site.with_name("index.niva1.html").write_text("<html>bara oversikt</html>")
    site.with_name("index.niva2.html").write_text("<html>oversikt och vecka</html>")
    (rep / "analys_vecka_2026-12-13.html").write_text("<html>veckoanalys</html>")
    save_state(work, db, site, rep)
    params = json.loads(_show(remote, "state/lock.json"))
    idx = _show(remote, "index.html").decode()
    assert L.Keyring({3: C1}, params).unlock_html(idx)[0] == "<html>bara oversikt</html>"
    assert L.Keyring({3: C2}, params).unlock_html(idx)[0] == "<html>oversikt och vecka</html>"
    assert L.Keyring({3: CODE}, params).unlock_html(idx)[0] == "<html>terminal HEMLIG</html>"
    wk = _show(remote, "reports/analys_vecka_2026-12-13.html").decode()
    day = _show(remote, "reports/rapport_2026-12-14.html").decode()
    assert L.Keyring({3: C2}, params).unlock_html(wk)[0] == "<html>veckoanalys</html>"
    with pytest.raises(L.LockError):
        L.Keyring({3: C2}, params).unlock_html(day)


def test_normalize_quotes_space_and_nfc():
    import unicodedata
    assert L.normalize('  "min kod"  ') == "min kod" and L.normalize("'abc'") == "abc"
    assert L.normalize(unicodedata.normalize("NFD", "kåsa")) == "kåsa"


def test_quoted_env_code_still_opens_old_lock_and_relocks_clean(tmp_path, monkeypatch):
    import json
    from core.state import restore_state, save_state
    remote, work, db, site, rep = _repo(tmp_path)
    monkeypatch.setenv("SAUDADE_KOD", '"min kod"')
    monkeypatch.setattr(L, "normalize", lambda v: (v or "").strip())       # som före rättningen: citattecknen med
    save_state(work, db, site, rep)
    monkeypatch.undo()
    monkeypatch.setenv("SAUDADE_KOD", '"min kod"')
    work2 = tmp_path / "w2"
    _git("clone", "-q", str(remote), str(work2), cwd=tmp_path)
    assert restore_state(work2, work2 / "data" / "agents.db")["status"] == "återställd"
    save_state(work2, work2 / "data" / "agents.db", None, None)
    params = json.loads(_show(remote, "state/lock.json"))
    page = _show(remote, "reports/rapport_2026-12-14.html").decode()
    assert L.Keyring({3: "min kod"}, params).unlock_html(page)[0] == "<html>rapport HEMLIG</html>"


def test_lock_page_script_is_valid_javascript(tmp_path):
    import shutil
    import subprocess as sp
    if not shutil.which("node"):
        pytest.skip("node saknas")
    page = L.Keyring({3: CODE}, L.new_params()).lock_html([("<html>x</html>", [3])])
    script = page.split("<script>", 1)[1].split("</script>", 1)[0]
    f = tmp_path / "s.js"
    f.write_text(script, encoding="utf-8")
    assert sp.run(["node", "--check", str(f)], capture_output=True).returncode == 0
