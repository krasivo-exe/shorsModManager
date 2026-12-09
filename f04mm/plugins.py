"""Bethesda plugin (.esm/.esl/.esp) inspection, load-order management, and plugins.txt writer."""

from __future__ import annotations

import os
import stat
import struct
from pathlib import Path
from typing import Any

from .config import AppConfig, StateStore
from .games import DEFAULT_GAME_ID, GAMES, get_game
from .paths import find_case_insensitive, resolve_game_paths

# Preserved for Fallout 4 backward compatibility
OFFICIAL_MASTERS: list[str] = list(GAMES["fallout4"].official_masters)
OFFICIAL_MASTERS_LOWER: dict[str, int] = {
    name.lower(): idx for idx, name in enumerate(OFFICIAL_MASTERS)
}

PLUGIN_EXTENSIONS: set[str] = {".esm", ".esl", ".esp"}
FULL_PLUGIN_LIMIT = 254
TES4_HEADER_SIZE = 24
MAX_TES4_PAYLOAD_READ = 4 * 1024 * 1024  # 4 MiB safety cap
_TIMESTAMP_BASE_EPOCH = 1609459200  # 2021-01-01T00:00:00Z


def _official_masters_map(game_id: str = DEFAULT_GAME_ID) -> dict[str, int]:
    spec = get_game(game_id)
    return {name.lower(): idx for idx, name in enumerate(spec.official_masters)}


def _read_ccc_plugins(install_dir: Path | None, game_id: str = DEFAULT_GAME_ID) -> set[str]:
    """Read implicit Creation Club / official plugins from `<Game>.ccc` if present."""
    spec = get_game(game_id)
    if not install_dir or not spec.ccc_filename:
        return set()
    ccc_path = find_case_insensitive(install_dir, spec.ccc_filename)
    if ccc_path is None or not ccc_path.is_file():
        return set()
    entries: set[str] = set()
    try:
        for raw_line in ccc_path.read_text(encoding="utf-8-sig", errors="replace").splitlines():
            line = raw_line.strip()
            if line and not line.startswith("#"):
                entries.add(line.lower())
    except OSError:
        pass
    return entries


def inspect_plugin_header(path: Path, game_id: str = DEFAULT_GAME_ID) -> dict[str, Any]:
    """Read TES4 binary header and MAST subrecords from a Bethesda plugin safely.

    Honors game-specific flag semantics:
      - FO3 / FNV / Skyrim LE: 0x0001 Master only (no ESL/Medium).
      - Fallout 4 / Skyrim SE: 0x0001 Master, 0x0200 Light (ESL / FE slot).
      - Starfield: 0x0001 Master, 0x0100 Small/Light (FE), 0x0400 Medium (FD).
    """
    spec = get_game(game_id)
    official_map = _official_masters_map(spec.id)
    ext = path.suffix.lower()
    fname_lower = path.name.lower()
    is_official = fname_lower in official_map
    is_cc = (
        bool(spec.creation_club_prefixes)
        and any(fname_lower.startswith(pref) for pref in spec.creation_club_prefixes)
        and ext in PLUGIN_EXTENSIONS
        and not is_official
    )
    is_master = ext == ".esm" or (spec.supports_esl and ext == ".esl")
    is_light = spec.supports_esl and ext == ".esl"
    is_medium = False
    masters: list[str] = []
    size = 0

    try:
        size = path.stat().st_size
    except OSError:
        size = 0

    try:
        with path.open("rb") as fh:
            header = fh.read(TES4_HEADER_SIZE)
            if len(header) == TES4_HEADER_SIZE and header[:4] == b"TES4":
                data_size, flags = struct.unpack_from("<II", header, 4)
                if (flags & 0x00000001) != 0:
                    is_master = True
                if spec.supports_esl and spec.esl_flag and (flags & spec.esl_flag) != 0:
                    is_light = True
                if spec.supports_medium_masters and spec.medium_flag and (flags & spec.medium_flag) != 0:
                    is_medium = True
                    # Medium and Light are mutually exclusive in Starfield; Medium takes FD slot
                    if ext != ".esl":
                        is_light = False

                read_len = min(data_size, MAX_TES4_PAYLOAD_READ)
                if read_len > 0:
                    payload = fh.read(read_len)
                    offset = 0
                    payload_len = len(payload)
                    extended_size: int | None = None

                    while offset + 6 <= payload_len:
                        sub_type = payload[offset : offset + 4]
                        sub_size = struct.unpack_from("<H", payload, offset + 4)[0]
                        offset += 6

                        if sub_type == b"XXXX" and sub_size == 4 and offset + 4 <= payload_len:
                            extended_size = struct.unpack_from("<I", payload, offset)[0]
                            offset += 4
                            continue

                        if extended_size is not None:
                            sub_size = extended_size
                            extended_size = None

                        if offset + sub_size > payload_len:
                            break

                        if sub_type == b"MAST":
                            raw = payload[offset : offset + sub_size]
                            nul = raw.find(b"\x00")
                            if nul != -1:
                                raw = raw[:nul]
                            master_name = raw.decode("utf-8", errors="replace").strip()
                            if master_name and master_name not in masters:
                                masters.append(master_name)

                        offset += sub_size
    except (OSError, struct.error):
        pass

    return {
        "filename": path.name,
        "extension": ext,
        "is_master": is_master,
        "is_light": is_light,
        "is_medium": is_medium,
        "is_official": is_official,
        "is_cc": is_cc,
        "masters": masters,
        "size": size,
    }


