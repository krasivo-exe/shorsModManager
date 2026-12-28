"""Conflict detection, Linux case-aware mod deployment, purging, and uninstallation."""

from __future__ import annotations

import errno
import os
import shutil
from collections import defaultdict
from pathlib import Path
from typing import Any

from .archive import KNOWN_DATA_DIRS
from .config import AppConfig, StateStore, utc_now
from .games import get_game
from .paths import (
    GamePaths,
    find_case_insensitive,
    resolve_game_paths,
)

VALID_DEPLOY_METHODS: set[str] = {"symlink", "hardlink", "copy"}


class DeployError(Exception):
    """Raised when mod deployment, purging, or uninstallation cannot proceed."""


def resolve_winning_files(
    store: StateStore,
) -> tuple[dict[str, dict[str, Any]], dict[str, list[dict[str, Any]]], dict[str, int]]:
    """Compute winning file providers across enabled mods, honoring per-file overrides.

    Returns ``(winners_by_norm, providers_by_norm, active_overrides_by_norm)``.
    Within each ``norm_path``, providers are ordered by ``priority ASC, id ASC``;
    by default the last (highest-priority) provider wins unless an active per-file
    override pins another enabled provider.
    """
    rows = store.get_enabled_mod_files()
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    seen_mod_per_path: dict[str, set[int]] = defaultdict(set)

    for row in rows:
        norm = str(row["norm_path"])
        mid = int(row["mod_id"])
        if mid in seen_mod_per_path[norm]:
            continue
        seen_mod_per_path[norm].add(mid)
        grouped[norm].append(row)

    overrides = store.list_file_overrides()
    winners: dict[str, dict[str, Any]] = {}
    active_overrides: dict[str, int] = {}

    for norm, providers in grouped.items():
        pinned_mid = overrides.get(norm)
        winner_row = providers[-1]
        if pinned_mid is not None:
            matched = next((p for p in providers if int(p["mod_id"]) == int(pinned_mid)), None)
            if matched is not None:
                winner_row = matched
                active_overrides[norm] = int(pinned_mid)
        winners[norm] = winner_row

    return winners, grouped, active_overrides


def detect_conflicts(store: StateStore) -> dict[str, Any]:
    """Detect file-level conflicts across all enabled mods, including per-file overrides."""
    winners, grouped, active_overrides = resolve_winning_files(store)

    file_conflicts: list[dict[str, Any]] = []
    mod_stats: dict[int, dict[str, Any]] = {}

    def _ensure_mod_stat(mod_id: int) -> dict[str, Any]:
        if mod_id not in mod_stats:
            mod_stats[mod_id] = {
                "wins": 0,
                "losses": 0,
                "overrides_mods": set(),
                "overridden_by_mods": set(),
            }
        return mod_stats[mod_id]

    for norm_path in sorted(grouped.keys()):
        providers = grouped[norm_path]
        if len(providers) <= 1:
            continue

        winner_row = winners[norm_path]
        winner_mid = int(winner_row["mod_id"])
        pinned_mid = active_overrides.get(norm_path)
        loser_rows = [p for p in providers if int(p["mod_id"]) != winner_mid]

        winner_info = {
            "mod_id": winner_mid,
            "mod_name": str(winner_row["mod_name"]),
            "priority": int(winner_row["priority"]),
        }
        losers_info = [
            {
                "mod_id": int(lr["mod_id"]),
                "mod_name": str(lr["mod_name"]),
                "priority": int(lr["priority"]),
            }
            for lr in loser_rows
        ]
        providers_info = [
            {
                "mod_id": int(pr["mod_id"]),
                "mod_name": str(pr["mod_name"]),
                "priority": int(pr["priority"]),
                "is_winner": int(pr["mod_id"]) == winner_mid,
                "is_pinned": pinned_mid is not None and int(pr["mod_id"]) == pinned_mid,
            }
            for pr in reversed(providers)
        ]

        file_conflicts.append(
            {
                "norm_path": norm_path,
                "winner": winner_info,
                "losers": losers_info,
                "providers": providers_info,
                "is_overridden": pinned_mid is not None,
                "pinned_mod_id": pinned_mid,
            }
        )

        w_stat = _ensure_mod_stat(winner_info["mod_id"])
        w_stat["wins"] += 1
        for loser in losers_info:
            w_stat["overrides_mods"].add(loser["mod_name"])
            l_stat = _ensure_mod_stat(loser["mod_id"])
            l_stat["losses"] += 1
            l_stat["overridden_by_mods"].add(winner_info["mod_name"])

    by_mod: dict[int, dict[str, Any]] = {
        mid: {
            "wins": st["wins"],
            "losses": st["losses"],
            "overrides_mods": sorted(st["overrides_mods"], key=str.lower),
            "overridden_by_mods": sorted(st["overridden_by_mods"], key=str.lower),
        }
        for mid, st in mod_stats.items()
    }

    return {
        "total_conflicts": len(file_conflicts),
        "override_count": sum(1 for c in file_conflicts if c["is_overridden"]),
        "file_conflicts": file_conflicts,
        "by_mod": by_mod,
    }


