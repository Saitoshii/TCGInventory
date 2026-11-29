"""Einsortieren: nach dem Hochladen steht da, wohin jede Karte gehört."""

import os
import re
import sqlite3
import sys
import types

import pytest

sys.modules.setdefault("cv2", types.SimpleNamespace())
_pyz = types.ModuleType("pyzbar")
_pyz.pyzbar = types.SimpleNamespace(decode=lambda *a, **k: [])
sys.modules.setdefault("pyzbar", _pyz)
sys.modules.setdefault("pyzbar.pyzbar", _pyz.pyzbar)

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(__file__))))

import TCGInventory                                               # noqa: E402
from TCGInventory import (auth, einsortieren, lager_manager,      # noqa: E402
                          order_service, setup_db, web)


@pytest.fixture()
def lager(tmp_path, monkeypatch):
    pfad = str(tmp_path / "lager.db")
    for modul in (TCGInventory, web, auth, setup_db, order_service, lager_manager):
        monkeypatch.setattr(modul, "DB_FILE", pfad)
    setup_db.initialize_database()
    fid = lager_manager.add_folder("Star Trek", 2)
    lager_manager.create_binder(fid, 2)
    web.UPLOAD_QUEUE.clear()
    yield pfad, fid
    web.UPLOAD_QUEUE.clear()


def _klient():
    web.app.config["TESTING"] = True
    klient = web.app.test_client()
    with klient.session_transaction() as s:
        s["user"] = "melvin"
    return klient


def _q(pfad, sql, *werte):
    with sqlite3.connect(pfad) as conn:
        return conn.execute(sql, werte).fetchall()


def _warteschlange(ordner, *karten):
    """karten: (Name, Nummer, Menge, foil)."""
    for name, nummer, menge, foil in karten:
        web.UPLOAD_QUEUE.append(web._mit_kennung({
            "name": name, "set_code": "trk", "collector_number": nummer,
            "language": "en", "condition": "NM", "quantity": menge, "price": 0.2,
            "folder_id": str(ordner), "foil": foil, "item_type": "card",
            "image_url": f"https://bild/{nummer}.jpg", "storage_code": "",
            "location_hint": ""}))


def _liste_von(antwort):
    return antwort.headers["Location"].rsplit("/einsortieren/", 1)[1]


# ---------------------------------------------------------------------------
# Nach „Alle übernehmen"
# ---------------------------------------------------------------------------
def test_alle_uebernehmen_fuehrt_zur_einsortier_liste(lager):
    pfad, ordner = lager
    _warteschlange(ordner, ("Spock", "137", 2, False), ("Kirk", "1", 1, False),
                   ("Data", "55", 3, True))
    antwort = _klient().post("/cards/upload_queue/add_all")
    assert "/einsortieren/" in antwort.headers["Location"]

    html = _klient().get(antwort.headers["Location"]).get_data(as_text=True)
    # In der Reihenfolge der Datei, mit dem Ziel je Karte.
    namen = re.findall(r"<strong>(Spock|Kirk|Data)</strong>", html)
    assert namen == ["Spock", "Kirk", "Data"]
    for platz in (1, 2, 3):
        assert f"Seite 1 · Platz {platz}" in html
    assert "O01-S01-P3" in html and "Ordner Star Trek" in html
    assert "<strong>3</strong> Einträge · <strong>6</strong> Karten" in html
    assert "3 in neue Fächer" in html
    assert "Import vom" in html


def test_was_schon_liegt_kommt_dazu(lager):
    pfad, ordner = lager
    lager_manager.add_or_increment_card("Spock", "trk", "en", "NM", 0.2, 1, None, "",
                                        ordner, "137", "", "", False)
    _warteschlange(ordner, ("Spock", "137", 2, False), ("Kirk", "1", 1, False))
    liste = _liste_von(_klient().post("/cards/upload_queue/add_all"))
    html = _klient().get(f"/einsortieren/{liste}").get_data(as_text=True)
    assert "dazu, jetzt 3" in html
    assert "1 zu vorhandenen" in html and "1 in neue Fächer" in html
    # Spock bleibt auf seinem Platz, Kirk bekommt den nächsten freien.
    assert "Seite 1 · Platz 1" in html and "Seite 1 · Platz 2" in html


