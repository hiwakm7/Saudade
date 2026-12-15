"""Data för terminalen Saudade – allt räknas ur databasen, inget hittas på.

Likviditetsnivåerna skapas av strategy.liquidity (intraday_levels / htf_levels) och strategi 2:s
tidsramar (TF_PERIODS, htf_bars) – de importeras, inget kopieras eller ändras. Status per nivå följer
samma regel som motorn (run_engine) med body_rule ur config:
  * otestad – inget pris har nått nivån
  * svept   – en veke gick bortom nivån men stängningen (kroppen) stannade innanför
  * bruten  – stängningen (kroppen) gick bortom nivån
Bara staplar efter att nivån blivit aktiv används (ingen framtidsläcka).
"""
from __future__ import annotations

import math

import numpy as np
import pandas as pd

from analysis.market_data import is_rate, returns, series_of
from analysis.market_story import EVENT_NAMES, MAG7, level_label
from core import freshness

CHART_GROUPS = {"Index": ["NQ=F", "ES=F", "^OMX"], "Mag7": list(MAG7), "Råvaror": ["GC=F", "SI=F", "BZ=F", "CL=F"]}
CHART_TICKERS = [t for g in CHART_GROUPS.values() for t in g]
INTERVALS = ["5m", "60m", "4h", "1d", "1wk"]
CARD_TICKERS = ["NQ=F", "ES=F", "QQQ", "SPY", "^VIX", "DX-Y.NYB", "^OMX", "GC=F", "SI=F", "BZ=F", "CL=F", "BTC-USD"]
PAIRS = [("NQ=F", "ES=F"), ("GC=F", "SI=F"), ("BZ=F", "CL=F"), ("BTC-USD", "ETH-USD"), ("QQQ", "SPY")]
HORIZONS = {"vecka": 5, "manad": 21, "kvartal": 63}
SEASON_KEY = {"vecka": "vecka", "manad": "manad", "kvartal": "kvartal"}
MACRO_KINDS = ("CPI", "NFP", "FOMC")
COUNTRY = {"CPI": "USA", "NFP": "USA", "FOMC": "USA", "RIKSBANKEN": "SE", "KPIF": "SE"}
INDEX_NEWS = {"NQ=F": ("NQ=F", "MARKNAD"), "ES=F": ("ES=F", "MARKNAD"), "^OMX": ("^OMX", "MARKNAD")}
MIN_N = 8


def _f(x):
    """float eller None (aldrig NaN/inf)."""
    try:
        x = float(x)
    except (TypeError, ValueError):
        return None
    return x if math.isfinite(x) else None


def _epoch(ts) -> int:
    ts = pd.Timestamp(ts)
    ts = ts.tz_localize("UTC") if ts.tzinfo is None else ts.tz_convert("UTC")
    return int(ts.timestamp())


# ============================================================ nivåer och status
def level_source(store, cfg, ticker: str, interval: str):
    """(staplar, nivåer, regel) enligt strategiernas egen logik för tidsramen (används för 1d/1wk/4h och historik)."""
    from strategy.liquidity import htf_levels, intraday_levels
    from strategy.s2_swing import TF_PERIODS, htf_bars
    s1 = cfg.get_path("strategies.s1_intraday", {}) or {}
    s2 = cfg.get_path("strategies.s2_swing", {}) or {}
    ev_kinds = s1.get("news_events", list(MACRO_KINDS))
    ev = store.get_events(ev_kinds)
    if interval == "5m":
        bars = store.get_bars(ticker, "5m")
        return bars, (intraday_levels(bars, s1, ev) if len(bars) > 50 else []), s1.get("body_rule", "close")
    keep = int(s2.get("level_periods", 1))
    if interval == "60m":
        bars = store.get_bars(ticker, "60m")
        per = TF_PERIODS["4h"]
    else:
        bars = htf_bars(store, ticker, interval)
        per = TF_PERIODS[interval]
    if len(bars) < 30:
        return bars, [], s2.get("body_rule", "close")
    return bars, htf_levels(bars, per, keep, ev if interval != "1wk" else None), s2.get("body_rule", "close")


_ARR: dict = {"id": None}


def _arrays(bars: pd.DataFrame):
    """numpy-kolumner för staplarna (cachas för senaste DataFrame – classify anropas många gånger)."""
    if _ARR["id"] is not bars or _ARR.get("n") != len(bars):
        _ARR.update(id=bars, n=len(bars), idx=bars.index.values,
                    **{k: bars[k].to_numpy(float) for k in ("open", "high", "low", "close")})
    return _ARR


def classify(level, bars: pd.DataFrame, body_rule: str = "close",
             limit: int | None = None) -> tuple[str, pd.Timestamp | None]:
    """Status för en nivå efter att den blivit aktiv: första stapeln som når nivån avgör (som i motorn).
    limit = högst så många staplar efter aktiveringen granskas."""
    if bars.empty:
        return "otestad", None
    A = _arrays(bars)
    a = int(np.searchsorted(A["idx"], pd.Timestamp(level.active_from).to_datetime64()))
    b = len(bars) if limit is None else min(len(bars), a + limit)
    exp = getattr(level, "expires", None)
    if exp is not None:                                    # efter utgång räknas inget (samma som run_engine)
        b = min(b, int(np.searchsorted(A["idx"], pd.Timestamp(exp).to_datetime64())))
    if a >= b:
        return "otestad", None
    o, c = A["open"][a:b], A["close"][a:b]
    if level.side == "high":
        hit = np.flatnonzero(A["high"][a:b] > level.price)
        if not len(hit):
            return "otestad", None
        i = hit[0]
        beyond = (c[i] > level.price) if body_rule == "close" else (max(o[i], c[i]) > level.price)
    else:
        hit = np.flatnonzero(A["low"][a:b] < level.price)
        if not len(hit):
            return "otestad", None
        i = hit[0]
        beyond = (c[i] < level.price) if body_rule == "close" else (min(o[i], c[i]) < level.price)
    return ("bruten" if beyond else "svept"), bars.index[a + i]


