# KI-Zugang zum Inventar

Eine KI, die **bei euch zu Hause** läuft (nicht in der Cloud), kann im Inventar
nachlesen und Fragen beantworten wie:

- „Haben wir noch Sol Ring auf Deutsch, und wo liegt er?“
- „Was liegt in Ordner 3 auf Seite 12?“
- „Welche Bestellungen sind noch offen, und wo liegen die Karten dazu?“
- „Wie viel haben wir im November verkauft, und was am meisten?“
- „Was meldet ‚Bestand prüfen‘?“

Die KI kann **nur lesen**. Sie kann nichts ändern, nichts verkaufen, nichts
löschen. Die Buchhaltung hat einen eigenen, getrennten KI-Zugang
(siehe dort `docs/KI_API.md`).

---

## Einrichten in drei Schritten

Alles geht in der Oberfläche, nichts muss auf dem Pi von Hand geändert werden.

1. **Update holen.** System → Update.
2. **Zugang einschalten.** System → **KI-Zugang** → „Einschalten“.
3. **Schlüssel erzeugen.** Auf derselben Seite einen Namen eintragen (z. B.
   „Open WebUI auf dem KI-Rechner“) und „Schlüssel erzeugen“ drücken. Der
   Schlüssel beginnt mit `kiz_` und wird **nur einmal** angezeigt — sofort in
   das KI-Programm kopieren. Geht er verloren: widerrufen und einen neuen
   erzeugen.

Ausschalten geht jederzeit mit einem Klick. Dann kann keine KI mehr lesen,
auch nicht mit gültigem Schlüssel.

**Adresse:** Die Seite „KI-Zugang“ zeigt die Adressen zum Kopieren an. Steht
dort `localhost` oder `127.0.0.1`, die Adresse des Pi im Heimnetz einsetzen,
z. B. `http://192.168.1.20:5000/api/ki`.

---

## KI-Programm verbinden

Die KI muss ein Modell benutzen, das „Werkzeuge“ (englisch *tools* oder
*function calling*) kann — z. B. Qwen 3, Llama 3.1 oder neuer, Mistral Small.
Kleine Modelle ohne Werkzeuge können die Daten nicht abrufen.

### Open WebUI (mit Ollama) — empfohlen

Am stabilsten ist der Weg über **OpenAPI**:

1. Open WebUI öffnen → **Admin-Bereich → Einstellungen → Externe Werkzeuge**
   (in manchen Versionen „Tools“ oder „Tool Servers“) → **„+“**.
2. Art: **OpenAPI**.
3. URL: `http://<Pi-Adresse>:5000/api/ki`
4. Anmeldung: **Bearer**, Schlüssel: der `kiz_…`-Schlüssel.
5. Speichern. Im Chat die Werkzeuge einschalten (Schraubenschlüssel-Symbol
   unter dem Eingabefeld). Beim Modell unter „Erweiterte Parameter“
   **Function Calling: Native** einstellen, wenn es angeboten wird.

Den Eintrag im **Admin-Bereich** anlegen, nicht in den persönlichen
Einstellungen: dann fragt der Open-WebUI-Server den Pi und nicht der Browser.

Neuere Open-WebUI-Versionen können auch **MCP (Streamable HTTP)** — dann als
URL `http://<Pi-Adresse>:5000/api/ki/mcp` eintragen.

### LM Studio

Rechts „Program“ → **Install → Edit mcp.json** und eintragen:

```json
{
  "mcpServers": {
    "zur-festung-inventar": {
      "url": "http://<Pi-Adresse>:5000/api/ki/mcp",
      "headers": { "Authorization": "Bearer kiz_…" }
    }
  }
}
```

### AnythingLLM

Agent-Einstellungen → **MCP Servers** → Datei
`anythingllm_mcp_servers.json` bearbeiten:

```json
{
  "mcpServers": {
    "zur-festung-inventar": {
      "type": "streamable",
      "url": "http://<Pi-Adresse>:5000/api/ki/mcp",
      "headers": { "Authorization": "Bearer kiz_…" }
    }
  }
}
```

Im Chat dann mit `@agent` fragen.

### Testen ohne KI

Vom KI-Rechner aus (Eingabeaufforderung oder Terminal):

```bash
curl http://<Pi-Adresse>:5000/api/ki/status
curl -X POST -H "Authorization: Bearer kiz_…" -H "Content-Type: application/json" \
     -d '{"text": "Sol Ring"}' http://<Pi-Adresse>:5000/api/ki/werkzeuge/bestand_suchen
```

Kommt bei `status` die Antwort `"aktiv": true` und bei der Suche eine Liste,
ist alles richtig eingerichtet.

---

## Was die KI fragen kann

| Werkzeug | Wofür |
|---|---|
| `bestand_suchen` | Karte oder Produkt suchen: Menge, Platz, Zustand, Sprache, Foil, Einkaufs- und damaliger Marktpreis |
| `artikel_anzeigen` | ein Artikel mit allen Angaben und seinen letzten Bestellungen |
| `ordner_liste` | alle Ordner mit Seiten und Kartenzahl |
| `ordnerseite_anzeigen` | eine Ordnerseite: neun Plätze und was darauf liegt |
| `bestellungen_offen` | offene Bestellungen, älteste zuerst |
| `bestellung_anzeigen` | eine Bestellung mit Positionen und wo die Karten liegen |
| `bestandsuebersicht` | Kennzahlen: Stück, Sprachen, größte Sets, Offenes |
| `verkaeufe_im_zeitraum` | Verkäufe mit Summen und meistverkauften Karten |
| `bestand_pruefen` | Befunde von „Bestand prüfen“ mit Beispielen |
| `einsortieren_offen` | offene Einsortier-Listen und ihre Zielplätze |

