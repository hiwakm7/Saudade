"""Institutionella outlooks: import, utvärdering mot utfallet, track record och konsensus.

Flöde (se outlooks/INSTRUKTION.md):
  1. Användaren lägger PDF/txt/md i outlooks/inkorg/.
  2. `python main.py outlook-status` listar filer som inte importerats (SHA-256 i tabellen outlook_files).
  3. Claude läser filen och skriver vyerna som JSON enligt schemat nedan.
  4. `python main.py outlook-import <fil.json>` validerar och sparar i tabellen outlook_views,
     med priset vid publiceringen ur databasen.
  5. Varje körning utvärderas vyerna: slutgiltigt när horisonten passerats, delvis (preliminärt) för
     vyer äldre än 30 dagar. Träffsäkerhet per institution och tillgångsklass med krympning mot 50 %:
         vikt = (träffar + 2) / (utvärderade + 4)
  6. Konsensus per tillgång och horisont = viktat medel av riktning och kursmål.

Vyschema: institution, publicerad (ÅÅÅÅ-MM-DD), dokument, tillgang (vår symbol), typ
(riktning|kursmal|rantebana|makro), varde, enhet, horisont_slut (ÅÅÅÅ-MM-DD), riktning (UPP|NED|NEUTRAL),
sammanfattning (högst två meningar med egna ord), sida.
Allt är beslutsunderlag – inte finansiell rådgivning. Institutionernas vyer är deras, inte våra.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import shutil
from pathlib import Path

import numpy as np
import pandas as pd

from analysis.market_data import is_rate, series_of

log = logging.getLogger(__name__)

TYPES = {"riktning": "riktning", "kursmal": "kursmal", "kursmål": "kursmal", "rantebana": "rantebana",
         "räntebana": "rantebana", "makro": "makro"}
DIRECTIONS = ("UPP", "NED", "NEUTRAL")
DIR_SIGN = {"UPP": 1, "NED": -1, "NEUTRAL": 0}
INBOX_SUFFIXES = (".pdf", ".txt", ".md")
NEUTRAL_BAND_PRICE = 0.02          # |förändring| ≤ 2 % räknas som neutral
NEUTRAL_BAND_RATE = 0.10           # ≤ 0,10 procentenheter
PARTIAL_AFTER_DAYS = 30
STRONG_WEIGHT = 0.55
STRONG_MIN_INST = 3
BUCKETS = (("vecka", 7), ("manad", 31), ("kvartal", 92), ("ar", 10_000))
BUCKET_TEXT = {"vecka": "vecka", "manad": "månad", "kvartal": "kvartal", "ar": "år"}

# Tillgångar som får förekomma i vyer (utöver allt som finns i databasen)
KNOWN = {"^GSPC", "ES=F", "SPY", "^NDX", "NQ=F", "QQQ", "GC=F", "CL=F", "DGS10", "DGS2", "DFEDTARU",
         "DX-Y.NYB", "BTC-USD", "ETH-USD", "^OMX", "AAPL", "MSFT", "GOOGL", "AMZN", "NVDA", "META", "TSLA",
         "SECBREPOEFF", "CPIAUCSL", "UNRATE", "EURUSD=X", "^STOXX50E", "^RUT"}
# Samma underliggande och samma skala: vyer på det ena räknas för det andra (konsensus, agent 01)
ALIAS_GROUPS = [{"ES=F", "^GSPC"}, {"NQ=F", "^NDX"}]
# Kurs vid publicering/utfall när tillgången saknar egen kursdata
PRICE_PROXY = {"^GSPC": "ES=F", "^NDX": "NQ=F"}

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS outlook_files (
    sha256 TEXT PRIMARY KEY, dokument TEXT, importerad TEXT, antal_vyer INTEGER);
CREATE TABLE IF NOT EXISTS outlook_views (
    id INTEGER PRIMARY KEY AUTOINCREMENT, sha256 TEXT, institution TEXT, publicerad TEXT, dokument TEXT,
    tillgang TEXT, typ TEXT, varde REAL, enhet TEXT, horisont_slut TEXT, riktning TEXT,
    sammanfattning TEXT, sida INTEGER, pris_publicering REAL, pris_kalla TEXT, importerad TEXT,
    status TEXT DEFAULT 'VÄNTAR', utvarderad TEXT, pris_utfall REAL, forandring REAL,
    traff INTEGER, fel_pct REAL);
CREATE INDEX IF NOT EXISTS ix_outlook_views_tillgang ON outlook_views(tillgang);
"""


