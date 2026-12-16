"""Werkzeuge der KI-Schnittstelle im Inventar — Phase 1: nur lesen.

Jedes Werkzeug ist eine kleine Funktion ``(conn, **argumente) -> dict``. Die
Beschreibungen sind für ein kleines lokales Sprachmodell geschrieben: wann
nimmt man dieses Werkzeug, was kommt zurück. Die Werkzeuge laufen über
REST/OpenAPI und über MCP — dieselbe Funktion, zwei Zugänge (``ki_kern``).

Was nie herausgeht:

* Lieferadressen, E-Mail-Adressen, Mail-Inhalte — es gibt kein Feld dafür.
* Käufernamen, solange „Käufernamen zeigen“ in der Oberfläche aus ist
  (Voreinstellung).
* Passwörter, Schlüssel, Gmail-Zugangsdaten — die Werkzeuge lesen die
  betreffenden Tabellen gar nicht erst.

Preise an Karten: ``einkaufspreis`` ist, was beim Import in der Datei stand,
``marktpreis_beim_import`` der damalige Marktpreis. Beides ist **kein**
aktueller Preis — das steht als Hinweis in jeder Antwort, die Preise enthält.
Verkaufsbeträge kommen ausschließlich aus den Bestellungen (Cardmarket-Mail
oder Direktverkauf).
"""

from __future__ import annotations

import re
import sqlite3
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional

from . import ki_kern
from .ki_kern import Werkzeug, WerkzeugFehler, euro, seite_aus, seiten_parameter

VERSION = "1.0"

ANLEITUNG = (
    "Lesezugriff auf das Inventar von „Zur Festung“ (Magic-Karten, versiegelte "
    "Produkte, Zubehör; Verkauf über Cardmarket und direkt). Zum Finden einer "
    "Karte zuerst „bestand_suchen“, für Details „artikel_anzeigen“. Ein Platz wie "
    "O03-S12-P4 bedeutet Ordner 3, Seite 12, Platz 4. Beträge sind Euro-Texte "
    "auf den Cent genau. Preise an Karten sind Einkaufs- bzw. damalige "
    "Marktpreise, keine aktuellen Preise. Nichts erfinden: wenn ein Werkzeug "
    "nichts findet, das so sagen."
)

register = ki_kern.Register("zur-festung-inventar", "Zur Festung – Inventar",
                            VERSION, ANLEITUNG)

PREIS_HINWEIS = ("Einkaufspreis und Marktpreis stammen aus dem Import und sind "
                 "nicht aktuell.")

_PLATZ = re.compile(r"O(\d+)-S(\d+)-P(\d+)", re.IGNORECASE)


# ---------------------------------------------------------------------------
# Hilfen
# ---------------------------------------------------------------------------
def _cent(wert) -> Optional[int]:
    from .api_v1 import _cent as umrechnen
    return umrechnen(wert)


def _euro_aus(wert) -> Optional[str]:
    """Euro-Betrag aus der Datenbank (REAL) als Euro-Text."""
    return euro(_cent(wert))


def _kaeufernamen_erlaubt(conn: sqlite3.Connection) -> bool:
    return ki_kern.einstellung(conn, "kaeufernamen") == "1"


def _spalten(conn: sqlite3.Connection, tabelle: str) -> set:
    return {z[1] for z in conn.execute(f"PRAGMA table_info({tabelle})")}


def _like(wort: str) -> str:
    return "%" + wort.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def _datum(text: Optional[str], name: str) -> Optional[str]:
    if not text:
        return None
    try:
        return date.fromisoformat(text.strip()[:10]).isoformat()
    except ValueError:
        raise WerkzeugFehler(f"„{name}“ muss ein Datum im Format JJJJ-MM-TT sein.")


def _platz_text(storage_code: Optional[str], location_hint: Optional[str],
                ordnernamen: Dict[int, str]) -> str:
    treffer = _PLATZ.fullmatch((storage_code or "").strip())
    if treffer:
        nummer = int(treffer.group(1))
        name = ordnernamen.get(nummer)
        ordner = f"„{name}“" if name else f"Nr. {nummer}"
        return (f"Ordner {ordner}, Seite {int(treffer.group(2))}, "
                f"Platz {int(treffer.group(3))}")
    if storage_code:
        return storage_code
    if location_hint:
        return f"Standort: {location_hint}"
    return "kein Platz eingetragen"