def read_plugins_txt(path: Path | None, *, uses_asterisk: bool = True) -> list[tuple[str, bool]]:
    """Parse plugins.txt into a list of (filename, enabled) tuples."""
    if path is None or not path.is_file():
        return []
    try:
        text = path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return []

    entries: list[tuple[str, bool]] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if uses_asterisk:
            if line.startswith("*"):
                name = line[1:].strip()
                if name:
                    entries.append((name, True))
            else:
                entries.append((line, False))
        else:
            name = line[1:].strip() if line.startswith("*") else line
            if name:
                entries.append((name, True))
    return entries


def read_loadorder_txt(path: Path | None) -> list[str]:
    """Parse loadorder.txt into an ordered list of plugin filenames."""
    if path is None or not path.is_file():
        return []
    try:
        text = path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return []

    entries: list[str] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("*"):
            line = line[1:].strip()
        if line:
            entries.append(line)
    return entries


def _is_file_readonly(path: Path | None) -> bool:
    if path is None or not path.is_file():
        return False
    try:
        mode = path.stat().st_mode
        return (mode & stat.S_IWUSR) == 0
    except OSError:
        return False


def _ensure_writable(path: Path) -> None:
    if path.exists():
        try:
            mode = path.stat().st_mode
            if (mode & stat.S_IWUSR) == 0:
                os.chmod(path, 0o644)
        except OSError:
            pass