# ------------------------------------------------------------ tabeller och hjälpare
def ensure_tables(store) -> None:
    with store.conn() as c:
        c.executescript(SCHEMA_SQL)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def group_of(sym: str) -> set[str]:
    for g in ALIAS_GROUPS:
        if sym in g:
            return set(g)
    return {sym}


def asset_class(sym: str) -> str:
    if sym in ("ES=F", "^GSPC", "SPY", "NQ=F", "^NDX", "QQQ", "^OMX", "^STOXX50E", "^RUT"):
        return "aktieindex"
    if is_rate(sym) or sym in ("SECBREPOEFF",):
        return "räntor"
    if sym in ("GC=F", "CL=F", "SI=F", "HG=F"):
        return "råvaror"
    if sym in ("DX-Y.NYB",) or sym.endswith("=X"):
        return "valuta"
    if sym.endswith("-USD"):
        return "krypto"
    if sym in ("CPIAUCSL", "UNRATE"):
        return "makro"
    return "aktier"


def _rate_like(sym: str) -> bool:
    return is_rate(sym) or sym in ("SECBREPOEFF", "UNRATE")


def _series(store, sym: str) -> tuple[pd.Series, str | None]:
    s = series_of(store, sym)
    if len(s):
        return s, sym
    meta = store.list_series()                          # makroserier som inte är räntor (t.ex. CPIAUCSL)
    src = meta.loc[meta["series_id"] == sym, "source"] if not meta.empty else []
    if len(src):
        s = store.get_series(src.iloc[0], sym).dropna().astype(float)
        if len(s):
            s.index = pd.DatetimeIndex(s.index)
            return s.sort_index(), sym
    p = PRICE_PROXY.get(sym)
    if p:
        s = series_of(store, p)
        if len(s):
            return s, p
    return pd.Series(dtype=float), None


def _value_at(s: pd.Series, day: pd.Timestamp, max_gap_days: int = 7) -> float | None:
    """Senaste värdet på eller före dagen (högst max_gap_days gammalt)."""
    x = s[s.index <= day]
    if x.empty or (day - x.index[-1]).days > max_gap_days:
        return None
    return float(x.iloc[-1])


