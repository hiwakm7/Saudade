"""Prognos mot utfall: sparar dagens köp-/säljläge och jämför det med vad marknaden sedan gjorde.

Morgonanalysen sparar läget för dagen (kv "prognos:dag:ÅÅÅÅ-MM-DD", datum = handelsdagen i New York)
och söndagens veckorapport läget för veckan ("prognos:vecka:…"). När handelsdagen (eller veckans fem
handelsdagar) har en stängning räknas utfallet:

  - riktning: läget KÖP/SÄLJ mot tecknet på rörelsen från priset när prognosen gjordes till stängningen.
    NEUTRALT räknas inte som träff eller miss – det redovisas för sig (stannade rörelsen inom ½ normal
    rörelse för perioden?).
  - nivåer: nåddes den bevakade nivån ovanför (dagens högsta) respektive nedanför (dagens lägsta)?

Träffsäkerheten jämförs alltid med en enkel jämförelse: hur ofta samma instrument gick upp under samma
perioder ("alltid köp"). En träffsäkerhet som inte slår den säger inte mycket.

historical_check() spelar upp prisdelen av läget (trend, momentum, historiska analoger) bakåt i tiden
med bara data som var känd vid varje tidpunkt. Strategierna, likviditeten, VIX m.fl. sparas inte bakåt
och ingår därför inte där. Inga påhittade tal – n anges alltid. Beslutsunderlag, inte rådgivning.
"""
from __future__ import annotations

import math
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from analysis.bias import NEUTRAL, TRADING_DAYS, analogs, direction, lage_of, momentum_factor, svp, trend_factor

NY = ZoneInfo("America/New_York")
FOCUS = ["NQ=F", "ES=F", "GC=F", "SI=F", "AAPL", "MSFT", "GOOGL", "AMZN", "NVDA", "META", "TSLA"]
SHORT = {"NQ=F": "NQ", "ES=F": "ES", "GC=F": "Guld (GC)", "SI=F": "Silver (SI)"}
HORIZONS = {"dag": 1, "vecka": 5}


def _key(h: str, day: str) -> str:
    return f"prognos:{h}:{day}"


def _ukey(h: str, day: str) -> str:
    return f"prognos_utfall:{h}:{day}"


def trade_day(now: pd.Timestamp | None = None) -> str:
    """Handelsdagen prognosen gäller: dagens datum i New York (lördag/söndag → måndag)."""
    now = pd.Timestamp(now or pd.Timestamp.now(tz="UTC"))
    now = (now.tz_localize("UTC") if now.tzinfo is None else now).tz_convert(NY)
    d = now.normalize().tz_localize(None)
    while d.weekday() >= 5:
        d += pd.Timedelta(days=1)
    return f"{d:%Y-%m-%d}"


def _f(x):
    try:
        x = float(x)
    except (TypeError, ValueError):
        return None
    return x if math.isfinite(x) else None


def _daily(store, sym: str) -> pd.DataFrame:
    px = store.get_prices(sym)
    if px.empty:
        return px
    d = px[["high", "low", "close"]].astype(float).dropna(subset=["close"])
    d.index = pd.DatetimeIndex(d.index)
    if getattr(d.index, "tz", None) is not None:
        d.index = d.index.tz_localize(None)
    return d[~d.index.duplicated(keep="last")].sort_index()


def _band(d: pd.DataFrame, before: pd.Timestamp, n: int) -> float | None:
    """½ normal rörelse för perioden (n dagar), räknad på dagarna före prognosdagen."""
    r = np.log(d.loc[d.index < before, "close"]).diff().dropna().iloc[-250:]
    return 0.5 * float(r.std()) * math.sqrt(n) if len(r) >= 60 else None


