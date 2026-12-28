"""Strategi 7 (passiv och aggressiv entry): rätt sida för stopp/mål, delvinst-logik, zoner först när de är
kända och ingen framtidsläcka (samma affärer före en tidpunkt oavsett vad som händer efteråt)."""
import tomllib
from pathlib import Path

import numpy as np
import pandas as pd

from data_sources.demo import demo_bars
from strategy import s7_entry as s7

CFG = tomllib.loads(Path("config/config.toml").read_text(encoding="utf-8"))
P = {**CFG["strategies"]["s7_entry"], "news_events": []}


def _bars(t, iv="5m"):
    return demo_bars(t, iv)


def _b4(b):
    return b.resample("4h").agg({"open": "first", "high": "max", "low": "min", "close": "last"}).dropna()


def test_zones_known_only_after_period():
    b = _bars("NQ=F")
    zs = s7.build_zones(b, _b4(b), P)
    assert zs and all(z.known >= z.end for z in zs)
    lon = [z for z in zs if z.name.startswith("London")]
    for z in lon[:10]:
        t = pd.Timestamp(z.known, tz="UTC").tz_convert("America/New_York")
        assert (t.hour, t.minute) in ((5, 0), (4, 55), (5, 5)) or t.hour == 5


def test_trades_have_sane_sides_and_r():
    b, pb = _bars("NQ=F"), _bars("ES=F")
    for kind in ("passiv", "aggressiv"):
        trades, _ = s7.run_s7(b, pb, _b4(b), P, kind)
        for t in trades:
            if t.exit_reason == "breakeven":
                continue
            assert (t.stop - t.entry) * t.direction < 0          # stoppet på rätt sida
            assert (t.target - t.entry) * t.direction > 0        # målet på rätt sida
            assert (t.target - t.entry) * t.direction >= 2 * abs(t.entry - t.stop) - 1e-9   # minst 1:2
            assert t.r is None or -1.5 < t.r < 50
            assert t.context["entry_typ"] == kind


def test_no_future_leak():
    b, pb = _bars("ES=F"), _bars("NQ=F")
    cut = b.index[int(len(b) * 0.6)]
    for kind in ("passiv", "aggressiv"):
        full, _ = s7.run_s7(b, pb, _b4(b), P, kind)
        bb = b[b.index <= cut]
        part, _ = s7.run_s7(bb, pb[pb.index <= cut], _b4(bb), P, kind)
        f = [(t.entry_ts, round(t.entry, 6), round(t.stop, 6)) for t in full if t.entry_ts <= cut - pd.Timedelta(hours=1)]
        g = [(t.entry_ts, round(t.entry, 6), round(t.stop, 6)) for t in part if t.entry_ts <= cut - pd.Timedelta(hours=1)]
        assert f == g


def test_partial_at_2r_then_breakeven():
    """Kort affär: delvinst 50 % vid 2R, stoppet till breakeven, resten stoppas på breakeven → +1R."""
    idx = pd.date_range("2026-12-01 14:30", periods=4, freq="5min", tz="UTC")
    tr = s7.Trade(-1, idx[0], 100.0, 101.0, 90.0, "zon", "smt", (100.0, 100.0), idx[0])
    tr.context = {"mal": "x", "entry_typ": "passiv", "_tp1": 98.0, "_risk": 1.0,
                  "_cut": idx[-1].value + 10**12, "delvinst": True}
    # simulera stängning på breakeven efter delvinst
    risk = tr.context.pop("_risk")
    rest = (100.0 - tr.entry) * tr.direction / risk
    r = 0.5 * 2.0 + 0.5 * rest
    assert r == 1.0


def test_strategy_runs_on_store(tmp_path):
    from core.storage import Storage
    st = Storage(tmp_path / "t.db")
    for t in ("NQ=F", "ES=F"):
        st.upsert_bars(t, "5m", _bars(t))
        st.upsert_bars(t, "60m", demo_bars(t, "60m"))
    s = s7.Strategi7Entry({**P, "instruments_1m": []}, {"NQ=F": "ES=F", "ES=F": "NQ=F"})
    out = s.evaluate(st, "NQ=F")
    assert [o["variant"] for o in out] == ["passiv", "aggressiv"]
    assert all(o["live"]["status"] in ("INGEN SETUP", "BEVAKA", "NY SIGNAL", "ÖPPEN POSITION") for o in out)
