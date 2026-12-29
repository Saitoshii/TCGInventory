import hashlib
import hmac
import os
import sqlite3
import re
import threading
import time
import uuid
from collections import Counter
from datetime import datetime, timedelta
from flask import (
    Flask,
    render_template,
    request,
    redirect,
    url_for,
    flash,
    jsonify,
    session,
    Response,
)
import csv
import io

from TCGInventory.lager_manager import (
    add_card,
    add_or_increment_card,
    update_card,
    delete_card,
    sell_card,
    buche_aus,
    cleanup_archived,
    count_archived,
    add_storage_slot,
    add_folder,
    edit_folder,
    delete_folder,
    create_binder,
    list_folders,
    log_audit,
    ITEM_TYPES,
)
from TCGInventory.card_scanner import (
    autocomplete_names,
    fetch_variants,
    find_by_identity,
)
from TCGInventory.dragonshield import (
    normalize_set_code,
    normalize_language,
    extract_row,
)
from TCGInventory.setup_db import initialize_database
from TCGInventory import DB_FILE
from TCGInventory.auth import (
    init_user_db,
    user_exists,
    register_user,
    verify_user,
    login_required,
    lokaler_pfad,
)
from TCGInventory.repo_updater import update_repo
from TCGInventory.order_service import (
    get_order_service,
    mailname_ohne_kuerzung,
    produkt_passt,
)
from TCGInventory import positionen as positionen_modul
from TCGInventory.shipping_note import (
    render_shipping_note, detect_language, get_shop_config)
from TCGInventory.quittung import render_quittung
from TCGInventory import rechnung as rechnung_modul
from TCGInventory import direktverkauf
from TCGInventory import lager_manager
from TCGInventory import bestandspruefung
from TCGInventory import ordneransicht
from TCGInventory import einsortieren as einsortieren_modul
from TCGInventory import sales_export
from TCGInventory import sortierung
from TCGInventory import backup_status
from TCGInventory import build_card_db
from TCGInventory import cardmarket_katalog
from TCGInventory import card_scanner
from TCGInventory.api_v1 import api_v1
from TCGInventory.ki_api import ki_api
from TCGInventory import ki_kern
from pathlib import Path
from urllib.parse import urlsplit
from werkzeug.utils import secure_filename

app = Flask(__name__)
app.secret_key = os.environ.get("FLASK_SECRET_KEY", "tcg-secret")
app.permanent_session_lifetime = timedelta(minutes=15)
# Maximum file size for database uploads: 500 MB
app.config['MAX_CONTENT_LENGTH'] = 500 * 1024 * 1024

# Lese-API für die Buchhaltungssoftware. Ohne gesetztes TCG_API_TOKEN
# antworten die Endpunkte mit 503 – die Schnittstelle ist dann abgeschaltet.
app.register_blueprint(api_v1)

# KI-Schnittstelle für eine lokale KI im Heimnetz (docs/KI_API.md). Eigener
# Schlüssel, standardmäßig aus; eingeschaltet wird unter System → KI-Zugang.
app.register_blueprint(ki_api)

# Queue for cards uploaded via the bulk add feature
UPLOAD_QUEUE: list[dict] = []

# Rows from a bulk import that could not be resolved to a unique, enriched
# identity (unknown set code, no Scryfall match, malformed row). They are never
# imported silently or guessed — the user corrects them in the Needs-Review view.
NEEDS_REVIEW: list[dict] = []

# Progress tracking for bulk uploads
BULK_PROGRESS = 0
BULK_DONE = False
BULK_MESSAGE: str | None = None
#: Läuft gerade ein Import? Ein zweiter Klick auf „Hochladen" startete
#: früher einen zweiten, gleichzeitigen Lauf derselben Datei — jede Zeile
#: stand danach zweimal in der Warteschlange.
BULK_LAEUFT = False

#: Schützt Warteschlange und Needs-Review. Beide liegen im Speicher und werden
#: von mehreren Stellen aus verändert: vom Import im Hintergrund, vom erneuten
#: Auflösen nach einem Kartendaten-Update und von den Knöpfen der Seiten.
#: Ohne Sperre nahmen zwei gleichzeitige Läufe von „erneut auflösen" dieselben
#: Einträge zweimal in die Warteschlange — und „Alle übernehmen" zählte die
#: Karten doppelt in den Bestand.
WARTESCHLANGE_SPERRE = threading.RLock()

# Order display settings
ORDER_CUTOFF_DAYS = 30  # Only show orders from the last N days


@app.context_processor
def inject_queue_counts() -> dict:
    """Expose queue / needs-review counts to all templates (nav badges)."""
    return {
        "queue_count": len(UPLOAD_QUEUE),
        "needs_review_count": len(NEEDS_REVIEW),
        "buchhaltung_url": _buchhaltung_url(),
        "formular_id": lambda: uuid.uuid4().hex,
        "einsortieren_offen": _einsortieren_offen(),
    }


def _einsortieren_offen() -> int:
    """Noch nicht einsortierte Karten — für das Abzeichen im Menü.

    Legt keine Datenbank an, wenn es (noch) keine gibt.
    """
    if not os.path.exists(DB_FILE):
        return 0
    try:
        with sqlite3.connect(DB_FILE) as conn:
            return einsortieren_modul.offen_gesamt(conn)
    except sqlite3.Error:
        return 0


#: Kennungen bereits abgeschickter Formulare (Kennung → Zeitpunkt).
_BENUTZTE_FORMULARE: dict[str, float] = {}
_FORMULAR_SPERRE = threading.Lock()
#: So lange wird eine Formular-Kennung gemerkt.
FORMULAR_GEDAECHTNIS = 6 * 3600


def _formular_schon_benutzt(kennung: str | None) -> bool:
    """Wurde dieses Formular schon einmal abgeschickt?

    Ein Doppelklick auf „Speichern" schickte dasselbe Formular zweimal: eine
    Karte mit Menge 2 stand danach mit 4 im Bestand, ein Display zweimal, und
    ein Direktverkauf wurde zweimal ausgebucht. Jedes dieser Formulare trägt
    deshalb eine einmalige Kennung; ein zweites Absenden mit derselben
    Kennung wird erkannt. Ohne Kennung (ältere Seite) gilt das Formular als neu.
    """
    kennung = (kennung or "").strip()
    if not kennung:
        return False
    jetzt = time.time()
    with _FORMULAR_SPERRE:
        for alt, zeit in list(_BENUTZTE_FORMULARE.items()):
            if jetzt - zeit > FORMULAR_GEDAECHTNIS:
                del _BENUTZTE_FORMULARE[alt]
        if kennung in _BENUTZTE_FORMULARE:
            return True
        _BENUTZTE_FORMULARE[kennung] = jetzt
        return False


def _formular_freigeben(kennung: str | None) -> None:
    """Eine Kennung wieder freigeben, wenn das Formular nichts angelegt hat."""
    with _FORMULAR_SPERRE:
        _BENUTZTE_FORMULARE.pop((kennung or "").strip(), None)


def _buchhaltung_url() -> str:
    """Adresse der eigenstaendigen Buchhaltung -- fuer den Verweis im Menue.

    Die Buchhaltung laeuft als eigener Dienst auf demselben Rechner
    (Repository ZurFestung-Buchhaltung, ueblicherweise Port 5001). Wer sie
    anders erreicht, setzt ``BUCHHALTUNG_URL``; sonst wird derselbe Rechnername
    wie fuer diese Seite angenommen.
    """
    fest = os.environ.get("BUCHHALTUNG_URL", "").strip()
    if fest:
        return fest
    teile = urlsplit(request.host_url)
    rechner = teile.hostname or "localhost"
    if ":" in rechner:                       # IPv6-Adresse braucht Klammern
        rechner = f"[{rechner}]"
    return f"{teile.scheme or 'http'}://{rechner}:5001"


def _mit_kennung(eintrag: dict) -> dict:
    """Jedem Eintrag in Warteschlange und Needs-Review eine feste Kennung.

    Die Knöpfe der Seiten zeigten früher nur auf die Stelle in der Liste. Hatte
    sich die Liste inzwischen geändert (ein Import im Hintergrund, ein zweiter
    Tab), traf der Klick einen anderen Eintrag.
    """
    eintrag.setdefault("uid", uuid.uuid4().hex)
    return eintrag


def _stelle_von(liste: list, index: int, uid: str | None):
    """Die Stelle des gemeinten Eintrags — über die Kennung, sonst die Nummer.

    Mit Kennung zählt nur die Kennung: steht der Eintrag nicht mehr in der
    Liste, ist das Ergebnis ``None`` und es passiert nichts.
    """
    uid = (uid or "").strip()
    if uid:
        for stelle, eintrag in enumerate(liste):
            if eintrag.get("uid") == uid:
                return stelle
        return None
    return index if 0 <= index < len(liste) else None


def _fingerabdruck(inhalt: bytes) -> str:
    """Prüfsumme einer hochgeladenen Datei, unabhängig vom Zeilenende."""
    return hashlib.sha256(
        inhalt.replace(b"\r\n", b"\n").strip()).hexdigest()


def _frueher_eingelesen(dateien: list) -> list:
    """Welche dieser Dateien wurden schon einmal eingelesen?

    ``dateien`` ist eine Liste von ``(dateiname, fingerabdruck)``. Ergebnis:
    je bekannter Datei Name und Zeitpunkt des letzten Einlesens.
    """
    treffer = []
    with sqlite3.connect(DB_FILE) as conn:
        for name, abdruck in dateien:
            zeile = conn.execute(
                "SELECT dateiname, eingelesen_am, benutzer FROM importe "
                "WHERE fingerabdruck = ? ORDER BY id DESC LIMIT 1",
                (abdruck,)).fetchone()
            if zeile:
                treffer.append({"dateiname": name,
                                "frueher_als": zeile[0],
                                "am": (zeile[1] or "")[:16].replace("T", " "),
                                "benutzer": zeile[2] or ""})
    return treffer


def _merke_eingelesen(dateien: list, benutzer: str) -> None:
    with sqlite3.connect(DB_FILE) as conn:
        conn.executemany(
            "INSERT INTO importe (fingerabdruck, dateiname, eingelesen_am, benutzer) "
            "VALUES (?, ?, ?, ?)",
            [(abdruck, name, datetime.now().isoformat(timespec="seconds"), benutzer)
             for name, abdruck in dateien])
        conn.commit()


def _needs_review_entry(fields: dict, folder_id, reason: str, raw: dict) -> dict:
    """Build a Needs-Review record from extracted fields + failure reason."""
    return {
        "uid": uuid.uuid4().hex,
        "name": fields.get("name", ""),
        "set_code": fields.get("set_code", "") or fields.get("set_code_raw", ""),
        "collector_number": fields.get("collector_number", ""),
        "language": fields.get("language", ""),
        "foil": bool(fields.get("foil", False)),
        "condition": fields.get("condition", ""),
        "quantity": fields.get("quantity", 1),
        "price": fields.get("price", 0.0),
        "rarity": fields.get("rarity", ""),
        "date_bought": fields.get("date_bought", ""),
        "market_price": fields.get("market_price"),
        "source_list": fields.get("source_list", ""),
        "folder_id": folder_id,
        "reason": reason,
        "raw": raw,
    }


def make_storage_code(
    folder_id: str | None, page: str | None, slot: str | None
) -> str:
    """Return a formatted storage code or an empty string."""
    if folder_id and page and slot:
        try:
            return f"O{int(folder_id):02d}-S{int(page):02d}-P{int(slot)}"
        except ValueError:
            pass
    return ""


def _ordner_aus_formular():
    """Die Ordner-ID aus dem Formular als Zahl — oder ``None`` ohne Ordner.

    Das Formular schickt Text. Ohne Ordner wurde früher eine leere
    Zeichenkette gespeichert statt „kein Ordner"; solche Zeilen fand der
    Import später nicht wieder und legte die Karte ein zweites Mal an.
    """
    wert = (request.form.get("folder_id") or "").strip()
    return int(wert) if wert.isdigit() else None


def _platz_vorhanden(code: str) -> bool:
    """Gibt es diesen Lagerplatz? Nur für Plätze im Ordner-Schema geprüft."""
    if not re.fullmatch(r"O\d+-S\d+-P\d+", code or ""):
        return True
    with sqlite3.connect(DB_FILE) as conn:
        return conn.execute("SELECT 1 FROM storage_slots WHERE code = ?",
                            (code,)).fetchone() is not None


def _platz_fehlt_text(code: str) -> str:
    return (f"Den Lagerplatz {code} gibt es nicht. Jede Seite hat die Plätze "
            f"1 bis 9; fehlt die Seite, zuerst beim Ordner die Seitenzahl "
            f"erhöhen. Es wurde nichts gespeichert.")


def init_db() -> None:
    """Initialize or migrate database to ensure all required tables exist."""
    initialize_database()


def fetch_cards(search: str | None = None, folder_id: int | None = None, 
                status: str | None = None, language: str | None = None,
                condition: str | None = None, item_type: str | None = None,
                min_price: float | None = None, max_price: float | None = None,
                min_qty: int | None = None, max_qty: int | None = None,
                sort_by: str = "id", sort_order: str = "ASC",
                limit: int = 100, offset: int = 0):
    """Return card rows optionally filtered by search term, folder, and various criteria."""
    with sqlite3.connect(DB_FILE) as conn:
        c = conn.cursor()
        query = (
            "SELECT cards.id, cards.name, cards.set_code, cards.language, "
            "cards.condition, cards.price, cards.quantity, cards.storage_code, "
            "COALESCE(folders.name, ''), cards.status, cards.image_url, cards.foil, "
            "cards.collector_number, cards.item_type, cards.location_hint, "
            "cards.rarity, cards.date_bought, cards.market_price FROM cards "
            "LEFT JOIN folders ON cards.folder_id = folders.id"
        )
        conditions = []
        params: list[str | int | float] = []
        
        if search:
            like = f"%{search}%"
            conditions.append(
                "(cards.name LIKE ? OR cards.set_code LIKE ? OR cards.collector_number LIKE ?)"
            )
            params.extend([like, like, like])
        if folder_id is not None:
            conditions.append("cards.folder_id = ?")
            params.append(folder_id)
        if status:
            conditions.append("cards.status = ?")
            params.append(status)
        if language:
            conditions.append("cards.language = ?")
            params.append(language)
        if condition:
            conditions.append("cards.condition = ?")
            params.append(condition)
        if item_type:
            conditions.append("cards.item_type = ?")
            params.append(item_type)
        if min_price is not None:
            conditions.append("cards.price >= ?")
            params.append(min_price)
        if max_price is not None:
            conditions.append("cards.price <= ?")
            params.append(max_price)
        if min_qty is not None:
            conditions.append("cards.quantity >= ?")
            params.append(min_qty)
        if max_qty is not None:
            conditions.append("cards.quantity <= ?")
            params.append(max_qty)
            
        if conditions:
            query += " WHERE " + " AND ".join(conditions)
        
        # Add sorting
        valid_sort_columns = ["id", "name", "set_code", "language", "condition", "price", "quantity", "status"]
        if sort_by not in valid_sort_columns:
            sort_by = "id"
        if sort_order.upper() not in ["ASC", "DESC"]:
            sort_order = "ASC"
        query += f" ORDER BY cards.{sort_by} {sort_order}"
        
        # Add pagination
        query += " LIMIT ? OFFSET ?"
        params.extend([limit, offset])
        
        c.execute(query, tuple(params))
        return c.fetchall()


def get_card(card_id: int):
    with sqlite3.connect(DB_FILE) as conn:
        c = conn.cursor()
        c.execute(
            "SELECT id, name, set_code, language, condition, price, quantity, "
            "storage_code, cardmarket_id, folder_id, collector_number, "
            "scryfall_id, image_url, foil, item_type, location_hint, "
            "cardmarket_name FROM cards WHERE id = ?",
            (card_id,),
        )
        return c.fetchone()


@app.route("/register", methods=["GET", "POST"])
def register_view():
    init_user_db()
    if user_exists():
        return redirect(url_for("login"))
    if request.method == "POST":
        username = request.form["username"]
        password = request.form["password"]
        register_user(username, password)
        session["user"] = username
        session.permanent = True
        flash("Registration successful")
        return redirect(url_for("index"))
    return render_template("register.html")


@app.route("/login", methods=["GET", "POST"])
def login():
    init_user_db()
    if not user_exists():
        return redirect(url_for("register_view"))
    if request.method == "POST":
        username = request.form["username"]
        password = request.form["password"]
        if verify_user(username, password):
            session["user"] = username
            session.permanent = True
            flash("Logged in")
            next_page = lokaler_pfad(request.args.get("next")) or url_for("index")
            return redirect(next_page)
        flash("Invalid credentials", "error")
    return render_template("login.html")


@app.route("/logout")
def logout():
    session.pop("user", None)
    flash("Logged out")
    return redirect(url_for("login"))


@app.route("/api/autocomplete")
def autocomplete_api():
    """Return card name suggestions for the given query."""
    query = request.args.get("q", "")
    if not query:
        return jsonify([])
    return jsonify(autocomplete_names(query))


@app.route("/api/lookup")
def lookup_api():
    """Return card variants for the given name."""
    name = request.args.get("name", "")
    if not name:
        return jsonify([])
    return jsonify(fetch_variants(name))


def _like_muster(text: str) -> str:
    """``text`` als Teilstring-Muster fuer ``LIKE ... ESCAPE '\\'``.

    Prozent und Unterstrich im Suchtext sollen Zeichen sein und keine
    Platzhalter.
    """
    gefiltert = (text.replace("\\", "\\\\").replace("%", "\\%")
                 .replace("_", "\\_"))
    return f"%{gefiltert}%"


#: Wie viele Vorschlaege das Produktformular je Quelle hoechstens zeigt.
EIGENE_VORSCHLAEGE = 5
KATALOG_VORSCHLAEGE = 12


@app.route("/api/produkte")
@login_required
def produkte_api():
    """Displays, Precons und Zubehoer aus dem eigenen Bestand vorschlagen.

    Einzelkarten bekommen ihre Vorschlaege aus der Scryfall-Datenbank. Fuer
    Produkte gibt es keine solche Quelle -- wohl aber die eigenen Artikel:

    * **vorhanden** -- der Artikel liegt schon im Lager. Wer ihn ein zweites
      Mal anlegt, hat zwei gleiche Eintraege, und eine Bestellung kann sie
      nicht unterscheiden. Das Formular verweist deshalb auf den vorhandenen.
    * **frueher** -- der Artikel war einmal da und ist ausverkauft. Name,
      Cardmarket-Name und Sprache lassen sich von dort uebernehmen, statt sie
      noch einmal zu tippen.
    * **katalog** -- der lokal vorgehaltene Cardmarket-Produktkatalog
      (``cardmarket_katalog``). Von dort kommen der Name, wie Cardmarket ihn
      schreibt, und die Produktnummer. Die Sprache kennt der Katalog nicht;
      die waehlt weiterhin der Mensch.

    Rein lesend, und nur fuer Produkte (``item_type <> 'card'``).
    """
    suche = (request.args.get("q") or "").strip()
    if len(suche) < 2:
        return jsonify([])
    # ``nur=katalog``: fuer das Feld „Name in der Cardmarket-Bestellmail" --
    # dort helfen die eigenen Artikel nicht, nur Cardmarkets Schreibweise.
    nur_katalog = request.args.get("nur") == "katalog"
    muster = _like_muster(suche)
    with sqlite3.connect(DB_FILE) as conn:
        conn.row_factory = sqlite3.Row
        zeilen = [] if nur_katalog else conn.execute(
            "SELECT id, name, item_type, language, quantity, location_hint, "
            "       cardmarket_name, status "
            "FROM cards WHERE item_type <> 'card' "
            "AND (LOWER(name) LIKE LOWER(?) ESCAPE '\\' "
            "     OR LOWER(COALESCE(cardmarket_name, '')) LIKE LOWER(?) ESCAPE '\\') "
            "ORDER BY (status = 'verfügbar' AND quantity > 0) DESC, id DESC "
            "LIMIT 40", (muster, muster)).fetchall()

    ergebnis = []
    gesehen = set()
    for z in zeilen:
        vorhanden = z["status"] == "verfügbar" and (z["quantity"] or 0) > 0
        # Ausverkaufte Artikel gibt es oft mehrfach (jeder Nachkauf ein
        # Eintrag) -- als Vorlage genuegt jede Kombination einmal.
        schluessel = (None if vorhanden else
                      ((z["name"] or "").lower(),
                       (z["cardmarket_name"] or "").lower(),
                       (z["language"] or "").lower(), z["item_type"]))
        if schluessel is not None:
            if schluessel in gesehen:
                continue
            gesehen.add(schluessel)
        ergebnis.append({
            "id": z["id"],
            "name": z["name"],
            "item_type": z["item_type"],
            "language": z["language"] or "",
            "quantity": z["quantity"] or 0,
            "location_hint": z["location_hint"] or "",
            "cardmarket_name": z["cardmarket_name"] or "",
            "vorhanden": vorhanden,
            "quelle": "lager" if vorhanden else "frueher",
            "edit_url": url_for("edit_card_view", card_id=z["id"]),
        })
        if len(ergebnis) >= EIGENE_VORSCHLAEGE:
            break

    for treffer in cardmarket_katalog.suche(
            suche, limit=KATALOG_VORSCHLAEGE,
            db_path=cardmarket_katalog.DB_PATH):
        ergebnis.append({
            "id": None,
            "name": treffer["name"],
            "item_type": treffer["item_type"],
            "language": "",
            "quantity": 0,
            "location_hint": "",
            "cardmarket_name": treffer["name"],
            "cardmarket_id": treffer["id_product"],
            "kategorie": treffer["kategorie"],
            "vorhanden": False,
            "quelle": "katalog",
            "edit_url": None,
        })
    return jsonify(ergebnis)


@app.route("/")
@login_required
def index():
    return redirect(url_for("dashboard"))


@app.route("/dashboard")
@login_required
def dashboard():
    """Display dashboard with inventory statistics."""
    with sqlite3.connect(DB_FILE) as conn:
        c = conn.cursor()
        
        # Total cards and value
        c.execute("SELECT COUNT(*), SUM(quantity), SUM(price * quantity) FROM cards WHERE status != 'archiviert'")
        total_items, total_qty, total_value = c.fetchone()
        total_items = total_items or 0
        total_qty = total_qty or 0
        total_value = total_value or 0
        
        # Inventory by folder
        c.execute("""
            SELECT COALESCE(folders.name, 'No Folder'), COUNT(*), SUM(cards.quantity)
            FROM cards 
            LEFT JOIN folders ON cards.folder_id = folders.id
            WHERE cards.status != 'archiviert'
            GROUP BY folders.name
            ORDER BY COUNT(*) DESC
            LIMIT 10
        """)
        by_folder = c.fetchall()
        
        # Inventory by set
        c.execute("""
            SELECT set_code, COUNT(*), SUM(quantity)
            FROM cards
            WHERE status != 'archiviert'
            GROUP BY set_code
            ORDER BY COUNT(*) DESC
            LIMIT 10
        """)
        by_set = c.fetchall()
        
        # Inventory by type
        c.execute("""
            SELECT item_type, COUNT(*), SUM(quantity)
            FROM cards
            WHERE status != 'archiviert'
            GROUP BY item_type
        """)
        by_type = c.fetchall()
        
        # Inventory by status
        c.execute("""
            SELECT status, COUNT(*), SUM(quantity)
            FROM cards
            GROUP BY status
        """)
        by_status = c.fetchall()
        
        # Low stock alerts (qty <= 1)
        c.execute("""
            SELECT id, name, set_code, quantity, price
            FROM cards
            WHERE quantity <= 1 AND status = 'verfügbar'
            ORDER BY quantity ASC, name ASC
            LIMIT 20
        """)
        low_stock = c.fetchall()
        
        # Missing images
        c.execute("""
            SELECT COUNT(*)
            FROM cards
            WHERE (image_url IS NULL OR image_url = '') AND status != 'archiviert'
        """)
        missing_images = c.fetchone()[0]
        
        # Recent activity from audit log (last 20 entries)
        c.execute("""
            SELECT audit_log.timestamp, audit_log.user, audit_log.action, 
                   cards.name, audit_log.field_name, audit_log.old_value, audit_log.new_value
            FROM audit_log
            LEFT JOIN cards ON audit_log.card_id = cards.id
            ORDER BY audit_log.timestamp DESC
            LIMIT 20
        """)
        recent_activity = c.fetchall()
    
    return render_template(
        "dashboard.html",
        total_items=total_items,
        total_qty=total_qty,
        total_value=total_value,
        by_folder=by_folder,
        by_set=by_set,
        by_type=by_type,
        by_status=by_status,
        low_stock=low_stock,
        missing_images=missing_images,
        recent_activity=recent_activity
    )


