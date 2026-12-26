import json
import os
import subprocess
import sys

import pytest

from research_swarm.swarm import records
from research_swarm.swarm.canonical import record_digest
from research_swarm.swarm.records import ResourceRequirements, StageSpec, validate_stage_graph


def test_archived_project_stage_keeps_its_type_and_wire_identity() -> None:
    stage = StageSpec(
        id="train",
        kind="train",
        argv=("python", "train.py"),
        resources=ResourceRequirements(required_features=frozenset({"zeta", "alpha"})),
    )
    restored = records.StageSpec.model_validate_json(stage.model_dump_json())
    assert type(restored) is StageSpec
    assert type(restored.resources) is ResourceRequirements
    assert record_digest("research.stage-fixture", restored.model_dump(mode="json")) == (
        "sha256:ea7fabefc7148f1f4bc07b60e4b541db4dc478eeee1fab7ca3265577abfda8ac"
    )


def test_unordered_fields_have_stable_cross_process_hashes() -> None:
    resources = ResourceRequirements(
        required_features=frozenset({"alpha", "beta", "gamma", "delta", "epsilon"})
    )
    payload = resources.model_dump(mode="json")
    code = (
        "import json,sys; "
        "from research_swarm.swarm.records import ResourceRequirements; "
        "from research_swarm.swarm.canonical import record_digest; "
        "resource=ResourceRequirements.model_validate(json.load(sys.stdin)); "
        "print(record_digest('resource', resource.model_dump(mode='json')))"
    )
    outputs = [
        subprocess.run(
            [sys.executable, "-c", code],
            input=json.dumps(payload),
            text=True,
            capture_output=True,
            check=True,
            env={**os.environ, "PYTHONHASHSEED": seed},
        ).stdout.strip()
        for seed in ("1", "2", "3")
    ]
    assert len(set(outputs)) == 1


def test_serialization_schema_preserves_typed_properties() -> None:
    schema = ResourceRequirements.model_json_schema(mode="serialization")
    assert schema["properties"]["cpu_slots"]["type"] == "integer"
    assert schema["properties"]["required_features"]["items"]["type"] == "string"
    assert schema["properties"]["required_features"]["x-ordering"] == "canonical-json-bytes"


def test_graph_rejects_cycle_or_missing_dependency() -> None:
    first = StageSpec(id="a", kind="train", argv=("python",), dependencies=("b",))
    second = StageSpec(id="b", kind="train", argv=("python",), dependencies=("a",))
    with pytest.raises(ValueError, match="cycle"):
        validate_stage_graph((first, second))
    with pytest.raises(ValueError, match="Unknown"):
        validate_stage_graph((first,))
