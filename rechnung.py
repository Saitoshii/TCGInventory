"""Rechnungen für Käufer, die eine brauchen (meist gewerbliche).

Der Beileger ist ein Anschreiben, die Quittung ein Zettel für den Stand. Beide
sind ausdrücklich keine Rechnung. Hier entsteht das dritte Dokument: dasselbe
Blatt wie der Beileger, aber mit den Angaben, die eine Rechnung braucht.

**Rechtlicher Rahmen** (Stand Dezember 2026, keine Steuerberatung): § 34a UStDV
nennt die Angaben auf Rechnungen von Kleinunternehmern — vollständiger Name und
Anschrift beider Seiten, Steuernummer oder USt-IdNr., Ausstellungsdatum, Menge
und Bezeichnung, der Betrag in einer Summe und der Hinweis auf die
Steuerbefreiung nach § 19 UStG. Für Beträge bis 250 € reicht nach § 33 UStDV
weniger; hier stehen immer alle Angaben, damit es nur einen Fall gibt.

Drei Regeln, die der Code durchsetzt:

* **Eine ausgestellte Rechnung ändert sich nicht mehr.** Das fertige PDF wird
  gespeichert und bei jedem Nachdruck unverändert ausgeliefert — mit dem Datum
  der Ausstellung, auch wenn Adresse, Preise oder Logo inzwischen andere sind.
  Das ist zugleich das Doppel, das nach § 14b UStG acht Jahre lang aufzubewahren
  ist. Deshalb überlebt es auch das Löschen der Bestellung.
* **Nichts wird rückdatiert.** Zu einer alten Bestellung entsteht heute eine
  Rechnung mit dem heutigen Datum; das Bestelldatum steht daneben.
* **Fehler werden berichtigt, nicht überschrieben.** Eine Berichtigung ist eine
  neue Rechnung mit eigener Nummer, die sich eindeutig auf die alte bezieht
  (§ 31 Abs. 5 UStDV). Die alte bleibt erhalten.

Name und Steuernummer stehen in der Datenbank und **nie im Repository** — das
ist öffentlich.

Das ist keine Buchhaltung: hier wird nichts gebucht und nichts ausgewertet.
"""

from __future__ import annotations

import re
import sqlite3
from datetime import date, datetime
from typing import Dict, List, Optional

from . import positionen as positionen_modul
from .betraege import BetragFehler, parse_betrag
from .shipping_note import detect_language, render_shipping_note

TABELLEN_SQL = """
CREATE TABLE IF NOT EXISTS rechnung_einstellung (
    name TEXT PRIMARY KEY,
    wert TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS rechnungen (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    nummer TEXT NOT NULL UNIQUE,
    order_id INTEGER NOT NULL,
    order_number TEXT,
    buyer_name TEXT,
    empfaenger TEXT NOT NULL,
    ausgestellt_am TEXT NOT NULL,
    sprache TEXT NOT NULL,
    betrag_cent INTEGER NOT NULL,
    ersetzt_id INTEGER UNIQUE,
    pdf BLOB NOT NULL,
    erstellt_von TEXT,
    erstellt_am TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_rechnungen_erste
    ON rechnungen(order_id) WHERE ersetzt_id IS NULL
"""

#: Die Angaben zum eigenen Betrieb, wie sie auf der Seite „Rechnungsangaben"
#: eingetragen werden.
ANGABEN = ("name", "steuernummer", "ust_id", "kleinunternehmer")
MAX_NAME = 100


class RechnungFehler(Exception):
    """Fachlicher Fehler — der Text ist für die Anzeige gedacht."""


def lege_tabellen_an(cursor) -> None:
    """Tabellen anlegen, falls sie fehlen — einzeln, ohne ``executescript``."""
    for anweisung in TABELLEN_SQL.split(";"):
        if anweisung.strip():
            cursor.execute(anweisung)


