"""Tillstånd mellan körningar i Claude Code i molnet.

Varje schemalagd körning startar i en ny, tom maskin. Därför sparas databasen (all historik,
facit, notis-dubblettkontroll m.m.) på grenen `data-state` i GitHub-repot och hämtas igen vid
nästa körning. Grenen innehåller alltid exakt EN commit (den skrivs över), så repot växer inte.

    state/agents.db.gz.000, .001 …   databasen, gzip, uppdelad i bitar < 90 MB (GitHubs gräns är 100 MB)
    index.html                       terminalen som fristående fil (kan visas med GitHub Pages)
    reports/                         dags- och veckorapporter
"""
from __future__ import annotations

import gzip
import json
import logging
import shutil
import sqlite3
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from core import lock as L

log = logging.getLogger("tillstånd")
BRANCH = "data-state"
CHUNK = 90 * 1024 * 1024


class DemoDataError(RuntimeError):
    """Demodata får aldrig sparas på data-state eller blandas med riktig data."""


# tabell -> kolumn som anger källan; demoläget skriver "DEMO" där
DEMO_SOURCE_COLUMNS = {"fundamentals": "source", "events": "source", "news": "source", "insider": "kalla"}


def demo_rows(db_path: Path) -> dict[str, int]:
    """Antal rader med källan DEMO per tabell (tomt = databasen är ren)."""
    if not Path(db_path).exists():
        return {}
    out = {}
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for table, col in DEMO_SOURCE_COLUMNS.items():
            if table in tables:
                n = con.execute(f"SELECT COUNT(*) FROM {table} WHERE {col}='DEMO'").fetchone()[0]
                if n:
                    out[table] = n
        if "kv" in tables:
            n = con.execute("SELECT COUNT(*) FROM kv WHERE key LIKE 'källa:%' AND value LIKE '%\"DEMO\"%'").fetchone()[0]
            if n:
                out["kv (stapelkällor)"] = n
    finally:
        con.close()
    return out


def assert_no_demo(db_path: Path, demo_mode: bool = False) -> None:
    if demo_mode:
        raise DemoDataError("Demoläget är aktivt (--demo eller general.demo_mode = true) – cloud-run/sparning "
                            "till data-state vägras. Kör utan --demo.")
    rows = demo_rows(db_path)
    if rows:
        raise DemoDataError(f"Databasen {db_path} innehåller demodata (källa DEMO: "
                            f"{', '.join(f'{t} {n}' for t, n in rows.items())}) – sparning till data-state vägras. "
                            "Demodata hör hemma i data/demo.db; ta bort raderna eller börja om med en ren databas.")


def _git(*args, cwd: Path, check: bool = True, binary: bool = False) -> subprocess.CompletedProcess:
    r = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=not binary)
    if check and r.returncode != 0:
        err = r.stderr if not binary else r.stderr.decode("utf-8", "replace")
        raise RuntimeError(f"git {' '.join(args[:3])} misslyckades: {err.strip()[-400:]}")
    return r


def repo_root(start: Path) -> Path:
    return Path(_git("rev-parse", "--show-toplevel", cwd=start).stdout.strip())


MAX_REPORTS = 400          # så många rapportfiler (html) sparas på data-state


def _saved_reports(root: Path) -> list[str]:
    names = _git("ls-tree", "-r", "--name-only", f"origin/{BRANCH}", cwd=root, check=False).stdout.split()
    return [n for n in names if n.startswith("reports/") and n.endswith(".html")]


def restore_reports(root: Path, reports_dir: Path) -> int:
    """Hämtar tidigare rapporter från data-state så att de finns kvar (och syns i terminalen) efter körningen.
    En fil som redan finns lokalt skrivs inte över."""
    reports_dir.mkdir(parents=True, exist_ok=True)
    n = 0
    for name in _saved_reports(root):
        dest = reports_dir / Path(name).name
        if dest.exists():
            continue
        r = _git("show", f"origin/{BRANCH}:{name}", cwd=root, binary=True, check=False)
        if r.returncode == 0:
            dest.write_bytes(r.stdout)
            n += 1
    return n


def _report_date(name: str) -> str:
    """Datum ur filnamnet (rapport_2026-12-14.html, veckorapport_2026-V50.html) för sortering."""
    import re
    m = re.search(r"(\d{4}-\d{2}-\d{2})", name)
    if m:
        return m.group(1)
    w = re.search(r"(\d{4})-V(\d{2})", name)
    return f"{w.group(1)}-{(int(w.group(2)) - 1) * 7 // 30 + 1:02d}-28" if w else "9999"


