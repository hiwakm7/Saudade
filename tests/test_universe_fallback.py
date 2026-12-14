"""Universumet får aldrig bli tomt: fil → databas → reservlista i repot."""
import json

import requests

from core.config import load_config
from core.storage import Storage
from data_sources.universe import KV_KEY, Universe


class _Fail(requests.Session):
    def get(self, *a, **k):
        raise requests.ConnectionError("403 Forbidden (agent proxy)")


def _u(tmp_path, store=None):
    return Universe(load_config(None, demo=False), tmp_path / "universe.json", demo=False, store=store)


def test_snapshot_used_when_nothing_saved(tmp_path):
    u = _u(tmp_path, Storage(tmp_path / "t.db"))
    assert u.source == "reservlista" and len(u.stocks()) > 500 and "AAPL" in u.stocks()


def test_saved_list_survives_in_database(tmp_path):
    st = Storage(tmp_path / "t.db")
    st.kv_set(KV_KEY, {"updated": "2026-12-14T00:00:00+00:00",
                       "members": {"sp500": [{"ticker": "ZZZ", "name": "Z", "sector": ""}]}})
    u = _u(tmp_path, st)
    assert u.source == "databas" and "ZZZ" in u.stocks()


def test_failed_refresh_keeps_list_and_reports(tmp_path):
    st = Storage(tmp_path / "t.db")
    u = _u(tmp_path, st)
    res = u.refresh(_Fail(), force=True)
    assert res["fel"] and res["kalla"] == "reservlista" and len(u.stocks()) > 500


def test_successful_save_goes_to_database(tmp_path, monkeypatch):
    import pandas as pd
    import data_sources.universe as U
    st = Storage(tmp_path / "t.db")
    monkeypatch.setattr(U, "fetch_constituents",
                        lambda s, idx: pd.DataFrame([{"ticker": f"{idx[:2].upper()}1", "name": "x", "sector": ""}]))
    u = _u(tmp_path, st)
    assert u.refresh(requests.Session(), force=True)["kalla"] == "Wikipedia"
    assert st.kv_get(KV_KEY)["members"]["sp500"][0]["ticker"] == "SP1"
    assert json.loads((tmp_path / "universe.json").read_text())["members"]
