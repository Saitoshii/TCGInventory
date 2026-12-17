"""KI-Schnittstelle (``/api/ki``): Zugang, Datenschutz, Grenzen, REST und MCP.

Geprüft wird, was eine lokale KI darf und was nie herausgeht: ohne
eingeschalteten Zugang und gültigen Schlüssel nichts, keine Adressen, keine
Geheimnisse, keine Käufernamen ohne ausdrückliche Einstellung — und dass
REST und MCP dieselben Werkzeuge mit denselben Ergebnissen liefern.
"""

import json
import os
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

import TCGInventory                                   # noqa: E402
from TCGInventory import (api_v1, auth, ki_api, ki_kern, ki_werkzeuge,  # noqa: E402
                          setup_db, web)

ADRESSE = "Geheime Strasse 7"
KAEUFER = "Sharqy"


@pytest.fixture()
def db(tmp_path):
    pfad = str(tmp_path / "ki.db")
    for modul in (TCGInventory, setup_db, web, auth, api_v1):
        modul.DB_FILE = pfad
    setup_db.initialize_database()
    with sqlite3.connect(pfad) as c:
        c.execute("INSERT INTO users (username, password_hash) VALUES ('melvin', 'pbkdf2$GEHEIMHASH')")
        c.execute("INSERT INTO folders (id, name, pages) VALUES (3, 'Binder', 5)")
        c.execute("INSERT INTO folders (id, name, pages) VALUES (4, 'Binder Commander', 5)")
        c.execute(
            "INSERT INTO cards (id, name, set_code, collector_number, language, "
            "condition, price, market_price, quantity, storage_code, folder_id, foil, "
            "item_type, status) VALUES (1, 'Sol Ring', 'cmm', '1', 'en', 'NM', 1.5, "
            "2.25, 3, 'O03-S01-P02', 3, 0, 'card', 'verfügbar')")
        c.execute(
            "INSERT INTO cards (id, name, set_code, collector_number, language, "
            "condition, quantity, storage_code, folder_id, foil, item_type, status) "
            "VALUES (2, 'Sol Ring', 'cmm', '1', 'de', 'EX', 1, 'O03-S01-P03', 3, 1, "
            "'card', 'verfügbar')")
        c.execute(
            "INSERT INTO cards (id, name, set_code, quantity, location_hint, "
            "item_type, status) VALUES (3, 'Bloomburrow Play Booster Display', "
            "'blb', 1, 'Regal oben', 'display', 'verfügbar')")
        # Offene Bestellung mit Adresse und Käufer — beides darf nicht hinaus.
        c.execute(
            "INSERT INTO orders (id, buyer_name, email_message_id, date_received, "
            "email_date, status, order_number, address, address_raw, amount_gesamt, "
            "amount_gesamtwert, amount_versand, amount_gebuehren, amount_auszahlung) "
            f"VALUES (1, '{KAEUFER}', 'm1', '2026-12-01', '2026-12-01', 'open', '1111', "
            f"'{ADRESSE}', '{ADRESSE}', 4.10, 2.55, 1.55, 0.13, 3.97)")
        c.execute("INSERT INTO order_items (order_id, card_name, quantity, unit_price, "
                  "set_code, language, condition, foil, card_id, match_status) VALUES "
                  "(1, 'Sol Ring', 1, 2.55, 'cmm', 'en', 'NM', 0, 1, 'matched')")
        # Zwei verkaufte Bestellungen: Summen müssen centgenau stimmen.
        for nr, (gesamt, ware, versand, gebuehr, aus) in enumerate(
                [(0.10, 0.05, 0.05, 0.01, 0.09), (0.20, 0.15, 0.05, 0.02, 0.18)], start=2):
            c.execute(
                "INSERT INTO orders (id, buyer_name, email_message_id, date_received, "
                "email_date, date_completed, status, order_number, address, "
                "amount_gesamt, amount_gesamtwert, amount_versand, amount_gebuehren, "
                "amount_auszahlung) VALUES (?, ?, ?, '2026-11-03', '2026-11-03', "
                "'2026-11-04', 'sold', ?, ?, ?, ?, ?, ?, ?)",
                (nr, KAEUFER, f"m{nr}", f"22{nr}", ADRESSE, gesamt, ware, versand,
                 gebuehr, aus))
            c.execute("INSERT INTO order_items (order_id, card_name, quantity, "
                      "unit_price) VALUES (?, 'Lightning Bolt', 1, 0.05)", (nr,))
        c.commit()
    return pfad