def _ordnernamen(conn: sqlite3.Connection) -> Dict[int, str]:
    return {z[0]: z[1] for z in conn.execute("SELECT id, name FROM folders")}


def _artikel(zeile: sqlite3.Row, ordnernamen: Dict[int, str]) -> Dict[str, Any]:
    art = zeile["item_type"] or "card"
    return {
        "id": zeile["id"],
        "name": zeile["name"],
        "art": "Karte" if art == "card" else f"Produkt ({art})",
        "set_code": (zeile["set_code"] or "").upper() or None,
        "nummer": zeile["collector_number"] or None,
        "sprache": (zeile["language"] or "").upper() or None,
        "foil": bool(zeile["foil"]),
        "zustand": zeile["condition"] or None,
        "menge": zeile["quantity"],
        "platz_code": zeile["storage_code"] or None,
        "platz": _platz_text(zeile["storage_code"], zeile["location_hint"], ordnernamen),
        "ordner": ordnernamen.get(zeile["folder_id"]) if zeile["folder_id"] else None,
        "einkaufspreis": _euro_aus(zeile["price"]),
        "marktpreis_beim_import": _euro_aus(zeile["market_price"]),
    }


ARTIKEL_SPALTEN = ("id, name, item_type, set_code, collector_number, language, "
                   "foil, condition, quantity, storage_code, location_hint, "
                   "folder_id, price, market_price")


def _kaeufer(zeile, erlaubt: bool) -> Optional[str]:
    return zeile["buyer_name"] if erlaubt else None


def _bestelldatum(zeile) -> str:
    return (zeile["email_date"] or zeile["date_received"] or "")[:10]


def _bestellkopf(zeile, conn: sqlite3.Connection, namen: bool) -> Dict[str, Any]:
    spalten = zeile.keys()
    kopf = {
        "id": zeile["id"],
        "bestellnummer": zeile["order_number"],
        "status": "offen" if zeile["status"] == "open" else
                  ("verkauft" if zeile["status"] == "sold" else zeile["status"]),
        "bestelldatum": _bestelldatum(zeile),
        "versanddatum": (zeile["date_completed"] or "")[:10] or None,
        "verkaufskanal": (zeile["verkaufskanal"] if "verkaufskanal" in spalten
                          else None) or "cardmarket",
        "gesamt": _euro_aus(zeile["amount_gesamt"]),
        "warenwert": _euro_aus(zeile["amount_gesamtwert"]),
        "versand": _euro_aus(zeile["amount_versand"]),
        "gebuehren": _euro_aus(zeile["amount_gebuehren"]),
        "auszahlung": _euro_aus(zeile["amount_auszahlung"]),
    }
    if namen:
        kopf["kaeufer"] = zeile["buyer_name"]
    return kopf


# ---------------------------------------------------------------------------
# 1. Bestand suchen
# ---------------------------------------------------------------------------
def bestand_suchen(conn: sqlite3.Connection, text: str = "", set_code: str = "",
                   sprache: str = "", foil: Optional[bool] = None, art: str = "alle",
                   nur_verfuegbar: bool = True, limit: int = 20,
                   seite: int = 1) -> Dict[str, Any]:
    bedingungen: List[str] = []
    werte: List[Any] = []
    for wort in (text or "").split()[:6]:
        bedingungen.append(
            "(name LIKE ? ESCAPE '\\' OR COALESCE(cardmarket_name, '') LIKE ? "
            "ESCAPE '\\' OR COALESCE(collector_number, '') = ?)")
        werte += [_like(wort), _like(wort), wort]
    if set_code:
        bedingungen.append("LOWER(set_code) = LOWER(?)")
        werte.append(set_code)
    if sprache:
        bedingungen.append("LOWER(language) = LOWER(?)")
        werte.append(sprache)
    if foil is not None:
        bedingungen.append("COALESCE(foil, 0) = ?")
        werte.append(1 if foil else 0)
    if art == "karte":
        bedingungen.append("COALESCE(item_type, 'card') = 'card'")
    elif art == "produkt":
        bedingungen.append("COALESCE(item_type, 'card') <> 'card'")
    if nur_verfuegbar:
        bedingungen.append("quantity > 0 AND COALESCE(status, 'verfügbar') = 'verfügbar'")
    wo = (" WHERE " + " AND ".join(bedingungen)) if bedingungen else ""
    zeilen = conn.execute(
        f"SELECT {ARTIKEL_SPALTEN} FROM cards{wo} "
        "ORDER BY (LOWER(name) = LOWER(?)) DESC, name COLLATE NOCASE, set_code, "
        "collector_number, id", werte + [text or ""]).fetchall()
    namen = _ordnernamen(conn)
    ergebnis = seite_aus([_artikel(z, namen) for z in zeilen], limit, seite)
    ergebnis["stueck_gesamt"] = sum(z["quantity"] or 0 for z in zeilen)
    ergebnis["hinweis"] = PREIS_HINWEIS
    if not zeilen:
        ergebnis["hinweis"] = ("Nichts gefunden. Weniger Wörter, eine andere "
                               "Schreibweise oder ohne Set/Sprache versuchen.")
    return ergebnis


