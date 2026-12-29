"""A4 shipping-note (Beileger) generator — "Zur Festung" design, DE/EN (WP2c).

Produces the branded order insert for a DIN-5008 Form B window envelope with the
project's PDF library (``fpdf2``). Layout, colours and geometry are named
constants below; sender/logo/badge come from :func:`get_shop_config` (central,
env-overridable). Two language variants (DE/EN) are chosen automatically from the
recipient's country and can be overridden. Only presentation lives here — no
order/matching/stock logic.

Unicode text (€, ×, ä/ö/ü/ß, –, unusual card names) is rendered with embedded
DejaVu fonts, since fpdf2 core fonts are limited to latin-1 (no €).
"""

from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path
from typing import List, Optional, Sequence

from fpdf import FPDF
import re

_BASE = Path(__file__).resolve().parent
_FONT_DIR = _BASE / "static" / "fonts"
_DEFAULT_LOGO = _BASE / "static" / "img" / "logo.png"
_DEFAULT_BADGE = _BASE / "static" / "img" / "cardmarket_professional_seller.jpg"

# Cardmarket seal in the footer. The width follows from the image itself —
# a hard-coded aspect ratio would squash the next badge we get handed.
FOOTER_BADGE_HEIGHT_MM = 16
_BADGE_FALLBACK_ASPECT = 1.0

# ---------------------------------------------------------------------------
# Page grid
# ---------------------------------------------------------------------------
PAGE_W_MM = 210
PAGE_H_MM = 297
PAGE_MARGIN_MM = 20          # left/right text margin
CONTENT_W_MM = PAGE_W_MM - 2 * PAGE_MARGIN_MM   # 170

# ---------------------------------------------------------------------------
# Address field — DIN 5008 Form B (window envelope). DO NOT CHANGE these, or the
# address no longer lines up with the envelope window.
# ---------------------------------------------------------------------------
ADDRESS_LEFT_MM = 20
ADDRESS_WIDTH_MM = 85
# ADDRESS_TOP_MM is THE single value to adjust after a test print so the address
# sits centred in the window. Sender line and recipient block derive from it.
ADDRESS_TOP_MM = 45
SENDER_LINE_MM = 45          # small grey return-address line (hairline below)
RECIPIENT_TOP_MM = 52        # recipient address starts here
RECIPIENT_LINE_H_MM = 5.6

# ---------------------------------------------------------------------------
# Letterhead + body vertical rhythm (mm from top)
# ---------------------------------------------------------------------------
LOGO_TOP_MM = 13
LOGO_WIDTH_MM = 46           # logo top-right, address field stays free on the left
# Höchste zulässige Logohöhe auf Seite 1. Die Breite allein genügt nicht: wie
# hoch das Bild wird, entscheidet sonst das Seitenverhältnis der Datei.
LOGO_MAX_H_MM = 48
SUBJECT_TOP_MM = 92
GREETING_TOP_MM = 104
TABLE_TOP_MM = 126
FOOTER_HAIRLINE_FROM_BOTTOM_MM = 41

# --- Mehrseitige Beileger -------------------------------------------------
# Eine große Bestellung passt nicht auf ein Blatt. Ohne Umbruch lief die
# Tabelle einfach weiter: im PDF war alles enthalten, auf dem Papier fehlte
# ab der 13. Karte alles.
ROW_H_MM = 11                 # Höhe einer Positionszeile
TOTALS_H_MM = 22              # Zwischensumme + Versand + Gesamt samt Strich
HINWEIS_W_MM = 86             # Steuerhinweis der Rechnung, links neben den Summen
# Unterkante der Tabelle: 4 mm Luft über der Fußzeile.
TABLE_BOTTOM_MM = PAGE_H_MM - FOOTER_HAIRLINE_FROM_BOTTOM_MM - 4
# --- Kopf der Folgeseiten --------------------------------------------------
# Folgeseiten brauchen kein Adressfeld — die Tabelle beginnt weiter oben.
#
# Das Logo wird hier über die **Höhe** begrenzt, nicht über die Breite. Zuvor
# stand nur eine Breite von 30 mm im Code; das Logo ist aber nahezu
# quadratisch, wurde damit 30 mm hoch und reichte von 13 mm bis 43 mm herunter
# — die Goldlinie (28 mm) lief mitten hindurch, und die Spaltenköpfe (36 mm)
# standen dahinter. Alle Werte darunter halten jetzt Abstand zur Unterkante des
# Logos, unabhängig davon, welches Bild hinterlegt ist.
CONT_LOGO_MAX_W_MM = 26
CONT_LOGO_MAX_H_MM = 18
CONT_LOGO_TOP_MM = LOGO_TOP_MM
CONT_TITLE_TOP_MM = 19        # Titel steht neben dem Logo
CONT_RULE_MM = 35             # Goldlinie: unter Logo (31 mm) und Titel (26 mm)
CONT_TABLE_TOP_MM = 42
PAGE_NUMBER_FROM_BOTTOM_MM = 10

