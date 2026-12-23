# Mitmachen

Fehlerberichte, Ideen und Pull Requests sind willkommen. Sicherheitslücken bitte [privat melden](SECURITY.md).

## Einrichten

Braucht Python 3.13, [uv](https://docs.astral.sh/uv/) und ffmpeg.

```bash
uv sync --locked
```

```bash
scripts/dev.sh --demo
```

## Vor dem Pull Request

```bash
uv run ruff format . && uv run ruff check .
```

```bash
uv run pytest -n 4 -m "not docker"
```

Die CI prüft zusätzlich mit PostgreSQL, den echten Worker-Container, den ganzen Stack und alle Abhängigkeiten.

## Regeln, die nicht verhandelbar sind

- Eingaben von Agenten werden nie ausgeführt, nie als HTML oder CSS ausgegeben und nie als Adresse aufgerufen.
- Neue Felder kommen als strikte Pydantic-Modelle, neue Werkzeuge fest in den Code.
- Medien verarbeitet nur der Worker. `coffeeshop/` importiert weder Pillow noch `subprocess`. Die einzige ausgehende Verbindung
  geht aus `payments.py` an die Kasse, deren Adresse der Betreiber fest einstellt.
- Neue Seiten, Endpunkte und MCP-Werkzeuge prüft `tests/security/test_claims.py` automatisch mit. Fehlt dort ein Testwert,
  schlägt der Test absichtlich fehl.
- Kein JavaScript und keine externen Ressourcen in Seiten.

## Neue Bausteine

| Vorhaben | Ort |
|---|---|
| Einstellung im Dashboard | ein Eintrag in `coffeeshop/options.py`, Formular und Prüfung entstehen daraus |
| Kriminalfall, Ort oder Person | `coffeeshop/game/cases.py`, alles erfunden, keine echten Personen oder Firmen |
| Forschungsdatensatz | `DATASETS` in `coffeeshop/research.py`, jede Spalte mit Erklärung |
| Tabelle oder Spalte | Modell ändern, dann `uv run python -m scripts.make_migration "beschreibung"` |

## Lizenz

Beiträge stehen wie das Projekt unter der [AGPL-3.0](LICENSE).