@pytest.fixture()
def client(db):
    web.app.config["TESTING"] = True
    return web.app.test_client()


@pytest.fixture()
def schluessel(db):
    with sqlite3.connect(db) as conn:
        ki_kern.setze_einstellung(conn, "aktiv", "1")
        _, klartext = ki_kern.erzeuge_schluessel(conn, "Test")
    return klartext


def _kopf(schluessel):
    return {"Authorization": f"Bearer {schluessel}"}


def _rufe(client, schluessel, werkzeug, **argumente):
    return client.post(f"/api/ki/werkzeuge/{werkzeug}", json=argumente,
                       headers=_kopf(schluessel))


def _mcp(client, schluessel, methode, params=None, id_=1, kopf=None):
    nachricht = {"jsonrpc": "2.0", "method": methode, "params": params or {}}
    if id_ is not None:
        nachricht["id"] = id_
    k = _kopf(schluessel)
    k.update(kopf or {})
    return client.post("/api/ki/mcp", data=json.dumps(nachricht), headers=k,
                       content_type="application/json")


# =========================================================================
# Zugang
# =========================================================================

def test_standardmaessig_aus(client, db):
    with sqlite3.connect(db) as conn:
        _, klartext = ki_kern.erzeuge_schluessel(conn, "Test")
    assert _rufe(client, klartext, "bestandsuebersicht").status_code == 503
    assert _mcp(client, klartext, "tools/list").status_code == 503
    assert client.get("/api/ki/openapi.json").status_code == 503
    assert client.get("/api/ki/status").get_json()["aktiv"] is False


def test_ohne_falscher_und_richtiger_schluessel(client, schluessel):
    assert client.post("/api/ki/werkzeuge/bestandsuebersicht").status_code == 401
    falsch = schluessel[:-4] + "abcd"
    assert _rufe(client, falsch, "bestandsuebersicht").status_code == 401
    assert _rufe(client, "kiz_00000000_x", "bestandsuebersicht").status_code == 401
    assert _rufe(client, schluessel, "bestandsuebersicht").status_code == 200


def test_widerrufener_schluessel_wird_abgelehnt(client, db, schluessel):
    assert _rufe(client, schluessel, "bestandsuebersicht").status_code == 200
    with sqlite3.connect(db) as conn:
        sid = conn.execute("SELECT id FROM ki_schluessel").fetchone()[0]
        assert ki_kern.widerrufe(conn, sid)
    assert _rufe(client, schluessel, "bestandsuebersicht").status_code == 401
    assert _mcp(client, schluessel, "tools/list").status_code == 401


def test_schluessel_wird_nur_als_pruefsumme_gespeichert(db, schluessel):
    with sqlite3.connect(db) as conn:
        inhalt = "\n".join(str(z) for z in conn.execute("SELECT * FROM ki_schluessel"))
    assert schluessel not in inhalt
    assert schluessel.split("_")[-1] not in inhalt


def test_buchhaltungs_token_und_ki_schluessel_sind_getrennt(client, schluessel, monkeypatch):
    monkeypatch.setenv("TCG_API_TOKEN", "buchhaltung-token-123")
    assert _rufe(client, "buchhaltung-token-123", "bestandsuebersicht").status_code == 401
    assert client.get("/api/v1/orders", headers=_kopf(schluessel)).status_code == 401


def test_schreibrecht_ist_noch_nicht_vergebbar(db):
    with sqlite3.connect(db) as conn:
        with pytest.raises(ValueError):
            ki_kern.erzeuge_schluessel(conn, "x", ("lesen", "schreiben"))


# =========================================================================
# Datenschutz und Geheimnisse
# =========================================================================