register.neu(Werkzeug(
    name="bestand_suchen",
    titel="Bestand suchen",
    beschreibung=(
        "Sucht Karten und Produkte im Bestand. Benutzen, wenn gefragt wird, ob "
        "etwas da ist, wie viele, oder wo es liegt. Alle Wörter in „text“ müssen "
        "im Namen vorkommen (englischer Kartenname); eine Zahl darf auch die "
        "Sammlernummer sein. Liefert je Treffer Menge, Platz (Ordner/Seite/Platz), "
        "Zustand, Sprache, Foil sowie Einkaufs- und damaligen Marktpreis."),
    funktion=bestand_suchen,
    parameter={
        "text": {"type": "string", "description": "Name oder Teil des Namens, z. B. „Sol Ring“."},
        "set_code": {"type": "string", "description": "Set-Kürzel, z. B. „MH3“ (optional)."},
        "sprache": {"type": "string", "description": "Sprachkürzel, z. B. „en“ oder „de“ (optional)."},
        "foil": {"type": "boolean", "description": "true = nur Foil, false = nur nicht-Foil (optional)."},
        "art": {"type": "string", "enum": ["alle", "karte", "produkt"], "default": "alle",
                "description": "Nur Einzelkarten, nur Produkte (Display, Precon, Zubehör) oder alle."},
        "nur_verfuegbar": {"type": "boolean", "default": True,
                           "description": "Nur, was noch da ist (Menge > 0)."},
        **seiten_parameter(),
    },
))


# ---------------------------------------------------------------------------
# 2. Artikel im Detail
# ---------------------------------------------------------------------------
def artikel_anzeigen(conn: sqlite3.Connection, id: int) -> Dict[str, Any]:
    zeile = conn.execute(f"SELECT {ARTIKEL_SPALTEN}, rarity, date_added, "
                         "date_bought, scryfall_id, cardmarket_id, cardmarket_name, "
                         "status FROM cards WHERE id = ?", (id,)).fetchone()
    if zeile is None:
        raise WerkzeugFehler(f"Kein Artikel mit der ID {id}. Erst mit "
                             "„bestand_suchen“ die ID ermitteln.")
    daten = _artikel(zeile, _ordnernamen(conn))
    daten.update({
        "seltenheit": zeile["rarity"],
        "aufgenommen_am": (zeile["date_added"] or "")[:10] or None,
        "gekauft_am": (zeile["date_bought"] or "")[:10] or None,
        "cardmarket_name": zeile["cardmarket_name"],
        "cardmarket_id": zeile["cardmarket_id"],
        "scryfall_id": zeile["scryfall_id"],
        "status": zeile["status"],
        "hinweis": PREIS_HINWEIS,
    })
    verkauft = conn.execute(
        "SELECT o.id, o.order_number, o.status, o.email_date, o.date_received, "
        "       o.date_completed, i.quantity, i.unit_price "
        "FROM order_items i JOIN orders o ON o.id = i.order_id "
        "WHERE i.card_id = ? AND COALESCE(i.entfernt, 0) = 0 "
        "ORDER BY o.id DESC LIMIT 10", (id,)).fetchall()
    daten["letzte_bestellungen"] = [{
        "bestellung_id": v["id"], "bestellnummer": v["order_number"],
        "status": "offen" if v["status"] == "open" else "verkauft",
        "datum": (v["date_completed"] or v["email_date"] or v["date_received"] or "")[:10],
        "menge": v["quantity"], "einzelpreis": _euro_aus(v["unit_price"]),
    } for v in verkauft]
    return daten


