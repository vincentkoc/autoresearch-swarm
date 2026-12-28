"""Immutable, traversal-safe workspace staging and provenance for service mode."""

from __future__ import annotations

import errno
import hashlib
import io
import json
import os
import re
import shutil
import stat
import subprocess
import tarfile
import time
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from typing import Any

from research_swarm.service.config import ProjectProfile, RunnerProfile, validate_campaign_id
from research_swarm.swarm.diff import validate_relative_path
from research_swarm.swarm.private_files import private_state_directory, sync_directory
from research_swarm.swarm.workspace_files import WORKSPACE_IGNORED_NAMES as _IGNORED_NAMES
from research_swarm.swarm.workspace_files import is_live_database_file as _is_live_db_file

_GIT_SHA_RE = re.compile(r"^[0-9a-f]{7,64}$")
_SHA256_REV_RE = re.compile(r"^sha256:([0-9a-f]{64})$")
_MAX_ARCHIVE_STREAM_BYTES = 2 * 1024 * 1024 * 1024


def _git_env(repo: Path) -> dict[str, str]:
    base_env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "LC_ALL": "C"}
    return {
        **base_env,
        "GIT_CEILING_DIRECTORIES": str(repo.parent),
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
    }


def _is_git_repo(workspace: Path) -> bool:
    git_entry = workspace / ".git"
    return git_entry.exists() or git_entry.is_symlink()


def _validate_revision_string(revision: str | None) -> None:
    if revision is None:
        return
    if (
        not revision
        or len(revision) > 128
        or any(ch.isspace() or ord(ch) < 32 for ch in revision)
        or ".." in revision
        or "/" in revision
        or "\\" in revision
        or revision.startswith("-")
    ):
        raise ValueError(f"Invalid revision specifier: {revision!r}")


def _manifest_digest(entries: list[tuple[str, int, str]]) -> str:
    hasher = hashlib.sha256()
    for rel_path, size, digest in sorted(entries):
        hasher.update(rel_path.encode("utf-8"))
        hasher.update(b"\0")
        hasher.update(str(size).encode("ascii"))
        hasher.update(b"\0")
        hasher.update(digest.encode("ascii"))
        hasher.update(b"\n")
    return hasher.hexdigest()


def _make_tree_readonly(root: Path) -> None:
    for current, dirs, files in os.walk(root, topdown=False, followlinks=False):
        base = Path(current)
        for name in files:
            os.chmod(base / name, 0o444)
        for name in dirs:
            os.chmod(base / name, 0o555)
    os.chmod(root, 0o555)


def _remove_tree(root: Path) -> None:
    if not root.exists():
        return
    for current, dirs, files in os.walk(root, topdown=True, followlinks=False):
        base = Path(current)
        os.chmod(base, 0o700)
        for name in dirs:
            target = base / name
            if not target.is_symlink():
                os.chmod(target, 0o700)
        for name in files:
            target = base / name
            if not target.is_symlink():
                os.chmod(target, 0o600)
    shutil.rmtree(root)


def _write_staged_file(dest_root: Path, rel_path: str, data: bytes) -> tuple[str, int, str]:
    parts = PurePosixPath(rel_path).parts
    parent = dest_root
    for part in parts[:-1]:
        parent = parent / part
        if parent.is_symlink():
            raise ValueError(f"Unsafe symlink destination component in {rel_path!r}")
        parent.mkdir(mode=0o700, exist_ok=True)
    target = parent / parts[-1]
    digest = hashlib.sha256(data).hexdigest()
    descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    return rel_path, len(data), digest


def _validate_rel_parts(raw_path: str) -> str:
    cleaned = raw_path
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    cleaned = cleaned.rstrip("/")
    normalized = validate_relative_path(cleaned)
    parts = PurePosixPath(normalized).parts
    if any(part in {".", ".."} for part in parts):
        raise ValueError(f"Unsafe source path: {raw_path!r}")
    return normalized


