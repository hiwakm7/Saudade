"""Del C: institutionella outlooks – import, dubblettspärr, utvärdering, krympning och konsensus (offline)."""
import json

import numpy as np
import pandas as pd
import pytest

from analysis import outlooks as O
from core.storage import Storage


def _store(tmp_path) -> Storage:
    st = Storage(tmp_path / "db" / "agents.db")
    idx = pd.bdate_range("2024-01-01", "2026-12-11")
    # syntetisk kurs: stiger linjärt 100 → ~178; ränta sjunker 4,5 → ~3,0
    px = pd.DataFrame({"open": np.linspace(100, 178, len(idx)), "high": np.linspace(101, 179, len(idx)),
                       "low": np.linspace(99, 177, len(idx)), "close": np.linspace(100, 178, len(idx)),
                       "volume": 1e6}, index=idx)
    px["adj_close"] = px["close"]
    st.upsert_prices("ES=F", px)
    st.upsert_prices("GC=F", px)
    st.upsert_series("FRED", "DGS10", pd.Series(np.linspace(4.5, 3.0, len(idx)), index=idx), "USA 10 år")
    return st


def _view(inst="Bank A", pub="2025-01-02", end="2025-12-31", t="ES=F", typ="riktning", rd="UPP", varde=None):
    return {"institution": inst, "publicerad": pub, "dokument": "a.pdf", "tillgang": t, "typ": typ,
            "varde": varde, "enhet": "", "horisont_slut": end, "riktning": rd,
            "sammanfattning": "Kort sammanfattning med egna ord.", "sida": 3}


SHA = "a" * 64


def test_import_validates_and_stores_price(tmp_path):
    st = _store(tmp_path)
    res = O.import_views(st, {"dokument": "a.pdf", "sha256": SHA,
                              "vyer": [_view(typ="kursmal", varde=200), _view(t="DGS10", typ="rantebana", rd="NED", varde=3.5)]})
    assert res["status"] == "importerad" and res["antal_vyer"] == 2
    df = O.views_df(st)
    es = df[df.tillgang == "ES=F"].iloc[0]
    assert es.pris_publicering == pytest.approx(float(O.series_of(st, "ES=F").loc["2025-01-02"]))
    assert es.status == "VÄNTAR"
    # alias: ^GSPC prissätts via ES=F
    res2 = O.import_views(st, {"dokument": "b.pdf", "sha256": "b" * 64, "vyer": [_view(t="^GSPC")]})
    assert res2["utan_pris"] == []


@pytest.mark.parametrize("bad, msg", [
    ({"riktning": "UPPÅT"}, "riktning"), ({"tillgang": "S&P 500"}, "tillgang"), ({"horisont_slut": "2024-12-31"}, "efter"),
    ({"typ": "kursmal", "varde": None}, "varde krävs"), ({"publicerad": "2099-01-01"}, "framtiden"),
    ({"sammanfattning": "En. Två. Tre meningar är för mycket."}, "två meningar"), ({"publicerad": "1/2 2025"}, "datum")])
def test_invalid_views_import_nothing(tmp_path, bad, msg):
    st = _store(tmp_path)
    with pytest.raises(ValueError, match=msg):
        O.import_views(st, {"dokument": "a.pdf", "sha256": SHA, "vyer": [_view(), {**_view(), **bad}]})
    assert O.views_df(st).empty


def test_duplicate_blocked_on_sha256_of_inbox_file(tmp_path):
    st = _store(tmp_path)
    inbox = tmp_path / "inkorg"
    inbox.mkdir()
    (inbox / "a.pdf").write_bytes(b"%PDF outlook")
    assert [x["importerad"] for x in O.inbox_status(st, inbox)] == [False]
    data = {"dokument": "a.pdf", "vyer": [_view()]}
    assert O.import_views(st, data, inbox)["status"] == "importerad"
    again = O.import_views(st, {"dokument": "a.pdf", "vyer": [_view(inst="Annan")]}, inbox)
    assert again["status"] == "redan importerad" and len(O.views_df(st)) == 1
    st_ = O.inbox_status(st, inbox)
    assert st_[0]["importerad"] and st_[0]["antal_vyer"] == 1 and st_[0]["sha256"] == O.sha256_file(inbox / "a.pdf")
    # fel sha256 i JSON mot filen i inkorgen stoppas
    with pytest.raises(ValueError, match="stämmer inte"):
        O.import_views(st, {"dokument": "a.pdf", "sha256": "c" * 64, "vyer": [_view()]}, inbox)