# ---------------------------------------------------------------------------
# Angaben zum eigenen Betrieb
# ---------------------------------------------------------------------------
def angaben(conn: sqlite3.Connection) -> Dict[str, str]:
    werte = dict.fromkeys(ANGABEN, "")
    for name, wert in conn.execute("SELECT name, wert FROM rechnung_einstellung"):
        if name in werte:
            werte[name] = wert
    return werte


def speichere_angaben(conn: sqlite3.Connection, name: str, steuernummer: str,
                      ust_id: str, kleinunternehmer: bool) -> None:
    """Angaben prüfen und speichern. Bei einem Fehler wird nichts geschrieben."""
    name = " ".join((name or "").split())
    steuernummer = (steuernummer or "").strip()
    ust_id = re.sub(r"\s+", "", ust_id or "").upper()
    if not name:
        raise RechnungFehler("Bitte den vollständigen Namen der GbR eintragen.")
    if len(name) > MAX_NAME:
        raise RechnungFehler(f"Der Name darf höchstens {MAX_NAME} Zeichen haben.")
    if steuernummer:
        ziffern = re.sub(r"[\s/]", "", steuernummer)
        if not re.fullmatch(r"[0-9]{10,13}", ziffern):
            raise RechnungFehler(
                "Die Steuernummer sieht nicht richtig aus: erwartet werden 10 bis "
                "13 Ziffern, Schrägstriche sind erlaubt.")
    if ust_id and not re.fullmatch(r"DE[0-9]{9}", ust_id):
        raise RechnungFehler(
            "Die USt-IdNr. sieht nicht richtig aus: erwartet wird DE und danach "
            "neun Ziffern.")
    if not steuernummer and not ust_id:
        raise RechnungFehler("Bitte die Steuernummer oder die USt-IdNr. eintragen.")
    werte = {"name": name, "steuernummer": steuernummer, "ust_id": ust_id,
             "kleinunternehmer": "1" if kleinunternehmer else "0"}
    conn.executemany(
        "INSERT INTO rechnung_einstellung (name, wert) VALUES (?, ?) "
        "ON CONFLICT(name) DO UPDATE SET wert = excluded.wert", werte.items())
    conn.commit()


def fehlende_angaben(werte: Dict[str, str]) -> List[str]:
    """Was noch fehlt, bevor eine Rechnung entstehen darf."""
    fehlt = []
    if not werte.get("name"):
        fehlt.append("Der vollständige Name der GbR fehlt.")
    if not werte.get("steuernummer") and not werte.get("ust_id"):
        fehlt.append("Steuernummer oder USt-IdNr. fehlt.")
    if werte.get("kleinunternehmer") != "1":
        fehlt.append("Es ist nicht bestätigt, dass ihr Kleinunternehmer nach "
                     "§ 19 UStG seid. Rechnungen mit Umsatzsteuer kann dieses "
                     "Programm nicht ausstellen.")
    return fehlt


# ---------------------------------------------------------------------------
# Bestellung lesen und prüfen
# ---------------------------------------------------------------------------
def euro(cent: int) -> str:
    vorzeichen = "-" if cent < 0 else ""
    cent = abs(int(cent))
    return f"{vorzeichen}{cent // 100},{cent % 100:02d} €"


def _cent(wert) -> Optional[int]:
    return None if wert is None else round(float(wert) * 100)


def _datum(*kandidaten) -> Optional[date]:
    for wert in kandidaten:
        try:
            return date.fromisoformat((wert or "")[:10])
        except ValueError:
            continue
    return None