register.neu(Werkzeug(
    name="artikel_anzeigen",
    titel="Artikel im Detail",
    beschreibung=(
        "Zeigt eine Karte oder ein Produkt mit allen Angaben (Seltenheit, Datum "
        "der Aufnahme, Cardmarket- und Scryfall-ID) und den letzten Bestellungen "
        "dieses Artikels. Die ID kommt aus „bestand_suchen“."),
    funktion=artikel_anzeigen,
    parameter={"id": {"type": "integer", "minimum": 1,
                      "description": "ID des Artikels aus „bestand_suchen“."}},
    pflicht=("id",),
))


# ---------------------------------------------------------------------------
# 3. Ordner
# ---------------------------------------------------------------------------
def ordner_liste(conn: sqlite3.Connection) -> Dict[str, Any]:
    ordner = []
    for z in conn.execute("SELECT id, name, COALESCE(pages, 0) FROM folders ORDER BY id"):
        praefix = f"O{int(z[0]):02d}-%"
        karten = conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(quantity), 0) FROM cards "
            "WHERE COALESCE(item_type, 'card') = 'card' AND quantity > 0 "
            "AND (folder_id = ? OR storage_code LIKE ?)", (z[0], praefix)).fetchone()
        ordner.append({"id": z[0], "name": z[1], "seiten": z[2],
                       "eintraege": karten[0], "stueck": karten[1]})
    return {"anzahl": len(ordner), "ordner": ordner}


register.neu(Werkzeug(
    name="ordner_liste",
    titel="Ordner auflisten",
    beschreibung=("Listet alle Sammelordner mit Nummer, Name, Seitenzahl und wie "
                  "viele Karten darin liegen. Benutzen, bevor eine Ordnerseite "
                  "angezeigt wird, wenn die Ordnernummer unbekannt ist."),
    funktion=ordner_liste,
))


def _ordner_finden(conn: sqlite3.Connection, ordner: str) -> Dict[str, Any]:
    from . import ordneransicht
    text = (ordner or "").strip()
    if text.isdigit():
        gefunden = ordneransicht.ordner(conn, int(text))
        if gefunden:
            return gefunden
    zeilen = conn.execute("SELECT id, name FROM folders WHERE LOWER(name) = LOWER(?)",
                          (text,)).fetchall()
    if not zeilen:
        zeilen = conn.execute("SELECT id, name FROM folders WHERE name LIKE ? "
                              "ESCAPE '\\' ORDER BY id", (_like(text),)).fetchall()
    if len(zeilen) == 1:
        return ordneransicht.ordner(conn, zeilen[0][0])
    if not zeilen:
        raise WerkzeugFehler(f"Kein Ordner „{text}“. Mit „ordner_liste“ "
                             "nachsehen, welche es gibt.")
    # Nie raten: bei mehreren Treffern die Auswahl zurückgeben.
    raise WerkzeugFehler("Mehrere Ordner passen: " + "; ".join(
        f"{z[0]} = {z[1]}" for z in zeilen[:10]) + ". Bitte die Nummer angeben.")


def ordnerseite_anzeigen(conn: sqlite3.Connection, ordner: str,
                         seite: int = 1) -> Dict[str, Any]:
    from . import ordneransicht
    info = _ordner_finden(conn, ordner)
    anzahl = ordneransicht.seitenzahl(conn, info["id"])
    if anzahl and seite > anzahl:
        raise WerkzeugFehler(f"Der Ordner „{info['name']}“ hat nur {anzahl} Seiten.")
    daten = ordneransicht.seite(conn, info["id"], seite)

    def karte(k: Dict) -> Dict[str, Any]:
        return {"id": k["id"], "name": k["name"],
                "set_code": (k["set_code"] or "").upper() or None,
                "nummer": k["collector_number"] or None,
                "sprache": (k["language"] or "").upper() or None,
                "foil": bool(k["foil"]), "zustand": k["condition"] or None,
                "menge": k["quantity"]}

    return {
        "ordner": {"id": info["id"], "name": info["name"], "seiten": anzahl},
        "seite": seite,
        "plaetze": [{"platz": f["platz"], "code": f["code"],
                     "karten": [karte(k) for k in f["karten"]]}
                    for f in daten["faecher"]],
        "karten_ohne_platz_im_ordner": len(daten["ohne_platz"]),
        "karten_auf_ungueltigem_platz": len(daten["ungueltig"]),
    }