@app.route("/cards")
@login_required
def list_cards():
    search = request.args.get("q", "")
    folder = request.args.get("folder")
    status = request.args.get("status")
    language = request.args.get("language")
    condition = request.args.get("condition")
    item_type = request.args.get("item_type")
    min_price = request.args.get("min_price")
    max_price = request.args.get("max_price")
    min_qty = request.args.get("min_qty")
    max_qty = request.args.get("max_qty")
    sort_by = request.args.get("sort_by", "id")
    sort_order = request.args.get("sort_order", "ASC")
    page = int(request.args.get("page", 1))
    per_page = int(request.args.get("per_page", 30))
    
    fid = int(folder) if folder and folder.isdigit() else None
    min_p = float(min_price) if min_price else None
    max_p = float(max_price) if max_price else None
    min_q = int(min_qty) if min_qty else None
    max_q = int(max_qty) if max_qty else None
    
    offset = (page - 1) * per_page
    
    cards = fetch_cards(
        search if search else None, 
        fid,
        status,
        language,
        condition,
        item_type,
        min_p,
        max_p,
        min_q,
        max_q,
        sort_by,
        sort_order,
        per_page,
        offset
    )
    
    # Get total count for pagination with same filters
    with sqlite3.connect(DB_FILE) as conn:
        c = conn.cursor()
        query = "SELECT COUNT(*) FROM cards LEFT JOIN folders ON cards.folder_id = folders.id"
        conditions = []
        params: list[str | int | float] = []
        
        if search:
            like = f"%{search}%"
            conditions.append("(cards.name LIKE ? OR cards.set_code LIKE ? OR cards.collector_number LIKE ?)")
            params.extend([like, like, like])
        if fid is not None:
            conditions.append("cards.folder_id = ?")
            params.append(fid)
        if status:
            conditions.append("cards.status = ?")
            params.append(status)
        if language:
            conditions.append("cards.language = ?")
            params.append(language)
        if condition:
            conditions.append("cards.condition = ?")
            params.append(condition)
        if item_type:
            conditions.append("cards.item_type = ?")
            params.append(item_type)
        if min_p is not None:
            conditions.append("cards.price >= ?")
            params.append(min_p)
        if max_p is not None:
            conditions.append("cards.price <= ?")
            params.append(max_p)
        if min_q is not None:
            conditions.append("cards.quantity >= ?")
            params.append(min_q)
        if max_q is not None:
            conditions.append("cards.quantity <= ?")
            params.append(max_q)
            
        if conditions:
            query += " WHERE " + " AND ".join(conditions)
        
        c.execute(query, tuple(params))
        total_cards = c.fetchone()[0]
    
    total_pages = (total_cards + per_page - 1) // per_page
    
    return render_template(
        "cards.html", 
        cards=cards, 
        search=search, 
        folder=fid,
        status=status,
        language=language,
        condition=condition,
        item_type=item_type,
        min_price=min_price,
        max_price=max_price,
        min_qty=min_qty,
        max_qty=max_qty,
        sort_by=sort_by,
        sort_order=sort_order,
        page=page,
        per_page=per_page,
        total_pages=total_pages,
        total_cards=total_cards
    )


@app.route("/cards/export")
@login_required
def export_cards():
    """Return a CSV export with optional filters."""
    # Get filter parameters
    folder = request.args.get("folder")
    status = request.args.get("status")
    item_type = request.args.get("item_type")
    language = request.args.get("language")
    condition = request.args.get("condition")
    
    fid = int(folder) if folder and folder.isdigit() else None
    
    # Fetch cards with filters (no pagination for export)
    rows = fetch_cards(
        folder_id=fid,
        status=status,
        item_type=item_type,
        language=language,
        condition=condition,
        limit=10000,  # Large limit for export
        offset=0
    )
    
    output = io.StringIO()
    writer = csv.writer(output, delimiter=";")
    writer.writerow(
        [
            "Collector Number",
            "Name",
            "Set",
            "Sprache",
            "Zustand",
            "Preis (€)",
            "Anzahl",
            "Lagerplatz",
            "Ordner",
            "Status",
            "Bild",
            "Typ",
            "Standort",
            "Seltenheit",
            "Kaufdatum",
            "Marktpreis (€)",
        ]
    )
    for row in rows:
        # Row indices: 0=id, 1=name, 2=set_code, 3=language, 4=condition, 5=price,
        # 6=quantity, 7=storage_code, 8=folder, 9=status, 10=image_url, 11=foil,
        # 12=collector_number, 13=item_type, 14=location_hint, 15=rarity,
        # 16=date_bought, 17=market_price
        writer.writerow([
            row[12] if len(row) > 12 else '',  # collector_number
            row[1],   # name
            row[2],   # set_code
            row[3],   # language
            row[4],   # condition
            row[5],   # price
            row[6],   # quantity
            row[7],   # storage_code
            row[8],   # folder
            row[9],   # status
            row[10],  # image_url
            row[13] if len(row) > 13 else 'card',  # item_type
            row[14] if len(row) > 14 else '',  # location_hint
            row[15] if len(row) > 15 else '',  # rarity
            row[16] if len(row) > 16 else '',  # date_bought
            row[17] if len(row) > 17 else '',  # market_price
        ])
    resp = Response(output.getvalue(), mimetype="text/csv; charset=utf-8")
    
    # Build filename based on filters
    filename_parts = ["inventory"]
    if fid:
        filename_parts.append(f"folder_{fid}")
    if status:
        filename_parts.append(status)
    if item_type:
        filename_parts.append(item_type)
    filename = "_".join(filename_parts) + ".csv"
    
    resp.headers["Content-Disposition"] = f"attachment; filename={filename}"
    return resp


def _parse_csv_bytes(csv_bytes: bytes) -> list[dict]:
    """
    Decode CSV bytes and return a list of dictionaries.

    Handles CSV files with a leading separator directive line (e.g., sep=, or "sep=,")
    which is commonly inserted by Excel and other tools. The directive may be quoted
    and may appear after a UTF-8 BOM.

    Args:
        csv_bytes: Raw CSV file content as bytes.

    Returns:
        A list of dicts where keys are the normalized header column names.

    Raises:
        ValueError: If the CSV cannot be parsed due to encoding or format issues.
    """
    # Decode using utf-8-sig (handles BOM) with latin-1 fallback
    try:
        content = csv_bytes.decode("utf-8-sig")
    except UnicodeDecodeError:
        try:
            content = csv_bytes.decode("latin-1")
        except UnicodeDecodeError as e:
            raise ValueError(
                f"Unable to decode CSV file. Please ensure it uses UTF-8 or Latin-1 encoding: {e}"
            )

    lines = content.splitlines()
    if not lines:
        return []

    delimiter = None

    # Check for a leading separator directive, which may be quoted.
    # Common variants:
    #   sep=,      (unquoted)
    #   "sep=,"    (quoted with delimiter inside, matching quotes)
    #   'sep=,'    (single-quoted variant, matching quotes)
    first_line = lines[0].strip()
    # Use alternation to enforce matching quotes: unquoted, double-quoted, or single-quoted
    sep_pattern = re.compile(
        r'^(?:sep=(.)$|"sep=(.)"$|\'sep=(.)\')$', re.IGNORECASE
    )
    match = sep_pattern.match(first_line)
    if match:
        # Found a separator directive; extract delimiter (from whichever group matched)
        delimiter = match.group(1) or match.group(2) or match.group(3)
        content = "\n".join(lines[1:])

    if delimiter:
        # Explicit separator directive: use a deterministic Excel-style dialect
        # with that delimiter. Standard double-quote handling means card names
        # containing commas (e.g. "Ezio, Brash Novice") are parsed correctly.
        class DirectiveDialect(csv.excel):
            pass
        DirectiveDialect.delimiter = delimiter
        dialect = DirectiveDialect
    else:
        # No directive: detect the dialect using Sniffer.
        try:
            dialect = csv.Sniffer().sniff(content, delimiters=",;")
        except csv.Error:
            # Fall back to Excel dialect if sniffing fails
            class FallbackDialect(csv.excel):
                pass
            dialect = FallbackDialect

    try:
        reader = csv.DictReader(io.StringIO(content), dialect=dialect)
        rows = list(reader)
    except csv.Error as e:
        raise ValueError(
            f"CSV parsing failed. Please check that the file is valid CSV with a proper header row: {e}"
        )

    return rows


#: Schreibweisen, die in einer JSON-Datei „Foil" bedeuten.
_JSON_FOIL = {"1", "true", "yes", "ja", "foil"}


def _json_eintrag(item) -> tuple[str, dict] | None:
    """Einen Eintrag der JSON-Liste einordnen.

    Gibt ``(art, zeile)`` zurück oder ``None``, wenn mit dem Eintrag nichts
    anzufangen ist (keine Zeichenkette, kein Objekt, kein Name).

    * ``("csv", zeile)`` — der Eintrag nennt Set oder Kartennummer. Er geht
      **denselben Weg wie eine CSV-Zeile**: Identität aus Set, Nummer und
      Sprache, Anreicherung über die lokale Scryfall-Datenbank, und was sich
      nicht eindeutig auflösen lässt, landet in Needs-Review. Kein zweiter
      Codepfad, und kein Raten bei unvollständigen Angaben.
    * ``("json", zeile)`` — nur ein Name (mit oder ohne Menge, Sprache,
      Zustand, Foil). Das ist dieselbe Suche wie bei der Texteingabe „ein Name
      pro Zeile"; die mitgegebenen Angaben bleiben erhalten.

    Die Schlüssel werden wie CSV-Spalten behandelt (klein, Leerzeichen als
    Unterstrich), damit ``extract_row`` beide Quellen gleich liest. ``foil``
    wird auf die Spalte ``printing`` abgebildet.
    """
    if isinstance(item, str):
        name = item.strip()
        return ("json", {"name": name}) if name else None
    if not isinstance(item, dict):
        return None

    zeile: dict = {}
    for schluessel, wert in item.items():
        if not isinstance(schluessel, str) or wert is None \
                or isinstance(wert, (dict, list)):
            continue
        zeile[schluessel.strip().lower().replace(" ", "_")] = str(wert).strip()

    if not zeile.get("printing") and zeile.get("foil", "").lower() in _JSON_FOIL:
        zeile["printing"] = "Foil"

    hat_identitaet = any(zeile.get(k) for k in
                         ("set_code", "set", "card_number", "collector_number"))
    if hat_identitaet:
        return "csv", zeile
    if zeile.get("card_name") or zeile.get("name"):
        return "json", zeile
    return None


#: Ab so vielen fehlenden Karten im selben, bekannten Set liegt es an den
#: Kartendaten und nicht an einzelnen Zeilen.
HAEUFUNG_JE_SET = 3


def _stand_text() -> str:
    """Stand der Kartendaten zum Anzeigen (TT.MM.JJJJ) oder „unbekannt"."""
    stand = card_scanner.kartendaten_stand() or ""
    try:
        return datetime.fromisoformat(stand[:10]).strftime("%d.%m.%Y")
    except ValueError:
        return "unbekannt"


def _grund_ohne_treffer(set_code: str, nummer: str) -> str:
    """Warum eine Zeile mit Set und Nummer nicht aufgelöst werden konnte.

    „Kein Treffer" hat drei ganz verschiedene Ursachen, und nur eine davon
    behebt man an der Zeile selbst. Fehlt die Kartendatenbank oder kennt sie
    das Set noch nicht (neues Set, ältere Kartendaten), hilft allein das
    Aktualisieren — dann sollen nicht hunderte Zeilen dasselbe Rätsel aufgeben.
    """
    if not card_scanner.kartendaten_vorhanden():
        return ("Kein Scryfall-Treffer: die lokale Kartendatenbank fehlt – "
                "bitte unter System → Kartendaten laden")
    if not card_scanner.set_bekannt(set_code):
        return (f"Kein Scryfall-Treffer: Set '{set_code}' ist in der lokalen "
                "Kartendatenbank unbekannt")
    return f"Kein Scryfall-Treffer für Set '{set_code}' Nr. {nummer}"


#: So viele Ausgaben eines Namens werden in Needs-Review zur Auswahl gezeigt.
#: Manche Karten gibt es weit über hundertmal; die Liste soll bedienbar bleiben.
MAX_KANDIDATEN = 150


def _ueber_den_namen(fields: dict, folder_id, raw: dict) -> tuple[bool, dict]:
    """Einen Eintrag auflösen, der nur einen Kartennamen trägt.

    Gibt ``(eindeutig, eintrag)`` zurück: einen Eintrag für die Warteschlange
    oder einen für Needs-Review.

    Ein Kartenname allein ist keine Identität — die meisten Karten gibt es in
    vielen Ausgaben. Übernommen wird deshalb nur, wenn die lokale
    Kartendatenbank **genau eine** Ausgabe kennt. Bei mehreren gehen die
    Kandidaten nach Needs-Review und der Mensch wählt; bei keiner ebenfalls,
    damit sich Set und Nummer nachtragen lassen.

    Früher nahm dieser Weg die erste Ausgabe, die die Datenbank lieferte, und
    fragte ohne lokalen Treffer je Karte die Scryfall-API. Beides ist hier
    ausgeschlossen: gesucht wird ausschließlich lokal.
    """
    name = fields["name"]
    ausgaben = fetch_variants(name)

    if len(ausgaben) == 1:
        ausgabe = ausgaben[0]
        return True, {
            "name": ausgabe.get("name") or name,
            "set_code": ausgabe.get("set_code", ""),
            "language": fields["language"] or ausgabe.get("language", ""),
            "condition": fields["condition"],
            "condition_raw": fields["condition_raw"],
            "quantity": fields["quantity"],
            "price": fields["price"],
            "cardmarket_id": ausgabe.get("cardmarket_id", ""),
            "folder_id": folder_id,
            "collector_number": ausgabe.get("collector_number", ""),
            "scryfall_id": ausgabe.get("scryfall_id", ""),
            "image_url": ausgabe.get("image_url", ""),
            "foil": fields["foil"],
            "item_type": "card",
            "storage_code": "",
            "location_hint": "",
            "rarity": fields["rarity"],
            "date_bought": fields["date_bought"],
            "market_price": fields["market_price"],
            "source_list": fields["source_list"],
        }

    if ausgaben:
        grund = f"Der Name hat {len(ausgaben)} Ausgaben – bitte eine wählen"
    elif not card_scanner.kartendaten_vorhanden():
        grund = ("Die lokale Kartendatenbank fehlt – bitte unter "
                 "System → Kartendaten laden")
    else:
        grund = "Kein Treffer in der lokalen Kartendatenbank für diesen Namen"

    eintrag = _needs_review_entry(fields, folder_id, grund, raw)
    kandidaten = sorted(
        ausgaben,
        key=lambda a: (a.get("set_code") or "",
                       sortierung.nummer(a.get("collector_number"))))
    eintrag["kandidaten"] = [
        {"set_code": a.get("set_code", ""),
         "collector_number": a.get("collector_number", ""),
         "language": a.get("language", ""),
         "image_url": a.get("image_url", "")}
        for a in kandidaten[:MAX_KANDIDATEN]]
    eintrag["kandidaten_gesamt"] = len(ausgaben)
    return False, eintrag


def _process_bulk_upload(form_data: dict, json_bytes: bytes | None,
                         csv_bytes: bytes | None, dateien: list | None = None,
                         benutzer: str = "system") -> None:
    """Background task to process bulk upload files.

    Die Ergebnisse kommen erst am Ende, in einem Schritt und unter der Sperre,
    in Warteschlange und Needs-Review — nie halb, und nie zugleich mit einem
    anderen Lauf. ``dateien`` (Name und Fingerabdruck je Datei) wird nach
    erfolgreichem Lauf gemerkt: dieselbe Datei ein zweites Mal einzulesen,
    erhöhte früher still alle Mengen.
    """
    global BULK_PROGRESS, BULK_DONE, BULK_MESSAGE, BULK_LAEUFT
    neu_warteschlange: list[dict] = []
    neu_review: list[dict] = []
    try:
        # Der Zielordner ist nur das Ziel. Früher wurde sein Name bei Einträgen
        # ohne Set als Set-Code eingetragen — zusammen mit der Kartennummer
        # irgendeiner Ausgabe. Der Set-Code kommt jetzt immer von der Karte.
        folder_id = form_data.get("folder_id")

        entries: list[tuple[str, object]] = []
        # Was an einer Datei nicht stimmte. Die Hinweise stehen am Ende in der
        # Meldung — eine unlesbare Datei soll weder still verschwinden noch
        # die übrigen Eingaben mitreißen.
        hinweise: list[str] = []

        if json_bytes:
            import json

            try:
                data = json.loads(json_bytes.decode("utf-8-sig"))
            except (UnicodeDecodeError, ValueError) as exc:
                data = None
                hinweise.append(f"Die JSON-Datei ist nicht lesbar ({exc}).")
            if data is not None and not isinstance(data, list):
                hinweise.append(
                    "Die JSON-Datei muss eine Liste enthalten: Kartennamen "
                    "oder Objekte mit „name\".")
            elif data:
                uebersprungen = 0
                for item in data:
                    eintrag = _json_eintrag(item)
                    if eintrag is None:
                        uebersprungen += 1
                    else:
                        entries.append(eintrag)
                if uebersprungen:
                    hinweise.append(
                        f"{uebersprungen} JSON-Eintrag/Einträge ohne Namen "
                        "übersprungen.")

        if csv_bytes:
            try:
                csv_rows = _parse_csv_bytes(csv_bytes)
                for row in csv_rows:
                    entries.append(("csv", row))
            except ValueError as e:
                # Record error but continue processing other inputs
                hinweise.append(str(e))

        for name in form_data.get("cards", "").splitlines():
            name = name.strip()
            if name:
                entries.append(("text", name))

        total = len(entries) if entries else 1
        added_any = False
        # Sets, die die Kartendatenbank gar nicht kennt, und wie viele Zeilen
        # daran hängen — für einen Hinweis statt hunderter Einzelmeldungen.
        unbekannte_sets: Counter = Counter()
        # Bekannte Sets, von denen trotzdem Karten fehlen. Viele Fehler im
        # selben Set heißen fast immer: Kartendaten aus der Preview-Zeit.
        fehlende_je_set: Counter = Counter()

        for idx, (kind, item) in enumerate(entries):
            if kind == "json":
                # Nur ein Name: derselbe Weg wie die Texteingabe. Was die
                # Datei darüber hinaus sagt (Menge, Sprache, Zustand, Foil,
                # Einkaufspreis), bleibt erhalten. Der Hinweis von extract_row
                # („Set-Code fehlt") ist hier ohne Belang — gebraucht werden
                # nur die bereinigten Felder.
                fields, _ = extract_row(item)
                eindeutig, eintrag = _ueber_den_namen(fields, folder_id, item)
                if eindeutig:
                    neu_warteschlange.append(eintrag)
                    added_any = True
                else:
                    neu_review.append(eintrag)
            elif kind == "csv":
                row = item
                normalized = {}
                for k, v in row.items():
                    if not k:
                        continue
                    if isinstance(v, list):
                        v = v[0] if v else ""
                    normalized[k.strip().lower().replace(" ", "_")] = (v or "").strip()

                # Extract + normalize identity fields (set code, collector number,
                # language, foil from "Printing"). Malformed rows are not guessed.
                fields, error = extract_row(normalized)
                if error:
                    neu_review.append(
                        _needs_review_entry(fields, folder_id, error, normalized)
                    )
                    BULK_PROGRESS = int((idx + 1) / total * 100)
                    continue

                # Enrich via the local Scryfall DB on (set_code, collector_number,
                # language). No match -> Needs-Review, never import without identity.
                enrich = find_by_identity(
                    fields["set_code"], fields["collector_number"], fields["language"]
                )
                if not enrich:
                    reason = _grund_ohne_treffer(
                        fields["set_code"], fields["collector_number"])
                    if "unbekannt" in reason:
                        unbekannte_sets[fields["set_code"]] += 1
                    elif reason.startswith("Kein Scryfall-Treffer für Set"):
                        fehlende_je_set[fields["set_code"]] += 1
                    neu_review.append(
                        _needs_review_entry(fields, folder_id, reason, normalized)
                    )
                    BULK_PROGRESS = int((idx + 1) / total * 100)
                    continue

                neu_warteschlange.append(
                    {
                        "name": enrich.get("name") or fields["name"],
                        "set_code": enrich.get("set_code") or fields["set_code"],
                        "language": fields["language"] or enrich.get("language", ""),
                        "condition": fields["condition"],
                        "quantity": fields["quantity"],
                        "price": fields["price"],
                        "cardmarket_id": enrich.get("cardmarket_id", ""),
                        "folder_id": folder_id,
                        "collector_number": fields["collector_number"]
                        or enrich.get("collector_number", ""),
                        "scryfall_id": enrich.get("scryfall_id", ""),
                        "image_url": enrich.get("image_url", ""),
                        "foil": fields["foil"],
                        "item_type": "card",
                        "storage_code": "",
                        "location_hint": "",
                        # Structured extras from the CSV, kept instead of dropped.
                        "rarity": fields["rarity"],
                        "date_bought": fields["date_bought"],
                        "market_price": fields["market_price"],
                        "source_list": fields["source_list"],
                        "condition_raw": fields["condition_raw"],
                    }
                )
                added_any = True
            else:
                # Texteingabe „ein Name pro Zeile".
                fields, _ = extract_row({"name": item})
                eindeutig, eintrag = _ueber_den_namen(
                    fields, folder_id, {"name": item})
                if eindeutig:
                    neu_warteschlange.append(eintrag)
                    added_any = True
                else:
                    neu_review.append(eintrag)

            BULK_PROGRESS = int((idx + 1) / total * 100)

        # Erst jetzt, in einem Schritt und unter der Sperre: so sieht niemand
        # einen halben Import, und ein gleichzeitiges „erneut auflösen" kann
        # nichts doppelt übernehmen.
        with WARTESCHLANGE_SPERRE:
            UPLOAD_QUEUE.extend(_mit_kennung(e) for e in neu_warteschlange)
            NEEDS_REVIEW.extend(_mit_kennung(e) for e in neu_review)
        if dateien:
            _merke_eingelesen(dateien, benutzer)

        BULK_PROGRESS = 100
        BULK_DONE = True
        review_note = (
            f" {len(NEEDS_REVIEW)} Zeile(n) benötigen Prüfung (Needs-Review)."
            if NEEDS_REVIEW
            else ""
        )
        if added_any:
            stueck = sum(int(e.get("quantity") or 1) for e in neu_warteschlange)
            BULK_MESSAGE = (
                f"{len(neu_warteschlange)} {'Eintrag' if len(neu_warteschlange) == 1 else 'Einträge'} "
                f"mit {stueck} {'Karte' if stueck == 1 else 'Karten'} zur Prüfung in die "
                "Warteschlange gelegt." + review_note)
        elif NEEDS_REVIEW:
            BULK_MESSAGE = "Keine Karte eindeutig aufgelöst." + review_note
        else:
            BULK_MESSAGE = "Keine Karten hinzugefügt."
        if unbekannte_sets:
            liste = ", ".join(f"{code.upper()} ({anzahl} Zeile{'n' if anzahl != 1 else ''})"
                              for code, anzahl in unbekannte_sets.most_common())
            hinweise.append(
                f"Unbekannte Sets: {liste}. Ein neues Set fehlt, solange die "
                "Kartendaten älter sind als das Set – unter System → Kartendaten "
                "aktualisieren und danach in Needs-Review „Alle erneut "
                "versuchen\".")
        gehaeuft = [(code, n) for code, n in fehlende_je_set.most_common()
                    if n >= HAEUFUNG_JE_SET]
        if gehaeuft:
            liste = ", ".join(f"{code.upper()} ({n} Zeilen)" for code, n in gehaeuft)
            hinweise.append(
                f"Karten fehlen in den Kartendaten: {liste} – "
                f"Stand der Kartendaten: {_stand_text()}. Bei neuen Sets nimmt "
                "Scryfall in der Preview-Zeit nur die vorgestellten Karten auf, "
                "den Rest erst kurz vor dem Erscheinen.")
        # Liegt es an den Kartendaten, nicht warten, bis jemand daran denkt:
        # gleich aktualisieren. Ob wirklich geladen wird, entscheidet
        # aktualisiere_von_scryfall (nur bei neuerer Fassung). Danach werden
        # die offenen Einträge von selbst erneut versucht.
        if gehaeuft or unbekannte_sets:
            if _starte_kartendaten_aktualisierung("Kartendaten werden nach dem Import aktualisiert …"):
                hinweise.append(
                    "Die Kartendaten werden jetzt automatisch aktualisiert; die "
                    "offenen Zeilen werden danach von selbst erneut versucht. "
                    "Den Fortschritt zeigt Needs-Review.")
            elif CARDDATA_STATUS["laeuft"]:
                hinweise.append(
                    "Die Kartendaten werden gerade aktualisiert; die offenen "
                    "Zeilen werden danach von selbst erneut versucht. Den "
                    "Fortschritt zeigt Needs-Review.")
        # Hinweise zu den Dateien voranstellen. Zuvor überschrieb die Meldung
        # oben jeden Lesefehler — er war dann nirgends mehr zu sehen.
        if hinweise:
            BULK_MESSAGE = " ".join(hinweise) + " " + BULK_MESSAGE
    except Exception as exc:
        BULK_DONE = True
        BULK_PROGRESS = 100
        BULK_MESSAGE = (f"Fehler bei der Verarbeitung: {exc}. Es wurde nichts "
                        "in die Warteschlange übernommen.")
    finally:
        BULK_LAEUFT = False



