"""Datakällornas hälsa: begripliga felorsaker, paus för källor som inte går att nå och felhistorik.

Råa undantag ("ConnectionError: Failed to perform, curl: (56) CONNECT tunnel failed, response 403 …")
säger lite i en rapport och kommer tillbaka varje körning. Här översätts de till en orsak och en åtgärd,
grupperas per källa, och en källa vars domän inte är tillåten i molnmiljön pausas i stället för att
försökas (och felas) varje timme:

    domän ej tillåten  – proxyn svarar 403 på CONNECT  → pausas 12 h, åtgärd: lägg till domänen
    tidsgräns/avbrott  – Timeout, RemoteDisconnected …   → pausas 2 h efter 3 i samma körning
    spärr (429)        – hanteras av yahoo_guard / forexfactory (pausen kringgås aldrig)

Felhistoriken (kv "drift:felhistorik") räknar fel per dag, källa och orsak de senaste 14 dagarna och
följer med i den okrypterade driftstatus.json – bara antal och orsaker, inga kurser eller nycklar.
"""
from __future__ import annotations

import re

import pandas as pd

KEY_HIST = "drift:felhistorik"
KEY_PAUSE = "värd:pausad:{host}"
DAYS = 14

DOMAIN = "domän ej tillåten"
TIMEOUT = "tidsgräns/avbrott"
LIMIT = "spärr (429)"
OTHER = "övrigt"

# typ (som agent 02 skriver den) → källa och domän när felet inte nämner någon domän själv
TYPE_HOST = {
    "kalender": ("Yahoo (rapportdatum)", "finance.yahoo.com"),
    "insyn Sverige": ("Finansinspektionen (insyn Sverige)", "marknadssok.fi.se"),
    "insyn USA": ("SEC (insyn USA)", "www.sec.gov"),
    "insyn USA historik": ("SEC (insyn USA)", "www.sec.gov"),
    "universum": ("Wikipedia (aktieuniversum)", "en.wikipedia.org"),
    "fundamenta": ("Yahoo (fundamenta)", "query2.finance.yahoo.com"),
    "optioner": ("Yahoo (optioner)", "query2.finance.yahoo.com"),
    "kurs": ("Yahoo (dagskurser)", "query2.finance.yahoo.com"),
    "nyheter": ("Nyhetsflöden", None),
    "makro": ("FRED (makro)", "api.stlouisfed.org"),
    "forexfactory": ("ForexFactory (kalender)", "nfs.faireconomy.media"),
    "yahoo-spärr": ("Yahoo", "query2.finance.yahoo.com"),
}

HOST_RE = re.compile(r"host='([^']+)'|https?://([^/\s:'\"]+)")


def classify(text: str) -> str:
    t = str(text)
    if ("CONNECT tunnel failed, response 403" in t or "Tunnel connection failed: 403" in t
            or ("ProxyError" in t and "403" in t)):
        return DOMAIN
    if "429" in t or "Too Many Requests" in t or "Rate limited" in t or "spärrad" in t:
        return LIMIT
    if any(k in t for k in ("Timeout", "timed out", "RemoteDisconnected", "Connection aborted",
                            "ConnectionReset", "Read timed out", "Max retries exceeded")):
        return TIMEOUT
    return OTHER


def source_of(typ: str, text: str) -> tuple[str, str | None]:
    base = typ.split(" ")[0] if typ not in TYPE_HOST else typ
    name, host = TYPE_HOST.get(typ) or TYPE_HOST.get(base) or (typ, None)
    m = HOST_RE.search(str(text))
    if m:
        host = m.group(1) or m.group(2)
    return name, host


def advice(cat: str, host: str | None) -> str:
    if cat == DOMAIN:
        return (f"Lägg till {host} i miljöns Allowed domains." if host
                else "En domän saknas i miljöns Allowed domains (kör `python main.py kontroll`).")
    if cat == TIMEOUT:
        return "Tillfälligt – källan svarade inte. Försöks igen nästa körning, ingen åtgärd behövs om det går över."
    if cat == LIMIT:
        return "Källan begränsar antalet anrop. Spärren respekteras och släpper av sig själv."
    return "Se logs/agents.log."


