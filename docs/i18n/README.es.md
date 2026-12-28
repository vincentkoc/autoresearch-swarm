![Acuarela de canicas de vidrio de tipo ojo de gato con cintas rojas, azules, verdes y doradas](https://raw.githubusercontent.com/vincentkoc/autoresearch-swarm/main/docs/images/autoresearch-swarm.jpg)

# Autoresearch Swarm

Prueba en paralelo cambios de código, prompts o configuraciones de entrenamiento y descubre cuál da el mejor resultado según tu métrica.

[![Versión en PyPI](https://img.shields.io/pypi/v/autoresearch-swarm.svg)](https://pypi.org/project/autoresearch-swarm/)
[![Integración continua en main](https://img.shields.io/github/actions/workflow/status/vincentkoc/autoresearch-swarm/ci.yml?branch=main&label=CI)](https://github.com/vincentkoc/autoresearch-swarm/actions/workflows/ci.yml)
[![Licencia MIT](https://img.shields.io/badge/license-MIT-blue.svg)](https://github.com/vincentkoc/autoresearch-swarm/blob/main/LICENSE)
[![Patrocinar el proyecto](https://img.shields.io/badge/Sponsor-30363d?logo=githubsponsors)](https://github.com/sponsors/vincentkoc)

[English](https://github.com/vincentkoc/autoresearch-swarm/blob/main/README.md) · [简体中文](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/i18n/README.zh-CN.md) · [日本語](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/i18n/README.ja.md) · [한국어](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/i18n/README.ko.md) · **Español** · [Français](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/i18n/README.fr.md) · [Deutsch](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/i18n/README.de.md) · [Русский](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/i18n/README.ru.md)

Tú eliges la puntuación que quieres optimizar, el límite de ensayos y el número de procesos de trabajo. Swarm guarda en SQLite cada candidato y cada intento, incluidos los fallidos. Puedes reanudar la ejecución, rastrear un resultado hasta los candidatos que le dieron origen y revisar el parche ganador antes de aplicarlo.

## Pruébalo con una CPU

¿Puedes acelerar una consulta de registros en Python sin cambiar los resultados? Este [ejemplo](https://github.com/vincentkoc/autoresearch-swarm/blob/main/benchmarks/code_opt.yaml) pone a prueba tres versiones incluidas en el repositorio con dos procesos de trabajo. Se ejecuta localmente en Linux o macOS con Python 3.11 o posterior y [uv](https://docs.astral.sh/uv/). No necesitas GPU ni clave de API, y tampoco hace falta descargar ningún modelo.

```sh
git clone https://github.com/vincentkoc/autoresearch-swarm.git
cd autoresearch-swarm
uv sync --locked --no-dev
uv run --no-sync research run benchmarks/code_opt.yaml --db .research/code_opt.sqlite
uv run --no-sync research status --db .research/code_opt.sqlite
```

Busca **`indexed-query`** en el primer puesto de la clasificación. La velocidad solo cuenta para la puntuación si se superan las ocho pruebas. Los tiempos varían según el equipo.

| Candidato | Pruebas superadas | Cambios |
| --- | --- | --- |
| `baseline` | 4/8 | Recorre todos los eventos en cada consulta. |
| `fix-edge-cases` | 8/8 | Corrige la gestión de los empates, la comparación de etiquetas y la comprobación del valor mínimo. |
| `indexed-query` | 8/8 | Conserva esas correcciones y crea un índice una sola vez para todas las consultas. |

Vuelve a ejecutar el mismo comando `research run` para reanudar la ejecución sin repetir los ensayos ya completados. Para ver el parche y comprobar si se puede aplicar **sin modificar tus archivos**, ejecuta:

```sh
uv run --no-sync research diff --db .research/code_opt.sqlite
uv run --no-sync research apply --db .research/code_opt.sqlite --dry-run
```

Si quitas `--dry-run`, el comando aplica el parche a tu árbol de trabajo. Revisa el parche antes de hacerlo. Este ejemplo es una prueba básica de funcionamiento. Para hacer una evaluación independiente con casos reservados, prueba la [campaña calibrada](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/run-a-campaign.md).

## Ejecuta tu propio experimento

- **Elige una carga de trabajo.** Empieza con los [ejemplos de uso de la CLI](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/cli-recipes.md) o compara las [pruebas de referencia](https://github.com/vincentkoc/autoresearch-swarm/blob/main/benchmarks/README.md) para código, clasificación y modelos de lenguaje.
- **Propón candidatos.** Aporta tus propios parches, usa las [habilidades de los agentes](https://github.com/vincentkoc/autoresearch-swarm/tree/main/skills) o configura un modelo local o alojado en un servidor. Los proveedores remotos pueden recibir tu código y cobrarte por el servicio. Ejecuta solo cargas de trabajo en las que confíes.
- **Sigue la ejecución.** Usa `research watch` para ver el progreso en tiempo real. La [guía de operaciones](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/operator-guide.md) explica los presupuestos, los reintentos y la evaluación. La [guía de diseño](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/design.md) describe cómo selecciona Swarm a los candidatos.
- **Conecta procesos de trabajo y agentes.** Usa la [API HTTP y las herramientas MCP](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/api.md) o pon en marcha un [servicio compartido](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/service-mode.md) para varios proyectos.

## Explora los resultados

En esta [campaña](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/campaign-view.md) simulada, cuatro modelos proponen cambios en el entrenamiento de un modelo de lenguaje basado en caracteres. El color de cada punto identifica al modelo que hizo la propuesta y se repite en la clasificación. Las puntuaciones ilustran la interfaz, no el rendimiento de los modelos.

GPT-5.4 · Claude Sonnet 4.6 · Gemini 3.1 Pro · DeepSeek V4 Flash

![Curva de pérdida de validación con un color por modelo y las cinco mejores configuraciones de entrenamiento](https://raw.githubusercontent.com/vincentkoc/autoresearch-swarm/main/docs/images/campaign-overview.png)

Explora el [grafo de experimentos](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/experiment-graph.md) con una [muestra de 600 registros](https://github.com/vincentkoc/autoresearch-swarm/tree/main/examples/graph_inventory).

## Desarrollo

```sh
uv run ruff check .
uv run ruff format --check .
uv run mypy src
uv run python -m pytest
```

[Cómo contribuir](https://github.com/vincentkoc/autoresearch-swarm/blob/main/CONTRIBUTING.md) · [Guía de publicación de versiones](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/releasing.md) · [Interfaz de Overprint](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/overprint-ui.md)

Proyecto inspirado en [autoresearch de Andrej Karpathy](https://github.com/karpathy/autoresearch). Implementación independiente con licencia MIT.