def test_import_file_archive_and_reimport_is_idempotent(tmp_path):
    st = _store(tmp_path)
    p = tmp_path / "vy.json"
    p.write_text(json.dumps({"dokument": "a.pdf", "sha256": SHA, "vyer": [_view()]}), encoding="utf-8")
    arch = tmp_path / "vyer"
    assert O.import_file(st, p, tmp_path, arch)["status"] == "importerad"
    assert len(list(arch.glob("*.json"))) == 1
    st2 = _store(tmp_path / "ny")                       # som efter återställning från data-state
    assert [r["status"] for r in O.reimport_archive(st2, arch, tmp_path)] == ["importerad"]
    assert [r["status"] for r in O.reimport_archive(st2, arch, tmp_path)] == ["redan importerad"]


def test_evaluation_right_wrong_partial_and_errors(tmp_path):
    st = _store(tmp_path)
    O.import_views(st, {"dokument": "a.pdf", "sha256": SHA, "vyer": [
        _view(inst="Rätt", rd="UPP", typ="kursmal", varde=150),           # kursen steg → rätt
        _view(inst="Fel", rd="NED"),                                        # fel
        _view(inst="Ränta", t="DGS10", typ="rantebana", rd="NED", varde=4.0),
        _view(inst="Delvis", pub="2026-09-01", end="2027-12-31", rd="UPP"),  # >30 dagar gammal, ej klar
        _view(inst="Ny", pub="2026-12-01", end="2027-12-31", rd="UPP"),      # för färsk för delvis
    ]})
    now = pd.Timestamp("2026-12-12", tz="UTC")
    done = O.evaluate(st, now)
    assert done == {"slutgiltiga": 3, "delvis": 1, "utan_data": 0}
    df = O.views_df(st).set_index("institution")
    s = O.series_of(st, "ES=F")
    p0, p1 = float(s.loc["2025-01-02"]), float(s[s.index <= "2025-12-31"].iloc[-1])
    assert df.loc["Rätt", "traff"] == 1 and df.loc["Rätt", "forandring"] == pytest.approx(p1 / p0 - 1)
    assert df.loc["Rätt", "fel_pct"] == pytest.approx(p1 / 150 - 1)
    assert df.loc["Fel", "traff"] == 0 and df.loc["Fel", "status"] == "SLUTGILTIG"
    r = O.series_of(st, "DGS10")
    assert df.loc["Ränta", "traff"] == 1
    assert df.loc["Ränta", "fel_pct"] == pytest.approx(float(r[r.index <= "2025-12-31"].iloc[-1]) - 4.0)   # pe
    assert df.loc["Delvis", "status"] == "DELVIS" and df.loc["Ny", "status"] == "VÄNTAR"
    # slutgiltiga utvärderas inte om
    assert O.evaluate(st, now)["slutgiltiga"] == 0


def test_shrinkage_and_track_record(tmp_path):
    assert O.shrunk_weight(0, 0) == 0.5
    assert O.shrunk_weight(8, 10) == pytest.approx(10 / 14)
    assert O.shrunk_weight(1, 1) == pytest.approx(0.6)       # en träff ger inte 100 %
    st = _store(tmp_path)
    views = [_view(inst="A", pub=f"2025-0{m}-01", end=f"2025-0{m + 2}-28", rd="UPP") for m in range(1, 6)]
    views += [_view(inst="B", pub=f"2025-0{m}-01", end=f"2025-0{m + 2}-28", rd="NED") for m in range(1, 4)]
    O.import_views(st, {"dokument": "a.pdf", "sha256": SHA, "vyer": views})
    O.evaluate(st, pd.Timestamp("2026-12-12", tz="UTC"))
    tr = {r["institution"]: r for r in O.track_record(st)}
    assert tr["A"]["utvarderade"] == 5 and tr["A"]["traffar"] == 5 and tr["A"]["vikt"] == pytest.approx(7 / 9)
    assert tr["B"]["traffar"] == 0 and tr["B"]["vikt"] == pytest.approx(2 / 7)
    assert tr["A"]["klass"] == "aktieindex"


def _consensus_store(tmp_path):
    st = _store(tmp_path)
    hist = []          # A, B, C har bra track record på aktieindex (UPP rätt), D dåligt
    for inst in ("A", "B", "C"):
        hist += [_view(inst=inst, pub=f"2025-0{m}-01", end=f"2025-0{m + 2}-28", rd="UPP") for m in range(1, 5)]
    hist += [_view(inst="D", pub=f"2025-0{m}-01", end=f"2025-0{m + 2}-28", rd="NED") for m in range(1, 5)]
    O.import_views(st, {"dokument": "h.pdf", "sha256": "1" * 64, "vyer": hist})
    O.evaluate(st, pd.Timestamp("2026-12-12", tz="UTC"))
    active = [_view(inst="A", pub="2026-12-01", end="2027-12-31", typ="kursmal", varde=200, rd="NED"),
              _view(inst="B", pub="2026-12-01", end="2027-12-31", typ="kursmal", varde=190, t="^GSPC", rd="NED"),
              _view(inst="C", pub="2026-12-01", end="2027-12-31", rd="NED"),
              _view(inst="D", pub="2026-12-01", end="2027-12-31", typ="kursmal", varde=260, rd="UPP"),
              _view(inst="A", pub="2026-12-01", end="2026-12-31", rd="UPP")]       # månadsvy
    O.import_views(st, {"dokument": "n.pdf", "sha256": "2" * 64, "vyer": active})
    return st