def resolve_linux_target_path(
    data_dir: Path,
    rel_path: str,
    normalize_case: bool = True,
) -> tuple[Path, str]:
    """Resolve `rel_path` inside `data_dir` matching existing directories case-insensitively.

    Ensures deploying ``textures/foo.dds`` when ``Data/Textures`` already exists on
    case-sensitive Linux filesystems writes into ``Data/Textures/foo.dds`` instead
    of creating a duplicate ``Data/textures`` directory.
    """
    cleaned = rel_path.replace("\\", "/").lstrip("/")
    parts = [p for p in cleaned.split("/") if p and p != "."]
    if not parts:
        raise DeployError(f"Empty relative deployment path: {rel_path!r}")
    if ".." in parts:
        raise DeployError(f"Unsafe relative deployment path: {rel_path!r}")

    cur = data_dir
    actual_parts: list[str] = []

    for idx, seg in enumerate(parts[:-1]):
        found = find_case_insensitive(cur, seg)
        if found is not None and found.is_dir():
            cur = found
            actual_parts.append(found.name)
        else:
            out_seg = seg.lower() if (normalize_case and idx == 0 and seg.lower() in KNOWN_DATA_DIRS) else seg
            cur = cur / out_seg
            actual_parts.append(out_seg)

    fname = parts[-1]
    existing_leaf = find_case_insensitive(cur, fname)
    if existing_leaf is not None and (existing_leaf.is_file() or existing_leaf.is_symlink()):
        target_path = existing_leaf
        actual_parts.append(existing_leaf.name)
    else:
        target_path = cur / fname
        actual_parts.append(fname)

    return target_path, "/".join(actual_parts)


def _require_valid_paths(config: AppConfig) -> GamePaths:
    spec = get_game(config.active_game)
    g_paths = resolve_game_paths(config.install_path, config.proton_prefix, game_id=spec.id)
    if g_paths is None or not g_paths.install_dir.is_dir() or not g_paths.data_dir.is_dir():
        raise DeployError(
            f"Invalid {spec.display_name} installation path or Data directory not found. "
            f"Configure a valid {spec.display_name} install path before deploying."
        )
    return g_paths


def _remove_file_or_symlink(path: Path) -> bool:
    """Remove a file or (possibly broken) symlink. Returns True if removed."""
    if path.is_symlink() or path.is_file():
        try:
            path.unlink()
            return True
        except OSError:
            return False
    return False


def _prune_empty_dirs(start_dir: Path, stop_root: Path) -> None:
    """Remove empty directories upward from `start_dir` without removing `stop_root`."""
    try:
        stop_resolved = stop_root.resolve()
        cur = start_dir.resolve()
    except OSError:
        return

    while cur != stop_resolved and cur.is_relative_to(stop_resolved):
        if not cur.is_dir() or cur.is_symlink():
            break
        try:
            next(cur.iterdir())
            break  # Directory is non-empty
        except StopIteration:
            try:
                cur.rmdir()
            except OSError:
                break
            cur = cur.parent
        except OSError:
            break


def _restore_vanilla_backup(backup_path_str: str, target_path: Path, backup_root: Path) -> bool:
    """Restore a backed-up vanilla file to `target_path` if present."""
    if not backup_path_str:
        return False
    bp = Path(backup_path_str)
    if not (bp.exists() or bp.is_symlink()):
        return False
    try:
        target_path.parent.mkdir(parents=True, exist_ok=True)
        if target_path.is_symlink() or target_path.is_file():
            target_path.unlink()
        shutil.move(str(bp), str(target_path))
        _prune_empty_dirs(bp.parent, backup_root)
        return True
    except OSError:
        return False