def test_ohne_freien_platz_wird_gewarnt(lager):
    pfad, ordner = lager
    with sqlite3.connect(pfad) as conn:
        conn.execute("UPDATE storage_slots SET is_occupied = 1")
        conn.commit()
    _warteschlange(ordner, ("Spock", "137", 1, False))
    liste = _liste_von(_klient().post("/cards/upload_queue/add_all"))
    html = _klient().get(f"/einsortieren/{liste}").get_data(as_text=True)
    assert "1 Karte hat keinen Platz bekommen" in html
    assert "kein Platz" in html and "Platz eintragen" in html


def test_nach_ordner_und_seite_sortiert(lager):
    pfad, ordner = lager
    _warteschlange(ordner, *[(f"Karte {i}", str(i), 1, False) for i in range(1, 12)])
    liste = _liste_von(_klient().post("/cards/upload_queue/add_all"))
    html = _klient().get(f"/einsortieren/{liste}?sort=ordner").get_data(as_text=True)
    erste = html.index("📁 <strong>Star Trek</strong> · Seite 1")
    zweite = html.index("📁 <strong>Star Trek</strong> · Seite 2")
    assert erste < zweite
    # Zehnte und elfte Karte stehen unter Seite 2, die übrigen unter Seite 1.
    assert html.index("<strong>Karte 9</strong>") < zweite < html.index("<strong>Karte 10</strong>")
    assert f'href="/ordner/{ordner}?seite=2&amp;neu={liste}"' in html


# ---------------------------------------------------------------------------
# Abhaken
# ---------------------------------------------------------------------------
def test_abhaken_und_alles_einsortiert(lager):
    pfad, ordner = lager
    _warteschlange(ordner, ("Spock", "137", 1, False), ("Kirk", "1", 1, False))
    liste = _liste_von(_klient().post("/cards/upload_queue/add_all"))
    klient = _klient()
    assert "📦 Einsortieren <span class=\"badge bg-primary\">2</span>" in \
        klient.get("/cards").get_data(as_text=True)

    eintrag = _q(pfad, "SELECT id FROM einsortieren ORDER BY reihenfolge")[0][0]
    antwort = klient.post(f"/einsortieren/eintrag/{eintrag}", data={"erledigt": "1"})
    assert antwort.headers["Location"].endswith(f"/einsortieren/{liste}#eintrag-{eintrag}")
    html = klient.get(f"/einsortieren/{liste}").get_data(as_text=True)
    assert "einsortier-zeile--erledigt" in html and "✓ 1 einsortiert" in html

    klient.post(f"/einsortieren/eintrag/{eintrag}", data={"erledigt": "0"})
    assert _q(pfad, "SELECT erledigt_am FROM einsortieren WHERE id = ?", eintrag) == [(None,)]

    klient.post(f"/einsortieren/{liste}/alle")
    assert _q(pfad, "SELECT COUNT(*) FROM einsortieren WHERE erledigt_am IS NULL") == [(0,)]
    uebersicht = klient.get("/einsortieren").get_data(as_text=True)
    assert "alles einsortiert ✓" in uebersicht
    assert "📦 Einsortieren <span" not in klient.get("/cards").get_data(as_text=True)


def test_unbekannte_liste(lager):
    html = _klient().get("/einsortieren/gibt-es-nicht",
                         follow_redirects=True).get_data(as_text=True)
    assert "Diese Einsortier-Liste gibt es nicht" in html


# ---------------------------------------------------------------------------
# Einzeln
# ---------------------------------------------------------------------------
def _formular(klient):
    html = klient.get("/cards/add").get_data(as_text=True)
    return re.search(r'name="formular_id" value="([0-9a-f]+)"', html).group(1)


