"""Einsortieren: wohin die eben aufgenommenen Karten gehören.

Nach dem Einscannen liegt ein Stapel Karten auf dem Tisch, und das System hat
jeder einen Platz gegeben — oder sie zu einer vorhandenen Karte gelegt. Bisher
stand das nirgends: nach „Alle übernehmen" kam einfach die Kartenliste.

Jede Übernahme wird hier als **Einsortier-Liste** festgehalten:

* je Karte das Ziel — Ordner, Seite, Platz (oder bei Produkten der Standort);
* ob sie in ein **neues Fach** kommt oder **zu vorhandenen** Exemplaren;
* in der Reihenfolge der Datei, also so, wie gescannt wurde — der Stapel lässt
  sich von oben nach unten abarbeiten. Wahlweise nach Ordner und Seite.

Beim Einsortieren wird abgehakt. Einzeln hinzugefügte Karten sammeln sich je
Tag und Person in einer eigenen Liste.
"""

from __future__ import annotations

import re
import sqlite3
import uuid
from datetime import datetime
from typing import Dict, List, Optional

_PLATZ = re.compile(r"O(\d+)-S(\d+)-P(\d+)")

#: So viele Listen zeigt die Übersicht höchstens.
UEBERSICHT_GRENZE = 30


def _jetzt() -> str:
    return datetime.now().isoformat(timespec="seconds")


def neue_liste(conn: sqlite3.Connection, titel: str, benutzer: str = "") -> str:
    """Eine neue Einsortier-Liste anlegen; gibt ihre Kennung zurück."""
    kennung = datetime.now().strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6]
    conn.execute(
        "INSERT INTO einsortier_listen (id, titel, angelegt_am, benutzer) "
        "VALUES (?, ?, ?, ?)", (kennung, titel, _jetzt(), benutzer))
    conn.commit()
    return kennung


def liste_fuer_einzelne(conn: sqlite3.Connection, benutzer: str = "") -> str:
    """Die Liste für einzeln hinzugefügte Karten — eine je Tag und Person."""
    heute = datetime.now().strftime("%Y-%m-%d")
    titel = f"Einzeln hinzugefügt am {datetime.now().strftime('%d.%m.%Y')}"
    zeile = conn.execute(
        "SELECT id FROM einsortier_listen WHERE art = 'einzeln' "
        "AND substr(angelegt_am, 1, 10) = ? AND COALESCE(benutzer, '') = ? "
        "ORDER BY angelegt_am DESC LIMIT 1", (heute, benutzer or "")).fetchone()
    if zeile:
        return zeile[0]
    kennung = neue_liste(conn, titel, benutzer)
    conn.execute("UPDATE einsortier_listen SET art = 'einzeln' WHERE id = ?",
                 (kennung,))
    conn.commit()
    return kennung


def vermerken(conn: sqlite3.Connection, liste: str, card_id: int, menge: int,
              neu: bool) -> Optional[Dict]:
    """Eine übernommene Karte mit ihrem Ziel in die Liste schreiben.

    Gelesen wird die Karte **nach** der Übernahme: Platz und Menge sind dann
    die, die jetzt gelten. Gibt den Eintrag zurück (für eine Meldung).
    """
    conn.row_factory = sqlite3.Row
    karte = conn.execute(
        "SELECT c.id, c.name, c.set_code, c.collector_number, c.language, c.foil, "
        "       c.condition, c.item_type, c.image_url, c.storage_code, "
        "       c.location_hint, c.quantity, c.folder_id, f.name AS ordner "
        "FROM cards c LEFT JOIN folders f ON f.id = c.folder_id WHERE c.id = ?",
        (card_id,)).fetchone()
    if karte is None:
        return None
    reihenfolge = conn.execute(
        "SELECT COALESCE(MAX(reihenfolge), 0) + 1 FROM einsortieren WHERE liste = ?",
        (liste,)).fetchone()[0]
    conn.execute(
        "INSERT INTO einsortieren (liste, reihenfolge, card_id, name, set_code, "
        "collector_number, language, foil, condition, item_type, image_url, "
        "storage_code, location_hint, ordner, menge, bestand_danach, neu, angelegt_am) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (liste, reihenfolge, karte["id"], karte["name"], karte["set_code"],
         karte["collector_number"], karte["language"], int(bool(karte["foil"])),
         karte["condition"], karte["item_type"] or "card", karte["image_url"],
         karte["storage_code"], karte["location_hint"], karte["ordner"],
         int(menge or 1), karte["quantity"], 1 if neu else 0, _jetzt()))
    conn.commit()
    return dict(karte)


