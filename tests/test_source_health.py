"""Datakällornas hälsa: orsaker i klartext, paus för domäner som inte nås, felhistorik."""
import pandas as pd

from core import source_health as sh
from core.storage import Storage

E403 = "ConnectionError: Failed to perform, curl: (56) CONNECT tunnel failed, response 403."
FI = ("ProxyError: HTTPSConnectionPool(host='marknadssok.fi.se', port=443): Max retries exceeded "
      "(Caused by ProxyError('Unable to connect to proxy', OSError('Tunnel connection failed: 403 Forbidden')))")
TO = "ReadTimeout: HTTPSConnectionPool(host='marknadssok.fi.se', port=443): Read timed out."


def test_classify_and_group():
    errs = [{"typ": "kalender", "objekt": f"RAPPORTHISTORIK {t}", "fel": E403} for t in ("AAPL", "MSFT")]
    errs += [{"typ": "insyn Sverige", "objekt": "2026-12-22", "fel": FI}]
    g = sh.summarize(errs)
    assert {x["orsak"] for x in g} == {sh.DOMAIN}
    yahoo = next(x for x in g if x["doman"] == "finance.yahoo.com")
    assert yahoo["antal"] == 2 and "Allowed domains" in yahoo["atgard"]
    assert any(x["doman"] == "marknadssok.fi.se" for x in g)
    assert "finance.yahoo.com" in sh.line(yahoo)


def test_pause_unreachable_domain_but_not_yahoo(tmp_path):
    st = Storage(tmp_path / "t.db")
    now = pd.Timestamp("2026-12-28 08:00", tz="UTC")
    p = sh.apply_pauses(st, [{"typ": "insyn Sverige", "objekt": "d", "fel": FI},
                             {"typ": "kalender", "objekt": "x", "fel": E403}], now)
    assert list(p) == ["marknadssok.fi.se"]                    # Yahoo har egen spärr
    assert sh.paused(st, "marknadssok.fi.se", now + pd.Timedelta(hours=11)) is not None
    assert sh.paused(st, "marknadssok.fi.se", now + pd.Timedelta(hours=13)) is None


def test_timeouts_pause_only_after_three(tmp_path):
    st = Storage(tmp_path / "t.db")
    now = pd.Timestamp("2026-12-28 08:00", tz="UTC")
    two = [{"typ": "insyn Sverige", "objekt": str(i), "fel": TO} for i in range(2)]
    assert sh.apply_pauses(st, two, now) == {}
    assert "marknadssok.fi.se" in sh.apply_pauses(st, two + two[:1], now)


def test_history_counts_runs_and_days(tmp_path):
    st = Storage(tmp_path / "t.db")
    e = [{"typ": "insyn Sverige", "objekt": "d", "fel": TO}]
    for d in ("2026-12-26", "2026-12-27", "2026-12-27"):
        sh.record_history(st, e, pd.Timestamp(f"{d} 10:00", tz="UTC"))
    sh.record_history(st, [], pd.Timestamp("2026-12-28 10:00", tz="UTC"))
    h = sh.history_summary(st, 7, pd.Timestamp("2026-12-28 12:00", tz="UTC"))
    assert h["korningar"] == 4 and h["dagar"] == 3
    v = h["per_kalla"]["Finansinspektionen (insyn Sverige) | tidsgräns/avbrott"]
    assert v == {"antal": 3, "dagar": 2}