def test_einzeln_hinzugefuegt_sagt_wohin(lager):
    pfad, ordner = lager
    klient = _klient()
    daten = {"name": "Spock", "set_code": "trk", "collector_number": "137",
             "language": "en", "condition": "NM", "price": "1", "quantity": "1",
             "folder_id": str(ordner), "item_type": "card"}
    html = klient.post("/cards/add", data=dict(daten, formular_id=_formular(klient)),
                       follow_redirects=True).get_data(as_text=True)
    assert "Einsortieren: Ordner „Star Trek“, Seite 1, Platz 1 (O01-S01-P1)" in html

    html = klient.post("/cards/add", data=dict(daten, formular_id=_formular(klient)),
                       follow_redirects=True).get_data(as_text=True)
    assert "Zu den vorhandenen Exemplaren: Ordner „Star Trek“, Seite 1, Platz 1" in html
    assert "jetzt 2 Stück" in html

    # Beide stehen in derselben Tagesliste.
    listen = _q(pfad, "SELECT id, titel, art FROM einsortier_listen")
    assert len(listen) == 1 and listen[0][2] == "einzeln"
    assert listen[0][1].startswith("Einzeln hinzugefügt am")
    assert _q(pfad, "SELECT neu FROM einsortieren ORDER BY reihenfolge") == [(1,), (0,)]


def test_produkt_zeigt_den_standort(lager):
    klient = _klient()
    html = klient.post("/cards/add", data={
        "name": "Hobbit Display", "item_type": "display", "language": "en",
        "price": "100", "quantity": "1", "location_hint": "Regal A",
        "formular_id": _formular(klient)}, follow_redirects=True).get_data(as_text=True)
    assert "Einsortieren: Standort: Regal A." in html


def test_einzeln_aus_der_warteschlange(lager):
    pfad, ordner = lager
    _warteschlange(ordner, ("Spock", "137", 1, False))
    uid = web.UPLOAD_QUEUE[0]["uid"]
    html = _klient().post("/cards/upload_queue/add/0", data={"uid": uid},
                          follow_redirects=True).get_data(as_text=True)
    assert "„Spock“ übernommen. Einsortieren: Ordner „Star Trek“, Seite 1, Platz 1" in html
    assert _q(pfad, "SELECT art FROM einsortier_listen") == [("einzeln",)]


# ---------------------------------------------------------------------------
# Im Ordner markiert
# ---------------------------------------------------------------------------
def test_ordner_ansicht_markiert_die_neuen(lager):
    pfad, ordner = lager
    lager_manager.add_card("Alt", "trk", "en", "NM", 1.0, 1, folder_id=ordner,
                           collector_number="9")
    _warteschlange(ordner, ("Spock", "137", 2, False))
    liste = _liste_von(_klient().post("/cards/upload_queue/add_all"))
    html = _klient().get(f"/ordner/{ordner}?neu={liste}").get_data(as_text=True)
    assert "NEU +2" in html and html.count("binder-fach--neu") == 1
    assert "(Seite 1)" in html
    assert "Einsortieren:</strong> Import vom" in html
    assert "hat-neue" in html
    # Blättern behält die Markierung.
    assert f"neu={liste}" in html.split('id="seiten-leiste"')[1]
    # Abgehakt: keine Markierung mehr.
    _klient().post(f"/einsortieren/{liste}/alle")
    html = _klient().get(f"/ordner/{ordner}?neu={liste}").get_data(as_text=True)
    assert "NEU +" not in html and "in diesem Ordner ist nichts mehr offen" in html


def test_menue_legt_keine_datenbank_an(tmp_path, monkeypatch):
    pfad = str(tmp_path / "gibt-es-nicht.db")
    monkeypatch.setattr(web, "DB_FILE", pfad)
    with web.app.test_request_context():
        assert web._einsortieren_offen() == 0
    assert not os.path.exists(pfad)


def test_seiten_text():
    assert einsortieren.seiten_text({1, 2, 3, 7, 9, 10}) == "1–3, 7, 9–10"
    assert einsortieren.seiten_text([5]) == "5"
    assert einsortieren.seiten_text([]) == ""


def test_ziel_text():
    assert einsortieren.ziel_text("O07-S03-P4", None, "Star Trek") == \
        "Ordner „Star Trek“, Seite 3, Platz 4 (O07-S03-P4)"
    assert einsortieren.ziel_text("O07-S03-P4") == "Ordner Nr. 7, Seite 3, Platz 4 (O07-S03-P4)"
    assert einsortieren.ziel_text("", "Regal A") == "Standort: Regal A"
    assert einsortieren.ziel_text(None) == ""