def plaetze_nachtragen(conn: sqlite3.Connection, vergeben: List, titel: str,
                       benutzer: str = "") -> Optional[str]:
    """Nachträglich vergebene Plätze in die Einsortier-Listen eintragen.

    Steht die Karte schon offen und ohne Platz in einer Liste (etwa aus dem
    Import, bei dem der Ordner voll war), bekommt dieser Eintrag den Platz.
    Für alle übrigen entsteht eine neue Liste mit ``titel``.

    Gibt die Liste zurück, in der jetzt alles steht — die neue, oder die eine
    vorhandene, wenn alle Karten dort standen; sonst ``None``.
    """
    ohne_eintrag: List[int] = []
    listen = set()
    for card_id, code in vergeben:
        zeilen = conn.execute(
            "SELECT id, liste FROM einsortieren WHERE card_id = ? "
            "AND erledigt_am IS NULL AND COALESCE(storage_code, '') = ''",
            (card_id,)).fetchall()
        if not zeilen:
            ohne_eintrag.append(card_id)
            continue
        ordner = conn.execute(
            "SELECT f.name FROM cards c LEFT JOIN folders f ON f.id = c.folder_id "
            "WHERE c.id = ?", (card_id,)).fetchone()
        for eintrag_id, liste in zeilen:
            conn.execute("UPDATE einsortieren SET storage_code = ?, ordner = ?, neu = 1 "
                         "WHERE id = ?", (code, ordner[0] if ordner else None, eintrag_id))
            listen.add(liste)
    conn.commit()
    if ohne_eintrag:
        neue = neue_liste(conn, titel, benutzer)
        for card_id in ohne_eintrag:
            menge = conn.execute("SELECT quantity FROM cards WHERE id = ?",
                                 (card_id,)).fetchone()
            vermerken(conn, neue, card_id, menge[0] if menge else 1, True)
        return neue
    return listen.pop() if len(listen) == 1 else None


def ziel_text(storage_code: Optional[str], location_hint: Optional[str] = None,
              ordner: Optional[str] = None) -> str:
    """„Ordner „Star Trek", Seite 3, Platz 4" — oder der Standort, oder ``""``."""
    treffer = _PLATZ.fullmatch((storage_code or "").strip())
    if treffer:
        name = f"„{ordner}“" if ordner else f"Nr. {int(treffer.group(1))}"
        return (f"Ordner {name}, Seite {int(treffer.group(2))}, "
                f"Platz {int(treffer.group(3))} ({storage_code})")
    if storage_code:
        return storage_code
    if location_hint:
        return f"Standort: {location_hint}"
    return ""


def _platz_schluessel(eintrag: Dict):
    treffer = _PLATZ.fullmatch((eintrag.get("storage_code") or "").strip())
    if not treffer:
        return (1, 0, 0, 0, eintrag["reihenfolge"])        # ohne Platz ans Ende
    return (0,) + tuple(int(t) for t in treffer.groups()) + (eintrag["reihenfolge"],)


def lesen(conn: sqlite3.Connection, liste: str, sortierung: str = "scan") -> Optional[Dict]:
    """Eine Liste mit ihren Einträgen.

    ``sortierung``: ``scan`` (Reihenfolge der Übernahme) oder ``ordner``
    (Ordner, Seite, Platz). Bei ``ordner`` sind die Einträge zusätzlich nach
    Ordner und Seite gruppiert (``gruppen``).
    """
    conn.row_factory = sqlite3.Row
    kopf = conn.execute("SELECT * FROM einsortier_listen WHERE id = ?",
                        (liste,)).fetchone()
    if kopf is None:
        return None
    eintraege = [dict(z) for z in conn.execute(
        "SELECT * FROM einsortieren WHERE liste = ? ORDER BY reihenfolge", (liste,))]
    for e in eintraege:
        treffer = _PLATZ.fullmatch((e["storage_code"] or "").strip())
        e["ordner_id"] = int(treffer.group(1)) if treffer else None
        e["seite"] = int(treffer.group(2)) if treffer else None
        e["platz"] = int(treffer.group(3)) if treffer else None
        e["ziel"] = ziel_text(e["storage_code"], e["location_hint"], e["ordner"])
    if sortierung == "ordner":
        eintraege.sort(key=_platz_schluessel)
    gruppen: List[Dict] = []
    for e in eintraege:
        schluessel = (e["ordner_id"], e["seite"])
        if not gruppen or gruppen[-1]["schluessel"] != schluessel:
            gruppen.append({"schluessel": schluessel, "ordner_id": e["ordner_id"],
                            "ordner": e["ordner"], "seite": e["seite"], "eintraege": []})
        gruppen[-1]["eintraege"].append(e)
    stueck = sum(e["menge"] for e in eintraege)
    return {
        "id": kopf["id"], "titel": kopf["titel"], "angelegt_am": kopf["angelegt_am"],
        "benutzer": kopf["benutzer"], "eintraege": eintraege, "gruppen": gruppen,
        "summe": {
            "eintraege": len(eintraege), "stueck": stueck,
            "neu": sum(1 for e in eintraege if e["neu"] and e["storage_code"]),
            "dazu": sum(1 for e in eintraege if not e["neu"]),
            "ohne_platz": sum(1 for e in eintraege
                              if not e["storage_code"] and e["item_type"] == "card"),
            "erledigt": sum(1 for e in eintraege if e["erledigt_am"]),
        },
    }