def _vorgabe_fuer_neuen_artikel() -> dict:
    """Vorbelegung des Formulars „Artikel hinzufuegen" aus der Adresse.

    ``?typ=display`` oeffnet das Formular gleich fuer ein Produkt. ``?position=``
    uebernimmt, was die Bestellmail ueber die Position sagt: den Namen, wie
    Cardmarket ihn schreibt, und die Sprache. Damit findet der naechste
    Bestelleingang den Artikel von selbst.

    Bewusst **nicht** uebernommen werden Menge und Preis: bestellt wurde eine
    Stueckzahl, im Regal steht eine andere, und der Preis in der Mail ist der
    Verkaufspreis, nicht der Einkaufspreis.
    """
    vorgabe: dict = {}
    typ = (request.args.get("typ") or "").strip()
    if typ in ITEM_TYPES:
        vorgabe["item_type"] = typ

    # Aus der Ordner-Ansicht: „Karte hier hinzufügen" an einem leeren Fach.
    ordner_arg = (request.args.get("ordner") or "").strip()
    seite_arg = (request.args.get("seite") or "").strip()
    platz_arg = (request.args.get("platz") or "").strip()
    if ordner_arg.isdigit():
        vorgabe["folder_id"] = int(ordner_arg)
        if seite_arg.isdigit() and platz_arg.isdigit():
            vorgabe["page"] = seite_arg
            vorgabe["slot"] = platz_arg
        if request.args.get("zurueck") == "ordner":
            vorgabe["zurueck"] = "ordner"

    position = (request.args.get("position") or "").strip()
    if position.isdigit():
        with sqlite3.connect(DB_FILE) as conn:
            conn.row_factory = sqlite3.Row
            zeile = conn.execute(
                "SELECT i.id, i.card_name, i.language, o.order_number, "
                "       o.buyer_name "
                "FROM order_items i JOIN orders o ON o.id = i.order_id "
                "WHERE i.id = ?", (int(position),)).fetchone()
        if zeile:
            name, gekuerzt = mailname_ohne_kuerzung(zeile["card_name"])
            vorgabe.update({
                "position": zeile["id"],
                "name": name,
                "cardmarket_name": name,
                "language": (zeile["language"] or "").lower(),
                "gekuerzt": gekuerzt,
                "bestellnummer": zeile["order_number"] or "",
                "kaeufer": zeile["buyer_name"] or "",
            })
            # Steht der Name genau einmal im Cardmarket-Katalog, kommen
            # Produktnummer und Artikelart von dort. Bei gekuerzten Namen und
            # bei mehreren gleichnamigen Eintraegen wird nichts ausgesucht --
            # die Vorschlagsliste zeigt die Kandidaten.
            if not gekuerzt:
                treffer = cardmarket_katalog.finde_genau(
                    name, db_path=cardmarket_katalog.DB_PATH)
                if len(treffer) == 1:
                    vorgabe["cardmarket_id"] = treffer[0]["id_product"]
                    vorgabe["kategorie"] = treffer[0]["kategorie"]
                    vorgabe.setdefault("item_type", treffer[0]["item_type"])
            vorgabe.setdefault("item_type", "display")
    return vorgabe


@app.route("/cards/add", methods=["GET", "POST"])
@login_required
def add_card_view():
    folders = list_folders()
    if request.method == "POST" and _formular_schon_benutzt(request.form.get("formular_id")):
        flash("Dieser Artikel wurde eben schon gespeichert – das Formular kam ein "
              "zweites Mal an (Doppelklick?). Nicht noch einmal angelegt.", "warning")
        return redirect(url_for("list_cards"))
    if request.method == "POST":
        folder_id = _ordner_aus_formular()
        # Der Set-Code kommt von der Karte (aus dem Formular, dort füllt ihn
        # die Kartensuche), nicht vom Ordner. Früher wurde hier der NAME des
        # Ordners eingetragen — „Star Trek" statt „trk". Damit fand keine
        # Bestellung die Karte mehr von selbst.
        set_code = normalize_set_code(request.form.get("set_code", ""))

        item_type = request.form.get("item_type", "card")
        page = request.form.get("page")
        slot = request.form.get("slot")
        storage_code = make_storage_code(folder_id, page, slot)
        location_hint = request.form.get("location_hint", "")
        if storage_code and not _platz_vorhanden(storage_code):
            flash(_platz_fehlt_text(storage_code), "error")
            return render_template(
                "card_form.html", card=None, folders=folders, folder_part="",
                page=page or "", slot=slot or "",
                vorgabe=_vorgabe_fuer_neuen_artikel())
        
        # Top up an identical card on its existing slot instead of creating a
        # new row/place (same rule as the CSV import). Identity =
        # set_code + collector_number + language + foil in the same folder;
        # condition/price are deliberately not part of it (see CLAUDE.md).
        # Products (no set_code/collector_number) always create a new row.
        neu = not (item_type == "card" and _wird_aufgestockt(
            set_code, request.form.get("collector_number", ""),
            request.form.get("language", ""), bool(request.form.get("foil")),
            folder_id))
        success = add_or_increment_card(
            request.form["name"],
            set_code,
            request.form.get("language", ""),
            request.form.get("condition", ""),
            float(request.form.get("price", 0) or 0),
            int(request.form.get("quantity", 1) or 1),
            storage_code,
            request.form.get("cardmarket_id", ""),
            folder_id,
            request.form.get("collector_number", ""),
            request.form.get("scryfall_id", ""),
            request.form.get("image_url", ""),
            bool(request.form.get("foil")),
            item_type,
            location_hint,
            cardmarket_name=request.form.get("cardmarket_name", ""),
            user=session.get("user", "system"),
        )
        if success:
            # Wohin damit: in die Tagesliste „Einzeln hinzugefügt" und in
            # die Meldung.
            with sqlite3.connect(DB_FILE) as conn:
                liste = einsortieren_modul.liste_fuer_einzelne(
                    conn, session.get("user", ""))
                karte = einsortieren_modul.vermerken(
                    conn, liste, success,
                    int(request.form.get("quantity", 1) or 1), neu)
            ziel = _ziel_meldung(karte, neu)
            if item_type == "card" and not set_code:
                flash("Ohne Set-Code kann eine Bestellung diese Karte nicht "
                      "von selbst finden – sie muss dann von Hand zugeordnet "
                      "werden. Der Set-Code lässt sich an der Karte nachtragen.",
                      "warning")
            # Aus einer Bestellposition heraus angelegt: zurueck zu ihr. Dort
            # steht der neue Artikel in der Trefferliste und wird mit einem
            # Klick zugeordnet -- von selbst zugeordnet wird nichts.
            # Aus der Ordner-Ansicht angelegt: zurück zu genau dieser Seite.
            if request.form.get("zurueck") == "ordner" and folder_id:
                flash(f"Artikel gespeichert. {ziel}")
                return _zurueck_zur_ordnerseite(folder_id, page, storage_code)
            aus_position = (request.form.get("aus_position") or "").strip()
            if aus_position.isdigit():
                flash(f"Artikel gespeichert. {ziel} Jetzt der Bestellposition zuordnen.")
                return redirect(url_for(
                    "order_item_suche", item_id=int(aus_position),
                    q=request.form["name"]))
            flash(f"Artikel gespeichert. {ziel}")
            return redirect(url_for("list_cards"))
        flash("Kein freier Lagerplatz.", "error")
    vorgabe = _vorgabe_fuer_neuen_artikel()
    return render_template(
        "card_form.html", card=None, folders=folders, folder_part="",
        page=vorgabe.get("page", ""), slot=vorgabe.get("slot", ""),
        vorgabe=vorgabe,
    )


@app.route("/cards/<int:card_id>/edit", methods=["GET", "POST"])
@login_required
def edit_card_view(card_id: int):
    card = get_card(card_id)
    folders = list_folders()
    if card is None:
        flash("Diesen Artikel gibt es nicht mehr.", "error")
        return redirect(url_for("list_cards"))
    if request.method == "POST":
        folder_id = _ordner_aus_formular()
        # Der Set-Code bleibt, wie er ist, solange das Formular nichts anderes
        # sagt. Früher wurde er bei jedem Speichern durch den NAMEN des Ordners
        # ersetzt („trk" → „Star Trek"): wer bei der Inventur nur die Menge
        # berichtigte, machte die Karte für den Bestelleingang unauffindbar.
        if "set_code" in request.form:
            set_code = normalize_set_code(request.form.get("set_code", ""))
        else:
            set_code = card[2]
        page = (request.form.get("page") or "").strip()
        slot = (request.form.get("slot") or "").strip()
        alter_platz = card[7] or ""
        bisher = re.fullmatch(r"O(\d+)-S(\d+)-P(\d+)", alter_platz)
        unveraendert = bool(
            bisher and page.isdigit() and slot.isdigit()
            and int(page) == int(bisher.group(2))
            and int(slot) == int(bisher.group(3))
            and folder_id in (None, int(bisher.group(1))))
        if unveraendert:
            # Seite und Platz wurden nicht angefasst: der Platz bleibt, wie er
            # ist — auch bei einer Zeile, der der Ordner fehlt.
            storage_code = alter_platz
        elif page or slot:
            storage_code = make_storage_code(folder_id, page, slot)
            if not storage_code:
                flash("Der Lagerplatz ist unvollständig: bitte Ordner, Seite "
                      "und Platz angeben – oder Seite und Platz leer lassen.",
                      "error")
                return redirect(url_for("edit_card_view", card_id=card_id))
            if storage_code != alter_platz and not _platz_vorhanden(storage_code):
                flash(_platz_fehlt_text(storage_code), "error")
                return redirect(url_for("edit_card_view", card_id=card_id))
        elif bisher:
            storage_code = ""          # Seite und Platz geleert: kein Platz mehr
        else:
            # Ein Platz, der nicht ins Ordner-Schema passt (z. B. „BOX-1"),
            # steht nicht in den drei Feldern — er bleibt erhalten.
            storage_code = alter_platz
        item_type = request.form.get("item_type", "card")
        location_hint = request.form.get("location_hint", "")
        
        update_card(
            card_id,
            user=session.get('user', 'system'),
            name=request.form["name"],
            set_code=set_code,
            language=request.form.get("language", ""),
            condition=request.form.get("condition", ""),
            price=float(request.form.get("price", 0) or 0),
            quantity=int(request.form.get("quantity", 1) or 1),
            storage_code=storage_code,
            cardmarket_id=request.form.get("cardmarket_id", ""),
            folder_id=folder_id,
            collector_number=request.form.get("collector_number", ""),
            scryfall_id=request.form.get("scryfall_id", ""),
            image_url=request.form.get("image_url", ""),
            foil=bool(request.form.get("foil")),
            item_type=item_type,
            location_hint=location_hint,
            cardmarket_name=request.form.get("cardmarket_name", ""),
        )
        flash("Artikel gespeichert.")
        return redirect(url_for("list_cards"))
    folder_part = page = slot = ""
    if card and card[7]:
        m = re.match(r"O(\d+)\-S(\d+)\-P(\d+)", card[7])
        if m:
            folder_part = f"O{int(m.group(1)):02d}"
            page = m.group(2)
            slot = m.group(3)
    return render_template(
        "card_form.html",
        card=card,
        folders=folders,
        folder_part=folder_part,
        page=page,
        slot=slot,
        mailnamen=_mailnamen_des_artikels(card),
    )


def _mailnamen_des_artikels(card) -> list:
    """Wie dieser Artikel in Bestellmails hiess -- als Vorschlag am Artikel.

    Quelle sind ausschliesslich die Positionen, die diesem Artikel zugeordnet
    wurden; geraten wird nichts. Der Vorschlag wird im Formular nur in die
    Felder gesetzt -- gespeichert wird erst mit „Speichern". Die Entscheidung
    faellt damit am Artikel und nicht nebenbei beim Zuordnen.

    Nur fuer Produkte: bei Einzelkarten traegt der Identitaetspfad.
    """
    if not card or len(card) < 17 or card[14] == "card":
        return []
    with sqlite3.connect(DB_FILE) as conn:
        conn.row_factory = sqlite3.Row
        zeilen = conn.execute(
            "SELECT i.card_name, COALESCE(i.language, '') AS language, "
            "       MAX(COALESCE(o.email_date, o.date_received)) AS zuletzt, "
            "       COUNT(*) AS anzahl "
            "FROM order_items i JOIN orders o ON o.id = i.order_id "
            "WHERE i.card_id = ? AND TRIM(COALESCE(i.card_name, '')) <> '' "
            "GROUP BY i.card_name, COALESCE(i.language, '') "
            "ORDER BY zuletzt DESC LIMIT 5", (card[0],)).fetchall()
    namen = []
    for z in zeilen:
        vorschlag, gekuerzt = mailname_ohne_kuerzung(z["card_name"])
        if not vorschlag:
            continue
        namen.append({
            "mailname": z["card_name"],
            "vorschlag": vorschlag,
            "gekuerzt": gekuerzt,
            "language": (z["language"] or "").lower(),
            "zuletzt": (z["zuletzt"] or "")[:10],
            "anzahl": z["anzahl"],
            "passt": produkt_passt(card[16], card[3], z["card_name"],
                                   z["language"]),
        })
    return namen


@app.route("/cards/<int:card_id>/delete", methods=["POST"])
@login_required
def delete_card_route(card_id: int):
    """Einen Artikel ganz aus dem Bestand entfernen — kein Verkauf.

    Für Berichtigungen: die Ware ist nicht (mehr) da. Nur per POST: als
    einfacher Link ließ sich die Adresse versehentlich ein zweites Mal
    aufrufen (Zurück-Taste, wiederhergestellter Tab).
    """
    karte = get_card(card_id)
    if karte is None:
        flash("Diesen Artikel gibt es nicht mehr.", "error")
        return redirect(url_for("list_cards"))
    delete_card(card_id, session.get("user", "system"))
    flash(f"„{karte[1]}“ ({karte[6] or 0} Stück) aus dem Bestand entfernt.")
    return redirect(url_for("list_cards"))


@app.route("/cards/<int:card_id>/sell", methods=["POST"])
@login_required
def sell_card_route(card_id: int):
    """Sell one copy. When the last copy is sold the row is removed and its
    slot freed (no archiving) — the client then reloads the list."""
    card = get_card(card_id)
    if not card:
        return jsonify({"error": "not found"}), 404

    user = session.get('user', 'system')
    success = sell_card(card_id, user)

    if not success:
        return jsonify({"error": "could not sell"}), 400

    # Reload; if the row is gone, the last copy was sold and removed.
    card = get_card(card_id)
    if card is None:
        return jsonify({"quantity": 0, "removed": True, "sold_out": True})
    return jsonify({"quantity": card[6], "removed": False, "sold_out": False})


@app.route("/system/backup")
@login_required
def backup_status_view():
    """Zeigt Zeitpunkt, Ergebnis und Größe des letzten Backups.

    Warnt deutlich, wenn der letzte erfolgreiche Lauf länger als 48 Stunden her
    ist — ein still ausgefallenes Backup fällt sonst niemandem auf.
    """
    return render_template("backup_status.html", status=backup_status.lies_status())


def _ki_formular_gueltig() -> bool:
    """Eigenes Formular-Token der Seite „KI-Zugang“.

    Wer hier etwas einschaltet oder einen Schlüssel erzeugt, öffnet einen
    Zugang zum Geschäft. Eine fremde Webseite soll das nicht über den
    angemeldeten Browser auslösen können.
    """
    erwartet = session.get("ki_formular", "")
    gegeben = request.form.get("ki_formular", "")
    return bool(erwartet) and hmac.compare_digest(erwartet, gegeben)


@app.route("/system/ki-zugang", methods=["GET", "POST"])
@login_required
def ki_zugang_view():
    """KI-Zugang ein- und ausschalten, Schlüssel erzeugen und widerrufen.

    Ein neuer Schlüssel wird genau einmal angezeigt — in der Antwort auf das
    Erzeugen, nicht über eine Weiterleitung, damit er nicht im Sitzungs-Cookie
    landet.
    """
    if "ki_formular" not in session:
        session["ki_formular"] = uuid.uuid4().hex
    neuer_schluessel = None
    benutzer = session.get("user") or ""
    with sqlite3.connect(DB_FILE) as conn:
        if request.method == "POST":
            if not _ki_formular_gueltig():
                flash("Das Formular war abgelaufen. Bitte noch einmal versuchen.",
                      "warning")
                return redirect(url_for("ki_zugang_view"))
            aktion = request.form.get("aktion", "")
            if aktion == "einschalten":
                ki_kern.setze_einstellung(conn, "aktiv", "1")
                flash("KI-Zugang ist eingeschaltet.", "success")
            elif aktion == "ausschalten":
                ki_kern.setze_einstellung(conn, "aktiv", "0")
                flash("KI-Zugang ist ausgeschaltet. Keine KI kann mehr lesen.",
                      "success")
            elif aktion == "kaeufernamen":
                an = request.form.get("wert") == "1"
                ki_kern.setze_einstellung(conn, "kaeufernamen", "1" if an else "0")
                flash("Käufernamen werden der KI jetzt gezeigt." if an else
                      "Käufernamen werden der KI nicht mehr gezeigt.", "success")
            elif aktion == "erzeugen":
                _, neuer_schluessel = ki_kern.erzeuge_schluessel(
                    conn, request.form.get("name", ""), ("lesen",), benutzer)
            elif aktion == "widerrufen":
                try:
                    schluessel_id = int(request.form.get("id", "0"))
                except ValueError:
                    schluessel_id = 0
                if ki_kern.widerrufe(conn, schluessel_id, benutzer):
                    flash("Schlüssel widerrufen. Er funktioniert ab sofort nicht mehr.",
                          "success")
            if neuer_schluessel is None:
                return redirect(url_for("ki_zugang_view"))
        daten = {
            "aktiv": ki_kern.ist_aktiv(conn),
            "kaeufernamen": ki_kern.einstellung(conn, "kaeufernamen") == "1",
            "schluessel": ki_kern.schluessel_liste(conn),
            "zugriffe": ki_kern.letzte_zugriffe(conn, 30),
        }
    from TCGInventory.ki_werkzeuge import register as ki_register
    basis = request.url_root.rstrip("/") + "/api/ki"
    antwort = render_template(
        "ki_zugang.html", neuer_schluessel=neuer_schluessel, basis=basis,
        werkzeuge=ki_register.alle(), formular=session["ki_formular"], **daten)
    if neuer_schluessel:
        # Die Seite mit dem Schlüssel soll in keinem Zwischenspeicher landen.
        return antwort, 200, {"Cache-Control": "no-store"}
    return antwort


@app.route("/system/bestand-pruefen")
@login_required
def bestand_pruefen_view():
    """Wo Bestand im System und Regal auseinanderlaufen — siehe bestandspruefung."""
    with sqlite3.connect(DB_FILE) as conn:
        positionen = bestandspruefung.nicht_abgezogen(conn)
        c = conn.cursor()
        for p in positionen:
            p["karte"] = None
            if p["card_id"]:
                karte = c.execute(
                    "SELECT id, name, set_code, language, foil, condition, "
                    "collector_number, storage_code, image_url, quantity "
                    "FROM cards WHERE id = ?", (p["card_id"],)).fetchone()
                p["karte"] = dict(karte) if karte else None
            # Kandidaten nur, wo noch keine (vorhandene) Karte feststeht.
            p["kandidaten"] = ([] if p["karte"]
                               else _order_item_candidates(c, p["card_name"]))
        daten = {
            "positionen": positionen,
            "set_codes": bestandspruefung.falscher_set_code(conn),
            "doppelte": bestandspruefung.doppelte_eintraege(conn),
            "plaetze": bestandspruefung.plaetze_die_es_nicht_gibt(conn),
            "alte_offene": bestandspruefung.alte_offene_bestellungen(
                conn, ORDER_CUTOFF_DAYS),
            "menge_null": bestandspruefung.menge_null(conn),
        }
    daten["korrigierbar"] = sum(1 for k in daten["set_codes"] if k["korrektur"])
    daten["kartendaten"] = card_scanner.kartendaten_vorhanden()
    return render_template("bestand_pruefen.html", frist_tage=ORDER_CUTOFF_DAYS,
                           **daten)


def _pruefung_ausfuehren(aktion, erfolg: str):
    """Eine Aktion der Prüfseite ausführen und zur Seite zurückkehren."""
    with sqlite3.connect(DB_FILE) as conn:
        try:
            ergebnis = aktion(conn)
        except bestandspruefung.PruefFehler as exc:
            flash(str(exc), "error")
        else:
            flash(erfolg.format(e=ergebnis), "success")
    return redirect(url_for("bestand_pruefen_view"))


@app.route("/system/bestand-pruefen/position/<int:item_id>/ausbuchen", methods=["POST"])
@login_required
def bestand_position_ausbuchen(item_id: int):
    karte = (request.form.get("card_id") or "").strip()
    if not karte.isdigit():
        flash("Bitte zuerst die Karte wählen, die verkauft wurde.", "error")
        return redirect(url_for("bestand_pruefen_view"))
    benutzer = session.get("user", "system")
    with sqlite3.connect(DB_FILE) as conn:
        try:
            ergebnis = bestandspruefung.nachtraeglich_ausbuchen(
                conn, item_id, int(karte), benutzer)
        except bestandspruefung.PruefFehler as exc:
            flash(str(exc), "error")
            return redirect(url_for("bestand_pruefen_view"))
    if ergebnis["offen"]:
        flash(f"{ergebnis['abgezogen']} Exemplar(e) nachträglich abgezogen. "
              f"{ergebnis['offen']} konnte(n) nicht abgezogen werden – der "
              f"Bestand gab nicht mehr her.", "warning")
    else:
        flash(f"{ergebnis['abgezogen']} Exemplar(e) nachträglich abgezogen.",
              "success")
    return redirect(url_for("bestand_pruefen_view"))


@app.route("/system/bestand-pruefen/position/<int:item_id>/erledigt", methods=["POST"])
@login_required
def bestand_position_erledigt(item_id: int):
    benutzer = session.get("user", "system")
    return _pruefung_ausfuehren(
        lambda conn: bestandspruefung.als_erledigt_markieren(conn, item_id, benutzer),
        "Als erledigt vermerkt – der Bestand wurde nicht verändert.")


@app.route("/system/bestand-pruefen/karte/<int:card_id>/set-code", methods=["POST"])
@login_required
def bestand_set_code(card_id: int):
    benutzer = session.get("user", "system")
    return _pruefung_ausfuehren(
        lambda conn: bestandspruefung.set_code_wiederherstellen(conn, card_id, benutzer),
        "Set-Code „{e}“ wiederhergestellt.")