def _date(x, field: str, errs: list) -> pd.Timestamp | None:
    if not isinstance(x, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", x):
        errs.append(f"{field}: '{x}' är inte ett datum ÅÅÅÅ-MM-DD")
        return None
    try:
        return pd.Timestamp(x)
    except ValueError:
        errs.append(f"{field}: '{x}' är inget giltigt datum")
        return None


def _known_assets(store) -> set[str]:
    with store.conn() as c:
        px = {r[0] for r in c.execute("SELECT DISTINCT ticker FROM prices")}
        se = {r[0] for r in c.execute("SELECT DISTINCT series_id FROM series")}
    return KNOWN | px | se


# ------------------------------------------------------------ inkorgen
def inbox_status(store, inbox: Path) -> list[dict]:
    """Filer i inkorgen och om de är importerade (SHA-256 – originalen får ligga kvar)."""
    ensure_tables(store)
    with store.conn() as c:
        done = {r[0]: r for r in c.execute("SELECT sha256, dokument, importerad, antal_vyer FROM outlook_files")}
    out = []
    for p in sorted(Path(inbox).glob("*")):
        if p.is_file() and p.suffix.lower() in INBOX_SUFFIXES:
            h = sha256_file(p)
            r = done.get(h)
            out.append({"fil": p.name, "sha256": h, "importerad": bool(r),
                        "importerad_tid": r[2] if r else None, "antal_vyer": r[3] if r else 0})
    return out


# ------------------------------------------------------------ validering och import
def validate_views(store, data, inbox: Path | None = None) -> tuple[str, str, list[dict]]:
    """Returnerar (sha256, dokument, vyer) eller kastar ValueError med alla fel."""
    if isinstance(data, list):
        data = {"vyer": data}
    if not isinstance(data, dict) or not isinstance(data.get("vyer"), list) or not data["vyer"]:
        raise ValueError("JSON måste vara {\"dokument\": …, \"vyer\": [...]} med minst en vy")
    views = data["vyer"]
    dok = data.get("dokument") or (views[0].get("dokument") if isinstance(views[0], dict) else None)
    errs: list[str] = []
    if not dok:
        errs.append("dokument saknas")
    sha = data.get("sha256")
    if inbox is not None and dok and (Path(inbox) / dok).exists():
        real = sha256_file(Path(inbox) / dok)
        if sha and sha != real:
            errs.append(f"sha256 i JSON stämmer inte med {dok} i inkorgen")
        sha = real
    if not sha or not re.fullmatch(r"[0-9a-f]{64}", str(sha)):
        errs.append("sha256 saknas: lägg dokumentet i outlooks/inkorg/ eller ange dess sha256 i JSON")
    known = _known_assets(store)
    today = pd.Timestamp.now(tz="UTC").tz_localize(None).normalize()
    clean = []
    for i, v in enumerate(views, 1):
        e: list[str] = []
        if not isinstance(v, dict):
            errs.append(f"vy {i}: inte ett objekt")
            continue
        inst = str(v.get("institution") or "").strip()
        if not inst:
            e.append("institution saknas")
        pub = _date(v.get("publicerad"), "publicerad", e)
        if pub is not None and pub > today:
            e.append("publicerad ligger i framtiden")
        end = _date(v.get("horisont_slut"), "horisont_slut", e)
        if pub is not None and end is not None and end <= pub:
            e.append("horisont_slut måste vara efter publicerad")
        t = str(v.get("tillgang") or "").strip()
        if t not in known:
            e.append(f"tillgang '{t}' är ingen känd symbol (se mappningen i INSTRUKTION.md)")
        typ = TYPES.get(str(v.get("typ") or "").strip().lower())
        if not typ:
            e.append(f"typ '{v.get('typ')}' ska vara riktning, kursmal, rantebana eller makro")
        rd = str(v.get("riktning") or "").strip().upper()
        if rd not in DIRECTIONS:
            e.append(f"riktning '{v.get('riktning')}' ska vara UPP, NED eller NEUTRAL")
        val = v.get("varde")
        if val is not None:
            try:
                val = float(val)
                if not np.isfinite(val):
                    raise ValueError
            except (TypeError, ValueError):
                e.append(f"varde '{v.get('varde')}' är inget tal")
                val = None
        if typ in ("kursmal", "rantebana") and val is None:
            e.append(f"varde krävs för typ {typ}")
        summ = str(v.get("sammanfattning") or "").strip()
        sentences = [x for x in re.split(r"(?<=[.!?])\s+", summ) if x.strip()]
        if not summ:
            e.append("sammanfattning saknas")
        elif len(sentences) > 2 or len(summ) > 400:
            e.append("sammanfattning: högst två meningar (och 400 tecken) med egna ord")
        sida = v.get("sida")
        if sida is not None:
            try:
                sida = int(sida)
            except (TypeError, ValueError):
                e.append(f"sida '{sida}' är inget heltal")
        errs += [f"vy {i}: {x}" for x in e]
        if not e:
            clean.append({"institution": inst, "publicerad": f"{pub:%Y-%m-%d}", "dokument": v.get("dokument") or dok,
                          "tillgang": t, "typ": typ, "varde": val, "enhet": str(v.get("enhet") or ""),
                          "horisont_slut": f"{end:%Y-%m-%d}", "riktning": rd, "sammanfattning": summ, "sida": sida})
    if errs:
        raise ValueError("Ogiltiga vyer – inget importerat:\n  " + "\n  ".join(errs))
    return sha, dok, clean


def import_views(store, data, inbox: Path | None = None, now: pd.Timestamp | None = None) -> dict:
    """Validerar och importerar. Ett dokument (SHA-256) importeras bara en gång."""
    ensure_tables(store)
    sha, dok, views = validate_views(store, data, inbox)
    with store.conn() as c:
        if c.execute("SELECT 1 FROM outlook_files WHERE sha256=?", (sha,)).fetchone():
            return {"status": "redan importerad", "sha256": sha, "dokument": dok, "antal_vyer": 0}
    ts = pd.Timestamp(now or pd.Timestamp.now(tz="UTC")).isoformat(timespec="seconds")
    rows = []
    for v in views:
        s, src = _series(store, v["tillgang"])
        price = _value_at(s, pd.Timestamp(v["publicerad"])) if src else None
        rows.append((sha, v["institution"], v["publicerad"], v["dokument"], v["tillgang"], v["typ"], v["varde"],
                     v["enhet"], v["horisont_slut"], v["riktning"], v["sammanfattning"], v["sida"], price, src, ts))
    with store.conn() as c:
        c.execute("INSERT INTO outlook_files VALUES (?,?,?,?)", (sha, dok, ts, len(rows)))
        c.executemany("INSERT INTO outlook_views (sha256, institution, publicerad, dokument, tillgang, typ, varde, "
                      "enhet, horisont_slut, riktning, sammanfattning, sida, pris_publicering, pris_kalla, importerad) "
                      "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
    return {"status": "importerad", "sha256": sha, "dokument": dok, "antal_vyer": len(rows),
            "utan_pris": [r[4] for r in rows if r[12] is None]}


def import_file(store, path: Path, inbox: Path, archive: Path | None = None) -> dict:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    res = import_views(store, data, inbox)
    if archive is not None and res["status"] == "importerad":
        archive.mkdir(parents=True, exist_ok=True)       # kopia som cloud-run kan läsa in igen efter återställning
        shutil.copy2(path, archive / f"{res['sha256'][:12]}_{Path(path).name}")
    return res


def reimport_archive(store, archive: Path, inbox: Path) -> list[dict]:
    """Läser in sparade JSON-filer igen (idempotent tack vare SHA-256). Används av cloud-run."""
    out = []
    for p in sorted(Path(archive).glob("*.json")):
        try:
            out.append(import_file(store, p, inbox))
        except (ValueError, json.JSONDecodeError) as e:
            out.append({"fil": p.name, "status": f"fel: {e}"})
    return out


# ------------------------------------------------------------ utvärdering
def views_df(store) -> pd.DataFrame:
    ensure_tables(store)
    with store.conn() as c:
        return pd.read_sql_query("SELECT * FROM outlook_views ORDER BY publicerad, id", c)


def _outcome(v, s: pd.Series, day: pd.Timestamp) -> dict | None:
    if v.pris_publicering is None or (isinstance(v.pris_publicering, float) and np.isnan(v.pris_publicering)):
        return None
    actual = _value_at(s, day)
    if actual is None:
        return None
    rate = _rate_like(v.tillgang)
    chg = actual - v.pris_publicering if rate else actual / v.pris_publicering - 1
    band = NEUTRAL_BAND_RATE if rate else NEUTRAL_BAND_PRICE
    hit = {"UPP": chg > 0, "NED": chg < 0, "NEUTRAL": abs(chg) <= band}[v.riktning]
    err = None
    if v.typ in ("kursmal", "rantebana") and v.varde is not None and not np.isnan(v.varde):
        err = (actual - v.varde) if rate else (actual / v.varde - 1)
    return {"pris_utfall": actual, "forandring": float(chg), "traff": int(bool(hit)),
            "fel_pct": None if err is None else float(err)}


def evaluate(store, now: pd.Timestamp | None = None) -> dict:
    """Slutgiltigt när horisonten passerats (och data finns), annars delvis för vyer äldre än 30 dagar."""
    df = views_df(store)
    now = pd.Timestamp(now or pd.Timestamp.now(tz="UTC"))
    today = (now.tz_convert("UTC").tz_localize(None) if now.tzinfo else now).normalize()
    cache: dict[str, pd.Series] = {}
    done = {"slutgiltiga": 0, "delvis": 0, "utan_data": 0}
    updates = []
    for v in df[df["status"] != "SLUTGILTIG"].itertuples():
        if v.tillgang not in cache:
            cache[v.tillgang] = _series(store, v.tillgang)[0]
        s = cache[v.tillgang]
        end, pub = pd.Timestamp(v.horisont_slut), pd.Timestamp(v.publicerad)
        if end <= today:
            o = _outcome(v, s, end)
            status = "SLUTGILTIG"
        elif (today - pub).days >= PARTIAL_AFTER_DAYS:
            o = _outcome(v, s, today)
            status = "DELVIS"
        else:
            continue
        if o is None:
            done["utan_data"] += 1
            continue
        done["slutgiltiga" if status == "SLUTGILTIG" else "delvis"] += 1
        updates.append((status, now.isoformat(timespec="seconds"), o["pris_utfall"], o["forandring"], o["traff"],
                        o["fel_pct"], int(v.id)))
    if updates:
        with store.conn() as c:
            c.executemany("UPDATE outlook_views SET status=?, utvarderad=?, pris_utfall=?, forandring=?, traff=?, "
                          "fel_pct=? WHERE id=?", updates)
    return done


def shrunk_weight(hits: int, n: int) -> float:
    return (hits + 2) / (n + 4)


def track_record(store) -> list[dict]:
    """Per institution och tillgångsklass: träffsäkerhet, medelfel, antal utvärderade och vikt."""
    df = views_df(store)
    if df.empty:
        return []
    df["klass"] = df["tillgang"].map(asset_class)
    out = []
    for (inst, kl), g in df.groupby(["institution", "klass"]):
        ev = g[g["status"].isin(["SLUTGILTIG", "DELVIS"]) & g["traff"].notna()]
        n, hits = int(len(ev)), int(ev["traff"].sum()) if len(ev) else 0
        err = ev["fel_pct"].dropna()
        out.append({"institution": inst, "klass": kl, "vyer": int(len(g)), "utvarderade": n,
                    "slutgiltiga": int((ev["status"] == "SLUTGILTIG").sum()), "traffar": hits,
                    "traffsakerhet": hits / n if n else None,
                    "medelfel": float(err.abs().mean()) if len(err) else None,
                    "vikt": shrunk_weight(hits, n)})
    return sorted(out, key=lambda r: (-r["utvarderade"], r["institution"]))


def weights(store) -> dict[tuple[str, str], float]:
    return {(r["institution"], r["klass"]): r["vikt"] for r in track_record(store)}


def bucket(days: int) -> str:
    for name, lim in BUCKETS:
        if days <= lim:
            return name
    return "ar"


def active_views(store, sym: str, now: pd.Timestamp | None = None) -> pd.DataFrame:
    """Gällande vyer (horisonten ej passerad) för symbolen och dess alias; senaste vyn per institution och typ."""
    df = views_df(store)
    if df.empty:
        return df
    now = pd.Timestamp(now or pd.Timestamp.now(tz="UTC"))
    today = (now.tz_convert("UTC").tz_localize(None) if now.tzinfo else now).normalize()
    df = df[df["tillgang"].isin(group_of(sym))].copy()
    df["slut"] = pd.to_datetime(df["horisont_slut"])
    df = df[(df["slut"] > today) & (pd.to_datetime(df["publicerad"]) <= today)]
    if df.empty:
        return df
    df["dagar_kvar"] = (df["slut"] - today).dt.days
    df["hink"] = df["dagar_kvar"].map(bucket)
    df["klass"] = df["tillgang"].map(asset_class)
    df = df.sort_values(["publicerad", "id"]).groupby(["institution", "typ", "hink"], as_index=False).tail(1)
    return df


def _direction_text(score: float) -> str:
    return "UPP" if score > 1 / 3 else "NED" if score < -1 / 3 else "NEUTRAL/delad"


def consensus_for(store, sym: str, horisont: str, now: pd.Timestamp | None = None) -> dict | None:
    """Viktad konsensus för en horisont (vecka/manad/kvartal/ar). Saknas vyer i hinken används närmaste
    längre hink (t.ex. årsvyer för kvartalet) och det anges i 'kalla_hink'."""
    df = active_views(store, sym, now)
    if df is None or df.empty:
        return None
    w = weights(store)
    order = [b for b, _ in BUCKETS]
    start = order.index(horisont) if horisont in order else 0
    for h in order[start:]:
        g = df[df["hink"] == h]
        if g.empty:
            continue
        ws = np.array([w.get((r.institution, r.klass), 0.5) for r in g.itertuples()])
        d = np.array([DIR_SIGN[r] for r in g["riktning"]])
        score = float((ws * d).sum() / ws.sum())
        tg = g[(g["typ"] == "kursmal") & g["varde"].notna() & g["tillgang"].isin({sym} | (group_of(sym) - {"SPY", "QQQ"}))]
        target = None
        if len(tg):
            wt = np.array([w.get((r.institution, r.klass), 0.5) for r in tg.itertuples()])
            target = float((wt * tg["varde"].to_numpy(dtype=float)).sum() / wt.sum())
        insts = sorted(g["institution"].unique())
        return {"tillgang": sym, "horisont": horisont, "kalla_hink": h, "riktning": _direction_text(score),
                "riktning_text": _direction_text(score) + ("" if h == horisont else f" ({BUCKET_TEXT[h]}svyer)"),
                "poang": score, "kursmal": target, "n_institutioner": len(insts), "institutioner": insts,
                "n_vyer": int(len(g)), "andel_upp": float(ws[d > 0].sum() / ws.sum()),
                "andel_ned": float(ws[d < 0].sum() / ws.sum())}
    return None


def opposing_strong(store, sym: str, action: str, now: pd.Timestamp | None = None) -> list[str]:
    """Institutioner med vikt > 0,55 vars gällande vy går emot förslaget (KÖP mot NED, SÄLJ mot UPP)."""
    against = {"KÖP": "NED", "SÄLJ": "UPP"}.get(action)
    if not against:
        return []
    df = active_views(store, sym, now)
    if df is None or df.empty:
        return []
    w = weights(store)
    latest = df.sort_values(["publicerad", "id"]).groupby("institution").tail(1)   # senaste vyn per institution
    names = [r.institution for r in latest.itertuples()
             if r.riktning == against and w.get((r.institution, r.klass), 0.5) > STRONG_WEIGHT]
    return sorted(set(names)) if len(set(names)) >= STRONG_MIN_INST else []


# ------------------------------------------------------------ rapport och terminal
def _f(x, dec=2):
    from analysis.market_story import fnum
    return fnum(x, dec)


def report_blocks(store, focus: list[str], now, data: dict | None = None) -> list[dict]:
    """Block för avsnittet "Institutionella outlooks" i den omfattande analysen."""
    from analysis.market_story import _list, _table, _text, fpct
    df = views_df(store)
    if df.empty:
        return [_text("Inga institutionella outlooks är importerade ännu. Lägg dokument i outlooks/inkorg/ – "
                      "se outlooks/INSTRUKTION.md.")]
    rows, stand = [], []
    for sym in focus:
        cells = []
        for h in ("vecka", "manad", "kvartal", "ar"):
            c = consensus_for(store, sym, h, now)
            cells.append("–" if not c else c["riktning_text"] + (f", mål {_f(c['kursmal'])}" if c.get("kursmal") else "")
                         + f" ({c['n_institutioner']} inst.)")
        if any(x != "–" for x in cells):
            nm = (data or {}).get(sym, {}).get("namn", sym)
            rows.append([nm, *cells])
            c = consensus_for(store, sym, "ar", now) or consensus_for(store, sym, "kvartal", now)
            d = (data or {}).get(sym) or {}
            pa = d.get("pa") or {}
            tr = (pa.get("trend") or {})
            ours = "upptrend" if tr.get("upptrend") else "nedtrend" if tr.get("nedtrend") else "blandad trend"
            if c:
                agree = ("i linje" if (c["riktning"] == "UPP" and tr.get("upptrend")) or
                         (c["riktning"] == "NED" and tr.get("nedtrend")) else "inte i linje")
                dist = ""
                if c.get("kursmal") and pa.get("senaste") and not d.get("ranta"):
                    dist = f"; kursmålet ligger {fpct(c['kursmal'] / pa['senaste'] - 1)} från senaste kurs"
                stand.append(f"{nm}: konsensus {c['riktning']} – vår trendstruktur visar {ours} ({agree}){dist}.")
    tr = track_record(store)
    tr_rows = [[r["institution"], r["klass"], str(r["vyer"]), f"{r['utvarderade']} ({r['slutgiltiga']} slutg.)",
                fpct(r["traffsakerhet"], 0, False) if r["traffsakerhet"] is not None else "–",
                (fpct(r["medelfel"], 1, False) if r["medelfel"] is not None else "–"), _f(r["vikt"], 2)] for r in tr]
    recent = df.sort_values(["publicerad", "id"]).tail(15).iloc[::-1]
    v_rows = [[r.institution, r.publicerad, r.tillgang, r.typ, r.riktning,
               "–" if r.varde is None or (isinstance(r.varde, float) and np.isnan(r.varde)) else f"{_f(r.varde)} {r.enhet or ''}".strip(),
               r.horisont_slut, r.status, r.sammanfattning] for r in recent.itertuples()]
    return [
        _text("Institutionernas egna vyer, sammanfattade med våra ord. Konsensus = viktat medel där vikten är "
              "institutionens träffsäkerhet med krympning mot 50 %: (träffar + 2) / (utvärderade + 4). "
              "Saknas vyer för en kort horisont visas längre vyer (markerat)."),
        _table(["Instrument", "Vecka", "Månad", "Kvartal", "År"], rows, "Konsensus per fokusinstrument",
               "Inga gällande vyer för fokusinstrumenten."),
        _list(stand, "Var vi står mot konsensus", "Ingen jämförelse möjlig."),
        _table(["Institution", "Klass", "Vyer", "Utvärderade", "Träffsäkerhet", "Medelfel", "Vikt"], tr_rows,
               "Track record", "Inga vyer har kunnat utvärderas ännu."),
        _table(["Institution", "Publicerad", "Tillgång", "Typ", "Riktning", "Värde", "Horisont", "Status",
                "Sammanfattning"], v_rows, "Senaste vyerna"),
    ]


def api_payload(store, focus: list[str], now=None) -> dict:
    df = views_df(store)
    kons = []
    for sym in focus:
        row = {"ticker": sym}
        for h in ("vecka", "manad", "kvartal", "ar"):
            c = consensus_for(store, sym, h, now)
            row[h] = None if not c else {k: c[k] for k in ("riktning", "riktning_text", "kursmal", "n_institutioner",
                                                              "institutioner", "kalla_hink", "n_vyer", "andel_upp",
                                                              "andel_ned")}
        if any(row[h] for h in ("vecka", "manad", "kvartal", "ar")):
            g = df[df["tillgang"] == sym] if not df.empty else df
            ev = g[g["status"].isin(["SLUTGILTIG", "DELVIS"]) & g["traff"].notna()] if len(g) else g
            row["utfall"] = {"utvarderade": int(len(ev)), "traffar": int(ev["traff"].sum()) if len(ev) else 0,
                             "vyer": int(len(g))}
            kons.append(row)
    cols = ["institution", "publicerad", "dokument", "tillgang", "typ", "varde", "enhet", "horisont_slut", "riktning",
            "sammanfattning", "sida", "pris_publicering", "status", "forandring", "traff", "fel_pct"]
    vy = df.sort_values(["publicerad", "id"], ascending=False)[cols].head(300) if not df.empty else df
    vy = vy.astype(object).where(pd.notna(vy), None) if not df.empty else vy
    return {"konsensus": kons, "vyer": vy.to_dict("records") if not df.empty else [],
            "track_record": track_record(store)}
