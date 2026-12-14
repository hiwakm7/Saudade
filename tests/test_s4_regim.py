"""Strategi 4 (agent 05:s egen regimstrategi) och att outlooks aldrig syns utåt."""
import numpy as np
import pandas as pd
import pytest

from strategy.base import MarketContext
from strategy.backtester import run_backtest
from strategy.s4_regim import Strategi4Regim, outlook_factor, seasonal_factor


def _px(n=900, drift=0.0006, seed=1, start="2020-01-01"):
    rng = np.random.default_rng(seed)
    idx = pd.bdate_range(start, periods=n)
    c = 100 * np.exp(np.cumsum(drift + rng.normal(0, 0.01, n)))
    return pd.DataFrame({"open": c, "high": c * 1.005, "low": c * 0.995, "close": c, "adj_close": c,
                         "volume": 1.0}, index=idx)


def _views(rows):
    return pd.DataFrame(rows, columns=["tillgang", "riktning", "publicerad", "horisont_slut"])


def test_outlook_factor_only_after_publication_and_within_horizon():
    idx = pd.bdate_range("2026-09-01", "2026-12-31")
    v = _views([("^GSPC", "UPP", "2026-10-15", "2026-11-30")])
    f = outlook_factor(v, "ES=F", idx)
    assert f[idx <= "2026-10-15"].eq(0).all()                     # publiceringsdagen räknas inte
    assert f[(idx > "2026-10-15") & (idx <= "2026-11-30")].eq(1).all()
    assert f[idx > "2026-11-30"].eq(0).all()


def test_macro_views_map_to_asset_class():
    idx = pd.bdate_range("2026-12-02", periods=5)
    v = _views([("DFEDTARU", "UPP", "2026-12-01", "2027-12-31"), ("DX-Y.NYB", "UPP", "2026-12-01", "2027-12-31")])
    assert outlook_factor(v, "NQ=F", idx).eq(-1).all()            # högre styrränta = motvind för aktier
    assert outlook_factor(v, "GC=F", idx).eq(-1).all()            # och för guld (plus starkare dollar)
    assert outlook_factor(v, "CL=F", idx).eq(-1).all()            # olja påverkas bara av dollarn här
    assert outlook_factor(_views([("DGS10", "NED", "2026-12-01", "2027-12-31")]), "ES=F", idx).eq(1).all()


def test_seasonality_uses_only_earlier_years():
    px = _px(2600, seed=3, start="2010-01-01")
    base = seasonal_factor(px["close"])
    late = px.copy()
    late.loc[late.index.year == late.index.year.max(), "close"] *= 3   # sista årets data ändras kraftigt
    assert seasonal_factor(late["close"])[px.index.year < px.index.year.max()].equals(
        base[px.index.year < px.index.year.max()])


@pytest.mark.parametrize("cut", [500, 700])
def test_no_lookahead(cut):
    px = _px()
    m = MarketContext(symbol="NQ=F")
    full = Strategi4Regim().generate_positions(px, m)
    part = Strategi4Regim().generate_positions(px.iloc[:cut], m)
    assert full.iloc[:cut].equals(part)                           # framtida data ändrar inte gamla positioner
    res = run_backtest(px, full)
    assert np.allclose(res.positions.iloc[1:].to_numpy(), full.iloc[:-1].to_numpy())


def test_short_only_for_futures_and_crypto():
    px = _px(900, drift=-0.002, seed=2)
    assert (Strategi4Regim(entry_score=2).generate_positions(px, MarketContext(symbol="NQ=F")) < 0).any()
    assert (Strategi4Regim(entry_score=2).generate_positions(px, MarketContext(symbol="AAPL")) >= 0).all()


def test_explain_never_names_sources():
    px = _px()
    v = pd.DataFrame([{"tillgang": "NQ=F", "riktning": "UPP", "publicerad": "2021-01-01", "horisont_slut": "2030-01-01",
                       "institution": "Hemlig Bank", "sammanfattning": "hemlig text"}])
    txt = " ".join(Strategi4Regim(views=v).explain(px, MarketContext(symbol="NQ=F")))
    assert "Intern prognosbild: stödjer köp" in txt and "Hemlig" not in txt and "hemlig" not in txt


def test_terminal_and_reports_do_not_expose_outlooks():
    from pathlib import Path
    from terminal.export import ENDPOINTS
    html = (Path(__file__).resolve().parents[1] / "terminal" / "index.html").read_text(encoding="utf-8")
    assert "outlooks" not in ENDPOINTS and "/api/outlooks" not in html and "p-outlooks" not in html
    import analysis.bias as bias
    assert not hasattr(bias, "consensus_factor")
