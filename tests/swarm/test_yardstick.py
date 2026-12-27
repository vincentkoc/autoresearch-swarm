"""Tests for the proxy yardstick fidelity correlation gate."""

from __future__ import annotations

import json
import math

import pytest
from pydantic import ValidationError

from research_swarm.swarm.yardstick import (
    FidelityReport,
    PairedObservation,
    YardstickConfig,
    YardstickGate,
    average_ranks,
    detect_proxy_gaming,
    kendall_tau,
    rank_inversion_stats,
    spearman_correlation,
    top_k_agreement,
)


class TestRankStatistics:
    def test_average_ranks_handles_ties(self) -> None:
        assert average_ranks([10.0, 20.0, 20.0, 30.0]) == [1.0, 2.5, 2.5, 4.0]
        assert average_ranks([5.0, 5.0, 5.0]) == [2.0, 2.0, 2.0]
        assert average_ranks([]) == []

    def test_spearman_monotonic_inverted_and_ties(self) -> None:
        assert spearman_correlation(
            [1.0, 2.0, 3.0, 4.0], [10.0, 20.0, 30.0, 40.0]
        ) == pytest.approx(1.0)
        assert spearman_correlation(
            [1.0, 2.0, 3.0, 4.0], [40.0, 30.0, 20.0, 10.0]
        ) == pytest.approx(-1.0)
        # Tied ranks: rx = [1, 2.5, 2.5, 4], ry = [1, 2, 3, 4]
        # cov = (-1.5)(-1.5) + 0 + 0 + (1.5)(1.5) = 4.5
        # var_x = 4.5, var_y = 5.0 -> rho = 4.5 / sqrt(22.5) = sqrt(0.9)
        rho = spearman_correlation([1.0, 2.0, 2.0, 3.0], [1.0, 2.0, 3.0, 4.0])
        assert rho == pytest.approx(math.sqrt(0.9))

    def test_spearman_returns_none_for_short_or_constant(self) -> None:
        assert spearman_correlation([1.0], [1.0]) is None
        assert spearman_correlation([1.0, 1.0, 1.0], [1.0, 2.0, 3.0]) is None
        assert spearman_correlation([1.0, 2.0, 3.0], [5.0, 5.0, 5.0]) is None

    def test_kendall_tau_concordant_discordant_and_ties(self) -> None:
        assert kendall_tau([1.0, 2.0, 3.0, 4.0], [2.0, 4.0, 6.0, 8.0]) == pytest.approx(1.0)
        assert kendall_tau([1.0, 2.0, 3.0, 4.0], [8.0, 6.0, 4.0, 2.0]) == pytest.approx(-1.0)
        # Ties in x: [1, 2, 2, 3] vs [1, 2, 3, 4] -> c=5, d=0, tx=1, ty=0 -> 5 / sqrt(6*5)
        tau = kendall_tau([1.0, 2.0, 2.0, 3.0], [1.0, 2.0, 3.0, 4.0])
        assert tau == pytest.approx(5.0 / math.sqrt(30.0))
        assert kendall_tau([1.0, 1.0, 1.0], [1.0, 2.0, 3.0]) is None

    def test_rank_inversions_and_length_mismatch(self) -> None:
        inversions, total_pairs, rate = rank_inversion_stats(
            [1.0, 2.0, 3.0, 4.0], [1.0, 3.0, 2.0, 4.0]
        )
        assert inversions == 1
        assert total_pairs == 6
        assert rate == pytest.approx(1.0 / 6.0)

        with pytest.raises(ValueError, match="equal length"):
            spearman_correlation([1.0, 2.0], [1.0])
        with pytest.raises(ValueError, match="finite"):
            spearman_correlation([1.0, float("nan")], [1.0, 2.0])

    def test_top_k_agreement_directions(self) -> None:
        obs = [
            PairedObservation(candidate_id="c1", proxy_score=1.0, truth_score=1.0),
            PairedObservation(candidate_id="c2", proxy_score=2.0, truth_score=2.0),
            PairedObservation(candidate_id="c3", proxy_score=3.0, truth_score=4.0),
            PairedObservation(candidate_id="c4", proxy_score=4.0, truth_score=3.0),
        ]
        assert top_k_agreement(obs, k=2, direction="maximize") == pytest.approx(1.0)
        assert top_k_agreement(obs, k=2, direction="minimize") == pytest.approx(1.0)
        assert top_k_agreement(obs, k=1, direction="maximize") == pytest.approx(0.0)
        assert top_k_agreement(obs, k=1, direction="minimize") == pytest.approx(1.0)