def scan_and_sync_plugins(
    config: AppConfig,
    store: StateStore,
    *,
    persist: bool = True,
) -> dict[str, Any]:
    """Scan Data/ for plugins, merge ordering/enabled state, validate masters, and optionally sync DB."""
    spec = get_game(config.active_game)
    official_map = _official_masters_map(spec.id)
    paths = resolve_game_paths(config.install_path, config.proton_prefix, game_id=spec.id)
    plugins_txt_str = str(paths.plugins_txt) if (paths and paths.plugins_txt) else ""

    if paths is None or not paths.data_dir.is_dir():
        return {
            "plugins": [],
            "full_plugin_count": 0,
            "medium_plugin_count": 0,
            "light_plugin_count": 0,
            "limit": spec.max_full_plugins,
            "supports_esl": spec.supports_esl,
            "supports_medium_masters": spec.supports_medium_masters,
            "load_order_mode": spec.load_order_mode,
            "warnings": [f"{spec.display_name} Data directory not configured or missing."],
            "plugins_txt_path": plugins_txt_str,
            "locked": False,
        }

    ccc_set = _read_ccc_plugins(paths.install_dir, spec.id)

    # 1. Discover plugin files directly inside Data/
    discovered: dict[str, dict[str, Any]] = {}
    plugin_mtimes: dict[str, float] = {}
    try:
        for entry in sorted(paths.data_dir.iterdir(), key=lambda p: p.name.lower()):
            if not entry.is_file():
                continue
            if entry.suffix.lower() not in PLUGIN_EXTENSIONS:
                continue
            key = entry.name.lower()
            if key not in discovered:
                discovered[key] = inspect_plugin_header(entry, game_id=spec.id)
                try:
                    plugin_mtimes[key] = entry.stat().st_mtime
                except OSError:
                    plugin_mtimes[key] = 0.0
    except OSError:
        pass

    # 2. Map plugin filename (case-insensitive) -> owning mod_id and mod_name
    mods_by_id: dict[int, str] = {int(m["id"]): str(m["name"]) for m in store.list_mods()}
    plugin_owners: dict[str, tuple[int, str]] = {}
    for df in store.list_deployed_files():
        norm = str(df.get("norm_path", "")).replace("\\", "/").lstrip("/")
        rel = str(df.get("target_rel_path", "")).replace("\\", "/").lstrip("/")
        candidate_name = ""
        if norm and "/" not in norm:
            candidate_name = norm.lower()
        elif rel and "/" not in rel:
            candidate_name = rel.lower()
        if candidate_name and Path(candidate_name).suffix.lower() in PLUGIN_EXTENSIONS:
            mid = int(df["mod_id"])
            plugin_owners[candidate_name] = (mid, mods_by_id.get(mid, ""))

    # 3. Merge ordering and enabled flags from DB, loadorder.txt, and plugins.txt
    stored_rows = store.list_plugin_order()
    plugins_txt_entries = read_plugins_txt(
        paths.plugins_txt, uses_asterisk=spec.plugins_txt_uses_asterisk
    )
    loadorder_entries = read_loadorder_txt(paths.loadorder_txt)

    stored_enabled: dict[str, bool] = {}
    ptxt_enabled: dict[str, bool] = {}
    rank_map: dict[str, int] = {}
    next_rank = 0

    for row in stored_rows:
        k = str(row["filename"]).lower()
        stored_enabled[k] = bool(row.get("enabled", 1))
        if k not in rank_map:
            rank_map[k] = next_rank
            next_rank += 1

    for fname in loadorder_entries:
        k = fname.lower()
        if k not in rank_map:
            rank_map[k] = next_rank
            next_rank += 1

    if spec.load_order_mode == "timestamp" and not stored_rows and not loadorder_entries:
        # For FO3/FNV initial scan, respect existing file mtime order on disk
        for k, _ in sorted(plugin_mtimes.items(), key=lambda kv: (kv[1], kv[0])):
            if k not in rank_map:
                rank_map[k] = next_rank
                next_rank += 1

    for fname, is_en in plugins_txt_entries:
        k = fname.lower()
        ptxt_enabled[k] = is_en
        if k not in rank_map:
            rank_map[k] = next_rank
            next_rank += 1

    # 4. Enforce Bethesda load-order tiers:
    #    0: Official masters in canonical order
    #    1: Creation Club / implicit .ccc plugins
    #    2: Other master-flagged plugins
    #    3: Remaining plugins
    def sort_key(item: tuple[str, dict[str, Any]]) -> tuple[int, int, str]:
        k, info = item
        if info["is_official"]:
            return (0, official_map[k], k)
        rank = rank_map.get(k, next_rank)
        if info["is_cc"] or k in ccc_set:
            return (1, rank, k)
        if info["is_master"]:
            return (2, rank, k)
        return (3, rank, k)

    ordered_items = sorted(discovered.items(), key=sort_key)

    # 5. Compute enabled flags, counts, load slots, missing masters, and warnings
    plugins_out: list[dict[str, Any]] = []
    warnings: list[str] = []
    seen_enabled_lower: set[str] = set()
    full_plugin_count = 0
    medium_plugin_count = 0
    light_plugin_count = 0

    for idx, (key, info) in enumerate(ordered_items):
        if info["is_official"] or key in ccc_set:
            enabled = True
        elif key in stored_enabled:
            enabled = stored_enabled[key]
        elif key in ptxt_enabled:
            enabled = ptxt_enabled[key]
        elif not spec.plugins_txt_uses_asterisk and ptxt_enabled:
            # In plain plugins.txt formats (FO3/FNV/Skyrim LE), absent entries are disabled if file exists
            enabled = False
        else:
            enabled = True

        owner = plugin_owners.get(key)
        mod_id = owner[0] if owner else None
        mod_name = owner[1] if owner else ""

        missing_masters: list[str] = []
        if enabled:
            for master in info["masters"]:
                if master.lower() not in seen_enabled_lower:
                    missing_masters.append(master)

            if spec.supports_medium_masters and info.get("is_medium"):
                load_slot = f"FD {medium_plugin_count:02X}"
                medium_plugin_count += 1
            elif spec.supports_esl and info["is_light"]:
                load_slot = f"FE {light_plugin_count:03X}"
                light_plugin_count += 1
            else:
                load_slot = f"{full_plugin_count:02X}"
                full_plugin_count += 1
            seen_enabled_lower.add(key)
        else:
            load_slot = ""

        if missing_masters:
            warnings.append(
                f"{info['filename']} is missing or loads before required master(s): "
                f"{', '.join(missing_masters)}."
            )

        plugins_out.append(
            {
                **info,
                "enabled": enabled,
                "load_index": idx,
                "mod_id": mod_id,
                "mod_name": mod_name,
                "missing_masters": missing_masters,
                "load_slot": load_slot,
            }
        )

    if full_plugin_count > spec.max_full_plugins:
        warnings.insert(
            0,
            f"Full plugin limit exceeded: {full_plugin_count} active full plugins "
            f"(maximum is {spec.max_full_plugins}).",
        )
    elif spec.soft_plugin_warning_limit and full_plugin_count >= spec.soft_plugin_warning_limit:
        warnings.insert(
            0,
            f"{spec.display_name} has {full_plugin_count} active plugins; exceeding ~{spec.soft_plugin_warning_limit} "
            "can cause instability unless Mod Limit Fix is installed.",
        )

    if persist:
        store.save_plugin_order(plugins_out)

    return {
        "plugins": plugins_out,
        "full_plugin_count": full_plugin_count,
        "medium_plugin_count": medium_plugin_count,
        "light_plugin_count": light_plugin_count,
        "limit": spec.max_full_plugins,
        "supports_esl": spec.supports_esl,
        "supports_medium_masters": spec.supports_medium_masters,
        "load_order_mode": spec.load_order_mode,
        "warnings": warnings,
        "plugins_txt_path": plugins_txt_str,
        "locked": _is_file_readonly(paths.plugins_txt),
    }