def _stage_git_commit(
    workspace: Path,
    dest_root: Path,
    revision: str | None,
    *,
    require_pinned: bool,
    max_files: int,
    max_bytes: int,
) -> tuple[str, list[tuple[str, int, str]], int]:
    _validate_revision_string(revision)
    if revision is None:
        if require_pinned:
            raise ValueError("A pinned git commit SHA revision is required for this project")
        target_ref = "HEAD"
    else:
        if require_pinned and not _GIT_SHA_RE.fullmatch(revision):
            raise ValueError("Pinned git revision must be a lowercase hexadecimal commit SHA")
        target_ref = revision
    env = _git_env(workspace)
    rev_proc = subprocess.run(
        ["git", "rev-parse", "--verify", f"{target_ref}^{{commit}}"],
        cwd=workspace,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )
    if rev_proc.returncode != 0:
        raise ValueError(f"Unknown or invalid git revision {target_ref!r}")
    commit_sha = rev_proc.stdout.strip()
    if not _GIT_SHA_RE.fullmatch(commit_sha):
        raise ValueError("Resolved git commit SHA is invalid")

    archive_proc = subprocess.run(
        ["git", "archive", "--format=tar", commit_sha],
        cwd=workspace,
        env=env,
        capture_output=True,
        check=False,
        timeout=60,
    )
    if archive_proc.returncode != 0:
        raise ValueError("Failed to archive pinned git revision")
    if len(archive_proc.stdout) > min(_MAX_ARCHIVE_STREAM_BYTES, max_bytes * 2 + 1024 * 1024):
        raise ValueError("Staged git archive exceeds configured size limit")

    entries: list[tuple[str, int, str]] = []
    seen_paths: set[str] = set()
    total_bytes = 0
    excluded_db = 0
    with tarfile.open(fileobj=io.BytesIO(archive_proc.stdout), mode="r:") as archive:
        for member in archive.getmembers():
            raw_name = member.name
            if raw_name in ("", ".", "./"):
                continue
            rel = _validate_rel_parts(raw_name)
            parts = PurePosixPath(rel).parts
            if any(part in _IGNORED_NAMES for part in parts):
                continue
            if member.isdir():
                target_dir = dest_root.joinpath(*parts)
                target_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
                continue
            if _is_live_db_file(parts[-1]):
                excluded_db += 1
                continue
            if not member.isreg() or member.issym() or member.islnk():
                raise ValueError(f"Unsafe archive entry (non-regular file or link): {rel!r}")
            if rel in seen_paths:
                raise ValueError(f"Duplicate path in git archive: {rel!r}")
            seen_paths.add(rel)
            if len(entries) + 1 > max_files:
                raise ValueError(f"Workspace exceeds max_staging_files limit ({max_files})")
            total_bytes += member.size
            if total_bytes > max_bytes:
                raise ValueError(f"Workspace exceeds max_staging_bytes limit ({max_bytes})")
            extracted = archive.extractfile(member)
            if extracted is None:
                raise ValueError(f"Cannot read archive entry {rel!r}")
            data = extracted.read(max_bytes + 1)
            if len(data) != member.size:
                raise ValueError(f"Archive entry size mismatch for {rel!r}")
            entries.append(_write_staged_file(dest_root, rel, data))
    return commit_sha, entries, excluded_db


def _walk_directory_safe(
    dir_fd: int,
    prefix: tuple[str, ...],
    dest_root: Path,
    *,
    entries: list[tuple[str, int, str]],
    total_bytes: list[int],
    excluded_db: list[int],
    max_files: int,
    max_bytes: int,
) -> None:
    with os.scandir(dir_fd) as iterator:
        names = sorted(iterator, key=lambda item: item.name)
    for item in names:
        name = item.name
        if name in _IGNORED_NAMES:
            continue
        rel_parts = (*prefix, name)
        rel = _validate_rel_parts("/".join(rel_parts))
        info = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        mode = info.st_mode
        if stat.S_ISLNK(mode):
            raise ValueError(f"Unsafe symlink in workspace source: {rel!r}")
        if stat.S_ISDIR(mode):
            sub_fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dir_fd)
            try:
                (dest_root.joinpath(*rel_parts)).mkdir(mode=0o700, parents=True, exist_ok=True)
                _walk_directory_safe(
                    sub_fd,
                    rel_parts,
                    dest_root,
                    entries=entries,
                    total_bytes=total_bytes,
                    excluded_db=excluded_db,
                    max_files=max_files,
                    max_bytes=max_bytes,
                )
            finally:
                os.close(sub_fd)
            continue
        if _is_live_db_file(name):
            excluded_db[0] += 1
            continue
        if not stat.S_ISREG(mode) or info.st_nlink != 1:
            raise ValueError(f"Unsafe source entry (non-regular or hardlinked file): {rel!r}")
        if len(entries) + 1 > max_files:
            raise ValueError(f"Workspace exceeds max_staging_files limit ({max_files})")
        total_bytes[0] += info.st_size
        if total_bytes[0] > max_bytes:
            raise ValueError(f"Workspace exceeds max_staging_bytes limit ({max_bytes})")
        file_fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
        try:
            file_info = os.fstat(file_fd)
            if not stat.S_ISREG(file_info.st_mode) or file_info.st_nlink != 1:
                raise ValueError(f"Unsafe source entry changed during staging: {rel!r}")
            with os.fdopen(file_fd, "rb") as stream:
                file_fd = -1
                data = stream.read(max_bytes + 1)
        finally:
            if file_fd >= 0:
                os.close(file_fd)
        if len(data) > max_bytes:
            raise ValueError(f"Workspace exceeds max_staging_bytes limit ({max_bytes})")
        entries.append(_write_staged_file(dest_root, rel, data))


