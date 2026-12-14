"""Tillsyn över agenterna (agent 00 är ansvarig).

Två delar:
  * run_guarded()  – kör en agent med tidsgräns (stoppar en agent som hänger sig eller går i loop)
                     och ett nytt försök vid tillfälligt fel. Används av cloud-run.
  * audit()        – kontrollerar efter körningen att varje agent faktiskt gjort sitt jobb rätt:
                     att den kört och lyckats, att körtiden är normal, att den inte översvämmar
                     meddelandebussen, att samma fel inte upprepas, att datan är rimlig, att
                     signalerna är logiskt konsistenta utan framtidsdata och att riskmanagern
                     granskat varje förslag.
Resultatet publiceras på bussen (supervision.audit), hamnar i agent 00:s rapport och i cloud-run-
sammanfattningen, och FEL/VARNING skickas som notis (högst en gång per dygn och fynd).
Tillsynen ändrar aldrig strategierna eller deras resultat – den bara upptäcker och rapporterar.
"""
from __future__ import annotations

import math
import signal
import threading
import time

import pandas as pd

from core.bus import ANALYSIS, DATA_UPDATE, RISK_REVIEW, SIGNALS
from core.storage import utcnow

SUPERVISION = "supervision.audit"
DEFAULT_TIMEOUTS = {"02": 2700, "03": 600, "05": 1500, "01": 300, "04": 300, "00": 600, "06": 900}
MAX_EVENTS_PER_YEAR = {"FOMC": 12, "CPI": 14, "NFP": 14}
KEY_START, KEY_TIMES, KEY_REPEAT, KEY_NOTIFIED = ("tillsyn:start", "tillsyn:tider", "tillsyn:upprepade",
                                                  "tillsyn:notiserat")
FEL, VARNING = "FEL", "VARNING"


class AgentTimeout(Exception):
    pass


# ====================================================================== körning med tidsgräns
def mark_run_start(store) -> str:
    ts = utcnow()
    store.kv_set(KEY_START, ts)
    return ts


def _run_with_alarm(agent, timeout: int):
    """agent.run() med tidsgräns. SIGALRM finns bara i huvudtråden på Unix – annars körs utan gräns."""
    if not hasattr(signal, "SIGALRM") or threading.current_thread() is not threading.main_thread() or timeout <= 0:
        return agent.run()

    def _raise(_sig, _frame):
        raise AgentTimeout(f"avbröts efter {timeout} s – agenten hängde sig eller gick i loop")

    old = signal.signal(signal.SIGALRM, _raise)
    signal.alarm(int(timeout))
    try:
        return agent.run()                      # BaseAgent.run fångar AgentTimeout och markerar FEL
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, old)


def run_guarded(agent_cls, ctx, aid: str | None = None):
    """Kör agenten med tidsgräns och högst ett nytt försök vid fel (inte vid tidsgräns – då är något fel)."""
    cfg = ctx.config
    aid = aid or agent_cls.agent_id
    timeout = int(cfg.get_path(f"ops.timeout_seconds.{aid}", DEFAULT_TIMEOUTS.get(aid, 900)))
    retries = int(cfg.get_path("ops.cloud_retries", 1))
    wait = float(cfg.get_path("ops.cloud_retry_wait_seconds", 15))
    res = None
    for attempt in range(retries + 1):
        res = _run_with_alarm(agent_cls(ctx), timeout)
        if res.ok or "AgentTimeout" in (res.error or ""):
            break
        if attempt < retries and wait > 0:
            time.sleep(wait)
    times = ctx.store.kv_get(KEY_TIMES, {}) or {}
    times[aid] = (times.get(aid, []) + [round(float(res.duration or 0), 2)])[-20:]
    ctx.store.kv_set(KEY_TIMES, times)
    return res


# ====================================================================== kontroll efter körningen
def _f(level: str, agent: str, check: str, text: str) -> dict:
    return {"niva": level, "agent": agent, "kontroll": check, "text": text}


