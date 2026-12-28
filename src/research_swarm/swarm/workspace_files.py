"""Shared exclusions for task snapshots and per-attempt workspaces."""

WORKSPACE_IGNORED_NAMES = frozenset(
    {".git", ".venv", "node_modules", ".research", "__pycache__", ".openclaw"}
)
_LIVE_DB_SUFFIXES = (
    ".sqlite",
    ".sqlite-wal",
    ".sqlite-shm",
    ".sqlite-journal",
    ".sqlite3",
    ".sqlite3-wal",
    ".sqlite3-shm",
    ".sqlite3-journal",
    ".db",
    ".db-wal",
    ".db-shm",
    ".db-journal",
    ".wal",
    ".shm",
)


def is_live_database_file(name: str) -> bool:
    """Conservatively exclude database state rather than copying live bytes."""
    return name.lower().endswith(_LIVE_DB_SUFFIXES)