# ------------------------------------------------------------ spara
def record(store, results: list[dict], h: str = "dag", now: pd.Timestamp | None = None) -> dict:
    """Sparar läget från bias.assess_all. Skrivs över om samma dag sparas igen (senaste bedömningen gäller)."""
    day = trade_day(now)
    rows = {}
    for r in results:
        if r.get("saknas") or _f(r.get("senaste")) is None:
            continue
        nv = r.get("nivaer", [])
        up = next((l for l in nv if l.get("sida") == "ovanför"), None)
        dn = next((l for l in nv if l.get("sida") == "under"), None)
        rows[r["ticker"]] = {"namn": r.get("namn") or r["ticker"], "lage": r["lage"], "riktning": direction(r["lage"]),
                             "poang": r.get("poang"), "sakerhet": r.get("sakerhet"), "ref": _f(r["senaste"]),
                             "upp": _f(up["pris"]) if up else None, "upp_namn": up["namn"] if up else None,
                             "ned": _f(dn["pris"]) if dn else None, "ned_namn": dn["namn"] if dn else None}
    rec = {"horisont": h, "datum": day, "skapad": pd.Timestamp(now or pd.Timestamp.now(tz="UTC")).isoformat(),
           "rader": rows}
    if rows:
        store.kv_set(_key(h, day), rec)
    return rec


# ------------------------------------------------------------ utvärdera
def evaluate(store, h: str, day: str, now: pd.Timestamp | None = None) -> dict | None:
    """Utfallet för prognosen h/day. Slutligt när alla perioders stängningar finns och perioden är över;
    annars preliminärt (räknat på senaste stängningen). Slutliga utfall sparas och räknas inte om."""
    done = store.kv_get(_ukey(h, day))
    if done:
        return done
    rec = store.kv_get(_key(h, day))
    if not rec:
        return None
    n = HORIZONS[h]
    start = pd.Timestamp(day)
    now = pd.Timestamp(now or pd.Timestamp.now(tz="UTC"))
    now_ny = (now.tz_localize("UTC") if now.tzinfo is None else now).tz_convert(NY).tz_localize(None)
    rows, final_all = [], True
    for sym, p in rec["rader"].items():
        d = _daily(store, sym)
        win = d[d.index.normalize() >= start].iloc[:n] if not d.empty else d
        if win.empty:
            rows.append({"ticker": sym, **p, "status": "väntar"})
            final_all = False
            continue
        last_day = win.index[-1].normalize()
        final = len(win) >= n and now_ny >= last_day + pd.Timedelta(hours=18)   # stängningen satt (18:00 NY)
        final_all &= final
        close, hi, lo = float(win["close"].iloc[-1]), float(win["high"].max()), float(win["low"].min())
        move = close / p["ref"] - 1
        band = _band(d, start, n)
        hit = None if not p["riktning"] else bool(np.sign(move) == p["riktning"])
        side = None if p["riktning"] or band is None else bool(abs(move) < band)
        rows.append({"ticker": sym, **p, "status": "slutligt" if final else "preliminärt", "stangning": close,
                     "rorelse": move, "upp_gick": move > 0, "traff": hit, "sidled": side,
                     "upp_nadd": None if p.get("upp") is None else bool(hi >= p["upp"]),
                     "ned_nadd": None if p.get("ned") is None else bool(lo <= p["ned"]),
                     "till": f"{last_day:%Y-%m-%d}"})
    out = {"horisont": h, "datum": day, "slutligt": final_all, "rader": rows,
           "utvarderad": now.isoformat(timespec="seconds")}
    if final_all:
        store.kv_set(_ukey(h, day), out)
    return out


def previous_day(store, h: str, before: str) -> str | None:
    """Senaste sparade prognosdag före `before`."""
    days = sorted(k.split(":")[-1] for k in store.kv_keys(f"prognos:{h}:"))
    days = [x for x in days if x < before]
    return days[-1] if days else None


def track_record(store, h: str = "dag", now: pd.Timestamp | None = None) -> dict:
    """Träffsäkerhet över alla utvärderade prognoser (slutliga), med jämförelsen "alltid köp"."""
    rows = []
    for k in sorted(store.kv_keys(f"prognos:{h}:")):
        e = evaluate(store, h, k.split(":")[-1], now)
        if e and e["slutligt"]:
            rows += [{**r, "datum": e["datum"]} for r in e["rader"] if r.get("status") == "slutligt"]
    return stats(rows)


