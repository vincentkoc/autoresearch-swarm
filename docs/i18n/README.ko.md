![빨강, 파랑, 초록, 금빛 리본 무늬가 들어간 고양이 눈 모양의 유리구슬을 그린 수채화](https://raw.githubusercontent.com/vincentkoc/autoresearch-swarm/main/docs/images/autoresearch-swarm.jpg)

# Autoresearch Swarm

코드 변경안, 프롬프트, 학습 레시피를 병렬로 테스트하고, 선택한 지표에서 어떤 후보가 가장 좋은 결과를 내는지 확인하세요.

[![PyPI 버전](https://img.shields.io/pypi/v/autoresearch-swarm.svg)](https://pypi.org/project/autoresearch-swarm/)
[![main 브랜치의 CI 상태](https://img.shields.io/github/actions/workflow/status/vincentkoc/autoresearch-swarm/ci.yml?branch=main&label=CI)](https://github.com/vincentkoc/autoresearch-swarm/actions/workflows/ci.yml)
[![MIT 라이선스](https://img.shields.io/badge/license-MIT-blue.svg)](https://github.com/vincentkoc/autoresearch-swarm/blob/main/LICENSE)
[![후원하기](https://img.shields.io/badge/Sponsor-30363d?logo=githubsponsors)](https://github.com/sponsors/vincentkoc)

[English](https://github.com/vincentkoc/autoresearch-swarm/blob/main/README.md) · [简体中文](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/i18n/README.zh-CN.md) · [日本語](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/i18n/README.ja.md) · **한국어** · [Español](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/i18n/README.es.md) · [Français](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/i18n/README.fr.md) · [Deutsch](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/i18n/README.de.md) · [Русский](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/i18n/README.ru.md)

최적화할 지표와 최대 실험 횟수, 워커 수를 설정하세요. Swarm은 실패한 시도까지 포함해 모든 후보와 실행 시도를 SQLite에 기록합니다. 중단한 실험을 재개하고, 결과가 어떤 부모 후보에서 비롯됐는지 추적하고, 가장 좋은 성적을 낸 패치를 적용하기 전에 검토할 수 있습니다.

## CPU에서 시작하기

조회 결과는 그대로 유지하면서 Python으로 작성한 로그 조회 코드를 더 빠르게 만들 수 있을까요? 이 [예제](https://github.com/vincentkoc/autoresearch-swarm/blob/main/benchmarks/code_opt.yaml)에서는 워커 두 개로 미리 준비된 세 가지 버전을 테스트합니다. Python 3.11 이상과 [uv](https://docs.astral.sh/uv/)가 있으면 Linux 또는 macOS에서 로컬로 실행할 수 있습니다. GPU나 API 키가 필요 없고 모델을 다운로드할 필요도 없습니다.

```sh
git clone https://github.com/vincentkoc/autoresearch-swarm.git
cd autoresearch-swarm
uv sync --locked --no-dev
uv run --no-sync research run benchmarks/code_opt.yaml --db .research/code_opt.sqlite
uv run --no-sync research status --db .research/code_opt.sqlite
```

순위표 맨 위에 **`indexed-query`**가 있는지 확인하세요. 여덟 가지 테스트를 모두 통과해야만 실행 속도가 점수에 반영됩니다. 실행 시간은 컴퓨터마다 다릅니다.

| 후보 | 통과한 테스트 수 | 변경 내용 |
| --- | --- | --- |
| `baseline` | 4/8 | 쿼리마다 모든 이벤트를 훑습니다. |
| `fix-edge-cases` | 8/8 | 타임스탬프가 같은 이벤트를 처리하고 태그와 최솟값을 검사할 때 발생하는 오류를 수정합니다. |
| `indexed-query` | 8/8 | 위 수정 사항을 유지하고 모든 쿼리에서 사용할 인덱스를 한 번만 만듭니다. |

같은 `research run` 명령을 다시 실행하면 이미 끝난 실험은 건너뛰고 나머지 실험을 이어서 진행합니다. **파일을 수정하지 않고** 패치를 살펴보고 적용 가능한지 확인하려면 다음 명령을 실행하세요.

```sh
uv run --no-sync research diff --db .research/code_opt.sqlite
uv run --no-sync research apply --db .research/code_opt.sqlite --dry-run
```

`--dry-run`을 빼면 패치가 작업 트리에 실제로 적용됩니다. 먼저 패치를 검토하세요. 이 예제는 기본 동작만 확인하는 스모크 테스트입니다. 탐색에 사용하지 않고 따로 남겨 둔 사례로 결과를 검증하려면 [평가 기준을 사전에 보정하는 캠페인](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/run-a-campaign.md)을 실행해 보세요.

## 직접 실험하기

- **워크로드를 선택하세요.** [CLI 사용 예시](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/cli-recipes.md)로 시작하거나 코드, 분류, 언어 모델용 [벤치마크](https://github.com/vincentkoc/autoresearch-swarm/blob/main/benchmarks/README.md)를 비교해 보세요.
- **후보를 제안하세요.** 패치를 직접 제공하거나 [에이전트 스킬](https://github.com/vincentkoc/autoresearch-swarm/tree/main/skills)을 사용하거나 로컬 모델 또는 호스팅 모델을 설정하세요. 원격 서비스를 사용하면 코드가 서비스 제공업체에 전송되고 요금이 부과될 수 있습니다. 신뢰할 수 있는 워크로드만 실행하세요.
- **진행 상황을 확인하세요.** `research watch`로 실시간 업데이트를 확인할 수 있습니다. [운영 가이드](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/operator-guide.md)에서는 예산, 재시도, 평가를 다룹니다. [설계 가이드](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/design.md)에서는 Swarm이 후보를 선택하는 방식을 설명합니다.
- **워커와 에이전트를 연결하세요.** [HTTP API와 MCP 도구](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/api.md)를 사용하거나 여러 프로젝트가 함께 쓰는 [공유 서비스](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/service-mode.md)를 실행하세요.

## 결과 살펴보기

이 모의 [캠페인](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/campaign-view.md)에서는 모델 네 개가 문자 단위 언어 모델의 학습 방법을 개선할 방안을 제안합니다. 각 점의 색은 제안한 모델을 나타내며 순위표에서도 같은 색을 사용합니다. 점수는 화면 설명용 예시로, 실제 모델 성능을 나타내지 않습니다.

GPT-5.4 · Claude Sonnet 4.6 · Gemini 3.1 Pro · DeepSeek V4 Flash

![네 모델을 색으로 구분한 검증 손실 그래프와 상위 5개 학습 레시피](https://raw.githubusercontent.com/vincentkoc/autoresearch-swarm/main/docs/images/campaign-overview.png)

[샘플 데이터 600건](https://github.com/vincentkoc/autoresearch-swarm/tree/main/examples/graph_inventory)으로 [실험 그래프](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/experiment-graph.md)를 살펴보세요.

## 개발

```sh
uv run ruff check .
uv run ruff format --check .
uv run mypy src
uv run python -m pytest
```

[기여 방법](https://github.com/vincentkoc/autoresearch-swarm/blob/main/CONTRIBUTING.md) · [릴리스 가이드](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/releasing.md) · [Overprint 사용자 인터페이스](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/overprint-ui.md)

[Andrej Karpathy의 autoresearch](https://github.com/karpathy/autoresearch)에서 영감을 받아 독립적으로 구현한 프로젝트입니다. MIT 라이선스로 배포합니다.