def _apply_timestamp_load_order(data_dir: Path, ordered_filenames: list[str]) -> int:
    """Apply ascending mtimes (+60s steps) to plugin files in Data/ for FO3/FNV."""
    touched = 0
    if not data_dir.is_dir():
        return 0
    for idx, fname in enumerate(ordered_filenames):
        target = find_case_insensitive(data_dir, fname)
        if target is None or not target.exists():
            continue
        ts = _TIMESTAMP_BASE_EPOCH + (idx * 60)
        try:
            os.utime(target, (ts, ts))
            touched += 1
        except OSError:
            pass
    return touched


def write_plugins_files(
    config: AppConfig,
    store: StateStore,
    plugins: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Write plugins.txt and loadorder.txt (and mtimes for FO3/FNV) in the Proton AppData folder."""
    spec = get_game(config.active_game)
    official_map = _official_masters_map(spec.id)
    implicit_only_lower = {m.lower() for m in spec.implicit_masters_only}

    if plugins is not None:
        store.save_plugin_order(plugins)
        plugin_list = list(plugins)
    else:
        synced = scan_and_sync_plugins(config, store)
        plugin_list = synced["plugins"]

    paths = resolve_game_paths(config.install_path, config.proton_prefix, game_id=spec.id)
    if (
        paths is None
        or paths.appdata_dir is None
        or paths.plugins_txt is None
        or paths.loadorder_txt is None
    ):
        return {
            "written": False,
            "error": "Proton prefix / AppData directory is not configured.",
            "plugins_txt": "",
            "loadorder_txt": "",
            "active_count": 0,
            "locked": False,
        }

    ccc_set = _read_ccc_plugins(paths.install_dir, spec.id)

    paths.appdata_dir.mkdir(parents=True, exist_ok=True)
    _ensure_writable(paths.plugins_txt)
    _ensure_writable(paths.loadorder_txt)

    plugins_lines: list[str] = [
        f"# Automatically generated by VaultLink ({spec.display_name})"
    ]
    loadorder_lines: list[str] = []
    active_count = 0

    for entry in plugin_list:
        fname = str(entry["filename"]).replace("\r", "").replace("\n", "").strip()
        if not fname:
            continue
        loadorder_lines.append(fname)
        low = fname.lower()
        is_official = bool(entry.get("is_official", low in official_map))
        enabled = bool(entry.get("enabled", True))

        if not enabled:
            continue

        # Determine whether this plugin should be omitted (implicitly loaded by the engine)
        if not spec.plugins_txt_includes_official:
            if is_official or low in ccc_set:
                continue
        elif implicit_only_lower and low in implicit_only_lower:
            continue

        if spec.plugins_txt_uses_asterisk:
            plugins_lines.append(f"*{fname}")
        else:
            plugins_lines.append(fname)
        active_count += 1

    plugins_payload = ("\r\n".join(plugins_lines) + "\r\n").encode("utf-8")
    loadorder_payload = (
        ("\r\n".join(loadorder_lines) + "\r\n").encode("utf-8") if loadorder_lines else b""
    )

    paths.plugins_txt.write_bytes(plugins_payload)
    paths.loadorder_txt.write_bytes(loadorder_payload)

    timestamps_applied = 0
    if spec.load_order_mode == "timestamp" and paths.data_dir.is_dir():
        timestamps_applied = _apply_timestamp_load_order(paths.data_dir, loadorder_lines)

    locked = False
    try:
        if config.lock_plugins_txt:
            os.chmod(paths.plugins_txt, 0o444)
            locked = True
        else:
            os.chmod(paths.plugins_txt, 0o644)
            locked = False
    except OSError:
        locked = _is_file_readonly(paths.plugins_txt)

    return {
        "written": True,
        "plugins_txt": str(paths.plugins_txt),
        "loadorder_txt": str(paths.loadorder_txt),
        "active_count": active_count,
        "locked": locked,
        "timestamps_applied": timestamps_applied,
    }