def restore_state(root: Path, db_path: Path, reports_dir: Path | None = None) -> dict:
    """Hämtar databasen (och tidigare rapporter) från origin/data-state. Saknas den börjar systemet från början."""
    r = _git("fetch", "--depth=1", "origin", f"+refs/heads/{BRANCH}:refs/remotes/origin/{BRANCH}",
             cwd=root, check=False)
    if r.returncode != 0:
        return {"status": "ingen sparad databas – första körningen laddar ner all historik"}
    names = _git("ls-tree", "-r", "--name-only", f"origin/{BRANCH}", cwd=root).stdout.split()
    enc = sorted(n for n in names if n.startswith("state/agents.db.enc"))
    parts = enc or sorted(n for n in names if n.startswith("state/agents.db.gz"))
    if not parts:
        return {"status": "grenen finns men saknar databas – börjar om"}
    db_path.parent.mkdir(parents=True, exist_ok=True)
    gz = db_path.parent / "agents.db.gz.tmp"
    blob = b"".join(_git("show", f"origin/{BRANCH}:{p}", cwd=root, binary=True).stdout for p in parts)
    if enc:                                   # låst databas: kräver SAUDADE_KOD – börja ALDRIG om utan den
        blob = _unlock_db(root, blob)
    gz.write_bytes(blob)
    for suffix in ("", "-wal", "-shm"):
        Path(str(db_path) + suffix).unlink(missing_ok=True)
    with gzip.open(gz, "rb") as fi, open(db_path, "wb") as fo:
        shutil.copyfileobj(fi, fo)
    gz.unlink()
    size = db_path.stat().st_size / 1e6
    log.info("Databas återställd från %s (%.1f MB, %d delar)", BRANCH, size, len(parts))
    out = {"status": "återställd", "storlek_mb": round(size, 1), "delar": len(parts), "last": bool(enc)}
    if reports_dir is not None:
        out["rapporter"] = restore_reports(root, reports_dir)
    return out


def _lock_params(root: Path) -> dict | None:
    r = _git("show", f"origin/{BRANCH}:state/lock.json", cwd=root, check=False)
    if r.returncode == 0:
        try:
            return json.loads(r.stdout)
        except ValueError:
            return None
    return None


def _unlock_db(root: Path, blob: bytes) -> bytes:
    params = _lock_params(root)
    codes = list(dict.fromkeys(L.code_variants() + L.code_variants(old=True)))
    if not params or not codes:
        raise L.LockError("Databasen på data-state är låst men SAUDADE_KOD saknas i miljön – körningen "
                          "stoppas så att historiken inte skrivs över")
    for c in codes:
        try:
            return L.Keyring({3: c}, params).decrypt(blob)
        except L.LockError:
            continue
    raise L.LockError("Fel kod: databasen på data-state går inte att låsa upp med SAUDADE_KOD "
                      "(ange den gamla koden i SAUDADE_KOD_GAMMAL vid byte)")


def current_lock(root: Path) -> "L.Keyring | None":
    """Nycklarna för den här sparningen (samma salt som tidigare), eller None om huvudkoden inte är satt."""
    codes = L.level_codes()
    if not codes:
        return None
    return L.Keyring(codes, _lock_params(root) or L.new_params())


def _report_levels(name: str) -> list[int]:
    from terminal.export import is_weekly_report
    return [2, 3] if is_weekly_report(name) else [3]


def _lock_pages(wt: Path, site_index: Path | None, lk: "L.Keyring", params_root: Path) -> None:
    """Terminalen (en version per nivå) och rapporterna (veckovisa även för nivå 2) låses.
    Redan låsta rapporter låses om med dagens nycklar – även med den gamla huvudkoden vid kodbyte."""
    idx = wt / "index.html"
    if idx.exists() and not L.is_locked(idx.read_text(encoding="utf-8", errors="replace")):
        contents = [(idx.read_text(encoding="utf-8"), [3])]
        for lvl in (2, 1):
            f = site_index.with_name(f"index.niva{lvl}.html") if site_index else None
            if lvl in lk.keys and f is not None and f.exists():
                contents.append((f.read_text(encoding="utf-8"), [lvl]))
        idx.write_text(lk.lock_html(contents), encoding="utf-8")
    others = [c for c in dict.fromkeys(L.code_variants() + L.code_variants(old=True)) if c != L.code()]
    readers = [lk] + [L.Keyring({3: c}, lk.params) for c in others]
    for f in sorted((wt / "reports").glob("*.html")):
        html = f.read_text(encoding="utf-8", errors="replace")
        if L.is_locked(html):
            for r in readers:
                try:
                    html = r.unlock_html(html)[0]
                    break
                except (L.LockError, KeyError, ValueError):
                    continue
            else:
                continue                      # okänd nyckel: lämnas som den är
        f.write_text(lk.lock_html([(html, _report_levels(f.name))]), encoding="utf-8")