def price_status(price: float, side: str, bars: pd.DataFrame, start, body_rule: str = "close") -> str:
    class _L:  # minimal nivå för classify
        pass
    lv = _L()
    lv.price, lv.side, lv.active_from = price, side, start
    return classify(lv, bars, body_rule)[0]


def _level_sets(store, cfg, ticker: str, interval: str) -> list[tuple]:
    """[(staplar, nivåer, regel), …] för grafens tidsram.
    5m och 60m: strategi 1:s nivåer (sessioner Asien/London/New York, föregående dag, KPI/NFP/FOMC-nivåer)
    beräknade och bedömda på 5m-staplar – samma som motorn. 60m lägger till föregående veckas high/low.
    Saknas 5m-data (t.ex. Mag7) används strategi 2:s 4h-nivåer på 60m. 4h/1d/1wk: strategi 2:s nivåer."""
    from strategy.liquidity import htf_levels, intraday_levels
    if interval in ("5m", "60m"):
        s1 = cfg.get_path("strategies.s1_intraday", {}) or {}
        b5 = store.get_bars(ticker, "5m")
        if len(b5) > 50:
            ev = store.get_events(s1.get("news_events", list(MACRO_KINDS)))
            sets = [(b5, intraday_levels(b5, s1, ev), s1.get("body_rule", "close"))]
            if interval == "60m":
                b60 = store.get_bars(ticker, "60m")
                if len(b60) >= 30:
                    s2 = cfg.get_path("strategies.s2_swing", {}) or {}
                    sets.append((b60, htf_levels(b60, ["W"], int(s2.get("level_periods", 1)), None),
                                 s2.get("body_rule", "close")))
            return sets
        if interval == "5m":
            return []
    return [level_source(store, cfg, ticker, "4h" if interval == "60m" else interval)]


def chart_levels(store, cfg, ticker: str, interval: str, max_levels: int = 10) -> list[dict]:
    """Nivåer som är giltiga vid senaste stapeln och inte brutna, med status (otestad/svept).
    Utgångna nivåer visas inte (de används inte heller av strategin). Nästan lika priser slås ihop,
    och de nivåer som ligger närmast priset väljs."""
    rows = []
    for bars, levels, rule in _level_sets(store, cfg, ticker, interval):
        if not levels or bars.empty:
            continue
        last_ts = bars.index[-1]
        for lv in levels:
            if lv.active_from > last_ts or lv.expires <= last_ts:
                continue
            st, ts = classify(lv, bars, rule)
            if st == "bruten":
                continue
            rows.append({"namn": level_label(lv.name, lv.period), "kod": lv.name, "sida": lv.side,
                         "pris": _f(lv.price), "status": st, "fran": _epoch(lv.active_from),
                         "svep_t": _epoch(ts) if ts is not None else None, "_px": float(bars["close"].iloc[-1])})
    if not rows:
        return []
    px = rows[0]["_px"]
    rows.sort(key=lambda r: (r["status"] != "otestad", -r["fran"]))      # otestade och nyaste först vid dubbletter
    out: list[dict] = []
    for r in rows:
        dup = next((o for o in out if o["sida"] == r["sida"] and abs(o["pris"] - r["pris"]) <= abs(px) * 0.0002), None)
        if dup:
            if r["kod"] not in dup["kod"].split(" · "):
                dup["kod"] += " · " + r["kod"]
                dup["namn"] += " / " + r["namn"]
            continue
        out.append(r)
    # föregående dag/vecka/månad och KPI/NFP/FOMC-nivåer visas alltid; därefter sessionsnivåerna närmast priset
    key = lambda r: (0 if any(k.startswith(("pd", "pw", "pm", "pq", "cpi", "nfp", "fomc"))
                              for k in r["kod"].split(" · ")) else 1, abs(r["pris"] - px))
    out = sorted(out, key=key)[:max_levels]
    for r in out:
        r.pop("_px", None)
    return sorted(out, key=lambda r: r["fran"])


