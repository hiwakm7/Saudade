"""Yahoo-spärr (429), reservkällor och skydd mot gammal intradagsdata – helt offline (mockade svar)."""
import pandas as pd
import pytest
import requests

from agents.agent_02_datainsamlare import Agent02Datainsamlare
from core.base_agent import Context
from core.bus import MessageBus
from core.config import load_config
from core.storage import Storage
from data_sources import market, yahoo_guard
from data_sources.yahoo_guard import KEY_STREAK, KEY_UNTIL, YahooGuard


@pytest.fixture()
def live_ctx(tmp_path):
    """Kontext som INTE är demo (anropen går till mockade källor), med instrumenten som universum."""
    cfg = load_config(demo=True)
    cfg["general"]["db_path"] = str(tmp_path / "db" / "agents.db")
    cfg["general"]["reports_dir"] = str(tmp_path / "reports")
    cfg["market"]["pause_between_calls"] = 0
    store = Storage(cfg["general"]["db_path"])
    ctx = Context(cfg, store, MessageBus(store))
    _ = ctx.universe                         # tom cache → bara huvudinstrumenten
    cfg["general"]["demo_mode"] = False
    return ctx


def _http_error(code: int) -> requests.HTTPError:
    r = requests.Response()
    r.status_code = code
    return requests.HTTPError(f"{code} Client Error", response=r)


class YahooMock:
    """Räknar varje Yahoo-anrop; svarar 429 från och med anrop nummer `fail_from`."""

    def __init__(self, monkeypatch, fail_from: int = 1):
        self.calls: list[str] = []
        self.fail_from = fail_from

        def intraday(_s, t, interval="5m", since=None):
            return self._hit(f"{t}:{interval}", lambda: _bars(t, interval))

        def prices(_s, t, start, provider="auto"):
            return self._hit(f"{t}:1d", lambda: pd.DataFrame())

        def batch(tickers, period="1mo"):
            return self._hit("batch", dict)

        monkeypatch.setattr(market, "fetch_intraday", intraday)
        monkeypatch.setattr(market, "fetch_prices", prices)
        monkeypatch.setattr(market, "fetch_prices_batch", batch)

    def _hit(self, name, ok):
        self.calls.append(name)
        if len(self.calls) >= self.fail_from:
            raise _http_error(429)
        return ok()


def _bars(t, interval, n=40, end=None):
    step = pd.Timedelta(minutes=5) if interval == "5m" else pd.Timedelta(hours=1)
    end = end or pd.Timestamp.now(tz="UTC").floor(step) - step
    idx = pd.date_range(end=end, periods=n, freq=step)
    return pd.DataFrame({"open": 100.0, "high": 101.0, "low": 99.0, "close": 100.5, "volume": 10.0}, index=idx)


# ---------------------------------------------------------------- del 1: spärren
def test_guard_backoff_doubles_to_cap_and_resets(live_ctx):
    g = YahooGuard(live_ctx.store, 30, 240)
    lengths = []
    for _ in range(5):
        until = g.record_429()
        lengths.append(round((until - pd.Timestamp.now(tz="UTC")).total_seconds() / 60))
    assert lengths == [30, 60, 120, 240, 240]
    assert g.is_blocked() and live_ctx.store.kv_get(KEY_STREAK) == 5
    g.record_success()
    assert live_ctx.store.kv_get(KEY_STREAK) == 0
    assert g.record_429() - pd.Timestamp.now(tz="UTC") <= pd.Timedelta(minutes=30)


def test_rate_limit_detection():
    assert yahoo_guard.is_rate_limited(_http_error(429))
    assert not yahoo_guard.is_rate_limited(_http_error(404))
    assert yahoo_guard.is_rate_limited(market.YahooRateLimited("429 Too Many Requests"))


def test_intraday_runs_before_daily_prices():
    jobs = Agent02Datainsamlare.JOBS
    assert jobs.index("intraday") < jobs.index("daily_prices")
    assert jobs.index("hourly_bars") < jobs.index("daily_prices")


def test_first_429_stops_all_yahoo_calls(live_ctx, monkeypatch, caplog):
    y = YahooMock(monkeypatch, fail_from=3)              # två lyckade anrop, sedan 429
    with caplog.at_level("WARNING"):
        Agent02Datainsamlare(live_ctx).step(force=True, only=["intraday", "hourly_bars", "daily_prices"])
    assert len(y.calls) == 3, y.calls                     # inget anrop efter det första 429-svaret
    assert live_ctx.store.kv_get(KEY_UNTIL)
    assert "Yahoo spärrad till" in caplog.text and "använder reservkällor" in caplog.text
    # spärrade jobb markeras inte som klara – de görs om när spärren släppt
    assert live_ctx.store.job_due("02:daily_prices", 4)