register.neu(Werkzeug(
    name="ordnerseite_anzeigen",
    titel="Ordnerseite anzeigen",
    beschreibung=("Zeigt eine Seite eines Sammelordners: die neun Plätze und "
                  "welche Karten darauf liegen. „ordner“ ist die Nummer oder der "
                  "Name des Ordners."),
    funktion=ordnerseite_anzeigen,
    parameter={
        "ordner": {"type": "string", "description": "Ordnernummer (z. B. „3“) oder Name."},
        "seite": {"type": "integer", "minimum": 1, "default": 1,
                  "description": "Seitennummer, ab 1."},
    },
    pflicht=("ordner",),
))


# ---------------------------------------------------------------------------
# 4. Bestellungen
# ---------------------------------------------------------------------------
def bestellungen_offen(conn: sqlite3.Connection, limit: int = 20,
                       seite: int = 1) -> Dict[str, Any]:
    namen = _kaeufernamen_erlaubt(conn)
    heute = date.today()
    zeilen = conn.execute(
        "SELECT * FROM orders WHERE status = 'open' "
        "ORDER BY COALESCE(email_date, date_received), id").fetchall()
    eintraege = []
    for z in zeilen:
        kopf = _bestellkopf(z, conn, namen)
        try:
            kopf["tage_offen"] = (heute - date.fromisoformat(kopf["bestelldatum"])).days
        except ValueError:
            kopf["tage_offen"] = None
        pos = conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(quantity), 0), "
            "SUM(CASE WHEN card_id IS NULL THEN 1 ELSE 0 END) FROM order_items "
            "WHERE order_id = ? AND COALESCE(entfernt, 0) = 0", (z["id"],)).fetchone()
        kopf["positionen"] = pos[0]
        kopf["stueck"] = pos[1]
        kopf["positionen_ohne_zuordnung"] = pos[2] or 0
        eintraege.append(kopf)
    return seite_aus(eintraege, limit, seite)


register.neu(Werkzeug(
    name="bestellungen_offen",
    titel="Offene Bestellungen",
    beschreibung=("Listet noch nicht versendete Bestellungen, älteste zuerst, mit "
                  "Bestellnummer, Datum, Tagen seit Eingang, Anzahl Positionen und "
                  "Beträgen. Für die Karten einer Bestellung „bestellung_anzeigen“."),
    funktion=bestellungen_offen,
    parameter=seiten_parameter(),
))


def bestellung_anzeigen(conn: sqlite3.Connection, id: Optional[int] = None,
                        bestellnummer: str = "") -> Dict[str, Any]:
    if id is None and not bestellnummer:
        raise WerkzeugFehler("Bitte „id“ oder „bestellnummer“ angeben.")
    if id is not None:
        zeile = conn.execute("SELECT * FROM orders WHERE id = ?", (id,)).fetchone()
    else:
        treffer = conn.execute("SELECT * FROM orders WHERE order_number = ?",
                               (bestellnummer,)).fetchall()
        if len(treffer) > 1:
            raise WerkzeugFehler("Mehrere Bestellungen mit dieser Nummer: IDs " +
                                 ", ".join(str(t["id"]) for t in treffer) +
                                 ". Bitte die ID angeben.")
        zeile = treffer[0] if treffer else None
    if zeile is None:
        raise WerkzeugFehler("Bestellung nicht gefunden. Mit „bestellungen_offen“ "
                             "oder „verkaeufe_im_zeitraum“ suchen.")
    daten = _bestellkopf(zeile, conn, _kaeufernamen_erlaubt(conn))
    ordnernamen = _ordnernamen(conn)
    positionen = []
    for p in conn.execute(
            "SELECT i.*, c.storage_code AS platz_code, c.location_hint, "
            "       c.quantity AS bestand FROM order_items i "
            "LEFT JOIN cards c ON c.id = i.card_id "
            "WHERE i.order_id = ? ORDER BY i.id", (zeile["id"],)):
        positionen.append({
            "name": p["card_name"], "menge": p["quantity"],
            "set": p["set_name"] or (p["set_code"] or "").upper() or None,
            "sprache": (p["language"] or "").upper() or None,
            "zustand": p["condition"] or None, "foil": bool(p["foil"]),
            "einzelpreis": _euro_aus(p["unit_price"]),
            "artikel_id": p["card_id"],
            "platz": (_platz_text(p["platz_code"], p["location_hint"], ordnernamen)
                      if p["card_id"] else "nicht zugeordnet – Platz unbekannt"),
            "bestand_jetzt": p["bestand"] if p["card_id"] else None,
            "herausgenommen": bool(p["entfernt"]),
            "grund": p["entfernt_grund"] if p["entfernt"] else None,
        })
    daten["positionen"] = positionen
    return daten