# ============================================================ händelsemarkörer
def _event_list(store, ticker: str) -> list[dict]:
    """Makrohändelser, rapporter och HIGH-nyheter som kan förklara en topp eller dal."""
    rows = []
    ev = store.get_events()
    for k, ts in zip(ev["kind"], ev["ts"]):
        if k.startswith("RAPPORT "):
            t = k.split(" ", 1)[1]
            if t != ticker and not (t in MAG7 and ticker in ("NQ=F", "ES=F")):
                continue
            rows.append({"ts": ts, "namn": f"Rapport {t}", "typ": "Bolag"})
        else:
            rows.append({"ts": ts, "namn": EVENT_NAMES.get(k, k), "typ": "Makro"})
    keys = INDEX_NEWS.get(ticker, (ticker,))
    for key in keys:
        nw = store.get_news(key, limit=500, impact="high")
        for r in nw.itertuples():
            if key == "MARKNAD":     # allmänna marknadsnyheter: Fed-besked finns redan som makrohändelse
                continue
            ts = pd.to_datetime(r.published, utc=True, errors="coerce")
            if ts is not pd.NaT and not pd.isna(ts):
                rows.append({"ts": ts, "namn": str(r.title)[:140], "typ": "Nyhet", "lank": r.link or None,
                             "kalla": r.source})
    return rows


def pivots(h: np.ndarray, l: np.ndarray, w: int = 2) -> list[tuple[int, str]]:
    out = []
    for i in range(w, len(h) - w):
        if h[i] == h[i - w:i + w + 1].max():
            out.append((i, "topp"))
        if l[i] == l[i - w:i + w + 1].min():
            out.append((i, "dal"))
    return out


def event_markers(store, cfg, ticker: str, df: pd.DataFrame, interval: str, limit: int = 30) -> list[dict]:
    """Markörer 'E' på toppar/dalar som sammanfaller (±1 stapel) med en händelse i databasen."""
    if len(df) < 6:
        return []
    t = df["t"].to_numpy(dtype="int64")
    h, l, c = (df[k].to_numpy(float) for k in ("high", "low", "close"))
    piv = pivots(h, l)
    if not piv:
        return []
    events = _event_list(store, ticker)
    rule = (cfg.get_path("strategies.s1_intraday.body_rule", "close") if interval == "5m"
            else cfg.get_path("strategies.s2_swing.body_rule", "close"))
    bars = df.rename(columns={})[["open", "high", "low", "close"]].copy()
    bars.index = pd.to_datetime(t, unit="s", utc=True)
    out, used = [], set()
    for e in events:
        et = _epoch(e["ts"])
        if et < t[0] or et > t[-1] + (t[-1] - t[-2]):
            continue
        i = int(np.searchsorted(t, et, side="right") - 1)
        for j, kind in piv:
            if abs(j - i) <= 1 and (j, kind) not in used:
                used.add((j, kind))
                price = h[j] if kind == "topp" else l[j]
                st = price_status(price, "high" if kind == "topp" else "low", bars, bars.index[min(j + 1, len(bars) - 1)], rule) \
                    if j + 1 < len(bars) else "otestad"
                out.append({"t": int(t[j]), "typ": kind, "pris": _f(price), "namn": e["namn"], "kalla": e["typ"],
                            "lank": e.get("lank"), "tid": pd.Timestamp(e["ts"]).isoformat(), "status": st,
                            "rorelse3": _f(c[j + 3] / c[j] - 1) if j + 3 < len(c) and c[j] else None})
                break
    return sorted(out, key=lambda m: m["t"])[-limit:]


# ============================================================ kurs och marknadsstatus
def price_info(store, ticker: str, df: pd.DataFrame, interval: str = "1d") -> dict:
    """Senaste pris och förändring mot föregående dagsstängning (räknas från senaste avslut)."""
    if df.empty:
        return {}
    last_t, last = int(df["t"].iloc[-1]), _f(df["close"].iloc[-1])
    px = store.get_prices(ticker)
    prev = None
    ts = pd.Timestamp(last_t, unit="s", tz="UTC")
    if interval in ("1d", "1wk"):
        # dags-/veckostaplar: senaste handelsdagen i dagsdatan
        d = pd.Timestamp(pd.DatetimeIndex(px.index)[-1]).normalize() if not px.empty else ts.tz_localize(None).normalize()
        if d.tzinfo is not None:
            d = d.tz_localize(None)
    else:
        # handelsdagen för senaste stapeln: terminer (CME) byter dag 18:00 New York, övriga vid midnatt
        ny = ts.tz_convert("America/New_York")
        d = ((ny + pd.Timedelta(hours=6)) if ticker.endswith("=F") else ny).normalize().tz_localize(None)
    if not px.empty:
        # jämför alltid mot föregående dags officiella stängning (samma värde i alla tidsramar)
        pidx = pd.DatetimeIndex(px.index)
        pidx = pidx.tz_localize(None) if pidx.tz is not None else pidx
        older = px["close"][pidx.normalize() < d].dropna()
        prev = _f(older.iloc[-1]) if len(older) else None
    elif interval in ("5m", "60m", "4h"):
        days = pd.to_datetime(df["t"].to_numpy(), unit="s", utc=True).tz_convert("America/New_York").tz_localize(None).normalize()
        older = df["close"].to_numpy(float)[days < d]
        prev = _f(older[-1]) if len(older) else None
    # senaste data oavsett tidsram (5m om det finns, annars dagsdata)
    age = freshness.bar_age(store, ticker, "5m")
    latest = age.get("senaste_stapel")
    latest_t = _epoch(pd.Timestamp(latest) + pd.Timedelta(minutes=5)) if latest else None
    if latest_t is None and not px.empty:
        latest_t = _epoch(pd.Timestamp(px.index[-1]).tz_localize("America/New_York") + pd.Timedelta(hours=16)) \
            if pd.Timestamp(px.index[-1]).tzinfo is None else _epoch(px.index[-1])
    m = age.get("minuter")
    return {"senaste": last, "t": last_t, "foreg_stangning": prev,
            "forandring": (last / prev - 1) if last is not None and prev else None,
            "senaste_data_t": latest_t, "handelstid": freshness.in_trading_hours(ticker),
            "oppen": bool(freshness.in_trading_hours(ticker) and m is not None and m < 30)}


