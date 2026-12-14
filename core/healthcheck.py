"""Kontroll av alla datakällor och inställningar:  python main.py kontroll

Gör ett litet anrop mot varje API och skriver ut OK / VARNING / FEL med förklaring.
Inga mejl eller notiser skickas.
"""
from __future__ import annotations

import os
import smtplib
import ssl
import time
import traceback

import pandas as pd

from data_sources import events, fallback, flows, insider, macro, market, news, options, universe


def _checks(cfg, session):
    ua_contact = os.environ.get(cfg.get_path("general.contact_env", "SEC_CONTACT_EMAIL"), "")
    fred_key = cfg.secret("macro.fred.api_key_env")

    def yahoo_daily():
        df = market._fetch_yahoo_chart(session, "SPY", (pd.Timestamp.today() - pd.Timedelta(days=10)).strftime("%Y-%m-%d"))
        return f"SPY {len(df)} dagar, senast {df.index[-1].date()}"

    def yahoo_5m():
        df = market.fetch_intraday(session, "NQ=F", "5m", pd.Timestamp.now(tz="UTC") - pd.Timedelta(days=2))
        return f"NQ=F {len(df)} staplar (5m)"

    def coinbase():
        df = fallback.fetch_coinbase(session, "BTC-USD", "5m", pd.Timestamp.now(tz="UTC") - pd.Timedelta(hours=3))
        return f"BTC-USD {len(df)} staplar (5m), senast {df.index[-1]:%H:%M} UTC – reserv när Yahoo är spärrat"

    def twelvedata():
        key = os.environ.get(cfg.get_path("market.fallback.twelvedata_api_key_env", "TWELVEDATA_API_KEY"), "")
        if not key:
            raise Warning("TWELVEDATA_API_KEY saknas – ingen reservkälla för QQQ/SPY när Yahoo är spärrat "
                          "(gratis nyckel på twelvedata.com)")
        df = fallback.fetch_twelvedata(session, "SPY", "5m", pd.Timestamp.now(tz="UTC") - pd.Timedelta(hours=2), key)
        return f"SPY {len(df)} staplar (5m) – anropet räknas mot gratisgränsen 800/dag"

    def yfin():
        if market.yf is None:
            raise RuntimeError("yfinance saknas – kör: pip install yfinance (krävs för optioner, 13F och snabbare kurser)")
        spot, ch = options.load_chains("QQQ", 1)
        return f"yfinance OK, QQQ {spot:.2f}, {len(ch)} förfall"

    def wiki():
        return f"S&P 500: {len(universe.fetch_constituents(session, 'sp500'))} bolag, " \
               f"OMXS30: {len(universe.fetch_constituents(session, 'omxs30'))} bolag"

    def fred_csv():
        s = macro.fetch_fred(session, "DGS10", "2025-01-01")
        return f"DGS10 senast {s.index[-1].date()} = {s.iloc[-1]}"

    def fred_api():
        if not fred_key:
            raise Warning("FRED_API_KEY saknas i .env – KPI-tider blir okända och NFP uppskattas")
        d = events.fred_release_dates(session, 10, fred_key, "2026-01-01")
        return f"KPI-datum hämtade ({len(d)} st), nästa: {next((x for x in d if x >= pd.Timestamp.today().date()), '–')}"

    def riksbank():
        s = macro.fetch_riksbank(session, "SECBREPOEFF", (pd.Timestamp.today() - pd.Timedelta(days=20)).strftime("%Y-%m-%d"),
                                 api_key=cfg.secret("macro.riksbank.api_key_env"))
        return f"styrränta {s.iloc[-1]} % ({s.index[-1].date()})"

    def url_series(sid):
        def f():
            s = macro.fetch_scb(session, cfg.get_path(f"macro.url_series.{sid}.url"))
            return f"{sid}: {len(s)} värden, senast {s.index[-1]:%Y-%m}"
        return f

    def sec():
        if not ua_contact:
            raise RuntimeError("SEC_CONTACT_EMAIL saknas i .env – SEC nekar anrop utan kontaktadress")
        n = len(market.sec_cik_map(session))
        f4 = insider.sec_recent_form4(session, 1)
        return f"{n} bolag i SEC-registret, {len(f4)} färska Form 4-anmälningar"

    def finra():
        for d in pd.bdate_range(end=pd.Timestamp.today().normalize(), periods=6)[::-1]:
            df = flows.finra_short_volume(session, d)
            if not df.empty:
                return f"{d.date()}: {len(df)} symboler"
        raise RuntimeError("ingen FINRA-fil hittades senaste 6 handelsdagarna")

    def fi():
        for d in pd.bdate_range(end=pd.Timestamp.today().normalize(), periods=5)[::-1]:
            df = insider.fi_transactions(session, d, max_pages=1)
            if not df.empty:
                return f"{d.date()}: {len(df)} insynsaffärer på första sidan"
        raise RuntimeError("inga insynsaffärer hittades senaste 5 dagarna (eller ändrat sidformat)")

    def gnews():
        return f"{len(news.fetch_ticker_news(session, 'AAPL', 'Apple', 5))} rubriker för Apple"

    def fedrss():
        return f"{len(news.fetch_feed(session, cfg.get_path('news.macro_feeds')[0]))} pressmeddelanden"

    def forexfactory():
        from data_sources.forexfactory import URL, parse
        r = session.get(URL, timeout=20)
        r.raise_for_status()
        rows = parse(r.json(), ["USD"])
        return f"{len(rows)} USD-händelser denna vecka, {sum(x['impact'] == 'HIGH' for x in rows)} med hög påverkan"

    def kodlas():
        from core.lock import MIN_LEN, code
        c = code()
        if not c:
            raise Warning("SAUDADE_KOD saknas – terminalen, rapporterna och databasen på data-state är olåsta")
        if len(c) < MIN_LEN:
            raise Warning(f"SAUDADE_KOD är kortare än {MIN_LEN} tecken – för lätt att gissa, välj en längre kod")
        from core.lock import LEVEL_ENV, LEVEL_NAME, level_codes
        lv = level_codes()
        short = [LEVEL_ENV[k] for k, v in lv.items() if len(v) < MIN_LEN]
        if short:
            raise Warning(f"{', '.join(short)} är kortare än {MIN_LEN} tecken – välj längre koder")
        return "nivåer: " + "; ".join(f"{LEVEL_ENV[k]} = {LEVEL_NAME[k]}" for k in sorted(lv, reverse=True))

    def smtp():
        e = cfg.get_path("email", {})
        user, pwd = os.environ.get(e.get("user_env", "EMAIL_USER")), os.environ.get(e.get("password_env", "EMAIL_APP_PASSWORD"))
        to = os.environ.get(e.get("to_env", "EMAIL_TO"))
        if not (user and pwd and to):
            raise Warning("E-post ej inställd (EMAIL_TO/EMAIL_USER/EMAIL_APP_PASSWORD) – notiser går via ntfy")
        with smtplib.SMTP(e.get("smtp_host", "smtp.gmail.com"), int(e.get("smtp_port", 587)), timeout=30) as s:
            s.starttls(context=ssl.create_default_context())
            s.login(user, pwd)
        return "inloggning OK (inget mejl skickat – använd 'python main.py testmejl')"

    def push():
        n = cfg.get_path("notify", {})
        topic = os.environ.get("NTFY_TOPIC") or n.get("ntfy_topic")
        if not topic and not n.get("webhook"):
            raise Warning("Ingen push-kanal – sätt miljövariabeln NTFY_TOPIC för notiser i mobilen")
        return f"ntfy: {'inställt' if topic else '–'}, webhook: {'ja' if n.get('webhook') else 'nej'}"

    yield "Kodlås – SAUDADE_KOD", kodlas
    yield "Yahoo – dagskurser", yahoo_daily
    yield "Yahoo – 5-minutersstaplar", yahoo_5m
    yield "Coinbase – krypto 5m/60m (reserv)", coinbase
    yield "Twelve Data – QQQ/SPY 5m/60m (reserv)", twelvedata
    yield "yfinance – optioner/13F", yfin
    yield "Wikipedia – indexlistor", wiki
    yield "FRED – makroserier (CSV)", fred_csv
    yield "FRED – nyhetskalender (API-nyckel)", fred_api
    yield "ForexFactory – ekonomisk kalender (USD)", forexfactory
    yield "Riksbanken – SWEA", riksbank
    for sid in cfg.get_path("macro.url_series", {}):
        yield f"{cfg.get_path(f'macro.url_series.{sid}.source')} – {sid}", url_series(sid)
    yield "SEC EDGAR – Form 4/nyckeltal", sec
    yield "FINRA – mörkpool-proxy", finra
    yield "Finansinspektionen – insynsregistret", fi
    yield "Google News – nyheter", gnews
    yield "Federal Reserve – RSS", fedrss
    yield "E-post – Gmail SMTP (valfritt i molnet)", smtp
    yield "Push-notiser", push


def run_checks(cfg, session) -> int:
    rows, fails = [], 0
    for name, fn in _checks(cfg, session):
        t0 = time.time()
        try:
            status, info = "OK", fn()
        except Warning as w:
            status, info = "VARNING", str(w)
        except Exception as e:  # noqa: BLE001
            status, info = "FEL", f"{type(e).__name__}: {e}"[:220]
            fails += 1
            if os.environ.get("DEBUG"):
                traceback.print_exc()
        rows.append((status, name, info, time.time() - t0))
        print(f"{'✔' if status == 'OK' else '!' if status == 'VARNING' else '✘'} {status:8} {name:40} {info}  ({rows[-1][3]:.1f}s)",
              flush=True)
    ok = sum(r[0] == "OK" for r in rows)
    warn = sum(r[0] == "VARNING" for r in rows)
    print(f"\n{ok} OK, {warn} varningar, {fails} fel av {len(rows)} kontroller."
          + (" Åtgärda raderna märkta FEL." if fails else " Allt redo att köras."))
    return 1 if fails else 0
