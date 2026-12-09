"""Persistent JSON configuration and SQLite state store for VaultLink."""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import threading
from collections.abc import Iterator
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .paths import get_app_paths


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass
class AppConfig:
    install_path: str = ""
    proton_prefix: str = ""
    staging_dir: str = ""
    downloads_dir: str = ""
    deploy_method: str = "symlink"  # "symlink" | "hardlink" | "copy"
    lock_plugins_txt: bool = False
    normalize_case: bool = True
    nexus_api_key: str = ""
    nexus_user: dict[str, Any] = field(default_factory=dict)
    auto_deploy_on_change: bool = False
    watch_downloads_dir: str = ""
    port: int = 8476

    def effective_staging_dir(self) -> Path:
        if self.staging_dir:
            p = Path(self.staging_dir).expanduser()
            p.mkdir(parents=True, exist_ok=True)
            return p
        return get_app_paths()["staging_dir"]

    def effective_downloads_dir(self) -> Path:
        if self.downloads_dir:
            p = Path(self.downloads_dir).expanduser()
            p.mkdir(parents=True, exist_ok=True)
            return p
        return get_app_paths()["downloads_dir"]

    def to_public_dict(self) -> dict[str, Any]:
        """Serialize config without exposing raw API key or private account fields."""
        d = asdict(self)
        raw_key = d.pop("nexus_api_key", "")
        raw_user = d.get("nexus_user")
        if isinstance(raw_user, dict):
            d["nexus_user"] = {
                k: v
                for k, v in raw_user.items()
                if k not in ("key", "api_key", "email")
            }
        d["has_nexus_api_key"] = bool(raw_key)
        d["nexus_api_key_masked"] = (
            f"{raw_key[:4]}...{raw_key[-4:]}" if len(raw_key) >= 10 else ("***" if raw_key else "")
        )
        d["effective_staging_dir"] = str(self.effective_staging_dir())
        d["effective_downloads_dir"] = str(self.effective_downloads_dir())
        return d


class ConfigManager:
    def __init__(self, config_path: Path | None = None) -> None:
        self.path = config_path or get_app_paths()["config_file"]
        self._lock = threading.RLock()
        self._config = self._load()

    def _load(self) -> AppConfig:
        if not self.path.is_file():
            return AppConfig()
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            valid_fields = {f for f in AppConfig.__dataclass_fields__}
            filtered = {k: v for k, v in raw.items() if k in valid_fields}
            return AppConfig(**filtered)
        except (OSError, json.JSONDecodeError, TypeError):
            return AppConfig()

    def get(self) -> AppConfig:
        with self._lock:
            return AppConfig(**asdict(self._config))

    def save(self, cfg: AppConfig) -> AppConfig:
        with self._lock:
            self._config = cfg
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(asdict(cfg), indent=2), encoding="utf-8")
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            os.replace(tmp, self.path)
            return AppConfig(**asdict(self._config))

    def update(self, **kwargs: Any) -> AppConfig:
        with self._lock:
            data = asdict(self._config)
            for k, v in kwargs.items():
                if k in AppConfig.__dataclass_fields__:
                    data[k] = v
            return self.save(AppConfig(**data))


