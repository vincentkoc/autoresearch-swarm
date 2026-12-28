![Aquarelle de billes en verre « œil de chat » aux rubans rouges, bleus, verts et dorés](https://raw.githubusercontent.com/vincentkoc/autoresearch-swarm/main/docs/images/autoresearch-swarm.jpg)

# Autoresearch Swarm

Testez en parallèle des modifications de code, des prompts ou des configurations d’entraînement et découvrez quelle variante obtient le meilleur résultat selon votre métrique.

[![Version sur PyPI](https://img.shields.io/pypi/v/autoresearch-swarm.svg)](https://pypi.org/project/autoresearch-swarm/)
[![Intégration continue sur main](https://img.shields.io/github/actions/workflow/status/vincentkoc/autoresearch-swarm/ci.yml?branch=main&label=CI)](https://github.com/vincentkoc/autoresearch-swarm/actions/workflows/ci.yml)
[![Licence MIT](https://img.shields.io/badge/license-MIT-blue.svg)](https://github.com/vincentkoc/autoresearch-swarm/blob/main/LICENSE)
[![Soutenir le projet](https://img.shields.io/badge/Sponsor-30363d?logo=githubsponsors)](https://github.com/sponsors/vincentkoc)

[English](https://github.com/vincentkoc/autoresearch-swarm/blob/main/README.md) · [简体中文](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/i18n/README.zh-CN.md) · [日本語](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/i18n/README.ja.md) · [한국어](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/i18n/README.ko.md) · [Español](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/i18n/README.es.md) · **Français** · [Deutsch](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/i18n/README.de.md) · [Русский](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/i18n/README.ru.md)

Vous choisissez le score à optimiser, le nombre maximal d’essais et le nombre de processus de travail. Swarm enregistre dans SQLite chaque candidat et chaque tentative, y compris les échecs. Vous pouvez reprendre une exécution, remonter d’un résultat aux candidats dont il est issu et examiner le correctif gagnant avant de l’appliquer.

## Essai sur processeur (CPU)

Pouvez-vous accélérer une requête Python sur des journaux sans en modifier les résultats ? Cet [exemple](https://github.com/vincentkoc/autoresearch-swarm/blob/main/benchmarks/code_opt.yaml) teste les trois versions fournies à l’aide de deux processus de travail. Il s’exécute en local sous Linux ou macOS avec Python 3.11 ou une version ultérieure et [uv](https://docs.astral.sh/uv/). Pas besoin de GPU ni de clé d’API, et aucun modèle à télécharger.

```sh
git clone https://github.com/vincentkoc/autoresearch-swarm.git
cd autoresearch-swarm
uv sync --locked --no-dev
uv run --no-sync research run benchmarks/code_opt.yaml --db .research/code_opt.sqlite
uv run --no-sync research status --db .research/code_opt.sqlite
```

Vous devriez trouver **`indexed-query`** en tête du classement. La vitesse ne compte dans le score que si les huit tests réussissent. Les temps d’exécution varient d’une machine à l’autre.

| Candidat | Tests réussis | Modifications |
| --- | --- | --- |
| `baseline` | 4/8 | Parcourt tous les événements à chaque requête. |
| `fix-edge-cases` | 8/8 | Corrige la gestion des ex æquo, la comparaison des étiquettes et la vérification de la valeur minimale. |
| `indexed-query` | 8/8 | Conserve ces correctifs et crée un index une seule fois pour toutes les requêtes. |

Relancez la même commande `research run` pour reprendre l’exécution sans répéter les essais terminés. Pour afficher le correctif et vérifier s’il peut s’appliquer **sans modifier vos fichiers**, exécutez les commandes suivantes :

```sh
uv run --no-sync research diff --db .research/code_opt.sqlite
uv run --no-sync research apply --db .research/code_opt.sqlite --dry-run
```

Si vous retirez `--dry-run`, la commande applique le correctif à votre arbre de travail. Examinez-le d’abord. Cet exemple est un simple test de fonctionnement. Pour une évaluation distincte sur des cas mis de côté à cet effet, essayez la [campagne calibrée](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/run-a-campaign.md).

## Lancez votre propre expérience

- **Choisissez une charge de travail.** Commencez par les [exemples en ligne de commande](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/cli-recipes.md) ou comparez les [bancs d’essai](https://github.com/vincentkoc/autoresearch-swarm/blob/main/benchmarks/README.md) consacrés au code, à la classification et aux modèles de langage.
- **Proposez des candidats.** Fournissez vos propres correctifs, utilisez les [compétences des agents](https://github.com/vincentkoc/autoresearch-swarm/tree/main/skills) ou configurez un modèle local ou hébergé. Les prestataires distants peuvent recevoir votre code et vous facturer leurs services. N’exécutez que des charges de travail auxquelles vous faites confiance.
- **Suivez l’exécution.** Utilisez `research watch` pour suivre la progression en temps réel. Le [guide d’exploitation](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/operator-guide.md) traite des budgets, des nouvelles tentatives et de l’évaluation. Le [guide de conception](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/design.md) explique comment Swarm sélectionne les candidats.
- **Connectez les processus de travail et les agents.** Utilisez l’[API HTTP et les outils MCP](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/api.md) ou lancez un [service partagé](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/service-mode.md) entre plusieurs projets.

## Explorez les résultats

Dans cette [campagne](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/campaign-view.md) simulée, quatre modèles proposent de modifier l’entraînement d’un modèle de langage à caractères. La couleur de chaque point indique le modèle à l’origine de la proposition. On retrouve ces couleurs dans le classement. Les scores illustrent l’interface et ne mesurent pas les performances réelles des modèles.

GPT-5.4 · Claude Sonnet 4.6 · Gemini 3.1 Pro · DeepSeek V4 Flash

![Perte de validation avec une couleur par modèle et classement des cinq meilleures configurations d’entraînement](https://raw.githubusercontent.com/vincentkoc/autoresearch-swarm/main/docs/images/campaign-overview.png)

Explorez le [graphe des expériences](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/experiment-graph.md) avec un [échantillon de 600 enregistrements](https://github.com/vincentkoc/autoresearch-swarm/tree/main/examples/graph_inventory).

## Développement

```sh
uv run ruff check .
uv run ruff format --check .
uv run mypy src
uv run python -m pytest
```

[Comment contribuer](https://github.com/vincentkoc/autoresearch-swarm/blob/main/CONTRIBUTING.md) · [Guide de publication des versions](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/releasing.md) · [Interface d’Overprint](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/overprint-ui.md)

Projet inspiré des travaux d’[Andrej Karpathy sur autoresearch](https://github.com/karpathy/autoresearch). Implémentation indépendante sous licence MIT.
