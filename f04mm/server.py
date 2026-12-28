"""HTTP API server, SSE event broker, install session manager, and web host for VaultLink."""

from __future__ import annotations

import errno
import hmac
import json
import mimetypes
import os
import queue
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import uuid
from dataclasses import asdict
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from . import APP_DISPLAY_NAME, APP_NAME, APP_VERSION, GAME_DOMAIN
from .advisor import (
    analyze_nexus_mod,
    check_all_enabled_mods_dependencies,
    check_archive_dependencies,
    infer_nexus_mod_id_from_filename,
)
from .archive import (
    ArchiveError,
    analyze_extracted_layout,
    detect_archive_tools,
    extract_archive,
    stage_directory,
)
from .collections import CollectionManager
from .config import AppConfig, ConfigManager, StateStore
from .deployer import (
    VALID_DEPLOY_METHODS,
    DeployError,
    deploy_mods,
    detect_conflicts,
    purge_deployments,
    resolve_winning_files,
    uninstall_mod,
)
from .sorter import (
    SorterError,
    get_masterlist_status,
    load_cached_loot_rules,
    sort_plugins,
    update_loot_masterlist,
)
from .diagnostics import (
    apply_fix,
    get_display_settings,
    run_health_checks,
    save_display_settings,
)
from .f4se import (
    F4SEError,
    fetch_official_releases,
    get_f4se_status,
    install_f4se_from_archive,
    install_official_f4se,
    is_f4se_directory,
    launch_via_f4se,
    set_steam_launcher_shim,
    uninstall_f4se,
)
from .fomod import FomodError, install_fomod, parse_fomod
from .games import (
    DEFAULT_GAME_ID,
    game_spec_to_dict,
    get_game,
    get_game_by_nexus_domain,
    list_games,
)
from .nexus import (
    DownloadManager,
    NexusAPIError,
    NexusClient,
    manual_nexus_download_url,
    parse_nexus_input,
)
from .paths import (
    detect_game_in_dir,
    discover_all_games,
    discover_fallout4_installs,
    discover_game_installs,
    discover_proton_prefix,
    get_app_paths,
    is_valid_fallout4_dir,
    is_valid_game_dir,
    resolve_ci_subpath,
)
from .plugins import scan_and_sync_plugins, write_plugins_files

ARCHIVE_SUFFIXES: tuple[str, ...] = (
    ".tar.gz",
    ".tar.xz",
    ".tar.bz2",
    ".tar.zst",
    ".tgz",
    ".tar",
    ".zip",
    ".7z",
    ".rar",
    ".fomod",
)

STATIC_CONTENT_TYPES: dict[str, str] = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".ico": "image/x-icon",
    ".woff2": "font/woff2",
}

CONFIG_UPDATABLE_FIELDS: set[str] = {
    "install_path",
    "proton_prefix",
    "staging_dir",
    "downloads_dir",
    "deploy_method",
    "lock_plugins_txt",
    "normalize_case",
    "auto_deploy_on_change",
    "watch_downloads_dir",
}

MAX_JSON_BODY_BYTES = 10 * 1024 * 1024  # 10 MiB
MAX_UPLOAD_BYTES = 20 * 1024 * 1024 * 1024  # 20 GiB safety cap for huge texture packs
MAX_MULTIPART_FIELD_BYTES = 256 * 1024  # 256 KiB per non-file form field

_LOOPBACK_HOSTS: set[str] = {"127.0.0.1", "localhost", "::1"}
_CSP_HEADER = (
    "default-src 'self'; "
    "img-src 'self' https: data: blob:; "
    "style-src 'self' 'unsafe-inline'; "
    "script-src 'self'; "
    "connect-src 'self'; "
    "frame-ancestors 'none'; "
    "object-src 'none'; "
    "base-uri 'self'"
)


def _extract_host_without_port(raw_host: str) -> str:
    """Parse a Host header value into a lowercased hostname without port or IPv6 brackets."""
    val = (raw_host or "").strip()
    if not val:
        return ""
    if val.startswith("["):
        end = val.find("]")
        if end == -1:
            return ""
        return val[1:end].strip().lower()
    if ":" in val:
        return val.rsplit(":", 1)[0].strip().lower()
    return val.lower()


def is_archive_filename(name: str) -> bool:
    lower = name.lower()
    return any(lower.endswith(sfx) for sfx in ARCHIVE_SUFFIXES)


def strip_archive_suffix(name: str) -> str:
    lower = name.lower()
    for sfx in ARCHIVE_SUFFIXES:
        if lower.endswith(sfx):
            return name[: -len(sfx)]
    return Path(name).stem


def sanitize_filename(name: str, fallback: str = "upload.zip") -> str:
    decoded = urllib.parse.unquote(name or "")
    base = Path(decoded.replace("\\", "/")).name.strip()
    cleaned = re.sub(r"[^\w.\- ()\[\]+]", "_", base)
    cleaned = cleaned.strip(" .")
    if not cleaned or cleaned in (".", ".."):
        return fallback
    return cleaned


def slugify_name(name: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9._-]+", "_", (name or "").strip()).strip("._-")
    return (slug[:48] or "mod").lower()


def derive_mod_name(archive_name: str) -> str:
    stem = strip_archive_suffix(archive_name).strip()
    # Strip trailing Nexus pattern like "-12345-1-2-0-1699999999"
    cleaned = re.sub(r"-\d+(?:-[0-9A-Za-z.]+){1,4}$", "", stem).strip(" _-")
    return cleaned or stem or "Unnamed Mod"


def unique_file_path(directory: Path, filename: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    candidate = directory / filename
    if not candidate.exists():
        return candidate
    stem = strip_archive_suffix(filename)
    suffix = filename[len(stem) :]
    counter = 1
    while True:
        alt = directory / f"{stem} ({counter}){suffix}"
        if not alt.exists():
            return alt
        counter += 1


def parse_bool_param(val: str | None, default: bool = False) -> bool:
    if val is None:
        return default
    return val.strip().lower() in ("1", "true", "yes", "on")


def write_server_info(
    host: str,
    port: int,
    server_file: Path | None = None,
    *,
    token: str = "",
    mode: str = "",
) -> Path:
    path = server_file or get_app_paths()["server_file"]
    path.parent.mkdir(parents=True, exist_ok=True)
    payload: dict[str, Any] = {
        "pid": os.getpid(),
        "host": host,
        "port": int(port),
        "url": f"http://{host}:{port}",
    }
    if token:
        payload["token"] = token
    if mode:
        payload["mode"] = mode
    tmp = path.with_suffix(".json.tmp")
    raw = json.dumps(payload, indent=2).encode("utf-8")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, raw)
    finally:
        os.close(fd)
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, path)
    return path


def read_server_info(server_file: Path | None = None) -> dict[str, Any] | None:
    path = server_file or get_app_paths()["server_file"]
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def remove_server_info(server_file: Path | None = None) -> None:
    path = server_file or get_app_paths()["server_file"]
    if not path.is_file():
        return
    try:
        info = read_server_info(path)
        if info is None or int(info.get("pid", 0)) == os.getpid():
            path.unlink(missing_ok=True)
    except (OSError, ValueError, TypeError):
        pass


class EventBroker:
    """Thread-safe pub/sub broker for Server-Sent Events (SSE) with cold-start NXM replay."""

    _REPLAYABLE_EVENTS: frozenset[str] = frozenset(
        {"collection_nxm_received", "nxm_received", "nxm_error"}
    )

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._subscribers: list[queue.Queue[tuple[str, dict[str, Any]]]] = []
        self._pending: list[tuple[str, dict[str, Any]]] = []

    def subscriber_count(self) -> int:
        with self._lock:
            return len(self._subscribers)

    def subscribe(self) -> queue.Queue[tuple[str, dict[str, Any]]]:
        q: queue.Queue[tuple[str, dict[str, Any]]] = queue.Queue(maxsize=256)
        with self._lock:
            self._subscribers.append(q)
            if self._pending:
                pending_copy = list(self._pending)
                self._pending.clear()
                for evt in pending_copy:
                    try:
                        q.put_nowait(evt)
                    except queue.Full:
                        break
        return q

    def unsubscribe(self, q: queue.Queue[tuple[str, dict[str, Any]]]) -> None:
        with self._lock:
            try:
                self._subscribers.remove(q)
            except ValueError:
                pass

    def publish(self, event_type: str, payload: dict[str, Any]) -> None:
        with self._lock:
            subscribers = list(self._subscribers)
            if not subscribers and event_type in self._REPLAYABLE_EVENTS:
                self._pending.append((event_type, payload))
                if len(self._pending) > 16:
                    self._pending = self._pending[-16:]
                return
        for q in subscribers:
            try:
                q.put_nowait((event_type, payload))
            except queue.Full:
                try:
                    q.get_nowait()
                    q.put_nowait((event_type, payload))
                except (queue.Empty, queue.Full):
                    pass


class InstallSessionManager:
    """Manages temporary extracted archives awaiting FOMOD or confirmation commit."""

    SESSION_TTL_SEC = 4 * 3600  # 4 hours

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._sessions: dict[str, dict[str, Any]] = {}

    def create(
        self,
        *,
        temp_dir: Path,
        archive_path: Path,
        analysis: dict[str, Any],
        fomod: dict[str, Any] | None = None,
        metadata: dict[str, Any] | None = None,
        download_id: str | None = None,
        dependency_check: dict[str, Any] | None = None,
    ) -> str:
        self._prune_expired()
        session_id = uuid.uuid4().hex[:12]
        entry = {
            "session_id": session_id,
            "temp_dir": Path(temp_dir),
            "archive_path": Path(archive_path),
            "download_id": download_id,
            "analysis": analysis,
            "fomod": fomod,
            "metadata": dict(metadata or {}),
            "dependency_check": dependency_check,
            "created_at": time.time(),
        }
        with self._lock:
            self._sessions[session_id] = entry
        return session_id

    def get(self, session_id: str) -> dict[str, Any] | None:
        with self._lock:
            return self._sessions.get(session_id)

    def delete(self, session_id: str) -> bool:
        with self._lock:
            entry = self._sessions.pop(session_id, None)
        if entry is None:
            return False
        self.cleanup_temp_dir(entry["temp_dir"])
        return True

    def cleanup_all(self) -> None:
        with self._lock:
            entries = list(self._sessions.values())
            self._sessions.clear()
        for entry in entries:
            self.cleanup_temp_dir(entry["temp_dir"])

    def _prune_expired(self) -> None:
        cutoff = time.time() - self.SESSION_TTL_SEC
        expired_dirs: list[Path] = []
        with self._lock:
            for sid in list(self._sessions.keys()):
                if self._sessions[sid]["created_at"] < cutoff:
                    expired_dirs.append(self._sessions.pop(sid)["temp_dir"])
        for d in expired_dirs:
            self.cleanup_temp_dir(d)

    @staticmethod
    def cleanup_temp_dir(temp_dir: Path | None) -> None:
        if temp_dir is None:
            return
        try:
            if temp_dir.exists():
                shutil.rmtree(temp_dir, ignore_errors=True)
        except OSError:
            pass