@app.route("/system/bestand-pruefen/set-codes", methods=["POST"])
@login_required
def bestand_alle_set_codes():
    benutzer = session.get("user", "system")
    return _pruefung_ausfuehren(
        lambda conn: bestandspruefung.alle_set_codes_wiederherstellen(conn, benutzer),
        "{e} Set-Code(s) wiederhergestellt.")


@app.route("/system/inventar-aufraeumen", methods=["GET", "POST"])
@login_required
def inventory_cleanup_view():
    """One-time housekeeping: remove legacy archived / sold-out rows and free
    their storage slots. Runs only on explicit confirmation, never automatically."""
    if request.method == "POST":
        removed, freed = cleanup_archived(session.get("user", "system"))
        flash(
            f"Aufgeräumt: {removed} archivierte Zeile(n) entfernt, "
            f"{freed} Lagerplatz/-plätze wieder freigegeben.",
            "success",
        )
        return redirect(url_for("inventory_cleanup_view"))
    return render_template("inventory_cleanup.html", archived_count=count_archived())


@app.route("/folders/delete/<int:folder_id>", methods=["POST"])
@login_required
def delete_folder_view(folder_id: int):
    """Einen Ordner samt seinen Karten und Plätzen löschen.

    Nur per POST und mit Rückfrage im Formular. Als Link neben „Speichern"
    genügte ein Fehlklick für einen ganzen Ordner — und weil Ordner-Nummern
    neu vergeben werden, traf derselbe Link später einen anderen Ordner.
    """
    with sqlite3.connect(DB_FILE) as conn:
        zeile = conn.execute("SELECT name FROM folders WHERE id = ?",
                             (folder_id,)).fetchone()
        zeilen, stueck = conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(quantity), 0) FROM cards "
            "WHERE folder_id = ?", (folder_id,)).fetchone()
    if not zeile:
        flash("Diesen Ordner gibt es nicht.", "error")
        return redirect(url_for("list_folders_view"))
    # Die Karten einzeln mit Namen ins Protokoll (delete_card), der Ordner
    # selbst mit einer eigenen Zeile.
    log_audit(None, session.get("user", "system"), "ordner-geloescht", "folder",
              f"{zeile[0]} (Nr. {folder_id})",
              f"{zeilen} Einträge, {stueck} Stück entfernt")
    delete_folder(folder_id, session.get("user", "system"))
    flash(f"Ordner „{zeile[0]}“ gelöscht – {zeilen} Einträge mit {stueck} "
          f"Karten aus dem Bestand entfernt.", "warning" if zeilen else None)
    return redirect(url_for("list_folders_view"))


# ---------------------------------------------------------------------------
# Ordner-Ansicht und Inventur (siehe ordneransicht.py)
# ---------------------------------------------------------------------------
@app.template_filter("platz_url")
def platz_url_filter(code) -> str:
    """Adresse der Ordner-Ansicht, die genau dieses Fach zeigt — oder ``""``."""
    teile = ordneransicht.platz_teile(code)
    if not teile:
        return ""
    return (url_for("ordner_ansicht", folder_id=teile[0], seite=teile[1])
            + "#" + (code or "").strip())


@app.route("/ordner/<int:folder_id>")
@login_required
def ordner_ansicht(folder_id: int):
    """Eine Ordnerseite als Raster mit den Karten auf ihren Plätzen."""
    inventur = request.args.get("inventur") == "1"
    suche = (request.args.get("q") or "").strip()
    # Aus einer Einsortier-Liste aufgerufen: deren Karten hier markieren.
    neu_liste = (request.args.get("neu") or "").strip()
    with sqlite3.connect(DB_FILE) as conn:
        info = ordneransicht.ordner(conn, folder_id)
        if info is None:
            flash("Diesen Ordner gibt es nicht.", "error")
            return redirect(url_for("list_folders_view"))
        anzahl = ordneransicht.seitenzahl(conn, folder_id)
        try:
            nummer = int(request.args.get("seite", 1))
        except (TypeError, ValueError):
            nummer = 1
        nummer = min(max(1, nummer), anzahl)
        daten = ordneransicht.seite(conn, folder_id, nummer)
        seiten = ordneransicht.uebersicht(conn, folder_id)
        stand = ordneransicht.fortschritt(conn, folder_id)
        treffer = ordneransicht.suche(conn, folder_id, suche) if suche else []
        neue, neue_seiten, neu_titel = {}, set(), ""
        if neu_liste:
            neue = einsortieren_modul.offen_im_ordner(conn, neu_liste, folder_id)
            neue_seiten = einsortieren_modul.seiten_mit_offenen(conn, neu_liste, folder_id)
            zeile = conn.execute("SELECT titel FROM einsortier_listen WHERE id = ?",
                                 (neu_liste,)).fetchone()
            neu_titel = zeile[0] if zeile else ""
            if not zeile:
                neu_liste = ""
    return render_template(
        "ordner_ansicht.html", ordner=info, nummer=nummer, anzahl=anzahl,
        inventur=inventur, seiten=seiten, stand=stand, suche=suche,
        treffer=treffer, neu_liste=neu_liste, neue=neue,
        neue_seiten=neue_seiten, neu_titel=neu_titel,
        neue_seiten_text=einsortieren_modul.seiten_text(neue_seiten), **daten)


def _zurueck_zur_ordnerseite(folder_id: int, nummer, code: str = ""):
    try:
        nummer = max(1, int(nummer))
    except (TypeError, ValueError):
        nummer = 1
    ziel = url_for("ordner_ansicht", folder_id=folder_id, seite=nummer, inventur=1)
    anker = (code or "").strip()
    return redirect(ziel + (f"#{anker}" if ordneransicht.platz_teile(anker) else ""))


@app.route("/ordner/<int:folder_id>/karte/<int:card_id>/<aktion>", methods=["POST"])
@login_required
def ordner_karte_aktion(folder_id: int, card_id: int, aktion: str):
    """Inventur an einer Karte: ``plus``, ``minus``, ``stimmt`` oder ``fehlt``."""
    benutzer = session.get("user", "system")
    if aktion not in ("plus", "minus", "stimmt", "fehlt"):
        flash("Unbekannte Aktion.", "error")
        return _zurueck_zur_ordnerseite(folder_id, request.form.get("seite"))
    with sqlite3.connect(DB_FILE) as conn:
        try:
            if aktion == "plus":
                ordneransicht.menge_aendern(conn, folder_id, card_id, +1, benutzer)
            elif aktion == "minus":
                ordneransicht.menge_aendern(conn, folder_id, card_id, -1, benutzer)
            elif aktion == "stimmt":
                ordneransicht.bestaetigen(conn, folder_id, card_id, benutzer)
            else:
                karte = ordneransicht.fehlt(conn, folder_id, card_id, benutzer)
                flash(f"„{karte['name']}“ ({karte['quantity'] or 0} Stück) fehlt "
                      f"und wurde aus dem Bestand entfernt.", "warning")
        except ordneransicht.OrdnerFehler as exc:
            flash(str(exc), "error")
    return _zurueck_zur_ordnerseite(folder_id, request.form.get("seite"),
                                    request.form.get("platz"))


@app.route("/ordner/<int:folder_id>/seite/<int:nummer>/geprueft", methods=["POST"])
@login_required
def ordner_seite_geprueft(folder_id: int, nummer: int):
    """Alles auf der Seite stimmt — vermerken und zur nächsten Seite."""
    with sqlite3.connect(DB_FILE) as conn:
        try:
            karten = ordneransicht.seite_geprueft(
                conn, folder_id, nummer, session.get("user", "system"))
        except ordneransicht.OrdnerFehler as exc:
            flash(str(exc), "error")
            return _zurueck_zur_ordnerseite(folder_id, nummer)
        anzahl = ordneransicht.seitenzahl(conn, folder_id)
    if nummer < anzahl:
        flash(f"Seite {nummer} geprüft ({karten} Karten). Weiter mit Seite {nummer + 1}.",
              "success")
        return _zurueck_zur_ordnerseite(folder_id, nummer + 1)
    flash(f"Seite {nummer} geprüft ({karten} Karten) – das war die letzte Seite.",
          "success")
    return _zurueck_zur_ordnerseite(folder_id, nummer)


@app.route("/ordner/<int:folder_id>/inventur/neu", methods=["POST"])
@login_required
def ordner_inventur_neu(folder_id: int):
    """Eine neue Inventur beginnen: der Fortschritt beginnt bei null."""
    with sqlite3.connect(DB_FILE) as conn:
        try:
            ordneransicht.inventur_beginnen(conn, folder_id,
                                            session.get("user", "system"))
        except ordneransicht.OrdnerFehler as exc:
            flash(str(exc), "error")
            return redirect(url_for("list_folders_view"))
    flash("Neue Inventur begonnen. Die Mengen bleiben, wie sie sind – nur der "
          "Fortschritt beginnt bei null.", "success")
    return _zurueck_zur_ordnerseite(folder_id, 1)


# Spaltenreihenfolge der Abfrage in list_folders_view; die Vorlage greift
# numerisch darauf zu, deshalb stehen die Namen hier.
_SP_NAME, _SP_PLATZ, _SP_NUMMER = 1, 4, 5

#: Sortierungen der Ordner-Übersicht. Jede hat einen zweiten Schlüssel — sonst
#: stünden Karten, die sich einen Platz teilen, in zufälliger Reihenfolge.
_ORDNER_SORTIERUNG = {
    # Voreinstellung: wie im Ordner. Erst der Platz, innerhalb eines Platzes
    # alphabetisch.
    "storage": lambda k: (sortierung.platz(k[_SP_PLATZ]),
                          sortierung.alphabet(k[_SP_NAME])),
    "name":    lambda k: (sortierung.alphabet(k[_SP_NAME]),
                          sortierung.platz(k[_SP_PLATZ])),
    "id":      lambda k: (sortierung.nummer(k[_SP_NUMMER]),
                          sortierung.alphabet(k[_SP_NAME])),
}


@app.route("/folders")
@login_required
def list_folders_view():
    # Ein Ordner ist ein physisches Binder: die Reihenfolge auf dem Bildschirm
    # soll der Reihenfolge in der Hand entsprechen.
    sort = request.args.get("sort", "storage")
    search = request.args.get("q", "").strip()
    schluessel = _ORDNER_SORTIERUNG.get(sort, _ORDNER_SORTIERUNG["storage"])

    folders = list_folders()
    folder_cards = {}
    with sqlite3.connect(DB_FILE) as conn:
        c = conn.cursor()
        for fid, _, _ in folders:
            query = (
                "SELECT id, name, set_code, quantity, storage_code, collector_number, foil, image_url FROM cards "
                "WHERE folder_id=?"
            )
            params = [fid]
            if search:
                query += (
                    " AND (collector_number LIKE ? OR storage_code LIKE ? OR name LIKE ?)"
                )
                like = f"%{search}%"
                params.extend([like, like, like])
            c.execute(query, params)
            # Sortiert wird in Python: SQLite vergleicht Text zeichenweise und
            # brächte S10 vor S2, Kleinbuchstaben hinter Z und Karten ohne
            # Platz nach ganz oben. Siehe sortierung.py.
            folder_cards[fid] = sorted(c.fetchall(), key=schluessel)
        # Einzelkarten ohne Platz je Ordner — dafür gibt es „Plätze vergeben".
        try:
            ohne_platz = dict(c.execute(
                "SELECT folder_id, COUNT(*) FROM cards "
                "WHERE COALESCE(item_type, 'card') = 'card' "
                "AND COALESCE(storage_code, '') = '' AND quantity > 0 "
                "AND folder_id IS NOT NULL GROUP BY folder_id").fetchall())
        except sqlite3.OperationalError:
            ohne_platz = {}                  # sehr alte Datenbank ohne Artikelart
    return render_template(
        "folders.html",
        folders=folders,
        folder_cards=folder_cards,
        sort=sort,
        search=search,
        ohne_platz=ohne_platz,
    )


@app.route("/folders/add", methods=["GET", "POST"])
@login_required
def add_folder_view():
    if request.method == "POST":
        name = request.form["name"]
        pages = int(request.form.get("pages", "1"))
        folder_id = add_folder(name, pages)
        if folder_id is not None:
            create_binder(folder_id, pages)
        flash("Ordner angelegt.")
        return redirect(url_for("list_folders_view"))
    return render_template("folder_form.html")


@app.route("/folders/edit/<int:folder_id>", methods=["GET", "POST"])
@login_required
def edit_folder_view(folder_id: int):
    with sqlite3.connect(DB_FILE) as conn:
        c = conn.cursor()
        c.execute("SELECT id, name, pages FROM folders WHERE id=?", (folder_id,))
        folder = c.fetchone()
    if not folder:
        flash("Diesen Ordner gibt es nicht.", "error")
        return redirect(url_for("list_folders_view"))
    if request.method == "POST":
        pages = int(request.form.get("pages", folder[2] or 0))
        new_id_val = request.form.get("id")
        new_id = int(new_id_val) if new_id_val and new_id_val.isdigit() else None
        if edit_folder(folder_id, request.form["name"], pages, new_id):
            flash("Ordner gespeichert.")
            # Mehr Seiten: Karten, die beim Import keinen Platz bekamen, bekommen
            # jetzt die neuen. Früher legte das nur freie Plätze an, und die
            # Karten blieben ohne Platz.
            if pages > (folder[2] or 0):
                liste = _plaetze_vergeben_und_melden(new_id or folder_id)
                if liste:
                    return redirect(url_for("einsortier_liste", liste=liste))
        else:
            flash("Nicht gespeichert: die Ordner-Nummer ist schon vergeben.", "error")
        return redirect(url_for("list_folders_view"))
    with sqlite3.connect(DB_FILE) as conn:
        zeilen, stueck = conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(quantity), 0) FROM cards "
            "WHERE folder_id = ?", (folder_id,)).fetchone()
    return render_template("folder_form.html", folder=folder,
                           karten={"zeilen": zeilen, "stueck": stueck})


def _plaetze_vergeben_und_melden(ordner_id: int):
    """Freie Plätze an die Karten des Ordners ohne Platz vergeben und melden.

    Gibt die Einsortier-Liste zurück, in der die neuen Plätze stehen (oder
    ``None``, wenn nichts vergeben wurde).
    """
    benutzer = session.get("user", "system")
    vergeben = lager_manager.plaetze_vergeben(ordner_id, benutzer)
    offen = len(lager_manager.ohne_platz(ordner_id))
    if not vergeben:
        if offen:
            flash(f"{offen} {'Karte hat' if offen == 1 else 'Karten haben'} keinen "
                  f"Platz, und im Ordner ist kein Fach mehr frei. Es fehlen "
                  f"{-(-offen // PLAETZE_JE_SEITE)} Seite(n).", "warning")
        return None
    with sqlite3.connect(DB_FILE) as conn:
        zeile = conn.execute("SELECT name FROM folders WHERE id = ?",
                             (ordner_id,)).fetchone()
        name = zeile[0] if zeile else str(ordner_id)
        jetzt = datetime.now()
        liste = einsortieren_modul.plaetze_nachtragen(
            conn, vergeben,
            f"Plätze vergeben: Ordner „{name}“, {jetzt:%d.%m.%Y}, {jetzt:%H:%M} Uhr "
            f"({len(vergeben)} Karten)", benutzer)
    meldung = (f"{len(vergeben)} {'Karte ohne Platz hat' if len(vergeben) == 1 else 'Karten ohne Platz haben'} "
               f"jetzt einen Platz bekommen ({vergeben[0][1]}"
               f"{' bis ' + vergeben[-1][1] if len(vergeben) > 1 else ''}). "
               "Die Einsortier-Liste zeigt, wohin.")
    if offen:
        meldung += (f" {offen} {'hat' if offen == 1 else 'haben'} noch keinen – dafür "
                    f"fehlen {-(-offen // PLAETZE_JE_SEITE)} Seite(n).")
    flash(meldung, "warning" if offen else "success")
    return liste


@app.route("/folders/<int:folder_id>/plaetze-vergeben", methods=["POST"])
@login_required
def ordner_plaetze_vergeben(folder_id: int):
    """Karten dieses Ordners ohne Platz bekommen die freien Plätze."""
    liste = _plaetze_vergeben_und_melden(folder_id)
    if liste:
        return redirect(url_for("einsortier_liste", liste=liste))
    ziel = lokaler_pfad(request.referrer) or url_for("list_folders_view")
    return redirect(ziel)


@app.route("/folders/<int:folder_id>/seiten-ergaenzen", methods=["POST"])
@login_required
def ordner_seiten_ergaenzen(folder_id: int):
    """Dem Ordner Seiten hinzufügen — aus der Warteschlange oder der Einsortier-Liste.

    ``zurueck=warteschlange``: die Seiten sind für die Karten in der
    Warteschlange; vergeben werden sie beim Übernehmen.
    Sonst bekommen die Karten des Ordners ohne Platz die neuen Plätze sofort.
    """
    try:
        seiten = int(request.form.get("seiten", 0))
    except (TypeError, ValueError):
        seiten = 0
    with sqlite3.connect(DB_FILE) as conn:
        zeile = conn.execute("SELECT name, pages FROM folders WHERE id = ?",
                             (folder_id,)).fetchone()
    if not zeile or not 1 <= seiten <= 100:
        flash("Seiten konnten nicht hinzugefügt werden.", "error")
        return redirect(lokaler_pfad(request.referrer) or url_for("list_folders_view"))
    vorher = zeile[1] or 0
    edit_folder(folder_id, zeile[0], vorher + seiten)
    flash(f"Ordner „{zeile[0]}“: {seiten} {'Seite' if seiten == 1 else 'Seiten'} "
          f"hinzugefügt (jetzt {vorher + seiten}).", "success")
    if request.form.get("zurueck") == "warteschlange":
        return redirect(url_for("upload_queue_view"))
    liste = _plaetze_vergeben_und_melden(folder_id)
    if liste:
        return redirect(url_for("einsortier_liste", liste=liste))
    return redirect(lokaler_pfad(request.referrer) or url_for("list_folders_view"))


@app.route("/storage/add", methods=["GET", "POST"])
@login_required
def add_storage_view():
    if request.method == "POST":
        add_storage_slot(request.form["code"])
        flash("Storage slot added")
        return redirect(url_for("list_cards"))
    return render_template("storage_form.html")


@app.route("/cards/bulk_add", methods=["GET", "POST"])
@login_required
def bulk_add_view():
    folders = list_folders()
    if request.method == "POST":
        global BULK_PROGRESS, BULK_DONE, BULK_MESSAGE, BULK_LAEUFT

        form_data = request.form.to_dict()
        # Die Dateien werden hier nur gelesen. Verarbeitet werden sie im
        # Hintergrundlauf — an **einer** Stelle für JSON, CSV und Texteingabe.
        json_file = request.files.get("json_file")
        csv_file = request.files.get("csv_file")
        json_bytes = json_file.read() if json_file and json_file.filename else None
        csv_bytes = csv_file.read() if csv_file and csv_file.filename else None

        # Dieselbe Datei noch einmal? Dann würden alle Karten, die schon im
        # Bestand sind, ein zweites Mal gezählt. Nur mit ausdrücklichem
        # Häkchen — etwa wenn die Warteschlange damals geleert wurde.
        dateien = [(f.filename, _fingerabdruck(inhalt))
                   for f, inhalt in ((json_file, json_bytes), (csv_file, csv_bytes))
                   if inhalt]
        if dateien and request.form.get("erneut") != "1":
            frueher = _frueher_eingelesen(dateien)
            if frueher:
                return render_template("bulk_add.html", folders=folders,
                                       schon_eingelesen=frueher)

        with WARTESCHLANGE_SPERRE:
            if BULK_LAEUFT:
                # Doppelklick oder zweiter Tab: nicht noch einmal starten,
                # sondern den laufenden Import zeigen.
                flash("Es läuft bereits ein Import – dieser Upload wurde nicht "
                      "noch einmal gestartet.", "warning")
                return render_template("bulk_add_progress.html")
            BULK_LAEUFT = True
            BULK_PROGRESS = 0
            BULK_DONE = False
            BULK_MESSAGE = None

        try:
            threading.Thread(
                target=_process_bulk_upload,
                args=(form_data, json_bytes, csv_bytes, dateien,
                      session.get("user", "system")),
                daemon=True,
            ).start()
        except Exception:
            BULK_LAEUFT = False
            raise

        return render_template("bulk_add_progress.html")
    return render_template("bulk_add.html", folders=folders)

@app.route("/cards/bulk_add/progress")
@login_required
def bulk_add_progress():
    global BULK_MESSAGE
    if BULK_DONE and BULK_MESSAGE:
        flash(BULK_MESSAGE)
        BULK_MESSAGE = None
    return jsonify({"percent": int(BULK_PROGRESS), "done": BULK_DONE})



@app.route("/cards/upload_queue")
@login_required
def upload_queue_view():
    """Display queued cards from the bulk upload."""
    search = request.args.get("q", "").strip()
    with WARTESCHLANGE_SPERRE:
        abgleich = _abgleich_warteschlange()
        enumerated_queue = list(enumerate(UPLOAD_QUEUE))
        gesamt = len(UPLOAD_QUEUE)
    if search:
        enumerated_queue = [
            (i, c)
            for i, c in enumerated_queue
            if search.lower() in c.get("name", "").lower()
        ]
    schon_da = sum(1 for a in abgleich.values() if a["im_bestand"] is not None)
    doppelt = sum(1 for a in abgleich.values() if a["doppelt"])
    neue = gesamt - sum(1 for a in abgleich.values()
                        if a["im_bestand"] is not None or a["doppelt"])
    # Einträge sind Zeilen der Datei; eine Zeile kann mehrere Karten tragen
    # („2× Horta"). Beides wird gezeigt — sonst wirkt eine Datei mit 28 Karten
    # in 26 Zeilen, als fehlten zwei.
    with WARTESCHLANGE_SPERRE:
        stueck = sum(_menge_als_zahl(e.get("quantity")) for e in UPLOAD_QUEUE)
    return render_template("upload_queue.html", queue=enumerated_queue,
                           search=search, platzbedarf=_platzbedarf(),
                           abgleich=abgleich, schon_da=schon_da,
                           doppelt=doppelt, neue=neue, gesamt=gesamt,
                           stueck=stueck)


def _menge_als_zahl(wert) -> int:
    try:
        return max(1, int(wert))
    except (TypeError, ValueError):
        return 1


def _ordner_als_zahl(wert):
    text = str(wert if wert is not None else "").strip()
    return int(text) if text.isdigit() else None


def _abgleich_warteschlange() -> dict:
    """Je Eintrag der Warteschlange: liegt diese Karte schon im Bestand?

    Ergebnis ``{uid: {"im_bestand": Menge oder None, "doppelt": bool}}``.

    * ``im_bestand`` — so viele Exemplare dieser Identität (Set, Nummer,
      Sprache, Foil) liegen im Zielordner schon. „Übernehmen" erhöht dort die
      Menge.
    * ``doppelt`` — dieselbe Identität steht weiter oben schon einmal in der
      Warteschlange.

    Beides kann richtig sein (eine zweite Lieferung derselben Karte), darf
    aber nicht unsichtbar bleiben: genau so kamen beim zweiten Einlesen
    derselben Datei Karten doppelt in den Bestand.

    Aufrufen nur unter ``WARTESCHLANGE_SPERRE``.
    """
    ergebnis: dict = {}
    gesehen: set = set()
    with sqlite3.connect(DB_FILE) as conn:
        for eintrag in UPLOAD_QUEUE:
            uid = _mit_kennung(eintrag)["uid"]
            set_code = (eintrag.get("set_code") or "").strip()
            nummer = str(eintrag.get("collector_number") or "").strip()
            if eintrag.get("item_type", "card") != "card" or not (set_code and nummer):
                continue
            ordner = _ordner_als_zahl(eintrag.get("folder_id"))
            sprache = eintrag.get("language") or ""
            foil = int(bool(eintrag.get("foil")))
            schluessel = (set_code.lower(), nummer, sprache, foil, ordner)
            abfrage = ("SELECT COUNT(*), COALESCE(SUM(quantity), 0) FROM cards "
                       "WHERE set_code IN (?, ?, ?) AND collector_number = ? "
                       "AND language = ? AND foil = ? AND ")
            werte = [set_code, set_code.lower(), set_code.upper(), nummer,
                     sprache, foil]
            if ordner is None:
                abfrage += "(folder_id IS NULL OR folder_id = '')"
            else:
                abfrage += "folder_id = ?"
                werte.append(ordner)
            zeilen, menge = conn.execute(abfrage, werte).fetchone()
            ergebnis[uid] = {"im_bestand": menge if zeilen else None,
                             "doppelt": schluessel in gesehen}
            gesehen.add(schluessel)
    return ergebnis


