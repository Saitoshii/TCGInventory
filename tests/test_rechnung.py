"""Rechnungen: Pflichtangaben, festes Datum, Nachdruck, Berichtigung."""

import os
import sqlite3
import sys
import types
from datetime import date
from io import BytesIO

import pytest

sys.modules.setdefault("cv2", types.SimpleNamespace())
_pyz = types.ModuleType("pyzbar")
_pyz.pyzbar = types.SimpleNamespace(decode=lambda *a, **k: [])
sys.modules.setdefault("pyzbar", _pyz)
sys.modules.setdefault("pyzbar.pyzbar", _pyz.pyzbar)

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(__file__))))

import TCGInventory                                                  # noqa: E402
from TCGInventory import auth, lager_manager, order_service, rechnung, setup_db, web  # noqa: E402

FIRMA = "Kartenladen GmbH\nFrau Muster\nHauptstr. 5\n10115 Berlin"
BETRIEB = {"name": "Beispiel GbR", "steuernummer": "12/345/67890", "ust_id": "",
           "kleinunternehmer": "1"}


def _text(pdf_bytes):
    pypdf = pytest.importorskip("pypdf")
    seiten = pypdf.PdfReader(BytesIO(pdf_bytes)).pages
    return " ".join(" ".join(s.extract_text() for s in seiten).split())


@pytest.fixture
def umgebung(tmp_path):
    db = str(tmp_path / "rechnung.db")
    for modul in (TCGInventory, web, auth, setup_db, order_service, lager_manager):
        modul.DB_FILE = db
    setup_db.initialize_database()
    web.app.config["TESTING"] = True
    klient = web.app.test_client()
    with klient.session_transaction() as s:
        s["user"] = "tester"
    return db, klient


def _angaben(klient, **anders):
    return klient.post("/system/rechnungsangaben", data={**BETRIEB, **anders},
                       follow_redirects=True).get_data(as_text=True)


def _bestellung(db, *, nummer="1291026619", versand=1.0, gesamt=8.5, status="sold",
                quelle="cardmarket", positionen=None):
    positionen = positionen or [("Sol Ring", 3, 2.50, 0)]
    with sqlite3.connect(db) as conn:
        c = conn.execute(
            "INSERT INTO orders (buyer_name, email_message_id, date_received, "
            "email_date, status, order_number, address, address_confirmed, "
            "amount_versand, amount_gesamt, quelle) VALUES "
            "('KohlkopfKlaus', ?, '2026-08-10T08:00:00', '2026-08-09T10:00:00', ?, "
            "?, 'Max Mustermann\nMusterweg 1\n12345 Musterstadt', 1, ?, ?, ?)",
            (f"msg-{nummer}", status, nummer, versand, gesamt, quelle))
        for name, menge, preis, entfernt in positionen:
            conn.execute(
                "INSERT INTO order_items (order_id, card_name, quantity, set_name, "
                "condition, unit_price, entfernt) VALUES (?, ?, ?, 'Commander "
                "Masters', 'NM', ?, ?)", (c.lastrowid, name, menge, preis, entfernt))
        return c.lastrowid


def _stelle_aus(db, order_id, heute, **mehr):
    with sqlite3.connect(db) as conn:
        return rechnung.stelle_aus(conn, order_id, mehr.pop("empfaenger", FIRMA),
                                   mehr.pop("sprache", "de"), heute=heute, **mehr)


def _pdf(db, rechnung_id):
    with sqlite3.connect(db) as conn:
        return rechnung.pdf(conn, rechnung_id)[1]


# ---------------------------------------------------------------------------
# Inhalt
# ---------------------------------------------------------------------------
def test_rechnung_traegt_alle_pflichtangaben(umgebung):
    db, klient = umgebung
    _angaben(klient)
    neu = _stelle_aus(db, _bestellung(db), date(2026, 12, 29))
    text = _text(_pdf(db, neu["id"]))
    for angabe in ("Beispiel GbR", "Iltisweg 7 · 24983 Handewitt",
                   "Kartenladen GmbH", "Hauptstr. 5", "10115 Berlin",
                   "Steuernummer: 12/345/67890", "Rechnungsdatum: 29.12.2026",
                   "Rechnung RE-2026-0001", "Bestellung: 1291026619 vom 09.08.2026",
                   "3×", "Sol Ring", "7,50 €", "1,00 €", "8,50 €",
                   "§ 19 UStG", "bereits über Cardmarket bezahlt"):
        assert angabe in text, angabe
    assert "Bewertung" not in text
    assert "Musterweg" not in text