class VaultLinkApp:
    """Core application container wiring config, DB state, downloads, installs, and events."""

    def __init__(
        self,
        config_mgr: ConfigManager | None = None,
        store: StateStore | None = None,
        launcher_script: Path | None = None,
        api_token: str | None = None,
    ) -> None:
        self.config_mgr = config_mgr or ConfigManager()
        self.api_token = api_token if api_token is not None else secrets.token_urlsafe(32)
        initial_game = self.config_mgr.get().active_game or DEFAULT_GAME_ID
        self._stores: dict[str, StateStore] = {}
        if store is not None:
            self._stores[initial_game] = store
            self.store = store
        else:
            self.store = StateStore(game_id=initial_game)
            self._stores[initial_game] = self.store
        self._game_lock = threading.RLock()
        self.broker = EventBroker()
        self.download_manager = DownloadManager(
            self.config_mgr,
            self.store,
            on_event=self.broker.publish,
        )
        self.collection_manager = CollectionManager(
            self,
            self.config_mgr,
            self.store,
            on_event=self.broker.publish,
        )
        self.sessions = InstallSessionManager()
        self.launcher_script = (
            Path(launcher_script).expanduser().resolve()
            if launcher_script is not None
            else (Path(__file__).resolve().parent.parent / "f04mm.py")
        )
        self.web_dir = Path(__file__).resolve().parent / "web"
        self._cleanup_orphaned_tmp_dirs()

    def _cleanup_orphaned_tmp_dirs(self) -> None:
        """Sweep stale staging/.tmp/vaultlink_* directories left from a prior hard crash/kill."""
        try:
            tmp_parent = self.config_mgr.get().effective_staging_dir() / ".tmp"
            if not tmp_parent.is_dir():
                return
            for entry in tmp_parent.iterdir():
                if entry.is_dir() and entry.name.startswith(("vaultlink_install_", "vaultlink_coll_mod_")):
                    shutil.rmtree(entry, ignore_errors=True)
        except OSError:
            pass

    @property
    def active_game_id(self) -> str:
        return self.config_mgr.get().active_game

    @property
    def active_game(self):
        return get_game(self.active_game_id)

    def get_store(self, game_id: str | None = None) -> StateStore:
        gid = get_game(game_id or self.active_game_id).id
        with self._game_lock:
            st = self._stores.get(gid)
            if st is None:
                st = StateStore(game_id=gid)
                self._stores[gid] = st
            return st

    def switch_game(self, game_id: str) -> dict[str, Any]:
        """Switch the active Bethesda game, rebinding config, DB store, and notifying clients."""
        spec = get_game(game_id)
        with self._game_lock:
            self.config_mgr.set_active_game(spec.id)
            target_store = self.get_store(spec.id)
            self.store = target_store
            self.download_manager.store = target_store
            self.collection_manager.store = target_store
            self.sessions.cleanup_all()
        self.broker.publish(
            "game_changed",
            {
                "game_id": spec.id,
                "game": game_spec_to_dict(spec),
            },
        )
        return self.build_status_payload()

    def auto_configure_games(
        self,
        *,
        overwrite: bool = False,
        game_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        """Discover installed Bethesda games and populate unconfigured/invalid game profiles."""
        allowed_games: set[str] | None = None
        if game_ids is not None:
            if not isinstance(game_ids, list):
                raise ValueError("'game_ids' must be a list of game IDs.")
            allowed_games = {get_game(str(gid)).id for gid in game_ids}

        discovered = discover_all_games()
        with self._game_lock:
            cfg = self.config_mgr.get()
            original_active = cfg.active_game
            configured_games: list[dict[str, Any]] = []

            for spec in list_games():
                if allowed_games is not None and spec.id not in allowed_games:
                    continue
                installs = discovered.get(spec.id) or []
                if not installs:
                    continue
                best = installs[0]
                gcfg = cfg.for_game(spec.id)
                existing_install = (
                    Path(gcfg.install_path).expanduser() if gcfg.install_path else None
                )
                has_valid_install = bool(
                    existing_install and is_valid_game_dir(existing_install, spec.id)
                )
                if not overwrite and has_valid_install:
                    continue

                prof = dict(gcfg.games[spec.id])
                prof["install_path"] = best.install_path
                prof["proton_prefix"] = best.proton_prefix
                cfg.games[spec.id] = prof
                if spec.id == original_active:
                    cfg.install_path = best.install_path
                    cfg.proton_prefix = best.proton_prefix

                configured_games.append(
                    {
                        "game_id": spec.id,
                        "display_name": spec.display_name,
                        "install_path": best.install_path,
                        "proton_prefix": best.proton_prefix,
                        "source": best.source,
                        "version": best.version,
                    }
                )

            if configured_games:
                cfg.active_game = original_active
                self.config_mgr.save(cfg)

        status_payload = self.build_status_payload()
        return {
            "configured_count": len(configured_games),
            "configured_games": configured_games,
            "active_game": original_active,
            "games": status_payload["games"],
            "status": status_payload,
        }

    def build_games_summary(self, *, discover: bool = False) -> list[dict[str, Any]]:
        """Build summary metadata for all supported Bethesda games for the Game Switcher."""
        cfg = self.config_mgr.get()
        discovered_by_game = discover_all_games() if discover else {}
        summaries: list[dict[str, Any]] = []
        for spec in list_games():
            gcfg = cfg.for_game(spec.id)
            install_p = Path(gcfg.install_path).expanduser() if gcfg.install_path else None
            valid_install = bool(install_p and is_valid_game_dir(install_p, spec.id))
            mods_count = 0
            enabled_count = 0
            if spec.id in self._stores or valid_install or gcfg.install_path:
                try:
                    st = self.get_store(spec.id)
                    mods = st.list_mods()
                    mods_count = len(mods)
                    enabled_count = sum(1 for m in mods if m.get("enabled"))
                except Exception:
                    pass
            entry = {
                **game_spec_to_dict(spec),
                "active": spec.id == cfg.active_game,
                "configured": bool(gcfg.install_path),
                "valid_install": valid_install,
                "install_path": gcfg.install_path,
                "proton_prefix": gcfg.proton_prefix,
                "mods_count": mods_count,
                "enabled_mods_count": enabled_count,
            }
            if discover:
                entry["discovered_installs"] = [
                    asdict(item) for item in discovered_by_game.get(spec.id, [])
                ]
            summaries.append(entry)
        return summaries

    def build_status_payload(self) -> dict[str, Any]:
        cfg = self.config_mgr.get()
        spec = get_game(cfg.active_game)
        mods = self.store.list_mods()
        downloads = self.download_manager.list_downloads()
        active_dl = sum(1 for d in downloads if d.get("status") in ("queued", "downloading"))
        collections_list = self.collection_manager.list_collections(include_items=False)
        active_colls = sum(1 for c in collections_list if c.get("is_running") or c.get("status") == "running")
        se_status = get_f4se_status(cfg)
        return {
            "app_name": APP_NAME,
            "display_name": APP_DISPLAY_NAME,
            "version": APP_VERSION,
            "active_game": spec.id,
            "game": game_spec_to_dict(spec),
            "games": self.build_games_summary(discover=False),
            "config": cfg.to_public_dict(),
            "health": run_health_checks(cfg, self.store),
            "f4se": se_status,
            "script_extender": se_status,
            "archive_tools": detect_archive_tools(),
            "rate_limits": self.get_rate_limits(),
            "mods_count": len(mods),
            "enabled_mods_count": sum(1 for m in mods if m.get("enabled")),
            "deployed_count": len(self.store.list_deployed_files()),
            "needs_deploy": self.needs_deploy(),
            "downloads_active": active_dl,
            "collections_count": len(collections_list),
            "collections_active": active_colls,
        }

    def handle_nxm_uri(self, uri: str) -> dict[str, Any]:
        """Parse an nxm:// URI (mod or collection), auto-switch game if supported, and handle."""
        parsed = parse_nexus_input(uri, default_domain=self.active_game.nexus_domain)
        target_spec = get_game_by_nexus_domain(str(parsed.get("domain") or ""))
        switched_game = False
        if target_spec is not None and target_spec.id != self.active_game_id:
            self.switch_game(target_spec.id)
            switched_game = True

        if parsed["type"] == "collection_nxm":
            inspect_res = self.collection_manager.inspect_collection(
                uri,
                revision=parsed.get("revision"),
                domain=str(parsed.get("domain") or self.active_game.nexus_domain),
                fetch_manifest=False,
            )
            return {
                "mode": "collection",
                "parsed": parsed,
                "collection": inspect_res["collection"],
                "inspect": inspect_res,
                "game_id": self.active_game_id,
                "switched_game": switched_game,
                "unsupported_domain": target_spec is None,
            }

        res = self.download_manager.handle_nxm_uri(uri)
        res["mode"] = "nxm"
        res["game_id"] = self.active_game_id
        res["switched_game"] = switched_game
        res["unsupported_domain"] = target_spec is None
        return res

    def get_nexus_client(self) -> NexusClient:
        self.download_manager.client.api_key = self.config_mgr.get().nexus_api_key
        return self.download_manager.client

    def get_rate_limits(self) -> dict[str, Any]:
        return self.download_manager.client.get_rate_limits()

    def needs_deploy(self) -> bool:
        """Compare current enabled mods' winning files (including per-file overrides) against deployed files."""
        winners, _grouped, _overrides = resolve_winning_files(self.store)
        desired: dict[str, tuple[int, str]] = {}
        for norm, row in winners.items():
            src = str(Path(row["staging_path"]) / row["rel_path"])
            desired[norm] = (int(row["mod_id"]), src)

        deployed_rows = self.store.list_deployed_files()
        deployed: dict[str, tuple[int, str]] = {
            str(r["norm_path"]): (int(r["mod_id"]), str(r["source_path"]))
            for r in deployed_rows
        }
        return desired != deployed

    def list_local_archives(self) -> list[dict[str, Any]]:
        """Scan configured downloads directory and optional watch directory for archives."""
        cfg = self.config_mgr.get()
        dirs_to_scan: list[tuple[Path, str]] = [(cfg.effective_downloads_dir(), "downloads")]
        if cfg.watch_downloads_dir:
            watch_dir = Path(cfg.watch_downloads_dir).expanduser()
            dirs_to_scan.append((watch_dir, "watched"))

        seen: set[Path] = set()
        archives: list[dict[str, Any]] = []
        for directory, source in dirs_to_scan:
            if not directory.is_dir():
                continue
            try:
                for entry in directory.iterdir():
                    if not entry.is_file() or not is_archive_filename(entry.name):
                        continue
                    try:
                        resolved = entry.resolve()
                    except OSError:
                        resolved = entry
                    if resolved in seen:
                        continue
                    seen.add(resolved)
                    try:
                        st = entry.stat()
                    except OSError:
                        continue
                    archives.append(
                        {
                            "name": entry.name,
                            "path": str(entry),
                            "size": st.st_size,
                            "mtime": st.st_mtime,
                            "source": source,
                        }
                    )
            except OSError:
                continue

        archives.sort(key=lambda item: item["mtime"], reverse=True)
        return archives

    def _maybe_auto_deploy(self, cfg: AppConfig, force_deploy: bool | None = None) -> dict[str, Any] | None:
        should_deploy = cfg.auto_deploy_on_change if force_deploy is None else bool(force_deploy)
        if not should_deploy:
            return None
        try:
            res = deploy_mods(cfg, self.store)
            self.broker.publish("deploy_complete", {"action": "deploy", **res})
            return res
        except DeployError as exc:
            return {"error": str(exc)}

    def _stage_and_register_mod(
        self,
        *,
        archive_path: Path,
        analysis: dict[str, Any],
        metadata: dict[str, Any],
        download_id: str | None = None,
        fomod_selections: dict[str, Any] | list[Any] | None = None,
        auto_deploy: bool | None = None,
    ) -> dict[str, Any]:
        cfg = self.config_mgr.get()
        mod_name = str(metadata.get("name") or "").strip() or derive_mod_name(archive_path.name)
        slug = slugify_name(mod_name)
        staging_root = cfg.effective_staging_dir()
        staging_dir = staging_root / f"mod_{uuid.uuid4().hex[:10]}_{slug}"

        try:
            if analysis.get("has_fomod") and analysis.get("fomod_root"):
                staged_files = install_fomod(
                    Path(analysis["fomod_root"]),
                    fomod_selections if fomod_selections is not None else {},
                    staging_dir,
                    normalize_case=cfg.normalize_case,
                )
            else:
                staged_files = stage_directory(
                    Path(analysis["content_root"]),
                    staging_dir,
                    normalize_case=cfg.normalize_case,
                )
        except Exception:
            if staging_dir.exists():
                shutil.rmtree(staging_dir, ignore_errors=True)
            raise

        nexus_mod_id = metadata.get("nexus_mod_id")
        nexus_file_id = metadata.get("nexus_file_id")
        try:
            nexus_mod_id = int(nexus_mod_id) if nexus_mod_id not in (None, "") else None
        except (TypeError, ValueError):
            nexus_mod_id = None
        try:
            nexus_file_id = int(nexus_file_id) if nexus_file_id not in (None, "") else None
        except (TypeError, ValueError):
            nexus_file_id = None

        with self._game_lock:
            spec = get_game(cfg.active_game)
            mod = self.store.create_mod(
                name=mod_name,
                staging_path=str(staging_dir),
                version=str(metadata.get("version") or ""),
                author=str(metadata.get("author") or ""),
                summary=str(metadata.get("summary") or ""),
                nexus_mod_id=nexus_mod_id,
                nexus_file_id=nexus_file_id,
                nexus_domain=str(metadata.get("nexus_domain") or spec.nexus_domain),
                category=str(metadata.get("category") or ""),
                picture_url=str(metadata.get("picture_url") or ""),
                archive_path=str(archive_path),
                enabled=True,
                notes=str(metadata.get("notes") or ""),
                files=staged_files,
            )

            if download_id:
                dl = self.store.get_download(download_id)
                if dl is not None:
                    dl["status"] = "installed"
                    saved_dl = self.store.upsert_download(dl)
                    self.broker.publish("download_update", saved_dl)

            deploy_res = self._maybe_auto_deploy(cfg, force_deploy=auto_deploy)
        payload = {
            "status": "installed",
            "mod": mod,
            "file_count": len(staged_files),
            "deploy": deploy_res,
        }
        self.broker.publish("install_complete", payload)
        return payload

    def prepare_install_session(
        self,
        archive_path: Path,
        *,
        download_id: str | None = None,
        metadata: dict[str, Any] | None = None,
        auto_commit: bool = False,
    ) -> dict[str, Any]:
        archive = Path(archive_path).expanduser()
        if not archive.is_file():
            raise ArchiveError(f"Archive file does not exist: {archive}")

        meta: dict[str, Any] = dict(metadata or {})
        if download_id:
            dl = self.store.get_download(download_id)
            if dl is not None:
                if not meta.get("name") and dl.get("mod_name"):
                    meta["name"] = dl["mod_name"]
                if meta.get("nexus_mod_id") is None and dl.get("nexus_mod_id") is not None:
                    meta["nexus_mod_id"] = dl["nexus_mod_id"]
                if meta.get("nexus_file_id") is None and dl.get("nexus_file_id") is not None:
                    meta["nexus_file_id"] = dl["nexus_file_id"]

        cfg = self.config_mgr.get()
        spec = get_game(cfg.active_game)
        # Extract on disk (under staging/.tmp) rather than RAM-backed /tmp tmpfs on Arch Linux
        tmp_parent = cfg.effective_staging_dir() / ".tmp"
        tmp_parent.mkdir(parents=True, exist_ok=True)
        temp_dir = Path(tempfile.mkdtemp(prefix="vaultlink_install_", dir=str(tmp_parent)))
        try:
            extract_archive(archive, temp_dir)
            if is_f4se_directory(temp_dir, game_id=spec.id):
                InstallSessionManager.cleanup_temp_dir(temp_dir)
                se_status = get_f4se_status(cfg)
                return {
                    "status": "f4se_detected",
                    "se_detected": True,
                    "se_name": spec.se_name,
                    "archive_path": str(archive),
                    "f4se_status": se_status,
                    "se_status": se_status,
                    "message": (
                        f"This archive contains {spec.se_name} ({spec.se_full_name}), "
                        f"which installs into your {spec.display_name} game root instead of Data/."
                    ),
                }
            analysis = analyze_extracted_layout(temp_dir)
            fomod_spec: dict[str, Any] | None = None
            if analysis.get("has_fomod") and analysis.get("fomod_root"):
                fomod_spec = parse_fomod(Path(analysis["fomod_root"]))

            if not str(meta.get("name") or "").strip():
                fomod_name = str(fomod_spec.get("module_name") or "").strip() if fomod_spec else ""
                meta["name"] = fomod_name or derive_mod_name(archive.name)
            meta["archive_path"] = str(archive)
            if download_id:
                meta["download_id"] = download_id
            if not meta.get("nexus_mod_id"):
                inferred_id = infer_nexus_mod_id_from_filename(archive.name)
                if inferred_id:
                    meta["nexus_mod_id"] = inferred_id

            scan_root = Path(analysis["content_root"]) if analysis.get("content_root") else temp_dir
            dep_check = check_archive_dependencies(
                scan_root,
                cfg,
                self.store,
                nexus_mod_id=int(meta["nexus_mod_id"]) if meta.get("nexus_mod_id") else None,
                domain=str(meta.get("nexus_domain") or spec.nexus_domain),
                archive_name=archive.name,
                has_fomod=bool(analysis.get("has_fomod")),
            )

            if analysis.get("has_fomod"):
                sid = self.sessions.create(
                    temp_dir=temp_dir,
                    archive_path=archive,
                    analysis=analysis,
                    fomod=fomod_spec,
                    metadata=meta,
                    download_id=download_id,
                    dependency_check=dep_check,
                )
                return {
                    "status": "fomod_required",
                    "session_id": sid,
                    "analysis": analysis,
                    "fomod": fomod_spec,
                    "metadata": meta,
                    "dependency_check": dep_check,
                }

            if auto_commit and not dep_check.get("has_missing"):
                try:
                    return self._stage_and_register_mod(
                        archive_path=archive,
                        analysis=analysis,
                        metadata=meta,
                        download_id=download_id,
                    )
                finally:
                    InstallSessionManager.cleanup_temp_dir(temp_dir)

            sid = self.sessions.create(
                temp_dir=temp_dir,
                archive_path=archive,
                analysis=analysis,
                fomod=None,
                metadata=meta,
                download_id=download_id,
                dependency_check=dep_check,
            )
            return {
                "status": "ready",
                "session_id": sid,
                "analysis": analysis,
                "metadata": meta,
                "dependency_check": dep_check,
            }
        except Exception:
            InstallSessionManager.cleanup_temp_dir(temp_dir)
            raise

    def commit_install_session(
        self,
        session_id: str,
        *,
        name: str | None = None,
        version: str | None = None,
        author: str | None = None,
        notes: str | None = None,
        fomod_selections: dict[str, Any] | list[Any] | None = None,
        auto_deploy: bool | None = None,
        ignore_missing_dependencies: bool = False,
    ) -> dict[str, Any]:
        session = self.sessions.get(session_id)
        if session is None:
            raise ValueError(f"Install session not found or expired: {session_id}")
        dep_check = session.get("dependency_check") or {}
        if dep_check.get("has_hard_missing") and not ignore_missing_dependencies:
            raise ValueError(
                dep_check.get("summary")
                or "Missing required dependencies. Acknowledge missing dependencies to install anyway."
            )

        meta = dict(session["metadata"])
        if name is not None and str(name).strip():
            meta["name"] = str(name).strip()
        if version is not None:
            meta["version"] = str(version)
        if author is not None:
            meta["author"] = str(author)
        if notes is not None:
            meta["notes"] = str(notes)

        result = self._stage_and_register_mod(
            archive_path=session["archive_path"],
            analysis=session["analysis"],
            metadata=meta,
            download_id=session["download_id"],
            fomod_selections=fomod_selections,
            auto_deploy=auto_deploy,
        )
        self.sessions.delete(session_id)
        return result


class VaultLinkServer(ThreadingHTTPServer):
    """Multi-threaded local HTTP server hosting VaultLink's REST API and web UI."""

    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        app: VaultLinkApp,
        server_file: Path | None = None,
        *,
        require_auth: bool = False,
    ) -> None:
        self.app = app
        self.server_file = server_file or get_app_paths()["server_file"]
        self.require_auth = bool(require_auth)
        self.shutdown_event = threading.Event()
        super().__init__(server_address, VaultLinkRequestHandler)

    def server_close(self) -> None:
        self.shutdown_event.set()
        try:
            self.app.collection_manager.stop_all()
        except Exception:
            pass
        try:
            self.app.sessions.cleanup_all()
        except Exception:
            pass
        remove_server_info(self.server_file)
        super().server_close()