def _alle_antworten(client, schluessel):
    texte = []
    for w in ki_werkzeuge.register.alle():
        argumente = {"id": 1} if w.name in ("artikel_anzeigen", "bestellung_anzeigen") else {}
        if w.name == "ordnerseite_anzeigen":
            argumente = {"ordner": "3"}
        if w.name == "verkaeufe_im_zeitraum":
            argumente = {"von": "2026-01-01", "bis": "2026-12-31"}
        antwort = _rufe(client, schluessel, w.name, **argumente)
        assert antwort.status_code == 200, (w.name, antwort.get_json())
        texte.append(antwort.get_data(as_text=True))
    return "\n".join(texte)


def test_keine_adresse_kein_kaeufer_keine_geheimnisse(client, db, schluessel):
    text = _alle_antworten(client, schluessel)
    assert ADRESSE not in text
    assert KAEUFER not in text
    assert "GEHEIMHASH" not in text
    assert schluessel not in text
    with sqlite3.connect(db) as conn:
        for (hashwert,) in conn.execute("SELECT hash FROM ki_schluessel"):
            assert hashwert not in text


def test_kaeufernamen_nur_mit_einstellung(client, db, schluessel):
    with sqlite3.connect(db) as conn:
        ki_kern.setze_einstellung(conn, "kaeufernamen", "1")
    daten = _rufe(client, schluessel, "bestellung_anzeigen", id=1).get_json()
    assert daten["kaeufer"] == KAEUFER
    # Die Adresse bleibt verborgen — auch mit der Einstellung.
    assert ADRESSE not in _alle_antworten(client, schluessel)


# =========================================================================
# Grenzen und Argumente
# =========================================================================

def test_limit_ist_begrenzt(client, db, schluessel):
    with sqlite3.connect(db) as conn:
        conn.executemany("INSERT INTO cards (name, set_code, quantity, status) "
                         "VALUES (?, 'tst', 1, 'verfügbar')",
                         [(f"Karte {i:03d}",) for i in range(70)])
    zu_viel = _rufe(client, schluessel, "bestand_suchen", text="Karte", limit=51)
    assert zu_viel.status_code == 400
    assert "höchstens 50" in zu_viel.get_json()["fehler"]
    daten = _rufe(client, schluessel, "bestand_suchen", text="Karte", limit=50).get_json()
    assert daten["gesamt"] == 70 and len(daten["eintraege"]) == 50
    assert daten["weitere_seiten"] is True
    seite2 = _rufe(client, schluessel, "bestand_suchen", text="Karte", limit=50,
                   seite=2).get_json()
    assert len(seite2["eintraege"]) == 20 and seite2["weitere_seiten"] is False


def test_unbekannte_argumente_werden_gemeldet(client, schluessel):
    antwort = _rufe(client, schluessel, "bestand_suchen", farbe="rot")
    assert antwort.status_code == 400
    assert "farbe" in antwort.get_json()["fehler"]


def test_zu_grosse_antwort_wird_abgelehnt_statt_abgeschnitten(client, schluessel, monkeypatch):
    monkeypatch.setattr(ki_kern, "ANTWORT_GRENZE_ZEICHEN", 50)
    antwort = _rufe(client, schluessel, "bestandsuebersicht")
    assert antwort.status_code == 400
    assert "zu lang" in antwort.get_json()["fehler"]


def test_unbekanntes_werkzeug(client, schluessel):
    assert _rufe(client, schluessel, "karte_loeschen").status_code == 404


# =========================================================================
# Lesefunktionen gegen die Testdatenbank
# =========================================================================

def test_bestand_suchen_liefert_menge_platz_und_preis(client, schluessel):
    daten = _rufe(client, schluessel, "bestand_suchen", text="sol ring",
                  sprache="en").get_json()
    assert daten["gesamt"] == 1
    karte = daten["eintraege"][0]
    assert karte["menge"] == 3
    assert karte["platz"] == "Ordner „Binder“, Seite 1, Platz 2"
    assert karte["einkaufspreis"] == "1,50 €"
    assert karte["marktpreis_beim_import"] == "2,25 €"
    assert "nicht aktuell" in daten["hinweis"]

    foil = _rufe(client, schluessel, "bestand_suchen", text="Sol Ring", foil=True).get_json()
    assert [k["id"] for k in foil["eintraege"]] == [2]
    produkt = _rufe(client, schluessel, "bestand_suchen", art="produkt").get_json()
    assert produkt["eintraege"][0]["platz"] == "Standort: Regal oben"


