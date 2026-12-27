"""Campaign-scoped artifact listing, verification and streaming retrieval."""

from __future__ import annotations

import json
import os
import stat
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from uuid import NAMESPACE_URL, uuid5

from pydantic import TypeAdapter

from research_swarm.swarm.canonical import hash_stream
from research_swarm.swarm.private_files import SourceReader
from research_swarm.swarm.records import ID, ArtifactRef
from research_swarm.swarm.report import CampaignReader

_CHUNK_SIZE = 64 * 1024


def _files_root(campaign_db: Path) -> Path:
    return campaign_db.with_name(campaign_db.name + ".files")


def _load_ref(reader: SourceReader, identifier: str) -> ArtifactRef:
    with reader.open(f"{identifier}/reference.json") as metadata:
        ref = ArtifactRef.model_validate_json(metadata.read(4096))
    if ref.id != identifier or str(uuid5(NAMESPACE_URL, ref.digest)) != identifier:
        raise ValueError("Stored artifact reference does not match its content address")
    return ref


def list_campaign_artifacts(campaign_db: Path) -> list[dict[str, Any]]:
    """List verified content-addressed artifacts belonging strictly to one campaign DB."""
    root = _files_root(campaign_db)
    if not root.exists():
        return []
    items: list[dict[str, Any]] = []
    id_adapter = TypeAdapter(ID)
    with SourceReader(root) as reader:
        assert reader.descriptor is not None
        with os.scandir(reader.descriptor) as entries:
            names = sorted(entry.name for entry in entries)
        for name in names:
            try:
                id_adapter.validate_python(name)
                ref = _load_ref(reader, name)
            except (ValueError, OSError):
                continue
            items.append(ref.model_dump(mode="json"))
    return items


def open_campaign_artifact(campaign_db: Path, artifact_id: str) -> tuple[ArtifactRef, Path]:
    """Validate artifact identity and containment inside this campaign's .files directory."""
    TypeAdapter(ID).validate_python(artifact_id)
    root = _files_root(campaign_db)
    if not root.is_dir():
        raise FileNotFoundError(artifact_id)
    with SourceReader(root) as reader:
        ref = _load_ref(reader, artifact_id)
        with reader.open(f"{artifact_id}/content") as stream:
            digest, size = hash_stream(stream)
        if digest != ref.digest or size != ref.size_bytes:
            raise ValueError("Stored artifact bytes do not match their reference")
    content_path = root / artifact_id / "content"
    info = os.lstat(content_path)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("Stored artifact content must be a private regular file")
    return ref, content_path


def stream_artifact(content_path: Path, expected_size: int) -> Iterator[bytes]:
    """Stream verified regular artifact bytes in bounded chunks."""
    fd = os.open(content_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    sent = 0
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("Stored artifact content must be a private regular file")
        while chunk := stream.read(_CHUNK_SIZE):
            sent += len(chunk)
            if sent > expected_size:
                raise ValueError("Stored artifact size changed during download")
            yield chunk
    if sent != expected_size:
        raise ValueError("Stored artifact size mismatch during download")


def build_campaign_result(record: dict[str, Any], campaign_db: Path) -> dict[str, Any]:
    """Build a safe, scoped result payload including selected candidate and artifacts."""
    provenance = json.loads(record["provenance_json"])
    summary = json.loads(record["summary_json"]) if record.get("summary_json") else None
    selected: dict[str, Any] | None = None
    budget: dict[str, Any] | None = None
    if campaign_db.is_file():
        reader = CampaignReader(campaign_db)
        budget = reader.budget(record["campaign_id"])
        snap = reader.snapshot(record["campaign_id"])
        rec_sel = snap.get("recorded_selection")
        if isinstance(rec_sel, dict):
            selected = dict(rec_sel)
        sel_trial_id = record.get("selected_trial_id") or (
            rec_sel.get("trial_id") if isinstance(rec_sel, dict) else None
        )
        if sel_trial_id:
            trials_payload = reader.trials(record["campaign_id"], limit=25, q=sel_trial_id)
            for item in trials_payload.get("trials", []):
                if item.get("trial_id") == sel_trial_id:
                    selected = {
                        **(selected or {}),
                        "trial_id": sel_trial_id,
                        "candidate_id": item.get("candidate_id"),
                        "candidate_alias": item.get("candidate_alias"),
                        "candidate": item.get("candidate"),
                        "seed": item.get("seed"),
                        "fidelity": item.get("fidelity"),
                        "score": item.get("score"),
                        "status": item.get("status"),
                    }
                    break
    return {
        "project_id": record["project_id"],
        "campaign_id": record["campaign_id"],
        "runner_id": record["runner_id"],
        "desired_state": record["desired_state"],
        "runtime_state": record["runtime_state"],
        "generation": record["generation"],
        "reason": record.get("reason"),
        "error": record.get("error"),
        "selected": selected,
        "summary": summary,
        "budget": budget,
        "provenance": provenance,
        "artifacts": list_campaign_artifacts(campaign_db) if campaign_db.is_file() else [],
    }
