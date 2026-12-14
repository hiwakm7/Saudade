"""Strategi 5 (aggressiv): regler som alltid ska gälla, oavsett data (offline, syntetiska kurser)."""
import numpy as np
import pandas as pd
import pytest

from strategy.s5_aggressiv import _HTF, _target, run_s5

NY = "America/New_York"
WIN = [(2 * 60, 5 * 60), (9 * 60 + 30, 12 * 60)]
BAR = pd.Timedelta(minutes=5)


def _bars(r, idx, seed=3):
    c = 100 * np.exp(np.cumsum(r))
    o = np.r_[c[0], c[:-1]]
    w = np.abs(np.random.default_rng(seed).normal(0, 0.0008, len(c))) * c
    return pd.DataFrame({"open": o, "high": np.maximum(o, c) + w, "low": np.minimum(o, c) - w, "close": c,
                         "volume": 1.0}, index=idx)


def _market(seed, days=90):
    n = days * 288
    idx = pd.date_range("2026-06-01", periods=n, freq="5min", tz="UTC")
    rng = np.random.default_rng(seed)
    r1 = rng.normal(0, 0.0012, n)
    r2 = r1 * 0.8 + rng.normal(0, 0.0006, n)
    b5, p5 = _bars(r1, idx), _bars(r2, idx, seed + 100)
    b4 = b5.resample("4h", offset="2h").agg({"open": "first", "high": "max", "low": "min", "close": "last",
                                             "volume": "sum"}).dropna()
    news = np.array([pd.Timestamp("2026-06-03 13:30", tz="UTC").value + k * 3 * 86400 * 10**9 for k in range(30)],
                    dtype=np.int64)
    return b5, p5, b4, news


@pytest.fixture(scope="module")
def runs():
    out = {"intradag": [], "swing": []}
    for seed in range(1, 9):
        b5, p5, b4, news = _market(seed)
        for mode in out:
            tr, _, _ = run_s5(b5, p5, b4, {"require_smt": False}, "P", mode, news)
            out[mode] += [(t, news) for t in tr]
    return out


def test_enough_trades_to_check_rules(runs):
    assert len(runs["intradag"]) >= 5 and len(runs["swing"]) >= 20


@pytest.mark.parametrize("mode", ["intradag", "swing"])
def test_stop_and_target_geometry(runs, mode):
    for t, _ in runs[mode]:
        risk = abs(t.entry - t.stop)
        assert (t.stop - t.entry) * t.direction < 0                       # stopp på fel sida = fel
        assert (t.target - t.entry) * t.direction >= 2 * risk * (1 - 1e-9)   # minst 1:2


@pytest.mark.parametrize("mode", ["intradag", "swing"])
def test_no_entry_around_news(runs, mode):
    q = 15 * 60 * 10**9
    for t, news in runs[mode]:
        s, e = t.entry_ts.value, (t.entry_ts + BAR).value
        assert not ((news >= s - q) & (news <= e + q)).any()


def test_intraday_only_in_sessions_and_closed_by_lunch(runs):
    for t, news in runs["intradag"]:
        end = (t.entry_ts + BAR).tz_convert(NY)
        m = end.hour * 60 + end.minute
        assert any(a < m <= b for a, b in WIN), f"entry {end} utanför London/NY AM"
        assert t.exit_ts is not None and t.exit_reason in ("mål", "stopp", "sessionsslut", "nyheter")
        cut = end.normalize() + pd.Timedelta(hours=12)
        if cut <= end:
            cut += pd.Timedelta(days=1)
        assert t.exit_ts.tz_convert(NY) + BAR <= cut + BAR                # stängd senast vid lunch
        q = 15 * 60 * 10**9                                               # ingen öppen position över en nyhet
        assert not ((news > (t.entry_ts + BAR).value + q) & (news < t.exit_ts.value)).any()