def _extract_multipart_boundary(content_type: str) -> bytes | None:
    match = re.search(r'boundary=(?:"([^"]+)"|([^;\s]+))', content_type, flags=re.IGNORECASE)
    if not match:
        return None
    raw = match.group(1) or match.group(2)
    return raw.encode("latin-1") if raw else None


def _parse_content_disposition(header_val: str) -> tuple[str, str | None]:
    name_match = re.search(r'\bname="([^"]*)"', header_val)
    field_name = name_match.group(1) if name_match else ""

    filename: str | None = None
    fn_star = re.search(r"\bfilename\*=(?:UTF-8''|utf-8'')([^;\r\n]+)", header_val)
    if fn_star:
        filename = urllib.parse.unquote(fn_star.group(1).strip().strip('"'))
    else:
        fn_match = re.search(r'\bfilename="([^"]*)"', header_val)
        if fn_match:
            filename = fn_match.group(1)
        else:
            fn_bare = re.search(r"\bfilename=([^;\r\n]+)", header_val)
            if fn_bare:
                filename = fn_bare.group(1).strip()
    return field_name, filename


def _stream_multipart_upload(
    rfile: Any,
    content_length: int,
    boundary: bytes,
    downloads_dir: Path,
) -> tuple[Path | None, dict[str, str]]:
    """Pure-Python streaming multipart/form-data parser (Python 3.14-safe, no cgi)."""
    delim = b"--" + boundary
    end_delim = delim + b"--"
    newline_delim = b"\r\n" + delim
    buf = b""
    remaining = content_length
    chunk_size = 65536

    def read_more() -> bool:
        nonlocal buf, remaining
        if remaining <= 0:
            return False
        to_read = min(chunk_size, remaining)
        data = rfile.read(to_read)
        if not data:
            remaining = 0
            return False
        remaining -= len(data)
        buf += data
        return True

    # Seek to initial boundary
    while delim not in buf:
        if not read_more():
            raise ValueError("Invalid multipart/form-data payload: missing boundary.")
        if len(buf) > 256 * 1024 and delim not in buf:
            buf = buf[-(len(delim) + 4) :]

    idx = buf.find(delim)
    buf = buf[idx + len(delim) :]

    fields: dict[str, str] = {}
    saved_file_path: Path | None = None

    while True:
        while len(buf) < 4 and read_more():
            pass
        if buf.startswith(b"--"):
            break
        if buf.startswith(b"\r\n"):
            buf = buf[2:]
        elif buf.startswith(b"\n"):
            buf = buf[1:]

        # Read part headers up to CRLFCRLF
        while b"\r\n\r\n" not in buf:
            if not read_more():
                raise ValueError("Malformed multipart/form-data part headers.")
            if len(buf) > 64 * 1024:
                raise ValueError("Multipart part headers exceed maximum size.")

        header_end = buf.find(b"\r\n\r\n")
        header_block = buf[:header_end].decode("utf-8", errors="replace")
        buf = buf[header_end + 4 :]

        part_headers: dict[str, str] = {}
        for line in header_block.splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                part_headers[k.strip().lower()] = v.strip()

        disp = part_headers.get("content-disposition", "")
        field_name, filename = _parse_content_disposition(disp)

        is_file_part = filename is not None and filename != ""
        out_fp = None
        dest_path: Path | None = None
        field_chunks: list[bytes] = []
        field_bytes = 0

        if is_file_part and saved_file_path is None:
            safe_name = sanitize_filename(filename or "upload.zip", fallback="upload.zip")
            dest_path = unique_file_path(downloads_dir, safe_name)
            out_fp = dest_path.open("wb")

        # Stream part body until \r\n--boundary
        keep_tail = len(newline_delim) + 2
        try:
            while True:
                b_idx = buf.find(newline_delim)
                if b_idx != -1:
                    chunk = buf[:b_idx]
                    if out_fp is not None:
                        out_fp.write(chunk)
                    elif not is_file_part and field_name:
                        field_bytes += len(chunk)
                        if field_bytes > MAX_MULTIPART_FIELD_BYTES:
                            raise ValueError("Multipart form field exceeds maximum allowed size.")
                        field_chunks.append(chunk)
                    buf = buf[b_idx + len(newline_delim) :]
                    break

                if len(buf) > keep_tail:
                    flush_len = len(buf) - keep_tail
                    chunk = buf[:flush_len]
                    buf = buf[flush_len:]
                    if out_fp is not None:
                        out_fp.write(chunk)
                    elif not is_file_part and field_name:
                        field_bytes += len(chunk)
                        if field_bytes > MAX_MULTIPART_FIELD_BYTES:
                            raise ValueError("Multipart form field exceeds maximum allowed size.")
                        field_chunks.append(chunk)

                if not read_more():
                    # Handle final boundary without leading CRLF edge case
                    end_idx = buf.find(end_delim)
                    if end_idx != -1:
                        tail = buf[:end_idx].rstrip(b"\r\n")
                        if out_fp is not None:
                            out_fp.write(tail)
                        elif not is_file_part and field_name:
                            field_bytes += len(tail)
                            if field_bytes > MAX_MULTIPART_FIELD_BYTES:
                                raise ValueError("Multipart form field exceeds maximum allowed size.")
                            field_chunks.append(tail)
                        buf = b"--"
                    else:
                        raise ValueError("Unexpected EOF in multipart/form-data upload.")
                    break
        except Exception:
            if out_fp is not None:
                out_fp.close()
            if dest_path is not None:
                dest_path.unlink(missing_ok=True)
            raise
        finally:
            if out_fp is not None:
                out_fp.close()

        if dest_path is not None:
            saved_file_path = dest_path
        elif not is_file_part and field_name:
            fields[field_name] = b"".join(field_chunks).decode("utf-8", errors="replace").strip()

    return saved_file_path, fields