def test_next_run_respects_block(live_ctx, monkeypatch):
    YahooGuard(live_ctx.store).record_429()               # förra körningen fick 429
    y = YahooMock(monkeypatch, fail_from=10_000)
    res = Agent02Datainsamlare(live_ctx).step(force=True, only=["intraday", "hourly_bars", "daily_prices"])
    assert y.calls == []                                  # inga Yahoo-anrop alls medan spärren gäller
    assert res["yahoo_sparrad_till"]


def test_block_expires_and_success_resets(live_ctx, monkeypatch):
    live_ctx.store.kv_set(KEY_UNTIL, (pd.Timestamp.now(tz="UTC") - pd.Timedelta(minutes=1)).isoformat())
    live_ctx.store.kv_set(KEY_STREAK, 2)
    y = YahooMock(monkeypatch, fail_from=10_000)
    Agent02Datainsamlare(live_ctx).step(force=True, only=["intraday"])
    assert y.calls and live_ctx.store.kv_get(KEY_STREAK) == 0


# ---------------------------------------------------------------- del 2: reservkällor
from data_sources import fallback  # noqa: E402


class FakeResp:
    def __init__(self, payload, code=200):
        self.payload, self.status_code = payload, code

    def json(self):
        return self.payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise _http_error(self.status_code)


class FakeSession:
    def __init__(self, payloads):
        self.payloads, self.calls = list(payloads), []

    def get(self, url, params=None, timeout=None):
        self.calls.append((url, dict(params or {})))
        return FakeResp(self.payloads.pop(0) if self.payloads else [])


def test_coinbase_column_order_and_sorting():
    now = pd.Timestamp.now(tz="UTC").floor("5min")
    t1, t2 = int((now - pd.Timedelta(minutes=15)).timestamp()), int((now - pd.Timedelta(minutes=10)).timestamp())
    # Coinbase: [tid, low, high, open, close, volym], nyaste först
    rows = [[t2, 90.0, 110.0, 100.0, 105.0, 2.0], [t1, 80.0, 120.0, 95.0, 100.0, 3.0]]
    s = FakeSession([rows])
    df = fallback.fetch_coinbase(s, "BTC-USD", "5m", now - pd.Timedelta(minutes=30), pause=0)
    assert list(df.index) == sorted(df.index) and len(df) == 2
    first = df.iloc[0]
    assert (first["low"], first["high"], first["open"], first["close"]) == (80.0, 120.0, 95.0, 100.0)
    assert first["volume"] == 3.0 * 100.0                  # BTC-volym omräknad till USD som hos Yahoo
    url, params = s.calls[0]
    assert url.endswith("/products/BTC-USD/candles") and params["granularity"] == 300
    assert {"start", "end"} <= set(params)


def test_coinbase_pages_max_300_bars_per_call():
    s = FakeSession([[]] * 5)
    since = pd.Timestamp.now(tz="UTC") - pd.Timedelta(hours=60)     # 720 5m-staplar → 3 anrop
    fallback.fetch_coinbase(s, "ETH-USD", "5m", since, pause=0)
    assert len(s.calls) == 3
    for _, p in s.calls:
        assert pd.Timestamp(p["end"]) - pd.Timestamp(p["start"]) <= pd.Timedelta(seconds=300 * 300)
    fallback.fetch_coinbase(FakeSession([[]]), "BTC-USD", "60m", pd.Timestamp.now(tz="UTC") - pd.Timedelta(days=2), pause=0)


