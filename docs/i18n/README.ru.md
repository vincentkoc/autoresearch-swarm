![Акварель: стеклянные шарики «кошачий глаз» с красными, синими, зелёными и золотистыми лентами внутри](https://raw.githubusercontent.com/vincentkoc/autoresearch-swarm/main/docs/images/autoresearch-swarm.jpg)

# Autoresearch Swarm

Проверяйте изменения в коде, промпты или рецепты обучения параллельно и определяйте, какой вариант даёт лучший результат по выбранной метрике.

[![Версия на PyPI](https://img.shields.io/pypi/v/autoresearch-swarm.svg)](https://pypi.org/project/autoresearch-swarm/)
[![Статус CI в ветке main](https://img.shields.io/github/actions/workflow/status/vincentkoc/autoresearch-swarm/ci.yml?branch=main&label=CI)](https://github.com/vincentkoc/autoresearch-swarm/actions/workflows/ci.yml)
[![Лицензия MIT](https://img.shields.io/badge/license-MIT-blue.svg)](https://github.com/vincentkoc/autoresearch-swarm/blob/main/LICENSE)
[![Поддержать проект](https://img.shields.io/badge/Sponsor-30363d?logo=githubsponsors)](https://github.com/sponsors/vincentkoc)

[English](https://github.com/vincentkoc/autoresearch-swarm/blob/main/README.md) · [简体中文](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/i18n/README.zh-CN.md) · [日本語](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/i18n/README.ja.md) · [한국어](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/i18n/README.ko.md) · [Español](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/i18n/README.es.md) · [Français](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/i18n/README.fr.md) · [Deutsch](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/i18n/README.de.md) · **Русский**

Вы задаёте целевую метрику, лимит испытаний и число рабочих процессов. Swarm сохраняет в SQLite всех кандидатов и все попытки, включая неудачные. Вы можете возобновить эксперимент, проследить происхождение результата до родительских кандидатов и изучить лучший патч перед применением.

## Попробуйте запустить пример на CPU

Можно ли ускорить обработку запросов к журналу событий на Python, не меняя результаты? В этом [примере](https://github.com/vincentkoc/autoresearch-swarm/blob/main/benchmarks/code_opt.yaml) два рабочих процесса проверяют три готовых варианта кода. Пример запускается локально на Linux или macOS. Достаточно Python 3.11 или новее и [uv](https://docs.astral.sh/uv/). GPU и ключ API не нужны. Скачивать модель тоже не придётся.

```sh
git clone https://github.com/vincentkoc/autoresearch-swarm.git
cd autoresearch-swarm
uv sync --locked --no-dev
uv run --no-sync research run benchmarks/code_opt.yaml --db .research/code_opt.sqlite
uv run --no-sync research status --db .research/code_opt.sqlite
```

Проверьте, занял ли **`indexed-query`** первую строчку в рейтинге. Скорость влияет на оценку только после прохождения всех восьми тестов. Время выполнения зависит от компьютера.

| Кандидат | Пройдено тестов | Что изменилось |
| --- | --- | --- |
| `baseline` | 4/8 | При каждом запросе просматривает все события. |
| `fix-edge-cases` | 8/8 | Исправляет ошибки при обработке событий с одинаковыми отметками времени, сопоставлении тегов и проверке минимального значения. |
| `indexed-query` | 8/8 | Сохраняет эти исправления и один раз строит общий индекс для всех запросов. |

Повторите ту же команду `research run`, чтобы возобновить эксперимент, не запуская заново завершённые испытания. Чтобы посмотреть патч и проверить, применится ли он, **не меняя файлы**, выполните следующие команды:

```sh
uv run --no-sync research diff --db .research/code_opt.sqlite
uv run --no-sync research apply --db .research/code_opt.sqlite --dry-run
```

Если убрать `--dry-run`, патч будет применён к файлам рабочего дерева. Сначала изучите его. Этот пример проверяет лишь базовую работоспособность. Для отдельной проверки на примерах, которые не использовались при поиске, запустите [кампанию с предварительной калибровкой](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/run-a-campaign.md).

## Проведите свой эксперимент

- **Выберите задачу.** Начните с [примеров команд CLI](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/cli-recipes.md) или сравните [бенчмарки](https://github.com/vincentkoc/autoresearch-swarm/blob/main/benchmarks/README.md) для работы с кодом, задач классификации и языковых моделей.
- **Предложите кандидатов.** Подготовьте патчи самостоятельно, воспользуйтесь [навыками агентов](https://github.com/vincentkoc/autoresearch-swarm/tree/main/skills) либо настройте локальную или облачную модель. Внешний провайдер может получить ваш код и взимать плату за услуги. Запускайте только те задачи, которым доверяете.
- **Следите за ходом эксперимента.** Команда `research watch` показывает обновления в реальном времени. В [руководстве оператора](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/operator-guide.md) описаны бюджеты, повторные попытки и оценка результатов. В [описании архитектуры](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/design.md) рассказывается, как Swarm отбирает кандидатов.
- **Подключите рабочие процессы и агентов.** Используйте [HTTP API и инструменты MCP](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/api.md) или запустите [общий сервис](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/service-mode.md) для нескольких проектов.

## Изучите результаты

В этой демонстрационной [кампании](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/campaign-view.md) четыре модели предлагают изменения в обучении символьной языковой модели. Цвет точки показывает, какая модель предложила изменение. В рейтинге используются те же цвета. Оценки смоделированы для демонстрации интерфейса и не отражают реальное качество моделей.

GPT-5.4 · Claude Sonnet 4.6 · Gemini 3.1 Pro · DeepSeek V4 Flash

![График потерь на валидационной выборке с отдельным цветом для каждой из четырёх моделей и пять лучших вариантов обучения](https://raw.githubusercontent.com/vincentkoc/autoresearch-swarm/main/docs/images/campaign-overview.png)

Изучите [граф экспериментов](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/experiment-graph.md) на [примере из 600 записей](https://github.com/vincentkoc/autoresearch-swarm/tree/main/examples/graph_inventory).

## Разработка

```sh
uv run ruff check .
uv run ruff format --check .
uv run mypy src
uv run python -m pytest
```

[Как внести вклад](https://github.com/vincentkoc/autoresearch-swarm/blob/main/CONTRIBUTING.md) · [Руководство по выпуску версий](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/releasing.md) · [Интерфейс Overprint](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/overprint-ui.md)

Источником вдохновения стал [проект autoresearch Андрея Карпаты](https://github.com/karpathy/autoresearch). Это независимая реализация под лицензией MIT.