def stats(rows: list[dict]) -> dict:
    dirr = [r for r in rows if r.get("traff") is not None]
    neu = [r for r in rows if r.get("riktning") == 0 and r.get("sidled") is not None]
    up = [r for r in dirr if r.get("upp_gick") is not None]      # samma tillfällen som de riktade prognoserna

    def rate(xs, key):
        return (sum(1 for x in xs if x[key]) / len(xs)) if xs else None

    by_sak = {s: {"n": len(g), "traff": rate(g, "traff")}
              for s in ("hög", "medel", "låg") if (g := [r for r in dirr if r.get("sakerhet") == s])}
    by_sym = {}
    for r in dirr:
        by_sym.setdefault(r["ticker"], []).append(r)
    return {"n_prognoser": len(rows), "n_dagar": len({r["datum"] for r in rows}),
            "n_riktning": len(dirr), "traff": rate(dirr, "traff"),
            "alltid_kop": rate(up, "upp_gick"), "n_neutral": len(neu), "neutral_sidled": rate(neu, "sidled"),
            "per_sakerhet": by_sak,
            "per_instrument": {s: {"n": len(g), "traff": rate(g, "traff")} for s, g in by_sym.items()}}


# ------------------------------------------------------------ prisdelen bakåt i tiden
def historical_check(store, symbols: list[str] | None = None, h: str = "dag", days: int = 500) -> dict:
    """Spelar upp trend + momentum + historiska analoger (prisdelen av läget) de senaste `days`
    handelsdagarna. Varje bedömning använder bara stängningar fram till den dagen; utfallet är
    rörelsen de följande TRADING_DAYS[h] dagarna. Returnerar statistik per instrument och totalt."""
    from analysis.market_data import series_of
    n = TRADING_DAYS[h]
    out, allrows = {}, []
    for sym in symbols or FOCUS:
        s = series_of(store, sym)
        if len(s) < 300 + days // 2:
            continue
        idx = range(max(260 + n, len(s) - days - n), len(s) - n)
        rows = []
        for i in idx:
            hist = s.iloc[: i + 1]
            fs = [f for f in (trend_factor(hist), momentum_factor(hist, False)) if f]
            an = analogs(hist, h, False)
            if an and an["villkorad"]:
                tilt = an["p_upp"] - an["p_ned"]
                fs.append({"poang": 1 if tilt >= 0.15 else -1 if tilt <= -0.15 else 0})
            lage = lage_of(sum(f["poang"] for f in fs))
            move = float(s.iloc[i + n] / s.iloc[i] - 1)
            dr = direction(lage)
            rows.append({"ticker": sym, "datum": f"{s.index[i]:%Y-%m-%d}", "riktning": dr, "lage": lage,
                         "traff": None if not dr else bool(np.sign(move) == dr), "upp_gick": move > 0,
                         "sidled": None, "rorelse": move})
        st = stats(rows)
        st["fran"], st["till"] = rows[0]["datum"], rows[-1]["datum"]
        out[sym] = st
        allrows += rows
    tot = stats(allrows)
    return {"horisont": h, "per_instrument": out, "totalt": tot}


# ------------------------------------------------------------ rapportblock
def _pct(x) -> str:
    return "–" if x is None else svp(x, 0, sign=False)


def _sv(x, dec=2) -> str:
    from analysis.bias import sv
    return "–" if x is None else sv(x, dec)


def _yn(x) -> str:
    return "–" if x is None else "ja" if x else "nej"


def outcome_rows(e: dict) -> list[list[str]]:
    rows = []
    for r in e["rader"]:
        name = SHORT.get(r["ticker"], r["ticker"])
        if r.get("status") == "väntar":
            rows.append([name, r["lage"].capitalize(), "–", "–", "väntar på stängning", "–", "–"])
            continue
        res = "✓ rätt" if r["traff"] else "✗ fel" if r["traff"] is False else \
            ("sidled ✓" if r.get("sidled") else "rörde sig ✗" if r.get("sidled") is False else "ingen riktning")
        rows.append([name, r["lage"].capitalize(), r.get("sakerhet") or "–", svp(r["rorelse"]), res,
                     _yn(r.get("upp_nadd")) + (f" ({_sv(r['upp'])})" if r.get("upp") is not None else ""),
                     _yn(r.get("ned_nadd")) + (f" ({_sv(r['ned'])})" if r.get("ned") is not None else "")])
    return rows