def test_ust_id_ersetzt_die_steuernummer(umgebung):
    db, klient = umgebung
    _angaben(klient, ust_id="de 123456789")
    neu = _stelle_aus(db, _bestellung(db), date(2026, 12, 29))
    text = _text(_pdf(db, neu["id"]))
    assert "USt-IdNr.: DE123456789" in text
    assert "12/345/67890" not in text


def test_englische_rechnung(umgebung):
    db, klient = umgebung
    _angaben(klient)
    neu = _stelle_aus(db, _bestellung(db), date(2026, 12, 29), sprache="en",
                      empfaenger="Shop Ltd\n1 Road\n1000 Town\nDenmark")
    text = _text(_pdf(db, neu["id"]))
    for angabe in ("Invoice RE-2026-0001", "Invoice date: 29 December 2026",
                   "VAT exempt under § 19 UStG", "DENMARK", "€8.50"):
        assert angabe in text, angabe


def test_erstattete_position_steht_nicht_auf_der_rechnung(umgebung):
    db, klient = umgebung
    _angaben(klient)
    oid = _bestellung(db, gesamt=12.5, positionen=[
        ("Sol Ring", 3, 2.50, 0), ("Black Lotus", 1, 4.00, 1)])
    neu = _stelle_aus(db, oid, date(2026, 12, 29))      # ohne Warnung
    text = _text(_pdf(db, neu["id"]))
    assert "Black Lotus" not in text and "8,50 €" in text


def test_grosse_bestellung_verliert_keine_position(umgebung):
    db, klient = umgebung
    _angaben(klient)
    viele = [(f"Karte{n:02d}", 1, 0.10, 0) for n in range(40)]
    neu = _stelle_aus(db, _bestellung(db, gesamt=5.0, positionen=viele),
                      date(2026, 12, 29))
    text = _text(_pdf(db, neu["id"]))
    assert all(f"Karte{n:02d}" in text for n in range(40))
    assert "Rechnung RE-2026-0001 — Fortsetzung" in text


def test_beileger_bleibt_ein_anschreiben(umgebung):
    db, klient = umgebung
    _angaben(klient)
    text = _text(klient.get(f"/orders/{_bestellung(db)}/shipping_note").data)
    assert "Bestellung 1291026619" in text and "Hallo KohlkopfKlaus" in text
    assert "Rechnung" not in text and "UStG" not in text


# ---------------------------------------------------------------------------
# Datum und Nachdruck
# ---------------------------------------------------------------------------
def test_nachdruck_ist_byte_fuer_byte_gleich(umgebung):
    """Auch wenn sich danach Bestellung und Angaben ändern."""
    db, klient = umgebung
    _angaben(klient)
    oid = _bestellung(db)
    neu = _stelle_aus(db, oid, date(2026, 3, 4))
    vorher = klient.get(f"/rechnungen/{neu['id']}/pdf").data
    assert "Rechnungsdatum: 04.03.2026" in _text(vorher)
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE orders SET address = 'Weg', amount_versand = 9")
        conn.execute("UPDATE order_items SET unit_price = 99")
    _angaben(klient, name="Ganz Anders GbR")
    assert klient.get(f"/rechnungen/{neu['id']}/pdf").data == vorher


def test_rechnung_ohne_festes_datum_gibt_es_nicht():
    from TCGInventory.shipping_note import render_shipping_note
    with pytest.raises(ValueError):
        render_shipping_note(["A", "B", "C"], "1", [], rechnung={"name": "X"})


def test_rechnung_ueberlebt_das_loeschen_der_bestellung(umgebung):
    db, klient = umgebung
    _angaben(klient)
    oid = _bestellung(db, status="open")
    neu = _stelle_aus(db, oid, date(2026, 12, 29))
    antwort = klient.post(f"/orders/{oid}/delete", follow_redirects=True)
    assert neu["nummer"] in antwort.get_data(as_text=True)
    assert klient.get(f"/rechnungen/{neu['id']}/pdf").data[:4] == b"%PDF"
    assert neu["nummer"] in klient.get("/rechnungen").get_data(as_text=True)