def _is_deployment_intact(
    target_path: Path,
    source_path: Path,
    method: str,
    *,
    ignore_plugin_mtime: bool = False,
) -> bool:
    """Verify an existing deployed file on disk still matches source and method."""
    if not source_path.is_file():
        return False
    if method == "symlink":
        if not target_path.is_symlink():
            return False
        try:
            return os.readlink(target_path) == str(source_path)
        except OSError:
            return False
    if method == "hardlink":
        if target_path.is_symlink() or not target_path.is_file():
            return False
        try:
            return os.path.samefile(target_path, source_path)
        except OSError:
            return False
    if method == "copy":
        if target_path.is_symlink() or not target_path.is_file():
            return False
        try:
            st_t = target_path.stat()
            st_s = source_path.stat()
            if st_t.st_size != st_s.st_size:
                return False
            if ignore_plugin_mtime and target_path.suffix.lower() in (".esm", ".esl", ".esp"):
                return True
            return int(st_t.st_mtime) == int(st_s.st_mtime)
        except OSError:
            return False
    return False


def detect_unmanaged_data_plugins(config: AppConfig, store: StateStore) -> list[str]:
    """Return non-official, non-VaultLink-managed plugin filenames currently in Data/.

    Used to show users which manually installed plugins exist in Data/ and are
    guaranteed untouched when switching VaultLink profiles.
    """
    spec = get_game(config.active_game)
    paths = resolve_game_paths(config.install_path, config.proton_prefix, game_id=spec.id)
    if paths is None or not paths.data_dir.is_dir():
        return []

    official_lower = {m.lower() for m in spec.official_masters}
    cc_prefixes = tuple(p.lower() for p in spec.creation_club_prefixes)
    managed_lower = {
        Path(str(r.get("norm_path") or "")).name.lower()
        for r in store.list_deployed_files()
        if str(r.get("norm_path") or "").endswith((".esm", ".esl", ".esp"))
    }
    unmanaged: list[str] = []
    try:
        for entry in sorted(paths.data_dir.iterdir(), key=lambda p: p.name.lower()):
            if not (entry.is_file() or entry.is_symlink()):
                continue
            if entry.suffix.lower() not in (".esm", ".esl", ".esp"):
                continue
            low = entry.name.lower()
            if low in official_lower or low in managed_lower:
                continue
            if cc_prefixes and any(low.startswith(pref) for pref in cc_prefixes):
                continue
            unmanaged.append(entry.name)
    except OSError:
        return []
    return unmanaged


def _sync_plugins_after_deploy(
    config: AppConfig,
    store: StateStore,
    f4_paths: GamePaths,
    warnings: list[str] | None = None,
) -> None:
    if f4_paths.appdata_dir is None:
        return
    try:
        from . import plugins as plugins_mod

        synced = plugins_mod.scan_and_sync_plugins(config, store)
        plugins_mod.write_plugins_files(config, store, synced["plugins"])
    except Exception as exc:
        if warnings is not None:
            warnings.append(f"Plugin sync warning: {exc}")