def test_twelvedata_parse_and_params(live_ctx):
    now = pd.Timestamp.now(tz="UTC").floor("5min")
    vals = [{"datetime": (now - pd.Timedelta(minutes=m)).strftime("%Y-%m-%d %H:%M:%S"),
             "open": "500.1", "high": "501", "low": "499", "close": "500.5", "volume": "1200"} for m in (10, 15, 20)]
    s = FakeSession([{"meta": {"symbol": "QQQ"}, "values": vals, "status": "ok"}])
    b = fallback.TwelveDataBudget(live_ctx.store)
    df = fallback.fetch_twelvedata(s, "QQQ", "5m", now - pd.Timedelta(hours=1), "test-nyckel", b)
    assert len(df) == 3 and df.index.is_monotonic_increasing and str(df.index.tz) == "UTC"
    assert df["open"].iloc[0] == 500.1 and df["volume"].iloc[0] == 1200.0
    p = s.calls[0][1]
    assert p["symbol"] == "QQQ" and p["interval"] == "5min" and p["timezone"] == "UTC" and p["outputsize"] >= 12
    assert b.used_today() == 1
    with pytest.raises(RuntimeError, match="429"):
        fallback.parse_twelvedata({"status": "error", "code": 429, "message": "run out of API credits"})


def test_twelvedata_budget_limits(live_ctx):
    b = fallback.TwelveDataBudget(live_ctx.store, per_minute=8, per_day=800)
    for _ in range(8):
        assert b.allow()[0]
        b.register()
    assert not b.allow()[0] and "minut" in b.allow()[1]
    live_ctx.store.kv_set(b.KEY_MIN, [])
    live_ctx.store.kv_set(b.KEY_DAY, {"datum": pd.Timestamp.now(tz="UTC").strftime("%Y-%m-%d"), "antal": 800})
    s = FakeSession([])
    with pytest.raises(fallback.TwelveDataLimit):
        fallback.fetch_twelvedata(s, "SPY", "5m", None, "nyckel", b)
    assert s.calls == []                                  # inget anrop över gränsen


def test_blocked_yahoo_uses_fallback_for_same_instrument_only(live_ctx, monkeypatch):
    YahooGuard(live_ctx.store).record_429()
    y = YahooMock(monkeypatch, fail_from=10_000)
    asked = []

    def fake_fallback(_s, _store, t, interval, since, cfg=None):
        asked.append(t)
        return _bars(t, interval), fallback.source_name(t)

    monkeypatch.setattr(fallback, "fetch_fallback", fake_fallback)
    res = Agent02Datainsamlare(live_ctx).step(force=True, only=["intraday"])
    assert y.calls == []
    assert set(asked) <= {"BTC-USD", "ETH-USD", "QQQ", "SPY", "AAPL", "MSFT", "GOOGL", "AMZN", "NVDA", "META", "TSLA"}
    assert {"BTC-USD", "ETH-USD", "QQQ", "SPY"} <= set(asked)       # bara instrument med egen reservkälla
    assert not any(t.endswith("=F") or t.startswith("^") for t in asked)
    st = live_ctx.store
    assert st.kv_get("källa:BTC-USD:5m")["kalla"] == "Coinbase"
    assert st.kv_get("källa:QQQ:5m")["kalla"] == "Twelve Data"
    assert st.kv_get("källa:NQ=F:5m") is None and st.get_bars("NQ=F", "5m").empty
    msg = live_ctx.bus.latest("data.update").payload
    assert "NQ=F" in msg["gamla"]["intraday"] and "BTC-USD:5m" in msg["reservkallor"]
    assert any(e["typ"] == "yahoo-spärr" for e in msg["fel"])
    assert res["yahoo_sparrad_till"]


def test_fallback_only_when_yahoo_fails(live_ctx, monkeypatch):
    YahooMock(monkeypatch, fail_from=10_000)              # Yahoo fungerar
    monkeypatch.setattr(fallback, "fetch_fallback", lambda *a, **k: pytest.fail("reservkälla används i onödan"))
    Agent02Datainsamlare(live_ctx).step(force=True, only=["intraday"])
    assert live_ctx.store.kv_get("källa:BTC-USD:5m")["kalla"] == "Yahoo"


# ---------------------------------------------------------------- del 3: gammal data
from agents.agent_00_projektledare import Agent00Projektledare  # noqa: E402
from agents.agent_01_riskmanager import Agent01Riskmanager  # noqa: E402
from core import freshness  # noqa: E402

IN_HOURS = pd.Timestamp("2026-12-09 16:00", tz="Europe/Stockholm").tz_convert("UTC")    # onsdag
OUTSIDE = pd.Timestamp("2026-12-12 12:00", tz="Europe/Stockholm").tz_convert("UTC")     # lördag


def _signal(ticker="NQ=F", strategi="s1_intraday", tidsram="5m"):
    return {"ticker": ticker, "namn": ticker, "strategi": strategi, "typ": "trade", "tidsram": tidsram,
            "action": "KÖP", "status": "NY SIGNAL", "malexponering": 1.0, "entry": 100.0, "stop": 99.0, "mal": 102.0,
            "backtest": {"antal_affarer": 50, "sharpe": 1.0}, "backtest_is": {}, "backtest_oos": {}, "dagar_i_lage": 5}