#: Plätze je Mappenseite (siehe ``create_binder``).
PLAETZE_JE_SEITE = 9


def _platzbedarf() -> list:
    """Je Zielordner: wie viele Lagerplätze die Warteschlange braucht.

    Reicht der Platz nicht, kommen die überzähligen Karten **ohne Lagerplatz**
    in den Bestand — das ist gewollt möglich, soll aber vorher zu sehen sein
    und nicht erst auffallen, wenn eine Bestellung „Kein Lagerort" zeigt.

    Gezählt wird, was wirklich einen neuen Platz belegt: jede Identität
    (Set, Nummer, Sprache, Foil) einmal je Ordner. Was dort schon liegt,
    erhöht nur die Menge und braucht keinen Platz — dieselbe Regel wie in
    ``add_or_increment_card``.
    """
    bedarf: dict = {}
    with sqlite3.connect(DB_FILE) as conn:
        for nr, karte in enumerate(UPLOAD_QUEUE):
            if karte.get("item_type", "card") != "card" or karte.get("storage_code"):
                continue
            try:
                ordner = int(karte.get("folder_id")) if karte.get("folder_id") else None
            except (TypeError, ValueError):
                ordner = None
            plaetze = bedarf.setdefault(ordner, set())
            set_code = karte.get("set_code", "")
            nummer = karte.get("collector_number", "")
            if not (set_code and nummer):
                plaetze.add(("ohne-identitaet", nr))
                continue
            identitaet = (set_code, nummer, karte.get("language", ""),
                          int(bool(karte.get("foil"))))
            abfrage = ("SELECT 1 FROM cards WHERE set_code = ? AND "
                       "collector_number = ? AND language = ? AND foil = ? AND ")
            werte = list(identitaet)
            if ordner is None:
                abfrage += "folder_id IS NULL"
            else:
                abfrage += "folder_id = ?"
                werte.append(ordner)
            if conn.execute(abfrage + " LIMIT 1", werte).fetchone() is None:
                plaetze.add(identitaet)

        namen = {zeile[0]: zeile[1] for zeile in
                 conn.execute("SELECT id, name FROM folders")}
        ergebnis = []
        for ordner, plaetze in sorted(bedarf.items(),
                                      key=lambda p: (p[0] is None, p[0] or 0)):
            frei = 0
            if ordner is not None:
                # Dieselbe Zählung wie bei der Vergabe: ohne übrig gebliebene
                # Plätze ab P10 und ohne Plätze, auf denen schon eine Karte liegt.
                frei = len(lager_manager.freie_plaetze(f"O{ordner:02d}-"))
            fehlen = max(len(plaetze) - frei, 0)
            ergebnis.append({
                "ordner_id": ordner,
                "name": namen.get(ordner, ""),
                "gebraucht": len(plaetze),
                "frei": frei,
                "fehlen": fehlen,
                "seiten": -(-fehlen // PLAETZE_JE_SEITE),      # aufgerundet
            })
    return ergebnis


def _hoechste_karten_id() -> int:
    with sqlite3.connect(DB_FILE) as conn:
        return conn.execute("SELECT COALESCE(MAX(id), 0) FROM cards").fetchone()[0]


def _ohne_lagerplatz_seit(karten_id: int) -> tuple:
    """Seit ``karten_id`` angelegte Karten ohne Lagerplatz: (Zeilen, Stück)."""
    with sqlite3.connect(DB_FILE) as conn:
        zeilen, stueck = conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(quantity), 0) FROM cards "
            "WHERE id > ? AND item_type = 'card' "
            "AND COALESCE(storage_code, '') = ''", (karten_id,)).fetchone()
    return zeilen, stueck


def _melde_fehlende_plaetze(karten_id: int) -> None:
    """Sagen, wenn eben übernommene Karten keinen Lagerplatz bekommen haben.

    ``add_card`` speichert eine Karte auch ohne Platz — bewusst, damit ein
    voller Ordner den Import nicht abbricht. Bisher stand das nur in der
    Konsole; in der Oberfläche hieß es „übernommen".
    """
    zeilen, stueck = _ohne_lagerplatz_seit(karten_id)
    if zeilen:
        flash(
            f"Achtung: {zeilen} {'Eintrag' if zeilen == 1 else 'Einträge'} mit "
            f"{stueck} Karte{'n' if stueck != 1 else ''} ohne Lagerplatz übernommen – im "
            "Zielordner war kein Platz mehr frei, oder es war keiner gewählt. "
            "Beim Ordner Seiten hinzufügen – dann bekommen sie die neuen Plätze "
            "von selbst (oder unter Ordner „Plätze vergeben“).", "warning")


@app.route("/cards/upload_queue/foil/<int:index>", methods=["POST"])
@login_required
def toggle_queued_foil(index: int):
    """Toggle the foil flag for a queued card."""
    with WARTESCHLANGE_SPERRE:
        stelle = _stelle_von(UPLOAD_QUEUE, index, request.form.get("uid"))
        if stelle is None:
            return ("", 404)
        # Das Formular schickt ein verstecktes „0" und, wenn angehakt, „1".
        UPLOAD_QUEUE[stelle]["foil"] = "1" in request.form.getlist("foil")
    return ("", 204)


@app.route("/cards/upload_queue/edit/<int:index>", methods=["GET", "POST"])
@login_required
def edit_queued_card(index: int):
    """Edit details of a queued card before adding it."""
    with WARTESCHLANGE_SPERRE:
        stelle = _stelle_von(UPLOAD_QUEUE, index,
                             request.form.get("uid") or request.args.get("uid"))
        if stelle is None:
            flash("Dieser Eintrag steht nicht mehr in der Warteschlange.", "warning")
            return redirect(url_for("upload_queue_view"))
        card = _mit_kennung(UPLOAD_QUEUE[stelle])

    folders = list_folders()

    if request.method == "POST":
        folder_id = request.form.get("folder_id") or None
        # Wie beim Bearbeiten im Bestand: der Set-Code gehört zur Karte und
        # wird nicht durch den Namen des Zielordners ersetzt.
        if "set_code" in request.form:
            set_code = normalize_set_code(request.form.get("set_code", ""))
        else:
            set_code = card.get("set_code", "")

        card.update(
            {
                "name": request.form["name"],
                "language": request.form.get("language", ""),
                "condition": request.form.get("condition", ""),
                "price": float(request.form.get("price", 0) or 0),
                "quantity": int(request.form.get("quantity", 1) or 1),
                "cardmarket_id": request.form.get("cardmarket_id", ""),
                "folder_id": folder_id,
                "set_code": set_code,
                "collector_number": request.form.get("collector_number", ""),
                "scryfall_id": request.form.get("scryfall_id", ""),
                "image_url": request.form.get("image_url", ""),
                "foil": bool(request.form.get("foil")),
            }
        )
        flash("Eintrag gespeichert.")
        return redirect(url_for("upload_queue_view"))

    tuple_card = (
        0,
        card.get("name", ""),
        card.get("set_code", ""),
        card.get("language", ""),
        card.get("condition", ""),
        card.get("price", 0),
        card.get("quantity", 1),
        "",
        card.get("cardmarket_id", ""),
        card.get("folder_id"),
        card.get("collector_number", ""),
        card.get("scryfall_id", ""),
        card.get("image_url", ""),
        int(card.get("foil", 0)),
    )
    folder_part = ""
    if card.get("folder_id"):
        folder_part = f"O{int(card['folder_id']):02d}"
    return render_template(
        "card_form.html",
        card=tuple_card,
        folders=folders,
        folder_part=folder_part,
        page="",
        slot="",
        queue_uid=card.get("uid"),
    )


def _wird_aufgestockt(set_code, nummer, sprache, foil, ordner) -> bool:
    """Liegt diese Karte im Ordner schon? Dann erhöht die Übernahme nur die Menge."""
    if not (set_code and nummer):
        return False
    return lager_manager.find_card_by_identity(
        set_code, nummer, sprache, foil, ordner) is not None


def _ziel_meldung(karte: dict | None, neu: bool) -> str:
    """Wohin die eben übernommene Karte gehört — als Satz für die Meldung."""
    if not karte:
        return ""
    ziel = einsortieren_modul.ziel_text(karte.get("storage_code"),
                                        karte.get("location_hint"),
                                        karte.get("ordner"))
    if not ziel:
        return ("Kein Lagerplatz frei – bitte an der Karte Seite und Platz "
                "eintragen.")
    if neu:
        return f"Einsortieren: {ziel}."
    return (f"Zu den vorhandenen Exemplaren: {ziel} – jetzt "
            f"{karte.get('quantity')} Stück.")


def _uebernimm(card: dict) -> tuple:
    """Einen Eintrag der Warteschlange in den Bestand übernehmen.

    Gibt ``(Kartennummer, neu)`` zurück — ``neu`` heißt: eigene Zeile und
    eigenes Fach; sonst lag die Karte schon und nur die Menge stieg.
    """
    ordner = _ordner_als_zahl(card.get("folder_id"))
    neu = not (card.get("item_type", "card") == "card" and _wird_aufgestockt(
        card.get("set_code", ""), card.get("collector_number", ""),
        card.get("language", ""), card.get("foil", False), ordner))
    card_id = add_or_increment_card(
        card["name"],
        card.get("set_code", ""),
        card.get("language", ""),
        card.get("condition", ""),
        card.get("price", 0) or 0,
        card.get("quantity", 1),
        card.get("storage_code", None),
        card.get("cardmarket_id", ""),
        _ordner_als_zahl(card.get("folder_id")),
        card.get("collector_number", ""),
        card.get("scryfall_id", ""),
        card.get("image_url", ""),
        card.get("foil", False),
        card.get("item_type", "card"),
        card.get("location_hint", ""),
        session.get("user", "system"),
        rarity=card.get("rarity", ""),
        date_bought=card.get("date_bought", ""),
        market_price=card.get("market_price"),
    )
    return card_id, neu


@app.route("/cards/upload_queue/add/<int:index>", methods=["POST"])
@login_required
def upload_card_route(index: int):
    """Add a queued card to the database and remove it from the queue.

    Nur per POST und über die Kennung des Eintrags: ein Link mit der Stelle in
    der Liste traf einen anderen Eintrag, sobald sich die Liste geändert hatte.
    """
    with WARTESCHLANGE_SPERRE:
        stelle = _stelle_von(UPLOAD_QUEUE, index, request.form.get("uid"))
        if stelle is None:
            flash("Dieser Eintrag steht nicht mehr in der Warteschlange – "
                  "es wurde nichts übernommen.", "warning")
            return redirect(url_for("upload_queue_view"))
        card = UPLOAD_QUEUE.pop(stelle)
        vorher = _hoechste_karten_id()
        card_id, neu = _uebernimm(card)
    # Einzeln Übernommenes sammelt sich in der Tagesliste „Einzeln hinzugefügt".
    with sqlite3.connect(DB_FILE) as conn:
        liste = einsortieren_modul.liste_fuer_einzelne(conn, session.get("user", ""))
        karte = einsortieren_modul.vermerken(conn, liste, card_id,
                                             card.get("quantity", 1), neu)
    # ``add_card`` meldet auch ohne Lagerplatz Erfolg — der frühere Zweig
    # „Kein Lagerplatz für …" konnte deshalb nie erreicht werden.
    flash(f"„{card['name']}“ übernommen. {_ziel_meldung(karte, neu)}")
    _melde_fehlende_plaetze(vorher)
    return redirect(url_for("upload_queue_view"))


@app.route("/cards/upload_queue/add_all", methods=["POST"])
@login_required
def upload_all_route():
    """Alle Einträge übernehmen — mit ``nur_neue=1`` nur die neuen.

    „Neu" heißt: diese Karte liegt im Zielordner noch nicht und steht auch
    nicht schon weiter oben in der Warteschlange. Alles andere bleibt in der
    Warteschlange stehen und wird einzeln entschieden.
    """
    nur_neue = request.form.get("nur_neue") == "1"
    uebernommen = 0
    uebernommene: list = []                  # (Kartennummer, Menge, neu)
    with WARTESCHLANGE_SPERRE:
        abgleich = _abgleich_warteschlange() if nur_neue else {}
        vorher = _hoechste_karten_id()
        for card in list(UPLOAD_QUEUE):
            info = abgleich.get(card.get("uid"))
            if nur_neue and info and (info["im_bestand"] is not None or info["doppelt"]):
                continue
            # Erst aus der Liste nehmen, dann übernehmen: bricht etwas ab,
            # steht kein schon übernommener Eintrag mehr in der Warteschlange.
            for stelle, eintrag in enumerate(UPLOAD_QUEUE):
                if eintrag is card:
                    UPLOAD_QUEUE.pop(stelle)
                    break
            card_id, neu = _uebernimm(card)
            uebernommene.append((card_id, card.get("quantity", 1), neu))
            uebernommen += 1
        bleiben = len(UPLOAD_QUEUE)
    # Wohin das alles gehört: eine Einsortier-Liste in der Reihenfolge der
    # Datei — so, wie der gescannte Stapel auf dem Tisch liegt.
    liste = None
    if uebernommene:
        with sqlite3.connect(DB_FILE) as conn:
            jetzt = datetime.now()
            liste = einsortieren_modul.neue_liste(
                conn, f"Import vom {jetzt:%d.%m.%Y}, {jetzt:%H:%M} Uhr "
                      f"({uebernommen} Einträge)", session.get("user", ""))
            for card_id, menge, neu in uebernommene:
                einsortieren_modul.vermerken(conn, liste, card_id, menge, neu)
    if nur_neue:
        meldung = f"{uebernommen} neue Einträge übernommen."
        if bleiben:
            meldung += (f" {bleiben} {'bleibt' if bleiben == 1 else 'bleiben'} in "
                        "der Warteschlange, weil diese Karten schon im Bestand "
                        "sind oder doppelt in der Warteschlange stehen – bitte "
                        "einzeln entscheiden.")
        flash(meldung, "warning" if bleiben else "success")
    else:
        flash(f"Alle {uebernommen} Einträge aus der Warteschlange übernommen. "
              f"Hier steht, wohin jede Karte gehört.")
    _melde_fehlende_plaetze(vorher)
    if liste:
        return redirect(url_for("einsortier_liste", liste=liste))
    return redirect(url_for("upload_queue_view"))


@app.route("/cards/upload_queue/clear", methods=["POST"])
@login_required
def clear_upload_queue():
    """Remove all cards from the upload queue."""
    with WARTESCHLANGE_SPERRE:
        UPLOAD_QUEUE.clear()
    flash("Warteschlange geleert")
    return redirect(url_for("upload_queue_view"))


# ---------------------------------------------------------------------------
# Einsortieren: wohin die übernommenen Karten gehören (siehe einsortieren.py)
# ---------------------------------------------------------------------------
@app.route("/einsortieren")
@login_required
def einsortieren_uebersicht():
    """Alle Einsortier-Listen, offene zuerst."""
    with sqlite3.connect(DB_FILE) as conn:
        listen = einsortieren_modul.uebersicht(conn)
    return render_template("einsortieren.html", listen=listen)


@app.route("/einsortieren/<liste>")
@login_required
def einsortier_liste(liste: str):
    """Eine Einsortier-Liste: je Karte Ordner, Seite und Platz."""
    sortierung = "ordner" if request.args.get("sort") == "ordner" else "scan"
    with sqlite3.connect(DB_FILE) as conn:
        daten = einsortieren_modul.lesen(conn, liste, sortierung)
    if daten is None:
        flash("Diese Einsortier-Liste gibt es nicht.", "error")
        return redirect(url_for("einsortieren_uebersicht"))
    return render_template("einsortier_liste.html", liste=daten,
                           sortierung=sortierung,
                           ohne_platz_ordner=_ohne_platz_ordner(daten))