def uebersicht(conn: sqlite3.Connection) -> List[Dict]:
    """Die letzten Listen, offene zuerst."""
    conn.row_factory = sqlite3.Row
    zeilen = conn.execute(
        "SELECT l.id, l.titel, l.angelegt_am, l.benutzer, "
        "       COUNT(e.id) AS eintraege, COALESCE(SUM(e.menge), 0) AS stueck, "
        "       SUM(CASE WHEN e.erledigt_am IS NULL THEN 1 ELSE 0 END) AS offen "
        "FROM einsortier_listen l LEFT JOIN einsortieren e ON e.liste = l.id "
        "GROUP BY l.id HAVING COUNT(e.id) > 0 "
        "ORDER BY (offen > 0) DESC, l.angelegt_am DESC LIMIT ?",
        (UEBERSICHT_GRENZE,)).fetchall()
    return [dict(z) for z in zeilen]


def offen_gesamt(conn: sqlite3.Connection) -> int:
    """Wie viele Karten noch einsortiert werden müssen (für das Menü)."""
    try:
        return conn.execute(
            "SELECT COUNT(*) FROM einsortieren WHERE erledigt_am IS NULL").fetchone()[0]
    except sqlite3.Error:
        return 0


def abhaken(conn: sqlite3.Connection, eintrag_id: int, erledigt: bool) -> bool:
    """Einen Eintrag als einsortiert (oder wieder offen) markieren."""
    geaendert = conn.execute(
        "UPDATE einsortieren SET erledigt_am = ? WHERE id = ?",
        (_jetzt() if erledigt else None, eintrag_id)).rowcount
    conn.commit()
    return bool(geaendert)


def alle_abhaken(conn: sqlite3.Connection, liste: str) -> int:
    geaendert = conn.execute(
        "UPDATE einsortieren SET erledigt_am = ? WHERE liste = ? AND erledigt_am IS NULL",
        (_jetzt(), liste)).rowcount
    conn.commit()
    return geaendert


def seiten_mit_offenen(conn: sqlite3.Connection, liste: str, ordner_id: int) -> set:
    """Seiten dieses Ordners, auf die aus der Liste noch etwas gehört."""
    praefix = f"O{int(ordner_id):02d}-"
    seiten = set()
    for (code,) in conn.execute(
            "SELECT storage_code FROM einsortieren WHERE liste = ? "
            "AND erledigt_am IS NULL AND storage_code LIKE ?", (liste, praefix + "%")):
        treffer = _PLATZ.fullmatch((code or "").strip())
        if treffer and int(treffer.group(1)) == int(ordner_id):
            seiten.add(int(treffer.group(2)))
    return seiten


def seiten_text(seiten) -> str:
    """``{1, 2, 3, 7}`` → ``"1–3, 7"``."""
    zahlen = sorted(set(int(s) for s in seiten))
    teile, start = [], None
    for i, zahl in enumerate(zahlen):
        if start is None:
            start = zahl
        if i + 1 == len(zahlen) or zahlen[i + 1] != zahl + 1:
            teile.append(str(start) if start == zahl else f"{start}–{zahl}")
            start = None
    return ", ".join(teile)


def offen_im_ordner(conn: sqlite3.Connection, liste: str, ordner_id: int) -> Dict[int, int]:
    """Noch nicht einsortierte Karten dieser Liste in diesem Ordner: Karte → Menge."""
    ergebnis: Dict[int, int] = {}
    praefix = f"O{int(ordner_id):02d}-"
    for card_id, menge in conn.execute(
            "SELECT card_id, menge FROM einsortieren WHERE liste = ? "
            "AND erledigt_am IS NULL AND storage_code LIKE ?", (liste, praefix + "%")):
        if card_id is not None:
            ergebnis[card_id] = ergebnis.get(card_id, 0) + (menge or 0)
    return ergebnis
