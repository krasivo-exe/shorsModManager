"""Persistent JSON configuration and SQLite state store for VaultLink."""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import sqlite3
import subprocess
import threading
from collections.abc import Iterator
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .games import DEFAULT_GAME_ID, GAMES, game_spec_to_dict, get_game
from .paths import get_app_paths, get_game_paths

PER_GAME_FIELDS: tuple[str, ...] = (
    "install_path",
    "proton_prefix",
    "staging_dir",
    "downloads_dir",
    "deploy_method",
    "lock_plugins_txt",
    "normalize_case",
    "auto_deploy_on_change",
    "watch_downloads_dir",
)

GLOBAL_FIELDS: tuple[str, ...] = (
    "nexus_api_key",
    "nexus_api_key_storage",
    "nexus_user",
    "port",
)

_KEYRING_ATTRS: tuple[str, ...] = ("application", "vaultlink", "key", "nexus_api_key")
_KEYRING_UNAVAILABLE_SESSION: bool = False


def _keyring_enabled() -> bool:
    flag = os.environ.get("F04MM_USE_KEYRING", "").strip().lower()
    if flag in ("0", "false", "no", "off"):
        return False
    if flag in ("1", "true", "yes", "on"):
        return True
    if _KEYRING_UNAVAILABLE_SESSION:
        return False
    # Avoid touching the host OS keyring during isolated test runs or headless sessions without D-Bus
    if os.environ.get("F04MM_CONFIG_DIR"):
        return False
    if not os.environ.get("DBUS_SESSION_BUS_ADDRESS"):
        return False
    return True


def _keyring_store_api_key(api_key: str) -> bool:
    global _KEYRING_UNAVAILABLE_SESSION
    secret_tool = shutil.which("secret-tool")
    if not secret_tool or not api_key:
        return False
    try:
        proc = subprocess.run(
            [secret_tool, "store", "--label=VaultLink Nexus Mods API Key", *_KEYRING_ATTRS],
            input=api_key,
            text=True,
            capture_output=True,
            timeout=5,
            check=False,
        )
        if proc.returncode != 0:
            _KEYRING_UNAVAILABLE_SESSION = True
            return False
        return True
    except (OSError, subprocess.SubprocessError):
        _KEYRING_UNAVAILABLE_SESSION = True
        return False


def _keyring_load_api_key() -> str | None:
    global _KEYRING_UNAVAILABLE_SESSION
    secret_tool = shutil.which("secret-tool")
    if not secret_tool:
        return None
    try:
        proc = subprocess.run(
            [secret_tool, "lookup", *_KEYRING_ATTRS],
            text=True,
            capture_output=True,
            timeout=5,
            check=False,
        )
        if proc.returncode == 0:
            val = proc.stdout.strip()
            return val or None
        return None
    except subprocess.TimeoutExpired:
        _KEYRING_UNAVAILABLE_SESSION = True
        return None
    except (OSError, subprocess.SubprocessError):
        return None