def _browse_filesystem(raw_path: str, include_files: bool, cfg: AppConfig) -> dict[str, Any]:
    home = Path.home()
    if raw_path:
        target = Path(raw_path).expanduser()
    else:
        target = home

    if not target.exists():
        raise ValueError(f"Path does not exist: {target}")
    if not target.is_dir():
        target = target.parent

    try:
        resolved = target.resolve()
    except OSError:
        resolved = target

    dirs: list[dict[str, Any]] = []
    files: list[dict[str, Any]] = []
    try:
        for entry in resolved.iterdir():
            try:
                is_dir = entry.is_dir()
            except OSError:
                continue
            if is_dir:
                detected_spec = detect_game_in_dir(entry)
                dirs.append(
                    {
                        "name": entry.name,
                        "path": str(entry),
                        "is_dir": True,
                        "is_archive": False,
                        "is_valid_fo4": bool(detected_spec and detected_spec.id == DEFAULT_GAME_ID),
                        "is_valid_game": detected_spec is not None,
                        "detected_game_id": detected_spec.id if detected_spec else "",
                        "detected_game_name": detected_spec.display_name if detected_spec else "",
                    }
                )
            elif include_files and is_archive_filename(entry.name):
                try:
                    st = entry.stat()
                    size = st.st_size
                    mtime = st.st_mtime
                except OSError:
                    size = 0
                    mtime = 0.0
                files.append(
                    {
                        "name": entry.name,
                        "path": str(entry),
                        "is_dir": False,
                        "is_archive": True,
                        "is_valid_fo4": False,
                        "size": size,
                        "mtime": mtime,
                    }
                )
    except PermissionError as exc:
        raise ValueError(f"Permission denied reading directory: {resolved}") from exc
    except OSError as exc:
        raise ValueError(f"Unable to read directory '{resolved}': {exc}") from exc

    dirs.sort(key=lambda e: (e["name"].startswith("."), e["name"].lower()))
    files.sort(key=lambda e: (e["name"].startswith("."), e["name"].lower()))

    parent = str(resolved.parent) if resolved.parent != resolved else None

    spec = get_game(cfg.active_game)
    quick_candidates: list[tuple[str, Path]] = [("Home", home)]
    if cfg.install_path:
        quick_candidates.append((f"{spec.display_name} Install", Path(cfg.install_path).expanduser()))
    quick_candidates.extend(
        [
            ("Steam (Default)", home / ".local" / "share" / "Steam" / "steamapps" / "common"),
            ("Steam Root", home / ".local" / "share" / "Steam"),
            (
                "Flatpak Steam",
                home
                / ".var"
                / "app"
                / "com.valvesoftware.Steam"
                / ".local"
                / "share"
                / "Steam"
                / "steamapps"
                / "common",
            ),
            (
                "Flatpak Steam Root",
                home / ".var" / "app" / "com.valvesoftware.Steam" / ".local" / "share" / "Steam",
            ),
            (
                "Flatpak Steam Data",
                home / ".var" / "app" / "com.valvesoftware.Steam" / "data" / "Steam",
            ),
            ("/mnt", Path("/mnt")),
            ("/media", Path("/media")),
            ("/run/media", Path("/run/media")),
            *(
                [(f"/media/{os.environ['USER']}", Path("/media") / os.environ["USER"])]
                if os.environ.get("USER")
                else []
            ),
            *(
                [(f"/run/media/{os.environ['USER']}", Path("/run/media") / os.environ["USER"])]
                if os.environ.get("USER")
                else []
            ),
            ("Downloads", home / "Downloads"),
            ("VaultLink Downloads", cfg.effective_downloads_dir()),
        ]
    )

    seen_ql: set[str] = set()
    quick_links: list[dict[str, str]] = []
    for label, p in quick_candidates:
        if not p.is_dir():
            continue
        p_str = str(p)
        if p_str in seen_ql:
            continue
        seen_ql.add(p_str)
        quick_links.append({"label": label, "path": p_str})

    return {
        "path": str(resolved),
        "parent": parent,
        "entries": dirs + files,
        "quick_links": quick_links,
    }


def _native_file_pick(mode: str, title: str, start_path: str) -> dict[str, Any]:
    if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        return {"available": False, "path": None, "cancelled": False}

    pick_mode = "file" if mode == "file" else "directory"
    dialog_title = title or ("Select Mod Archive" if pick_mode == "file" else "Select Folder")

    start = Path(start_path).expanduser() if start_path else Path.home()
    if not start.exists():
        start = Path.home()

    zenity = shutil.which("zenity")
    if zenity:
        cmd = [zenity, "--file-selection", f"--title={dialog_title}"]
        if pick_mode == "directory":
            cmd.append("--directory")
            start_arg = str(start if start.is_dir() else start.parent).rstrip("/") + "/"
            cmd.append(f"--filename={start_arg}")
        else:
            start_arg = str(start) + ("/" if start.is_dir() else "")
            cmd.append(f"--filename={start_arg}")
            cmd.append(
                "--file-filter=Mod Archives | *.zip *.7z *.rar *.fomod *.tar.gz *.tgz *.tar.xz *.tar.bz2 *.tar.zst *.tar"
            )
            cmd.append("--file-filter=All files | *")
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=300, check=False)
            if proc.returncode == 0:
                picked = proc.stdout.strip()
                return {"available": True, "path": picked or None, "cancelled": not bool(picked)}
            return {"available": True, "path": None, "cancelled": True}
        except (OSError, subprocess.SubprocessError):
            return {"available": False, "path": None, "cancelled": False}

    kdialog = shutil.which("kdialog")
    if kdialog:
        if pick_mode == "directory":
            start_dir = str(start if start.is_dir() else start.parent)
            cmd = [kdialog, "--getexistingdirectory", start_dir, "--title", dialog_title]
        else:
            cmd = [
                kdialog,
                "--getopenfilename",
                str(start),
                "Mod Archives (*.zip *.7z *.rar *.fomod *.tar.gz *.tgz *.tar.xz *.tar.bz2 *.tar.zst *.tar)",
                "--title",
                dialog_title,
            ]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=300, check=False)
            if proc.returncode == 0:
                picked = proc.stdout.strip()
                return {"available": True, "path": picked or None, "cancelled": not bool(picked)}
            return {"available": True, "path": None, "cancelled": True}
        except (OSError, subprocess.SubprocessError):
            return {"available": False, "path": None, "cancelled": False}

    return {"available": False, "path": None, "cancelled": False}