def vorgang(conn: sqlite3.Connection, order_id: int) -> Optional[Dict]:
    """Was auf die Rechnung käme — samt Hindernissen und Warnungen.

    ``fehler`` verhindert das Ausstellen. ``warnung`` nicht, muss aber
    ausdrücklich bestätigt werden: ob die Summe trotz Abweichung stimmt, weiß
    nur der Mensch.
    """
    conn.row_factory = sqlite3.Row
    order = conn.execute(
        "SELECT id, order_number, buyer_name, address, print_language, "
        "email_date, date_received, quelle, amount_versand, amount_gesamt "
        "FROM orders WHERE id = ?", (order_id,)).fetchone()
    if order is None:
        return None
    zeilen = positionen_modul.positionen(conn, order_id, nur_gelieferte=True)
    cardmarket = (order["quelle"] or "cardmarket") == "cardmarket"
    fehler: List[str] = []

    if not zeilen:
        fehler.append("Die Bestellung hat keine gelieferten Positionen.")
    ohne_preis = [z for z in zeilen if z["unit_price"] is None]
    if ohne_preis:
        fehler.append("Ohne Preis lässt sich keine Rechnung schreiben: "
                      + ", ".join(z["card_name"] for z in ohne_preis) + ".")
    versand = _cent(order["amount_versand"])
    if versand is None:
        if cardmarket:
            fehler.append("Die Versandkosten sind nicht bekannt. Sie lassen sich "
                          "unter Bestellungen → Beträge nachlesen eintragen.")
        versand = 0
    if not (order["order_number"] or "").strip():
        fehler.append("Die Bestellnummer fehlt.")
    bestelldatum = _datum(order["email_date"], order["date_received"])
    if bestelldatum is None:
        fehler.append("Das Bestelldatum ist nicht lesbar.")

    warenwert = sum((_cent(z["unit_price"]) or 0) * (z["quantity"] or 1)
                    for z in zeilen)
    gesamt = warenwert + versand
    warnung = None
    laut_bestellung = _cent(order["amount_gesamt"])
    if laut_bestellung is not None and not fehler:
        erwartet = laut_bestellung - positionen_modul.erstattung_cent(conn, order_id)
        if erwartet != gesamt:
            warnung = (f"Positionen und Versand ergeben {euro(gesamt)}, laut "
                       f"Bestellung wären es {euro(erwartet)}. Bitte prüfen, was "
                       f"der Käufer wirklich bezahlt hat.")

    adresse = (order["address"] or "").strip()
    return {
        "order_id": order["id"], "order_number": order["order_number"] or "",
        "buyer_name": order["buyer_name"] or "", "adresse": adresse,
        "sprache": order["print_language"] or detect_language(_zeilen(adresse)),
        "cardmarket": cardmarket, "bestelldatum": bestelldatum,
        "positionen": zeilen, "warenwert_cent": warenwert,
        "versand_cent": versand, "gesamt_cent": gesamt,
        "fehler": fehler, "warnung": warnung, "ohne_preis": ohne_preis,
    }


def trage_preise_nach(conn: sqlite3.Connection, order_id: int,
                      preise: Dict[int, str]) -> int:
    """Fehlende Einzelpreise alter Bestellungen von Hand ergänzen.

    Früher eingelesene Bestellungen haben keine Preise je Position. Gefüllt
    werden **nur leere** Felder; ein vorhandener Preis wird nie überschrieben.
    """
    werte = []
    for item_id, roh in preise.items():
        try:
            cent = parse_betrag(roh)
        except BetragFehler as exc:
            raise RechnungFehler(str(exc)) from None
        if cent is None:
            continue
        if cent < 0:
            raise RechnungFehler("Ein Preis darf nicht negativ sein.")
        werte.append((cent / 100, item_id, order_id))
    anzahl = conn.executemany(
        "UPDATE order_items SET unit_price = ? "
        "WHERE id = ? AND order_id = ? AND unit_price IS NULL", werte).rowcount
    conn.commit()
    return max(anzahl, 0)


def _zeilen(text: str) -> List[str]:
    return [z.strip() for z in (text or "").splitlines() if z.strip()]