def _stage_directory(
    workspace: Path,
    dest_root: Path,
    revision: str | None,
    *,
    require_pinned: bool,
    max_files: int,
    max_bytes: int,
) -> tuple[str, list[tuple[str, int, str]], int]:
    expected_digest: str | None = None
    if revision is not None:
        match = _SHA256_REV_RE.fullmatch(revision)
        if match is None:
            raise ValueError(
                "Directory workspace revision must be 'sha256:<64 lowercase hex digits>'"
            )
        expected_digest = match.group(1)
    elif require_pinned:
        raise ValueError("A pinned revision ('sha256:<digest>') is required for this project")

    entries: list[tuple[str, int, str]] = []
    total_bytes = [0]
    excluded_db = [0]
    root_fd = os.open(workspace, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        _walk_directory_safe(
            root_fd,
            (),
            dest_root,
            entries=entries,
            total_bytes=total_bytes,
            excluded_db=excluded_db,
            max_files=max_files,
            max_bytes=max_bytes,
        )
    finally:
        os.close(root_fd)

    digest = _manifest_digest(entries)
    if expected_digest is not None and digest != expected_digest:
        raise ValueError(
            f"Workspace content digest {digest} does not match pinned revision {expected_digest}"
        )
    return f"sha256:{digest}", entries, excluded_db[0]


def _verify_snapshot(snapshot_dir: Path, expected_digest: str) -> dict[str, Any]:
    manifest_path = snapshot_dir / "manifest.json"
    if not manifest_path.is_file() or manifest_path.is_symlink():
        raise ValueError("Staged snapshot is missing manifest.json")
    manifest: dict[str, Any] = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("manifest_digest") != expected_digest:
        raise ValueError("Staged snapshot manifest digest mismatch")
    files_dir = snapshot_dir / "files"
    if not files_dir.is_dir() or files_dir.is_symlink():
        raise ValueError("Staged snapshot is missing files directory")
    return manifest


def _copy_snapshot_to_workspace(files_dir: Path, workspace_dir: Path) -> None:
    """Materialize a private writable copy without symlinks or write-through."""
    if workspace_dir.exists():
        _remove_tree(workspace_dir)
    workspace_dir.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with TemporaryDirectory(dir=workspace_dir.parent, prefix=".workspace-tmp-") as tmp:
        staged = Path(tmp) / "workspace"
        staged.mkdir(mode=0o700)
        for current, dirs, files in os.walk(files_dir, topdown=True, followlinks=False):
            rel = Path(current).relative_to(files_dir)
            target_dir = staged / rel
            target_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            for name in dirs:
                src_dir = Path(current) / name
                if src_dir.is_symlink():
                    raise ValueError("Staged snapshot unexpectedly contains a symlink")
            for name in files:
                src_file = Path(current) / name
                if src_file.is_symlink():
                    raise ValueError("Staged snapshot unexpectedly contains a symlink")
                dst_file = target_dir / name
                with src_file.open("rb") as src, dst_file.open("xb") as dst:
                    shutil.copyfileobj(src, dst)
                    dst.flush()
                    os.fsync(dst.fileno())
                os.chmod(dst_file, 0o600)
        staged.rename(workspace_dir)
        sync_directory(workspace_dir.parent)


def stage_campaign_workspace(
    state_dir: Path,
    project: ProjectProfile,
    runner: RunnerProfile,
    campaign_id: str,
    revision: str | None,
) -> tuple[Path, Path, dict[str, Any]]:
    """Stage immutable provenance snapshot and isolated writable campaign workspace.

    Returns (snapshot_dir, workspace_dir, public_provenance_dict).
    Never mutates the approved project workspace or copies live SQLite/WAL/SHM files.
    """
    validate_campaign_id(campaign_id)
    workspace = project.workspace.resolve(strict=True)
    if not workspace.is_dir():
        raise ValueError("Approved project workspace is unavailable")

    is_git = _is_git_repo(workspace)
    if project.require_git and not is_git:
        raise ValueError("Project requires a git repository workspace")
    source_kind = "git" if is_git else "directory"

    staged_root = state_dir / "staged" / project.project_id
    campaign_root = state_dir / "campaigns" / project.project_id / campaign_id
    with private_state_directory(state_dir):
        staged_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        campaign_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        with TemporaryDirectory(dir=staged_root, prefix=".stage-tmp-") as tmp:
            temp_snapshot = Path(tmp) / "snapshot"
            files_dir = temp_snapshot / "files"
            files_dir.mkdir(mode=0o700, parents=True)
            if is_git:
                resolved_revision, entries, excluded_db = _stage_git_commit(
                    workspace,
                    files_dir,
                    revision,
                    require_pinned=project.require_pinned_revision,
                    max_files=runner.max_staging_files,
                    max_bytes=runner.max_staging_bytes,
                )
            else:
                resolved_revision, entries, excluded_db = _stage_directory(
                    workspace,
                    files_dir,
                    revision,
                    require_pinned=project.require_pinned_revision,
                    max_files=runner.max_staging_files,
                    max_bytes=runner.max_staging_bytes,
                )
            if not entries:
                raise ValueError("Staged workspace contains no regular source files")
            digest = _manifest_digest(entries)
            total_bytes = sum(size for _, size, _ in entries)
            manifest: dict[str, Any] = {
                "project_id": project.project_id,
                "source_kind": source_kind,
                "requested_revision": revision,
                "resolved_revision": resolved_revision,
                "manifest_digest": digest,
                "file_count": len(entries),
                "total_bytes": total_bytes,
                "excluded_db_files": excluded_db,
                "staged_at": time.time(),
            }
            manifest_path = temp_snapshot / "manifest.json"
            manifest_path.write_text(
                json.dumps(manifest, sort_keys=True, separators=(",", ":")),
                encoding="utf-8",
            )
            os.chmod(manifest_path, 0o444)
            _make_tree_readonly(files_dir)
            snapshot_dir = staged_root / digest
            if snapshot_dir.exists():
                _remove_tree(temp_snapshot)
                _verify_snapshot(snapshot_dir, digest)
            else:
                try:
                    temp_snapshot.rename(snapshot_dir)
                    sync_directory(staged_root)
                except OSError as exc:
                    _remove_tree(temp_snapshot)
                    if (
                        exc.errno not in (errno.EEXIST, errno.ENOTEMPTY, errno.EACCES)
                        or not snapshot_dir.is_dir()
                    ):
                        raise
                    _verify_snapshot(snapshot_dir, digest)
                else:
                    os.chmod(snapshot_dir, 0o555)

        workspace_dir = campaign_root / "workspace"
        _copy_snapshot_to_workspace(snapshot_dir / "files", workspace_dir)
    return snapshot_dir, workspace_dir, manifest


def git_commit_tree(repo: Path, commit: str) -> str:
    """Return the tree object of a pinned commit in a local git repository."""
    _validate_revision_string(commit)
    if not _GIT_SHA_RE.fullmatch(commit):
        raise ValueError("Pinned git revision must be a lowercase hexadecimal commit SHA")
    resolved: list[str] = []
    for kind in ("commit", "tree"):
        proc = subprocess.run(
            ["git", "rev-parse", "--verify", "--quiet", f"{commit}^{{{kind}}}"],
            cwd=repo,
            env=_git_env(repo),
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )
        resolved.append(proc.stdout.strip() if proc.returncode == 0 else "")
    if resolved[0] != commit:
        raise ValueError(f"Commit {commit} is not present in {repo}")
    if not _GIT_SHA_RE.fullmatch(resolved[1]):
        raise ValueError("Resolved git tree is invalid")
    return resolved[1]


def export_git_revision(
    repo: Path, destination: Path, commit: str, *, max_files: int, max_bytes: int
) -> str:
    """Extract one pinned commit of a local clone with the service staging rules.

    Returns the manifest digest of the extracted files. The clone's working tree,
    index and untracked files are never read, so a worker's checkout state cannot
    change what a trial runs.
    """
    if not _GIT_SHA_RE.fullmatch(commit):
        raise ValueError("Pinned git revision must be a lowercase hexadecimal commit SHA")
    destination.mkdir(mode=0o700)
    resolved, entries, _ = _stage_git_commit(
        repo, destination, commit, require_pinned=True, max_files=max_files, max_bytes=max_bytes
    )
    if resolved != commit or not entries:
        raise ValueError(f"Commit {commit} could not be exported from {repo}")
    return _manifest_digest(entries)