register.neu(Werkzeug(
    name="bestellung_anzeigen",
    titel="Bestellung im Detail",
    beschreibung=("Zeigt eine Bestellung mit allen Positionen: Karte, Menge, "
                  "Zustand, Preis aus der Bestellung und wo die Karte liegt. "
                  "Entweder die interne „id“ oder die Cardmarket-„bestellnummer“ "
                  "angeben."),
    funktion=bestellung_anzeigen,
    parameter={
        "id": {"type": "integer", "minimum": 1, "description": "Interne ID der Bestellung."},
        "bestellnummer": {"type": "string", "description": "Cardmarket-Bestellnummer."},
    },
))


# ---------------------------------------------------------------------------
# 5. Bestandsübersicht
# ---------------------------------------------------------------------------
def bestandsuebersicht(conn: sqlite3.Connection) -> Dict[str, Any]:
    from . import einsortieren
    karten = conn.execute(
        "SELECT COUNT(*), COALESCE(SUM(quantity), 0), "
        "COALESCE(SUM(CASE WHEN foil = 1 THEN quantity ELSE 0 END), 0), "
        "SUM(CASE WHEN COALESCE(storage_code, '') = '' THEN 1 ELSE 0 END) "
        "FROM cards WHERE COALESCE(item_type, 'card') = 'card' AND quantity > 0"
    ).fetchone()
    produkte = conn.execute(
        "SELECT COALESCE(item_type, '?'), COUNT(*), COALESCE(SUM(quantity), 0) "
        "FROM cards WHERE COALESCE(item_type, 'card') <> 'card' AND quantity > 0 "
        "GROUP BY 1 ORDER BY 3 DESC").fetchall()
    sprachen = conn.execute(
        "SELECT UPPER(COALESCE(language, '?')), COALESCE(SUM(quantity), 0) FROM cards "
        "WHERE COALESCE(item_type, 'card') = 'card' AND quantity > 0 "
        "GROUP BY 1 ORDER BY 2 DESC LIMIT 10").fetchall()
    sets = conn.execute(
        "SELECT UPPER(COALESCE(set_code, '?')), COALESCE(SUM(quantity), 0) FROM cards "
        "WHERE COALESCE(item_type, 'card') = 'card' AND quantity > 0 "
        "GROUP BY 1 ORDER BY 2 DESC LIMIT 10").fetchall()
    offen = conn.execute("SELECT COUNT(*) FROM orders WHERE status = 'open'").fetchone()[0]
    return {
        "einzelkarten": {"eintraege": karten[0], "stueck": karten[1],
                         "davon_foil_stueck": karten[2],
                         "eintraege_ohne_platz": karten[3] or 0},
        "produkte": [{"art": p[0], "eintraege": p[1], "stueck": p[2]} for p in produkte],
        "stueck_je_sprache": {s[0]: s[1] for s in sprachen},
        "groesste_sets": {s[0]: s[1] for s in sets},
        "ordner": conn.execute("SELECT COUNT(*) FROM folders").fetchone()[0],
        "offene_bestellungen": offen,
        "noch_einzusortieren": einsortieren.offen_gesamt(conn),
    }


register.neu(Werkzeug(
    name="bestandsuebersicht",
    titel="Bestandsübersicht",
    beschreibung=("Kennzahlen zum ganzen Bestand: wie viele Einzelkarten und "
                  "Produkte, Stück je Sprache, die größten Sets, Anzahl Ordner, "
                  "offene Bestellungen und was noch einsortiert werden muss. Für "
                  "allgemeine Fragen wie „Wie viel haben wir?“."),
    funktion=bestandsuebersicht,
))