def _keyring_clear_api_key() -> None:
    secret_tool = shutil.which("secret-tool")
    if not secret_tool:
        return
    try:
        subprocess.run(
            [secret_tool, "clear", *_KEYRING_ATTRS],
            text=True,
            capture_output=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        pass


def _default_game_profile() -> dict[str, Any]:
    return {
        "install_path": "",
        "proton_prefix": "",
        "staging_dir": "",
        "downloads_dir": "",
        "deploy_method": "symlink",
        "lock_plugins_txt": False,
        "normalize_case": True,
        "auto_deploy_on_change": False,
        "watch_downloads_dir": "",
    }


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
    nexus_api_key_storage: str = "none"  # "keyring" | "config_file" | "none"
    nexus_user: dict[str, Any] = field(default_factory=dict)
    auto_deploy_on_change: bool = False
    watch_downloads_dir: str = ""
    port: int = 8476
    active_game: str = DEFAULT_GAME_ID
    games: dict[str, dict[str, Any]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        try:
            self.active_game = get_game(self.active_game).id
        except ValueError:
            self.active_game = DEFAULT_GAME_ID
        if not isinstance(self.games, dict):
            self.games = {}
        # Ensure active game profile is always synchronized with top-level fields
        active_prof = dict(_default_game_profile())
        existing = self.games.get(self.active_game)
        if isinstance(existing, dict):
            for k in PER_GAME_FIELDS:
                if k in existing:
                    active_prof[k] = existing[k]
        # Top-level non-default values override an empty profile (e.g. direct AppConfig(install_path=...))
        defaults = _default_game_profile()
        for k in PER_GAME_FIELDS:
            cur = getattr(self, k)
            if cur != defaults[k] or k not in (existing or {}):
                active_prof[k] = cur
            else:
                setattr(self, k, active_prof[k])
        self.games[self.active_game] = active_prof

    def effective_staging_dir(self) -> Path:
        if self.staging_dir:
            p = Path(self.staging_dir).expanduser()
            p.mkdir(parents=True, exist_ok=True)
            return p
        return get_game_paths(self.active_game)["staging_dir"]

    def effective_downloads_dir(self) -> Path:
        if self.downloads_dir:
            p = Path(self.downloads_dir).expanduser()
            p.mkdir(parents=True, exist_ok=True)
            return p
        return get_game_paths(self.active_game)["downloads_dir"]

    def effective_backups_dir(self) -> Path:
        return get_game_paths(self.active_game)["backups_dir"]

    def for_game(self, game_id: str) -> AppConfig:
        """Return an AppConfig hydrated with the stored profile for `game_id`."""
        gid = get_game(game_id).id
        prof = dict(_default_game_profile())
        stored = self.games.get(gid)
        if isinstance(stored, dict):
            for k in PER_GAME_FIELDS:
                if k in stored:
                    prof[k] = stored[k]
        games_copy = {k: dict(v) for k, v in self.games.items() if isinstance(v, dict)}
        games_copy[gid] = dict(prof)
        return AppConfig(
            **prof,
            nexus_api_key=self.nexus_api_key,
            nexus_api_key_storage=self.nexus_api_key_storage,
            nexus_user=dict(self.nexus_user),
            port=self.port,
            active_game=gid,
            games=games_copy,
        )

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
        d["game"] = game_spec_to_dict(get_game(self.active_game))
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
            if not isinstance(raw, dict):
                return AppConfig()
            active_game = raw.get("active_game") or DEFAULT_GAME_ID
            try:
                active_game = get_game(str(active_game)).id
            except ValueError:
                active_game = DEFAULT_GAME_ID

            raw_games = raw.get("games")
            games: dict[str, dict[str, Any]] = {}
            if isinstance(raw_games, dict):
                for gid, prof in raw_games.items():
                    if gid in GAMES and isinstance(prof, dict):
                        clean = dict(_default_game_profile())
                        for k in PER_GAME_FIELDS:
                            if k in prof:
                                clean[k] = prof[k]
                        games[gid] = clean

            # Legacy single-game config migration: top-level fields populate fallout4 profile
            if active_game not in games:
                legacy_prof = dict(_default_game_profile())
                for k in PER_GAME_FIELDS:
                    if k in raw:
                        legacy_prof[k] = raw[k]
                games[active_game] = legacy_prof

            active_prof = games[active_game]
            file_key = str(raw.get("nexus_api_key") or "")
            storage = str(raw.get("nexus_api_key_storage") or ("config_file" if file_key else "none"))
            resolved_key = file_key
            if not resolved_key and storage == "keyring":
                if _keyring_enabled():
                    kr_key = _keyring_load_api_key()
                    if kr_key:
                        resolved_key = kr_key
                # Preserve storage == "keyring" even if keyring is currently locked/unavailable
            elif resolved_key and storage not in ("keyring", "config_file"):
                storage = "config_file"
            elif not resolved_key:
                storage = "none"
            return AppConfig(
                **active_prof,
                nexus_api_key=resolved_key,
                nexus_api_key_storage=storage,
                nexus_user=dict(raw.get("nexus_user") or {})
                if isinstance(raw.get("nexus_user"), dict)
                else {},
                port=int(raw.get("port") or 8476),
                active_game=active_game,
                games=games,
            )
        except (OSError, json.JSONDecodeError, TypeError, ValueError):
            return AppConfig()

    def get(self) -> AppConfig:
        with self._lock:
            return AppConfig(**asdict(self._config))

    def save(self, cfg: AppConfig, *, key_changed: bool | None = None) -> AppConfig:
        with self._lock:
            gid = get_game(cfg.active_game).id
            games_copy = {
                k: dict(v) for k, v in (cfg.games or {}).items() if k in GAMES and isinstance(v, dict)
            }
            games_copy[gid] = {k: getattr(cfg, k) for k in PER_GAME_FIELDS}
            prev_key = str(self._config.nexus_api_key or "")
            prev_storage = str(self._config.nexus_api_key_storage or "none")
            api_key_val = str(cfg.nexus_api_key or "")
            effective_changed = (api_key_val != prev_key) if key_changed is None else bool(key_changed)

            disk_key = api_key_val
            storage_mode = "none"
            if api_key_val:
                if not effective_changed and prev_storage in ("keyring", "config_file"):
                    # Avoid re-invoking secret-tool/KWallet on every unrelated config save
                    storage_mode = prev_storage
                    disk_key = "" if prev_storage == "keyring" else api_key_val
                elif _keyring_enabled() and _keyring_store_api_key(api_key_val):
                    disk_key = ""
                    storage_mode = "keyring"
                else:
                    disk_key = api_key_val
                    storage_mode = "config_file"
            else:
                if not effective_changed and prev_storage == "keyring" and not prev_key:
                    # Keyring was locked/unavailable on load; preserve keyring marker until explicit logout
                    disk_key = ""
                    storage_mode = "keyring"
                else:
                    if _keyring_enabled() and (prev_storage == "keyring" or prev_key):
                        _keyring_clear_api_key()
                    disk_key = ""
                    storage_mode = "none"

            normalized = AppConfig(
                **games_copy[gid],
                nexus_api_key=api_key_val,
                nexus_api_key_storage=storage_mode,
                nexus_user=dict(cfg.nexus_user),
                port=cfg.port,
                active_game=gid,
                games=games_copy,
            )
            self._config = normalized
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".json.tmp")
            disk_dict = asdict(normalized)
            disk_dict["nexus_api_key"] = disk_key
            payload = json.dumps(disk_dict, indent=2).encode("utf-8")
            fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                os.write(fd, payload)
            finally:
                os.close(fd)
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            os.replace(tmp, self.path)
            return AppConfig(**asdict(self._config))

    def update(self, **kwargs: Any) -> AppConfig:
        with self._lock:
            data = asdict(self._config)
            target_game = data.get("active_game") or DEFAULT_GAME_ID
            if "active_game" in kwargs and kwargs["active_game"]:
                target_game = get_game(str(kwargs["active_game"])).id
                data["active_game"] = target_game
            games_map = dict(data.get("games") or {})
            prof = dict(_default_game_profile())
            if isinstance(games_map.get(target_game), dict):
                prof.update(games_map[target_game])
            for k, v in kwargs.items():
                if k in PER_GAME_FIELDS:
                    prof[k] = v
                    data[k] = v
                elif k in GLOBAL_FIELDS:
                    data[k] = v
            games_map[target_game] = prof
            data["games"] = games_map
            return self.save(AppConfig(**data), key_changed=("nexus_api_key" in kwargs))

    def set_active_game(self, game_id: str) -> AppConfig:
        """Switch the active Bethesda game, persisting current profile and hydrating the target."""
        with self._lock:
            gid = get_game(game_id).id
            cur = self._config
            games_map = {
                k: dict(v) for k, v in (cur.games or {}).items() if k in GAMES and isinstance(v, dict)
            }
            # Persist current active game's fields before switching
            games_map[cur.active_game] = {k: getattr(cur, k) for k in PER_GAME_FIELDS}
            target_prof = dict(_default_game_profile())
            if gid in games_map:
                for k in PER_GAME_FIELDS:
                    if k in games_map[gid]:
                        target_prof[k] = games_map[gid][k]
            games_map[gid] = target_prof
            new_cfg = AppConfig(
                **target_prof,
                nexus_api_key=cur.nexus_api_key,
                nexus_api_key_storage=cur.nexus_api_key_storage,
                nexus_user=dict(cur.nexus_user),
                port=cur.port,
                active_game=gid,
                games=games_map,
            )
            return self.save(new_cfg)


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

CREATE TABLE IF NOT EXISTS collections (
    id TEXT PRIMARY KEY,
    slug TEXT NOT NULL,
    revision_number INTEGER NOT NULL DEFAULT 1,
    name TEXT NOT NULL DEFAULT '',
    author TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL DEFAULT '',
    domain TEXT NOT NULL DEFAULT 'fallout4',
    picture_url TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'queued',
    total_mods INTEGER NOT NULL DEFAULT 0,
    completed_mods INTEGER NOT NULL DEFAULT 0,
    failed_mods INTEGER NOT NULL DEFAULT 0,
    skipped_mods INTEGER NOT NULL DEFAULT 0,
    manual_mods INTEGER NOT NULL DEFAULT 0,
    include_optional INTEGER NOT NULL DEFAULT 0,
    skip_installed INTEGER NOT NULL DEFAULT 1,
    auto_deploy INTEGER NOT NULL DEFAULT 1,
    concurrency INTEGER NOT NULL DEFAULT 3,
    game_versions_json TEXT NOT NULL DEFAULT '[]',
    mod_rules_json TEXT NOT NULL DEFAULT '[]',
    manifest_loaded INTEGER NOT NULL DEFAULT 0,
    manifest_dir TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS collection_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    collection_id TEXT NOT NULL REFERENCES collections(id) ON DELETE CASCADE,
    item_index INTEGER NOT NULL DEFAULT 0,
    phase INTEGER NOT NULL DEFAULT 0,
    mod_name TEXT NOT NULL DEFAULT '',
    file_name TEXT NOT NULL DEFAULT '',
    version TEXT NOT NULL DEFAULT '',
    author TEXT NOT NULL DEFAULT '',
    nexus_mod_id INTEGER,
    nexus_file_id INTEGER,
    domain TEXT NOT NULL DEFAULT 'fallout4',
    source_type TEXT NOT NULL DEFAULT 'nexus',
    external_url TEXT NOT NULL DEFAULT '',
    size_bytes INTEGER NOT NULL DEFAULT 0,
    bytes_downloaded INTEGER NOT NULL DEFAULT 0,
    optional INTEGER NOT NULL DEFAULT 0,
    selected INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL DEFAULT 'pending',
    download_id TEXT NOT NULL DEFAULT '',
    archive_path TEXT NOT NULL DEFAULT '',
    installed_mod_id INTEGER,
    fomod_choices_json TEXT NOT NULL DEFAULT '',
    bundled_path TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_collection_items_cid ON collection_items(collection_id);
"""


class StateStore:
    """Thread-safe SQLite repository for installed mods, files, deployments, plugins, and downloads."""

    def __init__(self, db_path: Path | None = None, *, game_id: str = DEFAULT_GAME_ID) -> None:
        self.game_id = get_game(game_id).id
        self.db_path = db_path or get_game_paths(self.game_id)["db_file"]
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._init_db()

    @contextlib.contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA busy_timeout = 15000;")
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._lock:
            with self._connect() as conn:
                try:
                    conn.execute("PRAGMA journal_mode = WAL;")
                except sqlite3.DatabaseError:
                    pass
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

    # ---------- Collections ----------

    def upsert_collection(self, record: dict[str, Any]) -> dict[str, Any]:
        now = utc_now()
        with self._lock, self._connect() as conn:
            existing = conn.execute(
                "SELECT id, created_at FROM collections WHERE id = ?", (record["id"],)
            ).fetchone()
            created_at = existing["created_at"] if existing else record.get("created_at", now)
            conn.execute(
                """
                INSERT OR REPLACE INTO collections (
                    id, slug, revision_number, name, author, summary, domain, picture_url,
                    status, total_mods, completed_mods, failed_mods, skipped_mods, manual_mods,
                    include_optional, skip_installed, auto_deploy, concurrency,
                    game_versions_json, mod_rules_json, manifest_loaded, manifest_dir,
                    error, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(record["id"]),
                    str(record.get("slug", "")),
                    int(record.get("revision_number", 1) or 1),
                    str(record.get("name", "")),
                    str(record.get("author", "")),
                    str(record.get("summary", "")),
                    str(record.get("domain", "fallout4")),
                    str(record.get("picture_url", "")),
                    str(record.get("status", "queued")),
                    int(record.get("total_mods", 0) or 0),
                    int(record.get("completed_mods", 0) or 0),
                    int(record.get("failed_mods", 0) or 0),
                    int(record.get("skipped_mods", 0) or 0),
                    int(record.get("manual_mods", 0) or 0),
                    1 if record.get("include_optional") else 0,
                    1 if record.get("skip_installed", True) else 0,
                    1 if record.get("auto_deploy", True) else 0,
                    int(record.get("concurrency", 3) or 3),
                    str(record.get("game_versions_json", "[]")),
                    str(record.get("mod_rules_json", "[]")),
                    1 if record.get("manifest_loaded") else 0,
                    str(record.get("manifest_dir", "")),
                    str(record.get("error", "")),
                    created_at,
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM collections WHERE id = ?", (record["id"],)).fetchone()
            return dict(row)

    def update_collection(self, collection_id: str, **fields: Any) -> dict[str, Any] | None:
        allowed = {
            "status",
            "total_mods",
            "completed_mods",
            "failed_mods",
            "skipped_mods",
            "manual_mods",
            "include_optional",
            "skip_installed",
            "auto_deploy",
            "concurrency",
            "game_versions_json",
            "mod_rules_json",
            "manifest_loaded",
            "manifest_dir",
            "error",
            "name",
            "author",
            "summary",
            "picture_url",
        }
        updates = {k: v for k, v in fields.items() if k in allowed}
        if not updates:
            return self.get_collection(collection_id)
        for bk in ("include_optional", "skip_installed", "auto_deploy", "manifest_loaded"):
            if bk in updates:
                updates[bk] = 1 if updates[bk] else 0
        updates["updated_at"] = utc_now()
        cols = ", ".join(f"{k} = ?" for k in updates)
        vals = list(updates.values()) + [collection_id]
        with self._lock, self._connect() as conn:
            conn.execute(f"UPDATE collections SET {cols} WHERE id = ?", vals)
            row = conn.execute("SELECT * FROM collections WHERE id = ?", (collection_id,)).fetchone()
            return dict(row) if row else None

    def list_collections(self) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM collections ORDER BY created_at DESC"
            ).fetchall()
            return [dict(r) for r in rows]

    def get_collection(self, collection_id: str) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM collections WHERE id = ?", (collection_id,)).fetchone()
            return dict(row) if row else None

    def delete_collection(self, collection_id: str) -> bool:
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM collections WHERE id = ?", (collection_id,))
            return cur.rowcount > 0

    def set_collection_items(self, collection_id: str, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        now = utc_now()
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM collection_items WHERE collection_id = ?", (collection_id,))
            if items:
                conn.executemany(
                    """
                    INSERT INTO collection_items (
                        collection_id, item_index, phase, mod_name, file_name, version, author,
                        nexus_mod_id, nexus_file_id, domain, source_type, external_url,
                        size_bytes, bytes_downloaded, optional, selected, status,
                        download_id, archive_path, installed_mod_id, fomod_choices_json,
                        bundled_path, error, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            collection_id,
                            int(item.get("item_index", idx)),
                            int(item.get("phase", 0) or 0),
                            str(item.get("mod_name", "")),
                            str(item.get("file_name", "")),
                            str(item.get("version", "")),
                            str(item.get("author", "")),
                            item.get("nexus_mod_id"),
                            item.get("nexus_file_id"),
                            str(item.get("domain", "fallout4")),
                            str(item.get("source_type", "nexus")),
                            str(item.get("external_url", "")),
                            int(item.get("size_bytes", 0) or 0),
                            int(item.get("bytes_downloaded", 0) or 0),
                            1 if item.get("optional") else 0,
                            1 if item.get("selected", True) else 0,
                            str(item.get("status", "pending")),
                            str(item.get("download_id", "")),
                            str(item.get("archive_path", "")),
                            item.get("installed_mod_id"),
                            str(item.get("fomod_choices_json", "")),
                            str(item.get("bundled_path", "")),
                            str(item.get("error", "")),
                            now,
                        )
                        for idx, item in enumerate(items)
                    ],
                )
            rows = conn.execute(
                "SELECT * FROM collection_items WHERE collection_id = ? ORDER BY phase ASC, item_index ASC, id ASC",
                (collection_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    def list_collection_items(self, collection_id: str) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM collection_items WHERE collection_id = ? ORDER BY phase ASC, item_index ASC, id ASC",
                (collection_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    def update_collection_item(self, item_id: int, **fields: Any) -> dict[str, Any] | None:
        allowed = {
            "phase",
            "mod_name",
            "file_name",
            "version",
            "author",
            "size_bytes",
            "bytes_downloaded",
            "selected",
            "status",
            "download_id",
            "archive_path",
            "installed_mod_id",
            "fomod_choices_json",
            "bundled_path",
            "error",
        }
        updates = {k: v for k, v in fields.items() if k in allowed}
        if not updates:
            with self._lock, self._connect() as conn:
                row = conn.execute("SELECT * FROM collection_items WHERE id = ?", (item_id,)).fetchone()
                return dict(row) if row else None
        if "selected" in updates:
            updates["selected"] = 1 if updates["selected"] else 0
        updates["updated_at"] = utc_now()
        cols = ", ".join(f"{k} = ?" for k in updates)
        vals = list(updates.values()) + [item_id]
        with self._lock, self._connect() as conn:
            conn.execute(f"UPDATE collection_items SET {cols} WHERE id = ?", vals)
            row = conn.execute("SELECT * FROM collection_items WHERE id = ?", (item_id,)).fetchone()
            return dict(row) if row else None