def test_consensus_weights(tmp_path):
    st = _consensus_store(tmp_path)
    now = pd.Timestamp("2026-12-12", tz="UTC")
    w = O.weights(st)
    wa, wd = w[("A", "aktieindex")], w[("D", "aktieindex")]
    assert wa == pytest.approx(6 / 8) and wd == pytest.approx(2 / 8)
    c = O.consensus_for(st, "ES=F", "ar", now)
    assert c["n_institutioner"] == 4 and set(c["institutioner"]) == {"A", "B", "C", "D"}   # ^GSPC räknas som ES
    assert c["poang"] == pytest.approx((-3 * wa + wd) / (3 * wa + wd))
    assert c["riktning"] == "NED"
    assert c["kursmal"] == pytest.approx((200 * wa + 190 * wa + 260 * wd) / (2 * wa + wd))
    m = O.consensus_for(st, "ES=F", "manad", now)
    assert m["kalla_hink"] == "manad" and m["riktning"] == "UPP" and m["n_institutioner"] == 1
    k = O.consensus_for(st, "ES=F", "kvartal", now)          # inga kvartalsvyer → årsvyerna, markerat
    assert k["kalla_hink"] == "ar" and "årsvyer" in k["riktning_text"]
    assert O.consensus_for(st, "GC=F", "ar", now) is None


def test_opposing_strong_consensus_for_agent_01(tmp_path):
    st = _consensus_store(tmp_path)
    now = pd.Timestamp("2026-12-12", tz="UTC")
    # senaste vyn per institution: A (månad UPP och år NED samma dag → id avgör: månadsvyn UPP är senast)
    names = O.opposing_strong(st, "NQ=F", "KÖP", now)
    assert names == []                                       # NQ har inga vyer
    opp = O.opposing_strong(st, "ES=F", "KÖP", now)
    assert opp == [] or len(opp) >= 3
    O.import_views(st, {"dokument": "x.pdf", "sha256": "3" * 64,
                        "vyer": [_view(inst="A", pub="2026-12-05", end="2027-06-30", rd="NED")]})
    assert O.opposing_strong(st, "ES=F", "KÖP", now) == ["A", "B", "C"]
    assert O.opposing_strong(st, "ES=F", "SÄLJ", now) == []


def test_agent_01_adds_note_not_objection(tmp_path, monkeypatch):
    from agents.agent_01_riskmanager import NOTE, Agent01Riskmanager
    st = _consensus_store(tmp_path)
    O.import_views(st, {"dokument": "x.pdf", "sha256": "3" * 64,
                        "vyer": [_view(inst="A", pub="2026-12-05", end="2027-06-30", rd="NED")]})
    review = {"ticker": "ES=F", "slutligt_forslag": "KÖP", "beslut": "GODKÄND", "invandningar": []}
    Agent01Riskmanager._consensus_note(st, review, now=pd.Timestamp("2026-12-12", tz="UTC"))
    assert review["beslut"] == "GODKÄND" and review["slutligt_forslag"] == "KÖP"
    n = review["invandningar"]
    assert len(n) == 1 and n[0]["niva"] == NOTE and "3 källor" in n[0]["text"]
    assert not any(x in n[0]["text"] for x in ("A,", "B,", " C "))   # källorna visas aldrig


def test_report_blocks_and_api(tmp_path):
    st = _consensus_store(tmp_path)
    now = pd.Timestamp("2026-12-12", tz="UTC")
    O.evaluate(st, now)
    blocks = O.report_blocks(st, ["ES=F", "NQ=F"], now, {"ES=F": {"namn": "ES"}, "NQ=F": {"namn": "NQ"}})
    assert [b.get("rubrik") for b in blocks[1:]] == ["Konsensus per fokusinstrument", "Var vi står mot konsensus",
                                                      "Track record", "Senaste vyerna"]
    assert [r[0] for r in blocks[1]["rader"]] == ["ES"]
    api = O.api_payload(st, ["ES=F", "NQ=F"], now)
    json.dumps(api, allow_nan=False)
    assert api["konsensus"][0]["ticker"] == "ES=F" and api["vyer"] and api["track_record"]
