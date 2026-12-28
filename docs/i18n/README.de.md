![Aquarell von Katzenaugenmurmeln aus Glas mit roten, blauen, grünen und goldenen Bändern](https://raw.githubusercontent.com/vincentkoc/autoresearch-swarm/main/docs/images/autoresearch-swarm.jpg)

# Autoresearch Swarm

Teste Codeänderungen, Prompts oder Trainingskonfigurationen parallel und finde heraus, welche Variante nach deiner Metrik am besten abschneidet.

[![Version auf PyPI](https://img.shields.io/pypi/v/autoresearch-swarm.svg)](https://pypi.org/project/autoresearch-swarm/)
[![CI-Status für main](https://img.shields.io/github/actions/workflow/status/vincentkoc/autoresearch-swarm/ci.yml?branch=main&label=CI)](https://github.com/vincentkoc/autoresearch-swarm/actions/workflows/ci.yml)
[![MIT-Lizenz](https://img.shields.io/badge/license-MIT-blue.svg)](https://github.com/vincentkoc/autoresearch-swarm/blob/main/LICENSE)
[![Projekt unterstützen](https://img.shields.io/badge/Sponsor-30363d?logo=githubsponsors)](https://github.com/sponsors/vincentkoc)

[English](https://github.com/vincentkoc/autoresearch-swarm/blob/main/README.md) · [简体中文](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/i18n/README.zh-CN.md) · [日本語](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/i18n/README.ja.md) · [한국어](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/i18n/README.ko.md) · [Español](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/i18n/README.es.md) · [Français](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/i18n/README.fr.md) · **Deutsch** · [Русский](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/i18n/README.ru.md)

Du legst fest, welchen Wert du optimieren möchtest, wie viele Testläufe dafür zur Verfügung stehen und wie viele Worker parallel arbeiten. Swarm speichert jeden Kandidaten und jeden Versuch in SQLite, auch fehlgeschlagene Versuche. Du kannst einen Lauf fortsetzen, ein Ergebnis bis zu seinen Vorgängern zurückverfolgen und den besten Patch prüfen, bevor du ihn anwendest.

## Auf der CPU ausprobieren

Kannst du eine Python-Abfrage von Protokolldaten beschleunigen, ohne die Ergebnisse zu verändern? Dieses [Beispiel](https://github.com/vincentkoc/autoresearch-swarm/blob/main/benchmarks/code_opt.yaml) testet drei mitgelieferte Versionen mit zwei Workern. Es läuft lokal unter Linux oder macOS mit Python ab Version 3.11 und [uv](https://docs.astral.sh/uv/). Du brauchst weder eine GPU noch einen API-Schlüssel und musst kein Modell herunterladen.

```sh
git clone https://github.com/vincentkoc/autoresearch-swarm.git
cd autoresearch-swarm
uv sync --locked --no-dev
uv run --no-sync research run benchmarks/code_opt.yaml --db .research/code_opt.sqlite
uv run --no-sync research status --db .research/code_opt.sqlite
```

An der Spitze der Rangliste solltest du **`indexed-query`** finden. Die Geschwindigkeit zählt erst dann für die Wertung, wenn alle acht Tests bestanden sind. Die Laufzeiten variieren je nach Rechner.

| Kandidat | Bestandene Tests | Änderungen |
| --- | --- | --- |
| `baseline` | 4/8 | Durchsucht bei jeder Abfrage alle Ereignisse. |
| `fix-edge-cases` | 8/8 | Korrigiert die Behandlung von Gleichständen, den Abgleich der Tags und die Prüfung des Mindestwerts. |
| `indexed-query` | 8/8 | Übernimmt diese Korrekturen und erstellt einmalig einen Index für alle Abfragen. |

Mit demselben Befehl `research run` setzt du die Ausführung fort, ohne abgeschlossene Testläufe zu wiederholen. Mit diesen Befehlen kannst du den Patch anzeigen und prüfen, ob er sich anwenden lässt, **ohne deine Dateien zu ändern**:

```sh
uv run --no-sync research diff --db .research/code_opt.sqlite
uv run --no-sync research apply --db .research/code_opt.sqlite --dry-run
```

Wenn du `--dry-run` weglässt, wendet der Befehl den Patch auf deinen Arbeitsbaum an. Prüfe den Patch vorher. Dieses Beispiel ist ein einfacher Funktionstest. Für eine separate Prüfung mit eigens zurückgehaltenen Testfällen kannst du die [kalibrierte Kampagne](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/run-a-campaign.md) ausprobieren.

## Eigenes Experiment durchführen

- **Wähle einen Workload.** Starte mit den [Beispielen für die Kommandozeile](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/cli-recipes.md) oder vergleiche die [Benchmarks](https://github.com/vincentkoc/autoresearch-swarm/blob/main/benchmarks/README.md) für Code, Klassifikation und Sprachmodelle.
- **Schlage Kandidaten vor.** Stelle eigene Patches bereit, nutze die [Agenten-Skills](https://github.com/vincentkoc/autoresearch-swarm/tree/main/skills) oder konfiguriere ein lokales oder gehostetes Modell. Externe Anbieter können deinen Code erhalten und Gebühren berechnen. Führe nur Workloads aus, denen du vertraust.
- **Verfolge den Lauf.** Mit `research watch` siehst du den Fortschritt in Echtzeit. Das [Betriebshandbuch](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/operator-guide.md) behandelt Budgets, Wiederholungsversuche und Auswertung. Der [Leitfaden zur Architektur](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/design.md) erklärt, wie Swarm Kandidaten auswählt.
- **Verbinde Worker und Agenten.** Nutze die [HTTP-API und die MCP-Werkzeuge](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/api.md) oder starte einen [gemeinsamen Dienst](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/service-mode.md) für mehrere Projekte.

## Ergebnisse erkunden

In dieser simulierten [Kampagne](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/campaign-view.md) schlagen vier Modelle Änderungen am Training eines zeichenbasierten Sprachmodells vor. An der Farbe eines Punkts und der Legende erkennst du, welches Modell den Vorschlag gemacht hat. Die gleichen Farben erscheinen in der Rangliste. Die Werte veranschaulichen die Oberfläche und sind kein Modellvergleich.

GPT-5.4 · Claude Sonnet 4.6 · Gemini 3.1 Pro · DeepSeek V4 Flash

![Validierungsverlust in vier Modellfarben und Rangliste der fünf besten Trainingskonfigurationen](https://raw.githubusercontent.com/vincentkoc/autoresearch-swarm/main/docs/images/campaign-overview.png)

Erkunde den [Experimentgraphen](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/experiment-graph.md) mit einem [Beispiel aus 600 Datensätzen](https://github.com/vincentkoc/autoresearch-swarm/tree/main/examples/graph_inventory).

## Entwicklung

```sh
uv run ruff check .
uv run ruff format --check .
uv run mypy src
uv run python -m pytest
```

[Mitwirken](https://github.com/vincentkoc/autoresearch-swarm/blob/main/CONTRIBUTING.md) · [Leitfaden zur Veröffentlichung neuer Versionen](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/releasing.md) · [Overprint-Benutzeroberfläche](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/overprint-ui.md)

Inspiriert von [Andrej Karpathys autoresearch](https://github.com/karpathy/autoresearch). Eigenständige Implementierung unter der MIT-Lizenz.