def _compress(db_path: Path, dest_dir: Path, lk: "L.Lock | None" = None) -> list[Path]:
    dest_dir.mkdir(parents=True, exist_ok=True)
    compact = dest_dir / "agents.compact.db"
    con = sqlite3.connect(db_path)
    con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    con.execute("VACUUM INTO ?", (str(compact),))      # kompakt kopia utan tomma sidor
    con.close()
    gz = dest_dir / "agents.db.gz"
    with open(compact, "rb") as fi, gzip.open(gz, "wb", compresslevel=6) as fo:
        shutil.copyfileobj(fi, fo)
    compact.unlink()
    name = "agents.db.gz"
    if lk is not None:                       # hela gz-filen krypteras och delas sedan upp
        gz.write_bytes(lk.encrypt(gz.read_bytes()))
        name = "agents.db.enc"
    parts, i = [], 0
    with open(gz, "rb") as f:
        while chunk := f.read(CHUNK):
            p = dest_dir / f"{name}.{i:03d}"
            p.write_bytes(chunk)
            parts.append(p)
            i += 1
    gz.unlink()
    return parts


def save_state(root: Path, db_path: Path, site_index: Path | None = None,
               reports_dir: Path | None = None, push: bool = True, demo_mode: bool = False,
               public_files: list[Path] | None = None) -> dict:
    """Skriver databas + terminal + rapporter som en enda commit på data-state och force-pushar.
    Vägrar (DemoDataError) i demoläge eller om databasen innehåller rader med källan DEMO."""
    assert_no_demo(db_path, demo_mode)
    tmp = Path(tempfile.mkdtemp(prefix="state-"))
    wt = tmp / "wt"
    try:
        _git("worktree", "add", "--detach", str(wt), cwd=root)
        _git("checkout", "--orphan", f"{BRANCH}-tmp", cwd=wt)
        _git("rm", "-rf", "--quiet", ".", cwd=wt, check=False)
        for p in wt.iterdir():
            if p.name != ".git":
                shutil.rmtree(p) if p.is_dir() else p.unlink()
        lk = current_lock(root)
        parts = _compress(db_path, wt / "state", lk)
        if lk is not None:
            (wt / "state" / "lock.json").write_text(json.dumps(lk.params), encoding="utf-8")
        if site_index and site_index.exists():
            shutil.copy(site_index, wt / "index.html")
        # Rapporter: först allt som redan finns på data-state (så att inget försvinner även om körningen
        # startade utan dem), sedan körningens egna filer ovanpå. Högst MAX_REPORTS, äldst tas bort först.
        (wt / "reports").mkdir()
        for name in _saved_reports(root):
            r = _git("show", f"origin/{BRANCH}:{name}", cwd=root, binary=True, check=False)
            if r.returncode == 0:
                (wt / "reports" / Path(name).name).write_bytes(r.stdout)
        if reports_dir and reports_dir.exists():
            for f in reports_dir.glob("*.html"):
                shutil.copy(f, wt / "reports" / f.name)
        files = sorted((wt / "reports").glob("*.html"), key=lambda f: (_report_date(f.name), f.name))
        for f in files[:-MAX_REPORTS] if len(files) > MAX_REPORTS else []:
            f.unlink()
        if lk is not None:                   # terminalen och rapporterna låses med koderna
            _lock_pages(wt, site_index, lk, root)
        for f in public_files or []:         # okrypterat med flit: bara hälsodata (core/health.py)
            if f.exists() and f.suffix == ".json":
                shutil.copy(f, wt / f.name)
        (wt / ".nojekyll").write_text("")
        (wt / "README.md").write_text(
            "# data-state\nSparat tillstånd för Investeringsagenter. Skrivs över vid varje körning – redigera inte.\n"
            "Öppna `index.html` för terminalen och `reports/` för rapporterna.\n", encoding="utf-8")
        _git("add", "-A", cwd=wt)
        name = _git("config", "user.name", cwd=root, check=False).stdout.strip() or "Investeringsagenter"
        mail = _git("config", "user.email", cwd=root, check=False).stdout.strip() or "agenter@users.noreply.github.com"
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        _git("-c", f"user.name={name}", "-c", f"user.email={mail}", "commit", "--quiet", "-m",
             f"Tillstånd {ts}", cwd=wt)
        size = sum(p.stat().st_size for p in parts) / 1e6
        res = {"status": "sparad lokalt", "komprimerad_mb": round(size, 1), "delar": len(parts), "last": lk is not None}
        if push:
            _git("push", "--force", "origin", f"HEAD:refs/heads/{BRANCH}", cwd=wt)
            res["status"] = f"sparad och pushad till {BRANCH}"
        log.info("Tillstånd: %s", res)
        return res
    finally:
        _git("worktree", "remove", "--force", str(wt), cwd=root, check=False)
        _git("branch", "-D", f"{BRANCH}-tmp", cwd=root, check=False)
        shutil.rmtree(tmp, ignore_errors=True)
