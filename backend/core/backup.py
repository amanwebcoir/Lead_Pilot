"""Safe, non-destructive database backup helpers.

SQLite backups use SQLite's online backup API. Restores always target a new
file; replacing an active database is intentionally unsupported.
"""

from __future__ import annotations

import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy.engine import Engine

_maintenance_lock = threading.Lock()


def _sqlite_database_path(engine: Engine) -> Path:
    if engine.dialect.name != "sqlite" or not engine.url.database or engine.url.database == ":memory:":
        raise ValueError("Online backup is supported only for file-backed SQLite databases.")
    return Path(engine.url.database).expanduser().resolve()


def verify_sqlite_backup(path: str | Path) -> dict:
    backup_path = Path(path).expanduser().resolve()
    if not backup_path.is_file():
        return {"valid": False, "error": "Backup file does not exist."}
    try:
        with sqlite3.connect(f"file:{backup_path.as_posix()}?mode=ro", uri=True) as connection:
            result = connection.execute("PRAGMA integrity_check").fetchone()
            tables = connection.execute(
                "SELECT COUNT(*) FROM sqlite_master WHERE type='table'"
            ).fetchone()[0]
        valid = bool(result and result[0] == "ok" and tables > 0)
        return {"valid": valid, "integrity": result[0] if result else "no result", "table_count": tables}
    except sqlite3.Error as exc:
        return {"valid": False, "error": str(exc)}


def create_sqlite_backup(engine: Engine, backup_dir: str | Path) -> dict:
    source_path = _sqlite_database_path(engine)
    if not source_path.is_file():
        raise FileNotFoundError("The configured SQLite database file does not exist.")
    target_dir = Path(backup_dir).expanduser().resolve()
    target_dir.mkdir(parents=True, exist_ok=True)
    if not _maintenance_lock.acquire(blocking=False):
        raise RuntimeError("Another database maintenance operation is in progress.")
    target_path = None
    try:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        target_path = target_dir / f"leadpilot-{stamp}.sqlite3"
        if target_path == source_path or target_path.exists():
            raise FileExistsError("Refusing to overwrite the active database or an existing backup.")
        with sqlite3.connect(source_path) as source, sqlite3.connect(target_path) as target:
            source.backup(target)
        verification = verify_sqlite_backup(target_path)
        if not verification["valid"]:
            target_path.unlink(missing_ok=True)
            raise RuntimeError("Backup verification failed; invalid backup was removed.")
        return {
            "created": True,
            "path": str(target_path),
            "size_bytes": target_path.stat().st_size,
            "verification": verification,
        }
    finally:
        _maintenance_lock.release()


def restore_sqlite_backup_to_new_file(backup_path: str | Path, destination: str | Path, engine: Engine) -> dict:
    """Verify a backup and restore it only to a new, non-active file."""
    source = Path(backup_path).expanduser().resolve()
    target = Path(destination).expanduser().resolve()
    if target == _sqlite_database_path(engine):
        raise ValueError("Restore to the active database is prohibited.")
    if target.exists():
        raise FileExistsError("Restore destination already exists; refusing to overwrite it.")
    verification = verify_sqlite_backup(source)
    if not verification["valid"]:
        raise ValueError("Backup failed integrity verification.")
    target.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(source) as backup, sqlite3.connect(target) as restored:
        backup.backup(restored)
    restored_check = verify_sqlite_backup(target)
    if not restored_check["valid"]:
        target.unlink(missing_ok=True)
        raise RuntimeError("Restored file failed integrity verification.")
    return {"restored": True, "path": str(target), "verification": restored_check}


def backup_status(engine: Engine, backup_dir: str | Path) -> dict:
    if engine.dialect.name != "sqlite":
        return {
            "supported": False,
            "dialect": engine.dialect.name,
            "message": "For PostgreSQL, use pg_dump with the deployment secret manager and store the dump off-host.",
        }
    directory = Path(backup_dir).expanduser().resolve()
    backups = []
    if directory.is_dir():
        for path in sorted(directory.glob("leadpilot-*.sqlite3"), key=lambda item: item.stat().st_mtime, reverse=True)[:50]:
            checked = verify_sqlite_backup(path)
            backups.append({"name": path.name, "size_bytes": path.stat().st_size, **checked})
    return {"supported": True, "dialect": "sqlite", "backups": backups}
