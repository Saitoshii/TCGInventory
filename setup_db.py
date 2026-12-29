import re
import sqlite3

from . import DB_FILE
from .auth import init_user_db


def initialize_database() -> None:
    """Create the SQLite database and all required tables."""
    with sqlite3.connect(DB_FILE) as conn:
        cursor = conn.cursor()
        init_user_db()

        # Tabelle 1: Karten
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS cards (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                set_code TEXT NOT NULL,
                language TEXT,
                condition TEXT,
                price REAL,
                quantity INTEGER DEFAULT 1,
                storage_code TEXT,
                cardmarket_id TEXT,
                folder_id INTEGER,
                status TEXT DEFAULT 'verfügbar',
                date_added TEXT,
                collector_number TEXT,
                scryfall_id TEXT,
                image_url TEXT,
                foil INTEGER DEFAULT 0,
                rarity TEXT,
                date_bought TEXT,
                market_price REAL
            )
            """
        )

        # create folders table and column if missing
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS folders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT UNIQUE,
                pages INTEGER DEFAULT 0
            )
            """
        )

        cursor.execute("PRAGMA table_info(folders)")
        folder_columns = [row[1] for row in cursor.fetchall()]
        if "pages" not in folder_columns:
            cursor.execute("ALTER TABLE folders ADD COLUMN pages INTEGER DEFAULT 0")
        # Beginn der laufenden Inventur dieses Ordners. Was davor gezählt
        # wurde, gilt für den Fortschritt als noch nicht gezählt.
        if "inventur_seit" not in folder_columns:
            cursor.execute("ALTER TABLE folders ADD COLUMN inventur_seit TEXT")
        # Welche Seite zuletzt wann geprüft wurde (Ordner-Ansicht, Inventur).
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS inventur_seiten (
                ordner_id INTEGER NOT NULL,
                seite INTEGER NOT NULL,
                geprueft_am TEXT NOT NULL,
                benutzer TEXT,
                PRIMARY KEY (ordner_id, seite)
            )
            """
        )

        cursor.execute("PRAGMA table_info(cards)")
        columns = [row[1] for row in cursor.fetchall()]
        if "folder_id" not in columns:
            cursor.execute("ALTER TABLE cards ADD COLUMN folder_id INTEGER")
        if "collector_number" not in columns:
            cursor.execute("ALTER TABLE cards ADD COLUMN collector_number TEXT")
        if "scryfall_id" not in columns:
            cursor.execute("ALTER TABLE cards ADD COLUMN scryfall_id TEXT")
        if "image_url" not in columns:
            cursor.execute("ALTER TABLE cards ADD COLUMN image_url TEXT")
        if "quantity" not in columns:
            cursor.execute("ALTER TABLE cards ADD COLUMN quantity INTEGER DEFAULT 1")
        if "foil" not in columns:
            cursor.execute("ALTER TABLE cards ADD COLUMN foil INTEGER DEFAULT 0")
        # New fields for improved data model
        # So heisst der Artikel in der Cardmarket-Bestellmail. Displays,
        # Precons und Zubehoer stehen nicht in der Scryfall-Datenbank -- ohne
        # diese Angabe gibt es nichts, woran der Mail-Abgleich sie erkennen
        # koennte. Bei Einzelkarten bleibt das Feld leer: dort traegt der
        # Identitaetspfad (set_code + collector_number + language + foil).
        if "cardmarket_name" not in columns:
            cursor.execute("ALTER TABLE cards ADD COLUMN cardmarket_name TEXT")
        if "item_type" not in columns:
            cursor.execute("ALTER TABLE cards ADD COLUMN item_type TEXT DEFAULT 'card'")
        if "reserved_until" not in columns:
            cursor.execute("ALTER TABLE cards ADD COLUMN reserved_until TEXT")
        if "location_hint" not in columns:
            cursor.execute("ALTER TABLE cards ADD COLUMN location_hint TEXT")
        # Identity-path columns (safety net for very old databases). These are
        # part of the CREATE TABLE above for fresh installs; the guards below
        # add them non-destructively as nullable columns if an older schema is
        # missing them. See CLAUDE.md for the canonical identity path.
        if "set_code" not in columns:
            cursor.execute("ALTER TABLE cards ADD COLUMN set_code TEXT")
        if "language" not in columns:
            cursor.execute("ALTER TABLE cards ADD COLUMN language TEXT")
        if "cardmarket_id" not in columns:
            cursor.execute("ALTER TABLE cards ADD COLUMN cardmarket_id TEXT")
        if "storage_code" not in columns:
            cursor.execute("ALTER TABLE cards ADD COLUMN storage_code TEXT")
        # Structured fields carried over from the CSV import (kept instead of
        # discarded, see CLAUDE.md principle 2). ``date_bought`` is the purchase
        # date from the export and is distinct from ``date_added`` (import time);
        # ``market_price`` is the market price at export time and is distinct
        # from ``price`` (purchase price).
        if "rarity" not in columns:
            cursor.execute("ALTER TABLE cards ADD COLUMN rarity TEXT")
        if "date_bought" not in columns:
            cursor.execute("ALTER TABLE cards ADD COLUMN date_bought TEXT")
        if "market_price" not in columns:
            cursor.execute("ALTER TABLE cards ADD COLUMN market_price REAL")
        # Inventur: wann diese Karte zuletzt im Ordner gezählt wurde.
        if "gezaehlt_am" not in columns:
            cursor.execute("ALTER TABLE cards ADD COLUMN gezaehlt_am TEXT")

        # Indexes for the identity path and common lookups. CREATE INDEX
        # IF NOT EXISTS keeps this idempotent and non-destructive. All columns
        # referenced here are guaranteed to exist by the migration above.
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_cards_cardmarket_id ON cards(cardmarket_id)"
        )
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_cards_scryfall_id ON cards(scryfall_id)"
        )
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_cards_identity "
            "ON cards(set_code, collector_number, language, foil)"
        )
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_cards_storage_code ON cards(storage_code)"
        )
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_cards_name ON cards(name)"
        )

        # Tabelle 2: Lagerplätze
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS storage_slots (
                code TEXT PRIMARY KEY,
                is_occupied INTEGER DEFAULT 0
            )
            """
        )

        # Tabelle 3: Verkaufslog
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS sales_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                card_id INTEGER,
                buyer_name TEXT,
                buyer_address TEXT,
                price REAL,
                date_sold TEXT,
                FOREIGN KEY(card_id) REFERENCES cards(id)
            )
            """
        )

        # Tabelle 4: Orders from Cardmarket emails
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                buyer_name TEXT NOT NULL,
                email_message_id TEXT UNIQUE NOT NULL,
                date_received TEXT NOT NULL,
                status TEXT DEFAULT 'open',
                date_completed TEXT
            )
            """
        )

        # Add email_date column to orders if missing (for email date vs. insertion date)
        cursor.execute("PRAGMA table_info(orders)")
        order_columns = [row[1] for row in cursor.fetchall()]
        if "email_date" not in order_columns:
            cursor.execute("ALTER TABLE orders ADD COLUMN email_date TEXT")
        # WP2a: order number, confirmed address (raw + editable) and amounts.
        order_new_cols = {
            "order_number": "TEXT",
            "address": "TEXT",
            "address_raw": "TEXT",
            # WP2b: set to 1 once the user has confirmed/saved the address in the
            # panel; the shipping note is only printed for a confirmed address.
            "address_confirmed": "INTEGER DEFAULT 0",
            # WP2c: manual language override for the shipping note ('de'/'en');
            # NULL means auto-detect from the recipient country.
            "print_language": "TEXT",
            "amount_gesamtwert": "REAL",
            "amount_gebuehren": "REAL",
            "amount_auszahlung": "REAL",
            "amount_versand": "REAL",
            "amount_gesamt": "REAL",
            # Wert (in Cent) der beim Übernehmen genutzten Vorrats-Briefmarke,
            # damit sie beim Storno wieder in den Vorrat zurück kann. NULL = keine.
            "porto_briefmarke_cent": "INTEGER",
            # WP3b: Grund, warum die Buchung dieser Bestellung geprüft werden
            # muss (fehlende Versandkosten, unstimmige Summen). NULL = in Ordnung.
            "buchung_pruefen": "TEXT",
            # Woher die Bestellung stammt: 'cardmarket' (aus der Mail) oder
            # 'manuell' (von Hand erfasster Direktverkauf). Vorhandene Zeilen
            # kommen alle aus Cardmarket — daher der Vorgabewert.
            "quelle": "TEXT DEFAULT 'cardmarket'",
            # Verkaufskanal für die Buchhaltung. Bei Cardmarket fallen
            # Plattformgebühren an, bei einem Direktverkauf nicht — deshalb
            # muss die Buchhaltung die beiden auseinanderhalten können.
            "verkaufskanal": "TEXT DEFAULT 'cardmarket'",
            # Betraege von Hand erfasst statt aus der Mail gelesen. Notwendig
            # fuer alte Bestellungen, deren Mail die Zahlen nicht hergibt.
            # Bleibt sichtbar: eine von Hand gesetzte Zahl ist keine Quelle,
            # sondern eine Entscheidung, und die Buchhaltung soll das anzeigen.
            "betraege_manuell": "INTEGER DEFAULT 0",
            "betraege_von": "TEXT",
            "betraege_am": "TEXT",
        }
        for col, coltype in order_new_cols.items():
            if col not in order_columns:
                cursor.execute(f"ALTER TABLE orders ADD COLUMN {col} {coltype}")

        # Tabelle 5: Order items (cards in orders)
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS order_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                order_id INTEGER NOT NULL,
                card_name TEXT NOT NULL,
                quantity INTEGER NOT NULL,
                image_url TEXT,
                storage_code TEXT,
                FOREIGN KEY(order_id) REFERENCES orders(id) ON DELETE CASCADE
            )
            """
        )

        # WP2a: link the resolved inventory card (FK) and record the match state
        # plus the structured position fields extracted from the email.
        cursor.execute("PRAGMA table_info(order_items)")
        item_columns = [row[1] for row in cursor.fetchall()]
        item_new_cols = {
            "card_id": "INTEGER",
            "match_status": "TEXT DEFAULT 'unresolved'",
            "set_name": "TEXT",
            "set_code": "TEXT",
            "language": "TEXT",
            "condition": "TEXT",
            "foil": "INTEGER DEFAULT 0",
            "uncertain": "INTEGER DEFAULT 0",
            "unit_price": "REAL",
            "variant": "TEXT",
            # Position aus der Bestellung genommen, weil die Ware nicht
            # lieferbar war und der Betrag erstattet wurde. Bewusst ein
            # Kennzeichen statt einer Loeschung: die Zeile bleibt als Nachweis,
            # der Beleg laesst sie weg, und die Buchhaltung braucht den Betrag
            # noch fuer die Erstattung.
            "entfernt": "INTEGER DEFAULT 0",
            "entfernt_grund": "TEXT",
            "entfernt_von": "TEXT",
            "entfernt_am": "TEXT",
            # Wie viele Exemplare beim Abschließen wirklich vom Bestand
            # abgezogen wurden. NULL = nicht festgehalten (Bestellung noch
            # offen oder vor Einführung der Spalte abgeschlossen). Weicht die
            # Zahl von der Menge ab, wurde etwas verkauft, das der Bestand
            # nicht hergab — das soll nachvollziehbar bleiben.
            "abgezogen": "INTEGER",
            # 1 = für diese Position ist geklärt, dass am Bestand nichts mehr
            # zu tun ist: nachträglich ausgebucht, oder die Ware wurde nie im
            # Bestand geführt. Solange 0, steht eine verkaufte, aber nicht
            # abgezogene Position unter „Bestand prüfen".
            "bestand_geklaert": "INTEGER DEFAULT 0",
        }
        for col, coltype in item_new_cols.items():
            if col not in item_columns:
                cursor.execute(f"ALTER TABLE order_items ADD COLUMN {col} {coltype}")

        # Eingelesene Importdateien (Fingerabdruck). Dieselbe Datei ein
        # zweites Mal einzulesen, erhöhte früher still die Mengen aller Karten,
        # die schon im Bestand waren. Jetzt fragt der Import vorher nach.
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS importe (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                fingerabdruck TEXT NOT NULL,
                dateiname TEXT,
                eingelesen_am TEXT NOT NULL,
                benutzer TEXT
            )
            """
        )
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_importe_fingerabdruck "
            "ON importe(fingerabdruck)"
        )

        # Einsortier-Listen: wohin übernommene Karten gehören (einsortieren.py).
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS einsortier_listen (
                id TEXT PRIMARY KEY,
                titel TEXT NOT NULL,
                art TEXT DEFAULT 'import',
                angelegt_am TEXT NOT NULL,
                benutzer TEXT
            )
            """
        )
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS einsortieren (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                liste TEXT NOT NULL,
                reihenfolge INTEGER NOT NULL,
                card_id INTEGER,
                name TEXT NOT NULL,
                set_code TEXT,
                collector_number TEXT,
                language TEXT,
                foil INTEGER DEFAULT 0,
                condition TEXT,
                item_type TEXT,
                image_url TEXT,
                storage_code TEXT,
                location_hint TEXT,
                ordner TEXT,
                menge INTEGER NOT NULL,
                bestand_danach INTEGER,
                neu INTEGER NOT NULL DEFAULT 1,
                angelegt_am TEXT NOT NULL,
                erledigt_am TEXT
            )
            """
        )
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_einsortieren_liste ON einsortieren(liste)"
        )

        # KI-Zugang: Schlüssel (nur als Prüfsumme), Zugriffsprotokoll ohne
        # Inhalte, Einstellungen. Ohne Eintrag „aktiv = 1“ bleibt er aus.
        from .ki_kern import lege_tabellen_an as ki_tabellen_anlegen
        ki_tabellen_anlegen(cursor)

        # Rechnungen (rechnung.py): Angaben zum eigenen Betrieb und das
        # unveränderliche Doppel jeder ausgestellten Rechnung.
        from .rechnung import lege_tabellen_an as rechnungstabellen_anlegen
        rechnungstabellen_anlegen(cursor)

        # Tabelle 6: Audit log for tracking changes
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS audit_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                card_id INTEGER,
                user TEXT,
                action TEXT NOT NULL,
                field_name TEXT,
                old_value TEXT,
                new_value TEXT,
                timestamp TEXT NOT NULL,
                FOREIGN KEY(card_id) REFERENCES cards(id)
            )
            """
        )

        # -------------------------------------------------------------------
        # Tabelle 7+8: Belege und Buchungsjournal — ALTBESTAND.
        #
        # Die Buchhaltung ist in eine eigenstaendige Anwendung umgezogen
        # (Repository ZurFestung-Buchhaltung). Das Inventarsystem schreibt
        # in diese Tabellen nicht mehr; sie bleiben ausschliesslich
        # bestehen, damit vorhandene Daten lesbar bleiben — geloescht wird
        # hier nichts, es sind steuerrelevante Aufzeichnungen. Dasselbe gilt
        # fuer markenart, markenkauf, markenverbrauch und auszahlung weiter
        # unten.
        #
        # Die Uebernahme in das neue System erledigt dort
        # scripts/uebernahme.py; siehe docs/UMSTELLUNG.md im neuen
        # Repository. Bei einer Neuinstallation bleiben die Tabellen leer.
        #
        # Das Journal war APPEND-ONLY: Korrekturen erfolgten ausschliesslich
        # per Stornobuchung, erzwungen per Trigger. Die Trigger bleiben
        # bestehen und schuetzen den Altbestand weiter.
        # -------------------------------------------------------------------
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS belege (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                original_name TEXT NOT NULL,
                gespeichert_als TEXT NOT NULL,
                mime TEXT,
                groesse INTEGER,
                sha256 TEXT NOT NULL,
                hochgeladen_am TEXT NOT NULL
            )
            """
        )
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS journal (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                lfd_nr INTEGER NOT NULL UNIQUE,
                erfasst_am TEXT NOT NULL,
                buchungsdatum TEXT NOT NULL,
                art TEXT NOT NULL CHECK (art IN ('einnahme', 'ausgabe', 'storno')),
                kategorie TEXT NOT NULL,
                betrag_cent INTEGER NOT NULL,
                beschreibung TEXT,
                bestellung_id INTEGER,
                beleg_id INTEGER,
                storniert_buchung_id INTEGER,
                storniert_durch INTEGER,
                zahlungseingang_am TEXT,
                FOREIGN KEY(bestellung_id) REFERENCES orders(id),
                FOREIGN KEY(beleg_id) REFERENCES belege(id),
                FOREIGN KEY(storniert_buchung_id) REFERENCES journal(id)
            )
            """
        )
        # Eine Bestellung kann je Kategorie nur einmal *aktiv* uebernommen werden.
        # Ausgenommen sind Stornozeilen UND bereits stornierte (aufgehobene)
        # Buchungen — so kann eine falsch uebernommene Bestellung per Storno
        # korrigiert und danach erneut uebernommen werden. Der DROP haengt nur
        # den Index um (keine Daten betroffen) und ersetzt eine evtl. aeltere,
        # engere Definition dieses Index.
        # Der Index sichert ab, dass eine Bestellung nur EINMAL uebernommen wird.
        # Er gilt deshalb nur fuer die drei Uebernahme-Kategorien; ein
        # Briefmarkenkauf darf einer Bestellung zusaetzlich zugeordnet sein
        # (und notfalls auch mehrfach, etwa bei Nachfrankierung).
        cursor.execute("DROP INDEX IF EXISTS idx_journal_bestellung_kategorie")
        cursor.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_journal_bestellung_kategorie "
            "ON journal(bestellung_id, kategorie) "
            "WHERE bestellung_id IS NOT NULL AND art <> 'storno' "
            "AND storniert_durch IS NULL "
            "AND kategorie IN ('Warenverkauf', 'Vereinnahmte Versandkosten', "
            "'Cardmarket-Gebühren')"
        )
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_journal_datum ON journal(buchungsdatum)")
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_journal_zahlung ON journal(zahlungseingang_am)"
        )
        # Verknuepfung zur erfassten Auszahlung (Zuflussprinzip); wird wie
        # zahlungseingang_am einmalig nachgetragen.
        cursor.execute("PRAGMA table_info(journal)")
        journal_columns = [row[1] for row in cursor.fetchall()]
        if "auszahlung_id" not in journal_columns:
            cursor.execute("ALTER TABLE journal ADD COLUMN auszahlung_id INTEGER")

        # Briefmarken-Vorrat: vorab gekaufte Marken je Wert. Der Kauf wird EINMAL
        # als Ausgabe im Journal gebucht (mit Beleg); beim Versand wird hier nur
        # der Bestand reduziert, damit die Portokosten nicht doppelt anfallen.
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS briefmarken (
                wert_cent INTEGER PRIMARY KEY,
                anzahl INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        # Merkt sich je Kauf-Buchung Wert und Anzahl der eingebuchten Marken,
        # damit ein Storno des Kaufs die Marken wieder aus dem Vorrat nimmt.
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS briefmarken_kauf (
                buchung_id INTEGER PRIMARY KEY,
                wert_cent INTEGER NOT NULL,
                anzahl INTEGER NOT NULL,
                storniert INTEGER NOT NULL DEFAULT 0
            )
            """
        )

        # -------------------------------------------------------------------
        # WP3b (Neufassung): Markenstammdaten, Kauf, Verbrauch und Auszahlungen.
        #
        # Portokosten entstehen buchhalterisch GENAU EINMAL — beim Kauf der
        # Marke (Abflussprinzip). Der Verbrauch beim Versand erzeugt niemals
        # eine Buchung, sondern nur einen Bestandsabgang und einen historisch
        # eingefrorenen Portowert fuer die Versand-Marge (keine EUER-Groesse).
        # -------------------------------------------------------------------
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS markenart (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                bezeichnung TEXT NOT NULL,
                nennwert_cent INTEGER NOT NULL,
                aktiv INTEGER NOT NULL DEFAULT 1,
                -- Inventurkorrektur / uebernommener Altbestand. Der Bestand wird
                -- sonst aus Kaeufen minus Verbraeuchen abgeleitet.
                bestand_korrektur INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_markenart_aktiv ON markenart(aktiv)"
        )
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS markenkauf (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                datum TEXT NOT NULL,
                markenart_id INTEGER NOT NULL,
                stueckzahl INTEGER NOT NULL,
                betrag_cent INTEGER NOT NULL,
                journal_lfd_nr INTEGER,
                beleg_id INTEGER,
                FOREIGN KEY(markenart_id) REFERENCES markenart(id),
                FOREIGN KEY(beleg_id) REFERENCES belege(id)
            )
            """
        )
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS markenverbrauch (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                bestellung_id INTEGER,
                markenart_id INTEGER NOT NULL,
                stueckzahl INTEGER NOT NULL DEFAULT 1,
                -- Portowert zum Zeitpunkt des Verbrauchs, historisch eingefroren.
                portowert_cent INTEGER NOT NULL,
                datum TEXT NOT NULL,
                FOREIGN KEY(bestellung_id) REFERENCES orders(id),
                FOREIGN KEY(markenart_id) REFERENCES markenart(id)
            )
            """
        )
        # Beim Sofortkauf gehoeren Kauf und Verbrauch zusammen. Wird der Kauf
        # storniert, muss auch der Verbrauch verschwinden - sonst saenke der
        # Bestand unter null.
        cursor.execute("PRAGMA table_info(markenverbrauch)")
        verbrauch_spalten = [row[1] for row in cursor.fetchall()]
        if "markenkauf_id" not in verbrauch_spalten:
            cursor.execute("ALTER TABLE markenverbrauch ADD COLUMN markenkauf_id INTEGER")
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_verbrauch_datum ON markenverbrauch(datum)"
        )
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS auszahlung (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                datum TEXT NOT NULL,
                betrag_cent INTEGER NOT NULL,
                notiz TEXT
            )
            """
        )

        # Startwerte fuer die Markenarten (nur beim allerersten Anlegen).
        if cursor.execute("SELECT COUNT(*) FROM markenart").fetchone()[0] == 0:
            cursor.executemany(
                "INSERT INTO markenart (bezeichnung, nennwert_cent) VALUES (?, ?)",
                [("Standardbrief", 95), ("Kompaktbrief", 110), ("Großbrief", 180),
                 ("Maxibrief", 290), ("Standardbrief International", 125)],
            )
            # Altbestand aus der frueheren, wertbasierten Tabelle uebernehmen,
            # damit vorhandene Marken nicht verloren gehen (einmalig, additiv).
            cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='briefmarken'")
            if cursor.fetchone():
                cursor.execute(
                    "UPDATE markenart SET bestand_korrektur = COALESCE("
                    "(SELECT b.anzahl FROM briefmarken b WHERE b.wert_cent = markenart.nennwert_cent), 0)"
                )
                # Werte ohne passende Markenart als eigene Art anlegen.
                cursor.execute(
                    "INSERT INTO markenart (bezeichnung, nennwert_cent, bestand_korrektur) "
                    "SELECT 'Marke ' || (b.wert_cent / 100) || ',' || "
                    "       substr('0' || (b.wert_cent % 100), -2) || ' €', b.wert_cent, b.anzahl "
                    "FROM briefmarken b WHERE b.anzahl > 0 AND NOT EXISTS "
                    "(SELECT 1 FROM markenart m WHERE m.nennwert_cent = b.wert_cent)"
                )

        # Loeschen ist grundsaetzlich verboten.
        cursor.execute(
            """
            CREATE TRIGGER IF NOT EXISTS journal_no_delete
            BEFORE DELETE ON journal
            BEGIN
                SELECT RAISE(ABORT, 'Buchungen duerfen nicht geloescht werden (Storno verwenden)');
            END
            """
        )
        # Aendern ist verboten — einzige Ausnahme: das einmalige Nachtragen von
        # zahlungseingang_am, auszahlung_id bzw. storniert_durch (NULL -> Wert).
        # Alle finanzrelevanten Felder bleiben unveraenderlich.
        # Der DROP haengt nur den Trigger um (keine Daten betroffen) und ersetzt
        # eine evtl. aeltere Fassung ohne auszahlung_id.
        cursor.execute("DROP TRIGGER IF EXISTS journal_no_update")
        cursor.execute(
            """
            CREATE TRIGGER IF NOT EXISTS journal_no_update
            BEFORE UPDATE ON journal
            FOR EACH ROW
            WHEN (
                OLD.lfd_nr <> NEW.lfd_nr
                OR OLD.erfasst_am <> NEW.erfasst_am
                OR OLD.buchungsdatum <> NEW.buchungsdatum
                OR OLD.art <> NEW.art
                OR OLD.kategorie <> NEW.kategorie
                OR OLD.betrag_cent <> NEW.betrag_cent
                OR IFNULL(OLD.beschreibung, '') <> IFNULL(NEW.beschreibung, '')
                OR IFNULL(OLD.bestellung_id, -1) <> IFNULL(NEW.bestellung_id, -1)
                OR IFNULL(OLD.beleg_id, -1) <> IFNULL(NEW.beleg_id, -1)
                OR IFNULL(OLD.storniert_buchung_id, -1) <> IFNULL(NEW.storniert_buchung_id, -1)
                OR (OLD.zahlungseingang_am IS NOT NULL
                    AND IFNULL(NEW.zahlungseingang_am, '') <> OLD.zahlungseingang_am)
                OR (OLD.auszahlung_id IS NOT NULL
                    AND IFNULL(NEW.auszahlung_id, -1) <> OLD.auszahlung_id)
                OR (OLD.storniert_durch IS NOT NULL
                    AND IFNULL(NEW.storniert_durch, -1) <> OLD.storniert_durch)
            )
            BEGIN
                SELECT RAISE(ABORT, 'Buchungen sind unveraenderlich (Storno verwenden)');
            END
            """
        )
        # Belege werden nicht geloescht.
        cursor.execute(
            """
            CREATE TRIGGER IF NOT EXISTS belege_no_delete
            BEFORE DELETE ON belege
            BEGIN
                SELECT RAISE(ABORT, 'Belege duerfen nicht geloescht werden');
            END
            """
        )

        _ergaenze_fehlende_plaetze(cursor)
        _bereinige_plaetze(cursor)


#: Lagerplatz im Ordner-Schema: O<Ordner>-S<Seite>-P<Platz>.
_ORDNERPLATZ = re.compile(r"O(\d+)-S(\d+)-P(\d+)")


def _bereinige_plaetze(cursor) -> tuple:
    """Plätze, die es nicht gibt, entfernen; Belegung aus den Karten ableiten.

    * **Plätze ab P10.** Eine kurzzeitig aktive Fassung legte 18 Plätze je
      Seite an. Im Ordner gibt es nur 9 Fächer je Seite. Die übrigen Plätze
      wurden nach dem Zurücknehmen weiter vergeben — als Text sortiert sogar
      vor P2. Entfernt werden nur **freie** Plätze, auf die keine Karte
      verweist; liegt dort eine Karte, bleibt der Platz, und „Bestand prüfen"
      zeigt sie an.
    * **Belegung.** Beim Umziehen einer Karte blieb der alte Platz „belegt"
      und der neue „frei". Ein Platz ist belegt, wenn eine Karte auf ihn
      verweist — sonst nicht.

    Gibt ``(entfernt, angeglichen)`` zurück.
    """
    mit_karte = {z[0] for z in cursor.execute(
        "SELECT DISTINCT storage_code FROM cards "
        "WHERE COALESCE(storage_code, '') <> ''")}
    weg = []
    for (code,) in cursor.execute("SELECT code FROM storage_slots").fetchall():
        treffer = _ORDNERPLATZ.fullmatch(code or "")
        if treffer and int(treffer.group(3)) > 9 and code not in mit_karte:
            weg.append((code,))
    cursor.executemany("DELETE FROM storage_slots WHERE code = ?", weg)

    vorher = cursor.connection.total_changes
    cursor.execute(
        "UPDATE storage_slots SET is_occupied = 1 WHERE is_occupied = 0 "
        "AND code IN (SELECT storage_code FROM cards "
        "             WHERE COALESCE(storage_code, '') <> '')")
    cursor.execute(
        "UPDATE storage_slots SET is_occupied = 0 WHERE is_occupied = 1 "
        "AND code NOT IN (SELECT storage_code FROM cards "
        "                 WHERE storage_code IS NOT NULL)")
    angeglichen = cursor.connection.total_changes - vorher
    if weg:
        print(f"📁 {len(weg)} Lagerplätze ab P10 entfernt (gibt es im Ordner nicht).")
    if angeglichen:
        print(f"📁 Belegung von {angeglichen} Lagerplätzen an die Karten angeglichen.")
    return len(weg), angeglichen


def _ergaenze_fehlende_plaetze(cursor) -> int:
    """Fehlende Lagerplätze für die eingetragene Seitenzahl jedes Ordners anlegen.

    Reparatur für einen früheren Fehler: Beim Erhöhen der Seitenzahl wurden
    keine neuen Plätze angelegt. Ein Ordner, der von 25 auf 30 Seiten erhöht
    wurde, hatte deshalb 225 statt 270 Plätze. Angelegt wird nur, was fehlt;
    vorhandene Plätze und ihre Belegung bleiben unberührt. Neue Plätze, auf
    die eine Karte bereits verweist, werden als belegt markiert.
    """
    vorher = cursor.execute("SELECT COUNT(*) FROM storage_slots").fetchone()[0]
    ordner = cursor.execute(
        "SELECT id, pages FROM folders WHERE COALESCE(pages, 0) > 0").fetchall()
    for ordner_id, seiten in ordner:
        cursor.executemany(
            "INSERT OR IGNORE INTO storage_slots (code, is_occupied) VALUES (?, 0)",
            [(f"O{int(ordner_id):02d}-S{seite:02d}-P{platz}",)
             for seite in range(1, int(seiten) + 1) for platz in range(1, 10)])
    neu = cursor.execute("SELECT COUNT(*) FROM storage_slots").fetchone()[0] - vorher
    if neu:
        cursor.execute(
            "UPDATE storage_slots SET is_occupied = 1 WHERE is_occupied = 0 "
            "AND code IN (SELECT storage_code FROM cards "
            "WHERE COALESCE(storage_code, '') <> '')")
        print(f"📁 {neu} fehlende Lagerplätze ergänzt.")
    return neu


if __name__ == "__main__":
    initialize_database()