# ---------------------------------------------------------------------------
# 6. Verkäufe im Zeitraum
# ---------------------------------------------------------------------------
def verkaeufe_im_zeitraum(conn: sqlite3.Connection, von: str = "", bis: str = "",
                          kanal: str = "", limit: int = 20,
                          seite: int = 1) -> Dict[str, Any]:
    heute = date.today()
    von = _datum(von, "von") or heute.replace(day=1).isoformat()
    bis = _datum(bis, "bis") or heute.isoformat()
    if von > bis:
        raise WerkzeugFehler("„von“ liegt nach „bis“.")
    datum_sql = "substr(COALESCE(date_completed, email_date, date_received), 1, 10)"
    sql = (f"SELECT * FROM orders WHERE status = 'sold' AND {datum_sql} BETWEEN ? AND ?")
    werte: List[Any] = [von, bis]
    if kanal:
        sql += " AND LOWER(COALESCE(verkaufskanal, 'cardmarket')) = LOWER(?)"
        werte.append(kanal)
    zeilen = conn.execute(sql + f" ORDER BY {datum_sql} DESC, id DESC", werte).fetchall()
    namen = _kaeufernamen_erlaubt(conn)

    summen = {"gesamt": 0, "warenwert": 0, "versand": 0, "gebuehren": 0, "auszahlung": 0}
    felder = {"gesamt": "amount_gesamt", "warenwert": "amount_gesamtwert",
              "versand": "amount_versand", "gebuehren": "amount_gebuehren",
              "auszahlung": "amount_auszahlung"}
    ohne_betrag = 0
    je_kanal: Dict[str, int] = {}
    for z in zeilen:
        if z["amount_gesamt"] is None:
            ohne_betrag += 1
        for schluessel, spalte in felder.items():
            summen[schluessel] += _cent(z[spalte]) or 0
        kanal_name = z["verkaufskanal"] or "cardmarket"
        je_kanal[kanal_name] = je_kanal.get(kanal_name, 0) + 1

    ids = [z["id"] for z in zeilen]
    meistverkauft = []
    if ids:
        platzhalter = ",".join("?" * len(ids))
        meistverkauft = [{"name": m[0], "stueck": m[1]} for m in conn.execute(
            f"SELECT card_name, SUM(quantity) FROM order_items "
            f"WHERE order_id IN ({platzhalter}) AND COALESCE(entfernt, 0) = 0 "
            f"GROUP BY card_name ORDER BY 2 DESC, card_name LIMIT 10", ids)]

    ergebnis = seite_aus([_bestellkopf(z, conn, namen) for z in zeilen], limit, seite)
    ergebnis.update({
        "von": von, "bis": bis, "kanal": kanal or "alle",
        "anzahl_bestellungen": len(zeilen),
        "summen": {k: euro(v) for k, v in summen.items()},
        "bestellungen_je_kanal": je_kanal,
        "meistverkauft": meistverkauft,
        "hinweis": ("Beträge aus den Bestellungen (Mail bzw. Direktverkauf). Die "
                    "Buchhaltung ist für Einnahmen führend."
                    + (f" {ohne_betrag} Bestellung(en) ohne erfasste Beträge."
                       if ohne_betrag else "")),
    })
    return ergebnis


register.neu(Werkzeug(
    name="verkaeufe_im_zeitraum",
    titel="Verkäufe im Zeitraum",
    beschreibung=("Versendete Bestellungen in einem Zeitraum mit Summen (Gesamt, "
                  "Warenwert, Versand, Gebühren, Auszahlung), Anzahl je Kanal und "
                  "den meistverkauften Karten. Ohne Angabe: der laufende Monat. "
                  "Datum als JJJJ-MM-TT."),
    funktion=verkaeufe_im_zeitraum,
    parameter={
        "von": {"type": "string", "description": "Erster Tag, JJJJ-MM-TT (Standard: Monatsanfang)."},
        "bis": {"type": "string", "description": "Letzter Tag, JJJJ-MM-TT (Standard: heute)."},
        "kanal": {"type": "string", "description": "Nur ein Kanal, z. B. „cardmarket“ oder „flohmarkt“ (optional)."},
        **seiten_parameter(),
    },
))


