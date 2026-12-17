"""Kern der KI-Schnittstelle: Schlüssel, Protokoll, Werkzeuge, OpenAPI, MCP.

Eine lokal laufende KI (im Heimnetz, nicht in der Cloud) soll Fragen zum
Geschäft beantworten können. Dafür gibt es **eine** Sammlung von Werkzeugen
und **zwei** Zugänge dazu:

* REST mit OpenAPI-Beschreibung — so binden z. B. Open WebUI und andere
  „Tool-Server"-fähige Programme die Werkzeuge ein.
* MCP (Model Context Protocol) über Streamable HTTP, zustandslos — für
  Programme wie LM Studio, AnythingLLM oder neuere Open-WebUI-Versionen.

Beide Wege rufen dieselben Funktionen auf. Es gibt keine zweite Logik.

Diese Datei ist bewusst unabhängig von der jeweiligen Anwendung gehalten: sie
kennt weder Karten noch Buchungen. Dieselbe Datei liegt in der Buchhaltung
(``buchhaltung/ki_kern.py``); wer hier etwas ändert, prüft dort mit.

Sicherheit
----------
* Standardmäßig aus. Der Zugang wird in der Oberfläche eingeschaltet, und
  ohne gültigen, nicht widerrufenen KI-Schlüssel antwortet keine Abfrage.
* Ein Schlüssel wird nur einmal angezeigt. Gespeichert wird allein seine
  SHA-256-Prüfsumme; verglichen wird zeitkonstant (``hmac.compare_digest``).
  Ein zufälliger Schlüssel mit 256 Bit braucht kein langsames
  Passwortverfahren — erraten lässt er sich ohnehin nicht.
* Rechte sind von Anfang an getrennt: ``lesen`` jetzt, ``schreiben`` erst
  später und einzeln. Ein Werkzeug, das schreibt, erscheint für einen
  Schlüssel ohne dieses Recht gar nicht erst in der Liste.
* Jeder Zugriff wird protokolliert — wann, welcher Schlüssel, welches
  Werkzeug, mit welchem Ausgang. **Keine** Inhalte, keine Argumente.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

# ---------------------------------------------------------------------------
# Einstellungen und Grenzen
# ---------------------------------------------------------------------------

#: Bekannte Rechte. ``schreiben`` ist vorbereitet, aber noch nicht vergebbar.
RECHTE = ("lesen", "schreiben")
#: Rechte, die in der Oberfläche heute vergeben werden können.
VERGEBBARE_RECHTE = ("lesen",)

#: Vorsilbe jedes Schlüssels — daran erkennt man ihn in einer Konfiguration.
SCHLUESSEL_VORSILBE = "kiz_"

#: So viele Protokolleinträge bleiben stehen; ältere fallen weg. Das
#: Protokoll ist ein Zugriffsnachweis, keine Aufzeichnung über Jahre — und
#: der Pi hat begrenzten Platz.
PROTOKOLL_GRENZE = 5000

#: Eine Antwort, die größer ist, überfordert ein kleines lokales Modell.
#: Statt sie abzuschneiden (und so still Daten zu verlieren), gibt es eine
#: klare Fehlermeldung mit der Bitte, enger zu filtern.
ANTWORT_GRENZE_ZEICHEN = 60_000

#: Höchstzahl an Einträgen je Seite, für alle Listen-Werkzeuge gleich.
SEITE_HOECHSTENS = 50
SEITE_STANDARD = 20


def jetzt() -> str:
    return datetime.now().isoformat(timespec="seconds")


# ---------------------------------------------------------------------------
# Tabellen
# ---------------------------------------------------------------------------
TABELLEN_SQL = """
CREATE TABLE IF NOT EXISTS ki_schluessel (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    name            TEXT NOT NULL,
    kennung         TEXT NOT NULL UNIQUE,
    hash            TEXT NOT NULL,
    rechte          TEXT NOT NULL DEFAULT 'lesen',
    angelegt_am     TEXT NOT NULL,
    angelegt_von    TEXT,
    zuletzt_benutzt TEXT,
    widerrufen_am   TEXT,
    widerrufen_von  TEXT
);
CREATE TABLE IF NOT EXISTS ki_zugriff (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    zeitpunkt     TEXT NOT NULL,
    schluessel_id INTEGER,
    weg           TEXT NOT NULL,
    werkzeug      TEXT,
    ergebnis      TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS ki_einstellung (
    name TEXT PRIMARY KEY,
    wert TEXT NOT NULL
);
"""


def lege_tabellen_an(cursor) -> None:
    """Tabellen anlegen, falls sie fehlen — einzeln, ohne ``executescript``.

    ``executescript`` schlösse eine laufende Transaktion vorzeitig ab; die
    Einrichtung der Datenbank soll aber in einem Zug durchlaufen.
    """
    for anweisung in TABELLEN_SQL.split(";"):
        if anweisung.strip():
            cursor.execute(anweisung)


# ---------------------------------------------------------------------------
# Einstellungen
# ---------------------------------------------------------------------------
def einstellung(conn: sqlite3.Connection, name: str, standard: str = "0") -> str:
    try:
        zeile = conn.execute("SELECT wert FROM ki_einstellung WHERE name = ?",
                             (name,)).fetchone()
    except sqlite3.OperationalError:            # Tabelle fehlt: alles aus
        return standard
    return zeile[0] if zeile else standard


def setze_einstellung(conn: sqlite3.Connection, name: str, wert: str) -> None:
    conn.execute("INSERT INTO ki_einstellung (name, wert) VALUES (?, ?) "
                 "ON CONFLICT(name) DO UPDATE SET wert = excluded.wert",
                 (name, str(wert)))
    conn.commit()


def ist_aktiv(conn: sqlite3.Connection) -> bool:
    return einstellung(conn, "aktiv") == "1"


# ---------------------------------------------------------------------------
# Schlüssel
# ---------------------------------------------------------------------------
def _hash(schluessel: str) -> str:
    return hashlib.sha256(schluessel.encode("utf-8")).hexdigest()


def erzeuge_schluessel(conn: sqlite3.Connection, name: str,
                       rechte: Iterable[str] = ("lesen",),
                       von: str = "") -> Tuple[int, str]:
    """Neuen Schlüssel anlegen. Gibt (id, Klartext) zurück.

    Der Klartext wird **nur hier** zurückgegeben und nirgends gespeichert.
    """
    rechte = sorted(set(rechte))
    for recht in rechte:
        if recht not in VERGEBBARE_RECHTE:
            raise ValueError(f"Das Recht „{recht}“ kann noch nicht vergeben werden.")
    if not rechte:
        raise ValueError("Ein Schlüssel braucht mindestens ein Recht.")
    name = (name or "").strip()[:80] or "KI"
    kennung = SCHLUESSEL_VORSILBE + secrets.token_hex(4)
    klartext = f"{kennung}_{secrets.token_urlsafe(32)}"
    cur = conn.execute(
        "INSERT INTO ki_schluessel (name, kennung, hash, rechte, angelegt_am, "
        "angelegt_von) VALUES (?, ?, ?, ?, ?, ?)",
        (name, kennung, _hash(klartext), ",".join(rechte), jetzt(), von or None))
    conn.commit()
    return cur.lastrowid, klartext


def widerrufe(conn: sqlite3.Connection, schluessel_id: int, von: str = "") -> bool:
    cur = conn.execute(
        "UPDATE ki_schluessel SET widerrufen_am = ?, widerrufen_von = ? "
        "WHERE id = ? AND widerrufen_am IS NULL",
        (jetzt(), von or None, schluessel_id))
    conn.commit()
    return cur.rowcount == 1


def schluessel_liste(conn: sqlite3.Connection) -> List[Dict]:
    """Alle Schlüssel für die Anzeige — ohne Prüfsumme."""
    return [dict(zip(("id", "name", "kennung", "rechte", "angelegt_am",
                      "angelegt_von", "zuletzt_benutzt", "widerrufen_am"), z))
            for z in conn.execute(
                "SELECT id, name, kennung, rechte, angelegt_am, angelegt_von, "
                "zuletzt_benutzt, widerrufen_am FROM ki_schluessel "
                "ORDER BY widerrufen_am IS NOT NULL, id DESC")]


@dataclass
class Zugang:
    """Ein geprüfter Schlüssel."""
    schluessel_id: int
    name: str
    rechte: frozenset

    def darf(self, recht: str) -> bool:
        return recht in self.rechte


def pruefe_schluessel(conn: sqlite3.Connection, klartext: str) -> Optional[Zugang]:
    """Gültigen, nicht widerrufenen Schlüssel finden — sonst ``None``."""
    klartext = (klartext or "").strip()
    if not klartext.startswith(SCHLUESSEL_VORSILBE):
        return None
    kennung = klartext[:len(SCHLUESSEL_VORSILBE) + 8]
    try:
        zeile = conn.execute(
            "SELECT id, name, hash, rechte, widerrufen_am FROM ki_schluessel "
            "WHERE kennung = ?", (kennung,)).fetchone()
    except sqlite3.OperationalError:
        return None
    # Auch ohne Treffer einmal vergleichen: die Antwortzeit verrät dann
    # nicht, ob es die Kennung gibt.
    erwartet = zeile[2] if zeile else "0" * 64
    passt = hmac.compare_digest(_hash(klartext), erwartet)
    if not zeile or not passt or zeile[4]:
        return None
    return Zugang(zeile[0], zeile[1], frozenset(
        r for r in (zeile[3] or "").split(",") if r in RECHTE))


def schluessel_aus_kopf(kopf: Optional[str]) -> str:
    kopf = kopf or ""
    return kopf[7:].strip() if kopf[:7].lower() == "bearer " else ""


# ---------------------------------------------------------------------------
# Protokoll
# ---------------------------------------------------------------------------
def protokolliere(conn: sqlite3.Connection, weg: str, werkzeug: Optional[str],
                  ergebnis: str, schluessel_id: Optional[int] = None) -> None:
    """Einen Zugriff festhalten — ohne Inhalte und ohne Argumente."""
    try:
        zeit = jetzt()
        conn.execute(
            "INSERT INTO ki_zugriff (zeitpunkt, schluessel_id, weg, werkzeug, "
            "ergebnis) VALUES (?, ?, ?, ?, ?)",
            (zeit, schluessel_id, weg, (werkzeug or "")[:80] or None, ergebnis))
        if schluessel_id:
            conn.execute("UPDATE ki_schluessel SET zuletzt_benutzt = ? WHERE id = ?",
                         (zeit, schluessel_id))
        conn.execute("DELETE FROM ki_zugriff WHERE id <= "
                     "(SELECT MAX(id) FROM ki_zugriff) - ?", (PROTOKOLL_GRENZE,))
        conn.commit()
    except sqlite3.Error:
        # Ein volles oder gesperrtes Protokoll darf die Antwort nicht
        # verhindern — aber es soll auch nichts anderes kaputtmachen.
        pass


def letzte_zugriffe(conn: sqlite3.Connection, anzahl: int = 30) -> List[Dict]:
    return [dict(zip(("zeitpunkt", "schluessel", "weg", "werkzeug", "ergebnis"), z))
            for z in conn.execute(
                "SELECT z.zeitpunkt, COALESCE(s.name, '—'), z.weg, z.werkzeug, "
                "z.ergebnis FROM ki_zugriff z "
                "LEFT JOIN ki_schluessel s ON s.id = z.schluessel_id "
                "ORDER BY z.id DESC LIMIT ?", (anzahl,))]


# ---------------------------------------------------------------------------
# Werkzeuge
# ---------------------------------------------------------------------------
class WerkzeugFehler(Exception):
    """Ein Werkzeug kann die Frage nicht beantworten (z. B. nichts gefunden).

    Die Meldung geht an die KI zurück und soll ihr helfen, es anders zu
    versuchen — deshalb in ganzen Sätzen.
    """


@dataclass
class Werkzeug:
    name: str
    titel: str
    beschreibung: str
    funktion: Callable[..., Any]
    parameter: Dict[str, Dict] = field(default_factory=dict)
    pflicht: Tuple[str, ...] = ()
    recht: str = "lesen"

    def eingabe_schema(self) -> Dict:
        schema: Dict[str, Any] = {"type": "object", "properties": self.parameter,
                                  "additionalProperties": False}
        if self.pflicht:
            schema["required"] = list(self.pflicht)
        return schema


def seiten_parameter(standard: int = SEITE_STANDARD) -> Dict[str, Dict]:
    """``limit`` und ``seite`` — für alle Listen gleich."""
    return {
        "limit": {"type": "integer", "minimum": 1, "maximum": SEITE_HOECHSTENS,
                  "default": standard,
                  "description": f"Wie viele Einträge höchstens (1–{SEITE_HOECHSTENS})."},
        "seite": {"type": "integer", "minimum": 1, "default": 1,
                  "description": "Welche Seite der Ergebnisse (ab 1)."},
    }


def pruefe_argumente(werkzeug: Werkzeug, argumente: Any) -> Dict[str, Any]:
    """Argumente gegen das Schema prüfen und Vorgaben einsetzen.

    Bewusst schlicht — nur was die Werkzeuge hier brauchen: Text, ganze Zahl,
    Ja/Nein, Auswahl, Grenzen. Fehler werden als Satz gemeldet, damit das
    Modell den Aufruf verbessern kann.
    """
    if argumente is None:
        argumente = {}
    if not isinstance(argumente, dict):
        raise WerkzeugFehler("Die Argumente müssen ein JSON-Objekt sein.")
    unbekannt = sorted(set(argumente) - set(werkzeug.parameter))
    if unbekannt:
        erlaubt = ", ".join(werkzeug.parameter) or "keine"
        raise WerkzeugFehler(f"Unbekannte Argumente: {', '.join(unbekannt)}. "
                             f"Erlaubt sind: {erlaubt}.")
    ergebnis: Dict[str, Any] = {}
    for name, schema in werkzeug.parameter.items():
        if name not in argumente or argumente[name] is None or argumente[name] == "":
            if name in werkzeug.pflicht:
                raise WerkzeugFehler(f"Das Argument „{name}“ fehlt.")
            if "default" in schema:
                ergebnis[name] = schema["default"]
            continue
        wert = argumente[name]
        typ = schema.get("type")
        if typ == "integer":
            # Kleine Modelle schicken Zahlen gern als Text ("5").
            if isinstance(wert, str) and wert.strip().lstrip("-").isdigit():
                wert = int(wert.strip())
            if isinstance(wert, float) and wert.is_integer():
                wert = int(wert)
            if isinstance(wert, bool) or not isinstance(wert, int):
                raise WerkzeugFehler(f"„{name}“ muss eine ganze Zahl sein.")
            if "minimum" in schema and wert < schema["minimum"]:
                raise WerkzeugFehler(f"„{name}“ muss mindestens {schema['minimum']} sein.")
            if "maximum" in schema and wert > schema["maximum"]:
                raise WerkzeugFehler(f"„{name}“ darf höchstens {schema['maximum']} sein.")
        elif typ == "boolean":
            if isinstance(wert, str) and wert.strip().lower() in ("true", "ja", "1"):
                wert = True
            elif isinstance(wert, str) and wert.strip().lower() in ("false", "nein", "0"):
                wert = False
            if not isinstance(wert, bool):
                raise WerkzeugFehler(f"„{name}“ muss true oder false sein.")
        elif typ == "string":
            if isinstance(wert, (int, float)) and not isinstance(wert, bool):
                wert = str(wert)
            if not isinstance(wert, str):
                raise WerkzeugFehler(f"„{name}“ muss ein Text sein.")
            wert = wert.strip()[:200]
        if "enum" in schema and wert not in schema["enum"]:
            raise WerkzeugFehler(f"„{name}“ muss einer dieser Werte sein: "
                                 f"{', '.join(map(str, schema['enum']))}.")
        ergebnis[name] = wert
    return ergebnis


def seite_aus(liste: List, limit: int, seite: int) -> Dict[str, Any]:
    """Eine Seite aus einer fertigen Liste — mit Angabe, ob es weitergeht."""
    start = (seite - 1) * limit
    teil = liste[start:start + limit]
    return {"gesamt": len(liste), "seite": seite, "limit": limit,
            "weitere_seiten": start + limit < len(liste), "eintraege": teil}


def euro(cent: Optional[int]) -> Optional[str]:
    """Cent als eindeutiger Euro-Text: ``-1.234,56 €``. Nie Gleitkomma."""
    if cent is None:
        return None
    cent = int(cent)
    vorzeichen = "-" if cent < 0 else ""
    cent = abs(cent)
    euros = f"{cent // 100:,}".replace(",", ".")
    return f"{vorzeichen}{euros},{cent % 100:02d} €"


class Register:
    """Die Werkzeuge einer Anwendung, in fester Reihenfolge."""

    def __init__(self, server_name: str, server_titel: str, version: str,
                 anleitung: str):
        self.server_name = server_name
        self.server_titel = server_titel
        self.version = version
        self.anleitung = anleitung
        self._werkzeuge: Dict[str, Werkzeug] = {}

    def neu(self, werkzeug: Werkzeug) -> Werkzeug:
        if werkzeug.recht not in RECHTE:
            raise ValueError(f"Unbekanntes Recht: {werkzeug.recht}")
        self._werkzeuge[werkzeug.name] = werkzeug
        return werkzeug

    def alle(self) -> List[Werkzeug]:
        return list(self._werkzeuge.values())

    def fuer(self, zugang: Optional[Zugang]) -> List[Werkzeug]:
        """Nur die Werkzeuge, die dieser Schlüssel benutzen darf."""
        return [w for w in self._werkzeuge.values()
                if zugang is None or zugang.darf(w.recht)]

    def hole(self, name: str) -> Optional[Werkzeug]:
        return self._werkzeuge.get(name)


def fuehre_aus(werkzeug: Werkzeug, argumente: Any,
               verbindung: Callable[[], sqlite3.Connection]) -> Dict[str, Any]:
    """Argumente prüfen, Werkzeug ausführen, Größe begrenzen.

    Wirft ``WerkzeugFehler`` mit einer für die KI verständlichen Meldung.
    """
    werte = pruefe_argumente(werkzeug, argumente)
    conn = verbindung()
    try:
        ergebnis = werkzeug.funktion(conn, **werte)
    finally:
        conn.close()
    text = json.dumps(ergebnis, ensure_ascii=False, default=str)
    if len(text) > ANTWORT_GRENZE_ZEICHEN:
        raise WerkzeugFehler(
            "Die Antwort wäre zu lang. Bitte enger filtern oder ein kleineres "
            "„limit“ wählen.")
    return ergebnis


# ---------------------------------------------------------------------------
# OpenAPI
# ---------------------------------------------------------------------------
def openapi(register: Register, basis_url: str) -> Dict[str, Any]:
    """OpenAPI-3.1-Beschreibung: je Werkzeug ein ``POST /werkzeuge/<name>``."""
    pfade: Dict[str, Any] = {}
    for w in register.fuer(Zugang(0, "", frozenset({"lesen"}))):
        pfade[f"/werkzeuge/{w.name}"] = {"post": {
            "operationId": w.name,
            "summary": w.titel,
            "description": w.beschreibung,
            "requestBody": {"required": False, "content": {
                "application/json": {"schema": w.eingabe_schema()}}},
            "responses": {
                "200": {"description": "Ergebnis als JSON.",
                        "content": {"application/json": {"schema": {"type": "object"}}}},
                "400": {"description": "Argumente passen nicht oder nichts gefunden — "
                                       "die Meldung steht in „fehler“."},
                "401": {"description": "Kein oder ungültiger KI-Schlüssel."},
                "503": {"description": "Der KI-Zugang ist ausgeschaltet."},
            },
        }}
    return {
        "openapi": "3.1.0",
        "info": {"title": register.server_titel, "version": register.version,
                 "description": register.anleitung},
        "servers": [{"url": basis_url}],
        "paths": pfade,
        "components": {"securitySchemes": {
            "ki_schluessel": {"type": "http", "scheme": "bearer",
                              "description": "KI-Schlüssel aus der Oberfläche"}}},
        "security": [{"ki_schluessel": []}],
    }


# ---------------------------------------------------------------------------
# MCP (Model Context Protocol) über Streamable HTTP — zustandslos
# ---------------------------------------------------------------------------
#: Neue Fassung ohne Handshake: Version und Fähigkeiten stehen in jeder
#: Anfrage (``_meta``), dazu ``server/discover``.
MCP_MODERN = ("2026-07-28",)
#: Ältere Fassungen mit ``initialize``-Handshake. Die meisten Programme im
#: Heimgebrauch sprechen (noch) eine davon.
MCP_LEGACY = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
MCP_ALLE = MCP_MODERN + MCP_LEGACY

META_VERSION = "io.modelcontextprotocol/protocolVersion"
META_SERVER = "io.modelcontextprotocol/serverInfo"

#: JSON-RPC-Fehlercodes
PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603
HEADER_MISMATCH = -32020
UNSUPPORTED_VERSION = -32022


@dataclass
class McpAntwort:
    """HTTP-Status und Rumpf (``None`` = leerer Rumpf, z. B. 202)."""
    status: int
    rumpf: Optional[Dict[str, Any]]


def _fehler(id_, code: int, text: str, daten: Any = None) -> Dict[str, Any]:
    fehler: Dict[str, Any] = {"code": code, "message": text}
    if daten is not None:
        fehler["data"] = daten
    return {"jsonrpc": "2.0", "id": id_, "error": fehler}


def _ergebnis(id_, ergebnis: Dict[str, Any]) -> Dict[str, Any]:
    return {"jsonrpc": "2.0", "id": id_, "result": ergebnis}


def _werkzeug_mcp(w: Werkzeug) -> Dict[str, Any]:
    lesend = w.recht == "lesen"
    return {
        "name": w.name,
        "title": w.titel,
        "description": w.beschreibung,
        "inputSchema": w.eingabe_schema(),
        "annotations": {"title": w.titel, "readOnlyHint": lesend,
                        "destructiveHint": False, "idempotentHint": lesend,
                        "openWorldHint": False},
    }


def mcp_bearbeite(register: Register, nachricht: Any, kopf: Callable[[str], Optional[str]],
                  zugang: Zugang, verbindung: Callable[[], sqlite3.Connection],
                  protokoll: Callable[[Optional[str], str], None]) -> McpAntwort:
    """Eine JSON-RPC-Nachricht beantworten.

    ``kopf(name)`` liefert einen HTTP-Kopf, ``protokoll(werkzeug, ergebnis)``
    hält einen Werkzeugaufruf fest. Die Authentifizierung ist hier schon
    geschehen.
    """
    if isinstance(nachricht, list):
        # Stapel gibt es seit 2025-06-18 nicht mehr.
        return McpAntwort(400, _fehler(None, INVALID_REQUEST,
                                       "Stapelanfragen werden nicht unterstützt."))
    if (not isinstance(nachricht, dict) or nachricht.get("jsonrpc") != "2.0"
            or not isinstance(nachricht.get("method"), str)):
        if isinstance(nachricht, dict) and "method" not in nachricht and (
                "result" in nachricht or "error" in nachricht):
            return McpAntwort(202, None)       # Antwort eines Programms: annehmen
        return McpAntwort(400, _fehler(None, INVALID_REQUEST, "Ungültige Anfrage."))

    methode = nachricht["method"]
    id_ = nachricht.get("id")
    params = nachricht.get("params") or {}
    if not isinstance(params, dict):
        return McpAntwort(400, _fehler(id_, INVALID_PARAMS, "„params“ muss ein Objekt sein."))

    if "id" not in nachricht:                   # Benachrichtigung
        return McpAntwort(202, None)

    if methode == "initialize":
        gewuenscht = params.get("protocolVersion")
        version = gewuenscht if gewuenscht in MCP_LEGACY else MCP_LEGACY[0]
        return McpAntwort(200, _ergebnis(id_, {
            "protocolVersion": version,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": register.server_name,
                           "title": register.server_titel,
                           "version": register.version},
            "instructions": register.anleitung,
        }))

    # --- Welche Fassung spricht das Programm? -------------------------------
    meta = params.get("_meta") if isinstance(params.get("_meta"), dict) else {}
    im_rumpf = meta.get(META_VERSION)
    im_kopf = (kopf("MCP-Protocol-Version") or "").strip() or None
    version = im_rumpf or im_kopf or "2025-03-26"
    if im_rumpf and im_kopf and im_rumpf != im_kopf:
        return McpAntwort(400, _fehler(id_, HEADER_MISMATCH,
                                       "MCP-Protocol-Version passt nicht zu _meta."))
    if version not in MCP_ALLE:
        return McpAntwort(400, _fehler(id_, UNSUPPORTED_VERSION,
                                       "Unsupported protocol version",
                                       {"supported": list(MCP_ALLE),
                                        "requested": version}))
    modern = version in MCP_MODERN
    if modern:
        # Die neue Fassung spiegelt Methode und Werkzeugname in Köpfe.
        if (kopf("Mcp-Method") or "") != methode:
            return McpAntwort(400, _fehler(id_, HEADER_MISMATCH,
                                           "Mcp-Method fehlt oder passt nicht."))
        if methode == "tools/call" and (kopf("Mcp-Name") or "") != params.get("name"):
            return McpAntwort(400, _fehler(id_, HEADER_MISMATCH,
                                           "Mcp-Name fehlt oder passt nicht."))

    def fertig(ergebnis: Dict[str, Any], zwischenspeicher: bool = False) -> McpAntwort:
        if modern:
            ergebnis["resultType"] = "complete"
            ergebnis.setdefault("_meta", {})[META_SERVER] = {
                "name": register.server_name, "version": register.version}
            if zwischenspeicher:
                ergebnis["ttlMs"] = 60_000
                ergebnis["cacheScope"] = "private"
        return McpAntwort(200, _ergebnis(id_, ergebnis))

    if methode == "ping":
        return fertig({})

    if methode == "server/discover":
        return fertig({
            "supportedVersions": list(MCP_ALLE),
            "capabilities": {"tools": {}},
            "instructions": register.anleitung,
        }, zwischenspeicher=True)

    if methode == "tools/list":
        return fertig({"tools": [_werkzeug_mcp(w) for w in register.fuer(zugang)]},
                      zwischenspeicher=True)

    if methode == "tools/call":
        name = params.get("name")
        werkzeug = register.hole(name) if isinstance(name, str) else None
        if werkzeug is None or not zugang.darf(werkzeug.recht):
            protokoll(name if isinstance(name, str) else None, "abgelehnt")
            return McpAntwort(200, _fehler(id_, INVALID_PARAMS,
                                           f"Unbekanntes Werkzeug: {name}"))
        try:
            daten = fuehre_aus(werkzeug, params.get("arguments"), verbindung)
        except WerkzeugFehler as exc:
            protokoll(werkzeug.name, "fehler")
            return fertig({"content": [{"type": "text", "text": str(exc)}],
                           "isError": True})
        except Exception:                       # noqa: BLE001
            protokoll(werkzeug.name, "fehler")
            return fertig({"content": [{"type": "text", "text":
                           "Interner Fehler beim Ausführen. Bitte später erneut "
                           "versuchen."}], "isError": True})
        protokoll(werkzeug.name, "ok")
        text = json.dumps(daten, ensure_ascii=False, default=str)
        return fertig({"content": [{"type": "text", "text": text}],
                       "structuredContent": json.loads(text),
                       "isError": False})

    status = 404 if modern else 200
    return McpAntwort(status, _fehler(id_, METHOD_NOT_FOUND,
                                      f"Methode nicht unterstützt: {methode}"))


# ---------------------------------------------------------------------------
# HTTP-Anbindung (Flask)
# ---------------------------------------------------------------------------
def _herkunft_erlaubt(origin: Optional[str], host: str) -> bool:
    """Schutz gegen DNS-Rebinding: fremde Webseiten dürfen nicht anfragen.

    Programme wie LM Studio schicken keinen ``Origin``-Kopf; Browser tun es.
    Erlaubt ist dann nur die eigene Adresse.
    """
    if not origin:
        return True
    from urllib.parse import urlsplit
    return urlsplit(origin).netloc.lower() == (host or "").lower()


def erzeuge_blueprint(register: Register,
                      lese_verbindung: Callable[[], sqlite3.Connection],
                      schreib_verbindung: Callable[[], sqlite3.Connection],
                      name: str = "ki_api", url_prefix: str = "/api/ki"):
    """Flask-Blueprint mit REST-, OpenAPI- und MCP-Zugang.

    ``lese_verbindung`` liefert die Verbindung für die Werkzeuge (wo möglich
    nur lesend), ``schreib_verbindung`` die für Schlüsselprüfung und
    Protokoll.
    """
    from flask import Blueprint, Response, jsonify, request

    bp = Blueprint(name, __name__, url_prefix=url_prefix)

    def _antwort(daten: Dict[str, Any], status: int = 200):
        antwort = jsonify(daten)
        antwort.status_code = status
        antwort.headers["Cache-Control"] = "no-store"
        return antwort

    def _pruefe(weg: str, werkzeug: Optional[str] = None):
        """(Zugang, None) oder (None, Fehlerantwort)."""
        conn = schreib_verbindung()
        try:
            if not ist_aktiv(conn):
                return None, _antwort({"fehler": "Der KI-Zugang ist ausgeschaltet. "
                                       "Einschalten in der Oberfläche unter "
                                       "„KI-Zugang“."}, 503)
            zugang = pruefe_schluessel(
                conn, schluessel_aus_kopf(request.headers.get("Authorization")))
            if zugang is None:
                protokolliere(conn, weg, werkzeug, "abgelehnt")
                antwort = _antwort({"fehler": "Kein gültiger KI-Schlüssel."}, 401)
                antwort.headers["WWW-Authenticate"] = 'Bearer realm="KI-Zugang"'
                return None, antwort
            return zugang, None
        finally:
            conn.close()

    def _protokoll(zugang: Zugang, weg: str):
        def schreiben(werkzeug: Optional[str], ergebnis: str) -> None:
            conn = schreib_verbindung()
            try:
                protokolliere(conn, weg, werkzeug, ergebnis, zugang.schluessel_id)
            finally:
                conn.close()
        return schreiben

    @bp.route("/status")
    def ki_status():
        """Ist der Zugang an? Ohne Schlüssel, ohne Daten."""
        conn = schreib_verbindung()
        try:
            aktiv = ist_aktiv(conn)
        finally:
            conn.close()
        return _antwort({"aktiv": aktiv, "dienst": register.server_titel})

    @bp.route("/openapi.json")
    def ki_openapi():
        conn = schreib_verbindung()
        try:
            aktiv = ist_aktiv(conn)
        finally:
            conn.close()
        if not aktiv:
            return _antwort({"fehler": "Der KI-Zugang ist ausgeschaltet."}, 503)
        basis = request.url_root.rstrip("/") + url_prefix
        return _antwort(openapi(register, basis))

    @bp.route("/werkzeuge")
    def ki_werkzeuge():
        zugang, fehler = _pruefe("rest")
        if fehler:
            return fehler
        return _antwort({"werkzeuge": [
            {"name": w.name, "titel": w.titel, "beschreibung": w.beschreibung,
             "parameter": w.eingabe_schema()} for w in register.fuer(zugang)]})

    @bp.route("/werkzeuge/<werkzeug_name>", methods=["POST"])
    def ki_werkzeug(werkzeug_name: str):
        zugang, fehler = _pruefe("rest", werkzeug_name)
        if fehler:
            return fehler
        protokoll = _protokoll(zugang, "rest")
        werkzeug = register.hole(werkzeug_name)
        if werkzeug is None or not zugang.darf(werkzeug.recht):
            protokoll(werkzeug_name, "abgelehnt")
            return _antwort({"fehler": f"Unbekanntes Werkzeug: {werkzeug_name}"}, 404)
        argumente = request.get_json(silent=True) if request.data else {}
        if request.data and argumente is None:
            protokoll(werkzeug.name, "fehler")
            return _antwort({"fehler": "Der Rumpf ist kein gültiges JSON."}, 400)
        try:
            daten = fuehre_aus(werkzeug, argumente, lese_verbindung)
        except WerkzeugFehler as exc:
            protokoll(werkzeug.name, "fehler")
            return _antwort({"fehler": str(exc)}, 400)
        protokoll(werkzeug.name, "ok")
        return _antwort(daten)

    @bp.route("/mcp", methods=["GET", "DELETE"])
    def ki_mcp_sonst():
        # Kein eigener Ereignisstrom, keine Sitzungen: zustandslos.
        return Response(status=405, headers={"Allow": "POST"})

    @bp.route("/mcp", methods=["POST"])
    def ki_mcp():
        if not _herkunft_erlaubt(request.headers.get("Origin"), request.host):
            return _antwort(_fehler(None, INVALID_REQUEST, "Herkunft nicht erlaubt."), 403)
        zugang, fehler = _pruefe("mcp")
        if fehler:
            return fehler
        nachricht = request.get_json(silent=True, force=True)
        if nachricht is None:
            return _antwort(_fehler(None, PARSE_ERROR, "Kein gültiges JSON."), 400)
        ergebnis = mcp_bearbeite(register, nachricht, request.headers.get, zugang,
                                 lese_verbindung, _protokoll(zugang, "mcp"))
        if ergebnis.rumpf is None:
            return Response(status=ergebnis.status)
        return _antwort(ergebnis.rumpf, ergebnis.status)

    return bp
