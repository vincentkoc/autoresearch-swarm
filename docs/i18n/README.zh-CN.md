![水彩画：猫眼玻璃弹珠中交织着红、蓝、绿、金四色的丝带状花纹](https://raw.githubusercontent.com/vincentkoc/autoresearch-swarm/main/docs/images/autoresearch-swarm.jpg)

# Autoresearch Swarm

并行测试不同的代码改动、提示词或训练方案，看看哪一种在你选定的指标上表现最好。

[![PyPI 版本](https://img.shields.io/pypi/v/autoresearch-swarm.svg)](https://pypi.org/project/autoresearch-swarm/)
[![main 分支的持续集成状态](https://img.shields.io/github/actions/workflow/status/vincentkoc/autoresearch-swarm/ci.yml?branch=main&label=CI)](https://github.com/vincentkoc/autoresearch-swarm/actions/workflows/ci.yml)
[![MIT 许可证](https://img.shields.io/badge/license-MIT-blue.svg)](https://github.com/vincentkoc/autoresearch-swarm/blob/main/LICENSE)
[![赞助项目](https://img.shields.io/badge/Sponsor-30363d?logo=githubsponsors)](https://github.com/sponsors/vincentkoc)

[English](https://github.com/vincentkoc/autoresearch-swarm/blob/main/README.md) · **简体中文** · [日本語](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/i18n/README.ja.md) · [한국어](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/i18n/README.ko.md) · [Español](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/i18n/README.es.md) · [Français](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/i18n/README.fr.md) · [Deutsch](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/i18n/README.de.md) · [Русский](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/i18n/README.ru.md)

你来设定要优化的评分指标、试验次数上限和工作进程数。Swarm 会将所有候选方案和每次执行的记录都保存在 SQLite 中，失败的尝试也不例外。你可以中途恢复实验，从结果追溯到上游候选方案，也可以在应用最佳方案的补丁前先查看其内容。

## 在 CPU 上试一试

能否在不改变查询结果的前提下，让用 Python 编写的日志查询程序跑得更快？这个[示例](https://github.com/vincentkoc/autoresearch-swarm/blob/main/benchmarks/code_opt.yaml)用两个工作进程测试预先提供的三个版本。只要有 Python 3.11 或更高版本和 [uv](https://docs.astral.sh/uv/)，就能在 Linux 或 macOS 上本地运行。无需 GPU 或 API 密钥，也不用下载模型。

```sh
git clone https://github.com/vincentkoc/autoresearch-swarm.git
cd autoresearch-swarm
uv sync --locked --no-dev
uv run --no-sync research run benchmarks/code_opt.yaml --db .research/code_opt.sqlite
uv run --no-sync research status --db .research/code_opt.sqlite
```

看看排行榜首位是不是 **`indexed-query`**。只有通过全部 8 项测试，运行速度才会计入评分。实际耗时因机器而异。

| 候选方案 | 通过的测试数 | 改动说明 |
| --- | --- | --- |
| `baseline` | 4/8 | 每次查询都要扫描所有事件。 |
| `fix-edge-cases` | 8/8 | 修正时间戳相同时的处理逻辑、标签匹配和最小值判断。 |
| `indexed-query` | 8/8 | 保留上述修正，只构建一次索引，供所有查询复用。 |

再次执行相同的 `research run` 命令即可恢复实验，不会重复已完成的试验。要在**不修改文件**的情况下查看补丁并检查它能否应用，请运行：

```sh
uv run --no-sync research diff --db .research/code_opt.sqlite
uv run --no-sync research apply --db .research/code_opt.sqlite --dry-run
```

去掉 `--dry-run` 会将补丁写入工作树。请先审查补丁内容。这个示例只是一次冒烟测试。要用未参与搜索的预留用例单独验证结果，请试试[经过校准的实验流程](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/run-a-campaign.md)。

## 运行自己的实验

- **选择工作负载。** 可以从 [CLI 使用示例](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/cli-recipes.md)入手，也可以比较针对代码、分类任务和语言模型的[基准测试](https://github.com/vincentkoc/autoresearch-swarm/blob/main/benchmarks/README.md)。
- **提出候选方案。** 你可以自行提供补丁，使用[智能体技能](https://github.com/vincentkoc/autoresearch-swarm/tree/main/skills)，或配置本地或托管模型。使用远程服务时，代码可能会发送给服务商，也可能产生费用。请只运行你信任的工作负载。
- **跟踪实验进度。** 使用 `research watch` 实时查看进展。[运维指南](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/operator-guide.md)介绍了预算、重试和评估机制，[设计指南](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/design.md)解释了 Swarm 如何筛选候选方案。
- **连接工作进程和智能体。** 可以使用 [HTTP API 和 MCP 工具](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/api.md)，也可以为多个项目运行一个[共享服务](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/service-mode.md)。

## 查看实验结果

在这次[模拟实验](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/campaign-view.md)中，四个模型分别提出了调整字符级语言模型训练方案的建议。图中每个点的颜色代表提出该方案的模型，排行榜也使用相同的配色。分数仅用于演示界面，并不反映模型的实际性能。

GPT-5.4 · Claude Sonnet 4.6 · Gemini 3.1 Pro · DeepSeek V4 Flash

![验证损失图用四种颜色区分模型，右侧列出排名前五的训练方案](https://raw.githubusercontent.com/vincentkoc/autoresearch-swarm/main/docs/images/campaign-overview.png)

使用 [600 条样本记录](https://github.com/vincentkoc/autoresearch-swarm/tree/main/examples/graph_inventory)探索[实验关系图](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/experiment-graph.md)。

## 开发

```sh
uv run ruff check .
uv run ruff format --check .
uv run mypy src
uv run python -m pytest
```

[贡献指南](https://github.com/vincentkoc/autoresearch-swarm/blob/main/CONTRIBUTING.md) · [发布指南](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/releasing.md) · [Overprint 用户界面](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/overprint-ui.md)

本项目受 [Andrej Karpathy 的 autoresearch](https://github.com/karpathy/autoresearch) 启发，独立实现，采用 MIT 许可证。