# ---------------------------------------------------------------------------
# 7. Befunde von „Bestand prüfen“
# ---------------------------------------------------------------------------
def bestand_pruefen(conn: sqlite3.Connection, limit: int = 10) -> Dict[str, Any]:
    from . import bestandspruefung
    from .web import ORDER_CUTOFF_DAYS

    nicht_abgezogen = bestandspruefung.nicht_abgezogen(conn)
    set_codes = bestandspruefung.falscher_set_code(conn)
    doppelte = bestandspruefung.doppelte_eintraege(conn)
    plaetze = bestandspruefung.plaetze_die_es_nicht_gibt(conn)
    return {
        "verkauft_aber_nicht_abgezogen": {
            "anzahl": len(nicht_abgezogen),
            "beispiele": [{"bestellnummer": p["order_number"], "karte": p["card_name"],
                           "offen": p["offen"], "datum": (p["datum"] or "")[:10]}
                          for p in nicht_abgezogen[:limit]]},
        "falscher_set_code": {
            "anzahl": len(set_codes),
            "automatisch_korrigierbar": sum(1 for k in set_codes if k["korrektur"]),
            "beispiele": [{"id": k["id"], "name": k["name"], "set_code": k["set_code"],
                           "grund": k["grund"]} for k in set_codes[:limit]]},
        "doppelte_eintraege": {
            "gruppen": len(doppelte),
            "beispiele": [{"name": g[0]["name"], "ids": [k["id"] for k in g]}
                          for g in doppelte[:limit]]},
        "plaetze_die_es_nicht_gibt": {
            "anzahl": len(plaetze),
            "beispiele": [{"id": p["id"], "name": p["name"], "platz": p["storage_code"]}
                          for p in plaetze[:limit]]},
        "alte_offene_bestellungen": {
            "frist_tage": ORDER_CUTOFF_DAYS,
            "anzahl": bestandspruefung.alte_offene_bestellungen(conn, ORDER_CUTOFF_DAYS)},
        "eintraege_mit_menge_null": bestandspruefung.menge_null(conn),
        "hinweis": "Korrigieren nur in der Oberfläche unter System → Bestand prüfen.",
    }


register.neu(Werkzeug(
    name="bestand_pruefen",
    titel="Befunde von „Bestand prüfen“",
    beschreibung=("Was im Bestand nicht stimmt: verkaufte, aber nicht abgezogene "
                  "Karten, falsche Set-Codes, doppelte Einträge, Plätze, die es "
                  "nicht gibt, und alte offene Bestellungen — je mit Anzahl und "
                  "Beispielen. Nur anzeigen, nichts ändern."),
    funktion=bestand_pruefen,
    parameter={"limit": {"type": "integer", "minimum": 1, "maximum": 30, "default": 10,
                         "description": "Wie viele Beispiele je Befund."}},
))


# ---------------------------------------------------------------------------
# 8. Einsortieren
# ---------------------------------------------------------------------------
def einsortieren_offen(conn: sqlite3.Connection, liste: str = "", limit: int = 20,
                       seite: int = 1) -> Dict[str, Any]:
    from . import einsortieren
    if liste:
        daten = einsortieren.lesen(conn, liste, sortierung="ordner")
        if daten is None:
            raise WerkzeugFehler("Diese Einsortier-Liste gibt es nicht. Ohne "
                                 "„liste“ aufrufen, um alle zu sehen.")
        offen = [{"name": e["name"], "set_code": (e["set_code"] or "").upper() or None,
                  "sprache": (e["language"] or "").upper() or None,
                  "foil": bool(e["foil"]), "menge": e["menge"],
                  "ziel": e["ziel"] or "kein Platz"}
                 for e in daten["eintraege"] if not e["erledigt_am"]]
        ergebnis = seite_aus(offen, limit, seite)
        ergebnis.update({"liste": daten["id"], "titel": daten["titel"],
                         "angelegt_am": (daten["angelegt_am"] or "")[:10]})
        return ergebnis
    listen = [{"liste": l["id"], "titel": l["titel"],
               "angelegt_am": (l["angelegt_am"] or "")[:10],
               "eintraege": l["eintraege"], "stueck": l["stueck"], "offen": l["offen"]}
              for l in einsortieren.uebersicht(conn) if l["offen"]]
    ergebnis = seite_aus(listen, limit, seite)
    ergebnis["offen_gesamt"] = einsortieren.offen_gesamt(conn)
    return ergebnis


register.neu(Werkzeug(
    name="einsortieren_offen",
    titel="Offene Einsortier-Listen",
    beschreibung=("Was nach einem Import noch in die Ordner einsortiert werden "
                  "muss. Ohne „liste“: alle Listen mit offenen Karten. Mit "
                  "„liste“ (Kennung aus der ersten Antwort): die offenen Karten "
                  "dieser Liste mit Zielplatz, nach Ordner und Seite sortiert."),
    funktion=einsortieren_offen,
    parameter={
        "liste": {"type": "string", "description": "Kennung einer Einsortier-Liste (optional)."},
        **seiten_parameter(),
    },
))