# --- Lange Texte ------------------------------------------------------------
# ``pdf.cell()`` schneidet nichts ab und bricht nichts um: ein Text, der breiter
# ist als seine Spalte, läuft einfach weiter. Ein langer Kartenname stand damit
# quer über „Zustand" und „Preis" und am Ende über den Blattrand hinaus — vor
# allem bei Precons, Displays und Zubehör, deren Namen selten kurz sind.
# Deshalb wird umbrochen, und die Zeile wächst um die zusätzlichen Textzeilen.
# Foil wird ausgeschrieben (die eingebettete Schrift hat kein Sternsymbol).
# Das geschützte Leerzeichen verhindert, dass der Strich am Zeilenende hängen
# bleibt und „Foil" allein in der nächsten Zeile steht.
FOIL_ZUSATZ = "—\u00a0Foil"
NAME_LINE_H_MM = 4.8          # Abstand zwischen umbrochenen Namenszeilen
SET_LINE_H_MM = 3.6           # Abstand zwischen umbrochenen Set-Zeilen
# Obergrenzen, damit ein verunglückter Eintrag nicht das halbe Blatt füllt.
# Gekürzt wird sichtbar mit „…"; echte Namen erreichen die Grenze nicht.
MAX_NAME_ZEILEN = 4
MAX_SET_ZEILEN = 2
# Anschrift: nicht kleiner als 10 pt, damit sie gut lesbar bleibt. Was dann noch
# zu breit ist, wird umbrochen statt aus dem Fenster zu laufen.
ADDRESS_FONT_PT = 11
ADDRESS_MIN_FONT_PT = 10
# Höhe, die der Anschrift im Fenster zur Verfügung steht (bis 90 mm, DIN 5008).
ADDRESS_ZONE_H_MM = 38

# Fold / hole marks at the left sheet edge (DIN 676).
FOLD_MARKS_MM: Sequence[float] = (105.0, 210.0, 148.5)

# ---------------------------------------------------------------------------
# Colours (RGB)
# ---------------------------------------------------------------------------
INK = (28, 28, 26)           # #1C1C1A  body / headings
GOLD = (168, 132, 63)        # #A8843F  subject rule, table head, footer
GREY = (107, 104, 98)        # #6B6862  secondary text
HAIRLINE = (201, 196, 186)   # #C9C4BA  thin separators

# Table column geometry (x from left edge, mm)
_COL_QTY_X = PAGE_MARGIN_MM
_COL_CARD_X = PAGE_MARGIN_MM + 16
_COL_COND_X = 128
# Breite für Kartenname und Set: bis kurz vor die Zustandsspalte.
_CARD_COL_W_MM = _COL_COND_X - _COL_CARD_X - 4   # 88
_PRICE_RIGHT_X = PAGE_W_MM - PAGE_MARGIN_MM   # 190, prices right-aligned here
_TOTALS_LABEL_RIGHT_X = 168

_SERIF = "NoteSerif"
_SANS = "NoteSans"

# ---------------------------------------------------------------------------
# Language: all user-visible strings live here (no strings in the layout code).
# ---------------------------------------------------------------------------
TEXTS = {
    "de": {
        "subject": "Bestellung {number}",
        "greeting": "Hallo {buyer},",
        "greeting_plain": "Hallo,",
        "thanks": "vielen Dank für deine Bestellung – wir freuen uns, dass du bei uns gekauft hast.",
        "note": "Die Karten wurden sorgfältig geprüft und geschützt verpackt. Viel Freude damit!",
        "col_qty": "MENGE", "col_card": "KARTE", "col_cond": "ZUSTAND", "col_price": "PREIS",
        "subtotal": "Zwischensumme", "shipping": "Versand", "total": "Gesamt",
        "review": "Über eine Bewertung auf Cardmarket freuen wir uns sehr.",
        "entfallen_eine": "Eine Position war leider nicht lieferbar und wurde erstattet.",
        "entfallen_mehrere": "{n} Positionen waren leider nicht lieferbar und wurden erstattet.",
        "continued": "Bestellung {number} — Fortsetzung",
        "page": "Seite {n} von {gesamt}",
        "rechnung": {
            "subject": "Rechnung {number}",
            "entwurf": "Rechnung – ENTWURF",
            "continued": "Rechnung {number} — Fortsetzung",
            "datum": "Rechnungsdatum: {datum}",
            "bestellung": "Bestellung: {number} vom {datum}",
            "berichtigung": "Diese Rechnung berichtigt und ersetzt die Rechnung "
                            "{number} vom {datum}.",
            "col_price": "EINZELPREIS",
            "steuerfrei": "Steuerfrei nach § 19 UStG (Kleinunternehmer). "
                          "Es wird keine Umsatzsteuer ausgewiesen.",
            "bezahlt_cardmarket": "Der Betrag wurde bereits über Cardmarket bezahlt.",
            "bezahlt": "Der Betrag wurde bereits bezahlt.",
            "steuernummer": "Steuernummer: {wert}",
            "ust_id": "USt-IdNr.: {wert}",
        },
    },
    "en": {
        "subject": "Order {number}",
        "greeting": "Hello {buyer},",
        "greeting_plain": "Hello,",
        "thanks": "thank you very much for your order – we are glad you shopped with us.",
        "note": "All cards have been carefully checked and securely packaged. Enjoy!",
        "col_qty": "QTY", "col_card": "CARD", "col_cond": "CONDITION", "col_price": "PRICE",
        "subtotal": "Subtotal", "shipping": "Shipping", "total": "Total",
        "review": "We would greatly appreciate a rating on Cardmarket.",
        "entfallen_eine": "One item was unfortunately unavailable and has been refunded.",
        "entfallen_mehrere": "{n} items were unfortunately unavailable and have been refunded.",
        "continued": "Order {number} — continued",
        "page": "Page {n} of {gesamt}",
        "rechnung": {
            "subject": "Invoice {number}",
            "entwurf": "Invoice – DRAFT",
            "continued": "Invoice {number} — continued",
            "datum": "Invoice date: {datum}",
            "bestellung": "Order: {number} of {datum}",
            "berichtigung": "This invoice corrects and replaces invoice "
                            "{number} of {datum}.",
            "col_price": "UNIT PRICE",
            "steuerfrei": "VAT exempt under § 19 UStG (German small business "
                          "scheme, Kleinunternehmer). No VAT is charged.",
            "bezahlt_cardmarket": "The amount has already been paid via Cardmarket.",
            "bezahlt": "The amount has already been paid.",
            "steuernummer": "German tax number: {wert}",
            "ust_id": "VAT ID: {wert}",
        },
    },
}