def _review(ctx, sig):
    a = Agent01Riskmanager(ctx)
    a.r, a._facit = ctx.config.get_path("risk", {}), {}
    return a._review(sig, {}, {"risk_off": 0, "flaggor": []})


def _store_bars(ctx, tickers, interval, end, source="Yahoo"):
    for t in tickers:
        ctx.store.upsert_bars(t, interval, _bars(t, interval, end=end))
        ctx.store.kv_set(f"källa:{t}:{interval}", {"kalla": source})


def test_trading_hours():
    sthlm = lambda s: pd.Timestamp(s, tz="Europe/Stockholm")      # noqa: E731
    assert freshness.in_trading_hours("NQ=F", sthlm("2026-12-09 16:00"))
    assert not freshness.in_trading_hours("NQ=F", sthlm("2026-12-09 22:30"))       # daglig paus
    assert not freshness.in_trading_hours("NQ=F", sthlm("2026-12-11 22:10"))       # fredag efter stängning
    assert not freshness.in_trading_hours("NQ=F", sthlm("2026-12-13 22:59"))       # söndag före öppning
    assert freshness.in_trading_hours("NQ=F", sthlm("2026-12-13 23:05"))
    assert freshness.in_trading_hours("QQQ", sthlm("2026-12-09 15:30"))
    assert not freshness.in_trading_hours("QQQ", sthlm("2026-12-09 15:29"))
    assert not freshness.in_trading_hours("SPY", sthlm("2026-12-12 16:00"))       # lördag
    assert freshness.in_trading_hours("BTC-USD", sthlm("2026-12-12 03:00"))


def test_s1_signal_with_2h_old_data_in_hours_is_rejected(live_ctx, monkeypatch):
    monkeypatch.setattr(freshness, "now_utc", lambda: IN_HOURS)
    _store_bars(live_ctx, ["NQ=F", "ES=F"], "5m", IN_HOURS - pd.Timedelta(hours=2))
    r = _review(live_ctx, _signal())
    assert r["beslut"] == "AVVISAD" and r["slutligt_forslag"] == "BEHÅLL"
    hard = [o["text"] for o in r["invandningar"] if o["niva"] == "HÅRD"]
    assert any(t.startswith("Intradagsdata är 115 min gammal (källa: Yahoo") and "signalen kan inte användas" in t
               for t in hard), hard


def test_s1_stale_pair_also_rejects(live_ctx, monkeypatch):
    monkeypatch.setattr(freshness, "now_utc", lambda: IN_HOURS)
    _store_bars(live_ctx, ["NQ=F"], "5m", IN_HOURS - pd.Timedelta(minutes=5))
    _store_bars(live_ctx, ["ES=F"], "5m", IN_HOURS - pd.Timedelta(hours=3))          # SMT-paret är gammalt
    r = _review(live_ctx, _signal())
    assert r["beslut"] == "AVVISAD"
    assert any("ES=F" in o["text"] for o in r["invandningar"] if o["niva"] == "HÅRD")


def test_same_signal_outside_hours_is_unaffected(live_ctx, monkeypatch):
    monkeypatch.setattr(freshness, "now_utc", lambda: OUTSIDE)
    _store_bars(live_ctx, ["NQ=F", "ES=F"], "5m", OUTSIDE - pd.Timedelta(hours=2))
    r = _review(live_ctx, _signal())
    assert r["beslut"] == "GODKÄND" and r["slutligt_forslag"] == "KÖP"
    assert not any("gammal" in o["text"] for o in r["invandningar"])


def test_fresh_data_in_hours_is_unaffected(live_ctx, monkeypatch):
    monkeypatch.setattr(freshness, "now_utc", lambda: IN_HOURS)
    _store_bars(live_ctx, ["QQQ", "SPY"], "5m", IN_HOURS - pd.Timedelta(minutes=10), source="Twelve Data")
    r = _review(live_ctx, _signal("QQQ"))
    assert r["beslut"] == "GODKÄND"