Preise an Karten sind der **Einkaufspreis** und der **Marktpreis beim
Import** — keine aktuellen Preise. Das steht auch in jeder Antwort. Beträge
von Verkäufen kommen nur aus den Bestellungen.

---

## Datenschutz und Sicherheit

- **Standardmäßig aus.** Ohne „Einschalten“ und ohne gültigen Schlüssel
  antwortet die Schnittstelle nicht.
- **Schlüssel** werden nur als Prüfsumme gespeichert und zeitkonstant
  verglichen. Ein widerrufener Schlüssel funktioniert sofort nicht mehr.
  Der Schlüssel der Buchhaltungs-API (`TCG_API_TOKEN`) und KI-Schlüssel sind
  getrennt — keiner öffnet den anderen Zugang.
- **Nie** herausgegeben werden: Lieferadressen, E-Mail-Adressen, Mail-Inhalte,
  Passwörter, Schlüssel, Gmail-Zugangsdaten.
- **Käufernamen** (Cardmarket-Benutzername) nur, wenn auf der Seite
  „KI-Zugang“ eingeschaltet. Voreinstellung: verborgen.
- **Nur lesen:** Die Werkzeuge öffnen die Datenbank schreibgeschützt.
- **Begrenzte Antworten:** höchstens 50 Einträge je Seite; ist eine Antwort
  trotzdem zu lang, bittet die Schnittstelle um engere Suche, statt still
  abzuschneiden.
- **Protokoll:** Jeder Zugriff steht unten auf der Seite „KI-Zugang“ — wann,
  welcher Schlüssel, welches Werkzeug, Ergebnis. Keine Inhalte. Die letzten
  5000 Einträge bleiben stehen.
- **Nur im Heimnetz.** Keine Portfreigabe im Router. Von unterwegs nur über
  ein VPN (z. B. WireGuard oder Tailscale). Der MCP-Zugang lehnt Anfragen von
  fremden Webseiten ab (Prüfung des `Origin`-Kopfs).

---

## Technik

Code: `ki_kern.py` (Schlüssel, Protokoll, OpenAPI, MCP), `ki_werkzeuge.py`
(die Werkzeuge), `ki_api.py` (Anbindung an die Datenbank). Tests:
`tests/test_ki_api.py`. Keine zusätzlichen Pakete.

| Adresse | Zweck |
|---|---|
| `GET /api/ki/status` | ob der Zugang an ist (ohne Schlüssel, ohne Daten) |
| `GET /api/ki/openapi.json` | Beschreibung für Open WebUI u. a. |
| `GET /api/ki/werkzeuge` | Liste der Werkzeuge |
| `POST /api/ki/werkzeuge/<name>` | Werkzeug aufrufen, Argumente als JSON |
| `POST /api/ki/mcp` | MCP über Streamable HTTP |

**MCP:** zustandslos, Antworten immer als JSON (kein Ereignisstrom).
Unterstützt die Fassung `2026-07-28` (ohne Handshake, mit `server/discover`
und den Köpfen `MCP-Protocol-Version`, `Mcp-Method`, `Mcp-Name`) und die
älteren Fassungen `2025-11-25`, `2025-06-18`, `2025-03-26` mit `initialize`.
Methoden: `initialize`, `server/discover`, `ping`, `tools/list`, `tools/call`.
`GET` und `DELETE` auf `/api/ki/mcp` antworten mit 405.

**Fehler:** Falsche Argumente oder „nichts gefunden“ kommen als Satz zurück
(REST: Status 400 mit `fehler`; MCP: `isError: true`), damit das Modell es
anders versuchen kann. Unbekanntes Werkzeug: REST 404, MCP Fehler `-32602`.

---

## Später: Schreiben (noch nicht freigeschaltet)

Vorbereitet ist das Recht `schreiben`. Es lässt sich heute **nicht**
vergeben, und es gibt kein Werkzeug, das es benutzt. Wenn es kommt, dann nach
diesem Muster:

1. **Die KI schlägt vor, der Mensch bestätigt.** Ein Schreib-Werkzeug legt nur
   einen *Vorschlag* an (z. B. „Karte 123 von O03-S01-P02 nach O03-S02-P01
   umlegen“, „Direktverkauf als Entwurf“). Ausgeführt wird erst, wenn jemand
   ihn in der Oberfläche bestätigt.
2. **Einzeln freischaltbar.** Jede Schreibaktion bekommt einen eigenen
   Schalter auf der Seite „KI-Zugang“, und nur Schlüssel mit dem Recht
   `schreiben` sehen sie überhaupt.
3. **Nie still entscheiden.** Mehrdeutige Treffer gehen als Auswahl zurück,
   wie heute schon beim Ordnernamen.
4. **Keine Buchhaltung hier.** Auch später schreibt die KI im Inventar keine
   Buchungen — die gehören in die Buchhaltung.

Technisch: ein Werkzeug mit `recht="schreiben"` erscheint in
`tools/list` und in OpenAPI nur für Schlüssel mit diesem Recht; die
Lese-Werkzeuge behalten ihre schreibgeschützte Verbindung.
