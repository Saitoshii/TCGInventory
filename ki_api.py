"""KI-Schnittstelle des Inventars: ``/api/ki/…``.

Neben der Lese-API für die Buchhaltung (``api_v1``, unverändert) und mit
**eigenem** Schlüssel. Werkzeuge in ``ki_werkzeuge``, Protokolle und
Schlüsselprüfung in ``ki_kern``. Einrichtung: ``docs/KI_API.md``.

Die Werkzeuge bekommen eine schreibgeschützte Verbindung (``mode=ro``) — selbst
ein Fehler in einem Werkzeug kann so nichts im Bestand verändern. Geschrieben
wird allein das Zugriffsprotokoll und der Zeitpunkt der letzten Nutzung eines
Schlüssels, über eine eigene Verbindung.
"""

from __future__ import annotations

import sqlite3

from . import ki_kern
from .ki_werkzeuge import register


def _datei() -> str:
    from TCGInventory import DB_FILE        # zur Laufzeit: Tests setzen sie um
    return DB_FILE


def lese_verbindung() -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{_datei()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def schreib_verbindung() -> sqlite3.Connection:
    conn = sqlite3.connect(_datei(), timeout=5)
    return conn


ki_api = ki_kern.erzeuge_blueprint(register, lese_verbindung, schreib_verbindung)
