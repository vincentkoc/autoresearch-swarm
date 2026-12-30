"""Model-guided mutation of a finite categorical or gridded search space."""

from __future__ import annotations

import itertools
import math
import random
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from statistics import fmean
from uuid import uuid4

from research_swarm.swarm.interfaces import CampaignSpec, Candidate, Result
from research_swarm.swarm.operators.params import child


class FiniteMutation:
    """Fit regularized coordinate effects and explore poorly sampled levels.

    Balanced level coverage supplies the initial design. The predictor combines
    effects of each coordinate with effects shared by coordinates with the
    same domain, e.g. repeated stages of a pipeline.
    """

    name = "param-mutate"

    def __init__(
        self,
        spec: CampaignSpec,
        space: Mapping[str, Sequence[str]],
        *,
        name: str = "param-mutate",
    ) -> None:
        self.name = name
        self.spec = spec
        self.keys = tuple(space)
        self.domains = tuple(tuple(space[k]) for k in self.keys)
        if not self.keys or any(
            not values or len(set(values)) != len(values) for values in self.domains
        ):
            raise ValueError("expected distinct levels for every coordinate")
        self.rng = random.Random(spec.seed)
        self.data: dict[tuple[str, ...], list[float]] = defaultdict(list)
        self._rung_data = {spec.fidelity: self.data}
        self._observed_trials: set[str] = set()
        self._issued: set[tuple[str, ...]] = set()
        self._coverage: Counter[tuple[int, str]] = Counter()

    def _remember(self, point: tuple[str, ...]) -> None:
        if point not in self._issued:
            self._issued.add(point)
            self._coverage.update(self._features(point))

    def tell(self, result: Result) -> None:
        trial = result.attempt.trial
        if trial.campaign_id != self.spec.campaign_id:
            return
        self._observed_trials.add(trial.trial_id)
        params = trial.candidate.params
        if not all(
            params.get(key) in domain for key, domain in zip(self.keys, self.domains, strict=True)
        ):
            return
        point = tuple(params[key] for key in self.keys)
        self._remember(point)
        value = result.metrics.get(self.spec.metric)
        if result.status == "ok" and value is not None and math.isfinite(value):
            if trial.fidelity not in self._rung_data:
                self._rung_data[trial.fidelity] = defaultdict(list)
            self._rung_data[trial.fidelity][point].append(
                -value if self.spec.direction == "minimize" else value
            )

    def _features(self, point: tuple[str, ...]) -> Counter[tuple[int, str]]:
        features = Counter(enumerate(point))
        for value, domain in zip(point, self.domains, strict=True):
            if self.domains.count(domain) > 1:
                features[-1 - self.domains.index(domain), value] += 1
        return features

    def _fit(self, data: Mapping[tuple[str, ...], list[float]]) -> dict[tuple[int, str], float]:
        # Coordinate descent for ridge regression. Center and scale observed
        # scores so the exploration bonus is independent of objective units.
        values = [fmean(v) for v in data.values()]
        if len(set(values)) < 2:
            return {}
        avg = fmean(values)
        spread = max(values) - min(values)
        residual = [(v - avg) / spread for v in values]
        design: dict[tuple[int, str], list[tuple[int, int]]] = defaultdict(list)
        for i, point in enumerate(data):
            for feature, amount in self._features(point).items():
                design[feature].append((i, amount))
        weights: dict[tuple[int, str], float] = defaultdict(float)
        for _ in range(8):
            for feature, column in design.items():
                delta = (sum(residual[i] * x for i, x in column) - weights[feature]) / (
                    1 + sum(x * x for _, x in column)
                )
                weights[feature] += delta
                for i, x in column:
                    residual[i] -= delta * x
        return weights

    async def propose(
        self, spec: CampaignSpec, parents: Sequence[Candidate], k: int
    ) -> list[Candidate]:
        total = math.prod(map(len, self.domains))
        if total <= 2048:
            pool = list(itertools.product(*self.domains))
        else:
            pool = [tuple(self.rng.choice(domain) for domain in self.domains) for _ in range(512)]
            for parent in parents:
                if not all(key in parent.params for key in self.keys):
                    continue
                point = tuple(parent.params[key] for key in self.keys)
                pool.extend(
                    point[:i] + (v,) + point[i + 1 :]
                    for i, domain in enumerate(self.domains)
                    for v in domain[:64]
                )
        pool = list(dict.fromkeys(p for p in pool if p not in self._issued))
        # Alternate global moves with a local polish once half the evaluation
        # budget has been observed. This disentangles levels whose effects a
        # sparse factorial design could only estimate jointly.
        observed = len(self._observed_trials)
        if (
            self.data
            and spec.max_trials is not None
            and observed >= spec.max_trials / 2
            and observed % 2 == 0
        ):
            incumbent = max(self.data, key=lambda p: fmean(self.data[p]))
            nearby = [
                p for p in pool if sum(a != b for a, b in zip(p, incumbent, strict=True)) == 1
            ]
            if len(nearby) >= k:
                pool = nearby
        self.rng.shuffle(pool)
        # Screen and full-fit scores can differ in scale. Fit each rung separately
        # and weight its coordinate estimates by distinct recipes and fidelity.
        weighted_effects: dict[tuple[int, str], float] = defaultdict(float)
        total_weight = 0.0
        for fidelity, data in self._rung_data.items():
            model = self._fit(data)
            if model:
                weight = fidelity * len(data)
                total_weight += weight
                for feature, coefficient in model.items():
                    weighted_effects[feature] += weight * coefficient
        weights = {feature: value / total_weight for feature, value in weighted_effects.items()}
        batch = []
        for _ in range(min(k, len(pool))):

            def acquisition(point: tuple[str, ...]) -> float:
                features = self._features(point)
                estimate = sum(weights.get(f, 0.0) * x for f, x in features.items())
                # Diminishing information from repeating the same categorical
                # level within a recipe or across earlier experiments.
                bonus = sum(math.sqrt(x / (1 + self._coverage[f])) for f, x in features.items())
                return estimate + 0.8 * bonus / math.sqrt(len(self.keys))

            best = max(pool, key=acquisition)
            pool.remove(best)
            self._remember(best)
            params = dict(zip(self.keys, best, strict=True))
            if parents:

                def matches(parent: Candidate, mutation: dict[str, str] = params) -> int:
                    return sum(parent.params.get(key) == value for key, value in mutation.items())

                nearest = max(parents, key=matches)
                batch.append(child(nearest, self.name, params={**nearest.params, **params}))
            else:
                batch.append(Candidate(candidate_id=uuid4().hex, operator=self.name, params=params))
        return batch