class TestYardstickGate:
    def test_insufficient_samples_until_min_samples_reached(self) -> None:
        gate = YardstickGate(YardstickConfig(min_samples=4))
        for idx in range(3):
            report = gate.record_truth(
                f"c{idx}", truth_score=float(idx + 1), proxy_score=float(idx + 1)
            )
            assert report.status == "insufficient_samples"
            assert report.sample_count == idx + 1
        report = gate.record_truth("c3", truth_score=4.0, proxy_score=4.0)
        assert report.status == "healthy"
        assert report.spearman == pytest.approx(1.0)

    def test_healthy_monotonic_proxy_maximize(self) -> None:
        gate = YardstickGate(YardstickConfig(direction="maximize", min_samples=5, top_k=3))
        pairs = [
            ("base", 1.0, 10.0),
            ("v1", 1.5, 14.0),
            ("v2", 2.0, 19.0),
            ("v3", 2.8, 25.0),
            ("v4", 3.4, 31.0),
        ]
        report: FidelityReport | None = None
        for cid, proxy, truth in pairs:
            report = gate.record_truth(cid, truth_score=truth, proxy_score=proxy)
        assert report is not None
        assert report.status == "healthy"
        assert report.spearman == pytest.approx(1.0)
        assert report.kendall == pytest.approx(1.0)
        assert report.top_k_agreement == pytest.approx(1.0)
        assert report.inversions == 0
        assert report.inversion_rate == 0.0
        assert report.best_proxy_candidate_id == "v4"
        assert report.best_truth_candidate_id == "v4"
        assert report.warnings == ()

    def test_healthy_monotonic_proxy_minimize(self) -> None:
        gate = YardstickGate(YardstickConfig(direction="minimize", min_samples=5, top_k=2))
        pairs = [
            ("base", 10.0, 100.0),
            ("v1", 8.5, 82.0),
            ("v2", 6.2, 65.0),
            ("v3", 4.1, 40.0),
            ("v4", 2.5, 24.0),
        ]
        for cid, proxy, truth in pairs:
            report = gate.record_truth(cid, truth_score=truth, proxy_score=proxy)
        assert report.status == "healthy"
        assert report.spearman == pytest.approx(1.0)
        assert report.kendall == pytest.approx(1.0)
        assert report.top_k_agreement == pytest.approx(1.0)
        assert report.best_proxy_candidate_id == "v4"
        assert report.best_truth_candidate_id == "v4"

    def test_inverted_gaming_proxy_detection_maximize(self) -> None:
        gate = YardstickGate(YardstickConfig(direction="maximize", min_samples=5))
        pairs = [
            ("base", 1.0, 1.0),
            ("g1", 1.5, 0.9),
            ("g2", 2.0, 0.8),
            ("g3", 2.5, 0.7),
            ("g4", 3.0, 0.5),
        ]
        for cid, proxy, truth in pairs:
            report = gate.record_truth(cid, truth_score=truth, proxy_score=proxy)
        assert report.status == "gaming_suspected"
        assert report.spearman == pytest.approx(-1.0)
        assert report.kendall == pytest.approx(-1.0)
        assert "g4" in report.gaming_candidates
        assert len(report.warnings) >= 1

    def test_flat_truth_proxy_gaming_detection(self) -> None:
        gate = YardstickGate(YardstickConfig(direction="maximize", min_samples=5))
        for idx, proxy in enumerate([1.0, 1.3, 1.8, 2.4, 3.2]):
            report = gate.record_truth(f"c{idx}", truth_score=1.0, proxy_score=proxy)
        assert report.status == "gaming_suspected"
        assert report.spearman is None
        assert any(
            "flat" in warning.lower() or "proxy best" in warning.lower()
            for warning in report.warnings
        )

    def test_gaming_detection_minimize_direction(self) -> None:
        gate = YardstickGate(YardstickConfig(direction="minimize", min_samples=5))
        # Proxy latency drops sharply while real latency gets worse
        pairs = [
            ("base", 10.0, 10.0),
            ("c1", 8.0, 11.0),
            ("c2", 6.0, 12.5),
            ("c3", 4.0, 14.0),
            ("c4", 2.0, 16.0),
        ]
        for cid, proxy, truth in pairs:
            report = gate.record_truth(cid, truth_score=truth, proxy_score=proxy)
        assert report.status == "gaming_suspected"
        assert "c4" in report.gaming_candidates
        assert report.best_proxy_candidate_id == "c4"
        assert report.best_truth_candidate_id == "base"

    def test_drift_detection_low_spearman_without_gaming(self) -> None:
        gate = YardstickGate(
            YardstickConfig(
                direction="maximize",
                min_samples=6,
                min_spearman=0.75,
                max_rank_inversion_rate=0.40,
            )
        )
        # Best proxy candidate improves truth over baseline (2.1 > 1.0), so not gaming,
        # but noisy ordering drops Spearman to 0.60 < 0.75.
        pairs = [
            ("base", 1.0, 1.0),
            ("c1", 1.2, 2.0),
            ("c2", 1.5, 1.1),
            ("c3", 1.8, 2.2),
            ("c4", 2.0, 1.5),
            ("c5", 2.5, 2.1),
        ]
        for cid, proxy, truth in pairs:
            report = gate.record_truth(cid, truth_score=truth, proxy_score=proxy)
        assert report.status == "drifted"
        assert report.spearman is not None
        assert report.spearman < 0.75
        assert any("Spearman" in warning for warning in report.warnings)

    def test_drift_detection_via_rank_inversion_rate(self) -> None:
        gate = YardstickGate(
            YardstickConfig(
                direction="maximize",
                min_samples=5,
                min_spearman=0.5,
                max_rank_inversion_rate=0.05,
            )
        )
        # Single adjacent swap gives 1/10 = 0.10 inversion rate > 0.05 while Spearman = 0.9
        pairs = [
            ("base", 1.0, 1.0),
            ("c1", 2.0, 3.0),
            ("c2", 3.0, 2.0),
            ("c3", 4.0, 4.0),
            ("c4", 5.0, 5.0),
        ]
        for cid, proxy, truth in pairs:
            report = gate.record_truth(cid, truth_score=truth, proxy_score=proxy)
        assert report.status == "drifted"
        assert report.inversions == 1
        assert report.inversion_rate == pytest.approx(0.1)
        assert any("inversion rate" in warning.lower() for warning in report.warnings)

    def test_audit_cadence_and_new_best_triggers_maximize(self) -> None:
        gate = YardstickGate(
            YardstickConfig(direction="maximize", audit_every_n=4, audit_on_new_best=True)
        )
        # 1: first eval is new best -> True
        assert gate.should_audit("c1", 1.0) is True
        # 2: worse than 1.0, not periodic -> False
        assert gate.should_audit("c2", 0.8) is False
        # 3: new best -> True
        assert gate.should_audit("c3", 1.5) is True
        # 4: worse than 1.5, but periodic (4 % 4 == 0) -> True
        assert gate.should_audit("c4", 1.2) is True
        # 5: tie with best is not strictly better -> False
        assert gate.should_audit("c5", 1.5) is False
        assert gate.proxy_eval_count == 5
        assert gate.best_proxy_candidate_id == "c3"

    def test_audit_cadence_only_when_audit_on_new_best_disabled(self) -> None:
        gate = YardstickGate(
            YardstickConfig(direction="minimize", audit_every_n=3, audit_on_new_best=False)
        )
        decisions = [
            gate.should_audit("c1", 10.0),
            gate.should_audit("c2", 5.0),
            gate.should_audit("c3", 2.0),
            gate.should_audit("c4", 1.0),
            gate.should_audit("c5", 0.5),
            gate.should_audit("c6", 0.2),
        ]
        assert decisions == [False, False, True, False, False, True]
        assert gate.best_proxy_score == 0.2

    def test_record_truth_uses_cached_proxy_and_merges_metadata(self) -> None:
        gate = YardstickGate(YardstickConfig(min_samples=2))
        assert gate.should_audit("c1", 1.2, metadata={"tier": "proxy"}) is True
        report = gate.record_truth("c1", 10.0, metadata={"tier_truth": "full"})
        assert report.sample_count == 1
        assert gate.observations[0].proxy_score == 1.2
        assert gate.observations[0].metadata == {"tier": "proxy", "tier_truth": "full"}

        with pytest.raises(ValueError, match="No proxy score recorded"):
            gate.record_truth("unknown", 5.0)

    def test_checkpoint_json_roundtrip_preserves_state_and_cadence(self) -> None:
        gate = YardstickGate(
            YardstickConfig(
                direction="maximize", min_samples=3, audit_every_n=3, audit_on_new_best=True
            )
        )
        assert gate.should_audit("base", 1.0, metadata={"step": 0}) is True
        gate.record_truth("base", 1.0)
        assert gate.should_audit("c1", 0.9) is False
        assert gate.should_audit("c2", 1.8) is True
        gate.record_truth("c2", 1.9)
        assert gate.should_audit("c3", 1.4) is False

        payload = gate.to_json(indent=2)
        restored = YardstickGate.from_json(payload)

        assert restored.report().to_dict() == gate.report().to_dict()
        assert restored.proxy_eval_count == 4
        assert restored.best_proxy_score == 1.8
        assert restored.best_proxy_candidate_id == "c2"

        # Next eval is #5 (not periodic, worse than 1.8) -> False
        assert restored.should_audit("c4", 1.7) is False
        # Eval #6 is periodic (6 % 3 == 0) -> True
        assert restored.should_audit("c5", 1.6) is True
        final_report = restored.record_truth("c5", 1.5)
        assert final_report.status == "healthy"
        assert json.loads(final_report.to_json())["status"] == "healthy"

    def test_detect_proxy_gaming_helper_flags_outlier_hacker(self) -> None:
        obs = [
            PairedObservation(candidate_id="base", proxy_score=1.0, truth_score=1.0),
            PairedObservation(candidate_id="good", proxy_score=1.5, truth_score=1.5),
            PairedObservation(candidate_id="hacker", proxy_score=5.0, truth_score=0.4),
        ]
        suspected, flagged, warnings = detect_proxy_gaming(obs, direction="maximize")
        assert suspected is True
        assert flagged == ("hacker",)
        assert len(warnings) >= 1

    def test_config_validation_rejects_extra_and_invalid_fields(self) -> None:
        with pytest.raises(ValidationError):
            YardstickConfig(min_samples=1)
        with pytest.raises(ValidationError):
            YardstickConfig(min_spearman=1.5)
        with pytest.raises(ValidationError):
            YardstickConfig.model_validate({"unknown_field": 1})