_MONTHS_EN = ["January", "February", "March", "April", "May", "June", "July",
              "August", "September", "October", "November", "December"]

# Synonyms for the domestic country -> language DE, and the DIN 5008 rule that
# the country line is omitted for domestic recipients.
_GERMANY = {"deutschland", "germany", "de", "deu", "ger", "allemagne",
            "duitsland", "germania", "tyskland", "alemania"}


# ---------------------------------------------------------------------------
# Bildmasse
# ---------------------------------------------------------------------------
def bild_seitenverhaeltnis(pfad) -> float:
    """Breite geteilt durch Höhe, gelesen aus dem Dateikopf.

    Damit richtet sich die Breite des Badges nach dem Bild und nicht nach
    einer Konstante im Code: das quadratische Professional-Seller-Siegel wäre
    mit dem Verhältnis des alten, hochformatigen Siegels gestaucht worden.

    Bewusst ohne Pillow — für zwei Zahlen aus einem Dateikopf lohnt keine
    weitere Abhängigkeit auf dem Pi. Lässt sich das Bild nicht lesen, kommt
    ein quadratisches Verhältnis zurück; das Siegel ist dann höchstens
    unscharf platziert, aber der Beileger entsteht trotzdem.
    """
    try:
        with open(pfad, "rb") as datei:
            kopf = datei.read(2)
            if kopf == b"\x89P":                      # PNG
                datei.seek(16)
                breite = int.from_bytes(datei.read(4), "big")
                hoehe = int.from_bytes(datei.read(4), "big")
                return breite / hoehe if hoehe else _BADGE_FALLBACK_ASPECT
            if kopf == b"\xff\xd8":                   # JPEG
                datei.seek(2)
                while True:
                    marke = datei.read(2)
                    if len(marke) < 2 or marke[0] != 0xFF:
                        break
                    laenge = int.from_bytes(datei.read(2), "big")
                    # SOF0..SOF15 tragen die Masse; SOF4/SOF12 sind keine.
                    if 0xC0 <= marke[1] <= 0xCF and marke[1] not in (0xC4, 0xC8, 0xCC):
                        datei.read(1)                 # Genauigkeit
                        hoehe = int.from_bytes(datei.read(2), "big")
                        breite = int.from_bytes(datei.read(2), "big")
                        return breite / hoehe if hoehe else _BADGE_FALLBACK_ASPECT
                    datei.seek(laenge - 2, 1)
    except (OSError, ValueError, ZeroDivisionError):
        pass
    return _BADGE_FALLBACK_ASPECT


def bildmasse(pfad, max_breite_mm: float, max_hoehe_mm: float):
    """Breite und Höhe eines Bildes, das in ein Feld passen muss.

    ``pdf.image(..., w=30)`` gibt nur die Breite vor — wie hoch das Bild wird,
    entscheidet dann das Seitenverhältnis der Datei. Genau daran ist der Kopf
    der Folgeseiten gescheitert: 30 mm Breite wurden bei einem quadratischen
    Logo zu 30 mm Höhe, und die Linie darunter lief mitten durch das Bild.

    Hier wird das Bild so groß wie möglich gewählt, ohne **eine** der beiden
    Grenzen zu überschreiten. Das Seitenverhältnis bleibt erhalten, und der
    Platzbedarf steht fest, bevor gezeichnet wird.
    """
    verhaeltnis = bild_seitenverhaeltnis(pfad)
    if verhaeltnis <= 0:
        verhaeltnis = _BADGE_FALLBACK_ASPECT
    breite = min(float(max_breite_mm), float(max_hoehe_mm) * verhaeltnis)
    return breite, breite / verhaeltnis


# ---------------------------------------------------------------------------
# Configuration — sender / logo / badge in ONE place (env-overridable).
# ---------------------------------------------------------------------------
def get_shop_config() -> dict:
    """Return the shop's branding/sender config for the note.

    Override any value via environment: ``SHOP_NAME``, ``SHOP_SHORT_NAME``,
    ``SHOP_STREET``, ``SHOP_ZIP_CITY``, ``SHOP_CITY``, ``SHOP_COUNTRY``,
    ``SHOP_LOGO``, ``SHOP_BADGE``.
    """
    name = os.environ.get("SHOP_NAME", "Zur Festung – Cardmarket & Spielewelt")
    street = os.environ.get("SHOP_STREET", "Iltisweg 7")
    zip_city = os.environ.get("SHOP_ZIP_CITY", "24983 Handewitt")
    city = os.environ.get("SHOP_CITY", "Handewitt")
    country = os.environ.get("SHOP_COUNTRY", "Deutschland")
    # Short brand used in the (window-fitting) return address; defaults to the
    # part before the first en-dash in the full name.
    short_name = os.environ.get("SHOP_SHORT_NAME", name.split(" – ")[0].strip())
    logo_path = os.environ.get("SHOP_LOGO", str(_DEFAULT_LOGO))
    badge_path = os.environ.get("SHOP_BADGE", str(_DEFAULT_BADGE))
    return {
        "name": name,
        "short_name": short_name,
        "street": street,
        "zip_city": zip_city,
        "city": city,
        "country": country,
        "logo_path": logo_path,
        "badge_path": badge_path,
        # Short sender line so it fits the envelope window.
        "sender_line": f"{short_name} · {street} · {zip_city}",
        "footer_sender_line": f"{short_name} · {street} · {zip_city} · {country}",
    }