def summarize(errors: list[dict]) -> list[dict]:
    """Grupperar råa fel ({typ, objekt, fel}) per källa och orsak: antal, åtgärd och några exempel."""
    groups: dict = {}
    for e in errors or []:
        typ, txt = str(e.get("typ", "")), str(e.get("fel", ""))
        cat = LIMIT if typ == "yahoo-spärr" else classify(txt)
        name, host = source_of(typ, txt)
        g = groups.setdefault((name, cat), {"kalla": name, "orsak": cat, "doman": host, "antal": 0, "exempel": []})
        g["antal"] += 1
        if len(g["exempel"]) < 6 and e.get("objekt"):
            g["exempel"].append(str(e["objekt"]))
    order = {DOMAIN: 0, OTHER: 1, TIMEOUT: 2, LIMIT: 3}
    out = sorted(groups.values(), key=lambda g: (order[g["orsak"]], -g["antal"]))
    for g in out:
        g["atgard"] = advice(g["orsak"], g["doman"])
    return out


def line(g: dict) -> str:
    ex = f" ({', '.join(g['exempel'])}{' …' if g['antal'] > len(g['exempel']) else ''})" if g["exempel"] else ""
    return f"{g['kalla']}: {g['orsak']}, {g['antal']} st{ex}. {g['atgard']}"


# ------------------------------------------------------------ paus per domän
def paused(store, host: str | None, now: pd.Timestamp | None = None) -> pd.Timestamp | None:
    if not host:
        return None
    v = store.kv_get(KEY_PAUSE.format(host=host))
    if not v:
        return None
    until = pd.Timestamp(v)
    now = now or pd.Timestamp.now(tz="UTC")
    return until if until > now else None


def pause(store, host: str, hours: float, now: pd.Timestamp | None = None) -> pd.Timestamp:
    until = (now or pd.Timestamp.now(tz="UTC")) + pd.Timedelta(hours=hours)
    store.kv_set(KEY_PAUSE.format(host=host), until.isoformat())
    return until


def apply_pauses(store, errors: list[dict], now: pd.Timestamp | None = None,
                 domain_hours: float = 12, timeout_hours: float = 2, timeout_count: int = 3) -> dict:
    """Pausar domäner som inte går att nå. Yahoo och ForexFactory har egna spärrar och pausas inte här."""
    out = {}
    for g in summarize(errors):
        h = g["doman"]
        if not h or "yahoo" in h or "faireconomy" in h:
            continue
        if g["orsak"] == DOMAIN:
            out[h] = pause(store, h, domain_hours, now).isoformat()
        elif g["orsak"] == TIMEOUT and g["antal"] >= timeout_count:
            out[h] = pause(store, h, timeout_hours, now).isoformat()
    return out


# ------------------------------------------------------------ historik
def record_history(store, errors: list[dict], now: pd.Timestamp | None = None) -> dict:
    now = now or pd.Timestamp.now(tz="UTC")
    day = f"{now:%Y-%m-%d}"
    hist = store.kv_get(KEY_HIST) or {}
    today = hist.get(day, {})
    for g in summarize(errors):
        k = f"{g['kalla']} | {g['orsak']}"
        today[k] = today.get(k, 0) + g["antal"]
    today["_körningar"] = today.get("_körningar", 0) + 1
    hist[day] = today
    keep = sorted(hist)[-DAYS:]
    hist = {d: hist[d] for d in keep}
    store.kv_set(KEY_HIST, hist)
    return hist


def history_summary(store, days: int = 7, now: pd.Timestamp | None = None) -> dict:
    """{"dagar": n, "korningar": n, "per_kalla": {"källa | orsak": {"antal", "dagar"}}} för de senaste dagarna."""
    now = now or pd.Timestamp.now(tz="UTC")
    start = f"{now - pd.Timedelta(days=days - 1):%Y-%m-%d}"
    hist = {d: v for d, v in (store.kv_get(KEY_HIST) or {}).items() if d >= start}
    per: dict = {}
    runs = 0
    for d, v in hist.items():
        runs += v.get("_körningar", 0)
        for k, n in v.items():
            if k.startswith("_"):
                continue
            p = per.setdefault(k, {"antal": 0, "dagar": 0})
            p["antal"] += n
            p["dagar"] += 1
    return {"dagar": len(hist), "korningar": runs,
            "per_kalla": dict(sorted(per.items(), key=lambda kv: -kv[1]["antal"]))}