def test_ordnerseite_und_mehrdeutiger_ordnername(client, schluessel):
    daten = _rufe(client, schluessel, "ordnerseite_anzeigen", ordner="3").get_json()
    assert len(daten["plaetze"]) == 9
    assert daten["plaetze"][1]["karten"][0]["name"] == "Sol Ring"
    # „Binder“ passt genau auf einen Ordner — kein Raten nötig.
    assert _rufe(client, schluessel, "ordnerseite_anzeigen",
                 ordner="binder").get_json()["ordner"]["id"] == 3
    # „Bind“ passt auf zwei: dann die Auswahl, nicht der erste Treffer.
    antwort = _rufe(client, schluessel, "ordnerseite_anzeigen", ordner="Bind")
    assert antwort.status_code == 400
    assert "Mehrere Ordner" in antwort.get_json()["fehler"]


def test_offene_bestellung_und_detail(client, schluessel):
    offen = _rufe(client, schluessel, "bestellungen_offen").get_json()
    assert offen["gesamt"] == 1
    assert offen["eintraege"][0]["gesamt"] == "4,10 €"
    detail = _rufe(client, schluessel, "bestellung_anzeigen", bestellnummer="1111").get_json()
    assert detail["positionen"][0]["platz"] == "Ordner „Binder“, Seite 1, Platz 2"
    assert "kaeufer" not in detail


def test_verkaeufe_summen_centgenau(client, schluessel):
    daten = _rufe(client, schluessel, "verkaeufe_im_zeitraum", von="2026-11-01",
                  bis="2026-11-30").get_json()
    assert daten["anzahl_bestellungen"] == 2
    assert daten["summen"]["gesamt"] == "0,30 €"          # 0.1 + 0.2 ohne Rundungsfehler
    assert daten["summen"]["gebuehren"] == "0,03 €"
    assert daten["meistverkauft"][0] == {"name": "Lightning Bolt", "stueck": 2}
    falsch = _rufe(client, schluessel, "verkaeufe_im_zeitraum", von="gestern")
    assert falsch.status_code == 400


def test_uebersicht_pruefen_einsortieren(client, schluessel):
    uebersicht = _rufe(client, schluessel, "bestandsuebersicht").get_json()
    assert uebersicht["einzelkarten"]["stueck"] == 4
    assert uebersicht["offene_bestellungen"] == 1
    pruefen = _rufe(client, schluessel, "bestand_pruefen").get_json()
    assert pruefen["verkauft_aber_nicht_abgezogen"]["anzahl"] == 2
    assert _rufe(client, schluessel, "einsortieren_offen").get_json()["gesamt"] == 0
    assert _rufe(client, schluessel, "einsortieren_offen",
                 liste="gibtsnicht").status_code == 400


def test_werkzeuge_lesen_schreibgeschuetzt(db):
    conn = ki_api.lese_verbindung()
    try:
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("DELETE FROM cards")
    finally:
        conn.close()


# =========================================================================
# Protokoll
# =========================================================================

def test_zugriffe_werden_ohne_inhalte_protokolliert(client, db, schluessel):
    _rufe(client, schluessel, "bestand_suchen", text="Sol Ring")
    _rufe(client, "kiz_falsch", "bestand_suchen")
    with sqlite3.connect(db) as conn:
        zeilen = conn.execute("SELECT weg, werkzeug, ergebnis, schluessel_id "
                              "FROM ki_zugriff ORDER BY id").fetchall()
        benutzt = conn.execute("SELECT zuletzt_benutzt FROM ki_schluessel").fetchone()[0]
    assert zeilen[0][:3] == ("rest", "bestand_suchen", "ok") and zeilen[0][3]
    assert zeilen[1][2] == "abgelehnt" and zeilen[1][3] is None
    assert "Sol Ring" not in str(zeilen)
    assert benutzt


# =========================================================================
# OpenAPI
# =========================================================================

