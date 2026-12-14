"""Exporterar terminalen som EN fristående HTML-fil (site/index.html) med all data inbäddad.

Används i molnet där ingen server kan vara igång mellan körningarna:
    python main.py export-terminal
Filen öppnas direkt i webbläsaren eller via GitHub Pages (grenen data-state).
"""
from __future__ import annotations

import json
import logging
from pathlib import Path

import pandas as pd

from core.base_agent import Context
from .saudade import CARD_TICKERS, CHART_TICKERS, INTERVALS
from .server import STATIC, Api, clean

log = logging.getLogger("terminal.export")
MARKER = "<script>/*STATIC_DATA*/</script>"
# Institutionella outlooks är internt underlag (agent 01 och strategi 4) och exporteras aldrig.
DATA_TAG = '<script type="application/json" id="static-data">'
ENDPOINTS = ("overview", "signals", "market", "journal", "reports", "symbols", "relevance", "analyses", "datastatus",
             "meta", "proposals", "calendar", "instruments", "facit", "alerts", "macrokeys")


def build_static(ctx: Context) -> dict:
    api = Api(ctx)
    D: dict = {}
    for method in ENDPOINTS:
        path = f"/api/{method}"
        try:
            D[path] = getattr(api, method)({})
        except Exception as e:  # noqa: BLE001 – en trasig panel ska inte stoppa exporten
            log.warning("Export %s misslyckades: %s", path, e)
            D[path] = {}
    D["news"] = api.news({"n": ["3000"]}).get("nyheter", [])
    D["insider"] = api.insider({"dagar": ["365"]}).get("affarer", [])
    # Makroserierna (/api/macro) bäddas inte in: terminalen visar makro via /api/macrokeys och /api/calendar.
    # "Vad kan vi förvänta oss" per instrument i grafens väljare
    D["expect"] = {}
    for t in CHART_TICKERS:
        try:
            D["expect"][t] = api.expect({"ticker": [t]})
        except Exception as e:  # noqa: BLE001
            log.warning("Export expect %s misslyckades: %s", t, e)
    # kursdata: grafens instrument, marknadskorten och huvudinstrument i alla tidsramar,
    # aktier med signal/kandidat/topplista på dagsnivå
    D["bars"] = {}
    for t in dict.fromkeys([*CHART_TICKERS, *CARD_TICKERS, *ctx.universe.instruments]):
        for iv in INTERVALS:
            b = api.bars({"ticker": [t], "interval": [iv], "n": ["600"]})
            if b.get("bars"):
                D["bars"][f"{t}|{iv}"] = b
    stocks = set(D["/api/signals"].get("kandidater", []))
    stocks |= {s["ticker"] for s in D["/api/signals"].get("signaler", []) if s.get("action") in ("KÖP", "SÄLJ")}
    for lst in (D["/api/market"].get("topplistor") or {}).values():
        stocks |= {x["ticker"] for x in lst}
    stocks |= {a["ticker"] for a in D["insider"][:50]}
    for t in sorted(stocks):
        if t in ctx.universe.instruments or t in CHART_TICKERS or t in CARD_TICKERS:
            continue
        b = api.bars({"ticker": [t], "interval": ["1d"], "n": ["400"]})
        if b.get("bars"):
            D["bars"][f"{t}|1d"] = b
    for b in D["bars"].values():                       # kompaktare data: heltal för tid, 4 decimaler för pris
        b["bars"] = [_compact_bar(r) for r in b.get("bars", [])]
    D["meta"] = {"skapad": pd.Timestamp.now(tz="Europe/Stockholm").strftime("%Y-%m-%d %H:%M"),
                 "skapad_utc": pd.Timestamp.now(tz="UTC").isoformat(timespec="seconds"),
                 # senaste 5m-stapelns sluttid per marknad – terminalen jämför med klockan när sidan visas
                 "senaste_data": _latest_by_market(ctx.store),
                 "demo": ctx.demo}
    return clean(D)


# ------------------------------------------------------------ behörighetsnivåer (kodlåset)
LEVEL_PAGES = {1: ["oversikt"], 2: ["oversikt", "rapporter"], 3: None}
OVERVIEW_KEYS = ("/api/datastatus", "/api/meta", "/api/proposals", "/api/calendar", "/api/symbols", "news", "expect", "meta")