def deploy_mods(config: AppConfig, store: StateStore) -> dict[str, Any]:
    """Deploy all enabled mods into the active game's `Data/` directory with vanilla backups."""
    f4_paths = _require_valid_paths(config)
    data_dir = f4_paths.data_dir
    vanilla_backup_root = config.effective_backups_dir() / "vanilla"

    effective_method = config.deploy_method if config.deploy_method in VALID_DEPLOY_METHODS else "symlink"
    warnings: list[str] = []
    if config.deploy_method not in VALID_DEPLOY_METHODS:
        warnings.append(
            f"Unknown deploy method '{config.deploy_method}'; falling back to 'symlink'."
        )

    # 1. Compute desired winning file map from enabled mods (priority + per-file overrides)
    desired, providers_by_norm, _active_overrides = resolve_winning_files(store)
    conflict_count = sum(1 for provs in providers_by_norm.values() if len(provs) > 1)

    # 2. Diff against previously deployed files
    # Pre-check cross-filesystem hardlink upfront to avoid churning symlinks on every deploy (e.g. SteamOS SD cards)
    exdev_warned = False
    if effective_method == "hardlink":
        try:
            staging_root = config.effective_staging_dir()
            if staging_root.stat().st_dev != data_dir.stat().st_dev:
                effective_method = "symlink"
                warnings.append(
                    "Hardlink requested across different filesystems (EXDEV); using symlinks instead."
                )
                exdev_warned = True
        except OSError:
            pass

    prev_rows = store.list_deployed_files()
    prev_by_norm: dict[str, dict[str, Any]] = {str(r["norm_path"]): r for r in prev_rows}

    removed_count = 0
    backed_up_count = 0
    carried_backups: dict[str, str] = {}
    kept_entries: dict[str, dict[str, Any]] = {}
    dirs_to_prune: set[Path] = set()

    spec = get_game(config.active_game)
    ignore_plugin_mtime = spec.load_order_mode == "timestamp"
    for norm_path, prev in prev_by_norm.items():
        prev_target = data_dir / prev["target_rel_path"]
        prev_backup = str(prev.get("backup_path", ""))

        if norm_path not in desired:
            if _remove_file_or_symlink(prev_target):
                removed_count += 1
            if prev_backup:
                _restore_vanilla_backup(prev_backup, prev_target, vanilla_backup_root)
            dirs_to_prune.add(prev_target.parent)
            continue

        want = desired[norm_path]
        want_source = Path(want["staging_path"]) / want["rel_path"]
        same_deployment = (
            int(prev["mod_id"]) == int(want["mod_id"])
            and str(prev["source_path"]) == str(want_source)
            and str(prev["method"]) == effective_method
            and _is_deployment_intact(
                prev_target,
                want_source,
                effective_method,
                ignore_plugin_mtime=ignore_plugin_mtime,
            )
        )
        if same_deployment:
            kept_entries[norm_path] = prev
        else:
            if prev_backup:
                carried_backups[norm_path] = prev_backup
            if _remove_file_or_symlink(prev_target):
                removed_count += 1
            dirs_to_prune.add(prev_target.parent)

    # 3. Deploy desired files
    new_entries: list[dict[str, Any]] = []
    now = utc_now()

    for norm_path in sorted(desired.keys()):
        if norm_path in kept_entries:
            new_entries.append(kept_entries[norm_path])
            continue

        want = desired[norm_path]
        src_path = Path(want["staging_path"]) / want["rel_path"]
        if not src_path.is_file():
            warnings.append(
                f"Missing staged file for mod '{want['mod_name']}': {want['rel_path']}"
            )
            if norm_path in carried_backups:
                restore_target, _ = resolve_linux_target_path(
                    data_dir, want["rel_path"], normalize_case=config.normalize_case
                )
                _restore_vanilla_backup(carried_backups[norm_path], restore_target, vanilla_backup_root)
            continue

        target_path, actual_rel = resolve_linux_target_path(
            data_dir, want["rel_path"], normalize_case=config.normalize_case
        )
        backup_path_str = carried_backups.get(norm_path, "")

        # Back up any unmanaged/vanilla file before overwriting it
        if target_path.is_symlink() or target_path.exists():
            if target_path.is_dir() and not target_path.is_symlink():
                warnings.append(f"Skipped '{actual_rel}': target path is an existing directory.")
                continue

            bp = vanilla_backup_root / norm_path
            bp.parent.mkdir(parents=True, exist_ok=True)
            if bp.exists() or bp.is_symlink():
                # Preserve existing original vanilla backup; remove unmanaged file in place
                _remove_file_or_symlink(target_path)
                if not backup_path_str:
                    backup_path_str = str(bp)
            else:
                try:
                    shutil.move(str(target_path), str(bp))
                except OSError as exc:
                    raise DeployError(
                        f"Failed to back up vanilla file '{target_path}' -> '{bp}': {exc}"
                    ) from exc
                backup_path_str = str(bp)
                backed_up_count += 1

        target_path.parent.mkdir(parents=True, exist_ok=True)

        used_method = effective_method
        if effective_method == "symlink":
            try:
                os.symlink(str(src_path), str(target_path))
            except OSError as exc:
                raise DeployError(
                    f"Failed to create symlink '{target_path}' -> '{src_path}': {exc}. "
                    "If your game library is on an exFAT/FAT32 SD card or USB drive, switch Deploy Method to 'copy' in Settings (or use ext4)."
                ) from exc
        elif effective_method == "hardlink":
            try:
                os.link(str(src_path), str(target_path))
            except OSError as exc:
                if exc.errno == errno.EXDEV:
                    try:
                        os.symlink(str(src_path), str(target_path))
                    except OSError as sym_exc:
                        raise DeployError(
                            f"Cross-filesystem fallback symlink failed for '{target_path}': {sym_exc}. "
                            "Switch Deploy Method to 'copy' in Settings if using exFAT/FAT32."
                        ) from sym_exc
                    used_method = "symlink"
                    effective_method = "symlink"
                    if not exdev_warned:
                        warnings.append(
                            "Hardlink failed across filesystems (EXDEV); fell back to symlinks."
                        )
                        exdev_warned = True
                else:
                    raise DeployError(
                        f"Failed to hardlink '{src_path}' -> '{target_path}': {exc}"
                    ) from exc
        elif effective_method == "copy":
            try:
                shutil.copy2(str(src_path), str(target_path))
            except OSError as exc:
                raise DeployError(
                    f"Failed to copy '{src_path}' -> '{target_path}': {exc}"
                ) from exc

        new_entries.append(
            {
                "norm_path": norm_path,
                "target_rel_path": actual_rel,
                "mod_id": int(want["mod_id"]),
                "source_path": str(src_path),
                "method": used_method,
                "backup_path": backup_path_str,
                "deployed_at": now,
            }
        )

    for d in sorted(dirs_to_prune, key=lambda p: len(p.parts), reverse=True):
        _prune_empty_dirs(d, data_dir)

    store.replace_deployed_files(new_entries)
    _sync_plugins_after_deploy(config, store, f4_paths, warnings)

    return {
        "deployed_count": len(new_entries),
        "removed_count": removed_count,
        "backed_up_count": backed_up_count,
        "conflict_count": conflict_count,
        "method": effective_method,
        "warnings": warnings,
    }