def chart_extras(store, cfg, ticker: str, interval: str, df: pd.DataFrame) -> dict:
    try:
        lv = chart_levels(store, cfg, ticker, interval)
    except Exception:  # noqa: BLE001 – nivåer är ett tillägg
        lv = []
    try:
        mk = event_markers(store, cfg, ticker, df, interval)
    except Exception:  # noqa: BLE001
        mk = []
    return {"nivastatus": lv, "markorer": mk, "kurs": price_info(store, ticker, df, interval)}


# ============================================================ makrokalender
def _series(store, sid: str) -> pd.Series:
    meta = store.list_series()
    row = meta[meta["series_id"] == sid] if not meta.empty else meta
    if row is None or row.empty:
        return pd.Series(dtype=float)
    s = store.get_series(row["source"].iloc[0], sid).dropna()
    s.index = pd.DatetimeIndex(s.index).tz_localize(None) if getattr(s.index, "tz", None) else pd.DatetimeIndex(s.index)
    return s.sort_index()


def _released(kind: str, ts: pd.Timestamp, data: dict) -> tuple[str | None, str | None]:
    """(tidigare, utfall) ur makroserierna i databasen – bara värden som var publicerade vid tidpunkten."""
    day = pd.Timestamp(ts).tz_convert("UTC").tz_localize(None)
    if kind == "CPI" and len(data.get("CPIAUCSL", [])) > 14:
        y = (data["CPIAUCSL"].pct_change(12) * 100).dropna()
        y = y[y.index < day.replace(day=1)]                  # KPI för föregående månad publiceras nu
        if len(y) >= 2:
            return f"{y.iloc[-2]:.1f} %".replace(".", ","), f"{y.iloc[-1]:.1f} %".replace(".", ",")
    if kind == "NFP" and len(data.get("PAYEMS", [])) > 3:
        d = data["PAYEMS"].diff().dropna()
        d = d[d.index < day.replace(day=1)]
        if len(d) >= 2:
            return f"{d.iloc[-2]:+.0f} t", f"{d.iloc[-1]:+.0f} t"
    if kind == "FOMC" and len(data.get("DFEDTARU", [])) > 2:
        s = data["DFEDTARU"]
        before, after = s[s.index < day.normalize()], s[s.index >= day.normalize() + pd.Timedelta(days=1)]
        if len(before) and len(after):
            return f"{before.iloc[-1]:.2f} %".replace(".", ","), f"{after.iloc[0]:.2f} %".replace(".", ",")
        if len(before):
            return f"{before.iloc[-1]:.2f} %".replace(".", ","), None
    return None, None


def _reaction_table(store, tickers: list[str], kinds, now) -> dict:
    """{ticker: {kind: DataFrame(ts, samma_dag)}} med reaktionen dag 1 (stängning före → reaktionsdagen)."""
    from analysis.event_study import reactions
    ev = store.get_events()
    out = {}
    for t in tickers:
        s = series_of(store, t)
        if len(s) < 30:
            continue
        out[t] = {}
        for k in kinds:
            ts = ev.loc[ev["kind"] == k, "ts"]
            if ts.empty:
                continue
            df = reactions(s, ts, is_rate(t), earnings=k.startswith("RAPPORT "), now=now)
            if not df.empty:
                out[t][k] = df
    return out