def summary_line(e: dict) -> str:
    d = [r for r in e["rader"] if r.get("traff") is not None]
    hits = sum(1 for r in d if r["traff"])
    neu = [r for r in e["rader"] if r.get("riktning") == 0 and r.get("status") != "väntar"]
    txt = f"{hits} av {len(d)} riktade prognoser rätt" if d else "Inga riktade prognoser (alla neutrala)"
    if neu:
        txt += f"; {len(neu)} neutrala"
    return txt + (" (preliminärt – stängningen är inte satt)" if not e["slutligt"] else "") + "."


def track_lines(t: dict, label: str = "dagsprognoserna") -> list[str]:
    if not t["n_riktning"]:
        return [f"Ingen utvärderad historik för {label} än – träffsäkerheten byggs upp från och med nu."]
    out = [f"Sedan start: {_pct(t['traff'])} rätt riktning (n {t['n_riktning']} riktade prognoser över "
           f"{t['n_dagar']} dagar). Jämförelse – instrumenten gick upp {_pct(t['alltid_kop'])} av gångerna "
           f"(\"alltid köp\")."]
    for s, v in t["per_sakerhet"].items():
        out.append(f"Säkerhet {s}: {_pct(v['traff'])} rätt (n {v['n']}).")
    if t["n_neutral"]:
        out.append(f"Neutrala: stannade inom ½ normal rörelse {_pct(t['neutral_sidled'])} av gångerna "
                   f"(n {t['n_neutral']}).")
    if t["n_riktning"] < 30:
        out.append("Underlaget är litet (under 30) – siffrorna kan svänga mycket.")
    return out


COLS = ["Instrument", "Prognos", "Säkerhet", "Rörelse", "Utfall", "Nådde nivån ovanför", "Nådde nivån under"]


def section(store, h: str, day: str | None, title: str, now: pd.Timestamp | None = None) -> dict | None:
    """Avsnitt "prognos mot utfall" för rapporterna, eller None om ingen prognos finns sparad."""
    from analysis.market_story import _list, _table, _text
    e = evaluate(store, h, day, now) if day else None
    t = track_record(store, h, now)
    if not e and not t["n_prognoser"]:
        return None
    blocks = []
    if e:
        blocks.append(_text(summary_line(e)))
        blocks.append(_table(COLS, outcome_rows(e), f"Prognosen från {e['datum']}"))
    lines = track_lines(t, "dagsprognoserna" if h == "dag" else "veckoprognoserna")
    hc = (store.kv_get("prognos:historik") or {}).get(h, {}).get("totalt")
    if hc and hc.get("n_riktning"):
        lines.append(f"Bakåt i tiden (bara prisdelen: trend, momentum, analoger): {_pct(hc['traff'])} rätt mot "
                     f"{_pct(hc['alltid_kop'])} för \"alltid köp\" (n {hc['n_riktning']}).")
    blocks.append(_list(lines, "Träffsäkerhet över tid"))
    blocks.append(_text("Rörelse = från priset när prognosen gjordes till stängningen. Rätt = KÖP och upp eller SÄLJ "
                        "och ned. Neutralt räknas inte som träff eller miss."))
    return {"id": f"prognos_{h}", "rubrik": title, "block": blocks}


def historical_section(hc: dict) -> dict:
    from analysis.market_story import _list, _table, _text
    rows = []
    for sym, v in hc["per_instrument"].items():
        rows.append([SHORT.get(sym, sym), str(v["n_riktning"]), _pct(v["traff"]), _pct(v["alltid_kop"]),
                     f"{v['fran']} – {v['till']}"])
    t = hc["totalt"]
    pts = [f"Totalt {_pct(t['traff'])} rätt riktning (n {t['n_riktning']}) mot {_pct(t['alltid_kop'])} uppdagar."]
    return {"id": "prognos_historik", "rubrik": "Prisdelen av läget bakåt i tiden", "block": [
        _list(pts),
        _table(["Instrument", "Riktade prognoser", "Rätt", "Gick upp (alltid köp)", "Period"], rows),
        _text("Bara trend, momentum och historiska analoger – strategierna, likviditeten och VIX sparas inte "
              "bakåt och ingår inte. Varje dag bedöms med data som var känd då.")]}


__all__ = ["record", "evaluate", "track_record", "historical_check", "section", "historical_section",
           "previous_day", "trade_day", "summary_line", "track_lines", "FOCUS", "SHORT"]
