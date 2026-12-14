"""Driftstatusen (okrypterad på data-state) får aldrig innehålla hemligheter, kurser eller signalriktningar."""
from core.health import _clean, _mask


def test_mask_removes_keys_urls_and_numbers():
    t = ("ProxyError: https://api.stlouisfed.org/fred/series/observations?series_id=CPI&api_key=abc123SECRET "
         "token=xyz entry 26455.75 stopp 26500,25")
    m = _mask(t)
    assert "abc123SECRET" not in m and "xyz" not in m and "series_id" not in m
    assert "26455" not in m and "26500" not in m and "api.stlouisfed.org/fred/series/observations?…" in m


def test_clean_nested_and_truncates():
    d = _clean({"misslyckade": ["x" * 500, "FRED: https://a.b/c?api_key=SECRET"], "antal": 2})
    assert len(d["misslyckade"][0]) < 260 and "SECRET" not in d["misslyckade"][1] and d["antal"] == 2


def test_status_has_no_prices_or_directions(tmp_path):
    import json
    from pathlib import Path
    f = Path(__file__).resolve().parents[1] / "core" / "health.py"
    src = f.read_text(encoding="utf-8")
    for banned in ('"entry"', '"stop"', '"mal"', '"action"', "slutligt_forslag", "outlook_views WHERE"):
        assert banned not in src