def test_s2_4h_with_old_60m_bars_is_rejected(live_ctx, monkeypatch):
    monkeypatch.setattr(freshness, "now_utc", lambda: IN_HOURS)
    _store_bars(live_ctx, ["GC=F", "SI=F"], "60m", IN_HOURS - pd.Timedelta(hours=8))
    r = _review(live_ctx, _signal("GC=F", "s2_swing", "4h"))
    assert r["beslut"] == "AVVISAD"
    assert any(o["text"].startswith("Timdata (60m) är") for o in r["invandningar"] if o["niva"] == "HÅRD")
    assert _review(live_ctx, _signal("GC=F", "s2_swing", "1d"))["beslut"] != "AVVISAD"   # bara 4h berörs


def test_yahoo_notice_after_more_than_two_blocked_runs_only_once(live_ctx, monkeypatch):
    import agents.agent_00_projektledare as a00
    sent = []
    monkeypatch.setattr(a00, "notify", lambda cfg, title, lines, **k: sent.append(title))
    YahooGuard(live_ctx.store).record_429()
    agent = Agent00Projektledare(live_ctx)
    counts = [agent._yahoo_block_notice() for _ in range(5)]
    assert counts == [1, 2, 3, 4, 5] and sent == ["Yahoo spärrat – datan kan vara gammal"]
    live_ctx.store.kv_set(KEY_UNTIL, (pd.Timestamp.now(tz="UTC") - pd.Timedelta(minutes=1)).isoformat())
    assert agent._yahoo_block_notice() is None and live_ctx.store.kv_get("yahoo:spärrade_körningar") == 0


def test_data_errors_lists_block_and_fallbacks(live_ctx, monkeypatch):
    from agents.agent_00_projektledare import data_errors
    YahooGuard(live_ctx.store).record_429()
    YahooMock(monkeypatch, fail_from=10_000)
    monkeypatch.setattr(fallback, "fetch_fallback", lambda _s, _st, t, iv, since, cfg=None: (_bars(t, iv), fallback.source_name(t)))
    Agent02Datainsamlare(live_ctx).step(force=True, only=["intraday"])
    d = data_errors(live_ctx.store, live_ctx.bus)
    assert d["yahoo"]["sparrad"] and d["reservkallor"]["BTC-USD:5m"]["kalla"] == "Coinbase"
    assert "NQ=F" in d["gamla"] and any("yahoo-spärr" in x for x in d["misslyckade"])


def test_datastatus_endpoint(live_ctx):
    from terminal.server import Api
    _store_bars(live_ctx, ["NQ=F"], "5m", pd.Timestamp.now(tz="UTC").floor("5min") - pd.Timedelta(minutes=5))
    _store_bars(live_ctx, ["ES=F"], "5m", pd.Timestamp.now(tz="UTC") - pd.Timedelta(hours=1))
    YahooGuard(live_ctx.store).record_429()
    d = Api(live_ctx).datastatus({})
    rows = {r["ticker"]: r for r in d["rader"]}
    assert rows["NQ=F"]["farg"] == "gron" and rows["ES=F"]["farg"] == "gul" and rows["GC=F"]["farg"] == "rod"
    assert rows["NQ=F"]["kalla"] == "Yahoo" and d["yahoo"]["sparrad_till"]


def test_mag7_has_twelvedata_fallback_but_futures_do_not():
    for t in ("AAPL", "NVDA", "TSLA", "QQQ"):
        assert fallback.source_name(t) == "Twelve Data"
    for t in ("NQ=F", "ES=F", "GC=F", "^OMX"):
        assert fallback.source_name(t) is None


def test_twelvedata_waits_at_minute_limit_not_day_limit(live_ctx):
    b = fallback.TwelveDataBudget(live_ctx.store, per_minute=2, per_day=800)
    slept = []
    b.wait_for_minute(sleep=slept.append)
    assert slept == []                                  # under gränsen: ingen väntan
    b.register(); b.register()
    b.wait_for_minute(sleep=slept.append)
    assert len(slept) == 1 and 0 < slept[0] <= 62
    d = fallback.TwelveDataBudget(live_ctx.store, per_minute=100, per_day=2)
    slept2 = []
    d.wait_for_minute(sleep=slept2.append)
    assert slept2 == []                                 # dagsgränsen väntar man inte på


def test_heavy_yahoo_jobs_pause_after_429(live_ctx):
    from data_sources.yahoo_guard import YahooGuard
    g = YahooGuard(live_ctx.store)
    assert not g.recently_limited()
    g.record_429()
    assert g.recently_limited(24)
    g.record_success()
    assert g.recently_limited(24)                       # pausen gäller ett dygn efter senaste 429
