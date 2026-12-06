"""Karten ohne Platz: nachträglich Plätze vergeben.

Der Fall aus dem Betrieb: beim Import war der Ordner zu klein, die letzten
Karten kamen ohne Platz in den Bestand. Danach Seiten hinzuzufügen legte nur
freie Plätze an — die Karten blieben ohne Platz.
"""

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
from TCGInventory import (auth, lager_manager, order_service,     # noqa: E402
                          setup_db, web)


@pytest.fixture()
def lager(tmp_path, monkeypatch):
    pfad = str(tmp_path / "lager.db")
    for modul in (TCGInventory, web, auth, setup_db, order_service, lager_manager):
        monkeypatch.setattr(modul, "DB_FILE", pfad)
    setup_db.initialize_database()
    web.UPLOAD_QUEUE.clear()
    ordner = lager_manager.add_folder("Star Trek", 1)          # 9 Plätze
    lager_manager.create_binder(ordner, 1)
    yield pfad, ordner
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


def _importiere(ordner, anzahl=12):
    for i in range(1, anzahl + 1):
        web.UPLOAD_QUEUE.append(web._mit_kennung({
            "name": f"Karte {i:02d}", "set_code": "trk", "collector_number": str(i),
            "language": "en", "condition": "NM", "quantity": 1, "price": 0.2,
            "folder_id": str(ordner), "foil": False, "item_type": "card",
            "image_url": "", "storage_code": "", "location_hint": ""}))
    antwort = _klient().post("/cards/upload_queue/add_all")
    return antwort.headers["Location"].rsplit("/einsortieren/", 1)[1]


def _plaetze(pfad):
    return dict(_q(pfad, "SELECT name, COALESCE(storage_code, '') FROM cards"))


# ---------------------------------------------------------------------------
# Der Fall aus dem Betrieb
# ---------------------------------------------------------------------------
def test_ordner_zu_klein_drei_karten_ohne_platz(lager):
    pfad, ordner = lager
    liste = _importiere(ordner)
    plaetze = _plaetze(pfad)
    assert [plaetze[f"Karte {i:02d}"] for i in (9, 10, 11, 12)] == ["O01-S01-P9", "", "", ""]

    html = _klient().get(f"/einsortieren/{liste}").get_data(as_text=True)
    assert "3 Karten haben keinen Platz bekommen" in html
    assert "Ordner „Star Trek“: 3 ohne Platz, 0 Fächer frei." in html
    assert "1 Seite hinzufügen und Plätze vergeben" in html


def test_seiten_hinzufuegen_vergibt_die_neuen_plaetze(lager):
    """Genau das, was im Betrieb erwartet wurde: Seiten dazu, und die Karten
    ohne Platz bekommen die neuen."""
    pfad, ordner = lager
    liste = _importiere(ordner)
    antwort = _klient().post(f"/folders/edit/{ordner}",
                             data={"name": "Star Trek", "pages": "2", "id": str(ordner)})
    assert antwort.headers["Location"].endswith(f"/einsortieren/{liste}")
    plaetze = _plaetze(pfad)
    assert [plaetze[f"Karte {i:02d}"] for i in (10, 11, 12)] == [
        "O01-S02-P1", "O01-S02-P2", "O01-S02-P3"]
    # Die Import-Liste zeigt jetzt, wohin sie gehören — keine zweite Liste.
    html = _klient().get(f"/einsortieren/{liste}").get_data(as_text=True)
    assert "Seite 2 · Platz 3" in html and "keinen Platz bekommen" not in html
    assert _q(pfad, "SELECT COUNT(*) FROM einsortier_listen") == [(1,)]
    belegt = {z[0] for z in _q(pfad, "SELECT code FROM storage_slots WHERE is_occupied = 1")}
    assert {"O01-S02-P1", "O01-S02-P2", "O01-S02-P3"} <= belegt


