"""ForexFactory-kalendern: tolkning, lagring, spärr, terminalens kalender och rapporternas händelser (offline)."""
import pandas as pd
import pytest

from core.storage import Storage
from data_sources import forexfactory as ff

ITEMS = [
    {"title": "CPI m/m", "country": "USD", "date": "2026-12-16T08:30:00-05:00", "impact": "High",
     "forecast": "0.3%", "previous": "0.2%"},
    {"title": "Core PPI m/m", "country": "USD", "date": "2026-12-15T08:30:00-05:00", "impact": "High",
     "forecast": "0.2%", "previous": "0.3%"},
    {"title": "Current Account", "country": "USD", "date": "2026-12-18T08:30:00-05:00", "impact": "Low",
     "forecast": "-324B", "previous": "-246B"},
    {"title": "German ifo", "country": "EUR", "date": "2026-12-15T04:00:00-05:00", "impact": "High",
     "forecast": "", "previous": ""},
    {"title": "Trasig", "country": "USD", "date": "inte ett datum", "impact": "High"},
]
NOW = pd.Timestamp("2026-12-14 12:00", tz="UTC")


@pytest.fixture
def store(tmp_path):
    return Storage(tmp_path / "t.db")


def test_parse_keeps_only_usd_and_converts_to_utc():
    rows = ff.parse(ITEMS, ["USD"])
    assert [r["title"] for r in rows] == ["CPI m/m", "Core PPI m/m", "Current Account"]
    assert rows[1]["ts"] == "2026-12-15T13:30:00Z" and rows[1]["impact"] == "HIGH"
    assert rows[2]["impact"] == "LOW"


def test_save_is_idempotent_and_updates_forecast(store):
    ff.save(store, ff.parse(ITEMS, ["USD"]), NOW)
    changed = [dict(ITEMS[1], forecast="0.4%")]
    ff.save(store, ff.parse(changed, ["USD"]), NOW)
    df = ff.load(store)
    assert len(df) == 3 and df.loc[df.title == "Core PPI m/m", "forecast"].item() == "0.4%"
    assert ff.last_fetched(store) == NOW


class _Resp:
    def __init__(self, code, data=None):
        self.status_code, self._d = code, data

    def json(self):
        return self._d

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(self.status_code)


class _Sess:
    def __init__(self, resp):
        self.resp, self.calls = resp, 0

    def get(self, url, timeout=None):
        self.calls += 1
        return self.resp


def test_429_blocks_for_two_hours_without_new_calls(store):
    s = _Sess(_Resp(429))
    with pytest.raises(RuntimeError):
        ff.fetch(s, store, ["USD"])
    assert ff.blocked_until(store) is not None
    assert "spärrad" in ff.fetch(s, store, ["USD"])["hoppad"] and s.calls == 1   # inget nytt anrop under spärren


def test_fetch_saves_rows(store):
    res = ff.fetch(_Sess(_Resp(200, ITEMS)), store, ["USD"])
    assert res == {"sparade": 3, "hogt": 2}


def test_calendar_merges_ff_usd_only_and_mag7(store):
    from terminal.saudade import calendar
    store.upsert_events("CPI", [pd.Timestamp("2026-12-16 13:30", tz="UTC")], "FRED")
    store.upsert_events("RIKSBANKEN", [pd.Timestamp("2026-12-17 08:30", tz="UTC")], "test")
    store.upsert_events("RAPPORT NVDA", [pd.Timestamp("2026-12-17 21:00", tz="UTC")], "Yahoo")
    store.upsert_events("RAPPORT INVE-B.ST", [pd.Timestamp("2026-12-17 07:00", tz="UTC")], "Yahoo")
    ff.save(store, ff.parse(ITEMS, ["USD"]), NOW)
    cal = calendar(store, [], now=NOW, mag7=["NVDA"])
    names = [r["handelse"] for r in cal["rader"]]
    cpi = [r for r in cal["rader"] if r["kod"] == "CPI"]
    assert len(cpi) == 1 and cpi[0]["prognos"] == "0.3%"                    # FF-prognosen på KPI-raden
    assert "KPI m/m" not in names                                            # ingen dubblett
    assert "Kärn-PPI m/m" in names and "Rapport NVDA" in names
    assert not any("INVE" in n or "Riksbank" in n for n in names)            # bara USA/Mag7
    assert all(r["land"] == "USA" for r in cal["rader"])
    assert "ForexFactory" in cal["not"]


def test_reports_list_high_impact_ff_events(store):
    from analysis.reports import event_lines, scheduled_events
    ff.save(store, ff.parse(ITEMS, ["USD"]), NOW)
    lines = event_lines(scheduled_events(store, [], NOW, NOW + pd.Timedelta(days=7)))
    ffl = [x for x in lines if x.startswith("Övriga viktiga USA-siffror")]
    assert ffl and "Kärn-PPI m/m (prognos 0.2%)" in ffl[0] and "Current Account" not in ffl[0]
    assert "KPI m/m" not in ffl[0]                                           # KPI står redan på egen rad


def test_calendar_without_us_events_does_not_crash(store):
    from terminal.saudade import calendar
    store.upsert_events("RIKSBANKEN", [pd.Timestamp("2026-12-17 08:30", tz="UTC")], "test")
    cal = calendar(store, ["NQ=F"], now=NOW, mag7=["NVDA"])
    assert all(r["land"] == "USA" for r in cal["rader"])