def calendar(store, tickers: list[str], now: pd.Timestamp | None = None, days_back: int = 60,
             days_ahead: int = 60, mag7: list[str] | None = None) -> dict:
    """Kalender som bara berör USD/amerikanska terminer och Mag7: KPI/NFP/FOMC (utfall ur FRED),
    ForexFactorys USD-händelser (prognos och föregående) och rapportdatum för Mag7."""
    from data_sources import forexfactory as ff
    now = pd.Timestamp(now or pd.Timestamp.now(tz="UTC"))
    lo, hi = now - pd.Timedelta(days=days_back), now + pd.Timedelta(days=days_ahead)
    mag7 = list(mag7 or [])
    ev = store.get_events()
    ev = ev[(ev["ts"] >= lo) & (ev["ts"] <= hi)]
    reports = ev[ev["kind"].isin([f"RAPPORT {t}" for t in mag7])]
    ev = ev[ev["kind"].map(lambda k: COUNTRY.get(k) == "USA").astype(bool)]   # bara USA-händelser (tom ram ok)
    fx = ff.load(store, lo, hi)
    data = {sid: _series(store, sid) for sid in ("CPIAUCSL", "PAYEMS", "DFEDTARU")}
    from analysis.event_study import reactions
    react = _reaction_table(store, tickers, sorted(set(ev["kind"])), now)
    series = {t: series_of(store, t) for t in react}

    def reaction(kind: str | None, ts, published: bool) -> dict:
        r = {}
        for t, kd in react.items():
            if published:
                one = reactions(series[t], [ts], is_rate(t), earnings=False, now=now)
                r[t] = {"rorelse": _f(one["samma_dag"].iloc[0])} if len(one) else None
            else:
                df = kd.get(kind) if kind else None
                x = df["samma_dag"].dropna() if df is not None else pd.Series(dtype=float)
                r[t] = {"snitt_abs": _f(x.abs().mean()), "n": int(len(x))} if len(x) else None
        return r

    used: set[str] = set()
    rows = []
    for k, ts in zip(ev["kind"], ev["ts"]):
        published = ts <= now
        prev, outcome = _released(k, ts, data) if published else (_released(k, now, data)[1], None)
        fc = None
        if not fx.empty:                         # samma händelse i ForexFactory → dess prognos på raden
            m = fx[fx["title"].isin(ff.SAME_AS.get(k, ())) & ((fx["ts"] - ts).abs() <= pd.Timedelta(minutes=90))]
            if not m.empty:
                fc, used = m.iloc[0]["forecast"], used | set(m["id"])
                prev = prev or m.iloc[0]["previous"]
        rows.append({"t": _epoch(ts), "tid": ts.isoformat(), "land": COUNTRY.get(k, "–"), "kod": k,
                     "handelse": EVENT_NAMES.get(k, k), "paverkan": "HIGH" if k in MACRO_KINDS else "MID",
                     "status": "publicerad" if published else "kommande", "tidigare": prev,
                     "prognos": fc, "utfall": outcome, "reaktion": reaction(k, ts, published), "kalla": "FRED"})
    for r in fx.itertuples():
        if r.id in used:
            continue
        published = r.ts <= now
        rows.append({"t": _epoch(r.ts), "tid": r.ts.isoformat(), "land": "USA", "kod": "FF",
                     "handelse": ff.name_sv(r.title), "paverkan": r.impact,
                     "status": "publicerad" if published else "kommande", "tidigare": r.previous,
                     "prognos": r.forecast, "utfall": None,
                     "reaktion": reaction(None, r.ts, published) if published and r.impact == "HIGH" else {},
                     "kalla": "ForexFactory"})
    for k, ts in zip(reports["kind"], reports["ts"]):
        t = k.split(" ", 1)[1]
        rows.append({"t": _epoch(ts), "tid": ts.isoformat(), "land": "USA", "kod": "RAPPORT",
                     "handelse": f"Rapport {t}", "paverkan": "HIGH",
                     "status": "publicerad" if ts <= now else "kommande", "tidigare": None, "prognos": None,
                     "utfall": None, "reaktion": {}, "kalla": "Yahoo"})
    rows.sort(key=lambda x: x["t"])
    last = ff.last_fetched(store)
    note = ("Prognos och föregående värde från ForexFactory (USD), utfall för KPI/NFP/Fed-räntan från FRED. "
            f"ForexFactory senast hämtad {last.tz_convert('Europe/Stockholm'):%Y-%m-%d %H:%M}." if last is not None else
            "ForexFactory har inte kunnat hämtas ännu (nfs.faireconomy.media måste vara tillåten i miljöns "
            "nätverksinställningar) – bara KPI/NFP/FOMC och Mag7-rapporter visas.")
    return {"rader": rows, "prognos_kalla": "ForexFactory" if last is not None else None, "not": note}


# ============================================================ vad kan vi förvänta oss
def _sweep_frequency(bars: pd.DataFrame, levels: list, rule: str, horizon: int, years: int = 3) -> dict:
    """Andel nivåer som svepts (veke bortom, kroppen innanför) inom `horizon` staplar efter aktivering."""
    if bars.empty or not levels:
        return {"n": 0, "andel": None}
    start = bars.index[-1] - pd.DateOffset(years=years)
    idx = bars.index
    swept = total = 0
    for lv in levels:
        if lv.active_from < start:
            continue
        a = int(np.searchsorted(idx.values, lv.active_from.to_datetime64()))
        if a + horizon > len(idx):
            continue                                       # utfallet är inte känt än
        st, ts = classify(lv, bars, rule, limit=horizon)
        total += 1
        swept += st == "svept"
    return {"n": total, "andel": (swept / total) if total else None, "for_lite": total < MIN_N}


def _sigma_band(s: pd.Series, h: int, rate: bool, years: int = 3) -> dict:
    x = s[s.index >= s.index[-1] - pd.DateOffset(years=years)]
    if len(x) < h + 20:
        return {"n": int(max(len(x) - h, 0))}
    ch = (x.diff(h) if rate else x.pct_change(h)).dropna()
    sd = float(ch.std())
    last = float(x.iloc[-1])
    lo, hi = (last - sd, last + sd) if rate else (last * (1 - sd), last * (1 + sd))
    return {"n": int(len(ch)), "sigma": _f(sd), "lag": _f(lo), "hog": _f(hi), "senaste": _f(last),
            "period": f"{x.index[0]:%Y-%m-%d} – {x.index[-1]:%Y-%m-%d}"}