# ---------------------------------------------------------------------------
# Nummern, Doppelklick, Berichtigung
# ---------------------------------------------------------------------------
def test_nummern_laufen_je_jahr(umgebung):
    db, klient = umgebung
    _angaben(klient)
    nummern = [_stelle_aus(db, _bestellung(db, nummer=f"100{i}"), tag)["nummer"]
               for i, tag in enumerate((date(2026, 12, 30), date(2026, 12, 31),
                                        date(2027, 1, 2)))]
    assert nummern == ["RE-2026-0001", "RE-2026-0002", "RE-2027-0001"]


def test_doppelklick_stellt_nur_eine_rechnung_aus(umgebung):
    db, klient = umgebung
    _angaben(klient)
    oid = _bestellung(db)
    formular = {"empfaenger": FIRMA, "sprache": "de", "aktion": "ausstellen"}
    klient.post(f"/orders/{oid}/rechnung", data=formular)
    klient.post(f"/orders/{oid}/rechnung", data=formular)
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM rechnungen").fetchone()[0] == 1


def test_berichtigung_nennt_die_alte_und_laesst_sie_stehen(umgebung):
    db, klient = umgebung
    _angaben(klient)
    oid = _bestellung(db)
    alt = _stelle_aus(db, oid, date(2026, 12, 1))
    alt_pdf = _pdf(db, alt["id"])
    neu = _stelle_aus(db, oid, date(2026, 12, 29), ersetzt_id=alt["id"],
                      empfaenger="Neue Firma AG\nWeg 1\n20095 Hamburg")
    assert neu["nummer"] == "RE-2026-0002"
    text = _text(_pdf(db, neu["id"]))
    assert ("berichtigt und ersetzt die Rechnung RE-2026-0001 vom 01.12.2026"
            in text)
    assert _pdf(db, alt["id"]) == alt_pdf
    assert "berichtigt durch RE-2026-0002" in klient.get(
        "/rechnungen").get_data(as_text=True)
    # Dieselbe Berichtigung ein zweites Mal abgeschickt
    with pytest.raises(rechnung.RechnungFehler):
        _stelle_aus(db, oid, date(2026, 12, 29), ersetzt_id=alt["id"])


def test_entwurf_speichert_nichts(umgebung):
    db, klient = umgebung
    _angaben(klient)
    antwort = klient.post(f"/orders/{_bestellung(db)}/rechnung", data={
        "empfaenger": FIRMA, "sprache": "de", "aktion": "entwurf"})
    assert antwort.mimetype == "application/pdf"
    assert "ENTWURF" in _text(antwort.data)
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM rechnungen").fetchone()[0] == 0


# ---------------------------------------------------------------------------
# Was das Ausstellen verhindert
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("anders, meldung", [
    ({"name": ""}, "Namen der GbR"),
    ({"steuernummer": ""}, "Steuernummer oder die USt-IdNr"),
    ({"steuernummer": "123"}, "sieht nicht richtig aus"),
    ({"ust_id": "DK12345678"}, "sieht nicht richtig aus"),
])
def test_unvollstaendige_angaben_werden_abgelehnt(umgebung, anders, meldung):
    db, klient = umgebung
    assert meldung in _angaben(klient, **anders)
    with sqlite3.connect(db) as conn:
        assert rechnung.angaben(conn)["name"] == ""


def test_ohne_kleinunternehmer_keine_rechnung(umgebung):
    db, klient = umgebung
    _angaben(klient, kleinunternehmer="")
    with pytest.raises(rechnung.RechnungFehler, match="Kleinunternehmer"):
        _stelle_aus(db, _bestellung(db), date(2026, 12, 29))


@pytest.mark.parametrize("bestellung, meldung", [
    ({"versand": None}, "Versandkosten"),
    ({"positionen": [("Sol Ring", 1, None, 0)]}, "Ohne Preis"),
    ({"positionen": [("Sol Ring", 1, 1.0, 1)]}, "keine gelieferten"),
    ({"nummer": ""}, "Bestellnummer"),
])
def test_unklare_bestellung_wird_abgelehnt(umgebung, bestellung, meldung):
    db, klient = umgebung
    _angaben(klient)
    oid = _bestellung(db, **bestellung)
    with pytest.raises(rechnung.RechnungFehler, match=meldung):
        _stelle_aus(db, oid, date(2026, 12, 29))
    assert klient.get(f"/orders/{oid}/rechnung").status_code == 200


