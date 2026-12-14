"""Jobb som ska köras varje timme får inte hoppas över för att körningen startar några minuter tidigt."""
import pandas as pd

from core.storage import Storage


def _set(st, name, minutes_ago):
    with st.conn() as c:
        c.execute("INSERT OR REPLACE INTO jobs VALUES (?,?)",
                  (name, (pd.Timestamp.now(tz="UTC") - pd.Timedelta(minutes=minutes_ago)).isoformat()))


def test_hourly_job_due_after_57_minutes(tmp_path):
    st = Storage(tmp_path / "t.db")
    _set(st, "a", 57)
    assert st.job_due("a", 1)
    _set(st, "b", 30)
    assert not st.job_due("b", 1)


def test_long_intervals_keep_their_meaning(tmp_path):
    st = Storage(tmp_path / "t.db")
    _set(st, "u", 60 * 23)
    assert not st.job_due("u", 24)           # dygnsjobb: högst 15 min marginal
    _set(st, "u", 60 * 23 + 50)
    assert st.job_due("u", 24)
    _set(st, "x", 2)
    assert not st.job_due("x", 5 / 60)       # 5-minutersjobb: inte varje gång direkt efter