class VaultLinkRequestHandler(BaseHTTPRequestHandler):
    """HTTP request router for static web UI assets, JSON REST API, and SSE stream."""

    protocol_version = "HTTP/1.1"

    @property
    def app(self) -> VaultLinkApp:
        return self.server.app  # type: ignore[attr-defined]

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        if os.environ.get("F04MM_DEBUG"):
            sys.stderr.write(f"[VaultLink] {self.address_string()} - {format % args}\n")

    # ---------- Response Helpers ----------

    def _send_security_headers(self, *, include_csp: bool = False) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        if include_csp:
            self.send_header("Content-Security-Policy", _CSP_HEADER)

    def _validate_request_origin(self) -> str | None:
        """Enforce loopback Host header (DNS rebinding guard) and same-origin checks (CSRF guard).

        Returns an error string if the request must be rejected with 403, or None if allowed.
        """
        host_hdr = self.headers.get("Host", "")
        if host_hdr:
            hostname = _extract_host_without_port(host_hdr)
            if hostname not in _LOOPBACK_HOSTS:
                return f"Forbidden Host header '{host_hdr}'. VaultLink only accepts local loopback requests."

        sec_fetch_site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if sec_fetch_site == "cross-site":
            return "Cross-site requests to VaultLink are forbidden."

        origin_hdr = (self.headers.get("Origin") or "").strip()
        if origin_hdr and origin_hdr.lower() != "null":
            try:
                parsed_origin = urllib.parse.urlparse(origin_hdr)
            except ValueError:
                return "Malformed Origin header."
            orig_host = (parsed_origin.hostname or "").lower()
            server_port = int(self.server.server_address[1])
            orig_port = parsed_origin.port or (443 if parsed_origin.scheme == "https" else 80)
            if (
                parsed_origin.scheme not in ("http", "https")
                or orig_host not in _LOOPBACK_HOSTS
                or orig_port != server_port
            ):
                return f"Cross-origin request from '{origin_hdr}' is forbidden."
        elif origin_hdr.lower() == "null":
            return "Requests with 'Origin: null' are forbidden."

        return None

    def _send_json(self, status: int, data: Any, *, close_connection: bool = False) -> None:
        raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        if close_connection:
            self.send_header("Connection", "close")
            self.close_connection = True
        self._send_security_headers(include_csp=False)
        self.end_headers()
        self.wfile.write(raw)

    def _send_bytes(self, status: int, data: bytes, content_type: str, cache: str = "no-cache") -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", cache)
        self._send_security_headers(include_csp=content_type.startswith("text/html"))
        self.end_headers()
        self.wfile.write(data)

    def _send_error_json(
        self,
        status: int,
        message: str,
        *,
        close_connection: bool = False,
        **extra: Any,
    ) -> None:
        payload: dict[str, Any] = {"error": message}
        payload.update(extra)
        self._send_json(status, payload, close_connection=close_connection)

    def _read_json_body(self) -> dict[str, Any]:
        length_str = self.headers.get("Content-Length", "0")
        try:
            length = int(length_str)
        except ValueError as exc:
            raise ValueError("Invalid Content-Length header.") from exc
        if length <= 0:
            return {}
        if length > MAX_JSON_BODY_BYTES:
            raise ValueError("JSON request body is too large.")
        raw = self.rfile.read(length)
        if not raw.strip():
            return {}
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError(f"Invalid JSON body: {exc}") from exc
        if not isinstance(parsed, dict):
            raise ValueError("JSON body must be an object.")
        return parsed

    # ---------- HTTP Method Dispatch ----------

    def do_OPTIONS(self) -> None:
        self.send_response(HTTPStatus.NO_CONTENT)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:
        self._dispatch("GET")

    def do_POST(self) -> None:
        self._dispatch("POST")

    def do_PATCH(self) -> None:
        self._dispatch("PATCH")

    def do_DELETE(self) -> None:
        self._dispatch("DELETE")

    def _extract_session_cookie(self) -> str:
        raw_cookie = self.headers.get("Cookie", "")
        if not raw_cookie:
            return ""
        for part in raw_cookie.split(";"):
            item = part.strip()
            if item.startswith("vaultlink_session="):
                return item.split("=", 1)[1].strip()
        return ""

    def _is_authenticated(self) -> bool:
        if not getattr(self.server, "require_auth", False):
            return True
        expected = self.app.api_token
        if not expected:
            return True
        hdr_tok = (self.headers.get("X-VaultLink-Token") or "").strip()
        if hdr_tok and hmac.compare_digest(hdr_tok, expected):
            return True
        cookie_tok = self._extract_session_cookie()
        if cookie_tok and hmac.compare_digest(cookie_tok, expected):
            return True
        return False

    def _dispatch(self, method: str) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)

        origin_err = self._validate_request_origin()
        if origin_err is not None:
            self._send_error_json(403, origin_err, close_connection=True)
            return

        # Bootstrap authenticated HttpOnly session cookie when launched with /?token=<api_token>
        if (
            method == "GET"
            and path in ("", "/", "/index.html")
            and getattr(self.server, "require_auth", False)
            and "token" in qs
        ):
            provided = str((qs.get("token") or [""])[0]).strip()
            if provided and self.app.api_token and hmac.compare_digest(provided, self.app.api_token):
                self.send_response(302)
                self.send_header("Location", "/")
                self.send_header(
                    "Set-Cookie",
                    f"vaultlink_session={self.app.api_token}; HttpOnly; SameSite=Strict; Path=/",
                )
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", "0")
                self._send_security_headers(include_csp=False)
                self.end_headers()
                return
            self._send_error_json(401, "Invalid VaultLink session token.", close_connection=True)
            return

        try:
            if not path.startswith("/api/"):
                if method == "GET":
                    if path in ("", "/", "/index.html") and not self._is_authenticated():
                        self._send_error_json(
                            401,
                            "VaultLink session token required. Launch VaultLink via ./f04mm.py.",
                            close_connection=True,
                        )
                        return
                    self._handle_static(path)
                else:
                    self._send_error_json(405, "Method not allowed.", close_connection=True)
                return

            if not self._is_authenticated():
                self._send_error_json(
                    401,
                    "Unauthorized: missing or invalid X-VaultLink-Token.",
                    close_connection=True,
                )
                return

            if method == "GET":
                self._route_get(path, qs)
            elif method == "POST":
                self._route_post(path, qs)
            elif method == "PATCH":
                self._route_patch(path, qs)
            elif method == "DELETE":
                self._route_delete(path, qs)
            else:
                self._send_error_json(405, "Method not allowed.")
        except NexusAPIError as exc:
            status = exc.status_code if 400 <= exc.status_code <= 599 else 502
            self._send_error_json(
                status,
                str(exc),
                is_premium_required=exc.is_premium_required,
            )
        except F4SEError as exc:
            code = exc.status_code if 400 <= exc.status_code <= 599 else 400
            extra: dict[str, Any] = {}
            if exc.is_premium_required:
                extra["is_premium_required"] = True
            if exc.manual_url:
                extra["manual_url"] = exc.manual_url
            self._send_error_json(code, str(exc), **extra)
        except LookupError as exc:
            self._send_error_json(404, str(exc))
        except (ValueError, ArchiveError, FomodError, DeployError, SorterError) as exc:
            self._send_error_json(400, str(exc))
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass
        except Exception as exc:
            sys.stderr.write(f"[VaultLink] Unhandled error on {method} {path}: {exc}\n")
            self._send_error_json(500, f"Internal server error: {exc}")

    # ---------- Static Files ----------

    def _handle_static(self, path: str) -> None:
        rel = "index.html" if path in ("", "/") else path.lstrip("/")
        web_root = self.app.web_dir.resolve()
        try:
            target = (web_root / rel).resolve()
        except OSError:
            self._send_error_json(400, "Invalid path.")
            return

        if not target.is_relative_to(web_root):
            self._send_error_json(403, "Access denied.")
            return

        if not target.is_file():
            self._send_error_json(404, "Static file not found.")
            return

        ctype = STATIC_CONTENT_TYPES.get(target.suffix.lower())
        if not ctype:
            guessed, _ = mimetypes.guess_type(str(target))
            ctype = guessed or "application/octet-stream"

        data = target.read_bytes()
        cache_hdr = "no-cache"
        if rel == "index.html" and getattr(self.server, "require_auth", False) and self.app.api_token:
            html_text = data.decode("utf-8", errors="replace")
            meta_tag = f'  <meta name="vaultlink-token" content="{self.app.api_token}" />\n</head>'
            if "</head>" in html_text:
                html_text = html_text.replace("</head>", meta_tag, 1)
            data = html_text.encode("utf-8")
            cache_hdr = "no-store"
        self._send_bytes(200, data, ctype, cache=cache_hdr)

    # ---------- GET Routes ----------

    def _route_get(self, path: str, qs: dict[str, list[str]]) -> None:
        if path == "/api/events":
            self._handle_sse()
            return

        if path == "/api/games":
            do_discover = parse_bool_param((qs.get("discover") or ["0"])[0], default=False)
            self._send_json(
                200,
                {
                    "active_game": self.app.active_game_id,
                    "games": self.app.build_games_summary(discover=do_discover),
                },
            )
            return

        if path == "/api/status":
            self._send_json(200, self.app.build_status_payload())
            return

        if path == "/api/discover":
            discover_all = parse_bool_param((qs.get("all") or ["0"])[0], default=False)
            if discover_all:
                by_game = {
                    gid: [asdict(item) for item in items]
                    for gid, items in discover_all_games().items()
                }
                active_gid = self.app.active_game_id
                self._send_json(
                    200,
                    {
                        "game_id": active_gid,
                        "installs": by_game.get(active_gid, []),
                        "by_game": by_game,
                    },
                )
                return
            req_game = (qs.get("game") or [""])[0].strip() or self.app.active_game_id
            spec = get_game(req_game)
            installs = [asdict(item) for item in discover_game_installs(spec.id)]
            self._send_json(200, {"game_id": spec.id, "installs": installs})
            return

        if path == "/api/config":
            self._send_json(200, self.app.config_mgr.get().to_public_dict())
            return

        if path == "/api/fs/browse":
            raw_path = (qs.get("path") or [""])[0]
            include_files = parse_bool_param((qs.get("files") or ["0"])[0], default=False)
            data = _browse_filesystem(raw_path, include_files, self.app.config_mgr.get())
            self._send_json(200, data)
            return

        if path == "/api/health":
            cfg = self.app.config_mgr.get()
            self._send_json(200, run_health_checks(cfg, self.app.store))
            return

        if path == "/api/display":
            cfg = self.app.config_mgr.get()
            self._send_json(200, get_display_settings(cfg))
            return

        if path in ("/api/f4se/status", "/api/script-extender/status"):
            cfg = self.app.config_mgr.get()
            self._send_json(200, get_f4se_status(cfg))
            return

        if path in ("/api/f4se/releases", "/api/script-extender/releases"):
            cfg = self.app.config_mgr.get()
            status = get_f4se_status(cfg)
            self._send_json(
                200,
                fetch_official_releases(
                    status.get("game_runtime", ""),
                    nexus_api_key=cfg.nexus_api_key,
                    game_id=cfg.active_game,
                ),
            )
            return

        if path == "/api/nexus/trending":
            cfg = self.app.config_mgr.get()
            if not cfg.nexus_api_key:
                self._send_error_json(401, "Nexus Mods API key is required.")
                return
            spec = get_game(cfg.active_game)
            client = self.app.get_nexus_client()
            mods = client.get_trending(spec.nexus_domain)
            self._send_json(
                200,
                {
                    "game_id": spec.id,
                    "domain": spec.nexus_domain,
                    "mods": mods,
                    "rate_limits": client.get_rate_limits(),
                },
            )
            return

        if path == "/api/downloads":
            self._send_json(
                200,
                {
                    "downloads": self.app.download_manager.list_downloads(),
                    "local_archives": self.app.list_local_archives(),
                },
            )
            return

        if path == "/api/collections":
            cfg = self.app.config_mgr.get()
            self._send_json(
                200,
                {
                    "collections": self.app.collection_manager.list_collections(include_items=False),
                    "is_premium": bool(cfg.nexus_api_key and (cfg.nexus_user or {}).get("is_premium")),
                    "has_api_key": bool(cfg.nexus_api_key),
                    "game_id": cfg.active_game,
                },
            )
            return

        if path == "/api/collections/browse":
            q_str = (qs.get("q") or [""])[0]
            sort_str = (qs.get("sort") or ["endorsements"])[0]
            domain_str = (qs.get("domain") or [""])[0].strip() or None
            try:
                count_val = int((qs.get("count") or ["12"])[0])
            except ValueError:
                count_val = 12
            try:
                offset_val = int((qs.get("offset") or ["0"])[0])
            except ValueError:
                offset_val = 0
            include_adult = parse_bool_param((qs.get("adult") or ["1"])[0], default=True)
            res = self.app.collection_manager.browse_collections(
                domain=domain_str,
                search=q_str,
                sort=sort_str,
                count=count_val,
                offset=offset_val,
                include_adult=include_adult,
            )
            self._send_json(200, res)
            return

        m_coll = re.fullmatch(r"/api/collections/([^/]+)", path)
        if m_coll:
            cid = urllib.parse.unquote(m_coll.group(1))
            detail = self.app.collection_manager.get_collection_detail(cid)
            if detail is None:
                self._send_error_json(404, f"Collection '{cid}' not found.")
                return
            self._send_json(200, {"collection": detail})
            return

        if path == "/api/fomod-image":
            self._handle_fomod_image(qs)
            return

        if path == "/api/mods":
            self._send_json(
                200,
                {
                    "mods": self.app.store.list_mods(),
                    "conflicts": detect_conflicts(self.app.store),
                    "deployed_count": len(self.app.store.list_deployed_files()),
                    "needs_deploy": self.app.needs_deploy(),
                },
            )
            return

        m = re.fullmatch(r"/api/mods/(\d+)", path)
        if m:
            mod_id = int(m.group(1))
            mod = self.app.store.get_mod(mod_id)
            if mod is None:
                self._send_error_json(404, f"Mod #{mod_id} not found.")
                return
            self._send_json(200, {"mod": mod, "files": self.app.store.get_mod_files(mod_id)})
            return

        if path == "/api/mods/dependencies":
            cfg = self.app.config_mgr.get()
            self._send_json(200, check_all_enabled_mods_dependencies(cfg, self.app.store))
            return

        if path == "/api/conflicts":
            self._send_json(200, detect_conflicts(self.app.store))
            return

        if path == "/api/plugins":
            cfg = self.app.config_mgr.get()
            payload = scan_and_sync_plugins(
                cfg, self.app.store, persist=not self.app.needs_deploy()
            )
            payload["masterlist"] = get_masterlist_status(cfg.active_game)
            self._send_json(200, payload)
            return

        self._send_error_json(404, f"Unknown endpoint: {path}")

    def _handle_fomod_image(self, qs: dict[str, list[str]]) -> None:
        session_id = (qs.get("session") or [""])[0].strip()
        rel_raw = (qs.get("path") or [""])[0].strip()
        if not session_id or not rel_raw:
            self._send_error_json(400, "Missing 'session' or 'path' query parameter.")
            return

        session = self.app.sessions.get(session_id)
        if session is None:
            self._send_error_json(404, "Install session not found.")
            return

        fomod_root_str = session.get("analysis", {}).get("fomod_root")
        if not fomod_root_str:
            self._send_error_json(404, "Session has no FOMOD root.")
            return

        fomod_root = Path(fomod_root_str).resolve()
        cleaned = rel_raw.replace("\\", "/").lstrip("/")
        parts = [p for p in cleaned.split("/") if p and p != "."]
        if not parts or ".." in parts:
            self._send_error_json(403, "Invalid FOMOD image path.")
            return

        candidate = resolve_ci_subpath(fomod_root, *parts)
        try:
            resolved = candidate.resolve()
        except OSError:
            self._send_error_json(404, "Image not found.")
            return

        if not resolved.is_relative_to(fomod_root):
            self._send_error_json(403, "Image path escapes FOMOD root.")
            return
        if not resolved.is_file():
            self._send_error_json(404, "Image file not found.")
            return

        safe_raster_types = {
            ".png": "image/png",
            ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg",
            ".webp": "image/webp",
            ".gif": "image/gif",
            ".bmp": "image/bmp",
        }
        ctype = safe_raster_types.get(resolved.suffix.lower())
        if not ctype:
            self._send_error_json(415, "Unsupported FOMOD image format.")
            return
        self._send_bytes(200, resolved.read_bytes(), ctype)

    def _handle_sse(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.send_header("X-Accel-Buffering", "no")
        self._send_security_headers(include_csp=False)
        self.end_headers()

        q = self.app.broker.subscribe()
        shutdown_event: threading.Event = getattr(self.server, "shutdown_event", threading.Event())
        try:
            self.wfile.write(b": connected\n\n")
            self.wfile.flush()
            while not shutdown_event.is_set():
                try:
                    event_type, payload = q.get(timeout=15.0)
                    msg = f"event: {event_type}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
                    self.wfile.write(msg.encode("utf-8"))
                    self.wfile.flush()
                except queue.Empty:
                    self.wfile.write(b": heartbeat\n\n")
                    self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass
        finally:
            self.app.broker.unsubscribe(q)

    # ---------- POST Routes ----------

    def _route_post(self, path: str, qs: dict[str, list[str]]) -> None:
        if path == "/api/install/upload":
            self._handle_install_upload(qs)
            return

        if path in ("/api/f4se/upload", "/api/script-extender/upload"):
            self._handle_f4se_upload(qs)
            return

        body = self._read_json_body()

        if path == "/api/games/select":
            game_id = str(body.get("game_id") or "").strip()
            if not game_id:
                raise ValueError("Missing 'game_id'.")
            status_payload = self.app.switch_game(game_id)
            self._send_json(200, status_payload)
            return

        if path == "/api/games/auto-configure":
            overwrite = bool(body.get("overwrite", False))
            game_ids = body.get("game_ids")
            res = self.app.auto_configure_games(overwrite=overwrite, game_ids=game_ids)
            self._send_json(200, res)
            return

        if path == "/api/display":
            cfg = self.app.config_mgr.get()
            if "width" not in body or "height" not in body:
                self._send_error_json(400, "width and height are required.")
                return
            vsync_val = body.get("vsync")
            vsync_arg = None if vsync_val is None else bool(vsync_val)
            res = save_display_settings(
                cfg,
                width=body["width"],
                height=body["height"],
                mode=str(body.get("mode", "fullscreen")),
                location_x=body.get("location_x", 0),
                location_y=body.get("location_y", 0),
                vsync=vsync_arg,
            )
            self._send_json(200, res)
            return

        if path == "/api/config":
            old_cfg = self.app.config_mgr.get()
            updates: dict[str, Any] = {}
            for key in CONFIG_UPDATABLE_FIELDS:
                if key in body:
                    updates[key] = body[key]

            if "deploy_method" in updates and updates["deploy_method"] not in VALID_DEPLOY_METHODS:
                raise ValueError(
                    f"Invalid deploy_method '{updates['deploy_method']}'. "
                    f"Expected one of: {', '.join(sorted(VALID_DEPLOY_METHODS))}."
                )

            if "install_path" in updates:
                new_install = str(updates["install_path"] or "").strip()
                updates["install_path"] = new_install
                explicit_pfx = str(updates.get("proton_prefix", "")).strip() if "proton_prefix" in updates else ""
                if new_install and new_install != old_cfg.install_path and not explicit_pfx:
                    discovered_pfx = discover_proton_prefix(
                        Path(new_install).expanduser(), game_id=old_cfg.active_game
                    )
                    if discovered_pfx is not None:
                        updates["proton_prefix"] = str(discovered_pfx)
                elif new_install and not old_cfg.proton_prefix and not explicit_pfx:
                    discovered_pfx = discover_proton_prefix(
                        Path(new_install).expanduser(), game_id=old_cfg.active_game
                    )
                    if discovered_pfx is not None:
                        updates["proton_prefix"] = str(discovered_pfx)

            cfg = self.app.config_mgr.update(**updates)
            self._send_json(
                200,
                {
                    "config": cfg.to_public_dict(),
                    "health": run_health_checks(cfg, self.app.store),
                },
            )
            return

        if path == "/api/fs/native-pick":
            mode = str(body.get("mode") or "directory")
            title = str(body.get("title") or "")
            start_path = str(body.get("start_path") or "")
            self._send_json(200, _native_file_pick(mode, title, start_path))
            return

        if path == "/api/health/fix":
            check_id = str(body.get("check_id") or "").strip()
            if not check_id:
                raise ValueError("Missing 'check_id'.")
            cfg = self.app.config_mgr.get()
            res = apply_fix(
                check_id,
                cfg,
                self.app.config_mgr,
                self.app.store,
                launcher_script=self.app.launcher_script,
            )
            self._send_json(200, res)
            return

        if path in ("/api/f4se/install-official", "/api/script-extender/install-official"):
            cfg = self.app.config_mgr.get()
            url = str(body.get("url") or "").strip()
            raw_fid = body.get("nexus_file_id")
            nexus_file_id = int(raw_fid) if raw_fid not in (None, "", 0) else None
            allow_mismatch = bool(body.get("allow_mismatch", False))
            enable_steam_shim = bool(body.get("enable_steam_shim", False))
            res = install_official_f4se(
                cfg,
                url=url,
                nexus_file_id=nexus_file_id,
                allow_mismatch=allow_mismatch,
                enable_steam_shim=enable_steam_shim,
            )
            self.app.broker.publish("f4se_updated", res)
            self._send_json(200, {**res, "health": run_health_checks(cfg, self.app.store)})
            return

        if path in ("/api/f4se/install-archive", "/api/script-extender/install-archive"):
            archive_path_raw = str(body.get("archive_path") or "").strip()
            if not archive_path_raw:
                raise ValueError("Missing 'archive_path'.")
            cfg = self.app.config_mgr.get()
            archive_path = Path(archive_path_raw).expanduser()
            allow_mismatch = bool(body.get("allow_mismatch", True))
            enable_steam_shim = bool(body.get("enable_steam_shim", False))
            res = install_f4se_from_archive(
                archive_path,
                cfg,
                allow_mismatch=allow_mismatch,
                enable_steam_shim=enable_steam_shim,
            )
            self.app.broker.publish("f4se_updated", res)
            self._send_json(200, {**res, "health": run_health_checks(cfg, self.app.store)})
            return

        if path in ("/api/f4se/steam-shim", "/api/script-extender/steam-shim"):
            if "enabled" not in body:
                raise ValueError("Missing 'enabled'.")
            cfg = self.app.config_mgr.get()
            res = set_steam_launcher_shim(cfg, enabled=bool(body["enabled"]))
            self.app.broker.publish("f4se_updated", res)
            self._send_json(200, {**res, "health": run_health_checks(cfg, self.app.store)})
            return

        if path in ("/api/f4se/launch", "/api/script-extender/launch"):
            cfg = self.app.config_mgr.get()
            deploy_res = None
            if bool(body.get("auto_deploy", False)):
                ignore_missing = bool(body.get("ignore_missing_dependencies", False))
                dep_report = check_all_enabled_mods_dependencies(cfg, self.app.store)
                if dep_report.get("has_missing") and not ignore_missing:
                    self._send_error_json(
                        409,
                        dep_report.get("summary") or "Missing dependencies detected across enabled mods.",
                        missing_dependencies=True,
                        dependency_report=dep_report,
                    )
                    return
                deploy_res = deploy_mods(cfg, self.app.store)
                self.app.broker.publish("deploy_complete", deploy_res)
            method = str(body.get("method") or "auto").strip().lower()
            auto_enable_shim = bool(body.get("auto_enable_shim", True))
            res = launch_via_f4se(cfg, method=method, auto_enable_shim=auto_enable_shim)
            if res.get("shim_auto_enabled"):
                self.app.broker.publish("f4se_updated", res)
            self._send_json(
                200,
                {
                    **res,
                    "deploy": deploy_res,
                    "needs_deploy": self.app.needs_deploy(),
                    "health": run_health_checks(cfg, self.app.store),
                },
            )
            return

        if path == "/api/nexus/login":
            api_key = str(body.get("api_key") or "").strip()
            if not api_key:
                raise ValueError("API key cannot be empty.")
            client = NexusClient(api_key)
            raw_user = client.validate_key()
            user = {
                k: v
                for k, v in raw_user.items()
                if k not in ("key", "api_key", "email")
            }
            cfg = self.app.config_mgr.update(nexus_api_key=api_key, nexus_user=user)
            self.app.download_manager.client.api_key = api_key
            rl = client.get_rate_limits()
            with self.app.download_manager.client._rl_lock:
                self.app.download_manager.client._rate_limits.update(rl)
            self._send_json(
                200,
                {
                    "user": user,
                    "config": cfg.to_public_dict(),
                    "rate_limits": rl,
                },
            )
            return

        if path == "/api/nexus/logout":
            cfg = self.app.config_mgr.update(nexus_api_key="", nexus_user={})
            self.app.download_manager.client.api_key = ""
            self._send_json(200, {"config": cfg.to_public_dict()})
            return

        if path == "/api/nexus/lookup":
            raw_input = str(body.get("input") or "").strip()
            active_spec = self.app.active_game
            parsed = parse_nexus_input(raw_input, default_domain=active_spec.nexus_domain)
            if parsed["type"] in ("collection_url", "collection_nxm"):
                inspect_res = self.app.collection_manager.inspect_collection(
                    raw_input,
                    revision=parsed.get("revision"),
                    domain=str(parsed.get("domain") or active_spec.nexus_domain),
                    fetch_manifest=False,
                )
                self._send_json(
                    200,
                    {
                        "mode": "collection",
                        **inspect_res,
                    },
                )
                return
            if parsed["type"] == "nxm":
                res = self.app.handle_nxm_uri(raw_input)
                self.app.broker.publish("nxm_received", {"uri": raw_input, **res})
                self._send_json(
                    200,
                    {
                        "mode": "nxm",
                        "parsed": res["parsed"],
                        "download": res["download"],
                        "game_id": res.get("game_id"),
                        "switched_game": res.get("switched_game", False),
                        "unsupported_domain": res.get("unsupported_domain", False),
                    },
                )
                return

            cfg = self.app.config_mgr.get()
            if not cfg.nexus_api_key:
                self._send_error_json(
                    401,
                    "Nexus Mods API key is required to look up mods. Add your API key in Settings.",
                )
                return

            client = self.app.get_nexus_client()
            domain = str(parsed["domain"])
            mod_id = int(parsed["mod_id"])
            mod_data = client.get_mod(mod_id, domain=domain)
            files_data = client.get_mod_files(mod_id, domain=domain)
            files_list: list[dict[str, Any]] = []
            for f in files_data.get("files", []):
                if isinstance(f, dict):
                    item = dict(f)
                    fid = item.get("file_id") or item.get("id")
                    item["manual_url"] = manual_nexus_download_url(
                        domain, mod_id, int(fid) if fid is not None else None
                    )
                    files_list.append(item)

            matched_spec = get_game_by_nexus_domain(domain)
            domain_mismatch = bool(matched_spec and matched_spec.id != active_spec.id)
            is_premium = bool((cfg.nexus_user or {}).get("is_premium", False))
            if domain_mismatch and matched_spec is not None:
                advice_cfg = cfg.for_game(matched_spec.id)
                advice_store = self.app.get_store(matched_spec.id)
            else:
                advice_cfg = cfg
                advice_store = self.app.store
            advice = analyze_nexus_mod(mod_data, files_list, advice_cfg, advice_store)
            self._send_json(
                200,
                {
                    "mode": "mod",
                    "parsed": parsed,
                    "mod": mod_data,
                    "files": files_list,
                    "is_premium": is_premium,
                    "advice": advice,
                    "domain_mismatch": domain_mismatch,
                    "mismatch_game": game_spec_to_dict(matched_spec) if domain_mismatch and matched_spec else None,
                    "rate_limits": client.get_rate_limits(),
                },
            )
            return

        if path == "/api/nexus/download":
            if body.get("mod_id") is None or body.get("file_id") is None:
                raise ValueError("Both 'mod_id' and 'file_id' are required.")
            mod_id = int(body["mod_id"])
            file_id = int(body["file_id"])
            domain = str(body.get("domain") or self.app.active_game.nexus_domain)
            mod_name = str(body.get("mod_name") or "")
            file_name = str(body.get("file_name") or "")
            key = body.get("key")
            expires = body.get("expires")
            try:
                dl = self.app.download_manager.start_nexus_download(
                    mod_id=mod_id,
                    file_id=file_id,
                    domain=domain,
                    mod_name=mod_name,
                    file_name=file_name,
                    key=str(key) if key else None,
                    expires=str(expires) if expires else None,
                )
            except NexusAPIError as exc:
                if exc.is_premium_required:
                    self._send_error_json(
                        403,
                        str(exc),
                        is_premium_required=True,
                        manual_url=manual_nexus_download_url(domain, mod_id, file_id),
                    )
                    return
                raise
            self._send_json(200, {"download": dl, "rate_limits": self.app.get_rate_limits()})
            return

        if path == "/api/nexus/nxm":
            uri = str(body.get("uri") or "").strip()
            if not uri:
                raise ValueError("Missing 'uri'.")
            res = self.app.handle_nxm_uri(uri)
            res["sse_subscribers"] = self.app.broker.subscriber_count()
            if res.get("mode") == "collection":
                self.app.broker.publish("collection_nxm_received", {"uri": uri, **res})
            else:
                self.app.broker.publish("nxm_received", {"uri": uri, **res})
            self._send_json(200, res)
            return

        if path == "/api/collections/inspect":
            raw_input = str(body.get("input") or body.get("slug") or "").strip()
            if not raw_input:
                raise ValueError("Enter a Nexus Collection URL, slug, or nxm:// link.")
            raw_rev = body.get("revision")
            rev_int = int(raw_rev) if raw_rev not in (None, "", 0) else None
            domain_arg = str(body.get("domain") or "").strip() or None
            fetch_manifest = bool(body.get("fetch_manifest", False))
            include_adult = bool(body.get("include_adult", True))
            res = self.app.collection_manager.inspect_collection(
                raw_input,
                revision=rev_int,
                domain=domain_arg,
                fetch_manifest=fetch_manifest,
                include_adult=include_adult,
            )
            self._send_json(200, res)
            return

        if path == "/api/collections/install":
            raw_input = str(body.get("input") or body.get("slug") or "").strip()
            if not raw_input:
                raise ValueError("Missing collection 'input' or 'slug'.")
            raw_rev = body.get("revision")
            rev_int = int(raw_rev) if raw_rev not in (None, "", 0) else None
            domain_arg = str(body.get("domain") or "").strip() or None
            selected_keys = body.get("selected_keys")
            if selected_keys is not None and not isinstance(selected_keys, list):
                raise ValueError("'selected_keys' must be a list of strings.")
            selected_indices = body.get("selected_indices")
            if selected_indices is not None and not isinstance(selected_indices, list):
                raise ValueError("'selected_indices' must be a list of integers.")
            coll = self.app.collection_manager.start_collection_install(
                raw_input,
                revision=rev_int,
                domain=domain_arg,
                include_optional=bool(body.get("include_optional", False)),
                selected_keys=[str(k) for k in selected_keys] if selected_keys is not None else None,
                selected_indices=[int(i) for i in selected_indices] if selected_indices is not None else None,
                skip_installed=bool(body.get("skip_installed", True)),
                auto_deploy=bool(body.get("auto_deploy", True)),
                concurrency=int(body.get("concurrency", 3) or 3),
                include_adult=bool(body.get("include_adult", True)),
            )
            self._send_json(200, {"collection": coll})
            return

        m_coll_pause = re.fullmatch(r"/api/collections/([^/]+)/pause", path)
        if m_coll_pause:
            cid = urllib.parse.unquote(m_coll_pause.group(1))
            coll = self.app.collection_manager.pause_collection(cid)
            self._send_json(200, {"collection": coll})
            return

        m_coll_resume = re.fullmatch(r"/api/collections/([^/]+)/resume", path)
        if m_coll_resume:
            cid = urllib.parse.unquote(m_coll_resume.group(1))
            retry_failed = bool(body.get("retry_failed", True))
            coll = self.app.collection_manager.resume_collection(cid, retry_failed=retry_failed)
            self._send_json(200, {"collection": coll})
            return

        m_coll_cancel = re.fullmatch(r"/api/collections/([^/]+)/cancel", path)
        if m_coll_cancel:
            cid = urllib.parse.unquote(m_coll_cancel.group(1))
            coll = self.app.collection_manager.cancel_collection(cid)
            self._send_json(200, {"collection": coll})
            return

        m_cancel = re.fullmatch(r"/api/downloads/([^/]+)/cancel", path)
        if m_cancel:
            dl_id = urllib.parse.unquote(m_cancel.group(1))
            cancelled = self.app.download_manager.cancel_download(dl_id)
            self._send_json(200, {"cancelled": cancelled, "id": dl_id})
            return

        if path == "/api/install/prepare":
            archive_path_raw = str(body.get("archive_path") or "").strip()
            if not archive_path_raw:
                raise ValueError("Missing 'archive_path'.")
            meta = {
                k: body[k]
                for k in (
                    "name",
                    "version",
                    "author",
                    "summary",
                    "nexus_mod_id",
                    "nexus_file_id",
                    "nexus_domain",
                    "category",
                    "picture_url",
                    "notes",
                )
                if k in body
            }
            res = self.app.prepare_install_session(
                Path(archive_path_raw),
                download_id=body.get("download_id"),
                metadata=meta,
                auto_commit=bool(body.get("auto_commit", False)),
            )
            self._send_json(200, res)
            return

        if path == "/api/install/commit":
            session_id = str(body.get("session_id") or "").strip()
            if not session_id:
                raise ValueError("Missing 'session_id'.")
            auto_deploy = body.get("auto_deploy") if "auto_deploy" in body else None
            res = self.app.commit_install_session(
                session_id,
                name=body.get("name"),
                version=body.get("version"),
                author=body.get("author"),
                notes=body.get("notes"),
                fomod_selections=body.get("fomod_selections"),
                auto_deploy=bool(auto_deploy) if auto_deploy is not None else None,
                ignore_missing_dependencies=bool(body.get("ignore_missing_dependencies", False)),
            )
            self._send_json(200, res)
            return

        if path == "/api/mods/reorder":
            ordered_ids = body.get("ordered_ids")
            if not isinstance(ordered_ids, list):
                raise ValueError("'ordered_ids' must be a list of mod IDs.")
            int_ids = [int(mid) for mid in ordered_ids]
            self.app.store.set_mod_priorities(int_ids)
            cfg = self.app.config_mgr.get()
            self.app._maybe_auto_deploy(cfg)
            self._send_json(
                200,
                {
                    "mods": self.app.store.list_mods(),
                    "conflicts": detect_conflicts(self.app.store),
                    "needs_deploy": self.app.needs_deploy(),
                },
            )
            return

        if path == "/api/deploy":
            with self.app._game_lock:
                cfg = self.app.config_mgr.get()
                ignore_missing = bool(body.get("ignore_missing_dependencies", False))
                dep_report = check_all_enabled_mods_dependencies(cfg, self.app.store)
                if dep_report.get("has_missing") and not ignore_missing:
                    self._send_error_json(
                        409,
                        dep_report.get("summary") or "Missing dependencies detected across enabled mods.",
                        missing_dependencies=True,
                        dependency_report=dep_report,
                    )
                    return
                res = deploy_mods(cfg, self.app.store)
                self.app.broker.publish("deploy_complete", {"action": "deploy", **res})
                self._send_json(
                    200,
                    {
                        "deploy": res,
                        "conflicts": detect_conflicts(self.app.store),
                        "needs_deploy": self.app.needs_deploy(),
                        "dependency_report": dep_report,
                    },
                )
            return

        if path == "/api/purge":
            with self.app._game_lock:
                cfg = self.app.config_mgr.get()
                res = purge_deployments(cfg, self.app.store)
                self.app.broker.publish("deploy_complete", {"action": "purge", **res})
                self._send_json(
                    200,
                    {
                        "purge": res,
                        "needs_deploy": self.app.needs_deploy(),
                    },
                )
            return

        if path == "/api/conflicts/override":
            norm_path = str(body.get("norm_path") or "").strip()
            if not norm_path:
                raise ValueError("Missing 'norm_path'.")
            raw_mid = body.get("mod_id")
            if raw_mid in (None, "", 0):
                self.app.store.clear_file_override(norm_path)
            else:
                mid = int(raw_mid)
                if self.app.store.get_mod(mid) is None:
                    self._send_error_json(404, f"Mod #{mid} not found.")
                    return
                self.app.store.set_file_override(norm_path, mid)
            self._send_json(
                200,
                {
                    "conflicts": detect_conflicts(self.app.store),
                    "needs_deploy": self.app.needs_deploy(),
                },
            )
            return

        if path == "/api/plugins/loot-update":
            cfg = self.app.config_mgr.get()
            ml = update_loot_masterlist(game_id=cfg.active_game)
            self._send_json(200, {"masterlist": ml})
            return

        if path == "/api/plugins/sort":
            cfg = self.app.config_mgr.get()
            if bool(body.get("update_masterlist", False)):
                update_loot_masterlist(game_id=cfg.active_game)
            loot_rules = load_cached_loot_rules(game_id=cfg.active_game)
            synced = scan_and_sync_plugins(
                cfg, self.app.store, persist=not self.app.needs_deploy()
            )
            input_plugins = synced["plugins"]
            if isinstance(body.get("enabled_map"), dict):
                emap = {str(k).lower(): bool(v) for k, v in body["enabled_map"].items()}
                for p in input_plugins:
                    low = str(p["filename"]).lower()
                    if low in emap and not p.get("is_official"):
                        p["enabled"] = emap[low]
            sorted_res = sort_plugins(input_plugins, loot_rules=loot_rules, game_id=cfg.active_game)
            write_res = None
            if bool(body.get("save", False)):
                write_res = write_plugins_files(cfg, self.app.store, sorted_res["plugins"])
                refreshed = scan_and_sync_plugins(cfg, self.app.store)
                sorted_res["plugins"] = refreshed["plugins"]
                sorted_res["full_plugin_count"] = refreshed["full_plugin_count"]
                sorted_res["medium_plugin_count"] = refreshed.get("medium_plugin_count", 0)
                sorted_res["light_plugin_count"] = refreshed["light_plugin_count"]
                sorted_res["warnings"] = refreshed["warnings"]
            self._send_json(200, {**sorted_res, "write": write_res})
            return

        if path == "/api/plugins/save":
            cfg = self.app.config_mgr.get()
            if "lock_plugins_txt" in body:
                cfg = self.app.config_mgr.update(lock_plugins_txt=bool(body["lock_plugins_txt"]))
            plugins_arg = body.get("plugins")
            if plugins_arg is not None and not isinstance(plugins_arg, list):
                raise ValueError("'plugins' must be a list.")
            write_res = write_plugins_files(cfg, self.app.store, plugins_arg)
            plugins_payload = scan_and_sync_plugins(cfg, self.app.store)
            plugins_payload["masterlist"] = get_masterlist_status(cfg.active_game)
            self._send_json(
                200,
                {
                    "write": write_res,
                    "plugins": plugins_payload,
                },
            )
            return

        self._send_error_json(404, f"Unknown endpoint: {path}")

    def _save_uploaded_archive(
        self,
        qs: dict[str, list[str]],
        *,
        default_filename: str = "uploaded_mod.zip",
    ) -> tuple[Path, dict[str, str]]:
        length_str = self.headers.get("Content-Length", "0")
        try:
            content_length = int(length_str)
        except ValueError as exc:
            raise ValueError("Invalid Content-Length header.") from exc
        if content_length <= 0:
            raise ValueError("Empty upload body.")
        if content_length > MAX_UPLOAD_BYTES:
            raise ValueError("Upload exceeds maximum allowed archive size.")

        cfg = self.app.config_mgr.get()
        downloads_dir = cfg.effective_downloads_dir()
        downloads_dir.mkdir(parents=True, exist_ok=True)

        content_type = self.headers.get("Content-Type", "")
        if "multipart/form-data" in content_type.lower():
            boundary = _extract_multipart_boundary(content_type)
            if not boundary:
                raise ValueError("Missing boundary in multipart/form-data Content-Type.")
            saved_path, fields = _stream_multipart_upload(
                self.rfile, content_length, boundary, downloads_dir
            )
            if saved_path is None:
                raise ValueError("No archive file found in multipart upload.")
            return saved_path, fields

        raw_name = (
            self.headers.get("X-Filename")
            or (qs.get("filename") or [""])[0]
            or default_filename
        )
        safe_name = sanitize_filename(raw_name, fallback=default_filename)
        dest_path = unique_file_path(downloads_dir, safe_name)
        remaining = content_length
        try:
            with dest_path.open("wb") as out_f:
                while remaining > 0:
                    chunk = self.rfile.read(min(65536, remaining))
                    if not chunk:
                        break
                    out_f.write(chunk)
                    remaining -= len(chunk)
        except Exception:
            dest_path.unlink(missing_ok=True)
            raise
        return dest_path, {}

    def _handle_install_upload(self, qs: dict[str, list[str]]) -> None:
        auto_commit = parse_bool_param((qs.get("auto_commit") or [None])[0], default=False)
        if self.headers.get("X-Auto-Commit"):
            auto_commit = parse_bool_param(self.headers.get("X-Auto-Commit"), default=auto_commit)

        saved_path, fields = self._save_uploaded_archive(qs, default_filename="uploaded_mod.zip")
        meta: dict[str, Any] = {}
        if fields.get("name"):
            meta["name"] = fields["name"]
        if fields.get("auto_commit"):
            auto_commit = parse_bool_param(fields["auto_commit"], default=auto_commit)

        res = self.app.prepare_install_session(
            saved_path,
            metadata=meta,
            auto_commit=auto_commit,
        )
        res["uploaded_archive"] = str(saved_path)
        self._send_json(200, res)

    def _handle_f4se_upload(self, qs: dict[str, list[str]]) -> None:
        cfg = self.app.config_mgr.get()
        spec = get_game(cfg.active_game)
        default_name = f"{spec.se_name.lower()}_upload.7z"
        saved_path, fields = self._save_uploaded_archive(qs, default_filename=default_name)
        enable_shim_raw = (qs.get("enable_steam_shim") or [None])[0]
        if enable_shim_raw is None and "enable_steam_shim" in fields:
            enable_shim_raw = fields.get("enable_steam_shim")
        enable_steam_shim = (
            parse_bool_param(enable_shim_raw, default=False)
            and bool(spec.se_supports_launcher_shim)
        )
        res = install_f4se_from_archive(
            saved_path,
            cfg,
            allow_mismatch=True,
            enable_steam_shim=enable_steam_shim,
        )
        self.app.broker.publish("f4se_updated", res)
        self._send_json(
            200,
            {
                **res,
                "archive_path": str(saved_path),
                "health": run_health_checks(cfg, self.app.store),
            },
        )

    # ---------- PATCH Routes ----------

    def _route_patch(self, path: str, _qs: dict[str, list[str]]) -> None:
        m = re.fullmatch(r"/api/mods/(\d+)", path)
        if not m:
            self._send_error_json(404, f"Unknown endpoint: {path}")
            return

        mod_id = int(m.group(1))
        body = self._read_json_body()
        allowed = {"enabled", "name", "version", "notes", "author", "summary", "category"}
        updates = {k: v for k, v in body.items() if k in allowed}
        updated = self.app.store.update_mod(mod_id, **updates)
        if updated is None:
            self._send_error_json(404, f"Mod #{mod_id} not found.")
            return

        if "enabled" in updates:
            self.app._maybe_auto_deploy(self.app.config_mgr.get())

        self._send_json(
            200,
            {
                "mod": updated,
                "needs_deploy": self.app.needs_deploy(),
            },
        )

    # ---------- DELETE Routes ----------

    def _route_delete(self, path: str, qs: dict[str, list[str]]) -> None:
        if path == "/api/conflicts/overrides":
            cleared = self.app.store.clear_all_file_overrides()
            self._send_json(
                200,
                {
                    "cleared": cleared,
                    "conflicts": detect_conflicts(self.app.store),
                    "needs_deploy": self.app.needs_deploy(),
                },
            )
            return

        if path in ("/api/f4se", "/api/script-extender"):
            cfg = self.app.config_mgr.get()
            res = uninstall_f4se(cfg)
            self.app.broker.publish("f4se_updated", res)
            self._send_json(200, {**res, "health": run_health_checks(cfg, self.app.store)})
            return

        m_dl = re.fullmatch(r"/api/downloads/([^/]+)", path)
        if m_dl:
            dl_id = urllib.parse.unquote(m_dl.group(1))
            delete_file = parse_bool_param((qs.get("delete_file") or ["0"])[0], default=False)
            deleted = self.app.download_manager.delete_download(dl_id, delete_file=delete_file)
            if not deleted:
                self._send_error_json(404, f"Download '{dl_id}' not found.")
                return
            self._send_json(200, {"deleted": True, "id": dl_id})
            return

        m_coll_del = re.fullmatch(r"/api/collections/([^/]+)", path)
        if m_coll_del:
            cid = urllib.parse.unquote(m_coll_del.group(1))
            uninstall_mods = parse_bool_param((qs.get("uninstall_mods") or ["0"])[0], default=False)
            delete_archives = parse_bool_param((qs.get("delete_archives") or ["0"])[0], default=False)
            res = self.app.collection_manager.delete_collection(
                cid,
                uninstall_mods=uninstall_mods,
                delete_archives=delete_archives,
            )
            self._send_json(
                200,
                {
                    **res,
                    "needs_deploy": self.app.needs_deploy(),
                },
            )
            return

        m_sess = re.fullmatch(r"/api/install/session/([^/]+)", path)
        if m_sess:
            sid = urllib.parse.unquote(m_sess.group(1))
            deleted = self.app.sessions.delete(sid)
            self._send_json(200, {"deleted": deleted, "session_id": sid})
            return

        m_mod = re.fullmatch(r"/api/mods/(\d+)", path)
        if m_mod:
            mod_id = int(m_mod.group(1))
            delete_archive = parse_bool_param((qs.get("delete_archive") or ["0"])[0], default=False)
            with self.app._game_lock:
                cfg = self.app.config_mgr.get()
                res = uninstall_mod(mod_id, cfg, self.app.store, delete_archive=delete_archive)
                self._send_json(
                    200,
                    {
                        "result": res,
                        "mods": self.app.store.list_mods(),
                        "conflicts": detect_conflicts(self.app.store),
                        "needs_deploy": self.app.needs_deploy(),
                    },
                )
            return

        self._send_error_json(404, f"Unknown endpoint: {path}")


def create_server(
    host: str = "127.0.0.1",
    port: int = 8476,
    app: VaultLinkApp | None = None,
    *,
    write_runtime_file: bool = True,
    require_auth: bool | None = None,
    mode: str = "",
) -> tuple[VaultLinkServer, int]:
    """Bind a VaultLinkServer to (host, port), falling back to an available port on EADDRINUSE."""
    app_instance = app or VaultLinkApp()
    server_file = get_app_paths()["server_file"]
    enforce_auth = write_runtime_file if require_auth is None else bool(require_auth)

    candidates: list[int] = [port]
    if port != 0:
        candidates.extend(range(port + 1, port + 11))
        candidates.append(0)

    last_err: OSError | None = None
    for candidate_port in candidates:
        try:
            server = VaultLinkServer(
                (host, candidate_port),
                app_instance,
                server_file=server_file,
                require_auth=enforce_auth,
            )
            actual_port = int(server.server_address[1])
            if write_runtime_file:
                write_server_info(
                    host,
                    actual_port,
                    server_file=server_file,
                    token=app_instance.api_token if enforce_auth else "",
                    mode=mode,
                )
            return server, actual_port
        except OSError as exc:
            last_err = exc
            if exc.errno != errno.EADDRINUSE:
                raise

    assert last_err is not None
    raise last_err
