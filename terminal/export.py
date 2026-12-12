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
from .server import STATIC, Api, clean

log = logging.getLogger("terminal.export")
INTERVALS = ["5m", "60m", "4h", "1d", "1wk"]


def build_static(ctx: Context) -> dict:
    api = Api(ctx)
    D: dict = {}
    for path, method in (("/api/overview", "overview"), ("/api/signals", "signals"), ("/api/market", "market"),
                         ("/api/journal", "journal"), ("/api/logs", "logs"), ("/api/reports", "reports"),
                         ("/api/symbols", "symbols"), ("/api/coverage", "coverage"),
                         ("/api/relevance", "relevance"), ("/api/analyses", "analyses"),
                         ("/api/datastatus", "datastatus"), ("/api/outlooks", "outlooks")):
        try:
            D[path] = getattr(api, method)({})
        except Exception as e:  # noqa: BLE001 – en trasig panel ska inte stoppa exporten
            log.warning("Export %s misslyckades: %s", path, e)
            D[path] = {}
    D["news"] = api.news({"n": ["3000"]}).get("nyheter", [])
    D["insider"] = api.insider({"dagar": ["365"]}).get("affarer", [])
    base = api.macro({})
    D["macro_base"] = {k: v for k, v in base.items() if k != "data"}
    D["macro_series"] = {}
    for s in base.get("serier", []):
        m = api.macro({"serie": [s["series_id"]], "ar": ["20"]})
        D["macro_series"][s["series_id"]] = {"namn": m.get("namn"), "data": m.get("data", [])}
    # kursdata: huvudinstrument i alla tidsramar, aktier med signal/kandidat/topplista på dagsnivå
    D["bars"] = {}
    for t in ctx.universe.instruments:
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
        if t in ctx.universe.instruments:
            continue
        b = api.bars({"ticker": [t], "interval": ["1d"], "n": ["400"]})
        if b.get("bars"):
            D["bars"][f"{t}|1d"] = b
    D["meta"] = {"skapad": pd.Timestamp.now(tz="Europe/Stockholm").strftime("%Y-%m-%d %H:%M"),
                 "demo": ctx.demo}
    return clean(D)


def export_terminal(ctx: Context, out: Path) -> dict:
    data = build_static(ctx)
    js = json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":"), default=str)
    js = js.replace("</", "<\\/")                      # får inte avsluta <script>-taggen
    html = STATIC.read_text(encoding="utf-8").replace(
        "<script>\nconst TABS", f"<script>window.STATIC_DATA={js};</script>\n<script>\nconst TABS", 1)
    if "window.STATIC_DATA" not in html:
        raise RuntimeError("Kunde inte bädda in data i terminal/index.html")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(html, encoding="utf-8")
    mb = out.stat().st_size / 1e6
    log.info("Terminal exporterad till %s (%.1f MB, %d kursserier)", out, mb, len(data["bars"]))
    return {"fil": str(out), "storlek_mb": round(mb, 1), "kursserier": len(data["bars"])}