def purge_deployments(config: AppConfig, store: StateStore) -> dict[str, int]:
    """Remove all tracked deployed files, restore vanilla backups, and resync plugins.txt."""
    f4_paths = _require_valid_paths(config)
    data_dir = f4_paths.data_dir
    vanilla_backup_root = config.effective_backups_dir() / "vanilla"

    current = store.list_deployed_files()
    removed_count = 0
    restored_count = 0

    for row in current:
        target_path = data_dir / row["target_rel_path"]
        if _remove_file_or_symlink(target_path):
            removed_count += 1
        backup_path = str(row.get("backup_path", ""))
        if backup_path and _restore_vanilla_backup(backup_path, target_path, vanilla_backup_root):
            restored_count += 1
        _prune_empty_dirs(target_path.parent, data_dir)

    store.replace_deployed_files([])
    _sync_plugins_after_deploy(config, store, f4_paths)

    return {
        "removed_count": removed_count,
        "restored_count": restored_count,
    }


def uninstall_mod(
    mod_id: int,
    config: AppConfig,
    store: StateStore,
    delete_archive: bool = False,
) -> dict[str, Any]:
    """Uninstall a mod: clean deployed files, remove DB entry, staging dir, and optional archive."""
    mod = store.get_mod(mod_id)
    if mod is None:
        raise DeployError(f"Mod #{mod_id} not found.")

    staging_raw = str(mod.get("staging_path", ""))
    archive_raw = str(mod.get("archive_path", ""))
    mod_name = str(mod.get("name", ""))

    # Check if active game install path is currently valid so we can cleanly redeploy
    f4_paths = resolve_game_paths(
        config.install_path, config.proton_prefix, game_id=config.active_game
    )
    can_deploy = (
        f4_paths is not None
        and f4_paths.install_dir.is_dir()
        and f4_paths.data_dir.is_dir()
    )

    deploy_result: dict[str, Any] | None = None
    if can_deploy:
        # Disable first and redeploy BEFORE deleting the mod row so ON DELETE CASCADE
        # on deployed_files does not erase tracking records before files are removed
        # and overridden lower-priority mods / vanilla backups are restored.
        store.update_mod(mod_id, enabled=False)
        deploy_result = deploy_mods(config, store)

    store.delete_mod(mod_id)

    # Safely remove staging directory only if strictly inside effective_staging_dir
    staging_deleted = False
    if staging_raw:
        try:
            staging_root = config.effective_staging_dir().resolve()
            staging_path = Path(staging_raw).expanduser().resolve()
            if (
                staging_path != staging_root
                and staging_path.is_relative_to(staging_root)
                and staging_path.exists()
            ):
                shutil.rmtree(staging_path)
                staging_deleted = True
        except OSError:
            staging_deleted = False

    # Optionally delete the source archive file
    archive_deleted = False
    if delete_archive and archive_raw:
        try:
            archive_path = Path(archive_raw).expanduser()
            if archive_path.is_file():
                archive_path.unlink()
                archive_deleted = True
        except OSError:
            archive_deleted = False

    return {
        "deleted": True,
        "mod_id": mod_id,
        "mod_name": mod_name,
        "staging_deleted": staging_deleted,
        "archive_deleted": archive_deleted,
        "deploy_result": deploy_result,
    }