# ---------------------------------------------------------------------------
# Gespeicherte Rechnungen lesen
# ---------------------------------------------------------------------------
_SPALTEN = ("r.id, r.nummer, r.order_id, r.order_number, r.buyer_name, "
            "r.empfaenger, r.ausgestellt_am, r.sprache, r.betrag_cent, "
            "r.ersetzt_id, r.erstellt_von, "
            "(SELECT n.nummer FROM rechnungen n WHERE n.ersetzt_id = r.id) "
            "AS ersetzt_durch")


def zu_bestellung(conn: sqlite3.Connection, order_id: int) -> List[Dict]:
    """Alle Rechnungen einer Bestellung, die gültige zuerst."""
    conn.row_factory = sqlite3.Row
    return [dict(z) for z in conn.execute(
        f"SELECT {_SPALTEN} FROM rechnungen r WHERE r.order_id = ? "
        "ORDER BY r.id DESC", (order_id,))]


def liste(conn: sqlite3.Connection, suche: str = "", limit: int = 25,
          offset: int = 0):
    """``(Anzahl, Rechnungen)``, neueste zuerst."""
    conn.row_factory = sqlite3.Row
    bedingung, werte = "", []
    if suche:
        bedingung = ("WHERE r.nummer LIKE ? OR COALESCE(r.order_number, '') LIKE ? "
                     "OR COALESCE(r.buyer_name, '') LIKE ? OR r.empfaenger LIKE ?")
        werte = [f"%{suche}%"] * 4
    anzahl = conn.execute(f"SELECT COUNT(*) FROM rechnungen r {bedingung}",
                          werte).fetchone()[0]
    return anzahl, [dict(z) for z in conn.execute(
        f"SELECT {_SPALTEN} FROM rechnungen r {bedingung} "
        "ORDER BY r.id DESC LIMIT ? OFFSET ?", werte + [limit, offset])]


def pdf(conn: sqlite3.Connection, rechnung_id: int):
    """``(Nummer, PDF)`` der gespeicherten Rechnung — oder ``None``."""
    zeile = conn.execute("SELECT nummer, pdf FROM rechnungen WHERE id = ?",
                         (rechnung_id,)).fetchone()
    return None if zeile is None else (zeile[0], bytes(zeile[1]))


# ---------------------------------------------------------------------------
# Ausstellen
# ---------------------------------------------------------------------------
def _pruefe_empfaenger(empfaenger: str) -> List[str]:
    zeilen = _zeilen(empfaenger)
    if len(zeilen) < 3:
        raise RechnungFehler(
            "Bitte Name, Straße und Ort des Rechnungsempfängers angeben — jede "
            "Angabe in einer eigenen Zeile.")
    return zeilen


def _zeichne(daten: Dict, betrieb: Dict[str, str], empfaenger: List[str],
             sprache: str, tag: date, nummer: str = "", ersetzt=None) -> bytes:
    return render_shipping_note(
        recipient_lines=empfaenger,
        order_number=daten["order_number"],
        positions=daten["positionen"],
        lang=sprache,
        date=tag,
        totals={"subtotal": daten["warenwert_cent"] / 100,
                "shipping": daten["versand_cent"] / 100,
                "total": daten["gesamt_cent"] / 100},
        rechnung={"nummer": nummer, "bestelldatum": daten["bestelldatum"],
                  "name": betrieb["name"],
                  # Ist eine USt-IdNr. da, bleibt die Steuernummer weg:
                  # verlangt ist nur eine von beiden.
                  "steuernummer": "" if betrieb["ust_id"] else betrieb["steuernummer"],
                  "ust_id": betrieb["ust_id"],
                  "cardmarket": daten["cardmarket"], "ersetzt": ersetzt},
    )