def test_abweichende_summe_muss_bestaetigt_werden(umgebung):
    db, klient = umgebung
    _angaben(klient)
    oid = _bestellung(db, gesamt=9.0)
    with pytest.raises(rechnung.RechnungFehler, match="9,00 €"):
        _stelle_aus(db, oid, date(2026, 12, 29))
    assert _stelle_aus(db, oid, date(2026, 12, 29), summe_bestaetigt=True)


def test_empfaenger_braucht_eine_anschrift(umgebung):
    db, klient = umgebung
    _angaben(klient)
    with pytest.raises(rechnung.RechnungFehler, match="Straße"):
        _stelle_aus(db, _bestellung(db), date(2026, 12, 29), empfaenger="Nur Name")


def test_fehlende_preise_nachtragen_ueberschreibt_nichts(umgebung):
    db, klient = umgebung
    _angaben(klient)
    oid = _bestellung(db, gesamt=None, positionen=[
        ("Alt", 2, None, 0), ("Neu", 1, 3.00, 0)])
    with sqlite3.connect(db) as conn:
        ids = dict(conn.execute("SELECT card_name, id FROM order_items"))
    assert f"preis_{ids['Alt']}" in klient.get(
        f"/orders/{oid}/rechnung").get_data(as_text=True)
    klient.post(f"/orders/{oid}/rechnung", data={
        "aktion": "preise", f"preis_{ids['Alt']}": "1,25",
        f"preis_{ids['Neu']}": "99"})
    with sqlite3.connect(db) as conn:
        assert dict(conn.execute(
            "SELECT card_name, unit_price FROM order_items")) == {
                "Alt": 1.25, "Neu": 3.0}
    assert "6,50 €" in _text(_pdf(db, _stelle_aus(
        db, oid, date(2026, 12, 29))["id"]))


# ---------------------------------------------------------------------------
# Seiten
# ---------------------------------------------------------------------------
def test_seiten_und_wege(umgebung):
    db, klient = umgebung
    oid = _bestellung(db)
    seite = klient.get(f"/orders/{oid}/rechnung").get_data(as_text=True)
    assert "Angaben eintragen" in seite and "ausstellen</button>" not in seite
    _angaben(klient)
    seite = klient.get(f"/orders/{oid}/rechnung").get_data(as_text=True)
    assert "Rechnung ausstellen</button>" in seite and "Musterweg 1" in seite
    assert f"/orders/{oid}/rechnung" in klient.get(
        "/orders/verkauft").get_data(as_text=True)
    offen = _bestellung(db, nummer="777", status="open")
    with sqlite3.connect(db) as conn:      # alte offene blendet die Liste aus
        conn.execute("UPDATE orders SET email_date = ? WHERE id = ?",
                     (date.today().isoformat(), offen))
    assert f"/orders/{offen}/rechnung" in klient.get("/orders").get_data(as_text=True)
    neu = _stelle_aus(db, oid, date(2026, 12, 29))
    assert neu["nummer"] in klient.get(
        "/rechnungen?q=Kartenladen").get_data(as_text=True)
    assert neu["nummer"] not in klient.get(
        "/rechnungen?q=gibtsnicht").get_data(as_text=True)


def test_nach_dem_aendern_wird_auf_die_berichtigung_hingewiesen(umgebung):
    db, klient = umgebung
    _angaben(klient)
    oid = _bestellung(db)
    _stelle_aus(db, oid, date(2026, 12, 29))
    assert "seit der Rechnung geändert" not in klient.get(
        f"/orders/{oid}/rechnung").get_data(as_text=True)
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE order_items SET quantity = 2")
    assert "seit der Rechnung geändert" in klient.get(
        f"/orders/{oid}/rechnung").get_data(as_text=True)


def test_ohne_anmeldung_kein_zugriff(umgebung):
    db, klient = umgebung
    _angaben(klient)
    neu = _stelle_aus(db, _bestellung(db), date(2026, 12, 29))
    fremd = web.app.test_client()
    for pfad in ("/rechnungen", f"/rechnungen/{neu['id']}/pdf",
                 "/system/rechnungsangaben"):
        assert fremd.get(pfad).status_code == 302