def test_openapi_beschreibt_alle_werkzeuge(client, schluessel):
    daten = client.get("/api/ki/openapi.json").get_json()
    assert daten["openapi"].startswith("3.1")
    namen = {p["post"]["operationId"] for p in daten["paths"].values()}
    assert namen == {w.name for w in ki_werkzeuge.register.alle()}
    assert daten["servers"][0]["url"].endswith("/api/ki")
    for pfad in daten["paths"].values():
        assert pfad["post"]["description"]


# =========================================================================
# MCP
# =========================================================================

def test_mcp_klassischer_ablauf(client, schluessel):
    init = _mcp(client, schluessel, "initialize", {
        "protocolVersion": "2025-06-18", "capabilities": {},
        "clientInfo": {"name": "test", "version": "1"}}).get_json()
    assert init["result"]["protocolVersion"] == "2025-06-18"
    assert "tools" in init["result"]["capabilities"]
    assert init["result"]["instructions"]
    # Unbekannte Fassung: der Server nennt seine eigene.
    alt = _mcp(client, schluessel, "initialize", {"protocolVersion": "1999-01-01"}).get_json()
    assert alt["result"]["protocolVersion"] in ki_kern.MCP_LEGACY

    note = _mcp(client, schluessel, "notifications/initialized", id_=None,
                kopf={"MCP-Protocol-Version": "2025-06-18"})
    assert note.status_code == 202 and note.data == b""

    liste = _mcp(client, schluessel, "tools/list",
                 kopf={"MCP-Protocol-Version": "2025-06-18"}).get_json()
    werkzeuge = liste["result"]["tools"]
    assert len(werkzeuge) == len(ki_werkzeuge.register.alle())
    for w in werkzeuge:
        assert w["description"] and w["inputSchema"]["type"] == "object"
        assert w["annotations"]["readOnlyHint"] is True

    aufruf = _mcp(client, schluessel, "tools/call",
                  {"name": "bestand_suchen", "arguments": {"text": "Sol Ring"}},
                  kopf={"MCP-Protocol-Version": "2025-06-18"}).get_json()["result"]
    assert aufruf["isError"] is False
    rest = _rufe(client, schluessel, "bestand_suchen", text="Sol Ring").get_json()
    assert aufruf["structuredContent"] == rest              # eine Logik, zwei Wege
    assert json.loads(aufruf["content"][0]["text"]) == rest


def test_mcp_fehlerarten(client, schluessel):
    unbekannt = _mcp(client, schluessel, "tools/call", {"name": "gibtsnicht"}).get_json()
    assert unbekannt["error"]["code"] == -32602
    falsch = _mcp(client, schluessel, "tools/call",
                  {"name": "bestand_suchen", "arguments": {"limit": 999}}).get_json()
    assert falsch["result"]["isError"] is True
    assert "höchstens" in falsch["result"]["content"][0]["text"]
    methode = _mcp(client, schluessel, "resources/list").get_json()
    assert methode["error"]["code"] == -32601
    stapel = client.post("/api/ki/mcp", data="[]", headers=_kopf(schluessel),
                         content_type="application/json")
    assert stapel.status_code == 400
    kaputt = client.post("/api/ki/mcp", data="{kein json", headers=_kopf(schluessel),
                         content_type="application/json")
    assert kaputt.get_json()["error"]["code"] == -32700
    assert client.get("/api/ki/mcp", headers=_kopf(schluessel)).status_code == 405


def test_mcp_fremde_herkunft_wird_abgewiesen(client, schluessel):
    antwort = _mcp(client, schluessel, "tools/list", kopf={"Origin": "http://boese.example"})
    assert antwort.status_code == 403
    eigene = _mcp(client, schluessel, "tools/list", kopf={"Origin": "http://localhost"})
    assert eigene.status_code == 200


def _modern(methode, **params):
    params["_meta"] = {"io.modelcontextprotocol/protocolVersion": "2026-07-28",
                       "io.modelcontextprotocol/clientCapabilities": {}}
    return params


