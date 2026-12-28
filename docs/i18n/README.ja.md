![赤、青、緑、金色のリボン模様が入ったキャッツアイのガラス玉を描いた水彩画](https://raw.githubusercontent.com/vincentkoc/autoresearch-swarm/main/docs/images/autoresearch-swarm.jpg)

# Autoresearch Swarm

コードの変更案、プロンプト、学習レシピを並列で試し、指定した指標でどの案が最もよい結果を出すかを比較できます。

[![PyPI のバージョン](https://img.shields.io/pypi/v/autoresearch-swarm.svg)](https://pypi.org/project/autoresearch-swarm/)
[![main ブランチの CI 状況](https://img.shields.io/github/actions/workflow/status/vincentkoc/autoresearch-swarm/ci.yml?branch=main&label=CI)](https://github.com/vincentkoc/autoresearch-swarm/actions/workflows/ci.yml)
[![MIT ライセンス](https://img.shields.io/badge/license-MIT-blue.svg)](https://github.com/vincentkoc/autoresearch-swarm/blob/main/LICENSE)
[![スポンサーになる](https://img.shields.io/badge/Sponsor-30363d?logo=githubsponsors)](https://github.com/sponsors/vincentkoc)

[English](https://github.com/vincentkoc/autoresearch-swarm/blob/main/README.md) · [简体中文](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/i18n/README.zh-CN.md) · **日本語** · [한국어](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/i18n/README.ko.md) · [Español](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/i18n/README.es.md) · [Français](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/i18n/README.fr.md) · [Deutsch](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/i18n/README.de.md) · [Русский](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/i18n/README.ru.md)

最適化するスコア、試行回数の上限、ワーカー数を指定します。Swarm はすべての候補と、失敗も含めた各回の実行記録を SQLite に保存します。実験を途中から再開したり、結果から親候補をたどったり、最もよい成績を収めたパッチを適用前に確認したりできます。

## CPU で試す

Python で書いたログ検索処理を、検索結果を変えずに高速化できるでしょうか。この[例](https://github.com/vincentkoc/autoresearch-swarm/blob/main/benchmarks/code_opt.yaml)では、用意された 3 つの実装を 2 つのワーカーでテストします。Python 3.11 以降と [uv](https://docs.astral.sh/uv/) があれば、Linux または macOS 上でローカルに実行できます。GPU もモデルのダウンロードも API キーも必要ありません。

```sh
git clone https://github.com/vincentkoc/autoresearch-swarm.git
cd autoresearch-swarm
uv sync --locked --no-dev
uv run --no-sync research run benchmarks/code_opt.yaml --db .research/code_opt.sqlite
uv run --no-sync research status --db .research/code_opt.sqlite
```

ランキングの先頭に **`indexed-query`** があるか確認してください。速度がスコアに反映されるのは、8 件のテストすべてに合格した場合だけです。実行時間はマシンによって異なります。

| 候補 | 合格したテスト数 | 変更内容 |
| --- | --- | --- |
| `baseline` | 4/8 | クエリごとにすべてのイベントを走査します。 |
| `fix-edge-cases` | 8/8 | タイムスタンプが同じ場合の処理、タグの照合、最小値の判定を修正します。 |
| `indexed-query` | 8/8 | 上記の修正を維持し、すべてのクエリで使うインデックスを一度だけ作成します。 |

同じ `research run` コマンドをもう一度実行すると、完了済みの試行を繰り返さずに実験を再開できます。**ファイルを変更せずに**パッチの内容を確認し、適用できるかどうかを調べるには、次のコマンドを実行します。

```sh
uv run --no-sync research diff --db .research/code_opt.sqlite
uv run --no-sync research apply --db .research/code_opt.sqlite --dry-run
```

`--dry-run` を外すと、作業ツリーにパッチが適用されます。必ず先に内容を確認してください。この例は動作確認用のスモークテストです。探索に使わずに取っておいたテストケースで別途検証するには、[キャリブレーション付きのキャンペーン](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/run-a-campaign.md)を試してください。

## 自分で実験を行う

- **ワークロードを選ぶ。** [CLI の使用例](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/cli-recipes.md)から始めるか、コード、分類、言語モデルを対象とした[ベンチマーク](https://github.com/vincentkoc/autoresearch-swarm/blob/main/benchmarks/README.md)を比較してみてください。
- **候補を提案する。** 自分でパッチを用意するほか、[エージェントスキル](https://github.com/vincentkoc/autoresearch-swarm/tree/main/skills)を使ったり、ローカルまたはホスティングサービス上のモデルを設定したりできます。外部サービスを使うと、プロバイダーにコードが送信されたり、料金が発生したりする場合があります。信頼できるワークロードだけを実行してください。
- **進捗を確認する。** `research watch` で実行状況をリアルタイムに確認できます。予算、再試行、評価については[運用ガイド](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/operator-guide.md)を、Swarm が候補を選ぶ仕組みについては[設計ガイド](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/design.md)を参照してください。
- **ワーカーとエージェントを接続する。** [HTTP API と MCP ツール](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/api.md)を使うか、複数のプロジェクトで利用できる[共有サービス](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/service-mode.md)を起動します。

## 結果を詳しく見る

この[キャンペーン](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/campaign-view.md)は、4 つのモデルが文字単位の言語モデルの学習方法を提案する様子をシミュレートしたものです。各点の色は提案元のモデルを表し、ランキングでも同じ色を使っています。スコアは画面の説明用で、モデルの実際の性能を示すものではありません。

GPT-5.4 · Claude Sonnet 4.6 · Gemini 3.1 Pro · DeepSeek V4 Flash

![4 つのモデルを色分けした検証損失のグラフと上位 5 件の学習レシピ](https://raw.githubusercontent.com/vincentkoc/autoresearch-swarm/main/docs/images/campaign-overview.png)

[600 件のサンプルデータ](https://github.com/vincentkoc/autoresearch-swarm/tree/main/examples/graph_inventory)で[実験グラフ](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/experiment-graph.md)を確認できます。

## 開発

```sh
uv run ruff check .
uv run ruff format --check .
uv run mypy src
uv run python -m pytest
```

[貢献ガイド](https://github.com/vincentkoc/autoresearch-swarm/blob/main/CONTRIBUTING.md) · [リリースガイド](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/releasing.md) · [Overprint のユーザーインターフェース](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/overprint-ui.md)

[Andrej Karpathy 氏の autoresearch](https://github.com/karpathy/autoresearch) に着想を得て独自に実装し、MIT ライセンスで公開しています。
