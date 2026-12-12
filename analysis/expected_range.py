"""Statistiskt förväntat intervall för vecka, månad och kvartal från realiserad volatilitet.

±1 standardavvikelse ≈ 68 % och ±2 ≈ 95 % av utfallen OM rörelserna är normalfördelade och
volatiliteten består. Det är ett STATISTISKT INTERVALL – INTE EN PROGNOS. Ingen riktning antas (drift = 0).
Kurser: log-normalt intervall kring senaste stängningen. Räntor: ± procentenheter.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from analysis.market_data import is_rate, series_of

HORIZON_DAYS = {"vecka": 5, "manad": 21, "kvartal": 63}
LABEL = "Statistiskt intervall från realiserad volatilitet – inte en prognos"


def expected_range(s: pd.Series, horisont: str, rate: bool = False, lookback: int = 60) -> dict:
    out = {"horisont": horisont, "lookback_dagar": lookback, "etikett": LABEL, "n": 0}
    if len(s) < lookback + 1:
        return out
    last = float(s.iloc[-1])
    h = HORIZON_DAYS[horisont]
    if rate:
        sd = float(s.diff().dropna().iloc[-lookback:].std())
        sig = sd * np.sqrt(h)
        band = {f"{k}{z}": last + sgn * z * sig for z in (1, 2) for k, sgn in (("lag", -1), ("hog", 1))}
    else:
        sd = float(np.log(s).diff().dropna().iloc[-lookback:].std())
        sig = sd * np.sqrt(h)
        band = {f"{k}{z}": last * float(np.exp(sgn * z * sig)) for z in (1, 2) for k, sgn in (("lag", -1), ("hog", 1))}
    out.update({"senaste": last, "datum": f"{s.index[-1]:%Y-%m-%d}", "sigma": sig, "n": lookback,
                "arsvol": sd * np.sqrt(252), **band})
    return out


def expected_ranges(store, sym: str, lookback: int = 60) -> dict:
    s = series_of(store, sym)
    rate = is_rate(sym)
    return {h: expected_range(s, h, rate, lookback) for h in HORIZON_DAYS}
