# Using the Web Interface

This project includes a small Flask-based web application that provides a convenient way to view and modify the card database.

## Starting the server

Run the following command from the project directory:

```bash
python web.py
```

On first launch the SQLite database will be created automatically if it does not exist. Visit `http://localhost:5000` in your browser.
The first start also asks you to create a user account. After registration use
the `/login` page. Sessions expire after 15 minutes of inactivity.

To access the interface from another machine set `FLASK_RUN_HOST=0.0.0.0` when starting the server. You can also change the port with `FLASK_RUN_PORT`.

## Navigation

The navigation bar at the top links to the most important pages:

- **Cards** – List all cards with a search field.
- **Add Card** – Open a form to add a single card manually.
- **Bulk Add** – Add many cards at once by entering a list of names or uploading a JSON or CSV file.
- **Upload Queue** – Review and edit cards before adding them to the database.
- **Folders** – Manage folders (sets) and see which cards belong to each folder.
- **Upload DB** – Upload or replace the default-cards.db file for autocomplete functionality.
- **Update** – Pull updates from the git repository.
- **Export** – Download a CSV file containing all cards.

## Working with cards

The **Cards** page shows the current inventory. Use the search field to filter by card name or set code. Each card entry provides buttons to edit or delete the card. The **Add Card** form accepts the following fields:

- *Name* – Name of the card (required).
- *Language* – Language of the card, e.g. `EN` or `DE`.
- *Condition* – Condition such as `Near Mint`.
- *Price* – Price in Euro; use `0` if unknown.
- *Quantity* – Number of copies to add.
- *Storage Code* – Optional storage slot identifier.
- *Cardmarket ID* – Optional link to the Cardmarket entry.
- *Folder* – Assign the card to a folder (set) if one exists.

When typing the name a list of suggestions appears.  Place the Scryfall
``default-cards.json`` in ``TCGInventory/data`` and convert it with
``python -m TCGInventory.build_card_db``.  Suggestions and automatic
card lookups are then served from the local SQLite database without
internet access.  If no local data is found the Scryfall API is used as
fallback.
Selecting a suggested entry automatically fills language and ID fields. If
multiple versions exist a second dropdown lets you choose the exact variant,
including the collector number. Available collector numbers are also listed in a
dropdown next to the input field so you can quickly pick the desired one.

To change an existing card, click **Edit** next to the card and modify the fields in the form.
Das Formular hat ein eigenes Feld **Set-Code**; die Kartensuche füllt es. Früher
wurde beim Speichern der Name des Ordners als Set-Code eingetragen — damit fand
keine Bestellung die Karte mehr. Bei mehreren Ausgaben eines Namens wird die
Ausgabe gewählt, nicht still die erste eingetragen. Ein neuer Lagerplatz muss
existieren (Plätze 1–9 je Seite); der alte wird beim Umzug frei.

**Aus dem Bestand entfernen** (unten im Bearbeiten-Formular) ist für
Berichtigungen, wenn die Ware nicht da ist — kein Verkauf, im Audit-Log als
`delete` vermerkt.
Use the *Foil* checkbox to mark shiny versions. Foil cards are shown with a **★** symbol next to their name in the card and folder overviews.

## Bulk adding cards

Use the **Bulk Add** page to quickly insert many cards. Enter one card name per line or upload a JSON file containing a list of card names (or objects with a `name` field; objects that also give `set_code` and `collector_number` are resolved like a CSV row — see [IMPORT.md](IMPORT.md)). Alternatively you can upload a CSV file with the columns `Card Name`, `Set Code`, `Card Number`, `Quantity` and `Language`. Additional columns are ignored. Cards are enriched from the local card database only. A bare name is taken over when the database knows exactly one printing; otherwise the entry goes to **Needs-Review**, where the printing is chosen from a list (see [IMPORT.md](IMPORT.md), "Nur ein Name"). Files encoded as UTF‑8 or Latin‑1 are accepted and Excel's optional `sep=;` line is ignored.

