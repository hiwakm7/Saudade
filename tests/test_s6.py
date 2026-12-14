"""Strategi 6 (statistisk): ingen framtidsläcka, rätt riktning per del och följande stopp (offline)."""
import numpy as np
import pandas as pd

from strategy.s6_statistisk import SPLIT, rekyl, stats, trendswing


def _daily(seed=1, n=2500, drift=0.0004):
    rng = np.random.default_rng(seed)
    idx = pd.bdate_range("2012-01-02", periods=n)
    c = 100 * np.exp(np.cumsum(drift + rng.normal(0, 0.012, n)))
    o = np.r_[c[0], c[:-1]] * (1 + rng.normal(0, 0.002, n))
    w = np.abs(rng.normal(0, 0.006, n)) * c
    return pd.DataFrame({"open": o, "high": np.maximum(o, c) + w, "low": np.minimum(o, c) - w, "close": c}, index=idx)


def test_no_lookahead_both_parts():
    d = _daily()
    cut = d.index[1800]
    for fn in (rekyl, trendswing):
        full, _ = fn(d, {})
        part, _ = fn(d[d.index < cut], {})
        key = lambda t: (t["entry_ts"], round(t["entry"], 8), t.get("exit_ts"), round(t.get("exit", 0), 8))   # noqa: E731
        done_full = [key(t) for t in full if "exit" in t and t["exit_ts"] < cut - pd.Timedelta(days=1)]
        done_part = [key(t) for t in part if "exit" in t and t["exit_ts"] < cut - pd.Timedelta(days=1)]
        assert done_full and done_full == done_part


def test_rekyl_only_long_and_entry_next_open():
    d = _daily(2)
    trades, _ = rekyl(d, {})
    assert trades and all(t["riktning"] == 1 for t in trades)
    for t in trades:
        assert t["entry"] == d.loc[t["entry_ts"], "open"]                    # handel på nästa dags öppning
        assert t["stop"] < t["entry"]


def test_trend_stop_only_tightens():
    d = _daily(3, drift=0.0008)
    trades, _ = trendswing(d, {})
    assert trades
    for t in trades:
        s = t["riktning"]
        assert (t["stop"] - t["stop0"]) * s >= -1e-9                       # stoppet flyttas bara mot vinsten


def test_stats_split_and_forward():
    d = _daily(4)
    trades, _ = trendswing(d, {})
    st = stats(trades, 0.0002, pd.Timestamp("2020-01-01"))
    n = st["alla"]["antal_affarer"]
    assert n == st["is"]["antal_affarer"] + st["oos"]["antal_affarer"]
    assert all(t["entry_ts"] < SPLIT for t in trades if t["entry_ts"] < SPLIT)
    assert "framat" in st and st["framat"]["antal_affarer"] <= st["oos"]["antal_affarer"]