def _since(store) -> pd.Timestamp:
    s = store.kv_get(KEY_START)
    ts = pd.Timestamp(s) if s else pd.Timestamp.now(tz="UTC") - pd.Timedelta(hours=2)
    return ts.tz_localize("UTC") if ts.tzinfo is None else ts


def _num(x) -> float | None:
    try:
        x = float(x)
    except (TypeError, ValueError):
        return None
    return x if math.isfinite(x) else None


def check_agents(store, cfg, since: pd.Timestamp, pipeline: list[str]) -> list[dict]:
    """Har varje agent kört i den här körningen, lyckats och tagit normal tid?"""
    out = []
    hb = store.get_heartbeats()
    rows = {r.agent: r for r in hb.itertuples()}
    times = store.kv_get(KEY_TIMES, {}) or {}
    for aid in pipeline:
        r = rows.get(aid)
        ran = r is not None and r.last_run and pd.Timestamp(r.last_run) >= since
        if not ran:
            out.append(_f(FEL, aid, "körning", f"Agent {aid} körde inte i den här körningen"))
            continue
        if r.status != "OK":
            loop = "AgentTimeout" in str(r.last_error or "")
            out.append(_f(FEL, aid, "tidsgräns" if loop else "fel",
                          f"Agent {aid} {'stoppades: ' if loop else 'misslyckades: '}{r.last_error}"))
        hist = [x for x in times.get(aid, [])[:-1] if x]
        dur = _num(r.last_duration)
        if dur and len(hist) >= 5:
            med = sorted(hist)[len(hist) // 2]
            if dur > max(60.0, 3 * med):
                out.append(_f(VARNING, aid, "körtid", f"Agent {aid} tog {dur:.0f} s mot normalt {med:.0f} s "
                                                     "– kontrollera att den inte gör onödigt arbete eller loopar"))
    return out


def check_message_flood(bus, since: pd.Timestamp, limit: int) -> list[dict]:
    """Många meddelanden från samma agent i en körning tyder på att den upprepar sig (loop)."""
    msgs = bus.recent(since=since.isoformat(), limit=5000)
    counts: dict[str, int] = {}
    for m in msgs:
        counts[m.sender] = counts.get(m.sender, 0) + 1
    return [_f(VARNING, a, "loop", f"Agent {a} skickade {n} meddelanden i en körning (gräns {limit}) – möjlig loop")
            for a, n in sorted(counts.items()) if n > limit]


def check_data(store, cfg, now: pd.Timestamp) -> list[dict]:
    """Agent 02: rimlighet i det som samlats in."""
    out = []
    ev = store.get_events(list(MAX_EVENTS_PER_YEAR))
    if not ev.empty:
        years = ev["ts"].dt.year
        for (kind, year), n in ev.groupby([ev["kind"], years]).size().items():
            if year >= now.year - 3 and n > MAX_EVENTS_PER_YEAR[kind]:
                out.append(_f(FEL, "02", "kalender", f"{n} {kind}-datum år {year} (högst {MAX_EVENTS_PER_YEAR[kind]} "
                                                     "är rimligt) – fel datakälla ger falska nyhetsnivåer"))
    with store.conn() as c:
        fut_px = c.execute("SELECT ticker, MAX(date) FROM prices WHERE date > ? GROUP BY ticker LIMIT 10",
                           ((now + pd.Timedelta(days=1)).strftime("%Y-%m-%d"),)).fetchall()
        fut_bars = c.execute("SELECT ticker, interval, MAX(ts) FROM bars WHERE ts > ? GROUP BY ticker, interval LIMIT 10",
                             ((now + pd.Timedelta(minutes=15)).strftime("%Y-%m-%dT%H:%M:%SZ"),)).fetchall()
    for t, d in fut_px:
        out.append(_f(FEL, "02", "framtidsdata", f"{t}: dagskurs daterad i framtiden ({d})"))
    for t, iv, ts in fut_bars:
        out.append(_f(FEL, "02", "framtidsdata", f"{t} {iv}: stapel daterad i framtiden ({ts})"))
    configured = set(cfg.get_path("macro.fred.series", {}) or {}) | set(cfg.get_path("macro.riksbank.series", {}) or {}) \
        | set(cfg.get_path("macro.url_series", {}) or {})
    have = set(store.list_series()["series_id"]) if configured else set()
    missing = sorted(configured - have)
    if missing:
        out.append(_f(VARNING, "02", "makro", f"Makroserier utan data: {', '.join(missing)}"))
    return out


FRESH_5M = ("NQ=F", "ES=F", "GC=F", "CL=F", "^OMX", "BTC-USD", "AAPL", "NVDA")
RELEASE_SERIES = {"CPI": ("CPIAUCSL", "KPI USA"), "NFP": ("PAYEMS", "Jobbrapporten (NFP)")}


def check_freshness(store, cfg, now: pd.Timestamp) -> list[dict]:
    """Agent 02: är datan aktuell? Kurser under handelstid, dagskurser, nyheter och publicerad makro."""
    from core import freshness
    out = []
    for t in FRESH_5M:                                   # 5m-staplar under respektive marknads handelstid
        if not freshness.in_trading_hours(t, now):
            continue
        age = freshness.bar_age(store, t, "5m", now)
        m = age.get("minuter")
        if m is None:
            out.append(_f(VARNING, "02", "aktualitet", f"{t}: inga 5m-staplar trots att marknaden är öppen"))
        elif m > 45:
            out.append(_f(FEL if m > 180 else VARNING, "02", "aktualitet",
                          f"{t}: senaste 5m-stapel är {freshness.age_text(m)} gammal fast marknaden är öppen"))
    try:                                                 # ForexFactory-kalendern (hämtas varje timme)
        from data_sources import forexfactory as ff
        last = ff.last_fetched(store)
        if cfg.get_path("general.demo_mode", False):
            pass
        elif last is None:
            out.append(_f(VARNING, "02", "aktualitet", "ForexFactory-kalendern har aldrig hämtats – lägg till "
                                                        "nfs.faireconomy.media i miljöns Allowed domains"))
        elif (now - last).total_seconds() > 26 * 3600:
            out.append(_f(VARNING, "02", "aktualitet", f"ForexFactory-kalendern hämtades senast "
                                                        f"{freshness.age_text((now - last).total_seconds() / 60)} sedan"))
    except Exception:  # noqa: BLE001
        pass
    with store.conn() as c:                              # dagskurser: senaste handelsdagen ska finnas
        rows = c.execute("SELECT ticker, MAX(date) FROM prices WHERE ticker IN (?,?,?,?) GROUP BY ticker",
                         ("NQ=F", "^OMX", "AAPL", "GC=F")).fetchall()
    for t, d in rows:
        lag = (now.tz_convert("Europe/Stockholm").normalize().tz_localize(None) - pd.Timestamp(d)).days
        if lag > 4:
            out.append(_f(VARNING, "02", "aktualitet", f"{t}: senaste dagskurs är från {d} ({lag} dagar sedan)"))
    news = store.get_news(None, limit=1)
    if news.empty:
        out.append(_f(VARNING, "02", "nyheter", "Inga nyheter i databasen"))
    else:
        pub = pd.Timestamp(news["published"].iloc[0])
        pub = pub.tz_localize("UTC") if pub.tzinfo is None else pub
        h = (now - pub).total_seconds() / 3600
        loc = now.tz_convert("Europe/Stockholm")
        daytime = loc.dayofweek < 5 and 8 <= loc.hour < 23
        if h > 36 or (daytime and h > 6):
            out.append(_f(FEL if h > 36 else VARNING, "02", "nyheter",
                          f"Senaste nyheten är {h:.0f} timmar gammal – nyhetsflödet uppdateras inte"))
    ev = store.get_events(list(RELEASE_SERIES))
    for kind, (sid, label) in RELEASE_SERIES.items():  # publicerad makro ska finnas i databasen inom 2 dygn
        past = ev[(ev["kind"] == kind) & (ev["ts"] < now - pd.Timedelta(hours=48)) & (ev["ts"] > now - pd.Timedelta(days=45))] \
            if not ev.empty else ev
        if past.empty:
            continue
        rel = pd.Timestamp(past["ts"].max())
        want = (rel.tz_convert("America/New_York").tz_localize(None).normalize().replace(day=1) - pd.DateOffset(months=1))
        ser = store.get_series("FRED", sid)
        last = pd.Timestamp(ser.index.max()) if ser is not None and not ser.empty else None
        if last is None or last < want:
            from analysis.reports import _month_sv
            out.append(_f(VARNING, "02", "makro", f"{label} publicerades {rel:%-d/%-m} (gäller {_month_sv(want)}) men senaste "
                                                 f"värdet i databasen gäller {_month_sv(last)}" if last is not None else
                                                 f"{label} publicerades {rel:%-d/%-m} men serien {sid} saknas"))
    return out


def check_signals(bus, since: pd.Timestamp, now: pd.Timestamp) -> list[dict]:
    """Agent 05: logiskt konsistenta förslag (stopp/mål på rätt sida, ingen signal från framtiden)."""
    m = bus.latest(SIGNALS)
    if not m or pd.Timestamp(m.ts) < since:
        return []
    out = []
    for s in m.payload.get("signals", []):
        a, t = s.get("action"), s.get("ticker")
        e, st, mal = _num(s.get("entry")), _num(s.get("stop")), _num(s.get("mal"))
        if a in ("KÖP", "SÄLJ") and s.get("typ") == "trade" and None not in (e, st, mal):
            okay = st < e < mal if a == "KÖP" else mal < e < st
            if not okay:
                out.append(_f(FEL, "05", "signal", f"{t} {a} ({s.get('strategi')}): entry {e}, stopp {st}, mål {mal} "
                                                  "ligger inte i rätt ordning"))
        sig_t = s.get("signaltid")
        if sig_t:
            ts = pd.Timestamp(sig_t)
            ts = ts.tz_localize("UTC") if ts.tzinfo is None else ts
            data_to = s.get("data_till")
            dt = pd.Timestamp(data_to) if data_to else None
            if dt is not None and dt.tzinfo is None:
                dt = dt.tz_localize("UTC")
            if ts > now + pd.Timedelta(minutes=15) or (dt is not None and ts > dt + pd.Timedelta(days=1)):
                out.append(_f(FEL, "05", "framtidsläcka", f"{t} ({s.get('strategi')}): signaltid {sig_t} ligger efter "
                                                         "senaste data – möjlig framtidsläcka"))
        for k in ("sharpe", "total_return", "max_drawdown"):
            v = (s.get("backtest") or {}).get(k)
            if v is not None and _num(v) is None:
                out.append(_f(VARNING, "05", "backtest", f"{t} ({s.get('strategi')}): backtestvärdet {k} är ogiltigt ({v})"))
                break
    return out


def check_risk(bus, since: pd.Timestamp) -> list[dict]:
    """Agent 01: varje nytt köp/sälj från agent 05 ska vara granskat; godkända förslag ska ha rimlig storlek."""
    sm, rm = bus.latest(SIGNALS), bus.latest(RISK_REVIEW)
    if not sm or pd.Timestamp(sm.ts) < since:
        return []
    if not rm or pd.Timestamp(rm.ts) < pd.Timestamp(sm.ts):
        return [_f(FEL, "01", "granskning", "Riskmanagern har inte granskat den senaste signalomgången")]
    reviewed = {(r.get("ticker"), r.get("strategi")) for r in rm.payload.get("signalgranskning", [])}
    out = []
    for s in sm.payload.get("signals", []):
        if s.get("action") in ("KÖP", "SÄLJ") and s.get("status") == "NY SIGNAL" \
                and (s.get("ticker"), s.get("strategi")) not in reviewed:
            out.append(_f(FEL, "01", "granskning", f"{s.get('ticker')} {s.get('action')} ({s.get('strategi')}) "
                                                  "saknar riskgranskning"))
    for r in rm.payload.get("signalgranskning", []):
        size = _num(r.get("max_positionsstorlek"))
        if size is not None and (size < 0 or size > 1):
            out.append(_f(FEL, "01", "positionsstorlek", f"{r.get('ticker')}: positionsstorlek {size:.0%} är orimlig"))
    return out


def check_analysis(bus, since: pd.Timestamp) -> list[dict]:
    """Agent 03: huvudinstrumenten ska ha analys med giltiga värden."""
    m = bus.latest(ANALYSIS)
    if not m or pd.Timestamp(m.ts) < since:
        return []
    assets = m.payload.get("tillgangar", {})
    miss = [t for t in m.payload.get("huvudinstrument", []) if _num((assets.get(t) or {}).get("senaste")) is None]
    return [_f(VARNING, "03", "analys", f"Ingen giltig analys för {', '.join(miss)}")] if miss else []


def track_repeats(store, findings: list[dict], data_msg) -> list[dict]:
    """Samma fel i tre körningar i rad = agenten fastnar (t.ex. trasig källa som aldrig rättas)."""
    errs = [f"{x['agent']}|{x['text']}" for x in findings if x["niva"] == FEL]
    if data_msg is not None:
        errs += [f"02|{e.get('typ')} {e.get('objekt')}: {str(e.get('fel'))[:80]}" for e in data_msg.payload.get("fel", [])]
    prev = store.kv_get(KEY_REPEAT, {}) or {}
    cur = {k: prev.get(k, 0) + 1 for k in dict.fromkeys(errs)}
    store.kv_set(KEY_REPEAT, cur)
    out = []
    for k, n in cur.items():
        if n >= 3:
            agent, text = k.split("|", 1)
            out.append(_f(VARNING, agent, "upprepat fel", f"Samma fel {n} körningar i rad: {text}"))
    return out[:20]


def audit(ctx, pipeline: list[str], now: pd.Timestamp | None = None) -> dict:
    store, bus, cfg = ctx.store, ctx.bus, ctx.config
    now = now or pd.Timestamp.now(tz="UTC")
    since = _since(store)
    findings: list[dict] = []
    started = store.kv_get(KEY_START)
    # körningskontrollen gäller cloud-run (alla agenter i följd); i dygnet-runt-drift har agenterna egna intervall
    run_mode = bool(started) and now - pd.Timestamp(started) < pd.Timedelta(hours=3)
    for fn in ((lambda: check_agents(store, cfg, since, pipeline)) if run_mode else (lambda: []),
               lambda: check_message_flood(bus, since, int(cfg.get_path("ops.max_messages_per_run", 60))),
               lambda: check_data(store, cfg, now),
               lambda: check_freshness(store, cfg, now),
               lambda: check_signals(bus, since, now),
               lambda: check_risk(bus, since),
               lambda: check_analysis(bus, since)):
        try:
            findings += fn()
        except Exception as e:  # noqa: BLE001 – en kontroll som fallerar får inte stoppa de andra
            findings.append(_f(VARNING, "00", "tillsyn", f"Kontrollen kunde inte köras: {type(e).__name__}: {e}"))
    dm = bus.latest(DATA_UPDATE)
    findings += track_repeats(store, findings, dm if dm and pd.Timestamp(dm.ts) >= since else None)
    status = FEL if any(f["niva"] == FEL for f in findings) else VARNING if findings else "OK"
    return {"status": status, "tid": now.isoformat(), "korning_fran": since.isoformat(),
            "antal_fel": sum(f["niva"] == FEL for f in findings),
            "antal_varningar": sum(f["niva"] == VARNING for f in findings), "fynd": findings}


def to_notify(store, result: dict, now: pd.Timestamp | None = None) -> list[str]:
    """Fynd som inte notiserats det senaste dygnet (så att samma sak inte skickas varje timme)."""
    now = now or pd.Timestamp.now(tz="UTC")
    sent = store.kv_get(KEY_NOTIFIED, {}) or {}
    sent = {k: v for k, v in sent.items() if now - pd.Timestamp(v) < pd.Timedelta(hours=24)}
    lines = []
    for f in result["fynd"]:
        key = f"{f['agent']}|{f['text']}"
        if key not in sent:
            lines.append(f"[{f['niva']}] agent {f['agent']} – {f['text']}")
            sent[key] = now.isoformat()
    store.kv_set(KEY_NOTIFIED, sent)
    return lines