def _vorbereiten(conn, order_id, empfaenger, sprache):
    daten = vorgang(conn, order_id)
    if daten is None:
        raise RechnungFehler("Diese Bestellung gibt es nicht.")
    betrieb = angaben(conn)
    hindernisse = fehlende_angaben(betrieb) + daten["fehler"]
    if hindernisse:
        raise RechnungFehler(" ".join(hindernisse))
    if sprache not in ("de", "en"):
        raise RechnungFehler("Ungültige Sprache.")
    return daten, betrieb, _pruefe_empfaenger(empfaenger)


def entwurf(conn: sqlite3.Connection, order_id: int, empfaenger: str,
            sprache: str, heute: Optional[date] = None) -> bytes:
    """Vorschau ohne Nummer. Es wird nichts gespeichert."""
    daten, betrieb, zeilen = _vorbereiten(conn, order_id, empfaenger, sprache)
    bisher = zu_bestellung(conn, order_id)
    ersetzt = ((bisher[0]["nummer"], _datum(bisher[0]["ausgestellt_am"]))
               if bisher else None)
    return _zeichne(daten, betrieb, zeilen, sprache, heute or date.today(),
                    ersetzt=ersetzt)


def _naechste_nummer(conn: sqlite3.Connection, jahr: int) -> str:
    praefix = f"RE-{jahr}-"
    hoechste = conn.execute(
        "SELECT MAX(CAST(substr(nummer, ?) AS INTEGER)) FROM rechnungen "
        "WHERE nummer LIKE ?", (len(praefix) + 1, praefix + "%")).fetchone()[0]
    return f"{praefix}{(hoechste or 0) + 1:04d}"


def stelle_aus(conn: sqlite3.Connection, order_id: int, empfaenger: str,
               sprache: str, benutzer: str = "",
               ersetzt_id: Optional[int] = None,
               summe_bestaetigt: bool = False,
               heute: Optional[date] = None) -> Dict:
    """Rechnung ausstellen und das fertige PDF speichern.

    ``ersetzt_id`` ist bei einer Berichtigung die bisher gültige Rechnung.
    Kommt dasselbe Formular zweimal an (Doppelklick), entsteht keine zweite
    Rechnung: gibt es schon eine und ist sie nicht die genannte, wird abgelehnt.
    """
    tag = heute or date.today()
    # Schreibsperre vor dem Lesen: Nummer und Prüfung gehören zusammen.
    conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    try:
        daten, betrieb, zeilen = _vorbereiten(conn, order_id, empfaenger, sprache)
        if daten["warnung"] and not summe_bestaetigt:
            raise RechnungFehler(
                daten["warnung"] + " Wenn der Betrag stimmt, bitte das Häkchen "
                "dazu setzen.")
        bisher = zu_bestellung(conn, order_id)
        gueltig = bisher[0] if bisher else None
        if gueltig and gueltig["id"] != ersetzt_id:
            raise RechnungFehler(
                f"Zu dieser Bestellung gibt es schon die Rechnung "
                f"{gueltig['nummer']}.")
        if ersetzt_id is not None and gueltig is None:
            raise RechnungFehler("Es gibt keine Rechnung, die berichtigt werden "
                                 "könnte.")
        nummer = _naechste_nummer(conn, tag.year)
        ersetzt = ((gueltig["nummer"], _datum(gueltig["ausgestellt_am"]))
                   if gueltig else None)
        dokument = _zeichne(daten, betrieb, zeilen, sprache, tag, nummer, ersetzt)
        cursor = conn.execute(
            "INSERT INTO rechnungen (nummer, order_id, order_number, buyer_name, "
            "empfaenger, ausgestellt_am, sprache, betrag_cent, ersetzt_id, pdf, "
            "erstellt_von, erstellt_am) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (nummer, order_id, daten["order_number"], daten["buyer_name"],
             "\n".join(zeilen), tag.isoformat(), sprache, daten["gesamt_cent"],
             gueltig["id"] if gueltig else None, dokument, benutzer,
             datetime.now().isoformat(timespec="seconds")))
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return {"id": cursor.lastrowid, "nummer": nummer}
