"""Rapporthistorik ur SEC EDGAR: bara 8-K med punkt 2.02, tiden tolkas som New York."""
import pandas as pd

from data_sources import market


class _Resp:
    def __init__(self, data):
        self._d = data

    def raise_for_status(self):
        pass

    def json(self):
        return self._d


class _Session:
    def get(self, url, timeout=None):
        if "company_tickers" in url:
            return _Resp({"0": {"ticker": "AAPL", "cik_str": 320193}})
        assert "CIK0000320193" in url
        now = pd.Timestamp.now(tz="America/New_York")
        y = now.year - 1
        return _Resp({"filings": {"recent": {
            "form": ["8-K", "8-K", "10-Q", "8-K"],
            "items": ["2.02,9.01", "5.07", "", "2.02"],
            "acceptanceDateTime": [f"{y}-10-31T16:30:26.000Z", f"{y}-02-01T16:05:00.000Z",
                                   f"{y}-11-01T06:01:00.000Z", "2001-01-17T16:31:00.000Z"]}}})


def test_only_item_202_within_years_in_new_york_time():
    market._SEC_CIK.clear()
    out = market.fetch_earnings_history_sec(_Session(), "AAPL", years=6)
    assert len(out) == 1
    t = out[0]
    assert str(t.tz) == "America/New_York" and (t.hour, t.minute) == (16, 30)
    market._SEC_CIK.clear()
