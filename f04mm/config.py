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
    "nexus_user",
    "port",
)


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
            return AppConfig(
                **active_prof,
                nexus_api_key=str(raw.get("nexus_api_key") or ""),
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

    def save(self, cfg: AppConfig) -> AppConfig:
        with self._lock:
            gid = get_game(cfg.active_game).id
            games_copy = {
                k: dict(v) for k, v in (cfg.games or {}).items() if k in GAMES and isinstance(v, dict)
            }
            games_copy[gid] = {k: getattr(cfg, k) for k in PER_GAME_FIELDS}
            normalized = AppConfig(
                **games_copy[gid],
                nexus_api_key=cfg.nexus_api_key,
                nexus_user=dict(cfg.nexus_user),
                port=cfg.port,
                active_game=gid,
                games=games_copy,
            )
            self._config = normalized
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".json.tmp")
            payload = json.dumps(asdict(normalized), indent=2).encode("utf-8")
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
            return self.save(AppConfig(**data))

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

CREATE TABLE IF NOT EXISTS profiles (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE COLLATE NOCASE,
    notes TEXT NOT NULL DEFAULT '',
    is_active INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS profile_mods (
    profile_id INTEGER NOT NULL REFERENCES profiles(id) ON DELETE CASCADE,
    mod_id INTEGER NOT NULL REFERENCES mods(id) ON DELETE CASCADE,
    enabled INTEGER NOT NULL DEFAULT 1,
    priority INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (profile_id, mod_id)
);
CREATE INDEX IF NOT EXISTS idx_profile_mods_profile_id ON profile_mods(profile_id);
CREATE INDEX IF NOT EXISTS idx_profile_mods_mod_id ON profile_mods(mod_id);

CREATE TABLE IF NOT EXISTS profile_plugins (
    profile_id INTEGER NOT NULL REFERENCES profiles(id) ON DELETE CASCADE,
    filename TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    load_index INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (profile_id, filename)
);
CREATE INDEX IF NOT EXISTS idx_profile_plugins_profile_id ON profile_plugins(profile_id);

CREATE TABLE IF NOT EXISTS profile_overrides (
    profile_id INTEGER NOT NULL REFERENCES profiles(id) ON DELETE CASCADE,
    norm_path TEXT NOT NULL,
    mod_id INTEGER NOT NULL REFERENCES mods(id) ON DELETE CASCADE,
    PRIMARY KEY (profile_id, norm_path)
);
CREATE INDEX IF NOT EXISTS idx_profile_overrides_profile_id ON profile_overrides(profile_id);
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
            with self._connect() as conn:
                self._ensure_default_profile(conn)

    # ---------- Profile Internals ----------

    @staticmethod
    def _validate_profile_name(name: str) -> str:
        cleaned = str(name or "").strip()
        if not cleaned:
            raise ValueError("Profile name cannot be empty.")
        if len(cleaned) > 80:
            raise ValueError("Profile name must be 80 characters or fewer.")
        return cleaned

    def _snapshot_live_to_profile(
        self,
        conn: sqlite3.Connection,
        profile_id: int,
        *,
        touch_updated: bool = True,
    ) -> None:
        pid = int(profile_id)
        conn.execute("DELETE FROM profile_mods WHERE profile_id = ?", (pid,))
        conn.execute(
            """
            INSERT INTO profile_mods (profile_id, mod_id, enabled, priority)
            SELECT ?, id, enabled, priority FROM mods
            """,
            (pid,),
        )
        conn.execute("DELETE FROM profile_plugins WHERE profile_id = ?", (pid,))
        conn.execute(
            """
            INSERT INTO profile_plugins (profile_id, filename, enabled, load_index)
            SELECT ?, filename, enabled, load_index FROM plugin_order
            """,
            (pid,),
        )
        conn.execute("DELETE FROM profile_overrides WHERE profile_id = ?", (pid,))
        conn.execute(
            """
            INSERT INTO profile_overrides (profile_id, norm_path, mod_id)
            SELECT ?, norm_path, mod_id FROM file_overrides
            """,
            (pid,),
        )
        if touch_updated:
            conn.execute(
                "UPDATE profiles SET updated_at = ? WHERE id = ?",
                (utc_now(), pid),
            )

    def _restore_profile_to_live(self, conn: sqlite3.Connection, profile_id: int) -> None:
        pid = int(profile_id)
        saved_rows = conn.execute(
            "SELECT mod_id, enabled, priority FROM profile_mods WHERE profile_id = ?",
            (pid,),
        ).fetchall()
        saved_map: dict[int, tuple[int, int]] = {
            int(r["mod_id"]): (int(r["enabled"]), int(r["priority"])) for r in saved_rows
        }

        installed_rows = conn.execute("SELECT id FROM mods ORDER BY id ASC").fetchall()
        installed_ids = [int(r["id"]) for r in installed_rows]
        installed_set = set(installed_ids)
        max_saved_prio = max(
            (prio for mid, (_, prio) in saved_map.items() if mid in installed_set),
            default=-1,
        )

        next_bottom_prio = max_saved_prio + 1
        mod_updates: list[tuple[int, int, int]] = []
        for mid in installed_ids:
            if mid in saved_map:
                en, prio = saved_map[mid]
                mod_updates.append((1 if en else 0, prio, mid))
            else:
                # Newly installed mods absent from target profile default to disabled at bottom
                mod_updates.append((0, next_bottom_prio, mid))
                next_bottom_prio += 1

        if mod_updates:
            conn.executemany(
                "UPDATE mods SET enabled = ?, priority = ? WHERE id = ?",
                mod_updates,
            )

        # Restore plugin_order
        conn.execute("DELETE FROM plugin_order")
        plugin_rows = conn.execute(
            """
            SELECT filename, enabled, load_index
            FROM profile_plugins
            WHERE profile_id = ?
            ORDER BY load_index ASC, filename ASC
            """,
            (pid,),
        ).fetchall()
        if plugin_rows:
            conn.executemany(
                """
                INSERT INTO plugin_order (filename, enabled, load_index, mod_id)
                VALUES (?, ?, ?, NULL)
                """,
                [
                    (str(r["filename"]), 1 if r["enabled"] else 0, idx)
                    for idx, r in enumerate(plugin_rows)
                ],
            )

        # Restore file_overrides (leave deployed_files untouched!)
        conn.execute("DELETE FROM file_overrides")
        override_rows = conn.execute(
            """
            SELECT po.norm_path, po.mod_id
            FROM profile_overrides po
            JOIN mods m ON m.id = po.mod_id
            WHERE po.profile_id = ?
            """,
            (pid,),
        ).fetchall()
        if override_rows:
            now = utc_now()
            conn.executemany(
                "INSERT INTO file_overrides (norm_path, mod_id, updated_at) VALUES (?, ?, ?)",
                [(str(r["norm_path"]), int(r["mod_id"]), now) for r in override_rows],
            )

    def _ensure_default_profile(self, conn: sqlite3.Connection) -> None:
        count = int(conn.execute("SELECT COUNT(*) FROM profiles").fetchone()[0])
        if count == 0:
            now = utc_now()
            cur = conn.execute(
                """
                INSERT INTO profiles (name, notes, is_active, created_at, updated_at)
                VALUES (?, ?, 1, ?, ?)
                """,
                ("Default", "", now, now),
            )
            default_id = int(cur.lastrowid)
            self._snapshot_live_to_profile(conn, default_id, touch_updated=False)
            return

        active_rows = conn.execute(
            """
            SELECT id FROM profiles
            WHERE is_active = 1
            ORDER BY CASE WHEN LOWER(name) = 'default' THEN 0 ELSE 1 END, id ASC
            """
        ).fetchall()
        if len(active_rows) == 0:
            fallback = conn.execute(
                """
                SELECT id FROM profiles
                ORDER BY CASE WHEN LOWER(name) = 'default' THEN 0 ELSE 1 END, id ASC
                LIMIT 1
                """
            ).fetchone()
            if fallback is not None:
                conn.execute("UPDATE profiles SET is_active = 1 WHERE id = ?", (int(fallback["id"]),))
        elif len(active_rows) > 1:
            keep_id = int(active_rows[0]["id"])
            conn.execute(
                "UPDATE profiles SET is_active = CASE WHEN id = ? THEN 1 ELSE 0 END",
                (keep_id,),
            )

    def _hydrate_profile_row(
        self,
        conn: sqlite3.Connection,
        row: sqlite3.Row,
        total_mods: int,
    ) -> dict[str, Any]:
        pid = int(row["id"])
        is_active = bool(row["is_active"])
        if is_active:
            enabled_mods_count = int(
                conn.execute("SELECT COUNT(*) FROM mods WHERE enabled = 1").fetchone()[0]
            )
            overrides_count = int(
                conn.execute("SELECT COUNT(*) FROM file_overrides").fetchone()[0]
            )
        else:
            enabled_mods_count = int(
                conn.execute(
                    """
                    SELECT COUNT(*)
                    FROM profile_mods pm
                    JOIN mods m ON m.id = pm.mod_id
                    WHERE pm.profile_id = ? AND pm.enabled = 1
                    """,
                    (pid,),
                ).fetchone()[0]
            )
            overrides_count = int(
                conn.execute(
                    """
                    SELECT COUNT(*)
                    FROM profile_overrides po
                    JOIN mods m ON m.id = po.mod_id
                    WHERE po.profile_id = ?
                    """,
                    (pid,),
                ).fetchone()[0]
            )
        return {
            "id": pid,
            "name": str(row["name"]),
            "notes": str(row["notes"] or ""),
            "is_active": is_active,
            "created_at": str(row["created_at"]),
            "updated_at": str(row["updated_at"]),
            "enabled_mods_count": enabled_mods_count,
            "total_mods_count": int(total_mods),
            "overrides_count": overrides_count,
        }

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

    # ---------- Profiles ----------

    def list_profiles(self) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            self._ensure_default_profile(conn)
            total_mods = int(conn.execute("SELECT COUNT(*) FROM mods").fetchone()[0])
            rows = conn.execute("SELECT * FROM profiles ORDER BY id ASC").fetchall()
            return [self._hydrate_profile_row(conn, r, total_mods) for r in rows]

    def get_profile(self, profile_id: int) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            self._ensure_default_profile(conn)
            row = conn.execute(
                "SELECT * FROM profiles WHERE id = ?", (int(profile_id),)
            ).fetchone()
            if row is None:
                return None
            total_mods = int(conn.execute("SELECT COUNT(*) FROM mods").fetchone()[0])
            return self._hydrate_profile_row(conn, row, total_mods)

    def get_active_profile(self) -> dict[str, Any]:
        with self._lock, self._connect() as conn:
            self._ensure_default_profile(conn)
            row = conn.execute(
                "SELECT * FROM profiles WHERE is_active = 1 ORDER BY id ASC LIMIT 1"
            ).fetchone()
            assert row is not None
            total_mods = int(conn.execute("SELECT COUNT(*) FROM mods").fetchone()[0])
            return self._hydrate_profile_row(conn, row, total_mods)

    def create_profile(
        self,
        *,
        name: str,
        notes: str = "",
        clone_from_id: int | None = None,
        blank: bool = False,
        activate: bool = False,
    ) -> dict[str, Any]:
        clean_name = self._validate_profile_name(name)
        clean_notes = str(notes or "").strip()
        now = utc_now()
        with self._lock, self._connect() as conn:
            self._ensure_default_profile(conn)
            dup = conn.execute(
                "SELECT id FROM profiles WHERE LOWER(name) = LOWER(?)", (clean_name,)
            ).fetchone()
            if dup is not None:
                raise ValueError(f"A profile named '{clean_name}' already exists.")

            active_row = conn.execute(
                "SELECT id FROM profiles WHERE is_active = 1 ORDER BY id ASC LIMIT 1"
            ).fetchone()
            assert active_row is not None
            active_id = int(active_row["id"])

            src_id: int | None = None
            src_is_active = False
            if not blank:
                if clone_from_id is not None:
                    src_row = conn.execute(
                        "SELECT id, is_active FROM profiles WHERE id = ?",
                        (int(clone_from_id),),
                    ).fetchone()
                    if src_row is None:
                        raise LookupError(f"Source profile #{clone_from_id} not found.")
                    src_id = int(src_row["id"])
                    src_is_active = bool(src_row["is_active"])
                else:
                    src_id = active_id
                    src_is_active = True

            cur = conn.execute(
                """
                INSERT INTO profiles (name, notes, is_active, created_at, updated_at)
                VALUES (?, ?, 0, ?, ?)
                """,
                (clean_name, clean_notes, now, now),
            )
            new_id = int(cur.lastrowid)

            if blank:
                installed_rows = conn.execute(
                    "SELECT id FROM mods ORDER BY priority ASC, id ASC"
                ).fetchall()
                if installed_rows:
                    conn.executemany(
                        """
                        INSERT INTO profile_mods (profile_id, mod_id, enabled, priority)
                        VALUES (?, ?, 0, ?)
                        """,
                        [(new_id, int(r["id"]), idx) for idx, r in enumerate(installed_rows)],
                    )
            else:
                assert src_id is not None
                if src_is_active:
                    self._snapshot_live_to_profile(conn, active_id, touch_updated=False)
                conn.execute(
                    """
                    INSERT INTO profile_mods (profile_id, mod_id, enabled, priority)
                    SELECT ?, mod_id, enabled, priority FROM profile_mods WHERE profile_id = ?
                    """,
                    (new_id, src_id),
                )
                conn.execute(
                    """
                    INSERT INTO profile_plugins (profile_id, filename, enabled, load_index)
                    SELECT ?, filename, enabled, load_index FROM profile_plugins WHERE profile_id = ?
                    """,
                    (new_id, src_id),
                )
                conn.execute(
                    """
                    INSERT INTO profile_overrides (profile_id, norm_path, mod_id)
                    SELECT ?, norm_path, mod_id FROM profile_overrides WHERE profile_id = ?
                    """,
                    (new_id, src_id),
                )

            if activate:
                self._snapshot_live_to_profile(conn, active_id, touch_updated=True)
                conn.execute("UPDATE profiles SET is_active = 0 WHERE id = ?", (active_id,))
                conn.execute(
                    "UPDATE profiles SET is_active = 1, updated_at = ? WHERE id = ?",
                    (utc_now(), new_id),
                )
                self._restore_profile_to_live(conn, new_id)

            row = conn.execute("SELECT * FROM profiles WHERE id = ?", (new_id,)).fetchone()
            assert row is not None
            total_mods = int(conn.execute("SELECT COUNT(*) FROM mods").fetchone()[0])
            return self._hydrate_profile_row(conn, row, total_mods)

    def preview_profile_switch(self, profile_id: int) -> dict[str, Any]:
        """Compute a non-destructive diff between the active profile and `profile_id`."""
        target_id = int(profile_id)
        with self._lock, self._connect() as conn:
            self._ensure_default_profile(conn)
            target_row = conn.execute(
                "SELECT * FROM profiles WHERE id = ?", (target_id,)
            ).fetchone()
            if target_row is None:
                raise LookupError(f"Profile #{profile_id} not found.")

            active_row = conn.execute(
                "SELECT * FROM profiles WHERE is_active = 1 ORDER BY id ASC LIMIT 1"
            ).fetchone()
            assert active_row is not None
            active_id = int(active_row["id"])

            all_mods = conn.execute(
                "SELECT id, name, version, enabled, priority FROM mods ORDER BY priority ASC, id ASC"
            ).fetchall()
            total_mods = len(all_mods)
            current_profile = self._hydrate_profile_row(conn, active_row, total_mods)
            target_profile = self._hydrate_profile_row(conn, target_row, total_mods)

            if active_id == target_id:
                target_enabled = [
                    {
                        "id": int(m["id"]),
                        "name": str(m["name"]),
                        "version": str(m["version"] or ""),
                        "priority": int(m["priority"]),
                    }
                    for m in all_mods
                    if int(m["enabled"]) == 1
                ]
                return {
                    "same_profile": True,
                    "current_profile": current_profile,
                    "target_profile": target_profile,
                    "to_enable": [],
                    "to_disable": [],
                    "unchanged_enabled": target_enabled,
                    "newly_installed_untracked": [],
                    "target_enabled_mods": target_enabled,
                    "priority_changed_count": 0,
                    "override_changes_count": 0,
                    "total_staged_mods": total_mods,
                }

            saved_rows = conn.execute(
                "SELECT mod_id, enabled, priority FROM profile_mods WHERE profile_id = ?",
                (target_id,),
            ).fetchall()
            saved_map: dict[int, tuple[int, int]] = {
                int(r["mod_id"]): (int(r["enabled"]), int(r["priority"])) for r in saved_rows
            }

            to_enable: list[dict[str, Any]] = []
            to_disable: list[dict[str, Any]] = []
            unchanged_enabled: list[dict[str, Any]] = []
            newly_installed_untracked: list[dict[str, Any]] = []
            target_enabled_mods: list[dict[str, Any]] = []
            priority_changed = 0

            for m in all_mods:
                mid = int(m["id"])
                cur_en = bool(int(m["enabled"]))
                cur_prio = int(m["priority"])
                info = {
                    "id": mid,
                    "name": str(m["name"]),
                    "version": str(m["version"] or ""),
                }
                if mid in saved_map:
                    tgt_en = bool(saved_map[mid][0])
                    tgt_prio = int(saved_map[mid][1])
                    if tgt_prio != cur_prio:
                        priority_changed += 1
                else:
                    tgt_en = False
                    tgt_prio = cur_prio
                    newly_installed_untracked.append(info)

                if tgt_en:
                    target_enabled_mods.append({**info, "priority": tgt_prio})
                    if cur_en:
                        unchanged_enabled.append(info)
                    else:
                        to_enable.append(info)
                else:
                    if cur_en:
                        to_disable.append(info)

            target_enabled_mods.sort(key=lambda x: (x["priority"], x["id"]))

            cur_ov = {
                str(r["norm_path"]): int(r["mod_id"])
                for r in conn.execute("SELECT norm_path, mod_id FROM file_overrides").fetchall()
            }
            tgt_ov = {
                str(r["norm_path"]): int(r["mod_id"])
                for r in conn.execute(
                    """
                    SELECT po.norm_path, po.mod_id
                    FROM profile_overrides po
                    JOIN mods m ON m.id = po.mod_id
                    WHERE po.profile_id = ?
                    """,
                    (target_id,),
                ).fetchall()
            }
            all_ov_keys = set(cur_ov.keys()) | set(tgt_ov.keys())
            override_changes = sum(1 for k in all_ov_keys if cur_ov.get(k) != tgt_ov.get(k))

            return {
                "same_profile": False,
                "current_profile": current_profile,
                "target_profile": target_profile,
                "to_enable": to_enable,
                "to_disable": to_disable,
                "unchanged_enabled": unchanged_enabled,
                "newly_installed_untracked": newly_installed_untracked,
                "target_enabled_mods": target_enabled_mods,
                "priority_changed_count": priority_changed,
                "override_changes_count": override_changes,
                "total_staged_mods": total_mods,
            }

    def switch_profile(
        self,
        profile_id: int,
        *,
        preserve_enabled: bool = False,
    ) -> dict[str, Any]:
        target_id = int(profile_id)
        with self._lock, self._connect() as conn:
            self._ensure_default_profile(conn)
            target_row = conn.execute(
                "SELECT * FROM profiles WHERE id = ?", (target_id,)
            ).fetchone()
            if target_row is None:
                raise LookupError(f"Profile #{profile_id} not found.")

            active_row = conn.execute(
                "SELECT id FROM profiles WHERE is_active = 1 ORDER BY id ASC LIMIT 1"
            ).fetchone()
            active_id = int(active_row["id"]) if active_row is not None else None

            if active_id != target_id:
                currently_enabled_ids: set[int] = set()
                if preserve_enabled:
                    currently_enabled_ids = {
                        int(r["id"])
                        for r in conn.execute("SELECT id FROM mods WHERE enabled = 1").fetchall()
                    }
                if active_id is not None:
                    self._snapshot_live_to_profile(conn, active_id, touch_updated=True)
                    conn.execute("UPDATE profiles SET is_active = 0 WHERE id = ?", (active_id,))
                conn.execute(
                    "UPDATE profiles SET is_active = 1, updated_at = ? WHERE id = ?",
                    (utc_now(), target_id),
                )
                self._restore_profile_to_live(conn, target_id)
                if preserve_enabled and currently_enabled_ids:
                    conn.executemany(
                        "UPDATE mods SET enabled = 1 WHERE id = ?",
                        [(mid,) for mid in sorted(currently_enabled_ids)],
                    )
                    self._snapshot_live_to_profile(conn, target_id, touch_updated=True)

            row = conn.execute("SELECT * FROM profiles WHERE id = ?", (target_id,)).fetchone()
            assert row is not None
            total_mods = int(conn.execute("SELECT COUNT(*) FROM mods").fetchone()[0])
            return self._hydrate_profile_row(conn, row, total_mods)

    def update_profile(
        self,
        profile_id: int,
        *,
        name: str | None = None,
        notes: str | None = None,
    ) -> dict[str, Any] | None:
        pid = int(profile_id)
        with self._lock, self._connect() as conn:
            self._ensure_default_profile(conn)
            existing = conn.execute("SELECT * FROM profiles WHERE id = ?", (pid,)).fetchone()
            if existing is None:
                return None

            updates: dict[str, Any] = {}
            if name is not None:
                clean_name = self._validate_profile_name(name)
                dup = conn.execute(
                    "SELECT id FROM profiles WHERE LOWER(name) = LOWER(?) AND id != ?",
                    (clean_name, pid),
                ).fetchone()
                if dup is not None:
                    raise ValueError(f"A profile named '{clean_name}' already exists.")
                updates["name"] = clean_name
            if notes is not None:
                updates["notes"] = str(notes).strip()

            if updates:
                updates["updated_at"] = utc_now()
                cols = ", ".join(f"{k} = ?" for k in updates)
                vals = list(updates.values()) + [pid]
                conn.execute(f"UPDATE profiles SET {cols} WHERE id = ?", vals)

            row = conn.execute("SELECT * FROM profiles WHERE id = ?", (pid,)).fetchone()
            assert row is not None
            total_mods = int(conn.execute("SELECT COUNT(*) FROM mods").fetchone()[0])
            return self._hydrate_profile_row(conn, row, total_mods)

    def delete_profile(self, profile_id: int) -> dict[str, Any]:
        target_id = int(profile_id)
        with self._lock, self._connect() as conn:
            self._ensure_default_profile(conn)
            target = conn.execute(
                "SELECT * FROM profiles WHERE id = ?", (target_id,)
            ).fetchone()
            if target is None:
                raise LookupError(f"Profile #{profile_id} not found.")

            count = int(conn.execute("SELECT COUNT(*) FROM profiles").fetchone()[0])
            if count <= 1:
                raise ValueError("Cannot delete the last remaining profile.")

            was_active = bool(target["is_active"])
            if was_active:
                fallback = conn.execute(
                    """
                    SELECT id FROM profiles
                    WHERE id != ?
                    ORDER BY CASE WHEN LOWER(name) = 'default' THEN 0 ELSE 1 END, id ASC
                    LIMIT 1
                    """,
                    (target_id,),
                ).fetchone()
                assert fallback is not None
                fallback_id = int(fallback["id"])
                conn.execute("DELETE FROM profiles WHERE id = ?", (target_id,))
                conn.execute(
                    "UPDATE profiles SET is_active = 1, updated_at = ? WHERE id = ?",
                    (utc_now(), fallback_id),
                )
                self._restore_profile_to_live(conn, fallback_id)
                active_id = fallback_id
            else:
                conn.execute("DELETE FROM profiles WHERE id = ?", (target_id,))
                active_row = conn.execute(
                    "SELECT id FROM profiles WHERE is_active = 1 ORDER BY id ASC LIMIT 1"
                ).fetchone()
                assert active_row is not None
                active_id = int(active_row["id"])

            active_row = conn.execute(
                "SELECT * FROM profiles WHERE id = ?", (active_id,)
            ).fetchone()
            assert active_row is not None
            total_mods = int(conn.execute("SELECT COUNT(*) FROM mods").fetchone()[0])
            active_profile = self._hydrate_profile_row(conn, active_row, total_mods)
            return {
                "deleted_id": target_id,
                "was_active": was_active,
                "active_profile": active_profile,
            }