def test_mcp_neue_fassung_ohne_handshake(client, schluessel):
    kopf = {"MCP-Protocol-Version": "2026-07-28", "Mcp-Method": "server/discover"}
    entdeckt = _mcp(client, schluessel, "server/discover", _modern("server/discover"),
                    kopf=kopf).get_json()["result"]
    assert "2026-07-28" in entdeckt["supportedVersions"]
    assert entdeckt["resultType"] == "complete"
    assert entdeckt["cacheScope"] == "private" and entdeckt["ttlMs"] > 0
    assert entdeckt["_meta"]["io.modelcontextprotocol/serverInfo"]["name"]

    kopf = {"MCP-Protocol-Version": "2026-07-28", "Mcp-Method": "tools/call",
            "Mcp-Name": "bestandsuebersicht"}
    aufruf = _mcp(client, schluessel, "tools/call",
                  _modern("tools/call", name="bestandsuebersicht"), kopf=kopf)
    assert aufruf.status_code == 200
    assert aufruf.get_json()["result"]["resultType"] == "complete"

    # Kopf und Rumpf widersprechen sich: abgelehnt.
    kopf["Mcp-Name"] = "bestand_suchen"
    falsch = _mcp(client, schluessel, "tools/call",
                  _modern("tools/call", name="bestandsuebersicht"), kopf=kopf)
    assert falsch.status_code == 400 and falsch.get_json()["error"]["code"] == -32020

    fremd = _mcp(client, schluessel, "tools/list",
                 kopf={"MCP-Protocol-Version": "1900-01-01"})
    assert fremd.status_code == 400
    fehler = fremd.get_json()["error"]
    assert fehler["code"] == -32022 and "2026-07-28" in fehler["data"]["supported"]

    unbekannt = _mcp(client, schluessel, "foo/bar", _modern("foo/bar"),
                     kopf={"MCP-Protocol-Version": "2026-07-28", "Mcp-Method": "foo/bar"})
    assert unbekannt.status_code == 404


# =========================================================================
# Oberfläche
# =========================================================================

def _anmelden(client):
    with client.session_transaction() as s:
        s["user"] = "melvin"


def _formular(client):
    client.get("/system/ki-zugang")
    with client.session_transaction() as s:
        return s["ki_formular"]


def test_seite_braucht_anmeldung(client):
    antwort = client.get("/system/ki-zugang")
    assert antwort.status_code == 302 and "/login" in antwort.location


def test_einschalten_schluessel_erzeugen_und_widerrufen(client, db):
    _anmelden(client)
    token = _formular(client)
    client.post("/system/ki-zugang", data={"aktion": "einschalten", "ki_formular": token})
    with sqlite3.connect(db) as conn:
        assert ki_kern.ist_aktiv(conn)

    seite = client.post("/system/ki-zugang", data={
        "aktion": "erzeugen", "name": "Open WebUI", "ki_formular": token})
    assert seite.headers.get("Cache-Control") == "no-store"
    text = seite.get_data(as_text=True)
    klartext = text.split('value="kiz_')[1].split('"')[0]
    klartext = "kiz_" + klartext
    assert _rufe(client, klartext, "bestandsuebersicht").status_code == 200

    # Beim nächsten Aufruf ist der Schlüssel nicht mehr zu sehen.
    assert klartext not in client.get("/system/ki-zugang").get_data(as_text=True)

    with sqlite3.connect(db) as conn:
        sid = conn.execute("SELECT id FROM ki_schluessel").fetchone()[0]
    client.post("/system/ki-zugang", data={"aktion": "widerrufen", "id": sid,
                                           "ki_formular": token})
    assert _rufe(client, klartext, "bestandsuebersicht").status_code == 401


def test_ohne_formular_token_passiert_nichts(client, db):
    _anmelden(client)
    _formular(client)
    client.post("/system/ki-zugang", data={"aktion": "einschalten", "ki_formular": "falsch"})
    with sqlite3.connect(db) as conn:
        assert not ki_kern.ist_aktiv(conn)


def test_kaeufernamen_schalter(client, db):
    _anmelden(client)
    token = _formular(client)
    client.post("/system/ki-zugang", data={"aktion": "kaeufernamen", "wert": "1",
                                           "ki_formular": token})
    with sqlite3.connect(db) as conn:
        assert ki_kern.einstellung(conn, "kaeufernamen") == "1"