After submitting the form the cards appear in the **Upload Queue** where each entry can be reviewed and edited before adding it to the database.

### Einsortieren

Nach **„Alle übernehmen"** öffnet sich die **Einsortier-Liste**: je Karte das
Ziel (Ordner, Seite, Platz – bei Produkten der Standort), ob sie in ein
**neues Fach** kommt oder **zu vorhandenen** Exemplaren („dazu, jetzt 3"), und
ein Kästchen zum Abhaken. Standard ist die Reihenfolge der Datei, also so, wie
der gescannte Stapel liegt; „Nach Ordner & Seite" gruppiert für den Gang durch
den Ordner. „📖" öffnet die Ordnerseite, auf der die neuen Karten mit **NEU**
markiert sind. „Drucken" gibt eine Liste zum Abhaken auf Papier.

Einzeln hinzugefügte Karten (Formular oder „Übernehmen" in der Warteschlange)
nennen ihren Platz in der Meldung und sammeln sich je Tag in der Liste
„Einzeln hinzugefügt". Alle Listen: **Hinzufügen → 📦 Einsortieren** (die Zahl
im Menü sind die noch offenen Karten). Logik: `einsortieren.py`.
A small checkbox lets you mark whether a card is foil before uploading.
Dieselbe Datei ein zweites Mal einzulesen geht nur mit ausdrücklichem Häkchen,
und die Warteschlange zeigt, was schon im Bestand liegt („Nur neue übernehmen")
— siehe [IMPORT.md](IMPORT.md), „Nichts doppelt einlesen".

## Managing folders

Folders correspond to sets or binders. The **Folders** page lists all folders and the cards stored inside each one. When clicking **Add Folder** you can enter a name and the number of pages of the binder. Each page provides nine storage slots. Cards can then be assigned to a folder and stored on a specific page and slot when adding or editing them. Existing folders can be edited using the **Edit** link next to each entry to change the name or page count. Increasing the number of pages automatically adds more storage slots. **Karten ohne Platz.** War ein Ordner beim Import zu klein, kommen die
überzähligen Karten ohne Platz in den Bestand. Werden danach beim Ordner
**Seiten hinzugefügt**, bekommen diese Karten die neuen Plätze sofort (in der
Reihenfolge, in der sie gescannt wurden), und die Einsortier-Liste zeigt, wohin.
Sind die Seiten schon da, vergibt **„Plätze vergeben“** (Ordnerliste, Ordner-
Ansicht, Einsortier-Liste) die freien Fächer. Besser noch vorher: die
Warteschlange bietet „N Seiten hinzufügen“ an, wenn der Platz nicht reicht.

Folders can be removed from within the edit view using the **Ordner löschen** button; the confirmation names how many cards leave the inventory with it.
The folder ID can also be changed in the edit view if needed. Newly created folders automatically receive the lowest free ID so the numbering stays compact.

The overview also offers a small form to filter the listed cards by name, number or storage code and to sort them by name, number or storage.

### Ordner-Ansicht und Inventur

**📖 Ansehen** (in der Ordnerliste) zeigt eine Ordnerseite so, wie sie in der
Hand liegt: neun Fächer, Platz 1 oben links bis Platz 9 unten rechts, mit den
Kartenbildern auf ihrem Platz. Rechts stehen alle Seiten als Mini-Karte (welche
Fächer belegt sind) und eine Suche („wo steckt Spock?" → Seite und Platz).
Blättern mit den Knöpfen oder den Pfeiltasten ← →.

Jeder Lagerplatz (`O01-S03-P4`) in Bestellungen, Kartenliste und Ordnerliste
ist ein Verweis: ein Klick öffnet die Seite, und das Fach leuchtet auf.

**📋 Inventur-Modus**: je Karte

- **✓** – ist da, Menge stimmt;
- **+ / −** – Menge berichtigen (nie unter 1);
- **fehlt** – nicht da; die Karte wird aus dem Bestand entfernt (mit Rückfrage);
- leeres Fach mit Karte darin: **＋ Karte hier** öffnet das Formular mit Ordner,
  Seite und Platz und führt danach zurück;
- **Seite stimmt** – alles auf der Seite wie angezeigt, weiter zur nächsten.

Gespeichert wird ohne Neuladen; jede Änderung steht im Audit-Log
(`inventur`, `inventur-fehlt`, `inventur-seite`). Der Fortschritt zählt, was
seit „Neue Inventur beginnen" geprüft wurde. Logik: `ordneransicht.py`.

## Database upload

The **Upload DB** page allows you to upload a pre-built `default-cards.db` file to enable autocomplete functionality without having to build the database from the Scryfall JSON file. This is especially useful when running on a Raspberry Pi or other systems where building the database might be time-consuming.

To upload a database file:

1. Click **Upload DB** in the navigation menu.
2. Select the `default-cards.db` file from your computer.
3. Check the confirmation checkbox.
4. Click **Upload Database**.

The uploaded file will be validated to ensure it's a valid SQLite database with the required `cards` table. The maximum file size is 500 MB. If a database file already exists, it will be replaced by the new file.

## Offene Bestellungen (Open Orders)

The **Offene Bestellungen** (Open Orders) page displays orders imported from Cardmarket "Bitte versenden" emails via Gmail integration. This feature requires Gmail OAuth credentials to be configured (see [GMAIL_SETUP.md](GMAIL_SETUP.md)).

### Order Display

Each order shows:
- **Buyer name** – Extracted from the email subject or body (e.g., "KohlkopfKlaus")
- **Order date** – The email's send date (not the import time)
- **Card items** – List of cards with quantity, image (when available), and storage location
- **Images** – Card images are fetched from your inventory or the default-cards.db database
- **Storage codes** – Shows where each card is stored in your binders (e.g., "O01-S01-P1")

### Order Actions

- **Jetzt synchronisieren** – Manually check Gmail for new orders
- **Versendet / Verkauft** – Bestellung abschließen und die zugeordneten Karten
  abziehen. Was nicht zugeordnet ist, steht vorher da und braucht ein Häkchen
  (siehe [ORDERS.md](ORDERS.md), Abschnitt 10).
- **Delete (×)** – Für stornierte oder doppelte Bestellungen. Der Bestand
  bleibt dabei unverändert; nur offene Bestellungen lassen sich löschen.
- **Ältere anzeigen** – offene Bestellungen, die älter als 30 Tage sind.

## Bestand prüfen

**System → Bestand prüfen** zeigt, wo Bestand im System und im Regal
auseinanderlaufen können: verkaufte, aber nicht abgezogene Positionen, Karten
mit verlorenem Set-Code, doppelte Einträge, Karten auf Plätzen, die es nicht
gibt, und ältere offene Bestellungen. Bereinigt wird nur per Klick. Ablauf und
Hintergrund: [INVENTUR.md](INVENTUR.md).

### Automatic Polling

The application can automatically poll Gmail for new orders during operating hours (11:00-22:00):
- **Automatische Abfrage aktivieren** – Enable automatic polling (checks every 10 minutes)
- **Automatische Abfrage deaktivieren** – Disable automatic polling

When polling is active, a green indicator (🟢) is shown. When disabled, a red indicator (🔴) appears.

### Card Matching

When importing orders, the system attempts to match card names to your inventory:
1. First checks your inventory for exact or partial matches
2. If found, displays the card's image and storage location
3. If not in inventory, tries to fetch the image from default-cards.db
4. Card names are automatically cleaned (removes prices, set info, and condition markers)

This ensures card images are displayed even for cards not yet in your inventory, as long as they exist in the default-cards.db database.