def test_swing_exits_only_on_target_or_stop(runs):
    assert {t.exit_reason for t, _ in runs["swing"] if t.exit_reason} <= {"mål", "stopp"}


def test_no_lookahead():
    b5, p5, b4, news = _market(4)
    full, _, _ = run_s5(b5, p5, b4, {"require_smt": False}, "P", "swing", news)
    cut = b5.index[int(len(b5) * 0.7)]
    part, _, _ = run_s5(b5[b5.index < cut], p5[p5.index < cut], b4[b4.index + pd.Timedelta(hours=4) <= cut],
                        {"require_smt": False}, "P", "swing", news)
    key = lambda t: (t.entry_ts, round(t.entry, 8), round(t.stop, 8), round(t.target, 8))   # noqa: E731
    done = [key(t) for t in full if t.exit_ts is not None and t.exit_ts < cut - BAR]
    assert done and done == [key(t) for t in part if t.exit_ts is not None and t.exit_ts < cut - BAR]


def test_smt_required_blocks_when_pair_confirms():
    b5, _, b4, news = _market(2)
    tr, _, _ = run_s5(b5, b5.copy(), b4, {"require_smt": True}, "P", "swing", news)
    assert tr == []                                     # paret gör alltid samma topp → ingen divergens


def test_htf_trend_and_target_choice():
    idx = pd.date_range("2026-01-01", periods=12, freq="4h", tz="UTC")
    hi = [10, 11, 12, 11, 10, 9, 10, 9.5, 8, 7, 6, 5]
    b4 = pd.DataFrame({"open": hi, "high": [x + 0.5 for x in hi], "low": [x - 0.5 for x in hi],
                       "close": hi, "volume": 1.0}, index=idx)
    htf = _HTF(b4, 2, 60)
    htf.advance(idx[-1] + pd.Timedelta(hours=4))
    assert htf.trend == -1                              # stängde under senaste svängbotten
    price, why = _target(-1, 9.0, 0.5, 2.0, htf, [7.9, 8.6], [])
    assert price == 7.9 and "5m" in why                 # närmaste botten med minst 2R (8,6 ger bara 0,8R)
    price, why = _target(-1, 9.0, 5.0, 2.0, htf, [], [])
    assert price == -1.0 and why == "2R"                # ingen nivå långt nog → 2R


def test_futures_close_2230_stockholm_and_stocks_regular_hours():
    from strategy.s5_aggressiv import Strategi5Aggressiv
    s = Strategi5Aggressiv({"stocks": ["AAPL"], "intraday_close": "22:30", "intraday_close_tz": "Europe/Stockholm"}, {})
    fut, stock = s.params_for("NQ=F"), s.params_for("AAPL")
    assert fut["intraday_close"] == "22:30" and stock["sessions"] == {"ordinarie": ["09:30", "16:00"]}
    assert stock["window_all_variants"] and stock["intraday_close"] == "16:00"
    n_fut = n_stock = 0
    for seed in range(1, 7):
        b5, p5, b4, news = _market(seed)
        for t, _ in [(t, None) for t in run_s5(b5, p5, b4, {**fut, "require_smt": False}, "P", "intradag", news)[0]]:
            end = (t.entry_ts + BAR).tz_convert("Europe/Stockholm")
            cut = end.normalize() + pd.Timedelta(hours=22, minutes=30)
            cut = cut if cut > end else cut + pd.Timedelta(days=1)
            assert t.exit_ts is None or t.exit_ts.tz_convert("Europe/Stockholm") < cut
            n_fut += 1
        for mode in ("intradag", "swing"):
            for t in run_s5(b5, p5, b4, {**stock, "require_smt": False}, "P", mode, news)[0]:
                e = (t.entry_ts + BAR).tz_convert(NY)
                assert 9 * 60 + 30 < e.hour * 60 + e.minute <= 16 * 60      # bara ordinarie handel
                n_stock += 1
    assert n_fut > 0 and n_stock > 0