# ---------------------------------------------------------------------------
# Language / country helpers
# ---------------------------------------------------------------------------
def _country_from_lines(recipient_lines: Sequence[str]) -> str:
    """Return the country line if the last address line looks like a country.

    Cardmarket appends the country as the last line. A line containing digits
    (e.g. a postal code) is not treated as a country line.
    """
    if not recipient_lines:
        return ""
    last = str(recipient_lines[-1]).strip()
    if last and not any(ch.isdigit() for ch in last):
        return last
    return ""


def is_germany(country: str) -> bool:
    return (country or "").strip().lower().rstrip(".") in _GERMANY


def detect_language(recipient_lines: Sequence[str]) -> str:
    """Auto-detect the note language from the recipient's country.

    Germany (or no explicit country line) -> ``"de"`` (documented default, since
    domestic is the norm); any other recognized country -> ``"en"``.
    """
    country = _country_from_lines(recipient_lines)
    if not country:
        return "de"
    return "de" if is_germany(country) else "en"


# Valid Cardmarket buyer handle: a single token (no spaces, no sentence).
_HANDLE_RE = re.compile(r"[\wäöüÄÖÜß.\-]{2,30}$")


def _greeting(buyer_name: str, lang: str = "de") -> str:
    """Greeting in ``lang``; a garbage/empty buyer falls back to a plain greeting."""
    t = TEXTS.get(lang, TEXTS["de"])
    handle = (buyer_name or "").strip()
    if handle and " " not in handle and _HANDLE_RE.fullmatch(handle):
        return t["greeting"].format(buyer=handle)
    return t["greeting_plain"]


def _eur(value, lang: str = "de") -> str:
    """Format an amount: DE ``3,90 €`` (comma), EN ``€3.90`` (dot). Null-safe."""
    try:
        v = float(value)
    except (TypeError, ValueError):
        v = 0.0
    neg = v < 0
    v = abs(v)
    whole = int(v)
    frac = int(round((v - whole) * 100))
    if frac == 100:
        whole += 1
        frac = 0
    digits = str(whole)
    groups = []
    while len(digits) > 3:
        groups.insert(0, digits[-3:])
        digits = digits[:-3]
    groups.insert(0, digits)
    if lang == "en":
        body = "€" + ",".join(groups) + "." + f"{frac:02d}"
    else:
        body = ".".join(groups) + "," + f"{frac:02d}" + " €"
    return ("-" + body) if neg else body


def _format_date(date, lang: str = "de") -> str:
    """DE ``11.07.2026`` / EN ``11 July 2026``. A given string is used verbatim."""
    if isinstance(date, str) and date:
        return date
    d = date if hasattr(date, "year") else datetime.now()
    if lang == "en":
        return f"{d.day} {_MONTHS_EN[d.month - 1]} {d.year}"
    return d.strftime("%d.%m.%Y")


def _position_fields(pos):
    """Normalize a position into (quantity, name, set_name, condition, unit_price, foil)."""
    if isinstance(pos, dict):
        return (
            pos.get("quantity", 1),
            pos.get("name") or pos.get("card_name") or "",
            pos.get("set_name") or "",
            pos.get("condition") or "",
            pos.get("unit_price"),
            bool(pos.get("foil")),
        )
    qty = pos[0]
    name = pos[1]
    set_name = pos[2] if len(pos) > 2 else ""
    condition = pos[3] if len(pos) > 3 else ""
    unit_price = pos[4] if len(pos) > 4 else None
    foil = pos[5] if len(pos) > 5 else False
    return qty, name, set_name, condition, unit_price, foil


def umbrechen(pdf: FPDF, text, breite_mm: float,
              max_zeilen: Optional[int] = None) -> List[str]:
    """``text`` in Zeilen zerlegen, die in ``breite_mm`` passen.

    Gemessen wird mit der Schrift, die auf ``pdf`` gerade eingestellt ist —
    der Aufrufer stellt sie vorher ein. Umbrochen wird an Leerzeichen; ein
    einzelnes Wort, das allein schon zu breit ist, wird hart getrennt, statt
    über die Spalte hinauszulaufen.

    Ein geschütztes Leerzeichen (``\u00a0``) hält zusammen, was nicht getrennt
    werden soll — etwa „— Foil" am Ende eines Namens.

    Mit ``max_zeilen`` wird nach so vielen Zeilen abgeschnitten und die letzte
    mit „…" beendet — sichtbar gekürzt, nie still.
    """
    def passt(stueck: str) -> bool:
        return pdf.get_string_width(stueck) <= breite_mm

    zeilen: List[str] = []
    aktuell = ""
    # Bewusst nicht ``str.split()``: das trennte auch am geschützten Leerzeichen.
    for wort in filter(None, re.split(r"[ \t\r\n]+", str(text or ""))):
        kandidat = f"{aktuell} {wort}" if aktuell else wort
        if passt(kandidat):
            aktuell = kandidat
            continue
        if aktuell:
            zeilen.append(aktuell)
        while wort and not passt(wort):
            schnitt = len(wort) - 1
            while schnitt > 1 and not passt(wort[:schnitt]):
                schnitt -= 1
            zeilen.append(wort[:schnitt])
            wort = wort[schnitt:]
        aktuell = wort
    if aktuell:
        zeilen.append(aktuell)

    if max_zeilen and len(zeilen) > max_zeilen:
        letzte = zeilen[max_zeilen - 1]
        while letzte and not passt(letzte + "…"):
            letzte = letzte[:-1]
        zeilen = zeilen[:max_zeilen - 1] + [letzte.rstrip() + "…"]
    return zeilen