def test_seiten_schon_hinzugefuegt_knopf_vergibt_die_plaetze(lager):
    """Der Stand im Betrieb jetzt: Seiten sind schon da, die Karten noch ohne
    Platz — und vor dem Import gab es noch keine Einsortier-Liste."""
    pfad, ordner = lager
    for i in range(1, 13):
        lager_manager.add_card(f"Karte {i:02d}", "trk", "en", "NM", 0.2, 1,
                               folder_id=ordner, collector_number=str(i))
    with sqlite3.connect(pfad) as conn:
        conn.execute("UPDATE folders SET pages = 3 WHERE id = ?", (ordner,))
        conn.commit()
    lager_manager.create_binder(ordner, 3)                  # nur Plätze, keine Vergabe

    html = _klient().get("/folders").get_data(as_text=True)
    assert "⚠️ 3 ohne Platz" in html
    assert f'action="/folders/{ordner}/plaetze-vergeben"' in html

    antwort = _klient().post(f"/folders/{ordner}/plaetze-vergeben")
    liste = antwort.headers["Location"].rsplit("/einsortieren/", 1)[1]
    plaetze = _plaetze(pfad)
    assert [plaetze[f"Karte {i:02d}"] for i in (10, 11, 12)] == [
        "O01-S02-P1", "O01-S02-P2", "O01-S02-P3"]
    html = _klient().get(f"/einsortieren/{liste}").get_data(as_text=True)
    assert "Plätze vergeben: Ordner „Star Trek“" in html
    assert re.findall(r"<strong>(Karte \d+)</strong>", html) == [
        "Karte 10", "Karte 11", "Karte 12"]
    assert _q(pfad, "SELECT COUNT(*) FROM audit_log WHERE field_name = 'storage_code'") == [(3,)]
    assert "ohne Platz" not in _klient().get("/folders").get_data(as_text=True)


def test_reicht_der_platz_nicht_wird_gesagt_was_fehlt(lager):
    pfad, ordner = lager
    _importiere(ordner, anzahl=30)                            # 21 ohne Platz
    html = _klient().post(f"/folders/edit/{ordner}",
                          data={"name": "Star Trek", "pages": "2", "id": str(ordner)},
                          follow_redirects=True).get_data(as_text=True)
    assert "9 Karten ohne Platz haben jetzt einen Platz bekommen" in html
    assert "12 haben noch keinen – dafür fehlen 2 Seite(n)" in html


def test_ohne_freien_platz_passiert_nichts(lager):
    pfad, ordner = lager
    _importiere(ordner)
    html = _klient().post(f"/folders/{ordner}/plaetze-vergeben",
                          follow_redirects=True).get_data(as_text=True)
    assert "kein Fach mehr frei. Es fehlen 1 Seite(n)" in html
    assert sum(1 for p in _plaetze(pfad).values() if not p) == 3


def test_seiten_aus_der_einsortier_liste_hinzufuegen(lager):
    pfad, ordner = lager
    liste = _importiere(ordner)
    antwort = _klient().post(f"/folders/{ordner}/seiten-ergaenzen", data={"seiten": "1"})
    assert antwort.headers["Location"].endswith(f"/einsortieren/{liste}")
    assert _q(pfad, "SELECT pages FROM folders") == [(2,)]
    assert all(_plaetze(pfad).values())


def test_produkte_bleiben_ohne_platz(lager):
    pfad, ordner = lager
    lager_manager.add_card("Display", "", "en", "", 100.0, 1, item_type="display",
                           folder_id=ordner, location_hint="Regal A")
    _klient().post(f"/folders/{ordner}/plaetze-vergeben")
    assert _q(pfad, "SELECT COALESCE(storage_code, ''), location_hint FROM cards") == [
        ("", "Regal A")]


# ---------------------------------------------------------------------------
# Vorher: aus der Warteschlange gleich die fehlenden Seiten hinzufügen
# ---------------------------------------------------------------------------
def test_warteschlange_bietet_die_fehlenden_seiten_an(lager):
    pfad, ordner = lager
    for i in range(1, 13):
        web.UPLOAD_QUEUE.append(web._mit_kennung({
            "name": f"Karte {i:02d}", "set_code": "trk", "collector_number": str(i),
            "language": "en", "quantity": 1, "folder_id": str(ordner), "foil": False,
            "item_type": "card"}))
    klient = _klient()
    html = klient.get("/cards/upload_queue").get_data(as_text=True)
    assert "3 Einträge bekämen keinen Lagerplatz" in html
    assert "1 Seite hinzufügen</button>" in html

    antwort = klient.post(f"/folders/{ordner}/seiten-ergaenzen",
                          data={"seiten": "1", "zurueck": "warteschlange"})
    assert antwort.headers["Location"].endswith("/cards/upload_queue")
    assert "bekäme" not in klient.get("/cards/upload_queue").get_data(as_text=True)

    klient.post("/cards/upload_queue/add_all")
    assert all(_plaetze(pfad).values())


def test_seiten_ergaenzen_nur_mit_sinnvoller_zahl(lager):
    pfad, ordner = lager
    for wert in ("0", "-3", "abc", "500"):
        _klient().post(f"/folders/{ordner}/seiten-ergaenzen", data={"seiten": wert})
    assert _q(pfad, "SELECT pages FROM folders") == [(1,)]