def expectations(store, cfg, ticker: str, now: pd.Timestamp | None = None) -> dict:
    from analysis.history_stats import vol_regime
    from analysis.reports import event_lines, scheduled_events  # noqa: F401 – återanvänd kalenderlogiken
    from analysis.seasonality import seasonal_outlook
    now = pd.Timestamp(now or pd.Timestamp.now(tz="UTC"))
    s = series_of(store, ticker)
    rate = is_rate(ticker)
    out = {"ticker": ticker, "dagar": int(len(s))}
    if len(s) < 60:
        return {**out, "saknas": True}
    last = float(s.iloc[-1])
    sma50, sma200 = s.rolling(50).mean().iloc[-1], s.rolling(200).mean().iloc[-1] if len(s) >= 200 else None
    vr = vol_regime(s, rate)
    trend = {"senaste": _f(last), "sma50": _f(sma50), "sma200": _f(sma200),
             "over_sma50": bool(last > sma50) if _f(sma50) is not None else None,
             "over_sma200": bool(last > sma200) if _f(sma200) is not None else None,
             "vol": _f(vr.get("nu")), "vol_percentil": _f(vr.get("percentil")), "regim": vr.get("regim")}
    # nivåer på dagsdata (strategi 2:s periodnivåer) – historisk svepfrekvens och närmaste otestade nivå
    bars, levels, rule = level_source(store, cfg, ticker, "1d")
    near = {}
    if levels and not bars.empty:
        px = float(bars["close"].iloc[-1])
        live = [(lv, *classify(lv, bars, rule)) for lv in levels
                if lv.active_from <= bars.index[-1] < lv.expires]
        untested = [lv for lv, st, _ in live if st == "otestad"]
        above = sorted([lv for lv in untested if lv.price > px], key=lambda x: x.price)
        below = sorted([lv for lv in untested if lv.price < px], key=lambda x: -x.price)
        for key, lst in (("over", above), ("under", below)):
            if lst:
                lv = lst[0]
                near[key] = {"namn": level_label(lv.name, lv.period), "pris": _f(lv.price),
                             "avstand": _f(lv.price / px - 1), "sida": lv.side}
    ev_kinds = list(MACRO_KINDS) + ([f"RAPPORT {ticker}"] if ticker in MAG7 else
                                    [f"RAPPORT {t}" for t in MAG7] if ticker in ("NQ=F", "ES=F") else [])
    react = _reaction_table(store, [ticker], ev_kinds, now).get(ticker, {})
    opex_hist = _opex_reaction(s, rate, now)
    out["trend"] = trend
    out["horisonter"] = {}
    for name, h in HORIZONS.items():
        so = seasonal_outlook(store, ticker, SEASON_KEY[name], today=now)
        sw = _sweep_frequency(bars, levels, rule, h) if levels else {"n": 0, "andel": None}
        end = now + pd.Timedelta(days={5: 7, 21: 30, 63: 91}[h])
        evs = []
        for e in scheduled_events(store, list(MAG7), now, end):
            if e["typ"] == "RAPPORT" and not (e.get("ticker") == ticker or ticker in ("NQ=F", "ES=F")):
                continue
            key = f"RAPPORT {e['ticker']}" if e["typ"] == "RAPPORT" else e["typ"]
            hist = None
            if key == "OPEX":
                hist = opex_hist
            elif key in react:
                x = react[key]["samma_dag"].dropna()
                hist = {"n": int(len(x)), "median": _f(x.median()), "andel_upp": _f((x > 0).mean()),
                        "for_lite": len(x) < MIN_N} if len(x) else None
            evs.append({"t": _epoch(e["ts"]), "handelse": e["namn"],
                        "typ": {"RAPPORT": "Bolag", "OPEX": "Flöde"}.get(e["typ"], "Makro"), "historik": hist})
        for e in _geo_events(store, now, end):
            evs.append(e)
        out["horisonter"][name] = {
            "dagar": h, "intervall": _sigma_band(s, h, rate),
            "sasong": {k: so.get(k) for k in ("n", "median", "medel", "andel_pos", "for_lite", "period", "fran", "till")},
            "svep": sw, "handelser": sorted(evs, key=lambda x: x["t"]), "nara_nivaer": near}
    out["ranta"] = rate
    return out


def _opex_reaction(s: pd.Series, rate: bool, now) -> dict | None:
    from data_sources.events import opex_dates
    op = opex_dates(str(s.index[0].date()), months_ahead=0)["datum"]
    r = returns(s, rate)
    days = pd.DatetimeIndex(pd.to_datetime(op)).normalize()
    x = r[r.index.normalize().isin(days)].dropna()
    if not len(x):
        return None
    return {"n": int(len(x)), "median": _f(x.median()), "andel_upp": _f((x > 0).mean()), "for_lite": len(x) < MIN_N}


def _geo_events(store, now, end) -> list[dict]:
    """Geopolitiska datum som faktiskt finns i händelsetabellen (typer som börjar med GEO)."""
    ev = store.get_events()
    ev = ev[ev["kind"].str.upper().str.startswith("GEO") & (ev["ts"] > now) & (ev["ts"] <= end)]
    return [{"t": _epoch(ts), "handelse": k, "typ": "Geopolitik", "historik": None} for k, ts in zip(ev["kind"], ev["ts"])]