def _ohne_platz_ordner(daten: dict) -> list:
    """Ordner, in denen Karten dieser Liste noch keinen Platz haben.

    Je Ordner: wie viele, wie viele Fächer frei sind und wie viele Seiten
    fehlen — für die Knöpfe „Plätze vergeben" bzw. „Seiten hinzufügen".
    """
    ids = [e["card_id"] for e in daten["eintraege"]
           if not e["storage_code"] and e["item_type"] == "card" and e["card_id"]]
    if not ids:
        return []
    with sqlite3.connect(DB_FILE) as conn:
        zeilen = conn.execute(
            f"SELECT c.folder_id, f.name, COUNT(*) FROM cards c "
            f"JOIN folders f ON f.id = c.folder_id "
            f"WHERE c.id IN ({','.join('?' * len(ids))}) "
            f"AND COALESCE(c.storage_code, '') = '' GROUP BY c.folder_id, f.name",
            ids).fetchall()
    ergebnis = []
    for ordner_id, name, anzahl in zeilen:
        frei = len(lager_manager.freie_plaetze(f"O{int(ordner_id):02d}-"))
        fehlen = max(0, anzahl - frei)
        ergebnis.append({"ordner_id": ordner_id, "name": name, "anzahl": anzahl,
                         "frei": frei, "seiten": -(-fehlen // PLAETZE_JE_SEITE)})
    return ergebnis


@app.route("/einsortieren/eintrag/<int:eintrag_id>", methods=["POST"])
@login_required
def einsortier_abhaken(eintrag_id: int):
    """Einen Eintrag als einsortiert markieren — oder wieder öffnen."""
    erledigt = request.form.get("erledigt") == "1"
    with sqlite3.connect(DB_FILE) as conn:
        zeile = conn.execute("SELECT liste FROM einsortieren WHERE id = ?",
                             (eintrag_id,)).fetchone()
        if zeile is None:
            flash("Diesen Eintrag gibt es nicht.", "error")
            return redirect(url_for("einsortieren_uebersicht"))
        einsortieren_modul.abhaken(conn, eintrag_id, erledigt)
    return redirect(url_for("einsortier_liste", liste=zeile[0],
                            sort=request.form.get("sort") or None)
                    + f"#eintrag-{eintrag_id}")


@app.route("/einsortieren/<liste>/alle", methods=["POST"])
@login_required
def einsortier_alle(liste: str):
    """Alles in dieser Liste ist einsortiert."""
    with sqlite3.connect(DB_FILE) as conn:
        anzahl = einsortieren_modul.alle_abhaken(conn, liste)
    flash(f"{anzahl} Einträge als einsortiert abgehakt.", "success")
    return redirect(url_for("einsortier_liste", liste=liste,
                            sort=request.form.get("sort") or None))


# ---------------------------------------------------------------------------
# Needs-Review: rows a bulk import could not resolve to a unique identity.
# ---------------------------------------------------------------------------
@app.route("/cards/needs_review")
@login_required
def needs_review_view():
    """List import rows that need manual correction before they can be imported."""
    folders = list_folders()
    # Einträge, die nicht an der Zeile hängen, sondern an den Kartendaten
    # (Set unbekannt oder Datenbank fehlt) — für einen Hinweis oben.
    an_kartendaten = sum(
        1 for e in NEEDS_REVIEW
        if "unbekannt" in e.get("reason", "")
        or "Kartendatenbank fehlt" in e.get("reason", ""))
    # Bekannte Sets, aus denen mehrere Karten fehlen: Kartendaten aus der
    # Preview-Zeit eines neuen Sets.
    fehlend = Counter(
        e.get("set_code", "") for e in NEEDS_REVIEW
        if "kein Treffer für Set" in e.get("reason", "")
        or e.get("reason", "").startswith("Kein Scryfall-Treffer für Set"))
    gehaeuft = [(code, n, card_scanner.karten_im_set(code))
                for code, n in fehlend.most_common()
                if code and n >= HAEUFUNG_JE_SET]
    with WARTESCHLANGE_SPERRE:
        for eintrag in NEEDS_REVIEW:
            _mit_kennung(eintrag)
        eintraege = list(enumerate(NEEDS_REVIEW))
    return render_template(
        "needs_review.html",
        entries=eintraege,
        folders=folders,
        an_kartendaten=an_kartendaten,
        gehaeuft=gehaeuft,
        stand=_stand_text(),
        aktualisierung_laeuft=CARDDATA_STATUS["laeuft"],
        kartendaten_status=CARDDATA_STATUS,
    )


@app.route("/cards/needs_review/retry/<int:index>", methods=["POST"])
@login_required
def needs_review_retry(index: int):
    """Apply the user's corrections and try to resolve the row again.

    On success the row is enriched and moved to the upload queue; otherwise it
    stays in Needs-Review with an updated reason. Nothing is guessed.
    """
    with WARTESCHLANGE_SPERRE:
        return _needs_review_retry(index)


def _needs_review_retry(index: int):
    stelle = _stelle_von(NEEDS_REVIEW, index, request.form.get("uid"))
    if stelle is None:
        flash("Dieser Eintrag steht nicht mehr in Needs-Review – vermutlich "
              "wurde er inzwischen aufgelöst. Bitte die Liste prüfen.", "warning")
        return redirect(url_for("needs_review_view"))
    index = stelle

    entry = NEEDS_REVIEW[index]
    set_roh = request.form.get("set_code", entry.get("set_code", ""))
    collector = request.form.get("collector_number", entry.get("collector_number", "")).strip()
    # Bei einem Namen mit mehreren Ausgaben bietet die Seite die Kandidaten zur
    # Auswahl an. Die Auswahl gilt, solange Set und Nummer nicht von Hand
    # eingetragen sind — was getippt wurde, hat Vorrang.
    kandidat = (request.form.get("kandidat") or "").strip()
    if "|" in kandidat and not (set_roh or "").strip() and not collector:
        set_roh, collector = (teil.strip() for teil in kandidat.split("|", 1))
    set_code = normalize_set_code(set_roh)
    language = normalize_language(request.form.get("language", entry.get("language", "")))
    folder_id = request.form.get("folder_id")
    if folder_id in (None, ""):
        folder_id = entry.get("folder_id")

    entry.update(
        {
            "set_code": set_code,
            "collector_number": collector,
            "language": language,
            "folder_id": folder_id,
        }
    )

    if not set_code or not collector:
        entry["reason"] = "Set-Code oder Kartennummer fehlt"
        flash("Set-Code und Kartennummer werden benötigt.", "error")
        return redirect(url_for("needs_review_view"))

    enrich = find_by_identity(set_code, collector, language)
    if not enrich:
        entry["reason"] = f"Weiterhin kein Treffer für Set '{set_code}' Nr. {collector}"
        flash("Kein Scryfall-Treffer – bitte Angaben prüfen.", "error")
        return redirect(url_for("needs_review_view"))

    UPLOAD_QUEUE.append(_mit_kennung(
        _aus_review_in_die_warteschlange(entry, enrich, set_code, collector,
                                         language, folder_id)))
    NEEDS_REVIEW.pop(index)
    flash(f"'{enrich.get('name')}' aufgelöst und in die Warteschlange übernommen.")
    return redirect(url_for("needs_review_view"))


def _aus_review_in_die_warteschlange(entry: dict, enrich: dict, set_code: str,
                                     collector: str, language: str,
                                     folder_id) -> dict:
    """Aus einem aufgelösten Needs-Review-Eintrag den für die Warteschlange.

    Was die Datei über die Karte sagte (Menge, Zustand, Foil, Preise,
    Seltenheit, Kaufdatum), bleibt erhalten; die Identität kommt von Scryfall.
    """
    return {
        "name": enrich.get("name") or entry.get("name", ""),
        "set_code": enrich.get("set_code") or set_code,
        "language": language or enrich.get("language", ""),
        "condition": entry.get("condition", ""),
        "quantity": entry.get("quantity", 1),
        "price": entry.get("price", 0.0),
        "cardmarket_id": enrich.get("cardmarket_id", ""),
        "folder_id": folder_id,
        "collector_number": collector or enrich.get("collector_number", ""),
        "scryfall_id": enrich.get("scryfall_id", ""),
        "image_url": enrich.get("image_url", ""),
        "foil": bool(entry.get("foil", False)),
        "item_type": "card",
        "storage_code": "",
        "location_hint": "",
        "rarity": entry.get("rarity", ""),
        "date_bought": entry.get("date_bought", ""),
        "market_price": entry.get("market_price"),
        "source_list": entry.get("source_list", ""),
    }


@app.route("/cards/needs_review/retry_all", methods=["POST"])
@login_required
def needs_review_retry_all():
    """Alle Einträge mit Set und Nummer noch einmal auflösen.

    Der Fall dahinter: ein neues Set, die Kartendaten waren älter — jede Zeile
    der Datei landete hier. Nach dem Aktualisieren der Kartendaten soll ein
    Klick genügen, statt jede Zeile einzeln anzufassen.

    Es gilt dieselbe Regel wie beim Import: aufgelöst wird über Set, Nummer
    und Sprache. Was weiterhin keinen Treffer hat, bleibt mit aktuellem Grund
    stehen. Einträge ohne Set oder Nummer (etwa Namen mit mehreren Ausgaben)
    bleiben unberührt — dort muss gewählt werden.
    """
    geloest, offen = _needs_review_erneut_aufloesen()
    flash(f"{geloest} aufgelöst und in die Warteschlange übernommen, "
          f"{offen} weiterhin offen.")
    return redirect(url_for("needs_review_view" if offen else "upload_queue_view"))


def _needs_review_erneut_aufloesen() -> tuple:
    """Einträge mit Set und Nummer noch einmal auflösen: (gelöst, offen).

    Wird auch nach jeder Aktualisierung der Kartendaten aufgerufen — sonst
    blieben Einträge liegen, die inzwischen auflösbar sind.

    Läuft ganz unter der Sperre. Früher konnte der Lauf nach dem Update
    gleichzeitig mit einem Klick auf „Alle erneut versuchen" laufen: beide
    nahmen dieselben Einträge in die Warteschlange, und „Alle übernehmen"
    zählte diese Karten doppelt in den Bestand.
    """
    with WARTESCHLANGE_SPERRE:
        return _needs_review_erneut_aufloesen_gesperrt()


def _needs_review_erneut_aufloesen_gesperrt() -> tuple:
    geloest = 0
    offen = []
    for entry in list(NEEDS_REVIEW):
        set_code = normalize_set_code(entry.get("set_code", ""))
        collector = (entry.get("collector_number") or "").strip()
        if not set_code or not collector:
            offen.append(entry)
            continue
        language = entry.get("language", "")
        enrich = find_by_identity(set_code, collector, language)
        if enrich:
            UPLOAD_QUEUE.append(_mit_kennung(_aus_review_in_die_warteschlange(
                entry, enrich, set_code, collector, language,
                entry.get("folder_id"))))
            geloest += 1
        else:
            entry["reason"] = _grund_ohne_treffer(set_code, collector)
            offen.append(entry)
    NEEDS_REVIEW[:] = offen
    return geloest, len(offen)


@app.route("/cards/needs_review/discard/<int:index>", methods=["POST"])
@login_required
def needs_review_discard(index: int):
    """Discard a single Needs-Review row."""
    with WARTESCHLANGE_SPERRE:
        stelle = _stelle_von(NEEDS_REVIEW, index, request.form.get("uid"))
        if stelle is None:
            flash("Dieser Eintrag steht nicht mehr in Needs-Review.", "warning")
        else:
            NEEDS_REVIEW.pop(stelle)
            flash("Eintrag verworfen")
    return redirect(url_for("needs_review_view"))


@app.route("/cards/needs_review/clear", methods=["POST"])
@login_required
def needs_review_clear():
    """Discard all Needs-Review rows."""
    with WARTESCHLANGE_SPERRE:
        NEEDS_REVIEW.clear()
    flash("Needs-Review geleert")
    return redirect(url_for("needs_review_view"))


# ---------------------------------------------------------------------------
# Auswertung / Verkaufs-Export (WP3a) — strictly read-only, no bookkeeping.
# ---------------------------------------------------------------------------
def _export_period():
    """Resolve the requested period from the query string."""
    return sales_export.parse_range(
        request.args.get("von", ""),
        request.args.get("bis", ""),
        request.args.get("zeitraum", ""),
    )


@app.route("/auswertung")
@login_required
def sales_export_view():
    """Sales evaluation / export view with period filter and monthly overview."""
    start, end = _export_period()
    orders = sales_export.fetch_orders(DB_FILE, start, end)
    months = sales_export.monthly_summary(orders)
    totals = {
        "count": len(orders),
        "gesamt": sum(m["gesamt"] for m in months),
        "gebuehren": sum(m["gebuehren"] for m in months),
        "auszahlung": sum(m["auszahlung"] for m in months),
    }
    return render_template(
        "sales_export.html",
        start=start, end=end, months=months, totals=totals,
        preset=request.args.get("zeitraum", ""),
    )


def _csv_response(payload: bytes, filename: str):
    return Response(
        payload,
        mimetype="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.route("/auswertung/bestellungen.csv")
@login_required
def sales_export_orders_csv():
    """CSV: one line per order (main export for the accounting hand-over)."""
    start, end = _export_period()
    orders = sales_export.fetch_orders(DB_FILE, start, end)
    return _csv_response(
        sales_export.build_orders_csv(orders),
        sales_export.export_filename("verkaeufe", start, end),
    )


@app.route("/auswertung/positionen.csv")
@login_required
def sales_export_positions_csv():
    """CSV: one line per sold card (own analysis, not for the tax return)."""
    start, end = _export_period()
    positions = sales_export.fetch_positions(DB_FILE, start, end)
    return _csv_response(
        sales_export.build_positions_csv(positions),
        sales_export.export_filename("positionen", start, end),
    )


@app.route("/update")
@login_required
def update_view():
    """Fetch updates from the git repository."""
    success, message = update_repo()
    flash(message, "error" if not success else None)
    return redirect(url_for("index"))


@app.route("/audit-log")
@login_required
def audit_log_view():
    """Display the full audit log with filtering."""
    page = int(request.args.get("page", 1))
    per_page = int(request.args.get("per_page", 50))
    action_filter = request.args.get("action")
    user_filter = request.args.get("user")
    
    offset = (page - 1) * per_page
    
    with sqlite3.connect(DB_FILE) as conn:
        c = conn.cursor()
        
        query = """
            SELECT audit_log.id, audit_log.timestamp, audit_log.user, audit_log.action,
                   cards.name, audit_log.field_name, audit_log.old_value, audit_log.new_value,
                   audit_log.card_id
            FROM audit_log
            LEFT JOIN cards ON audit_log.card_id = cards.id
        """
        
        conditions = []
        params = []
        
        if action_filter:
            conditions.append("audit_log.action = ?")
            params.append(action_filter)
        
        if user_filter:
            conditions.append("audit_log.user = ?")
            params.append(user_filter)
        
        if conditions:
            query += " WHERE " + " AND ".join(conditions)
        
        query += " ORDER BY audit_log.timestamp DESC LIMIT ? OFFSET ?"
        params.extend([per_page, offset])
        
        c.execute(query, tuple(params))
        logs = c.fetchall()
        
        # Get total count
        count_query = "SELECT COUNT(*) FROM audit_log"
        if conditions:
            count_query += " WHERE " + " AND ".join(conditions)
        c.execute(count_query, tuple(params[:-2]) if conditions else ())
        total_logs = c.fetchone()[0]
        
        # Get distinct users and actions for filters
        c.execute("SELECT DISTINCT user FROM audit_log ORDER BY user")
        users = [row[0] for row in c.fetchall()]
        
        c.execute("SELECT DISTINCT action FROM audit_log ORDER BY action")
        actions = [row[0] for row in c.fetchall()]
    
    total_pages = (total_logs + per_page - 1) // per_page
    
    return render_template(
        "audit_log.html",
        logs=logs,
        page=page,
        per_page=per_page,
        total_pages=total_pages,
        total_logs=total_logs,
        users=users,
        actions=actions,
        action_filter=action_filter,
        user_filter=user_filter
    )


# ---------------------------------------------------------------------------
# Kartendaten (Scryfall-Bulkdaten)
# ---------------------------------------------------------------------------
#: Zustand der laufenden Aktualisierung. Der Aufbau dauert einige Minuten und
#: läuft deshalb im Hintergrund; die Seite fragt den Fortschritt ab.
CARDDATA_STATUS: dict = {
    "laeuft": False, "anzahl": 0, "meldung": "", "fertig": False, "fehler": None,
}


def _kartendaten_info() -> dict:
    """Größe, Kartenzahl und Stand der lokalen Kartendatenbank."""
    pfad = Path(__file__).resolve().parent / "data" / "default-cards.db"
    info = {"vorhanden": pfad.exists(), "pfad": str(pfad),
            "groesse_mb": 0.0, "anzahl": 0, "stand": None}
    if not pfad.exists():
        return info
    info["groesse_mb"] = round(pfad.stat().st_size / 1024 / 1024, 1)
    try:
        with sqlite3.connect(f"file:{pfad}?mode=ro", uri=True) as conn:
            info["anzahl"] = conn.execute("SELECT COUNT(*) FROM cards").fetchone()[0]
            try:
                zeile = conn.execute(
                    "SELECT wert FROM meta WHERE schluessel = 'updated_at'").fetchone()
                info["stand"] = zeile[0] if zeile else None
            except sqlite3.Error:
                pass          # ältere Datenbank ohne meta-Tabelle
    except sqlite3.Error:
        pass
    return info


def _aktualisiere_kartendaten(erzwingen: bool) -> None:
    """Hintergrundlauf: Bulkdaten streamen und Datenbank atomar tauschen."""
    def melde(anzahl, text):
        CARDDATA_STATUS["anzahl"] = anzahl
        CARDDATA_STATUS["meldung"] = text
    try:
        # Die zwischengespeicherte Verbindung wird unmittelbar vor dem Tausch
        # geschlossen – danach liest die Anwendung die neue Datei.
        # Ausdrücklich die Datei, aus der die Anwendung liest — nicht eine
        # beim Laden des Moduls festgelegte Vorgabe.
        ergebnis = build_card_db.aktualisiere_von_scryfall(
            db_path=card_scanner.DEFAULT_DB_PATH,
            fortschritt=melde, erzwingen=erzwingen,
            vor_tausch=card_scanner.reset_card_database)
        meldung = (f"Fertig – {ergebnis['anzahl']} Karten übernommen."
                   if ergebnis["aktualisiert"] else "Kartendaten waren bereits aktuell.")
        # Was in Needs-Review an den Kartendaten hing, ist jetzt vielleicht
        # auflösbar. Dieselbe Regel wie „Alle erneut versuchen" — kein Raten.
        if NEEDS_REVIEW:
            geloest, offen = _needs_review_erneut_aufloesen()
            meldung += (f" Needs-Review erneut versucht: {geloest} aufgelöst und "
                        f"in die Warteschlange übernommen, {offen} weiterhin offen.")
        CARDDATA_STATUS["meldung"] = meldung
    except build_card_db.LaeuftBereits as exc:
        CARDDATA_STATUS["meldung"] = str(exc)
    except Exception as exc:                       # noqa: BLE001
        CARDDATA_STATUS["fehler"] = f"{type(exc).__name__}: {exc}"
        CARDDATA_STATUS["meldung"] = f"Fehlgeschlagen: {exc}"
    finally:
        CARDDATA_STATUS["laeuft"] = False
        CARDDATA_STATUS["fertig"] = True


@app.route("/system/kartendaten")
@login_required
def card_data_view():
    """Stand der Kartendaten anzeigen und Aktualisierung anbieten."""
    return render_template(
        "card_data.html", info=_kartendaten_info(), status=CARDDATA_STATUS,
        katalog=cardmarket_katalog.info(cardmarket_katalog.DB_PATH),
        katalog_waechter=cardmarket_katalog.WAECHTER_STATUS)


@app.route("/system/kartendaten/cardmarket", methods=["POST"])
@login_required
def cardmarket_katalog_update():
    """Den Cardmarket-Produktkatalog jetzt aktualisieren.

    Der Katalog haelt sich von selbst aktuell (einmal taeglich); der Knopf ist
    fuer den ersten Lauf und fuer den Fall, dass ein neues Produkt gebraucht
    wird, bevor der naechste Durchgang es geholt hat. Die Dateien sind klein
    (zusammen unter 5 MB) -- deshalb laeuft das im Aufruf und nicht im
    Hintergrund.
    """
    try:
        ergebnis = cardmarket_katalog.aktualisiere(
            cardmarket_katalog.DB_PATH,
            erzwingen=bool(request.form.get("erzwingen")))
        if ergebnis["aktualisiert"]:
            flash(f"Cardmarket-Katalog aktualisiert: {ergebnis['anzahl']} Produkte.")
        else:
            flash("Der Cardmarket-Katalog war bereits aktuell.")
    except Exception as exc:                       # noqa: BLE001
        flash(f"Cardmarket-Katalog nicht aktualisiert: {exc} "
              "Der bisherige Stand bleibt in Betrieb.", "error")
    return redirect(url_for("card_data_view"))


#: Läuft eine Aktualisierung länger, gilt sie als hängengeblieben.
KARTENDATEN_HAENGT = timedelta(minutes=45)


def _kartendaten_laeuft() -> bool:
    """Läuft gerade eine Aktualisierung — und ist sie nicht hängengeblieben?"""
    if not CARDDATA_STATUS["laeuft"]:
        return False
    seit = CARDDATA_STATUS.get("seit")
    if seit and datetime.now() - seit > KARTENDATEN_HAENGT:
        CARDDATA_STATUS.update({
            "laeuft": False, "fertig": True,
            "fehler": "Die letzte Aktualisierung kam nach "
                      f"{int(KARTENDATEN_HAENGT.total_seconds() // 60)} Minuten "
                      "nicht zurück.",
            "meldung": "Abgebrochen – hängengeblieben."})
        return False
    return True


def _starte_kartendaten_aktualisierung(meldung: str, erzwingen: bool = False) -> bool:
    """Aktualisierung im Hintergrund starten — außer es läuft schon eine."""
    if _kartendaten_laeuft():
        return False
    CARDDATA_STATUS.update({"laeuft": True, "anzahl": 0, "fertig": False,
                            "fehler": None, "meldung": meldung,
                            "seit": datetime.now()})
    threading.Thread(target=_aktualisiere_kartendaten, args=(erzwingen,),
                     daemon=True).start()
    return True


@app.route("/system/kartendaten/aktualisieren", methods=["POST"])
@login_required
def card_data_update():
    """Aktualisierung im Hintergrund anstoßen (Download direkt von Scryfall)."""
    if _kartendaten_laeuft():
        flash("Eine Aktualisierung läuft bereits.", "warning")
        return redirect(url_for("card_data_view"))
    _starte_kartendaten_aktualisierung(
        "Wird gestartet …", erzwingen=bool(request.form.get("erzwingen")))
    if request.form.get("zurueck") == "needs_review":
        flash("Kartendaten werden aktualisiert. Danach werden die offenen "
              "Einträge von selbst erneut versucht.")
        return redirect(url_for("needs_review_view"))
    return redirect(url_for("card_data_view"))


# ---------------------------------------------------------------------------
# Kartendaten nachts von selbst aktualisieren
# ---------------------------------------------------------------------------
#: Zwischen diesen Stunden (Ortszeit des Pi) wird nachgesehen.
KARTENDATEN_NACHT = (3, 6)


#: Älter als das gelten Kartendaten als veraltet — dann wird auch tagsüber
#: (und gleich nach dem Start) aktualisiert, nicht erst nachts.
KARTENDATEN_VERALTET = timedelta(hours=36)


def _kartendaten_faellig(jetzt: datetime, zuletzt: str | None,
                         stand: str | None = "aktuell") -> bool:
    """Ist eine Prüfung der Kartendaten fällig?

    Höchstens einmal am Tag. Nachts (``KARTENDATEN_NACHT``) immer; tagsüber
    nur, wenn die Kartendaten fehlen oder älter als ``KARTENDATEN_VERALTET``
    sind. Ob dann wirklich geladen wird, entscheidet
    ``aktualisiere_von_scryfall``: ohne neuere Fassung bei Scryfall nichts.
    """
    if zuletzt == jetzt.date().isoformat():
        return False
    von, bis = KARTENDATEN_NACHT
    if von <= jetzt.hour < bis:
        return True
    if stand == "aktuell":
        return False
    try:
        alter = jetzt - datetime.fromisoformat((stand or "")[:19])
    except ValueError:
        return True                                # fehlt oder unlesbar
    return alter > KARTENDATEN_VERALTET


class KartendatenWaechter:
    """Hält die Scryfall-Kartendaten aktuell, ohne dass jemand daran denkt.

    Anlass: ein neues Set wurde gescannt, die Kartendaten stammten aus der
    Preview-Zeit — 172 von 250 Karten wurden nicht erkannt. Scryfall
    aktualisiert seine Bulkdaten täglich; hier wird nachts nachgesehen.
    Läuft gerade eine Aktualisierung (etwa von Hand), wird nichts gestartet.
    """

    TAKT = 900                    # alle 15 Minuten auf die Uhr sehen
    ANLAUF = 60                   # nach dem Start kurz warten

    def __init__(self):
        self.zuletzt: str | None = None
        self._stopp = threading.Event()

    def durchgang(self, jetzt: datetime | None = None) -> bool:
        jetzt = jetzt or datetime.now()
        stand = card_scanner.kartendaten_stand()
        if _kartendaten_laeuft() or not _kartendaten_faellig(
                jetzt, self.zuletzt, stand):
            return False
        self.zuletzt = jetzt.date().isoformat()
        CARDDATA_STATUS.update({"laeuft": True, "anzahl": 0, "fertig": False,
                                "fehler": None, "seit": datetime.now(),
                                "meldung": "Automatische Aktualisierung …"})
        _aktualisiere_kartendaten(False)
        return True

    def _laufe(self) -> None:
        warten = self.ANLAUF
        while not self._stopp.wait(warten):
            warten = self.TAKT
            try:
                self.durchgang()
            except Exception as exc:               # noqa: BLE001
                print(f"⚠️  Kartendaten nicht aktualisiert: {exc}")

    def start(self) -> None:
        threading.Thread(target=self._laufe, daemon=True,
                         name="kartendaten").start()


@app.route("/system/kartendaten/status")
@login_required
def card_data_status():
    """Fortschritt für die Anzeige (wird von der Seite abgefragt)."""
    return jsonify({k: (v.isoformat(timespec="seconds") if isinstance(v, datetime) else v)
                    for k, v in CARDDATA_STATUS.items()})


@app.route("/upload_database", methods=["GET", "POST"])
@login_required
def upload_database():
    """Upload and replace the default-cards.db file."""
    data_dir = Path(__file__).resolve().parent / "data"
    db_path = data_dir / "default-cards.db"
    
    # Check if current file exists and get its size
    current_file_exists = db_path.exists()
    current_file_size = ""
    if current_file_exists:
        size_bytes = db_path.stat().st_size
        if size_bytes < 1024:
            current_file_size = f"{size_bytes} bytes"
        elif size_bytes < 1024 * 1024:
            current_file_size = f"{size_bytes / 1024:.2f} KB"
        else:
            current_file_size = f"{size_bytes / (1024 * 1024):.2f} MB"
    
    if request.method == "POST":
        # Check if file was uploaded
        if "db_file" not in request.files:
            flash("No file selected", "error")
            return redirect(request.url)
        
        file = request.files["db_file"]
        
        # Check if filename is empty
        if file.filename == "":
            flash("No file selected", "error")
            return redirect(request.url)
        
        # Check if confirmation checkbox is checked
        if not request.form.get("confirm"):
            flash("Please confirm that you want to replace the database", "error")
            return redirect(request.url)
        
        # Validate filename
        filename = secure_filename(file.filename)
        if filename != "default-cards.db":
            flash("File must be named 'default-cards.db'", "error")
            return redirect(request.url)
        
        try:
            # Ensure data directory exists
            data_dir.mkdir(exist_ok=True)
            
            # Save to temporary file first for validation
            temp_path = db_path.with_suffix('.db.tmp')
            file.save(str(temp_path))
            
            # Verify it's a valid SQLite database
            try:
                with sqlite3.connect(str(temp_path)) as conn:
                    cursor = conn.cursor()
                    # Check if it has a cards table
                    cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='cards'")
                    if not cursor.fetchone():
                        # Remove invalid file
                        temp_path.unlink()
                        flash("Invalid database file: missing 'cards' table", "error")
                        return redirect(request.url)
            except sqlite3.Error as e:
                # Remove invalid file
                if temp_path.exists():
                    temp_path.unlink()
                flash(f"Invalid SQLite database file: {e}", "error")
                return redirect(request.url)
            
            # Validation passed, replace the actual database file. Atomar
            # tauschen und die offene Verbindung verwerfen — sonst las die
            # Anwendung bis zum Neustart weiter die alte Datei.
            os.replace(temp_path, db_path)
            card_scanner.reset_card_database()
            
            flash("Database file uploaded successfully!", "success")
            return redirect(url_for("upload_database"))
            
        except Exception as e:
            flash(f"Error uploading file: {e}", "error")
            return redirect(request.url)
    
    return render_template(
        "upload_db.html",
        current_file_exists=current_file_exists,
        current_file_size=current_file_size
    )


@app.route("/orders")
@login_required
def list_orders():
    """Display open orders from Cardmarket emails.

    Ohne Angabe stehen hier die offenen Bestellungen der letzten
    ``ORDER_CUTOFF_DAYS`` Tage. Ältere offene verschwanden früher spurlos aus
    der Liste — samt dem Knopf „Versendet / Verkauft". Wurde so eine
    Bestellung verschickt, blieben ihre Karten für immer im Bestand. Jetzt
    sagt die Seite, wie viele es sind, und ``?alle=1`` zeigt sie.
    """
    # Calculate cutoff date using configured setting
    # Note: Using datetime.now() for consistency with existing date_received values in the database
    # which were stored using local time. Consider migrating to UTC in the future.
    cutoff_date = (datetime.now() - timedelta(days=ORDER_CUTOFF_DAYS)).isoformat()
    alle = request.args.get("alle") == "1"

    with sqlite3.connect(DB_FILE) as conn:
        conn.row_factory = sqlite3.Row
        c = conn.cursor()
        aeltere = c.execute(
            "SELECT COUNT(*) FROM orders o WHERE o.status = 'open' "
            "AND COALESCE(o.email_date, o.date_received) < ?",
            (cutoff_date,)).fetchone()[0]
        c.execute(
            """
            SELECT o.id, o.buyer_name, COALESCE(o.email_date, o.date_received) AS display_date,
                   o.status, o.order_number, o.address, o.address_confirmed, o.print_language,
                   o.amount_gesamtwert, o.amount_gebuehren, o.amount_auszahlung,
                   o.amount_versand, o.amount_gesamt, o.quelle, o.verkaufskanal
            FROM orders o
            WHERE o.status = 'open'
              AND (? OR COALESCE(o.email_date, o.date_received) >= ?)
            ORDER BY COALESCE(o.email_date, o.date_received) DESC
            """,
            (1 if alle else 0, cutoff_date)
        )
        orders = c.fetchall()

        # Wie oft jede Karte in offenen Bestellungen insgesamt verlangt wird.
        # Zwei Bestellungen über dasselbe letzte Exemplar sehen einzeln
        # beide gut aus; erst die Summe zeigt, dass eine leer ausgeht.
        bedarf = {z[0]: z[1] for z in c.execute(
            "SELECT i.card_id, SUM(i.quantity) FROM order_items i "
            "JOIN orders o ON o.id = i.order_id "
            "WHERE o.status = 'open' AND i.card_id IS NOT NULL "
            "AND COALESCE(i.entfernt, 0) = 0 GROUP BY i.card_id")}

        order_details = []
        for order in orders:
            order_id = order["id"]
            c.execute(
                """
                SELECT id, card_name, quantity, image_url, storage_code, card_id,
                       match_status, set_name, set_code, language, condition, foil,
                       uncertain, variant, unit_price,
                       COALESCE(entfernt, 0) AS entfernt, entfernt_grund,
                       entfernt_von, entfernt_am
                FROM order_items
                WHERE order_id = ?
                ORDER BY COALESCE(entfernt, 0), card_name
                """,
                (order_id,)
            )
            items = []
            for it in c.fetchall():
                item = dict(it)
                # For unresolved / ambiguous positions, offer inventory candidates
                # for manual selection (never auto-decided).
                item["candidates"] = []
                # Von Hand zugeordnetes Produkt, das der Bestelleingang nicht
                # von selbst gefunden haette: der Hinweis fuehrt zum Artikel,
                # wo Cardmarket-Name und Sprache nachgetragen werden.
                item["produkt_unerkannt"] = False
                # Was der Bestand zu dieser Position hergibt. ``karte_fehlt``:
                # zugeordnet, aber die Zeile gibt es nicht mehr (inzwischen
                # verkauft oder gelöscht) — dann würde beim Abschließen nichts
                # abgezogen, und die Position braucht eine neue Zuordnung.
                item["karte_fehlt"] = False
                item["bestand"] = None
                item["bedarf"] = None
                if item["card_id"] and not item["entfernt"]:
                    artikel = c.execute(
                        "SELECT item_type, cardmarket_name, language, quantity "
                        "FROM cards WHERE id = ?", (item["card_id"],)).fetchone()
                    if artikel is None:
                        item["karte_fehlt"] = True
                    else:
                        item["bestand"] = artikel["quantity"] or 0
                        item["bedarf"] = bedarf.get(item["card_id"], 0)
                        if artikel["item_type"] != "card":
                            item["produkt_unerkannt"] = not produkt_passt(
                                artikel["cardmarket_name"], artikel["language"],
                                item["card_name"], item["language"])
                if not item["card_id"] or item["karte_fehlt"]:
                    item["candidates"] = _order_item_candidates(c, item["card_name"])
                items.append(item)

            recipient_lines = [ln.strip() for ln in (order["address"] or "").splitlines() if ln.strip()]
            detected_lang = detect_language(recipient_lines)
            effective_lang = order["print_language"] or detected_lang
            order_details.append({
                "id": order["id"],
                "buyer_name": order["buyer_name"],
                "display_date": order["display_date"],
                "status": order["status"],
                "order_number": order["order_number"],
                "address": order["address"] or "",
                "address_confirmed": bool(order["address_confirmed"]),
                "language": effective_lang,
                "language_overridden": bool(order["print_language"]),
                # Woher der Verkauf kam. Bei einem Direktverkauf steht kein
                # Cardmarket dahinter — die Liste zeigt das an, damit man beim
                # Drucken das passende Dokument wählt.
                "quelle": order["quelle"] or "cardmarket",
                "verkaufskanal": order["verkaufskanal"] or "cardmarket",
                "amounts": {
                    "gesamtwert": order["amount_gesamtwert"],
                    "gebuehren": order["amount_gebuehren"],
                    "auszahlung": order["amount_auszahlung"],
                    "versand": order["amount_versand"],
                    "gesamt": order["amount_gesamt"],
                },
                "items": items,
                # Positionen, die beim Abschließen nicht abgezogen würden.
                "nicht_zugeordnet": [
                    f"{i['quantity']}× {i['card_name']}" for i in items
                    if not i["entfernt"] and (not i["card_id"] or i["karte_fehlt"])],
                "alt": (order["display_date"] or "") < cutoff_date,
            })

    service = get_order_service()
    polling_enabled = service.is_enabled()

    return render_template(
        "orders.html",
        orders=order_details,
        polling_enabled=polling_enabled,
        aeltere=aeltere,
        alle=alle,
        frist_tage=ORDER_CUTOFF_DAYS,
    )


@app.route("/orders/<int:order_id>/betraege", methods=["POST"])
@login_required
def betraege_von_hand(order_id: int):
    """Betraege einer Bestellung von Hand erfassen.

    Nur fuer die Faelle, in denen die Mail sie nicht hergibt. Geprueft wird
    mit denselben Kontrollrechnungen wie in der Buchhaltung, damit eine
    Eingabe nicht erst dort scheitert. Bei einem Fehler wird nichts
    geschrieben.
    """
    from TCGInventory import betraege as betraege_modul

    werte = {}
    fehler = []
    for schluessel in betraege_modul.FELDER:
        try:
            werte[schluessel] = betraege_modul.parse_betrag(
                request.form.get(schluessel, ""))
        except betraege_modul.BetragFehler as exc:
            fehler.append(f"{betraege_modul.BESCHRIFTUNG[schluessel]}: {exc}")

    if not fehler:
        with sqlite3.connect(DB_FILE) as conn:
            gesetzt, fehler = betraege_modul.speichere(
                conn, order_id, werte, session.get("user", "system"),
                bestellnummer=request.form.get("order_number"))
        if not fehler:
            flash(f"{gesetzt} Betrag/Betraege von Hand erfasst.", "success")

    for meldung in fehler:
        flash(meldung, "error")
    return redirect(url_for("bestellungen_nachlesen"))


@app.route("/orders/nachlesen", methods=["GET", "POST"])
@login_required
def bestellungen_nachlesen():
    """Fehlende Betraege aus den Original-Mails nachtragen.

    Die Buchhaltung bucht nur, was in der Bestellmail steht. Aelteren
    Bestellungen fehlen die Betraege — beim Einlesen wurden sie damals noch
    nicht erfasst. Die Roh-Mail ist nicht gespeichert, die Gmail-Message-ID
    aber schon: damit laesst sich dieselbe Quelle ein zweites Mal lesen.

    Standardmaessig nur Vorschau. Geschrieben wird erst auf ausdruecklichen
    Knopfdruck, und auch dann werden **nur leere** Felder gefuellt.
    """
    from TCGInventory import nachlesen as nachlesen_modul

    ergebnis = None
    geschrieben = False
    if request.method == "POST":
        schreiben = request.form.get("aktion") == "uebernehmen"
        with sqlite3.connect(DB_FILE) as conn:
            ergebnis = nachlesen_modul.lese_nach(conn, schreiben=schreiben)
        geschrieben = schreiben
        if schreiben:
            flash(f"{ergebnis.ergaenzt} Bestellung(en) ergaenzt, "
                  f"{ergebnis.unveraendert} unveraendert, "
                  f"{ergebnis.ohne_mail} ohne abrufbare Mail.")

    from TCGInventory import betraege as betraege_modul

    with sqlite3.connect(DB_FILE) as conn:
        conn.row_factory = sqlite3.Row
        offen = nachlesen_modul.offene_bestellungen(conn)
        luecken = []
        for zeile in offen:
            fehlend = [name for name in nachlesen_modul.BETRAGSFELDER
                       if nachlesen_modul._fehlt(zeile[name])]
            if nachlesen_modul._fehlt(zeile["order_number"]):
                fehlend.append("order_number")
            # Vorhandene Betraege ins Formular vorbelegen, damit nur die
            # Luecken einzutragen sind und nichts versehentlich verlorengeht.
            vorbelegt = {}
            for schluessel, spalte in betraege_modul.FELDER.items():
                wert = zeile[spalte]
                vorbelegt[schluessel] = (
                    f"{wert:.2f}".replace(".", ",") if wert is not None else "")
            luecken.append({
                "id": zeile["id"],
                "order_number": zeile["order_number"],
                "buyer_name": zeile["buyer_name"],
                "hat_mail": bool(zeile["email_message_id"]),
                "fehlend": fehlend,
                "werte": vorbelegt,
            })

    return render_template("orders_nachlesen.html", luecken=luecken,
                           ergebnis=ergebnis, geschrieben=geschrieben)


#: Verkaufte Bestellungen je Seite im Archiv.
VERKAUFTE_JE_SEITE = 25


@app.route("/orders/verkauft")
@login_required
def verkaufte_bestellungen():
    """Bereits verkaufte Bestellungen — zum Nachdrucken.

    Die Übersicht zeigt nur **offene** Bestellungen: wer auf „Verkauft" drückt,
    verliert damit den Weg zum Beileger, obwohl alle Angaben noch da sind
    (``mark_order_sold`` setzt nur den Status und zieht die Karten ab, die
    Positionen bleiben unverändert). Genau dieser Weg fehlte, wenn der Ausdruck
    vergessen wurde.

    Bewusst **ohne** die Frist ``ORDER_CUTOFF_DAYS`` der offenen Liste: hier
    geht es gerade um Zurückliegendes. Stattdessen seitenweise, mit Suche nach
    Bestellnummer oder Käufer.

    Diese Seite ändert nichts am Bestand. Sie bietet keinen „Verkauft"-Knopf
    und kein Löschen — nur Drucken und, weil ohne bestätigte Adresse kein
    Beileger entsteht, das Bestätigen der Adresse.
    """
    suche = (request.args.get("q") or "").strip()
    try:
        seite = max(1, int(request.args.get("seite", 1)))
    except (TypeError, ValueError):
        seite = 1

    bedingung = "o.status = 'sold'"
    werte: list = []
    if suche:
        # LIKE mit Platzhaltern des Benutzers ist hier harmlos: es weitet
        # höchstens die eigene Suche aus, die Werte bleiben Parameter.
        bedingung += " AND (COALESCE(o.order_number, '') LIKE ? OR o.buyer_name LIKE ?)"
        werte += [f"%{suche}%", f"%{suche}%"]

    with sqlite3.connect(DB_FILE) as conn:
        conn.row_factory = sqlite3.Row
        c = conn.cursor()
        c.execute(f"SELECT COUNT(*) FROM orders o WHERE {bedingung}", werte)
        gesamt = c.fetchone()[0]

        c.execute(
            f"""
            SELECT o.id, o.buyer_name, o.order_number, o.address, o.address_confirmed,
                   o.print_language, o.amount_versand, o.quelle, o.verkaufskanal,
                   COALESCE(o.date_completed, o.email_date, o.date_received) AS abschluss
            FROM orders o
            WHERE {bedingung}
            ORDER BY abschluss DESC, o.id DESC
            LIMIT ? OFFSET ?
            """,
            werte + [VERKAUFTE_JE_SEITE, (seite - 1) * VERKAUFTE_JE_SEITE],
        )
        zeilen = c.fetchall()

        bestellungen = []
        for zeile in zeilen:
            positionen = positionen_modul.positionen(conn, zeile["id"],
                                                      nur_gelieferte=True)
            # Der Warenwert wird aus den Positionen gebildet — dasselbe, was der
            # Beileger druckt. Fehlt bei einer Position der Preis, wird das
            # gesagt und nicht als 0,00 € verrechnet.
            ohne_preis = sum(1 for p in positionen if p["unit_price"] is None)
            warenwert = sum(
                (p["unit_price"] or 0) * (p["quantity"] or 1)
                for p in positionen if p["unit_price"] is not None
            )
            bestellungen.append({
                "id": zeile["id"],
                "buyer_name": zeile["buyer_name"],
                "order_number": zeile["order_number"],
                "abschluss": zeile["abschluss"],
                "address": zeile["address"] or "",
                "address_confirmed": bool(zeile["address_confirmed"]),
                "language": zeile["print_language"] or detect_language(
                    [ln.strip() for ln in (zeile["address"] or "").splitlines() if ln.strip()]
                ),
                "quelle": zeile["quelle"] or "cardmarket",
                "verkaufskanal": zeile["verkaufskanal"] or "cardmarket",
                "positionen": positionen,
                "stueck": sum(p["quantity"] or 1 for p in positionen),
                "warenwert": warenwert,
                "ohne_preis": ohne_preis,
            })

    letzte_seite = max(1, -(-gesamt // VERKAUFTE_JE_SEITE))   # aufgerundet
    return render_template(
        "orders_sold.html",
        bestellungen=bestellungen,
        suche=suche,
        seite=seite,
        letzte_seite=letzte_seite,
        gesamt=gesamt,
    )


def _zurueck_nach_speichern():
    """Wohin nach dem Speichern — offene Liste oder Archiv.

    Das Ziel kommt aus einem festen Formularfeld mit bekanntem Wert, nicht aus
    einer freien URL: so lässt sich die Weiterleitung nicht auf eine fremde
    Adresse umbiegen.
    """
    if request.form.get("zurueck") == "verkauft":
        return redirect(url_for(
            "verkaufte_bestellungen",
            q=(request.form.get("q") or "").strip() or None,
            seite=(request.form.get("seite") or "").strip() or None,
        ))
    return redirect(url_for("list_orders"))


def _order_item_candidates(cursor, card_name):
    """Return available inventory cards that could match an order position.

    Used only to present a manual choice for unresolved/ambiguous positions —
    never to auto-decide. Exact name matches first; if none, a name substring
    search provides suggestions (the user picks).
    """
    cols = ("id, name, set_code, language, foil, condition, collector_number, "
            "storage_code, image_url, quantity")
    cursor.execute(
        f"SELECT {cols} FROM cards WHERE LOWER(name) = LOWER(?) "
        "AND status = 'verfügbar' AND quantity > 0 ORDER BY set_code, language",
        (card_name,),
    )
    rows = [dict(r) for r in cursor.fetchall()]
    if rows:
        return rows

    # Cardmarket kuerzt lange Produktnamen mit "...". Mit den Punkten drin
    # findet die Suche nichts — deshalb nur den Anfang davor verwenden.
    suchtext = card_name or ""
    for marke in ("...", "…"):
        if marke in suchtext:
            suchtext = suchtext.split(marke, 1)[0]
            break
    suchtext = suchtext.strip()
    if not suchtext:
        return []

    # Auch der hinterlegte Cardmarket-Name zaehlt: bei Displays und Precons ist
    # er oft der einzige Anhaltspunkt, weil der interne Name ein anderer ist.
    cursor.execute(
        f"SELECT {cols} FROM cards WHERE (LOWER(name) LIKE LOWER(?) "
        "OR LOWER(COALESCE(cardmarket_name, '')) LIKE LOWER(?)) "
        "AND status = 'verfügbar' AND quantity > 0 ORDER BY name, set_code LIMIT 12",
        (f"%{suchtext}%", f"%{suchtext}%"),
    )
    return [dict(r) for r in cursor.fetchall()]


@app.route("/orders/items/<int:item_id>/entfernen", methods=["POST"])
@login_required
def order_item_entfernen(item_id: int):
    """Eine Position aus der Bestellung nehmen (Ware nicht lieferbar).

    Die Zeile wird gekennzeichnet, nicht geloescht: der Beleg laesst sie weg,
    der Bestand zieht sie nicht ab, und die Buchhaltung braucht den Betrag
    noch fuer die Erstattung.
    """
    grund = request.form.get("grund", "")
    bestand = bool(request.form.get("bestand_korrigieren"))
    with sqlite3.connect(DB_FILE) as conn:
        try:
            ergebnis = positionen_modul.entferne(
                conn, item_id, grund, benutzer=session.get("user", "system"),
                bestand_korrigieren=bestand)
        except positionen_modul.PositionFehler as exc:
            flash(str(exc), "error")
            return redirect(url_for("list_orders"))
    meldung = ("Position aus der Bestellung genommen. Sie erscheint nicht mehr "
               "auf dem Beleg und wird nicht abgezogen.")
    if ergebnis["bestand_korrigiert"]:
        meldung += (f" Bestand um {ergebnis['bestand_korrigiert']} "
                    f"gesenkt.")
    meldung += " Den erstatteten Betrag in der Buchhaltung erfassen."
    flash(meldung)
    return redirect(url_for("list_orders"))


@app.route("/orders/items/<int:item_id>/zurueck", methods=["POST"])
@login_required
def order_item_zurueck(item_id: int):
    """Eine herausgenommene Position wieder aufnehmen.

    Der Bestand wird dabei nicht wieder erhoeht -- ob die Karte inzwischen
    aufgetaucht ist, weiss das Programm nicht.
    """
    with sqlite3.connect(DB_FILE) as conn:
        try:
            positionen_modul.stelle_zurueck(conn, item_id)
        except positionen_modul.PositionFehler as exc:
            flash(str(exc), "error")
            return redirect(url_for("list_orders"))
    flash("Position wieder aufgenommen. Der Bestand wurde nicht verändert — "
          "bitte prüfen, ob die Menge stimmt.")
    return redirect(url_for("list_orders"))


@app.route("/orders/items/<int:item_id>/zuordnen")
@login_required
def order_item_suche(item_id: int):
    """Eine Bestellposition von Hand aus dem ganzen Bestand waehlen.

    Die Kandidatenliste in der Bestelluebersicht sucht ueber den Namen aus der
    Mail. Bei versiegelter Ware heisst der Artikel im Bestand aber oft ganz
    anders — dann bleibt die Liste leer und es gibt keinen Weg weiter. Hier
    laesst sich frei suchen.

    Rein lesend; zugeordnet wird ueber die bestehende Route.
    """
    suche = (request.args.get("q") or "").strip()
    with sqlite3.connect(DB_FILE) as conn:
        conn.row_factory = sqlite3.Row
        c = conn.cursor()
        c.execute(
            "SELECT i.id, i.card_name, i.set_name, i.quantity, i.condition, "
            "       i.language, i.order_id, o.order_number, o.buyer_name "
            "FROM order_items i JOIN orders o ON o.id = i.order_id "
            "WHERE i.id = ?", (item_id,))
        position = c.fetchone()
        if not position:
            flash("Diese Position gibt es nicht.", "error")
            return redirect(url_for("list_orders"))

        treffer = []
        if suche:
            c.execute(
                "SELECT id, name, set_code, language, foil, condition, "
                "       collector_number, storage_code, location_hint, "
                "       image_url, quantity, item_type, cardmarket_name "
                "FROM cards WHERE (LOWER(name) LIKE LOWER(?) "
                "   OR LOWER(COALESCE(cardmarket_name, '')) LIKE LOWER(?)) "
                "AND status = 'verfügbar' AND quantity > 0 "
                "ORDER BY name, set_code LIMIT 50",
                (f"%{suche}%", f"%{suche}%"))
            treffer = [dict(r) for r in c.fetchall()]

    return render_template("order_item_suche.html", position=dict(position),
                           treffer=treffer, suche=suche)


@app.route("/orders/items/<int:item_id>/assign", methods=["POST"])
@login_required
def assign_order_item(item_id: int):
    """Manually link an order position to a chosen inventory card (candidate)."""
    card_id = request.form.get("card_id")
    if not card_id or not card_id.isdigit():
        flash("Keine Karte ausgewählt", "error")
        return redirect(url_for("list_orders"))
    with sqlite3.connect(DB_FILE) as conn:
        c = conn.cursor()
        c.execute(
            "SELECT storage_code, image_url, location_hint FROM cards WHERE id = ?",
            (int(card_id),),
        )
        card = c.fetchone()
        if not card:
            flash("Karte nicht gefunden", "error")
            return redirect(url_for("list_orders"))
        # Cards live on a binder slot; products (display/accessory) use the
        # free-text location instead — fall back to it so the picker sees where
        # to find the item.
        where = card[0] or card[2] or ""
        c.execute(
            "UPDATE order_items SET card_id = ?, match_status = 'matched', "
            "storage_code = ?, image_url = COALESCE(image_url, ?) WHERE id = ?",
            (int(card_id), where, card[1], item_id),
        )
        conn.commit()
    flash("Position zugeordnet.")
    return redirect(url_for("list_orders"))


@app.route("/orders/items/<int:item_id>/condition", methods=["POST"])
@login_required
def update_order_item_condition(item_id: int):
    """Set the condition (Zustand) of an order position manually.

    The value is validated against the allowed condition codes and then shown on
    the printed shipping note, which reads ``order_items.condition``.
    """
    allowed = {"", "MT", "NM", "EX", "GD", "LP", "PL", "PO"}
    condition = (request.form.get("condition", "") or "").strip().upper()
    if condition not in allowed:
        flash("Ungültiger Zustand", "error")
        return redirect(url_for("list_orders"))
    with sqlite3.connect(DB_FILE) as conn:
        c = conn.cursor()
        c.execute("UPDATE order_items SET condition = ? WHERE id = ?", (condition, item_id))
        conn.commit()
    flash("Zustand aktualisiert.")
    return redirect(url_for("list_orders"))


@app.route("/orders/<int:order_id>/address", methods=["POST"])
@login_required
def update_order_address(order_id: int):
    """Save the user-confirmed / corrected shipping address for an order.

    Saving marks the address as confirmed (``address_confirmed = 1``), which is
    the precondition for printing the shipping note.
    """
    address = request.form.get("address", "").strip()
    with sqlite3.connect(DB_FILE) as conn:
        c = conn.cursor()
        c.execute(
            "UPDATE orders SET address = ?, address_confirmed = 1 WHERE id = ?",
            (address, order_id),
        )
        conn.commit()
    flash("Adresse gespeichert und bestätigt.")
    return _zurueck_nach_speichern()


@app.route("/orders/<int:order_id>/number", methods=["POST"])
@login_required
def update_order_number(order_id: int):
    """Cardmarket-Bestellnummer nachtragen.

    Die Nummer kommt normalerweise aus der Mail. Bestellungen, die vor dem
    Erkennen des englischen Formats ("Shipment 12345") eingelesen wurden, haben
    sie leer — dann druckt der Beileger ersatzweise die interne ID. Hier lässt
    sie sich einmalig nachtragen; die Roh-Mail wird nicht gespeichert, ein
    automatisches Nachparsen ist daher nicht möglich.
    """
    nummer = (request.form.get("order_number", "") or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9\-/]{3,32}", nummer):
        flash("Ungültige Bestellnummer.", "error")
        return redirect(url_for("list_orders"))
    with sqlite3.connect(DB_FILE) as conn:
        conn.execute("UPDATE orders SET order_number = ? WHERE id = ?", (nummer, order_id))
        conn.commit()
    flash(f"Bestellnummer {nummer} gespeichert.")
    return redirect(url_for("list_orders"))


@app.route("/orders/<int:order_id>/language", methods=["POST"])
@login_required
def set_order_language(order_id: int):
    """Manually override the shipping-note language (de/en) before printing."""
    lang = (request.form.get("language", "") or "").strip().lower()
    if lang not in ("de", "en"):
        flash("Ungültige Sprache", "error")
        return _zurueck_nach_speichern()
    with sqlite3.connect(DB_FILE) as conn:
        c = conn.cursor()
        c.execute("UPDATE orders SET print_language = ? WHERE id = ?", (lang, order_id))
        conn.commit()
    flash(f"Beileger-Sprache auf {lang.upper()} gesetzt.")
    return _zurueck_nach_speichern()


@app.route("/orders/<int:order_id>/shipping_note")
@login_required
def shipping_note_pdf(order_id: int):
    """Generate and serve the A4 shipping note (Beileger) for an order.

    Uses only the *confirmed* address — if the address has not been confirmed
    yet, the user is told to confirm it first instead of printing the raw one.
    """
    with sqlite3.connect(DB_FILE) as conn:
        conn.row_factory = sqlite3.Row
        c = conn.cursor()
        c.execute(
            "SELECT order_number, buyer_name, address, address_confirmed, print_language, "
            "amount_gesamtwert, amount_versand, amount_gesamt FROM orders WHERE id = ?",
            (order_id,),
        )
        order = c.fetchone()
        if not order:
            flash("Bestellung nicht gefunden", "error")
            return redirect(url_for("list_orders"))
        if not order["address_confirmed"] or not (order["address"] or "").strip():
            flash(
                "Bitte zuerst die Lieferadresse bestätigen (Adresse speichern), "
                "bevor der Beileger gedruckt wird.",
                "warning",
            )
            return redirect(url_for("list_orders"))

        # Herausgenommene Positionen gehoeren nicht auf den Beleg: der Kaeufer
        # bekommt sie nicht und hat den Betrag dafuer zurueck.
        positions = [
            {"quantity": r["quantity"], "name": r["card_name"], "set_name": r["set_name"],
             "condition": r["condition"], "unit_price": r["unit_price"], "foil": r["foil"]}
            for r in positionen_modul.positionen(conn, order_id, nur_gelieferte=True)
        ]
        entfernt_zeilen, entfernt_stueck = positionen_modul.anzahl_entfernt(
            conn, order_id)

    recipient_lines = [ln.strip() for ln in order["address"].splitlines() if ln.strip()]
    # Language: manual override if set, otherwise auto-detect from the country.
    lang = order["print_language"] or detect_language(recipient_lines)
    pdf_bytes = render_shipping_note(
        recipient_lines=recipient_lines,
        order_number=order["order_number"] or str(order_id),
        positions=positions,
        buyer_name=order["buyer_name"] or "",
        lang=lang,
        # Subtotal/total are computed from the actual item prices in the note, so
        # they stay consistent (the mail's "Gesamtwert" is the grand total, not
        # the item subtotal). Only shipping is taken from the order.
        totals={"shipping": order["amount_versand"]},
        entfallene_positionen=entfernt_zeilen,
    )
    filename = f"beileger_{order['order_number'] or order_id}.pdf"
    return Response(
        pdf_bytes,
        mimetype="application/pdf",
        headers={"Content-Disposition": f"inline; filename={filename}"},
    )


@app.route("/orders/<int:order_id>/quittung")
@login_required
def quittung_pdf(order_id: int):
    """Quittung (A5) für den Verkauf vor Ort — ohne Adresse.

    Gegenstück zum Beileger: der ist ein Anschreiben fürs Fensterkuvert, diese
    hier ist der Beleg, den man über den Tisch reicht.
    """
    with sqlite3.connect(DB_FILE) as conn:
        conn.row_factory = sqlite3.Row
        c = conn.cursor()
        c.execute(
            "SELECT order_number, buyer_name, verkaufskanal, amount_versand, "
            "email_date, date_received FROM orders WHERE id = ?", (order_id,))
        order = c.fetchone()
        if not order:
            flash("Bestellung nicht gefunden", "error")
            return redirect(url_for("list_orders"))
        positions = [
            {"quantity": r["quantity"], "name": r["card_name"],
             "set_name": r["set_name"], "condition": r["condition"],
             "unit_price": r["unit_price"], "foil": r["foil"]}
            for r in positionen_modul.positionen(conn, order_id, nur_gelieferte=True)
        ]

    pdf_bytes = render_quittung(
        positionen=positions,
        beleg_nummer=order["order_number"] or str(order_id),
        kanal=order["verkaufskanal"] or "direktverkauf",
        versand=order["amount_versand"] or 0,
        kaeufer=order["buyer_name"] or "",
        datum=(order["email_date"] or order["date_received"] or "")[:10] or None,
    )
    filename = f"quittung_{order['order_number'] or order_id}.pdf"
    return Response(
        pdf_bytes,
        mimetype="application/pdf",
        headers={"Content-Disposition": f"inline; filename={filename}"},
    )


# ---------------------------------------------------------------------------
# Rechnungen (rechnung.py)
# ---------------------------------------------------------------------------
#: Rechnungen je Seite in der Übersicht.
RECHNUNGEN_JE_SEITE = 25


@app.route("/orders/<int:order_id>/rechnung", methods=["GET", "POST"])
@login_required
def rechnung_zu_bestellung(order_id: int):
    """Rechnung zu einer Bestellung ansehen, ausstellen oder berichtigen.

    Der Entwurf speichert nichts. Beim Ausstellen wird das fertige PDF
    abgelegt; jeder Nachdruck liefert genau dieses Dokument.
    """
    eingabe: dict = {}
    with sqlite3.connect(DB_FILE) as conn:
        if request.method == "POST":
            eingabe = {"empfaenger": request.form.get("empfaenger", ""),
                       "sprache": request.form.get("sprache", "")}
            ersetzt = request.form.get("ersetzt_id", "").strip()
            try:
                if request.form.get("aktion") == "entwurf":
                    inhalt = rechnung_modul.entwurf(
                        conn, order_id, eingabe["empfaenger"], eingabe["sprache"])
                    return _pdf_antwort(inhalt, f"rechnung_entwurf_{order_id}.pdf")
                if request.form.get("aktion") == "preise":
                    anzahl = rechnung_modul.trage_preise_nach(conn, order_id, {
                        int(feld[6:]): wert for feld, wert in request.form.items()
                        if feld.startswith("preis_") and feld[6:].isdigit()})
                    flash(f"{anzahl} Preis(e) nachgetragen.", "success")
                    return redirect(url_for("rechnung_zu_bestellung",
                                            order_id=order_id))
                neu = rechnung_modul.stelle_aus(
                    conn, order_id, eingabe["empfaenger"], eingabe["sprache"],
                    benutzer=session.get("user", "system"),
                    ersetzt_id=int(ersetzt) if ersetzt.isdigit() else None,
                    summe_bestaetigt=request.form.get("summe_bestaetigt") == "1")
                flash(f"Rechnung {neu['nummer']} ausgestellt und gespeichert.",
                      "success")
                return redirect(url_for("rechnung_zu_bestellung", order_id=order_id))
            except rechnung_modul.RechnungFehler as exc:
                flash(str(exc), "error")

        daten = rechnung_modul.vorgang(conn, order_id)
        if daten is None:
            flash("Bestellung nicht gefunden", "error")
            return redirect(url_for("list_orders"))
        vorhandene = rechnung_modul.zu_bestellung(conn, order_id)
        angaben_fehlen = rechnung_modul.fehlende_angaben(rechnung_modul.angaben(conn))

    gueltig = vorhandene[0] if vorhandene else None
    return render_template(
        "rechnung.html", daten=daten, vorhandene=vorhandene, gueltig=gueltig,
        angaben_fehlen=angaben_fehlen, euro=rechnung_modul.euro,
        heute=datetime.now().strftime("%d.%m.%Y"),
        formular_offen=bool(eingabe),
        empfaenger=eingabe.get("empfaenger")
        or (gueltig["empfaenger"] if gueltig else daten["adresse"]),
        sprache=eingabe.get("sprache")
        or (gueltig["sprache"] if gueltig else daten["sprache"]))


@app.route("/rechnungen")
@login_required
def rechnungen_liste():
    """Alle ausgestellten Rechnungen — zum Nachdrucken."""
    suche = (request.args.get("q") or "").strip()
    try:
        seite = max(1, int(request.args.get("seite", 1)))
    except (TypeError, ValueError):
        seite = 1
    with sqlite3.connect(DB_FILE) as conn:
        gesamt, eintraege = rechnung_modul.liste(
            conn, suche, RECHNUNGEN_JE_SEITE, (seite - 1) * RECHNUNGEN_JE_SEITE)
    return render_template(
        "rechnungen.html", rechnungen=eintraege, suche=suche, seite=seite,
        gesamt=gesamt, euro=rechnung_modul.euro,
        letzte_seite=max(1, -(-gesamt // RECHNUNGEN_JE_SEITE)))


@app.route("/rechnungen/<int:rechnung_id>/pdf")
@login_required
def rechnung_pdf(rechnung_id: int):
    """Das gespeicherte PDF — bei jedem Aufruf unverändert dasselbe."""
    with sqlite3.connect(DB_FILE) as conn:
        gefunden = rechnung_modul.pdf(conn, rechnung_id)
    if gefunden is None:
        flash("Rechnung nicht gefunden", "error")
        return redirect(url_for("rechnungen_liste"))
    nummer, inhalt = gefunden
    return _pdf_antwort(inhalt, f"rechnung_{nummer}.pdf")


@app.route("/system/rechnungsangaben", methods=["GET", "POST"])
@login_required
def rechnungsangaben_view():
    """Name und Steuerangaben für die Rechnung eintragen.

    Sie stehen nur in der Datenbank, nie im (öffentlichen) Repository.
    """
    with sqlite3.connect(DB_FILE) as conn:
        werte = rechnung_modul.angaben(conn)
        if request.method == "POST":
            werte = {f: request.form.get(f, "") for f in rechnung_modul.ANGABEN}
            try:
                rechnung_modul.speichere_angaben(
                    conn, werte["name"], werte["steuernummer"], werte["ust_id"],
                    werte["kleinunternehmer"] == "1")
                flash("Rechnungsangaben gespeichert.", "success")
                return redirect(url_for("rechnungsangaben_view"))
            except rechnung_modul.RechnungFehler as exc:
                flash(str(exc), "error")
    return render_template("rechnungsangaben.html", werte=werte,
                           betrieb=get_shop_config())


def _pdf_antwort(inhalt: bytes, dateiname: str) -> Response:
    return Response(
        inhalt, mimetype="application/pdf",
        headers={"Content-Disposition": f"inline; filename={dateiname}",
                 "Cache-Control": "no-store"})


@app.route("/orders/neu", methods=["GET", "POST"])
@login_required
def direktverkauf_neu():
    """Einen Verkauf ohne Cardmarket-Bestellung von Hand erfassen.

    Karten werden über die Bestandssuche im Formular gewählt (``/api/bestand``)
    und dann ausgebucht. Ein eingetippter Name, den es im Bestand gibt, wird
    abgelehnt, solange er nicht ausdrücklich als „nicht im Bestand" markiert
    ist — sonst bliebe die verkaufte Karte im Bestand stehen. Bei einem Fehler
    bleiben alle Eingaben im Formular stehen.
    """
    kennung = request.form.get("formular_id") if request.method == "POST" else None
    if request.method == "POST" and _formular_schon_benutzt(kennung):
        flash("Dieser Verkauf wurde eben schon erfasst – das Formular kam ein "
              "zweites Mal an (Doppelklick?). Nicht noch einmal ausgebucht.", "warning")
        return redirect(url_for("verkaufte_bestellungen"))

    zeilen: list[dict] = []
    kopf: dict = {}
    if request.method == "POST":
        positionen = []
        # Die Zeilen kommen als gleich lange Listen aus dem Formular.
        namen = request.form.getlist("card_name")
        karten_ids = request.form.getlist("card_id")
        mengen = request.form.getlist("quantity")
        preise = request.form.getlist("unit_price")
        ohne = request.form.getlist("ohne_bestand")
        for i in range(len(preise)):
            karte_id = (karten_ids[i] if i < len(karten_ids) else "").strip()
            name = (namen[i] if i < len(namen) else "").strip()
            if not karte_id and not name and not (preise[i] or "").strip():
                continue                      # leere Zeile im Formular
            zeile = {
                "card_id": int(karte_id) if karte_id.isdigit() else None,
                "card_name": name,
                "quantity": mengen[i] if i < len(mengen) else "1",
                "unit_price": preise[i],
                "ohne_bestand": (ohne[i] if i < len(ohne) else "0") == "1",
            }
            positionen.append(zeile)
            zeilen.append(dict(zeile))
        kopf = {f: request.form.get(f, "") for f in
                ("kanal", "datum", "kaeufer", "versand", "adresse")}
        try:
            ergebnis = direktverkauf.erstelle_bestellung(
                positionen=positionen,
                kaeufer=request.form.get("kaeufer", ""),
                kanal=request.form.get("kanal", "direktverkauf"),
                versand=request.form.get("versand", ""),
                adresse=request.form.get("adresse", ""),
                datum=request.form.get("datum") or None,
                benutzer=session.get("user", "system"),
            )
            # Konnte eine Karte nicht ausgebucht werden, steht der Verkauf im
            # System, während sie weiter im Regal liegt. Das muss gesagt
            # werden — sonst fällt es erst beim nächsten Zählen auf.
            if ergebnis.get("nicht_ausgebucht"):
                flash(
                    "Achtung: "
                    + ", ".join(sorted(set(ergebnis["nicht_ausgebucht"])))
                    + " konnte(n) nicht aus dem Bestand ausgebucht werden. "
                      "Der Verkauf ist erfasst — bitte den Bestand von Hand "
                      "prüfen.", "warning")
            return redirect(url_for("direktverkauf_beleg",
                                    order_id=ergebnis["order_id"]))
        except direktverkauf.DirektverkaufFehler as exc:
            flash(str(exc), "error")
            # Nichts angelegt: dieselbe Kennung darf noch einmal kommen.
            _formular_freigeben(kennung)

    # Vorauswahl, wenn aus der Kartenübersicht heraus aufgerufen.
    karte_id = request.args.get("card_id", "")
    if not zeilen and karte_id.isdigit():
        zeilen = [{"card_id": int(karte_id), "card_name": "", "quantity": "1",
                   "unit_price": "", "ohne_bestand": False}]
    # Zu jeder gewählten Karte, was der Bestand über sie sagt.
    with sqlite3.connect(DB_FILE) as conn:
        conn.row_factory = sqlite3.Row
        for zeile in zeilen:
            zeile["info"] = None
            if zeile.get("card_id"):
                info = conn.execute(
                    "SELECT id, name, set_code, collector_number, language, "
                    "condition, foil, quantity, storage_code, location_hint, "
                    "item_type FROM cards WHERE id = ?",
                    (zeile["card_id"],)).fetchone()
                if info:
                    zeile["info"] = dict(info)
                    zeile["card_name"] = zeile["card_name"] or info["name"]
                else:
                    zeile["card_id"] = None
    if not zeilen:
        zeilen = [{"card_id": None, "card_name": "", "quantity": "1",
                   "unit_price": "", "ohne_bestand": False, "info": None}]
    return render_template(
        "direktverkauf_form.html",
        kanaele=direktverkauf.KANAELE,
        zeilen=zeilen,
        kopf=kopf,
        heute=datetime.now().strftime("%Y-%m-%d"),
    )


@app.route("/api/bestand")
@login_required
def bestand_api():
    """Verfügbare Artikel aus dem eigenen Bestand — für den Direktverkauf.

    Alle Wörter der Suche müssen im Namen (oder im Cardmarket-Namen eines
    Produkts) vorkommen; eine Zahl darf auch die Sammlernummer sein. Genaue
    Treffer und Namensanfänge zuerst. Rein lesend.
    """
    suche = (request.args.get("q") or "").strip()
    if len(suche) < 2:
        return jsonify([])
    bedingungen, werte = [], []
    for wort in suche.split()[:5]:
        muster = _like_muster(wort)
        bedingungen.append(
            "(name LIKE ? ESCAPE '\\' OR COALESCE(cardmarket_name, '') LIKE ? ESCAPE '\\' "
            "OR COALESCE(collector_number, '') = ?)")
        werte += [muster, muster, wort]
    anfang = _like_muster(suche)[1:]          # „text%": Name beginnt so
    with sqlite3.connect(DB_FILE) as conn:
        conn.row_factory = sqlite3.Row
        zeilen = conn.execute(
            "SELECT id, name, set_code, collector_number, language, foil, "
            "condition, quantity, storage_code, location_hint, image_url, "
            "item_type, market_price FROM cards "
            "WHERE status = 'verfügbar' AND quantity > 0 AND "
            + " AND ".join(bedingungen) +
            " ORDER BY (LOWER(name) = LOWER(?)) DESC, (name LIKE ? ESCAPE '\\') DESC, "
            "name COLLATE NOCASE, set_code, collector_number LIMIT 20",
            werte + [suche, anfang]).fetchall()
    return jsonify([{
        "id": z["id"], "name": z["name"], "set_code": (z["set_code"] or "").upper(),
        "collector_number": z["collector_number"] or "",
        "language": (z["language"] or "").upper(), "foil": bool(z["foil"]),
        "condition": z["condition"] or "", "quantity": z["quantity"],
        "platz": z["storage_code"] or z["location_hint"] or "",
        "image_url": z["image_url"] or "", "item_type": z["item_type"] or "card",
        "market_price": z["market_price"],
    } for z in zeilen])


@app.route("/orders/<int:order_id>/beleg")
@login_required
def direktverkauf_beleg(order_id: int):
    """Abschlussseite nach einem Direktverkauf: welcher Beleg soll es sein?

    Der Verkauf steht bereits auf „verkauft" und taucht deshalb nicht in der
    Liste der offenen Bestellungen auf — von hier aus wird gedruckt.
    """
    with sqlite3.connect(DB_FILE) as conn:
        conn.row_factory = sqlite3.Row
        c = conn.cursor()
        order = c.execute(
            "SELECT id, order_number, buyer_name, verkaufskanal, address, "
            "address_confirmed, amount_gesamt, amount_versand, date_completed "
            "FROM orders WHERE id = ?", (order_id,)).fetchone()
        if not order:
            flash("Verkauf nicht gefunden", "error")
            return redirect(url_for("list_orders"))
        items = [dict(r) for r in c.execute(
            "SELECT card_name, quantity, unit_price, set_name, condition "
            "FROM order_items WHERE order_id = ? ORDER BY id", (order_id,))]
    return render_template("direktverkauf_beleg.html",
                           order=dict(order), items=items,
                           belegarten=direktverkauf.BELEGARTEN)


@app.route("/orders/<int:order_id>/mark_sold", methods=["POST"])
@login_required
def mark_order_sold(order_id: int):
    """Mark an order as shipped/sold: decrement exactly the linked card_id(s).

    Idempotent — only an ``open`` order is processed, so a second click does not
    decrement inventory again. Positions without a linked card_id are reported,
    not guessed.

    Alles in **einer** Transaktion: der Status wechselt zuerst, und zwar nur,
    wenn die Bestellung noch offen ist. Damit hält die erste Anfrage die
    Schreibsperre, bis auch der letzte Abzug steht; eine zweite, gleichzeitige
    (Doppelklick) wartet und findet die Bestellung dann schon verkauft vor.
    Zuvor wurde erst abgezogen und danach der Status gesetzt — zwei Klicks
    zogen doppelt ab. Bricht etwas ab, ist nichts geschrieben.

    Je Position wird festgehalten, wie viele Exemplare wirklich abgezogen
    wurden (``order_items.abgezogen``). Was nicht abgezogen werden konnte,
    steht in der Meldung und bleibt unter „Bestand prüfen" stehen.
    """
    user = session.get('user', 'system')
    cards_sold = 0
    not_linked = []
    fehlbestand = []

    with sqlite3.connect(DB_FILE) as conn:
        c = conn.cursor()
        c.execute(
            "UPDATE orders SET status = 'sold', date_completed = ? "
            "WHERE id = ? AND status = 'open'",
            (datetime.now().isoformat(), order_id),
        )
        if c.rowcount != 1:
            conn.rollback()
            c.execute("SELECT status FROM orders WHERE id = ?", (order_id,))
            if not c.fetchone():
                flash("Bestellung nicht gefunden", "error")
            else:
                flash("Bestellung ist bereits als verkauft markiert – kein erneuter Abzug.", "warning")
            return redirect(url_for("list_orders"))

        # Herausgenommene Positionen werden nicht abgezogen -- verkauft wurden
        # sie nicht, und der Bestand wurde beim Herausnehmen entschieden.
        for z in positionen_modul.positionen(conn, order_id, nur_gelieferte=True):
            menge = z["quantity"] or 0
            abgezogen = 0
            if not z["card_id"]:
                not_linked.append(f"{z['card_name']} ({menge}x)")
            else:
                abgezogen = buche_aus(c, z["card_id"], menge, user)
                cards_sold += abgezogen
                if abgezogen < menge:
                    fehlbestand.append(
                        f"{z['card_name']} ({abgezogen} von {menge})")
            c.execute("UPDATE order_items SET abgezogen = ? WHERE id = ?",
                      (abgezogen, z["id"]))
        conn.commit()

    # Der Beileger bleibt danach druckbar — das steht dabei, weil die
    # Bestellung aus dieser Liste verschwindet und der Weg dorthin sonst
    # nicht zu erraten ist.
    nachdruck = " Noch nicht gedruckt? Unter Bestellungen → Verkaufte Bestellungen."
    if not_linked or fehlbestand:
        teile = [f"Als verkauft markiert. {cards_sold} Karte(n) abgezogen."]
        if not_linked:
            teile.append(
                f"Nicht zugeordnet und deshalb NICHT abgezogen: "
                f"{', '.join(not_linked)} – das lässt sich unter System → "
                f"Bestand prüfen nachholen.")
        if fehlbestand:
            teile.append(
                f"Im Bestand stand weniger als bestellt: "
                f"{', '.join(fehlbestand)} – bitte prüfen, ob die Ware "
                f"wirklich vollständig verschickt wurde.")
        flash(" ".join(teile) + nachdruck, "warning")
    else:
        flash(f"Als verkauft markiert und {cards_sold} Karte(n) abgezogen."
              f"{nachdruck}", "success")

    return redirect(url_for("list_orders"))


@app.route("/orders/<int:order_id>/delete", methods=["POST"])
@login_required
def delete_order(order_id: int):
    """Delete an order and its items from the database.

    Löschen ist für stornierte, doppelte oder versehentlich eingelesene
    Bestellungen gedacht: **der Bestand bleibt unverändert**. Wer eine
    verschickte Bestellung löscht statt sie abzuschließen, behält ihre Karten
    für immer im Bestand — deshalb sagt die Meldung das ausdrücklich, und das
    Löschen hinterlässt eine Zeile im Änderungsprotokoll.

    Nur offene Bestellungen: eine verkaufte hat den Bestand schon verändert
    und wird von der Buchhaltung gelesen. Sie verschwände dort spurlos.
    """
    with sqlite3.connect(DB_FILE) as conn:
        # Enable foreign key constraints to ensure CASCADE works
        conn.execute("PRAGMA foreign_keys = ON")
        c = conn.cursor()
        zeile = c.execute(
            "SELECT status, order_number, buyer_name FROM orders WHERE id = ?",
            (order_id,)).fetchone()
        if not zeile:
            flash("Bestellung nicht gefunden", "error")
            return redirect(url_for("list_orders"))
        if zeile[0] != "open":
            flash("Eine verkaufte Bestellung lässt sich nicht löschen – sie hat "
                  "den Bestand verändert und gehört zur Buchhaltung.", "error")
            return redirect(url_for("list_orders"))
        positionen, stueck = c.execute(
            "SELECT COUNT(*), COALESCE(SUM(quantity), 0) FROM order_items "
            "WHERE order_id = ?", (order_id,)).fetchone()
        log_audit(None, session.get("user", "system"), "bestellung-geloescht",
                  "order", f"{zeile[1] or order_id} ({zeile[2]})",
                  f"{positionen} Position(en), {stueck} Stück – Bestand unverändert",
                  c)
        # Delete the order (CASCADE will handle order_items)
        c.execute("DELETE FROM orders WHERE id = ?", (order_id,))
        conn.commit()

        rechnungen = rechnung_modul.zu_bestellung(conn, order_id)

    flash("Bestellung gelöscht. Der Bestand wurde dabei nicht verändert.")
    if rechnungen:
        flash(f"Die Rechnung {rechnungen[0]['nummer']} dazu bleibt unter "
              f"Bestellungen → Rechnungen gespeichert.", "warning")
    return redirect(url_for("list_orders"))


@app.route("/orders/sync", methods=["POST"])
@login_required
def sync_orders():
    """Manually trigger order synchronization."""
    service = get_order_service()
    success, message, count = service.sync_orders()
    
    if success:
        flash(message)
    else:
        flash(message, "error")
    
    return redirect(url_for("list_orders"))


@app.route("/orders/toggle_polling", methods=["POST"])
@login_required
def toggle_order_polling():
    """Enable or disable automatic order polling."""
    service = get_order_service()
    
    action = request.form.get("action")
    if action == "enable":
        service.enable()
        flash("Order polling enabled")
    elif action == "disable":
        service.disable()
        flash("Order polling disabled")
    
    return redirect(url_for("list_orders"))


def _starte_hintergrunddienste() -> None:
    """Bestelleingang, Cardmarket-Katalog und Kartendaten im Hintergrund."""
    # Start the order ingestion service
    order_service = get_order_service()
    order_service.start()

    # Den Cardmarket-Produktkatalog im Hintergrund aktuell halten: einmal am
    # Tag nachfragen, geladen wird nur bei einer neuen Fassung.
    cardmarket_katalog.KatalogWaechter(cardmarket_katalog.DB_PATH).start()

    # Die Scryfall-Kartendaten nachts aktualisieren, damit neue Sets erkannt
    # werden, ohne dass jemand daran denken muss.
    KartendatenWaechter().start()


def _im_serverprozess(debug: bool) -> bool:
    """Läuft dieser Prozess die Anwendung — oder nur den Neulade-Wächter?

    Mit ``debug=True`` startet Flask zwei Prozesse: einen, der auf
    Codeänderungen achtet, und den eigentlichen Server. Der Startblock lief in
    beiden. Bestelleingang, Katalog- und Kartendaten-Wächter liefen dadurch
    doppelt, und zwei Aktualisierungen der Kartendaten schrieben in dieselbe
    Datei. Hintergrunddienste gehören nur in den Serverprozess.
    """
    return not debug or os.environ.get("WERKZEUG_RUN_MAIN") == "true"


if __name__ == "__main__":
    # Kein Debug-Modus im Betrieb: er startet zwei Prozesse (siehe oben) und
    # öffnet im ganzen Netz eine Debug-Konsole. Zum Entwickeln: FLASK_DEBUG=1.
    debug = os.environ.get("FLASK_DEBUG", "") == "1"
    host = os.environ.get("FLASK_RUN_HOST", "0.0.0.0")
    port = int(os.environ.get("FLASK_RUN_PORT", 5000))
    init_db()

    if _im_serverprozess(debug):
        _starte_hintergrunddienste()
    app.run(host=host, port=port, debug=debug, threaded=True)