SCHEMA_SQL = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS mods (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    version TEXT NOT NULL DEFAULT '',
    author TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL DEFAULT '',
    nexus_mod_id INTEGER,
    nexus_file_id INTEGER,
    nexus_domain TEXT NOT NULL DEFAULT 'fallout4',
    category TEXT NOT NULL DEFAULT '',
    picture_url TEXT NOT NULL DEFAULT '',
    archive_path TEXT NOT NULL DEFAULT '',
    staging_path TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    priority INTEGER NOT NULL DEFAULT 0,
    installed_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    notes TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS mod_files (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    mod_id INTEGER NOT NULL REFERENCES mods(id) ON DELETE CASCADE,
    rel_path TEXT NOT NULL,
    norm_path TEXT NOT NULL,
    size INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_mod_files_mod_id ON mod_files(mod_id);
CREATE INDEX IF NOT EXISTS idx_mod_files_norm_path ON mod_files(norm_path);

CREATE TABLE IF NOT EXISTS deployed_files (
    norm_path TEXT PRIMARY KEY,
    target_rel_path TEXT NOT NULL,
    mod_id INTEGER NOT NULL REFERENCES mods(id) ON DELETE CASCADE,
    source_path TEXT NOT NULL,
    method TEXT NOT NULL,
    backup_path TEXT NOT NULL DEFAULT '',
    deployed_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS plugin_order (
    filename TEXT PRIMARY KEY,
    enabled INTEGER NOT NULL DEFAULT 1,
    load_index INTEGER NOT NULL DEFAULT 0,
    mod_id INTEGER
);

CREATE TABLE IF NOT EXISTS downloads (
    id TEXT PRIMARY KEY,
    nexus_mod_id INTEGER,
    nexus_file_id INTEGER,
    mod_name TEXT NOT NULL DEFAULT '',
    file_name TEXT NOT NULL DEFAULT '',
    url TEXT NOT NULL DEFAULT '',
    dest_path TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'queued',
    bytes_downloaded INTEGER NOT NULL DEFAULT 0,
    total_bytes INTEGER NOT NULL DEFAULT 0,
    error TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS file_overrides (
    norm_path TEXT PRIMARY KEY,
    mod_id INTEGER NOT NULL REFERENCES mods(id) ON DELETE CASCADE,
    updated_at TEXT NOT NULL
);
"""


class StateStore:
    """Thread-safe SQLite repository for installed mods, files, deployments, plugins, and downloads."""

    def __init__(self, db_path: Path | None = None) -> None:
        self.db_path = db_path or get_app_paths()["db_file"]
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._init_db()

    @contextlib.contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._lock:
            with self._connect() as conn:
                conn.executescript(SCHEMA_SQL)

    # ---------- Mods ----------

    def list_mods(self) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT m.*,
                       (SELECT COUNT(*) FROM mod_files mf WHERE mf.mod_id = m.id) AS file_count,
                       (SELECT COALESCE(SUM(size), 0) FROM mod_files mf WHERE mf.mod_id = m.id) AS total_size
                FROM mods m
                ORDER BY m.priority ASC, m.id ASC
                """
            ).fetchall()
            return [dict(r) for r in rows]

    def get_mod(self, mod_id: int) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM mods WHERE id = ?", (mod_id,)).fetchone()
            return dict(row) if row else None

    def create_mod(
        self,
        *,
        name: str,
        staging_path: str,
        version: str = "",
        author: str = "",
        summary: str = "",
        nexus_mod_id: int | None = None,
        nexus_file_id: int | None = None,
        nexus_domain: str = "fallout4",
        category: str = "",
        picture_url: str = "",
        archive_path: str = "",
        enabled: bool = True,
        notes: str = "",
        files: list[tuple[str, str, int]] | None = None,
    ) -> dict[str, Any]:
        now = utc_now()
        with self._lock, self._connect() as conn:
            max_prio = conn.execute("SELECT COALESCE(MAX(priority), -1) FROM mods").fetchone()[0]
            cur = conn.execute(
                """
                INSERT INTO mods (
                    name, version, author, summary, nexus_mod_id, nexus_file_id,
                    nexus_domain, category, picture_url, archive_path, staging_path,
                    enabled, priority, installed_at, updated_at, notes
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    name,
                    version,
                    author,
                    summary,
                    nexus_mod_id,
                    nexus_file_id,
                    nexus_domain,
                    category,
                    picture_url,
                    archive_path,
                    staging_path,
                    1 if enabled else 0,
                    max_prio + 1,
                    now,
                    now,
                    notes,
                ),
            )
            mod_id = int(cur.lastrowid)
            if files:
                conn.executemany(
                    "INSERT INTO mod_files (mod_id, rel_path, norm_path, size) VALUES (?, ?, ?, ?)",
                    [(mod_id, rel, norm, sz) for rel, norm, sz in files],
                )
            row = conn.execute("SELECT * FROM mods WHERE id = ?", (mod_id,)).fetchone()
            return dict(row)

    def update_mod(self, mod_id: int, **fields: Any) -> dict[str, Any] | None:
        allowed = {
            "name",
            "version",
            "author",
            "summary",
            "nexus_mod_id",
            "nexus_file_id",
            "category",
            "picture_url",
            "enabled",
            "priority",
            "notes",
            "staging_path",
            "archive_path",
        }
        updates = {k: v for k, v in fields.items() if k in allowed}
        if not updates:
            return self.get_mod(mod_id)
        if "enabled" in updates:
            updates["enabled"] = 1 if updates["enabled"] else 0
        updates["updated_at"] = utc_now()
        cols = ", ".join(f"{k} = ?" for k in updates)
        vals = list(updates.values()) + [mod_id]
        with self._lock, self._connect() as conn:
            conn.execute(f"UPDATE mods SET {cols} WHERE id = ?", vals)
            row = conn.execute("SELECT * FROM mods WHERE id = ?", (mod_id,)).fetchone()
            return dict(row) if row else None

    def set_mod_priorities(self, ordered_mod_ids: list[int]) -> None:
        now = utc_now()
        with self._lock, self._connect() as conn:
            for idx, mid in enumerate(ordered_mod_ids):
                conn.execute(
                    "UPDATE mods SET priority = ?, updated_at = ? WHERE id = ?",
                    (idx, now, mid),
                )

    def delete_mod(self, mod_id: int) -> bool:
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM mods WHERE id = ?", (mod_id,))
            return cur.rowcount > 0

    def set_mod_files(self, mod_id: int, files: list[tuple[str, str, int]]) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM mod_files WHERE mod_id = ?", (mod_id,))
            if files:
                conn.executemany(
                    "INSERT INTO mod_files (mod_id, rel_path, norm_path, size) VALUES (?, ?, ?, ?)",
                    [(mod_id, rel, norm, sz) for rel, norm, sz in files],
                )

    def get_mod_files(self, mod_id: int) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM mod_files WHERE mod_id = ? ORDER BY norm_path ASC", (mod_id,)
            ).fetchall()
            return [dict(r) for r in rows]

    def get_enabled_mod_files(self) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT mf.mod_id, mf.rel_path, mf.norm_path, mf.size,
                       m.name AS mod_name, m.priority, m.staging_path
                FROM mod_files mf
                JOIN mods m ON m.id = mf.mod_id
                WHERE m.enabled = 1
                ORDER BY m.priority ASC, m.id ASC
                """
            ).fetchall()
            return [dict(r) for r in rows]

    # ---------- Deployed Files ----------

    def list_deployed_files(self) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT * FROM deployed_files ORDER BY norm_path ASC").fetchall()
            return [dict(r) for r in rows]

    def replace_deployed_files(self, entries: list[dict[str, Any]]) -> None:
        now = utc_now()
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM deployed_files")
            if entries:
                conn.executemany(
                    """
                    INSERT INTO deployed_files (
                        norm_path, target_rel_path, mod_id, source_path, method, backup_path, deployed_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            e["norm_path"],
                            e["target_rel_path"],
                            e["mod_id"],
                            e["source_path"],
                            e["method"],
                            e.get("backup_path", ""),
                            e.get("deployed_at", now),
                        )
                        for e in entries
                    ],
                )

    # ---------- Plugins ----------

    def list_plugin_order(self) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM plugin_order ORDER BY load_index ASC, filename ASC"
            ).fetchall()
            return [dict(r) for r in rows]

    def save_plugin_order(self, plugins: list[dict[str, Any]]) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM plugin_order")
            if plugins:
                conn.executemany(
                    """
                    INSERT INTO plugin_order (filename, enabled, load_index, mod_id)
                    VALUES (?, ?, ?, ?)
                    """,
                    [
                        (
                            p["filename"],
                            1 if p.get("enabled", True) else 0,
                            idx,
                            p.get("mod_id"),
                        )
                        for idx, p in enumerate(plugins)
                    ],
                )

    # ---------- Downloads ----------

    def upsert_download(self, record: dict[str, Any]) -> dict[str, Any]:
        now = utc_now()
        with self._lock, self._connect() as conn:
            existing = conn.execute(
                "SELECT id, created_at FROM downloads WHERE id = ?", (record["id"],)
            ).fetchone()
            created_at = existing["created_at"] if existing else record.get("created_at", now)
            conn.execute(
                """
                INSERT OR REPLACE INTO downloads (
                    id, nexus_mod_id, nexus_file_id, mod_name, file_name, url,
                    dest_path, status, bytes_downloaded, total_bytes, error,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record["id"],
                    record.get("nexus_mod_id"),
                    record.get("nexus_file_id"),
                    record.get("mod_name", ""),
                    record.get("file_name", ""),
                    record.get("url", ""),
                    record.get("dest_path", ""),
                    record.get("status", "queued"),
                    int(record.get("bytes_downloaded", 0)),
                    int(record.get("total_bytes", 0)),
                    record.get("error", ""),
                    created_at,
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM downloads WHERE id = ?", (record["id"],)).fetchone()
            return dict(row)

    def list_downloads(self) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM downloads ORDER BY created_at DESC"
            ).fetchall()
            return [dict(r) for r in rows]

    def get_download(self, download_id: str) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM downloads WHERE id = ?", (download_id,)).fetchone()
            return dict(row) if row else None

    def delete_download(self, download_id: str) -> bool:
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM downloads WHERE id = ?", (download_id,))
            return cur.rowcount > 0

    # ---------- Per-File Conflict Overrides ----------

    def list_file_overrides(self) -> dict[str, int]:
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT norm_path, mod_id FROM file_overrides").fetchall()
            return {str(r["norm_path"]): int(r["mod_id"]) for r in rows}

    def set_file_override(self, norm_path: str, mod_id: int) -> None:
        key = norm_path.replace("\\", "/").lstrip("/").lower()
        now = utc_now()
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO file_overrides (norm_path, mod_id, updated_at) VALUES (?, ?, ?)",
                (key, int(mod_id), now),
            )

    def clear_file_override(self, norm_path: str) -> bool:
        key = norm_path.replace("\\", "/").lstrip("/").lower()
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM file_overrides WHERE norm_path = ?", (key,))
            return cur.rowcount > 0

    def clear_all_file_overrides(self) -> int:
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM file_overrides")
            return int(cur.rowcount)
