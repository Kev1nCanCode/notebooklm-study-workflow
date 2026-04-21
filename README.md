# NotebookLM PDF Workflow

Dieses Projekt baut einen einfachen Lern-Workflow um [`notebooklm-py`](https://github.com/teng-lin/notebooklm-py):

1. Lege PDFs in `incoming/`
2. Das Tool erstellt zuerst schnell alle NotebookLM-Notebooks
3. Danach werden Mindmap, Quiz und Video-Uebersicht separat nachgezogen
4. Anschliessend wird der Matuschak-Artikel zum Prompt-Design hinzugefuegt
5. NotebookLM erzeugt daraus strukturierte Anki-Karten
6. Die Karten werden automatisch via AnkiConnect nach Anki importiert
7. Fertige Dateien wandern nach `processed/`
8. Fehlerfaelle landen in `failed/`
9. Der Status steht in `.workflow/state.json`

## Warum dieser Aufbau?

Ein komplett "magischer" Upload-aus-dem-Chat-Workflow ist in der Praxis oft unzuverlaessig, weil NotebookLM zuerst eine gueltige Google-Session braucht. Mit einem lokalen Inbox-Ordner bleibt der Ablauf stabil:

- Du kannst einzelne PDFs direkt in `incoming/` legen
- Oder einen ganzen Ordner in `incoming/` anlegen, wenn mehrere PDFs zusammen in ein Notebook sollen
- Das Tool erkennt Dubletten ueber SHA-256 und erstellt nicht staendig dieselben Notebooks neu
- Ein Unterordner wird als genau ein Notebook verarbeitet und bekommt exakt den Ordnernamen als Notebook-Titel
- Nach dem schnellen Notebook-Import werden Mindmap, Quiz und Video in einem separaten zweiten Schritt angestossen
- Nach dem Artefakt-Start wird automatisch eine dritte Phase fuer Anki-Karten ausgefuehrt

## Setup

```bash
cd /Users/kevinjungmann/Documents/New\ project
python3.11 -m venv .venv
source .venv/bin/activate
pip install -e ".[browser]"
playwright install chromium
```

Danach einmal bei NotebookLM anmelden:

```bash
notebooklm login
study-notebooklm auth-check
```

`notebooklm-py` speichert die Session standardmaessig unter `~/.notebooklm/`. Laut Projekt-Doku kann alternativ auch ein benanntes Profil oder eine explizite `storage_state.json` verwendet werden.

Fuer den automatischen Anki-Import brauchst du ausserdem:

1. `Anki.app`
2. das Add-on `AnkiConnect`
3. eine laufende lokale Anki-Instanz waehrend `process-anki` oder der Hintergrund-Worker aktiv ist

AnkiConnect lauscht standardmaessig auf `http://127.0.0.1:8765/`. Wenn der Port nicht erreichbar ist, speichert der Workflow die Karten trotzdem lokal und versucht den Import spaeter erneut.

Quellen:

- [notebooklm-py README](https://github.com/teng-lin/notebooklm-py?tab=readme-ov-file)
- [Python API Reference](https://github.com/teng-lin/notebooklm-py/blob/main/docs/python-api.md)
- [Configuration](https://github.com/teng-lin/notebooklm-py/blob/main/docs/configuration.md)
- [Andy Matuschak: How to write good prompts](https://andymatuschak.org/prompts/)
- [AnkiConnect](https://github.com/FooSoft/anki-connect)

## Nutzung

### Ein Notebook direkt aus PDFs erstellen

```bash
source .venv/bin/activate
study-notebooklm create "/pfad/skript.pdf" "/pfad/folien.pdf" --title "Biochemie Woche 1"
```

### Inbox einmal abarbeiten

```bash
source .venv/bin/activate
study-notebooklm process-inbox
```

### Fehlende Artefakte nachziehen

```bash
source .venv/bin/activate
study-notebooklm process-artifacts
```

Damit werden fuer alle bereits erstellten Notebooks die fehlenden Artefakte parallel angestossen, ohne auf deren Fertigstellung zu warten.
Bereits laufende `in_progress`-Artefakte werden bei spaeteren Laeufen nur synchronisiert und nicht doppelt neu gestartet.

### Anki-Karten fuer `processed`-Notebooks erzeugen und importieren

```bash
source .venv/bin/activate
study-notebooklm process-anki
```

Der Schritt fuegt pro Notebook zuerst den Matuschak-Artikel als Lernquelle hinzu, fordert dann in NotebookLM genau 20 strukturierte Basic-Q/A-Karten an und importiert diese anschliessend via AnkiConnect nach `NotebookLM::<Notebooktitel>`.

### Inbox kontinuierlich beobachten

```bash
source .venv/bin/activate
study-notebooklm watch --interval 30
```

## Vollautomatische Ausfuehrung auf macOS

Die verlässlichste Vollautomatik in Codex ist ein Thread-Heartbeat, der diesen Workspace regelmaessig prueft. Genau so eine Automatik habe ich in diesem Thread bereits angelegt.

Optional gibt es im Projekt auch noch ein `launchd`-Setup fuer macOS:

- `scripts/install_launch_agent.sh`
- `scripts/uninstall_launch_agent.sh`

Der LaunchAgent verarbeitet den Inbox-Ordner automatisch:

- direkt beim Login
- erneut, wenn sich in `incoming/` etwas aendert
- zusaetzlich alle 5 Minuten als Sicherheitsnetz
- zuerst fuer schnelle Notebook-Erstellung
- danach ueber einen separaten Worker fuer fehlende Mindmaps, Quizze und Videos
- danach ueber einen weiteren Worker fuer automatischen Anki-Import

Installation:

```bash
cd /Users/kevinjungmann/Documents/New\ project
./scripts/install_launch_agent.sh
```

Wichtiger macOS-Hinweis:

- Liegt das Projekt unter `~/Documents`, kann `launchd` an macOS-Datenschutzregeln scheitern.
- In genau so einer Konstellation ist der Codex-Heartbeat meist die robustere Loesung.
- Wenn du `launchd` spaeter nutzen willst, ist ein Projektpfad ausserhalb von `Documents` oft einfacher.

Danach laeuft der Workflow automatisch im Hintergrund. Logs findest du unter:

- `logs/launchd.stdout.log`
- `logs/launchd.stderr.log`

Status pruefen:

```bash
launchctl print gui/$(id -u)/com.kevinjungmann.study-notebooklm
```

Automatik entfernen:

```bash
cd /Users/kevinjungmann/Documents/New\ project
./scripts/uninstall_launch_agent.sh
```

## Gruppierungsregeln

- Jede PDF direkt in `incoming/` wird zu einem eigenen Notebook
- Jeder Unterordner in `incoming/` wird zu genau einem Notebook mit dem Ordnernamen
- Alle PDFs in diesem Unterordner werden gemeinsam hochgeladen

Beispiel:

```text
incoming/
  immunologie.pdf
  neuro/
    vorlesung-01.pdf
    vorlesung-02.pdf
```

Ergebnis:

- `immunologie.pdf` -> ein eigenes Notebook
- `incoming/neuro/` -> ein gemeinsames Notebook mit zwei Quellen und dem Titel `neuro`

## Ausgabe und Nachvollziehbarkeit

Nach jeder erfolgreichen Verarbeitung schreibt das Tool eine Datei `notebooklm-manifest.json` in das jeweilige Archivverzeichnis unter `processed/` oder `failed/`.

Darin stehen unter anderem:

- Notebook-ID
- Notebook-URL
- Status der separat erzeugten Artefakte (Mindmap, Quiz, Video)
- Status der Anki-Phase inklusive Prompt-Quelle, Karten-Datei und importierten Note-IDs
- hochgeladene Dateien
- erkannte Dubletten
- zusammenfassende Metadaten, falls verfuegbar

## Wichtige Hinweise

- `notebooklm-py` ist laut Maintainer eine inoffizielle Bibliothek, die auf undokumentierten Google-Endpunkten basiert.
- Der erste Login ist nicht vollautomatisch; er oeffnet einen Browser.
- Wenn Google die internen APIs aendert, kann der Workflow brechen.
- Bei abgelaufener Session hilft meistens `notebooklm login`.
- Verwende fuer dieses Projekt Python 3.11 oder mindestens Python 3.10, weil aktuelle `notebooklm-py`-Versionen Python 3.9 nicht mehr unterstuetzen.
- Fuer die Hintergrund-Automatik muessen `.venv` und die NotebookLM-Session bereits eingerichtet sein.
- Quiz- und besonders Video-Erstellung koennen deutlich laenger dauern als der reine PDF-Upload und gelegentlich an Rate Limits scheitern.
- Genau deshalb laeuft die Artefakt-Erzeugung jetzt getrennt vom eigentlichen Notebook-Import.
- `process-artifacts` startet die fehlenden Artefakte fuer alle verarbeiteten Notebooks parallel, statt sie nacheinander abzuarbeiten.
- Bereits laufende `in_progress`-Jobs werden bei spaeteren Laeufen nur aktualisiert, nicht erneut erzeugt.
- `process-anki` startet erst dann, wenn fuer ein Notebook alle drei Artefakt-Typen im Manifest eingetragen sind, wartet aber nicht auf deren Fertigstellung.
- Bei nicht erreichbarem NotebookLM oder AnkiConnect bleibt die Anki-Phase retry-faehig und wird bei spaeteren Laeufen erneut versucht.
- Das Notebook selbst bleibt auch dann erhalten, wenn ein Artefakt spaeter fehlschlaegt oder noch in Bearbeitung ist.