def positionslayout(pdf: FPDF, positions: Sequence) -> List[dict]:
    """Je Position die umbrochenen Textzeilen und die Höhe der Tabellenzeile.

    Steht **vor** dem Zeichnen fest: die Seitenzahl („Seite 1 von 3") hängt
    davon ab, wie hoch die Zeilen werden, und wird beim Anlegen der ersten
    Seite schon gebraucht.
    """
    layout = []
    for pos in positions:
        qty, name, set_name, condition, unit_price, foil = _position_fields(pos)
        display_name = f"{name} {FOIL_ZUSATZ}" if foil else name
        pdf.set_font(_SERIF, "", 11)
        name_zeilen = umbrechen(pdf, display_name, _CARD_COL_W_MM,
                                MAX_NAME_ZEILEN) or [""]
        pdf.set_font(_SERIF, "I", 8.5)
        set_zeilen = umbrechen(pdf, set_name, _CARD_COL_W_MM, MAX_SET_ZEILEN)
        hoehe = (ROW_H_MM
                 + (len(name_zeilen) - 1) * NAME_LINE_H_MM
                 + max(len(set_zeilen) - 1, 0) * SET_LINE_H_MM)
        layout.append({
            "qty": qty, "condition": condition, "unit_price": unit_price,
            "name_zeilen": name_zeilen, "set_zeilen": set_zeilen,
            "hoehe": hoehe,
        })
    return layout


def adresse_einpassen(pdf: FPDF, zeilen: Sequence[str]):
    """Anschrift so setzen, dass sie im Fenster des Kuverts bleibt.

    Gibt ``(schriftgroesse_pt, zeilenabstand_mm, zeilen)`` zurück.

    Eine Zeile, die nur knapp zu breit ist, wird über eine etwas kleinere
    Schrift eingepasst (nie unter ``ADDRESS_MIN_FONT_PT``). Reicht das nicht,
    wird sie umbrochen. Werden es dadurch mehr Zeilen, als ins Fenster passen,
    rücken sie enger zusammen — lieber dicht als unterhalb des Fensters.
    """
    zeilen = [str(z) for z in zeilen]
    groesse = float(ADDRESS_FONT_PT)
    pdf.set_font(_SANS, "", groesse)
    breiteste = max((pdf.get_string_width(z) for z in zeilen), default=0.0)
    if breiteste > ADDRESS_WIDTH_MM:
        passend = int(groesse * ADDRESS_WIDTH_MM / breiteste * 10) / 10
        groesse = max(float(ADDRESS_MIN_FONT_PT), passend)
        pdf.set_font(_SANS, "", groesse)

    ausgabe: List[str] = []
    for zeile in zeilen:
        ausgabe.extend(umbrechen(pdf, zeile, ADDRESS_WIDTH_MM))

    abstand = RECIPIENT_LINE_H_MM * groesse / ADDRESS_FONT_PT
    if ausgabe and len(ausgabe) * abstand > ADDRESS_ZONE_H_MM:
        abstand = ADDRESS_ZONE_H_MM / len(ausgabe)
    return groesse, abstand, ausgabe


def seitenanzahl(zeilen) -> int:
    """Wie viele Blätter der Beileger braucht.

    ``zeilen`` ist entweder die **Anzahl** der Positionen (alle in der
    üblichen Höhe ``ROW_H_MM``) oder die Liste der tatsächlichen Zeilenhöhen —
    seit lange Namen umbrochen werden, sind nicht mehr alle Zeilen gleich hoch.

    Wird **vor** dem Zeichnen gebraucht, damit „Seite 1 von 3" schon beim
    Anlegen der Seite stehen kann. Nachträglich auf eine frühere Seite zu
    schreiben ist bei eingebetteten Schriften unzuverlässig — dabei kam auf
    Seite 2 Zeichensalat heraus.

    Die Rechnung bildet die Schleife im Zeichencode nach; ein Test hält beide
    zusammen, damit sie nicht auseinanderlaufen.
    """
    if isinstance(zeilen, int):
        hoehen = [ROW_H_MM] * max(zeilen, 0)
    else:
        hoehen = [float(h) for h in zeilen]
    seiten = 1
    y = TABLE_TOP_MM + 8                    # Tabellenkopf belegt 8 mm
    for hoehe in hoehen:
        if y + hoehe > TABLE_BOTTOM_MM:
            seiten += 1
            y = CONT_TABLE_TOP_MM + 8
        y += hoehe
    if y + TOTALS_H_MM > TABLE_BOTTOM_MM:   # die Summen bleiben zusammen
        seiten += 1
    return seiten


def _register_fonts(pdf: FPDF) -> None:
    pdf.add_font(_SERIF, "", str(_FONT_DIR / "DejaVuSerif.ttf"))
    pdf.add_font(_SERIF, "B", str(_FONT_DIR / "DejaVuSerif-Bold.ttf"))
    pdf.add_font(_SERIF, "I", str(_FONT_DIR / "DejaVuSerif-Italic.ttf"))
    pdf.add_font(_SANS, "", str(_FONT_DIR / "DejaVuSans.ttf"))
    pdf.add_font(_SANS, "B", str(_FONT_DIR / "DejaVuSans-Bold.ttf"))