def is_weekly_report(name: str) -> bool:
    """Veckovisa rapporter: omfattande veckoanalys och sammanfattningen från söndagens körning."""
    import re
    if name.startswith("analys_vecka_"):
        return True
    m = re.match(r"sammanfattning_(\d{4}-\d{2}-\d{2})", name)
    return bool(m) and pd.Timestamp(m.group(1)).weekday() == 6


def subset(D: dict, level: int) -> dict:
    """Bara den data nivån får se. Nivå 1: Översikt. Nivå 2: Översikt + veckorapporterna. Nivå 3: allt."""
    if level >= 3:
        return {**D, "_access": {"niva": 3}}
    out = {k: D[k] for k in OVERVIEW_KEYS if k in D}
    out["/api/overview"] = {"demo": (D.get("/api/overview") or {}).get("demo")}
    out["bars"] = {k: v for k, v in (D.get("bars") or {}).items() if k.split("|")[0] in CHART_TICKERS}
    acc = {"niva": level, "sidor": LEVEL_PAGES[level]}
    if level == 2:
        files = [f for f in (D.get("/api/reports") or {}).get("filer", []) if is_weekly_report(f)]
        out["/api/reports"] = {"filer": files}
        a = D.get("/api/analyses") or {}
        out["/api/analyses"] = {"vecka": a.get("vecka"), "filer": {}}
        acc["rapporter"] = "vecka"
    out["_access"] = acc
    return out


def _compact_bar(r: list) -> list:
    """[t, o, h, l, c, v] utan flyttalsbrus – samma värden som visas i grafen, mindre fil och snabbare tolkning."""
    if not r:
        return r
    t, *px = r
    v = px.pop() if len(px) >= 5 else None
    out = [int(t)] + [None if x is None else round(float(x), 4) for x in px]
    if len(r) >= 6:
        out.append(None if v is None else (int(round(v)) if abs(v) >= 100 else round(float(v), 3)))
    return out


FRESH_REF = {"cme": ("NQ=F", "ES=F"), "usa_aktie": ("AAPL", "NVDA", "QQQ"), "sverige": ("^OMX",), "krypto": ("BTC-USD",)}


def _latest_by_market(store) -> dict:
    out = {}
    for mkt, tickers in FRESH_REF.items():
        ts = [store.last_bar_ts(t, "5m") for t in tickers]
        ts = [pd.Timestamp(t) for t in ts if t]
        if ts:
            end = max(ts) + pd.Timedelta(minutes=5)
            end = end.tz_localize("UTC") if end.tzinfo is None else end
            out[mkt] = {"t": end.isoformat(timespec="seconds"), "ticker": tickers[0]}
    return out


def read_static(html: str) -> dict:
    """Läser tillbaka den inbäddade ögonblicksbilden ur en exporterad index.html (används av tester)."""
    a = html.index(DATA_TAG) + len(DATA_TAG)
    return json.loads(html[a:html.index("</script>", a)])


def export_terminal(ctx: Context, out: Path) -> dict:
    data = build_static(ctx)
    js = json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":"), default=str)
    js = js.replace("</", "<\\/")                      # får inte avsluta <script>-taggen
    tpl = STATIC.read_text(encoding="utf-8")
    if MARKER not in tpl:
        raise RuntimeError("Kunde inte bädda in data i terminal/index.html (markören saknas)")
    # JSON i en datatagg + JSON.parse är betydligt snabbare att tolka än ett lika stort JS-objekt
    html = tpl.replace(MARKER, f'{DATA_TAG}{js}</script>'
                               '<script>window.STATIC_DATA=JSON.parse(document.getElementById("static-data").textContent);</script>', 1)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(html, encoding="utf-8")
    # lägre behörighetsnivåer (bara om koder för dem finns): egna filer med bara nivåns data
    from core.lock import level_codes
    for level in (1, 2):
        f = out.with_name(f"index.niva{level}.html")
        if level in level_codes():
            sub = json.dumps(subset(data, level), ensure_ascii=False, allow_nan=False, separators=(",", ":"),
                             default=str).replace("</", "<\\/")
            f.write_text(tpl.replace(MARKER, f'{DATA_TAG}{sub}</script>'
                                     '<script>window.STATIC_DATA=JSON.parse(document.getElementById("static-data").textContent);</script>', 1),
                         encoding="utf-8")
        else:
            f.unlink(missing_ok=True)
    mb = out.stat().st_size / 1e6
    log.info("Terminal exporterad till %s (%.1f MB, %d kursserier)", out, mb, len(data["bars"]))
    return {"fil": str(out), "storlek_mb": round(mb, 1), "kursserier": len(data["bars"])}