# ============================================================ marknad
def instrument_cards(store, universe) -> list[dict]:
    out = []
    for t in CARD_TICKERS:
        s = series_of(store, t)
        row = {"ticker": t, "namn": universe.name(t)}
        if len(s) < 6:
            out.append({**row, "saknas": True})
            continue
        last = float(s.iloc[-1])
        sma50 = s.rolling(50).mean().iloc[-1] if len(s) >= 50 else None
        sma200 = s.rolling(200).mean().iloc[-1] if len(s) >= 200 else None
        lage = []
        if _f(sma50) is not None:
            lage.append("över SMA50" if last > sma50 else "under SMA50")
        if _f(sma200) is not None:
            lage.append("över SMA200" if last > sma200 else "under SMA200")
        out.append({**row, "senaste": _f(last), "datum": f"{s.index[-1]:%Y-%m-%d}",
                    "dag": _f(last / s.iloc[-2] - 1), "vecka": _f(last / s.iloc[-6] - 1),
                    "spark": [_f(v) for v in s.iloc[-60:]], "lage": " · ".join(lage) or None})
    return out


def pair_table(store, bus) -> list[dict]:
    sig = bus.latest("signal.proposal")
    signals = sig.payload.get("signals", []) if sig else []
    rows = []
    for a, b in PAIRS:
        sa, sb = series_of(store, a), series_of(store, b)
        corr = None
        if len(sa) > 70 and len(sb) > 70:
            j = pd.concat([sa.pct_change(), sb.pct_change()], axis=1, join="inner").dropna().iloc[-60:]
            corr = _f(j.corr().iloc[0, 1]) if len(j) >= 40 else None
        latest = None
        for s in signals:
            if s.get("ticker") not in (a, b):
                continue
            for tr in s.get("senaste_affarer") or []:
                if tr.get("smt") and tr.get("sweep_ts"):
                    if latest is None or str(tr["sweep_ts"]) > latest["tid"]:
                        latest = {"tid": str(tr["sweep_ts"]), "ticker": s["ticker"], "strategi": s.get("strategi"),
                                  "tidsram": s.get("tidsram"), "niva": tr.get("level"), "text": tr.get("smt"),
                                  "riktning": "LÅNG" if (tr.get("direction") or 0) > 0 else "KORT"}
        rows.append({"par": f"{a} – {b}", "a": a, "b": b, "korrelation_60d": corr, "senaste_smt": latest})
    return rows


def movers(store, bus, n: int = 10) -> dict:
    ana = bus.latest("analysis.report")
    assets = (ana.payload.get("tillgangar", {}) if ana else {})
    groups = {"nasdaq100": [], "sp500": [], "omxs30": []}
    pe_now = {}
    with store.conn() as c:
        for t, v, d in c.execute("SELECT ticker, value, asof FROM fundamentals WHERE metric='pe_ttm' ORDER BY asof"):
            pe_now.setdefault(t, []).append((d, v))
    for t, a in assets.items():
        for g in a.get("index") or []:
            if g not in groups:
                continue
            px = store.get_prices(t)
            vm = None
            if len(px) > 21 and px["volume"].iloc[-21:-1].mean() > 0:
                vm = _f(px["volume"].iloc[-1] / px["volume"].iloc[-21:-1].mean())
            hist = pe_now.get(t, [])
            pe = _f(hist[-1][1]) if hist else None
            pe5 = None
            if len(hist) >= 2 and (pd.Timestamp(hist[-1][0]) - pd.Timestamp(hist[0][0])).days >= 4 * 365:
                pe5 = _f(np.mean([v for d, v in hist if pd.Timestamp(d) >= pd.Timestamp(hist[-1][0]) - pd.DateOffset(years=5)]))
            groups[g].append({"ticker": t, "namn": a.get("namn"), "senaste": _f(a.get("senaste")),
                              "dag": _f(a.get("avk_1d")), "volym_x": vm, "pe": pe, "pe_5ar": pe5})
    for g in groups:
        groups[g] = sorted(groups[g], key=lambda r: -abs(r["dag"] or 0))[:n]
    return {"grupper": groups, "not": "P/E-snitt 5 år kräver fem års sparade nyckeltal – visas som – tills historiken finns."}


# ============================================================ facit och status
def facit(store) -> dict:
    j = store.journal()
    if j.empty:
        return {"per_strategi": [], "senaste": []}
    closed = j[j["status"] != "ÖPPEN"].copy()
    per = []
    for name, g in closed.groupby("strategy"):
        r = g["r"].astype(float)
        per.append({"strategi": name, "n": int(len(g)), "traffsakerhet": _f((r > 0).mean()), "snitt_r": _f(r.mean())})
    cols = [c for c in ("strategy", "ticker", "direction", "opened", "closed", "entry", "exit", "status", "r") if c in j]
    last = j.sort_values("opened", ascending=False)[cols].head(40)
    last = last.astype(object).where(pd.notna(last), None)
    return {"per_strategi": per, "senaste": last.to_dict("records"), "oppna": int((j["status"] == "ÖPPEN").sum())}


def data_summary(rows: list[dict]) -> dict:
    """Statuspunkten i huvudet: fördröjd om något instrument under handelstid har gul/röd data."""
    late = [r["ticker"] for r in rows if r.get("handelstid") and r.get("farg") != "gron"]
    return {"aktuell": not late, "fordrojda": late}