def render_shipping_note(
    recipient_lines: Sequence[str],
    order_number: str,
    positions: Sequence,
    buyer_name: str = "",
    totals: Optional[dict] = None,
    date=None,
    lang: Optional[str] = None,
    config: Optional[dict] = None,
    logo_path: Optional[str] = None,
    badge_path: Optional[str] = None,
    compress: bool = True,
    entfallene_positionen: int = 0,
    rechnung: Optional[dict] = None,
) -> bytes:
    """Render the branded A4 shipping note and return the PDF as bytes.

    Args:
        recipient_lines: confirmed recipient address, one entry per line
            (the last line may be the country).
        order_number: Cardmarket order number.
        positions: order items (dict with quantity/name/set_name/condition/
            unit_price/foil, or a matching sequence).
        buyer_name: Cardmarket buyer handle for the greeting.
        totals: {"subtotal", "shipping", "total"}; missing values are derived
            from the item prices.
        date: a date/datetime (formatted per language) or a preformatted string;
            defaults to today.
        lang: force ``"de"`` / ``"en"``; otherwise auto-detected from the country.
        config/logo_path/badge_path: branding overrides.
        compress: set ``False`` in tests so text is greppable in the raw PDF.
        entfallene_positionen: Anzahl der Positionen, die nicht lieferbar waren
            und erstattet wurden. Sie stehen nicht in ``positions`` — der Satz
            erklärt dem Käufer, warum die Summe niedriger ist als bestellt.
        rechnung: macht aus dem Anschreiben eine Rechnung (siehe
            ``rechnung.py``). Gleiches Blatt, gleiche Tabelle; Betreff, Kopf und
            Fuß tragen dann die Rechnungsangaben. Schlüssel: ``nummer`` (leer =
            Entwurf), ``bestelldatum``, ``name``, ``steuernummer``, ``ust_id``,
            ``cardmarket`` und bei einer Berichtigung ``ersetzt`` als
            ``(nummer, datum)``. Das Rechnungsdatum ist ``date`` — und muss
            angegeben sein, damit ein Nachdruck kein neues Datum bekommt.
    """
    if rechnung is not None and date is None:
        raise ValueError("Eine Rechnung braucht ein festes Rechnungsdatum.")
    cfg = config or get_shop_config()
    logo = logo_path or cfg.get("logo_path")
    totals = dict(totals or {})

    # --- Language + recipient country line (DIN 5008) ---
    country = _country_from_lines(recipient_lines)
    domestic = bool(country) and is_germany(country)
    lang = (lang or detect_language(recipient_lines))
    lang = lang if lang in TEXTS else "de"
    t = TEXTS[lang]
    rt = t["rechnung"]
    if rechnung is not None:
        re_nummer = rechnung.get("nummer") or ""
        betreff = (rt["subject"].format(number=re_nummer) if re_nummer
                   else rt["entwurf"])
        folgetitel = rt["continued"].format(number=re_nummer or "ENTWURF")
        preis_kopf = rt["col_price"]
    else:
        betreff = t["subject"].format(number=order_number)
        folgetitel = t["continued"].format(number=order_number)
        preis_kopf = t["col_price"]

    if country:
        body_lines = list(recipient_lines[:-1])
        if not domestic:                      # foreign: country in UPPERCASE
            body_lines.append(country.upper())
        # domestic: drop the country line entirely
    else:
        body_lines = list(recipient_lines)

    date_str = _format_date(date, lang)

    pdf = FPDF(orientation="P", unit="mm", format="A4")
    pdf.set_auto_page_break(auto=False)
    pdf.set_compression(compress)
    pdf.set_margins(PAGE_MARGIN_MM, LOGO_TOP_MM, PAGE_MARGIN_MM)
    _register_fonts(pdf)
    pdf.add_page()

    # Erst messen, dann zeichnen: die Zeilenhöhen bestimmen die Seitenzahl.
    layout = positionslayout(pdf, positions)
    gesamt_seiten = seitenanzahl([zeile["hoehe"] for zeile in layout])

    def text(x, y, s, family=_SERIF, style="", size=11, color=INK, w=0, align="L"):
        pdf.set_xy(x, y)
        pdf.set_font(family, style, size)
        pdf.set_text_color(*color)
        pdf.cell(w or (PAGE_W_MM - PAGE_MARGIN_MM - x), size * 0.42 + 2, s, align=align)

    # --- Logo top-right (transparent PNG -> no visible box) ---
    if logo and Path(logo).exists():
        try:
            logo_b, _ = bildmasse(logo, LOGO_WIDTH_MM, LOGO_MAX_H_MM)
            pdf.image(logo, x=PAGE_W_MM - PAGE_MARGIN_MM - logo_b,
                      y=LOGO_TOP_MM, w=logo_b)
        except Exception:
            pass

    # --- Return-address line (small, grey) + hairline ---
    text(ADDRESS_LEFT_MM, SENDER_LINE_MM, cfg["sender_line"], _SANS, "", 6.8, GREY,
         w=ADDRESS_WIDTH_MM + 20)
    pdf.set_draw_color(*HAIRLINE)
    pdf.set_line_width(0.2)
    pdf.line(ADDRESS_LEFT_MM, SENDER_LINE_MM + 3.4, ADDRESS_LEFT_MM + ADDRESS_WIDTH_MM,
             SENDER_LINE_MM + 3.4)

    # --- Recipient address in the window ---
    # Lange Zeilen liefen sonst rechts aus dem Fenster und ins Logo.
    adr_groesse, adr_abstand, adr_zeilen = adresse_einpassen(pdf, body_lines)
    y = RECIPIENT_TOP_MM
    for line in adr_zeilen:
        text(ADDRESS_LEFT_MM, y, line, _SANS, "", adr_groesse, INK,
             w=ADDRESS_WIDTH_MM)
        y += adr_abstand

    # --- Subject + city/date + gold rule ---
    text(PAGE_MARGIN_MM, SUBJECT_TOP_MM, betreff,
         _SERIF, "B", 14, INK, w=120)
    text(PAGE_MARGIN_MM, SUBJECT_TOP_MM + 1.5, f"{cfg['city']}, {date_str}",
         _SANS, "", 9.5, GREY, w=CONTENT_W_MM, align="R")
    pdf.set_draw_color(*GOLD)
    pdf.set_line_width(0.4)
    pdf.line(PAGE_MARGIN_MM, SUBJECT_TOP_MM + 8, PAGE_W_MM - PAGE_MARGIN_MM, SUBJECT_TOP_MM + 8)

    if rechnung is not None:
        # --- Rechnungsangaben statt Anrede ---
        kopfzeilen = [
            rt["datum"].format(datum=date_str),
            rt["bestellung"].format(
                number=order_number,
                datum=_format_date(rechnung.get("bestelldatum"), lang)),
        ]
        if rechnung.get("ersetzt"):
            alt_nummer, alt_datum = rechnung["ersetzt"]
            kopfzeilen.append(rt["berichtigung"].format(
                number=alt_nummer, datum=_format_date(alt_datum, lang)))
        for i, zeile in enumerate(kopfzeilen):
            text(PAGE_MARGIN_MM, GREETING_TOP_MM + i * 6, zeile, _SERIF, "", 11,
                 INK, w=CONTENT_W_MM)
    else:
        # --- Greeting + thank-you + note ---
        text(PAGE_MARGIN_MM, GREETING_TOP_MM, _greeting(buyer_name, lang), _SERIF, "", 11, INK)
        text(PAGE_MARGIN_MM, GREETING_TOP_MM + 6, t["thanks"], _SERIF, "", 11, INK, w=CONTENT_W_MM)
        text(PAGE_MARGIN_MM, GREETING_TOP_MM + 12, t["note"], _SERIF, "I", 10.5, GREY, w=CONTENT_W_MM)

    def tabellenkopf(yy: float) -> float:
        """Spaltenüberschriften zeichnen, gibt das neue y zurück."""
        pdf.set_font(_SANS, "B", 7.5)
        pdf.set_text_color(*GOLD)
        pdf.set_char_spacing(0.6)
        pdf.set_xy(_COL_QTY_X, yy); pdf.cell(16, 5, t["col_qty"])
        pdf.set_xy(_COL_CARD_X, yy); pdf.cell(70, 5, t["col_card"])
        pdf.set_xy(_COL_COND_X, yy); pdf.cell(35, 5, t["col_cond"])
        pdf.set_xy(_PRICE_RIGHT_X - 30, yy); pdf.cell(30, 5, preis_kopf, align="R")
        pdf.set_char_spacing(0)
        yy += 6
        pdf.set_draw_color(*HAIRLINE)
        pdf.line(PAGE_MARGIN_MM, yy, PAGE_W_MM - PAGE_MARGIN_MM, yy)
        return yy + 2

    def seitenzahl_schreiben() -> None:
        """„Seite n von m" unten rechts — nur bei mehrseitigen Beilegern."""
        if gesamt_seiten > 1:
            text(PAGE_MARGIN_MM, PAGE_H_MM - PAGE_NUMBER_FROM_BOTTOM_MM,
                 t["page"].format(n=pdf.page, gesamt=gesamt_seiten),
                 _SANS, "", 7.5, GREY, w=CONTENT_W_MM, align="R")

    def neue_seite() -> float:
        """Folgeseite beginnen: Logo, Fortsetzungszeile, Spaltenköpfe.

        Ohne Adressfeld und Anrede — die stehen auf der ersten Seite. Die
        Bestellnummer wird wiederholt, damit lose Blätter zuzuordnen bleiben.
        """
        pdf.add_page()
        seitenzahl_schreiben()
        # Falzmarken gehören auf jedes Blatt — gefaltet wird der ganze Stapel.
        pdf.set_draw_color(*HAIRLINE)
        pdf.set_line_width(0.2)
        for fy in FOLD_MARKS_MM:
            pdf.line(0, fy, 5, fy)
        logo_b = 0.0
        if logo and Path(logo).exists():
            try:
                logo_b, _ = bildmasse(logo, CONT_LOGO_MAX_W_MM, CONT_LOGO_MAX_H_MM)
                pdf.image(logo, x=PAGE_W_MM - PAGE_MARGIN_MM - logo_b,
                          y=CONT_LOGO_TOP_MM, w=logo_b)
            except Exception:
                logo_b = 0.0
        # Der Titel endet vor dem Logo, die Linie liegt unter beiden.
        text(PAGE_MARGIN_MM, CONT_TITLE_TOP_MM,
             folgetitel, _SERIF, "", 12, INK,
             w=CONTENT_W_MM - logo_b - 4)
        pdf.set_draw_color(*GOLD)
        pdf.set_line_width(0.4)
        pdf.line(PAGE_MARGIN_MM, CONT_RULE_MM, PAGE_W_MM - PAGE_MARGIN_MM, CONT_RULE_MM)
        return tabellenkopf(CONT_TABLE_TOP_MM)

    seitenzahl_schreiben()
    y = tabellenkopf(TABLE_TOP_MM)

    subtotal = 0.0
    for zeile in layout:
        # Passt die Zeile nicht mehr über die Fußzeile, kommt eine neue Seite.
        # Vorher lief die Tabelle einfach weiter und alles darunter stand
        # außerhalb des Blattes — im PDF vorhanden, auf dem Papier weg.
        if y + zeile["hoehe"] > TABLE_BOTTOM_MM:
            y = neue_seite()

        qty, condition, unit_price = (zeile["qty"], zeile["condition"],
                                      zeile["unit_price"])
        if unit_price is not None:
            subtotal += float(unit_price) * float(qty or 1)
        # Menge, Zustand und Preis stehen auf der ersten Textzeile; nur der
        # Name (und notfalls das Set) läuft darunter weiter.
        text(_COL_QTY_X, y, f"{qty}×", _SERIF, "", 11, INK, w=16)
        for i, stueck in enumerate(zeile["name_zeilen"]):
            text(_COL_CARD_X, y + i * NAME_LINE_H_MM, stueck, _SERIF, "", 11,
                 INK, w=_CARD_COL_W_MM)
        text(_COL_COND_X, y, condition or "", _SERIF, "", 11, INK, w=34)
        if unit_price is not None:
            text(_PRICE_RIGHT_X - 34, y, _eur(unit_price, lang), _SERIF, "", 11, INK, w=34, align="R")
        set_y = y + (len(zeile["name_zeilen"]) - 1) * NAME_LINE_H_MM + 4.6
        for i, stueck in enumerate(zeile["set_zeilen"]):
            text(_COL_CARD_X, set_y + i * SET_LINE_H_MM, stueck, _SERIF, "I",
                 8.5, GREY, w=_CARD_COL_W_MM)
        y += zeile["hoehe"]
        pdf.set_draw_color(*HAIRLINE)
        pdf.line(PAGE_MARGIN_MM, y - 2, PAGE_W_MM - PAGE_MARGIN_MM, y - 2)

    # Die Summen gehören zusammen — lieber eine Seite mehr, als sie zu trennen.
    if y + TOTALS_H_MM > TABLE_BOTTOM_MM:
        y = neue_seite()

    # --- Totals (right-aligned) ---
    sub = totals.get("subtotal")
    if sub is None:
        sub = subtotal
    shipping = totals.get("shipping") or 0.0
    total = totals.get("total")
    if total is None:
        total = (sub or 0.0) + shipping

    y += 3

    def total_row(yy, label, value, bold=False):
        style = "B" if bold else ""
        text(_TOTALS_LABEL_RIGHT_X - 60, yy, label, _SERIF, style, 11,
             INK if bold else GREY, w=60, align="R")
        text(_TOTALS_LABEL_RIGHT_X, yy, _eur(value, lang), _SERIF, style, 11, INK,
             w=_PRICE_RIGHT_X - _TOTALS_LABEL_RIGHT_X, align="R")

    total_row(y, t["subtotal"], sub)
    total_row(y + 6, t["shipping"], shipping)
    pdf.set_draw_color(*INK)
    pdf.set_line_width(0.4)
    pdf.line(_TOTALS_LABEL_RIGHT_X - 60, y + 13.5, _PRICE_RIGHT_X, y + 13.5)
    total_row(y + 15, t["total"], total, bold=True)

    if rechnung is not None:
        # Links neben den Summen: dort ist Platz, und der Hinweis steht beim
        # Betrag, auf den er sich bezieht. Beides bleibt mit den Summen zusammen.
        bezahlt = rt["bezahlt_cardmarket" if rechnung.get("cardmarket") else "bezahlt"]
        pdf.set_font(_SERIF, "", 9)
        hinweise = (umbrechen(pdf, rt["steuerfrei"], HINWEIS_W_MM)
                    + umbrechen(pdf, bezahlt, HINWEIS_W_MM))
        for i, stueck in enumerate(hinweise):
            text(PAGE_MARGIN_MM, y + i * 4.4, stueck, _SERIF, "", 9, INK,
                 w=HINWEIS_W_MM)

    # Ohne diesen Satz steht auf dem Beileger eine niedrigere Summe als in der
    # Bestellbestätigung, und niemand weiß warum. Die entfallenen Positionen
    # selbst stehen bewusst nicht darauf — geliefert wurden sie nicht.
    if entfallene_positionen > 0:
        satz = (t["entfallen_eine"] if entfallene_positionen == 1
                else t["entfallen_mehrere"].format(n=entfallene_positionen))
        text(PAGE_MARGIN_MM, y + 24, satz, _SERIF, "I", 9.5, GREY,
             w=CONTENT_W_MM)

    # --- Footer: hairline, Cardmarket seal, review sentence, return address ---
    hairline_y = PAGE_H_MM - FOOTER_HAIRLINE_FROM_BOTTOM_MM
    pdf.set_draw_color(*HAIRLINE)
    pdf.set_line_width(0.2)
    pdf.line(PAGE_MARGIN_MM, hairline_y, PAGE_W_MM - PAGE_MARGIN_MM, hairline_y)

    if rechnung is not None:
        # Vollständiger Name, Anschrift und Steuerangabe des Ausstellers.
        steuer = [rt[feld].format(wert=rechnung[feld])
                  for feld in ("steuernummer", "ust_id") if rechnung.get(feld)]
        fusszeilen = [
            (rechnung["name"], "B"),
            (f"{cfg['street']} · {cfg['zip_city']} · {cfg['country']}", ""),
            (" · ".join(steuer), ""),
        ]
        for i, (zeile, stil) in enumerate(fusszeilen):
            text(PAGE_MARGIN_MM, hairline_y + 5 + i * 5.5, zeile, _SANS, stil, 9,
                 INK, w=CONTENT_W_MM, align="C")
    else:
        badge = badge_path or cfg.get("badge_path")
        badge_y = hairline_y + 2
        if badge and Path(badge).exists():
            try:
                bw = FOOTER_BADGE_HEIGHT_MM * bild_seitenverhaeltnis(badge)
                pdf.image(badge, x=(PAGE_W_MM - bw) / 2, y=badge_y, h=FOOTER_BADGE_HEIGHT_MM)
            except Exception:
                pass
        sentence_y = badge_y + FOOTER_BADGE_HEIGHT_MM + 2
        text(PAGE_MARGIN_MM, sentence_y, t["review"], _SERIF, "I", 10, GOLD,
             w=CONTENT_W_MM, align="C")
        text(PAGE_MARGIN_MM, sentence_y + 6, cfg.get("footer_sender_line", cfg["sender_line"]),
             _SANS, "", 8.5, GREY, w=CONTENT_W_MM, align="C")

    # --- Fold / hole marks ---
    pdf.set_draw_color(*HAIRLINE)
    pdf.set_line_width(0.2)
    for fy in FOLD_MARKS_MM:
        pdf.line(0, fy, 5, fy)

    return bytes(pdf.output())
