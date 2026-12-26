from __future__ import annotations

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

import pytest

from research_swarm.cli import main
from research_swarm.swarm.files import CampaignFiles


def test_upload_and_download_in_campaign_state(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    payload = tmp_path / "artifact.bin"
    payload.write_bytes(b"campaign-artifact-bytes")
    db = tmp_path / "campaign.sqlite"
    assert main(["artifact", "upload", str(payload), "--db", str(db)]) == 0
    ref = json.loads(capsys.readouterr().out)
    assert ref["size_bytes"] == len(b"campaign-artifact-bytes")
    with closing(sqlite3.connect(db)) as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='table'"
        ).fetchone() == (6,)
    restored = tmp_path / "restored.bin"
    assert main(["artifact", "download", ref["id"], str(restored), "--db", str(db)]) == 0
    downloaded = json.loads(capsys.readouterr().out)
    assert downloaded == ref
    assert restored.read_bytes() == b"campaign-artifact-bytes"


def test_concurrent_publication_and_verified_exclusive_download(tmp_path: Path) -> None:
    files = CampaignFiles(tmp_path / "queue.db")
    original = tmp_path / "result.txt"
    original.write_bytes(b"measured")
    with ThreadPoolExecutor(max_workers=4) as pool:
        refs = list(pool.map(files.put, [original] * 4))
    assert all(ref == refs[0] for ref in refs)
    ref = refs[0]
    with pytest.raises(FileExistsError):
        files.download(ref.id, original)
    assert original.read_bytes() == b"measured"
    (files.root / ref.id / "content").write_bytes(b"replaced")
    destination = tmp_path / "copy"
    with pytest.raises(ValueError, match="bytes"):
        files.download(ref.id, destination)
    assert not destination.exists()
    with pytest.raises(ValueError, match="bytes"):
        files.put(original)