def proposals(signals: list[dict], cfg) -> dict:
    """Bara förslag som agent 01 godkänt (KÖP/SÄLJ) samt BEVAKA som inte avvisats."""
    out = []
    for s in signals:
        st = s.get("status") or ""
        godkand = s.get("beslut") == "GODKÄND" and s.get("slutligt") in ("KÖP", "SÄLJ")
        bevaka = "BEVAKA" in st and s.get("beslut") not in ("AVVISAD", "NEDGRADERAD")
        if not (godkand or bevaka):
            continue
        skal = s.get("skal") or []
        trig = next((x.split(": ", 1)[1] for x in skal if x.startswith("Väntar på trigger")), None)
        stop = s.get("stop")
        if godkand and stop is not None:
            ogiltig = f"Ogiltig om priset når stoppet {stop:g}" if isinstance(stop, (int, float)) else None
        elif trig:
            ogiltig = "Ogiltig om kroppen stänger bortom nivån (brott) eller om triggern inte kommer inom tidsfönstret"
        else:
            ogiltig = None
        risk = cfg.get_path(f"strategies.{s.get('strategi')}.risk_per_trade", None)
        out.append({**{k: s.get(k) for k in ("ticker", "namn", "strategi", "tidsram", "entry", "stop", "mal", "lage",
                                             "bt_affarer", "bt_traff", "bt_snitt_r", "max_position", "invandningar")},
                    "forslag": s.get("slutligt") if godkand else "BEVAKA", "varfor": skal, "trigger": trig,
                    "ogiltig_om": ogiltig, "risk_per_affar": _f(risk)})
    return {"forslag": out}


# ============================================================ signaler: volymlarm med z-värde
def volume_z(store, ticker: str, date: str | None, lookback: int = 20) -> float | None:
    """z-värde för dagsvolymen mot de 20 föregående dagarna (bara data fram till larmdagen)."""
    if not date:
        return None
    px = store.get_prices(ticker)
    if px.empty or "volume" not in px:
        return None
    v = px["volume"].dropna()
    v = v[v.index <= pd.Timestamp(date)]
    if len(v) < lookback + 1:
        return None
    hist = v.iloc[-lookback - 1:-1]
    sd = float(hist.std())
    return _f((float(v.iloc[-1]) - float(hist.mean())) / sd) if sd > 0 else None


def volume_alerts(store, bus, days: int = 2, limit: int = 40) -> list[dict]:
    since = (pd.Timestamp.now(tz="UTC") - pd.Timedelta(days=days)).isoformat()
    out = []
    for m in bus.recent("volume.alert", since=since, limit=50):
        for a in m.payload.get("larm", []):
            z = volume_z(store, a.get("ticker"), a.get("datum")) if a.get("typ") == "dagsvolym" else None
            out.append({"ts": m.ts, "ticker": a.get("ticker"), "namn": a.get("namn"), "typ": a.get("typ"),
                        "tid": a.get("datum") or a.get("tid"), "ganger": _f(a.get("ganger_normalt")),
                        "z": z, "kursforandring": _f(a.get("kursforandring"))})
    return out[:limit]


# ============================================================ makro: nyckeltal och räntekurvor
MACRO_KEYS = {
    "USA": [("Styrränta (Fed, övre)", "DFEDTARU", "niva"), ("KPI årstakt", "CPIAUCSL", "yoy"),
            ("Arbetslöshet", "UNRATE", "niva"), ("10-årig ränta", "DGS10", "niva")],
    "SE": [("Styrränta (Riksbanken)", "SECBREPOEFF", "niva"), ("KPIF årstakt", "SE_KPIF", "niva"),
           ("Arbetslöshet", "SE_ARBETSLOS", "niva"), ("10-årig ränta", "SEGVB10YC", "niva")],
}
CURVES = {"USA": [("2 år", "DGS2"), ("5 år", "DGS5"), ("10 år", "DGS10")],
          "SE": [("2 år", "SEGVB2YC"), ("5 år", "SEGVB5YC"), ("10 år", "SEGVB10YC")]}


def macro_keys(store) -> dict:
    """Senaste värde, förändring mot föregående observation (månadsdata) eller för en månad sedan (dagsdata)."""
    out = {}
    for land, items in MACRO_KEYS.items():
        rows = []
        for namn, sid, how in items:
            s = _series(store, sid)
            if how == "yoy" and len(s) > 13:
                s = (s.pct_change(12, fill_method=None) * 100).dropna()
            if s.empty:
                rows.append({"namn": namn, "serie": sid, "varde": None, "forandring": None, "datum": None})
                continue
            daily = len(s) > 2 and (s.index[-1] - s.index[-2]).days < 7
            ref = s[s.index <= s.index[-1] - pd.Timedelta(days=30)] if daily else s.iloc[:-1]
            rows.append({"namn": namn, "serie": sid, "varde": _f(s.iloc[-1]),
                         "forandring": _f(s.iloc[-1] - ref.iloc[-1]) if len(ref) else None,
                         "jamfort_med": "en månad sedan" if daily else "föregående",
                         "datum": s.index[-1].strftime("%Y-%m-%d")})
        out[land] = rows
    curves = {}
    for land, pts in CURVES.items():
        row = []
        for namn, sid in pts:
            s = _series(store, sid)
            m = s[s.index <= s.index[-1] - pd.Timedelta(days=30)] if len(s) else s
            row.append({"lopt": namn, "serie": sid, "varde": _f(s.iloc[-1]) if len(s) else None,
                        "for_en_manad": _f(m.iloc[-1]) if len(m) else None,
                        "datum": s.index[-1].strftime("%Y-%m-%d") if len(s) else None})
        curves[land] = row
    return {"nyckeltal": out, "kurvor": curves}
