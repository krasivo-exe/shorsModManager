"""Linux Fallout 4 diagnostics, INI patching, case-collision repair, and one-click fixes."""

from __future__ import annotations

import filecmp
import inspect
import os
import re
import shlex
import shutil
import stat
import struct
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import AppConfig, ConfigManager, StateStore
from .f4se import get_f4se_status
from .games import get_game
from .paths import (
    detect_game_content,
    detect_game_version,
    discover_proton_prefix,
    find_case_insensitive,
    is_pe_large_address_aware,
    is_valid_game_dir,
    resolve_ci_subpath,
    resolve_game_paths,
)
from .plugins import write_plugins_files

_SECTION_RE = re.compile(r"^\s*\[([^\]]+)\]\s*(?:[;#].*)?$")
_KV_RE = re.compile(r"^(\s*)([^=;#\r\n]+?)(\s*=\s*)(.*)$")

BSA_REDIRECTION_FILENAME = "ArchiveInvalidationInvalidated!.bsa"
# Valid 36-byte empty Bethesda v104 BSA archive header (used by Fallout 3 & Fallout: New Vegas)
_EMPTY_BSA_V104_BYTES = b"BSA\x00" + struct.pack("<IIIIIIII", 104, 36, 0, 0, 0, 0, 0, 0)

FIXABLE_CHECK_ORDER: list[str] = [
    "proton_prefix",
    "custom_ini",
    "prefs_ini",
    "plugins_txt",
    "case_collisions",
    "deploy_method",
    "nxm_handler",
    "game_tuning",
]


def read_ini_values(path: Path) -> dict[str, dict[str, str]]:
    """Read an INI file into {section_lower: {key_lower: stripped_value}}."""
    if not path.is_file():
        return {}
    try:
        text = path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return {}

    result: dict[str, dict[str, str]] = {}
    current_section: str | None = None

    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith(";") or stripped.startswith("#"):
            continue
        sec_match = _SECTION_RE.match(raw_line)
        if sec_match:
            current_section = sec_match.group(1).strip().lower()
            result.setdefault(current_section, {})
            continue
        if "=" in raw_line and current_section is not None:
            key, val = raw_line.split("=", 1)
            key_lower = key.strip().lower()
            if key_lower:
                result[current_section][key_lower] = val.strip()

    return result


def patch_ini_file(
    path: Path,
    updates: dict[str, dict[str, str]],
    create_backup: bool = True,
) -> dict[str, Any]:
    """Patch INI settings in-place while preserving comments, blank lines, and ordering.

    Case-insensitive matching on [Section] and Key=Value. Creates a timestamped backup
    when modifying an existing file if create_backup is True.
    """
    existed = path.is_file()
    newline = "\r\n"
    raw_lines: list[str] = []

    if existed:
        raw_bytes = path.read_bytes()
        if b"\r\n" in raw_bytes:
            newline = "\r\n"
        elif b"\n" in raw_bytes:
            newline = "\n"
        else:
            newline = "\r\n"
        raw_lines = raw_bytes.decode("utf-8-sig", errors="replace").splitlines()

    # Build lookup: sec_lower -> (orig_section_name, {key_lower: (orig_key_name, value)})
    updates_ci: dict[str, tuple[str, dict[str, tuple[str, str]]]] = {}
    for sec_name, kv_map in updates.items():
        if not kv_map:
            continue
        sec_low = sec_name.strip().lower()
        key_map: dict[str, tuple[str, str]] = {}
        for k, v in kv_map.items():
            key_map[k.strip().lower()] = (k.strip(), str(v))
        updates_ci[sec_low] = (sec_name.strip(), key_map)

    if not updates_ci:
        return {"path": str(path), "changed": False, "backup": None}

    # Parse existing file into preamble + section blocks
    preamble: list[str] = []
    sections: list[dict[str, Any]] = []
    current_sec: dict[str, Any] | None = None

    for line in raw_lines:
        sec_match = _SECTION_RE.match(line)
        if sec_match:
            current_sec = {
                "header": line,
                "key": sec_match.group(1).strip().lower(),
                "lines": [],
            }
            sections.append(current_sec)
        elif current_sec is None:
            preamble.append(line)
        else:
            current_sec["lines"].append(line)

    changed = not existed
    handled_sections: set[str] = set()

    # Update existing sections in-place
    for sec in sections:
        sec_low = sec["key"]
        if sec_low not in updates_ci:
            continue

        _, desired_map = updates_ci[sec_low]
        seen_keys: set[str] = set()
        sec_lines: list[str] = sec["lines"]

        for idx, line in enumerate(sec_lines):
            stripped = line.strip()
            if not stripped or stripped.startswith(";") or stripped.startswith("#"):
                continue
            kv_match = _KV_RE.match(line)
            if not kv_match:
                continue
            indent = kv_match.group(1)
            orig_key = kv_match.group(2).strip()
            cur_val = kv_match.group(4).strip()
            key_low = orig_key.lower()
            if key_low in desired_map:
                seen_keys.add(key_low)
                _, desired_val = desired_map[key_low]
                if cur_val != desired_val:
                    sec_lines[idx] = f"{indent}{orig_key}={desired_val}"
                    changed = True

        # Insert any missing keys into the first occurrence of this section
        if sec_low not in handled_sections:
            missing_lines = [
                f"{orig_k}={val}"
                for k_low, (orig_k, val) in desired_map.items()
                if k_low not in seen_keys
            ]
            if missing_lines:
                insert_at = len(sec_lines)
                while insert_at > 0 and sec_lines[insert_at - 1].strip() == "":
                    insert_at -= 1
                sec_lines[insert_at:insert_at] = missing_lines
                changed = True
            handled_sections.add(sec_low)

    # Append missing [Section] blocks at EOF
    for sec_low, (orig_sec_name, desired_map) in updates_ci.items():
        if sec_low in handled_sections:
            continue
        if sections:
            last_lines = sections[-1]["lines"]
            if not last_lines or last_lines[-1].strip() != "":
                last_lines.append("")
        elif preamble and preamble[-1].strip() != "":
            preamble.append("")

        sections.append(
            {
                "header": f"[{orig_sec_name}]",
                "key": sec_low,
                "lines": [f"{orig_k}={val}" for orig_k, val in desired_map.values()],
            }
        )
        handled_sections.add(sec_low)
        changed = True

    if not changed:
        return {"path": str(path), "changed": False, "backup": None}

    backup_str: str | None = None
    if existed and create_backup:
        ts = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
        backup_path = Path(f"{path}.bak.{ts}")
        if backup_path.exists():
            ts_us = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S%f")
            backup_path = Path(f"{path}.bak.{ts_us}")
        shutil.copy2(path, backup_path)
        backup_str = str(backup_path)

    out_lines: list[str] = list(preamble)
    for sec in sections:
        out_lines.append(sec["header"])
        out_lines.extend(sec["lines"])

    path.parent.mkdir(parents=True, exist_ok=True)
    payload = (newline.join(out_lines) + newline).encode("utf-8")
    path.write_bytes(payload)

    return {"path": str(path), "changed": True, "backup": backup_str}


def _scan_dir_collisions(parent: Path) -> list[dict[str, Any]]:
    """Find sibling subdirectories in `parent` whose lowercased names collide."""
    if not parent.is_dir():
        return []
    groups: dict[str, list[Path]] = {}
    try:
        for entry in parent.iterdir():
            if entry.is_dir() and not entry.is_symlink():
                groups.setdefault(entry.name.lower(), []).append(entry)
    except OSError:
        return []

    collisions: list[dict[str, Any]] = []
    for _, entries in sorted(groups.items()):
        if len(entries) <= 1:
            continue
        # Prefer all-lowercase canonical name, then deterministic alphabetical order
        ordered = sorted(entries, key=lambda p: (not p.name.islower(), p.name))
        collisions.append(
            {
                "parent": str(parent),
                "canonical": ordered[0].name,
                "duplicates": [e.name for e in ordered[1:]],
            }
        )
    return collisions


def find_case_collisions(data_dir: Path) -> list[dict[str, Any]]:
    """Scan data_dir and 1 level deeper inside asset folders for case-colliding directories."""
    if not data_dir.is_dir():
        return []

    collisions = _scan_dir_collisions(data_dir)
    try:
        children = sorted(
            (e for e in data_dir.iterdir() if e.is_dir() and not e.is_symlink()),
            key=lambda p: p.name.lower(),
        )
    except OSError:
        children = []

    for child in children:
        collisions.extend(_scan_dir_collisions(child))

    return collisions


def _safe_mtime(path: Path) -> float:
    try:
        st = path.lstat() if path.is_symlink() else path.stat()
        return st.st_mtime
    except OSError:
        return 0.0


def _same_file_content(src: Path, dst: Path) -> bool:
    if src.is_symlink() or dst.is_symlink():
        try:
            return src.is_symlink() and dst.is_symlink() and os.readlink(src) == os.readlink(dst)
        except OSError:
            return False
    try:
        s1 = src.stat()
        s2 = dst.stat()
        if s1.st_ino == s2.st_ino and s1.st_dev == s2.st_dev:
            return True
        if s1.st_size != s2.st_size:
            return False
        return filecmp.cmp(str(src), str(dst), shallow=False)
    except OSError:
        return False


def _merge_directory(src: Path, dst: Path) -> dict[str, int]:
    """Recursively merge `src` into `dst` without clobbering newer files."""
    stats = {"moved_files": 0, "skipped_files": 0, "removed_dirs": 0}
    dst.mkdir(parents=True, exist_ok=True)

    try:
        items = list(src.iterdir())
    except OSError:
        return stats

    for item in items:
        existing_ci = find_case_insensitive(dst, item.name)
        target = existing_ci if existing_ci is not None else (dst / item.name)

        if item.is_dir() and not item.is_symlink():
            if target.exists() and not target.is_dir():
                stats["skipped_files"] += 1
                continue
            sub_stats = _merge_directory(item, target)
            stats["moved_files"] += sub_stats["moved_files"]
            stats["skipped_files"] += sub_stats["skipped_files"]
            stats["removed_dirs"] += sub_stats["removed_dirs"]
        else:
            if target.exists() or target.is_symlink():
                if _same_file_content(item, target):
                    try:
                        item.unlink()
                        stats["moved_files"] += 1
                    except OSError:
                        stats["skipped_files"] += 1
                elif _safe_mtime(item) > _safe_mtime(target):
                    try:
                        target.unlink()
                        shutil.move(str(item), str(target))
                        stats["moved_files"] += 1
                    except OSError:
                        stats["skipped_files"] += 1
                else:
                    # Preserve newer target file; do not clobber
                    stats["skipped_files"] += 1
            else:
                try:
                    shutil.move(str(item), str(target))
                    stats["moved_files"] += 1
                except OSError:
                    stats["skipped_files"] += 1

    try:
        if not any(src.iterdir()):
            src.rmdir()
            stats["removed_dirs"] += 1
    except OSError:
        pass

    return stats


def fix_case_collisions(data_dir: Path) -> dict[str, Any]:
    """Merge case-colliding folders in data_dir into canonical folders safely."""
    if not data_dir.is_dir():
        return {
            "merged": 0,
            "moved_files": 0,
            "skipped_files": 0,
            "removed_dirs": 0,
            "remaining": [],
        }

    merged_groups = 0
    moved_files = 0
    skipped_files = 0
    removed_dirs = 0

    # Pass 1: top-level collisions inside data_dir
    for col in _scan_dir_collisions(data_dir):
        parent = Path(col["parent"])
        canonical_dir = parent / col["canonical"]
        for dup_name in col["duplicates"]:
            dup_dir = parent / dup_name
            if not dup_dir.is_dir():
                continue
            res = _merge_directory(dup_dir, canonical_dir)
            moved_files += res["moved_files"]
            skipped_files += res["skipped_files"]
            removed_dirs += res["removed_dirs"]
            merged_groups += 1

    # Pass 2: 1-level deeper collisions (including any revealed after Pass 1)
    try:
        children = [e for e in data_dir.iterdir() if e.is_dir() and not e.is_symlink()]
    except OSError:
        children = []

    for child in children:
        for col in _scan_dir_collisions(child):
            parent = Path(col["parent"])
            canonical_dir = parent / col["canonical"]
            for dup_name in col["duplicates"]:
                dup_dir = parent / dup_name
                if not dup_dir.is_dir():
                    continue
                res = _merge_directory(dup_dir, canonical_dir)
                moved_files += res["moved_files"]
                skipped_files += res["skipped_files"]
                removed_dirs += res["removed_dirs"]
                merged_groups += 1

    return {
        "merged": merged_groups,
        "moved_files": moved_files,
        "skipped_files": skipped_files,
        "removed_dirs": removed_dirs,
        "remaining": find_case_collisions(data_dir),
    }


def _nxm_desktop_path() -> Path:
    xdg_data = os.environ.get("XDG_DATA_HOME")
    base = Path(xdg_data).expanduser() if xdg_data else (Path.home() / ".local" / "share")
    return base / "applications" / "vaultlink-nxm.desktop"


def _query_xdg_nxm_default() -> tuple[bool, str]:
    """Return (xdg_mime_available, default_desktop_entry)."""
    try:
        proc = subprocess.run(
            ["xdg-mime", "query", "default", "x-scheme-handler/nxm"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        return (True, proc.stdout.strip() if proc.returncode == 0 else "")
    except (FileNotFoundError, OSError, subprocess.SubprocessError):
        return (False, "")


def _register_nxm_handler_fallback(launcher_script: Path | None = None) -> dict[str, Any]:
    desktop_file = _nxm_desktop_path()
    desktop_file.parent.mkdir(parents=True, exist_ok=True)

    def _dq(arg: str) -> str:
        esc = arg.replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$").replace("`", "\\`")
        return f'"{esc}"'

    if launcher_script is not None:
        exec_cmd = f"{_dq(sys.executable)} {_dq(str(launcher_script))} --nxm %u"
    else:
        exec_cmd = f"{_dq(sys.executable)} -m f04mm --nxm %u"

    content = (
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Name=VaultLink Bethesda Mod Manager (NXM Handler)\n"
        "Comment=Handle Nexus Mods nxm:// links in VaultLink\n"
        f"Exec={exec_cmd}\n"
        "Terminal=false\n"
        "NoDisplay=true\n"
        "MimeType=x-scheme-handler/nxm;\n"
        "Categories=Game;Utility;\n"
    )
    desktop_file.write_text(content, encoding="utf-8")

    xdg_registered = False
    try:
        proc = subprocess.run(
            ["xdg-mime", "default", "vaultlink-nxm.desktop", "x-scheme-handler/nxm"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        xdg_registered = proc.returncode == 0
    except (FileNotFoundError, OSError, subprocess.SubprocessError):
        xdg_registered = False

    try:
        subprocess.run(
            ["update-desktop-database", str(desktop_file.parent)],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (FileNotFoundError, OSError, subprocess.SubprocessError):
        pass

    return {
        "fixed": True,
        "desktop_file": str(desktop_file),
        "xdg_registered": xdg_registered,
    }


def _find_plugins_txt_duplicates(appdata_dir: Path | None, canonical_name: str) -> list[Path]:
    """Return case-colliding duplicates of plugins.txt/Plugins.txt in appdata_dir when >1 exist."""
    if appdata_dir is None or not appdata_dir.is_dir():
        return []
    target = (canonical_name or "plugins.txt").lower()
    matches: list[Path] = []
    try:
        for entry in appdata_dir.iterdir():
            if (entry.is_file() or entry.is_symlink()) and entry.name.lower() == target:
                matches.append(entry)
    except OSError:
        return []
    if len(matches) <= 1:
        return []
    matches.sort(key=lambda p: (p.name != canonical_name, p.name))
    return matches


def _build_bsa_redirection_archive_list(
    existing_list_raw: str,
    default_bsas: tuple[str, ...],
) -> str:
    """Return a clean SArchiveList string with ArchiveInvalidationInvalidated!.bsa first."""
    items: list[str] = []
    seen: set[str] = set()
    for part in (existing_list_raw or "").split(","):
        cleaned = part.strip()
        if cleaned and cleaned.lower() not in seen:
            items.append(cleaned)
            seen.add(cleaned.lower())
    if not items:
        for bsa in default_bsas:
            if bsa.lower() not in seen:
                items.append(bsa)
                seen.add(bsa.lower())
    # Ensure ArchiveInvalidationInvalidated!.bsa is at index 0
    items = [x for x in items if x.lower() != BSA_REDIRECTION_FILENAME.lower()]
    items.insert(0, BSA_REDIRECTION_FILENAME)
    return ", ".join(items)


def _has_bsa_redirection(data_dir: Path | None, ini_vals: dict[str, dict[str, str]]) -> tuple[bool, list[str]]:
    """Verify ArchiveInvalidationInvalidated!.bsa exists in Data/ and leads SArchiveList."""
    issues: list[str] = []
    if data_dir is None or not data_dir.is_dir():
        return False, ["Data/ directory missing"]
    bsa_path = find_case_insensitive(data_dir, BSA_REDIRECTION_FILENAME)
    if bsa_path is None or not bsa_path.is_file():
        issues.append(f"{BSA_REDIRECTION_FILENAME} missing in Data/")
    sarchive = ini_vals.get("archive", {}).get("sarchivelist", "")
    parts = [p.strip().lower() for p in sarchive.split(",") if p.strip()]
    if not parts or parts[0] != BSA_REDIRECTION_FILENAME.lower():
        issues.append(f"SArchiveList does not start with {BSA_REDIRECTION_FILENAME}")
    return len(issues) == 0, issues


def _detect_se_plugin_dlls(data_dir: Path | None, se_plugins_dir: tuple[str, ...]) -> set[str]:
    """Return lowercased filenames of DLLs and .bin files inside Data/<SE>/Plugins/."""
    if data_dir is None or not data_dir.is_dir() or not se_plugins_dir:
        return set()
    pdir = resolve_ci_subpath(data_dir, *se_plugins_dir)
    if not pdir.is_dir():
        return set()
    found: set[str] = set()
    try:
        for entry in pdir.iterdir():
            if entry.is_file() or entry.is_symlink():
                found.add(entry.name.lower())
    except OSError:
        return set()
    return found


def _archive_starfield_docs_loose_files(
    docs_data: Path,
    backup_root: Path,
) -> dict[str, Any]:
    """Safely move non-Photos loose files out of Documents/My Games/Starfield/Data into a backup folder."""
    ts = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
    dest_root = backup_root / f"starfield_docs_data_{ts}"
    moved: list[str] = []
    for root, dirs, files in os.walk(docs_data, topdown=True):
        rel_root = Path(root).relative_to(docs_data)
        parts_low = [p.lower() for p in rel_root.parts]
        if len(parts_low) >= 2 and parts_low[0] == "textures" and parts_low[1] == "photos":
            dirs[:] = []
            continue
        if len(parts_low) == 1 and parts_low[0] == "textures":
            dirs[:] = [d for d in dirs if d.lower() != "photos"]
        for fname in sorted(files):
            if fname.startswith(".") or fname.lower() in ("desktop.ini", "thumbs.db"):
                continue
            src = Path(root) / fname
            rel_file = rel_root / fname if rel_root.parts else Path(fname)
            dst = dest_root / rel_file
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(src), str(dst))
            moved.append(rel_file.as_posix())
    # Prune empty non-Photos directories inside docs_data
    for root, _dirs, _files in os.walk(docs_data, topdown=False):
        p = Path(root)
        if p == docs_data:
            continue
        rel_parts = [part.lower() for part in p.relative_to(docs_data).parts]
        if rel_parts[:2] == ["textures", "photos"]:
            continue
        try:
            if not any(p.iterdir()):
                p.rmdir()
        except OSError:
            pass
    return {
        "moved_count": len(moved),
        "backup_dir": str(dest_root) if moved else "",
        "moved_files": moved[:50],
    }


def _find_starfield_docs_loose_files(documents_dir: Path | None) -> tuple[Path | None, list[str]]:
    """Find loose mod files in Documents/My Games/Starfield/Data excluding Textures/Photos."""
    if documents_dir is None or not documents_dir.is_dir():
        return None, []
    docs_data = find_case_insensitive(documents_dir, "Data")
    if docs_data is None or not docs_data.is_dir():
        return None, []
    found: list[str] = []
    try:
        for root, dirs, files in os.walk(docs_data):
            rel_root = Path(root).relative_to(docs_data)
            parts_low = [p.lower() for p in rel_root.parts]
            if len(parts_low) >= 2 and parts_low[0] == "textures" and parts_low[1] == "photos":
                dirs[:] = []
                continue
            if len(parts_low) == 1 and parts_low[0] == "textures":
                dirs[:] = [d for d in dirs if d.lower() != "photos"]
            for fname in sorted(files):
                if fname.startswith(".") or fname.lower() in ("desktop.ini", "thumbs.db"):
                    continue
                rel_file = (rel_root / fname).as_posix() if rel_root.parts else fname
                found.append(rel_file)
                if len(found) >= 50:
                    return docs_data, found
    except OSError:
        return docs_data, found
    return docs_data, found


def run_health_checks(config: AppConfig, store: StateStore) -> dict[str, Any]:
    """Run all 9 Linux modding health checks for the active Bethesda game."""
    del store  # Reserved for future state-based checks and consistent signature
    spec = get_game(config.active_game)
    paths = resolve_game_paths(config.install_path, config.proton_prefix, game_id=spec.id)
    checks: list[dict[str, Any]] = []

    game_info: dict[str, Any] = {
        "game_id": spec.id,
        "game_name": spec.display_name,
        "short_name": spec.short_name,
        "se_name": spec.se_name,
        "version": "unknown",
        "edition": "Unknown",
        "f4se_installed": False,
        "f4se_version": "",
        "steam_shim_active": False,
        "dlcs": [],
        "dlc_count": 0,
        "dlc_total": len(spec.official_dlcs),
        "has_all_dlcs": False,
        "next_gen_cc": [],
        "next_gen_cc_count": 0,
        "next_gen_cc_total": len(spec.bundled_cc_plugins),
        "has_next_gen_cc": False,
        "bundled_cc_label": spec.bundled_cc_label,
        "total_cc_count": 0,
    }

    # 1. install_dir
    if not config.install_path:
        checks.append(
            {
                "id": "install_dir",
                "title": f"{spec.display_name} Installation",
                "status": "error",
                "message": f"{spec.display_name} installation path is not configured.",
                "details": f"Set the {spec.display_name} install directory in Settings or run auto-discovery.",
                "fixable": False,
            }
        )
    elif paths is not None and is_valid_game_dir(paths.install_dir, spec.id):
        ver = detect_game_version(paths.game_exe, game_id=spec.id)
        game_info["version"] = ver["version"]
        game_info["edition"] = ver["edition"]
        game_info.update(detect_game_content(paths.data_dir, game_id=spec.id))
        checks.append(
            {
                "id": "install_dir",
                "title": f"{spec.display_name} Installation",
                "status": "ok",
                "message": f"Found {spec.display_name} ({ver['edition']}, v{ver['version']}).",
                "details": str(paths.install_dir),
                "fixable": False,
            }
        )
    else:
        checks.append(
            {
                "id": "install_dir",
                "title": f"{spec.display_name} Installation",
                "status": "error",
                "message": f"{spec.exe_name} or Data/ directory is missing at the configured path.",
                "details": config.install_path,
                "fixable": False,
            }
        )

    # 2. proton_prefix
    pfx = paths.proton_prefix if paths else None
    pfx_exists = pfx is not None and (pfx / "drive_c").is_dir()
    primary_app_id = spec.steam_app_ids[0] if spec.steam_app_ids else ""

    if not pfx_exists:
        discovered = discover_proton_prefix(
            paths.install_dir if paths else None, game_id=spec.id
        )
        if discovered is not None:
            checks.append(
                {
                    "id": "proton_prefix",
                    "title": "Proton / Wine Prefix",
                    "status": "warn",
                    "message": "Proton prefix is not saved, but one was auto-discovered.",
                    "details": str(discovered),
                    "fixable": True,
                }
            )
        else:
            checks.append(
                {
                    "id": "proton_prefix",
                    "title": "Proton / Wine Prefix",
                    "status": "error",
                    "message": "Proton/Wine prefix (drive_c) not found.",
                    "details": (
                        f"Launch {spec.display_name} once via Steam/Proton to initialize compatdata/{primary_app_id}, "
                        "or specify your prefix path in Settings."
                    ),
                    "fixable": False,
                }
            )
    else:
        docs_ok = paths is not None and paths.documents_dir is not None and paths.documents_dir.is_dir()
        appdata_ok = paths is not None and paths.appdata_dir is not None and paths.appdata_dir.is_dir()
        if docs_ok and appdata_ok:
            checks.append(
                {
                    "id": "proton_prefix",
                    "title": "Proton / Wine Prefix",
                    "status": "ok",
                    "message": "Proton prefix, Documents, and AppData folders are present.",
                    "details": str(pfx),
                    "fixable": False,
                }
            )
        else:
            missing: list[str] = []
            if not docs_ok:
                missing.append(f"Documents/My Games/{spec.documents_subdir}")
            if not appdata_ok:
                missing.append(f"AppData/Local/{spec.appdata_subdir}")
            checks.append(
                {
                    "id": "proton_prefix",
                    "title": "Proton / Wine Prefix",
                    "status": "warn",
                    "message": f"Proton prefix exists, but missing folder(s): {', '.join(missing)}.",
                    "details": str(pfx),
                    "fixable": True,
                }
            )

    # 3. custom_ini (Archive Invalidation)
    inv_target_path = (
        (paths.base_ini if spec.archive_invalidation_target == "base_ini" else paths.custom_ini)
        if paths
        else None
    )
    inv_ini_label = (
        spec.base_ini_name if spec.archive_invalidation_target == "base_ini" else spec.custom_ini_name
    ) or "Custom INI"

    if spec.archive_invalidation_target == "none" or not spec.archive_invalidation_ini:
        checks.append(
            {
                "id": "custom_ini",
                "title": f"{inv_ini_label} (Loose Files)",
                "status": "ok",
                "message": f"{spec.display_name} natively loads loose files in Data/ without archive invalidation INI edits.",
                "details": str(inv_target_path or ""),
                "fixable": False,
            }
        )
    elif paths is None or inv_target_path is None or not pfx_exists:
        checks.append(
            {
                "id": "custom_ini",
                "title": f"{inv_ini_label} (Archive Invalidation)",
                "status": "error",
                "message": f"Cannot check {inv_ini_label} without a valid Proton prefix.",
                "details": "",
                "fixable": False,
            }
        )
    else:
        ini_vals = read_ini_values(inv_target_path)
        missing_kv: list[str] = []
        for sec_name, kv_map in spec.archive_invalidation_ini.items():
            sec_vals = ini_vals.get(sec_name.lower(), {})
            for k, expected in kv_map.items():
                k_low = k.lower()
                if expected == "":
                    if k_low not in sec_vals or sec_vals[k_low] != "":
                        missing_kv.append(f"{k}= (empty)")
                else:
                    if sec_vals.get(k_low) != expected:
                        missing_kv.append(f"{k}={expected}")
        bsa_issues: list[str] = []
        if spec.bsa_redirection_supported:
            bsa_ok, bsa_issues = _has_bsa_redirection(paths.data_dir, ini_vals)
            if not bsa_ok:
                missing_kv.extend(bsa_issues)
        ini_details = str(inv_target_path)
        if spec.bsa_redirection_supported:
            ini_details += (
                f" — Includes 1-click BSA Redirection ({BSA_REDIRECTION_FILENAME}) and "
                "bLoadFaceGenHeadEGTFiles=1 for loose textures, meshes, and custom faces."
            )
        if not missing_kv:
            ok_msg = (
                f"Archive invalidation & BSA Redirection ({BSA_REDIRECTION_FILENAME}) are active in {inv_ini_label}."
                if spec.bsa_redirection_supported
                else f"Loose file loading is enabled in {inv_ini_label}."
            )
            checks.append(
                {
                    "id": "custom_ini",
                    "title": f"{inv_ini_label} (Archive Invalidation)",
                    "status": "ok",
                    "message": ok_msg,
                    "details": ini_details,
                    "fixable": False,
                }
            )
        else:
            checks.append(
                {
                    "id": "custom_ini",
                    "title": f"{inv_ini_label} (Archive Invalidation)",
                    "status": "error",
                    "message": f"Missing archive invalidation setup: {', '.join(missing_kv)}.",
                    "details": ini_details,
                    "fixable": True,
                }
            )

    # 4. prefs_ini (Launcher File Selection)
    prefs_label = spec.prefs_ini_name or "Prefs INI"
    if not spec.launcher_file_selection_required:
        checks.append(
            {
                "id": "prefs_ini",
                "title": f"{prefs_label} (File Selection)",
                "status": "ok",
                "message": f"bEnableFileSelection is not required for {spec.display_name}.",
                "details": str(paths.prefs_ini) if (paths and paths.prefs_ini) else "",
                "fixable": False,
            }
        )
    elif paths is None or paths.prefs_ini is None or not pfx_exists:
        checks.append(
            {
                "id": "prefs_ini",
                "title": f"{prefs_label} (File Selection)",
                "status": "error",
                "message": f"Cannot check {prefs_label} without a valid Proton prefix.",
                "details": "",
                "fixable": False,
            }
        )
    else:
        prefs_vals = read_ini_values(paths.prefs_ini)
        launcher = prefs_vals.get("launcher", {})
        if launcher.get("benablefileselection") == "1":
            checks.append(
                {
                    "id": "prefs_ini",
                    "title": f"{prefs_label} (File Selection)",
                    "status": "ok",
                    "message": "[Launcher] bEnableFileSelection=1 is set.",
                    "details": str(paths.prefs_ini),
                    "fixable": False,
                }
            )
        else:
            checks.append(
                {
                    "id": "prefs_ini",
                    "title": f"{prefs_label} (File Selection)",
                    "status": "warn",
                    "message": f"Missing [Launcher] bEnableFileSelection=1 in {prefs_label}.",
                    "details": str(paths.prefs_ini),
                    "fixable": True,
                }
            )

    # 5. plugins_txt
    ptxt_label = spec.plugins_txt_name or "plugins.txt"
    dup_ptxts = (
        _find_plugins_txt_duplicates(paths.appdata_dir, ptxt_label)
        if (paths is not None and pfx_exists)
        else []
    )
    if paths is None or paths.plugins_txt is None or not pfx_exists:
        checks.append(
            {
                "id": "plugins_txt",
                "title": f"{ptxt_label} (Load Order File)",
                "status": "error",
                "message": f"Cannot check {ptxt_label} without a valid Proton prefix.",
                "details": "",
                "fixable": False,
            }
        )
    elif dup_ptxts:
        dup_names = ", ".join(p.name for p in dup_ptxts)
        checks.append(
            {
                "id": "plugins_txt",
                "title": f"{ptxt_label} (Load Order File)",
                "status": "warn",
                "message": (
                    f"Case-colliding duplicate load order files detected in AppData ({dup_names}). "
                    f"Fix will back up and remove wrong-cased duplicates and regenerate {ptxt_label}."
                ),
                "details": str(paths.appdata_dir),
                "fixable": True,
            }
        )
    elif paths.plugins_txt.is_file():
        try:
            is_locked = (paths.plugins_txt.stat().st_mode & stat.S_IWUSR) == 0
        except OSError:
            is_locked = False
        lock_state = "read-only locked (0444)" if is_locked else "writable (0644)"
        checks.append(
            {
                "id": "plugins_txt",
                "title": f"{ptxt_label} (Load Order File)",
                "status": "ok",
                "message": f"{ptxt_label} exists and is {lock_state}.",
                "details": str(paths.plugins_txt),
                "fixable": False,
            }
        )
    else:
        checks.append(
            {
                "id": "plugins_txt",
                "title": f"{ptxt_label} (Load Order File)",
                "status": "warn",
                "message": f"{ptxt_label} does not exist yet in AppData/Local/{spec.appdata_subdir}.",
                "details": str(paths.plugins_txt),
                "fixable": True,
            }
        )

    # 6. case_collisions
    sf_docs_data: Path | None = None
    sf_docs_loose: list[str] = []
    if spec.id == "starfield" and paths is not None and pfx_exists:
        sf_docs_data, sf_docs_loose = _find_starfield_docs_loose_files(paths.documents_dir)

    if paths is None or not paths.data_dir.is_dir():
        checks.append(
            {
                "id": "case_collisions",
                "title": "Linux Case-Collision Check",
                "status": "info",
                "message": "Skipped case-collision check because Data/ directory was not found.",
                "details": "",
                "fixable": False,
            }
        )
    else:
        collisions = find_case_collisions(paths.data_dir)
        if not collisions and not sf_docs_loose:
            checks.append(
                {
                    "id": "case_collisions",
                    "title": "Linux Case-Collision Check",
                    "status": "ok",
                    "message": "No case-colliding folders detected in Data/.",
                    "details": str(paths.data_dir),
                    "fixable": False,
                }
            )
        elif collisions:
            preview = ", ".join(
                f"{c['canonical']} / {' / '.join(c['duplicates'])}" for c in collisions[:5]
            )
            msg = f"Found {len(collisions)} case-colliding folder group(s): {preview}."
            details = str(paths.data_dir)
            if sf_docs_loose:
                sf_preview = ", ".join(sf_docs_loose[:3])
                msg += (
                    f" Also detected {len(sf_docs_loose)} loose mod file(s) in "
                    f"Documents/My Games/Starfield/Data ({sf_preview}), which override game Data/."
                )
                details = f"{paths.data_dir} | {sf_docs_data}"
            checks.append(
                {
                    "id": "case_collisions",
                    "title": "Linux Case-Collision Check",
                    "status": "warn",
                    "message": msg,
                    "details": details,
                    "fixable": True,
                }
            )
        else:
            sf_preview = ", ".join(sf_docs_loose[:4])
            more_suffix = f" (+{len(sf_docs_loose) - 4} more)" if len(sf_docs_loose) > 4 else ""
            checks.append(
                {
                    "id": "case_collisions",
                    "title": "Linux Case-Collision Check",
                    "status": "warn",
                    "message": (
                        f"Found {len(sf_docs_loose)} loose mod file(s) in Documents/My Games/Starfield/Data "
                        f"({sf_preview}{more_suffix}). Starfield loads files from Documents/Data ahead of the "
                        "game Data/ folder, which can shadow or break deployed mods. Click Fix to safely back up and move them out."
                    ),
                    "details": str(sf_docs_data),
                    "fixable": True,
                }
            )

    # 7. deploy_method
    staging_dir = config.effective_staging_dir()
    staging_writable = staging_dir.is_dir() and os.access(staging_dir, os.W_OK | os.X_OK)
    if not staging_writable:
        checks.append(
            {
                "id": "deploy_method",
                "title": "Deployment Method & Staging",
                "status": "error",
                "message": f"Staging directory is not writable: {staging_dir}",
                "details": str(staging_dir),
                "fixable": False,
            }
        )
    elif config.deploy_method == "hardlink" and paths is not None and paths.data_dir.is_dir():
        try:
            staging_dev = os.stat(staging_dir).st_dev
            data_dev = os.stat(paths.data_dir).st_dev
            same_device = staging_dev == data_dev
        except OSError:
            same_device = True
        if not same_device:
            checks.append(
                {
                    "id": "deploy_method",
                    "title": "Deployment Method & Staging",
                    "status": "warn",
                    "message": (
                        "Deploy method is 'hardlink', but staging and Data/ are on different "
                        "filesystems. Switch to 'symlink' to avoid cross-device link errors."
                    ),
                    "details": f"staging={staging_dir} | data={paths.data_dir}",
                    "fixable": True,
                }
            )
        else:
            checks.append(
                {
                    "id": "deploy_method",
                    "title": "Deployment Method & Staging",
                    "status": "ok",
                    "message": "Hardlink deployment is valid (same filesystem) and staging is writable.",
                    "details": str(staging_dir),
                    "fixable": False,
                }
            )
    elif (
        config.deploy_method == "symlink"
        and paths is not None
        and ".var/app/com.valvesoftware.steam" in str(paths.install_dir).lower()
        and ".var/app/com.valvesoftware.steam" not in str(staging_dir).lower()
    ):
        checks.append(
            {
                "id": "deploy_method",
                "title": "Deployment Method & Staging",
                "status": "warn",
                "message": (
                    "Flatpak Steam detected with 'symlink' deploy from outside Steam's Flatpak sandbox. "
                    "Grant Flatpak read access to staging or use 'hardlink'/'copy'."
                ),
                "details": (
                    f"Run: flatpak override --user --filesystem={staging_dir}:ro com.valvesoftware.Steam "
                    "(or switch Deploy Method to 'hardlink' / 'copy' in Settings)."
                ),
                "fixable": False,
            }
        )
    else:
        checks.append(
            {
                "id": "deploy_method",
                "title": "Deployment Method & Staging",
                "status": "ok",
                "message": f"Deploy method '{config.deploy_method}' is ready and staging is writable.",
                "details": str(staging_dir),
                "fixable": False,
            }
        )

    # 7b. archive_tools (.7z & .rar extractors for mods and Nexus Collections)
    try:
        from .archive import detect_archive_tools

        atools = detect_archive_tools()
    except Exception:
        atools = {}
    has_7z_support = bool(atools.get("supports_7z"))
    has_full_rar = bool(atools.get("has_full_rar"))
    has_any_rar = bool(atools.get("supports_rar"))
    if not has_7z_support:
        checks.append(
            {
                "id": "archive_tools",
                "title": "Archive Extractors (.7z / .rar)",
                "status": "info",
                "message": "Built-in .zip ready; no .7z/.rar extractor found (needed for Nexus Collections and .7z/.rar mods).",
                "details": (
                    "Linux Mint/Ubuntu: sudo apt install p7zip-full unrar (or 7zip unrar) | "
                    "SteamOS: place the official static 7zzs binary in ~/.local/share/f04mm/bin/."
                ),
                "fixable": False,
            }
        )
    elif not has_full_rar:
        checks.append(
            {
                "id": "archive_tools",
                "title": "Archive Extractors (.7z / .rar)",
                "status": "info",
                "message": (
                    ".7z extraction is ready"
                    + (" (bsdtar handles most RAR4 archives; RAR5 mods may need unrar or 7zzs)." if has_any_rar else " (.rar extractor not detected).")
                ),
                "details": (
                    "Linux Mint/Ubuntu: sudo apt install unrar | "
                    "SteamOS: drop static 7zzs into ~/.local/share/f04mm/bin/ for full RAR5 + 7z support."
                ),
                "fixable": False,
            }
        )
    else:
        checks.append(
            {
                "id": "archive_tools",
                "title": "Archive Extractors (.7z / .rar)",
                "status": "ok",
                "message": "Full .zip, .7z, and .rar extraction tools detected.",
                "details": ", ".join(
                    f"{k}={v}" for k, v in atools.items() if isinstance(v, str) and v
                ),
                "fixable": False,
            }
        )

    # 8. f4se / Script Extender
    f4se_status = get_f4se_status(config)
    game_info["f4se_installed"] = bool(f4se_status.get("installed"))
    game_info["f4se_version"] = str(f4se_status.get("f4se_version") or "")
    game_info["steam_shim_active"] = bool(f4se_status.get("steam_shim_active"))
    se_title = f"{spec.se_full_name} ({spec.se_name})" if spec.se_name else "Script Extender"

    if f4se_status["installed"] and f4se_status["runtime_mismatch"]:
        dll_names = ", ".join(d["filename"] for d in f4se_status.get("dlls", []))
        dll_runtimes = ", ".join(d["runtime_version"] for d in f4se_status.get("dlls", []))
        game_ver = f4se_status.get("game_version") or "unknown"
        checks.append(
            {
                "id": "f4se",
                "title": se_title,
                "status": "warn",
                "message": (
                    f"{spec.se_name} runtime mismatch: installed DLL ({dll_names}, targeting v{dll_runtimes}) "
                    f"does not match {spec.exe_name} v{game_ver}."
                ),
                "details": (
                    f"Install the {spec.se_name} release matching your {spec.exe_name} version from the {spec.se_name} panel "
                    f"above in Setup & Health, or {spec.se_name}-dependent plugins will fail to load."
                ),
                "fixable": False,
            }
        )
    elif f4se_status.get("fo3_anniversary_warning"):
        game_ver = f4se_status.get("game_version") or "1.7.0.4"
        if f4se_status["installed"]:
            msg = (
                f"FOSE is installed, but Fallout 3 Steam v{game_ver} requires the "
                "Fallout Anniversary Patcher (Nexus #24913)."
            )
            details = str(f4se_status.get("loader_path") or "")
        else:
            msg = (
                f"Fallout 3 Steam v{game_ver} is incompatible with stock FOSE — "
                "apply the Fallout Anniversary Patcher (Nexus #24913) to enable FOSE."
            )
            details = (
                "The post-2021 Fallout 3 Steam update (v1.7.0.4+) breaks FOSE. "
                "Run the Fallout Anniversary Patcher (Nexus #24913) to downgrade Fallout3.exe to v1.7.0.3."
            )
        checks.append(
            {
                "id": "f4se",
                "title": se_title,
                "status": "warn",
                "message": msg,
                "details": details,
                "fixable": False,
            }
        )
    elif f4se_status["installed"]:
        ver_label = f" v{f4se_status['f4se_version']}" if f4se_status.get("f4se_version") else ""
        dll_names = ", ".join(d["filename"] for d in f4se_status.get("dlls", []))
        scripts_note = (
            ("scripts installed" if f4se_status.get("scripts_installed") else "Data/Scripts missing")
            if f4se_status.get("scripts_required")
            else "ready"
        )
        if not spec.se_supports_launcher_shim:
            launch_note = f"use Steam Launch Options to run {spec.se_loader_exe}"
        elif f4se_status.get("steam_shim_active"):
            launch_note = "Steam Play shim active"
        else:
            launch_note = f"Steam Launch Options or Steam Play shim needed to launch via {spec.se_name}"
        checks.append(
            {
                "id": "f4se",
                "title": se_title,
                "status": "ok",
                "message": f"{spec.se_name}{ver_label} is installed ({dll_names}; {scripts_note}; {launch_note}).",
                "details": str(
                    f4se_status.get("loader_path")
                    or (paths.f4se_exe if paths and paths.f4se_exe else "")
                ),
                "fixable": False,
            }
        )
    else:
        checks.append(
            {
                "id": "f4se",
                "title": se_title,
                "status": "info",
                "message": (
                    f"{spec.se_name} is not installed (optional, required by {spec.se_name}-dependent mods). "
                    f"You can install it directly from the {spec.se_name} panel above in Setup & Health."
                ),
                "details": (
                    f"Use the {spec.se_name} panel above in Setup & Health to download an official release "
                    f"matching your {spec.display_name} version or upload a local {spec.se_name} archive."
                ),
                "fixable": False,
            }
        )

    # 9. nxm_handler
    desktop_file = _nxm_desktop_path()
    desktop_exists = desktop_file.is_file()
    xdg_ok, default_handler = _query_xdg_nxm_default()
    if xdg_ok:
        if desktop_exists and default_handler == "vaultlink-nxm.desktop":
            checks.append(
                {
                    "id": "nxm_handler",
                    "title": "Nexus NXM Protocol Handler",
                    "status": "ok",
                    "message": "nxm:// links are registered to VaultLink.",
                    "details": str(desktop_file),
                    "fixable": False,
                }
            )
        elif desktop_exists:
            checks.append(
                {
                    "id": "nxm_handler",
                    "title": "Nexus NXM Protocol Handler",
                    "status": "warn",
                    "message": (
                        f"vaultlink-nxm.desktop exists, but xdg-mime default is "
                        f"'{default_handler or 'unset'}'."
                    ),
                    "details": str(desktop_file),
                    "fixable": True,
                }
            )
        else:
            checks.append(
                {
                    "id": "nxm_handler",
                    "title": "Nexus NXM Protocol Handler",
                    "status": "warn",
                    "message": "Nexus nxm:// protocol handler is not registered.",
                    "details": str(desktop_file),
                    "fixable": True,
                }
            )
    else:
        if desktop_exists:
            checks.append(
                {
                    "id": "nxm_handler",
                    "title": "Nexus NXM Protocol Handler",
                    "status": "ok",
                    "message": "vaultlink-nxm.desktop is installed (xdg-mime unavailable to query default).",
                    "details": str(desktop_file),
                    "fixable": False,
                }
            )
        else:
            checks.append(
                {
                    "id": "nxm_handler",
                    "title": "Nexus NXM Protocol Handler",
                    "status": "warn",
                    "message": "vaultlink-nxm.desktop is not installed.",
                    "details": str(desktop_file),
                    "fixable": True,
                }
            )

    # 10. Game-specific Engine & Stability Readiness (FNV, FO3, Skyrim LE, Skyrim SE, Starfield)
    if spec.id == "newvegas" and paths is not None and is_valid_game_dir(paths.install_dir, spec.id):
        laa = is_pe_large_address_aware(paths.game_exe)
        game_info["laa_4gb_patched"] = laa
        nvse_dlls = _detect_se_plugin_dlls(paths.data_dir, spec.se_plugins_dir)
        detected_tools: list[str] = []
        if any("jip" in f for f in nvse_dlls):
            detected_tools.append("JIP LN NVSE")
        if any("johnnyguitar" in f for f in nvse_dlls):
            detected_tools.append("JohnnyGuitar")
        if any("nvtf" in f for f in nvse_dlls):
            detected_tools.append("NVTF")
        if any("mlf" in f or "modlimitfix" in f for f in nvse_dlls):
            detected_tools.append("Mod Limit Fix")
        tools_note = f"Detected: {', '.join(detected_tools)}." if detected_tools else "Recommended NVSE plugins: JIP LN NVSE, JohnnyGuitar, NVTF, Mod Limit Fix."
        if laa is True:
            checks.append(
                {
                    "id": "game_tuning",
                    "title": "FNV 4GB Patch & Stability",
                    "status": "ok",
                    "message": f"FalloutNV.exe is 4GB-patched (LARGE_ADDRESS_AWARE enabled). {tools_note}",
                    "details": str(paths.game_exe),
                    "fixable": False,
                }
            )
        elif laa is False:
            checks.append(
                {
                    "id": "game_tuning",
                    "title": "FNV 4GB Patch & Stability",
                    "status": "warn",
                    "message": (
                        "FalloutNV.exe is NOT 4GB-patched (limited to 2 GB RAM). "
                        "Apply the FNV 4GB Patcher (Nexus #62552) to prevent out-of-memory crashes and auto-load xNVSE."
                    ),
                    "details": tools_note,
                    "fixable": False,
                }
            )
        else:
            checks.append(
                {
                    "id": "game_tuning",
                    "title": "FNV 4GB Patch & Stability",
                    "status": "info",
                    "message": f"Could not inspect PE header on FalloutNV.exe. {tools_note}",
                    "details": str(paths.game_exe),
                    "fixable": False,
                }
            )
    elif spec.id == "fallout3" and paths is not None and is_valid_game_dir(paths.install_dir, spec.id):
        laa = is_pe_large_address_aware(paths.game_exe)
        game_info["laa_4gb_patched"] = laa
        fo3_ini = read_ini_values(paths.base_ini) if (paths.base_ini and pfx_exists) else {}
        gen = fo3_ini.get("general", {})
        threaded_ok = gen.get("busethreadedai") == "1" and gen.get("inumhwthreads") in ("2", "1")
        laa_note = (
            "Fallout3.exe is 4GB-patched (LAA)."
            if laa is True
            else ("Fallout3.exe is not 4GB-patched (LAA)." if laa is False else "")
        )
        if not pfx_exists or paths.base_ini is None:
            checks.append(
                {
                    "id": "game_tuning",
                    "title": "FO3 Multi-Core Freeze Fix & 4GB",
                    "status": "info",
                    "message": "Configure Proton prefix first to check Fallout.ini multi-core stability settings.",
                    "details": laa_note,
                    "fixable": False,
                }
            )
        elif threaded_ok:
            checks.append(
                {
                    "id": "game_tuning",
                    "title": "FO3 Multi-Core Freeze Fix & 4GB",
                    "status": "ok",
                    "message": f"Multi-core freeze fix (bUseThreadedAI=1, iNumHWThreads={gen.get('inumhwthreads')}) is set in Fallout.ini. {laa_note}".strip(),
                    "details": str(paths.base_ini),
                    "fixable": False,
                }
            )
        else:
            checks.append(
                {
                    "id": "game_tuning",
                    "title": "FO3 Multi-Core Freeze Fix & 4GB",
                    "status": "warn",
                    "message": (
                        "Fallout 3 often freezes on modern multi-core CPUs without "
                        "[General] bUseThreadedAI=1 and iNumHWThreads=2 in Fallout.ini."
                    ),
                    "details": f"{paths.base_ini}" + (f" · {laa_note}" if laa_note else ""),
                    "fixable": True,
                }
            )
    elif spec.id == "skyrim" and paths is not None and is_valid_game_dir(paths.install_dir, spec.id):
        skse_ini = resolve_ci_subpath(paths.data_dir, "SKSE", "SKSE.ini")
        skse_vals = read_ini_values(skse_ini) if skse_ini.is_file() else {}
        mem = skse_vals.get("memory", {})
        gen = skse_vals.get("general", {})
        heap_ok = _parse_int_ini(mem.get("defaultheapinitialallocmb"), 0) >= 512
        reg_ok = gen.get("clearinvalidregistrations") == "1"
        if heap_ok and reg_ok:
            checks.append(
                {
                    "id": "game_tuning",
                    "title": "Skyrim LE SKSE Memory Patch",
                    "status": "ok",
                    "message": "Data/SKSE/SKSE.ini has the SKSE memory patch and ClearInvalidRegistrations enabled.",
                    "details": str(skse_ini),
                    "fixable": False,
                }
            )
        else:
            checks.append(
                {
                    "id": "game_tuning",
                    "title": "Skyrim LE SKSE Memory Patch",
                    "status": "warn",
                    "message": (
                        "Data/SKSE/SKSE.ini is missing [Memory] DefaultHeapInitialAllocMB=768 / "
                        "ScrapHeapSizeMB=256 and [General] ClearInvalidRegistrations=1 (prevents 32-bit Skyrim LE crashes)."
                    ),
                    "details": str(skse_ini),
                    "fixable": True,
                }
            )
    elif spec.id == "skyrimse" and paths is not None and is_valid_game_dir(paths.install_dir, spec.id):
        skse_files = _detect_se_plugin_dlls(paths.data_dir, spec.se_plugins_dir)
        has_addr_lib = any(f.startswith(("version-", "versionlib-")) and f.endswith(".bin") for f in skse_files)
        has_engine_fixes = any("enginefixes" in f and f.endswith(".dll") for f in skse_files)
        detected = []
        if has_addr_lib:
            detected.append("Address Library")
        if has_engine_fixes:
            detected.append("SSE Engine Fixes")
        if has_addr_lib:
            checks.append(
                {
                    "id": "game_tuning",
                    "title": "Skyrim SE/AE Core Modding Libraries",
                    "status": "ok",
                    "message": f"Detected {', '.join(detected)} in Data/SKSE/Plugins/.",
                    "details": str(resolve_ci_subpath(paths.data_dir, *spec.se_plugins_dir)),
                    "fixable": False,
                }
            )
        else:
            checks.append(
                {
                    "id": "game_tuning",
                    "title": "Skyrim SE/AE Core Modding Libraries",
                    "status": "info",
                    "message": (
                        "Address Library for SKSE Plugins (Nexus #32444) not detected yet — "
                        "required by most SKSE64 DLL mods on AE 1.6+ and SE 1.5.97."
                    ),
                    "details": str(resolve_ci_subpath(paths.data_dir, *spec.se_plugins_dir)),
                    "fixable": False,
                }
            )
    elif spec.id == "starfield" and paths is not None and is_valid_game_dir(paths.install_dir, spec.id):
        sfse_files = _detect_se_plugin_dlls(paths.data_dir, spec.se_plugins_dir)
        has_addr_lib = any(f.startswith(("version-", "versionlib-")) and f.endswith(".bin") for f in sfse_files)
        ver_nums = [int(x) for x in re.findall(r"\d+", str(game_info.get("version", "")))]
        native_ptxt = len(ver_nums) >= 3 and (ver_nums[0], ver_nums[1], ver_nums[2]) >= (1, 12, 30)
        if len(ver_nums) >= 3 and not native_ptxt:
            checks.append(
                {
                    "id": "game_tuning",
                    "title": "Starfield Plugins.txt & SFSE Libraries",
                    "status": "warn",
                    "message": (
                        f"Starfield v{game_info['version']} predates v1.12.30 native Plugins.txt support — "
                        "update Starfield or install Plugins.txt Enabler (SFSE)."
                    ),
                    "details": str(paths.game_exe),
                    "fixable": False,
                }
            )
        else:
            addr_note = (
                "Address Library for SFSE detected."
                if has_addr_lib
                else "Install Address Library for SFSE Plugins (Nexus #3256) if using SFSE DLL mods."
            )
            checks.append(
                {
                    "id": "game_tuning",
                    "title": "Starfield Plugins.txt & SFSE Libraries",
                    "status": "ok" if (native_ptxt or has_addr_lib) else "info",
                    "message": (
                        f"Native Plugins.txt support active (v{game_info['version']}). {addr_note}"
                        if native_ptxt
                        else addr_note
                    ),
                    "details": str(resolve_ci_subpath(paths.data_dir, *spec.se_plugins_dir)),
                    "fixable": False,
                }
            )

    ok_count = sum(1 for c in checks if c["status"] == "ok")
    warn_count = sum(1 for c in checks if c["status"] == "warn")
    error_count = sum(1 for c in checks if c["status"] == "error")

    resolved_paths: dict[str, str] = {
        "install_dir": str(paths.install_dir) if paths else "",
        "game_exe": str(paths.game_exe) if paths else "",
        "data_dir": str(paths.data_dir) if paths else "",
        "f4se_exe": str(paths.f4se_exe) if (paths and paths.f4se_exe) else "",
        "proton_prefix": str(paths.proton_prefix) if (paths and paths.proton_prefix) else "",
        "user_dir": str(paths.user_dir) if (paths and paths.user_dir) else "",
        "documents_dir": str(paths.documents_dir) if (paths and paths.documents_dir) else "",
        "appdata_dir": str(paths.appdata_dir) if (paths and paths.appdata_dir) else "",
        "custom_ini": str(paths.custom_ini) if (paths and paths.custom_ini) else "",
        "prefs_ini": str(paths.prefs_ini) if (paths and paths.prefs_ini) else "",
        "base_ini": str(paths.base_ini) if (paths and paths.base_ini) else "",
        "plugins_txt": str(paths.plugins_txt) if (paths and paths.plugins_txt) else "",
        "loadorder_txt": str(paths.loadorder_txt) if (paths and paths.loadorder_txt) else "",
        "staging_dir": str(staging_dir),
        "downloads_dir": str(config.effective_downloads_dir()),
    }

    return {
        "ready": error_count == 0,
        "ok_count": ok_count,
        "warn_count": warn_count,
        "error_count": error_count,
        "total": len(checks),
        "checks": checks,
        "game_info": game_info,
        "resolved_paths": resolved_paths,
    }


def _apply_single_fix(
    check_id: str,
    config: AppConfig,
    config_mgr: ConfigManager,
    store: StateStore,
    launcher_script: Path | None = None,
) -> tuple[AppConfig, dict[str, Any]]:
    spec = get_game(config.active_game)

    if check_id == "proton_prefix":
        paths = resolve_game_paths(config.install_path, config.proton_prefix, game_id=spec.id)
        if (
            paths is None
            or paths.proton_prefix is None
            or not (paths.proton_prefix / "drive_c").is_dir()
        ):
            install_dir = Path(config.install_path).expanduser() if config.install_path else None
            discovered = discover_proton_prefix(install_dir, game_id=spec.id)
            if discovered is None:
                return config, {
                    "fixed": False,
                    "error": "No valid Proton prefix (drive_c) could be discovered.",
                }
            config = config_mgr.update(proton_prefix=str(discovered))
            paths = resolve_game_paths(config.install_path, config.proton_prefix, game_id=spec.id)

        if paths is None or paths.documents_dir is None or paths.appdata_dir is None:
            return config, {
                "fixed": False,
                "error": "Unable to resolve Proton Documents/AppData folders.",
            }

        paths.documents_dir.mkdir(parents=True, exist_ok=True)
        paths.appdata_dir.mkdir(parents=True, exist_ok=True)
        if not config.proton_prefix and paths.proton_prefix is not None:
            config = config_mgr.update(proton_prefix=str(paths.proton_prefix))
        return config, {
            "fixed": True,
            "proton_prefix": str(paths.proton_prefix),
            "documents_dir": str(paths.documents_dir),
            "appdata_dir": str(paths.appdata_dir),
        }

    if check_id == "custom_ini":
        if spec.archive_invalidation_target == "none" or not spec.archive_invalidation_ini:
            return config, {"fixed": True, "changed": False}
        paths = resolve_game_paths(config.install_path, config.proton_prefix, game_id=spec.id)
        target_ini = (
            (paths.base_ini if spec.archive_invalidation_target == "base_ini" else paths.custom_ini)
            if paths
            else None
        )
        if target_ini is None:
            return config, {"fixed": False, "error": "Proton prefix is not configured."}
        ini_updates: dict[str, dict[str, str]] = {
            sec: dict(kvs) for sec, kvs in spec.archive_invalidation_ini.items()
        }
        bsa_created = False
        bsa_path_str = ""
        if spec.bsa_redirection_supported and paths is not None and paths.data_dir.is_dir():
            existing_bsa = find_case_insensitive(paths.data_dir, BSA_REDIRECTION_FILENAME)
            bsa_target = existing_bsa if existing_bsa is not None else (paths.data_dir / BSA_REDIRECTION_FILENAME)
            if not bsa_target.is_file():
                bsa_target.write_bytes(_EMPTY_BSA_V104_BYTES)
                bsa_created = True
            bsa_path_str = str(bsa_target)
            cur_vals = read_ini_values(target_ini)
            existing_list = cur_vals.get("archive", {}).get("sarchivelist", "")
            ini_updates.setdefault("Archive", {})["SArchiveList"] = _build_bsa_redirection_archive_list(
                existing_list, spec.bsa_default_archive_list
            )
        res = patch_ini_file(target_ini, ini_updates)
        # On FNV, if FalloutCustom.ini already exists (e.g. JIP LN NVSE), keep its [Archive] in sync too
        if (
            spec.id == "newvegas"
            and paths is not None
            and paths.custom_ini is not None
            and paths.custom_ini != target_ini
            and paths.custom_ini.is_file()
        ):
            patch_ini_file(paths.custom_ini, ini_updates)
        if bsa_path_str:
            res["bsa_redirection_path"] = bsa_path_str
            res["bsa_created"] = bsa_created
        return config, {"fixed": True, **res}

    if check_id == "prefs_ini":
        if not spec.launcher_file_selection_required:
            return config, {"fixed": True, "changed": False}
        paths = resolve_game_paths(config.install_path, config.proton_prefix, game_id=spec.id)
        if paths is None or paths.prefs_ini is None:
            return config, {"fixed": False, "error": "Proton prefix is not configured."}
        res = patch_ini_file(
            paths.prefs_ini,
            {"Launcher": {"bEnableFileSelection": "1"}},
        )
        return config, {"fixed": True, **res}

    if check_id == "plugins_txt":
        paths = resolve_game_paths(config.install_path, config.proton_prefix, game_id=spec.id)
        removed_dups: list[str] = []
        if paths is not None and paths.appdata_dir is not None and paths.appdata_dir.is_dir():
            ptxt_label = spec.plugins_txt_name or "plugins.txt"
            dups = _find_plugins_txt_duplicates(paths.appdata_dir, ptxt_label)
            if dups:
                keep = dups[0] if dups[0].name == ptxt_label else None
                ts = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
                for dup in dups:
                    if keep is not None and dup == keep:
                        continue
                    try:
                        if dup.is_file() and not dup.is_symlink():
                            os.chmod(dup, 0o644)
                            backup_path = Path(f"{dup}.case_dup.bak.{ts}")
                            if backup_path.exists():
                                ts_us = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S%f")
                                backup_path = Path(f"{dup}.case_dup.bak.{ts_us}")
                            shutil.copy2(dup, backup_path)
                        dup.unlink(missing_ok=True)
                        removed_dups.append(dup.name)
                    except OSError:
                        pass
        res = write_plugins_files(config, store)
        if removed_dups:
            res["removed_duplicates"] = removed_dups
        return config, {"fixed": bool(res.get("written")), **res}

    if check_id == "case_collisions":
        paths = resolve_game_paths(config.install_path, config.proton_prefix, game_id=spec.id)
        if paths is None or not paths.data_dir.is_dir():
            return config, {"fixed": False, "error": "Game Data directory not found."}
        res = fix_case_collisions(paths.data_dir)
        if spec.id == "starfield" and paths.documents_dir is not None:
            docs_data, sf_loose = _find_starfield_docs_loose_files(paths.documents_dir)
            if docs_data is not None and sf_loose:
                res["starfield_docs_backup"] = _archive_starfield_docs_loose_files(
                    docs_data, config.effective_backups_dir()
                )
        return config, {"fixed": True, **res}

    if check_id == "game_tuning":
        paths = resolve_game_paths(config.install_path, config.proton_prefix, game_id=spec.id)
        if paths is None:
            return config, {"fixed": False, "error": f"{spec.display_name} paths are not configured."}
        if spec.id == "fallout3":
            if paths.base_ini is None:
                return config, {"fixed": False, "error": "Proton prefix is not configured."}
            res = patch_ini_file(
                paths.base_ini,
                {"General": {"bUseThreadedAI": "1", "iNumHWThreads": "2"}},
            )
            return config, {"fixed": True, **res}
        if spec.id == "skyrim":
            if not paths.data_dir.is_dir():
                return config, {"fixed": False, "error": "Skyrim Data/ directory not found."}
            skse_ini = resolve_ci_subpath(paths.data_dir, "SKSE", "SKSE.ini")
            res = patch_ini_file(
                skse_ini,
                {
                    "General": {"ClearInvalidRegistrations": "1"},
                    "Memory": {"DefaultHeapInitialAllocMB": "768", "ScrapHeapSizeMB": "256"},
                },
            )
            return config, {"fixed": True, **res}
        return config, {"fixed": False, "error": f"No automatic tuning fix defined for {spec.display_name}."}

    if check_id == "deploy_method":
        config = config_mgr.update(deploy_method="symlink")
        return config, {"fixed": True, "deploy_method": "symlink"}

    if check_id == "nxm_handler":
        register_fn = None
        try:
            from . import nexus as nexus_mod  # type: ignore[attr-defined]

            register_fn = getattr(nexus_mod, "register_nxm_handler", None)
        except ImportError:
            register_fn = None

        if callable(register_fn):
            try:
                sig = inspect.signature(register_fn)
                if len(sig.parameters) == 0:
                    res = register_fn()
                else:
                    res = register_fn(launcher_script)
                if isinstance(res, dict):
                    return config, {"fixed": True, **res}
                return config, {"fixed": bool(res), "result": res}
            except Exception as exc:
                return config, {"fixed": False, "error": str(exc)}

        res = _register_nxm_handler_fallback(launcher_script)
        return config, res

    return config, {"fixed": False, "error": f"Unknown or non-fixable check id: {check_id}"}


def apply_fix(
    check_id: str,
    config: AppConfig,
    config_mgr: ConfigManager,
    store: StateStore,
    launcher_script: Path | None = None,
) -> dict[str, Any]:
    """Apply a single health-check fix or all currently failing fixable checks."""
    applied: list[str] = []
    results: dict[str, Any] = {}
    current_cfg = config

    if check_id == "all":
        health = run_health_checks(current_cfg, store)
        checks_by_id = {c["id"]: c for c in health["checks"]}

        # Fix proton_prefix first so INI and plugins.txt checks become fixable immediately
        p_check = checks_by_id.get("proton_prefix")
        if p_check and p_check["status"] != "ok" and p_check["fixable"]:
            current_cfg, res = _apply_single_fix(
                "proton_prefix", current_cfg, config_mgr, store, launcher_script
            )
            applied.append("proton_prefix")
            results["proton_prefix"] = res
            health = run_health_checks(current_cfg, store)
            checks_by_id = {c["id"]: c for c in health["checks"]}

        for cid in FIXABLE_CHECK_ORDER:
            if cid == "proton_prefix":
                continue
            chk = checks_by_id.get(cid)
            if chk and chk["status"] != "ok" and chk["fixable"]:
                current_cfg, res = _apply_single_fix(
                    cid, current_cfg, config_mgr, store, launcher_script
                )
                applied.append(cid)
                results[cid] = res
    else:
        current_cfg, res = _apply_single_fix(
            check_id, current_cfg, config_mgr, store, launcher_script
        )
        applied.append(check_id)
        results[check_id] = res

    return {
        "applied": applied,
        "results": results,
        "health": run_health_checks(current_cfg, store),
    }


VALID_DISPLAY_MODES = ("fullscreen", "borderless", "windowed")


def detect_monitor_resolution() -> dict[str, Any]:
    """Best-effort detection of the primary Linux monitor's native/current resolution."""
    # 0. Try kscreen-doctor (KDE Plasma 5/6 on SteamOS & Steam Deck — respects panel rotation!)
    kscreen = shutil.which("kscreen-doctor")
    if kscreen and (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        try:
            proc = subprocess.run(
                [kscreen, "-o"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout:
                clean = re.sub(r"\x1b\[[0-9;]*m", "", proc.stdout)
                m_ks = re.search(r"Geometry:\s*-?\d+,-?\d+\s+(\d{3,5})x(\d{3,5})", clean)
                if m_ks:
                    return {
                        "width": int(m_ks.group(1)),
                        "height": int(m_ks.group(2)),
                        "source": "kscreen-doctor",
                    }
        except (OSError, subprocess.SubprocessError, ValueError):
            pass

    # 1. Try xrandr (X11 / XWayland — works on Linux Mint Cinnamon, XFCE, MATE, KDE, GNOME)
    xrandr = shutil.which("xrandr")
    if xrandr and (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        try:
            proc = subprocess.run(
                [xrandr, "--current"],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout:
                out = proc.stdout
                # Prefer connected primary output's current mode (e.g. "DP-1 connected primary 2560x1440+0+0")
                m_prim = re.search(r"\bconnected\s+primary\s+(\d{3,5})x(\d{3,5})\+\d+\+\d+", out)
                if m_prim:
                    return {
                        "width": int(m_prim.group(1)),
                        "height": int(m_prim.group(2)),
                        "source": "xrandr (primary)",
                    }
                # Fallback: any connected output's active geometry
                m_conn = re.search(r"\bconnected\s+(\d{3,5})x(\d{3,5})\+\d+\+\d+", out)
                if m_conn:
                    return {
                        "width": int(m_conn.group(1)),
                        "height": int(m_conn.group(2)),
                        "source": "xrandr",
                    }
                # Fallback: starred active mode line
                m_star = re.search(r"^\s+(\d{3,5})x(\d{3,5})\s+\d+(?:\.\d+)?\*", out, re.MULTILINE)
                if m_star:
                    return {
                        "width": int(m_star.group(1)),
                        "height": int(m_star.group(2)),
                        "source": "xrandr",
                    }
        except (OSError, subprocess.SubprocessError, ValueError):
            pass

    # 2. Try wlr-randr (wlroots Wayland compositors)
    wlr = shutil.which("wlr-randr")
    if wlr and os.environ.get("WAYLAND_DISPLAY"):
        try:
            proc = subprocess.run(
                [wlr],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout:
                m_wlr = re.search(r"(\d{3,5})x(\d{3,5})\s+px[^\n]*\bcurrent\b", proc.stdout)
                if m_wlr:
                    return {
                        "width": int(m_wlr.group(1)),
                        "height": int(m_wlr.group(2)),
                        "source": "wlr-randr",
                    }
        except (OSError, subprocess.SubprocessError, ValueError):
            pass

    # 3. Try xdpyinfo
    xdpy = shutil.which("xdpyinfo")
    if xdpy and os.environ.get("DISPLAY"):
        try:
            proc = subprocess.run(
                [xdpy],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout:
                m_dpy = re.search(r"dimensions:\s+(\d{3,5})x(\d{3,5})\s+pixels", proc.stdout)
                if m_dpy:
                    return {
                        "width": int(m_dpy.group(1)),
                        "height": int(m_dpy.group(2)),
                        "source": "xdpyinfo",
                    }
        except (OSError, subprocess.SubprocessError, ValueError):
            pass

    # 4. Fallback: DRM sysfs connected connector preferred mode
    drm_root = Path("/sys/class/drm")
    if drm_root.is_dir():
        try:
            for status_file in sorted(drm_root.glob("card*-*/status")):
                if status_file.read_text(encoding="utf-8", errors="ignore").strip() != "connected":
                    continue
                modes_file = status_file.parent / "modes"
                if modes_file.is_file():
                    first_mode = modes_file.read_text(encoding="utf-8", errors="ignore").splitlines()
                    if first_mode:
                        m_drm = re.match(r"^(\d{3,5})x(\d{3,5})", first_mode[0].strip())
                        if m_drm:
                            return {
                                "width": int(m_drm.group(1)),
                                "height": int(m_drm.group(2)),
                                "source": "drm",
                            }
        except (OSError, ValueError):
            pass

    return {"width": 0, "height": 0, "source": ""}


def _parse_int_ini(val: str | None, default: int) -> int:
    if val is None:
        return default
    try:
        return int(float(str(val).strip()))
    except (ValueError, TypeError):
        return default


def get_display_settings(config: AppConfig) -> dict[str, Any]:
    """Read current [Display] settings from the active game's Prefs INI plus detected monitor resolution."""
    spec = get_game(config.active_game)
    paths = resolve_game_paths(config.install_path, config.proton_prefix, game_id=spec.id)
    prefs_ini = paths.prefs_ini if paths is not None else None
    prefs_exists = bool(prefs_ini and prefs_ini.is_file())
    detected = detect_monitor_resolution()

    ini_data = read_ini_values(prefs_ini) if prefs_exists and prefs_ini is not None else {}
    disp = ini_data.get("display", {})
    base_disp: dict[str, str] = {}
    if (
        spec.id in ("newvegas", "fallout3", "skyrim")
        and paths is not None
        and paths.base_ini is not None
        and paths.base_ini.is_file()
    ):
        base_disp = read_ini_values(paths.base_ini).get("display", {})

    has_size = "isize w" in disp and "isize h" in disp
    width = _parse_int_ini(disp.get("isize w"), detected["width"] or 1920)
    height = _parse_int_ini(disp.get("isize h"), detected["height"] or 1080)
    full_screen = _parse_int_ini(disp.get("bfull screen"), 1) == 1
    borderless = _parse_int_ini(disp.get("bborderless"), 1 if spec.id == "starfield" else 0) == 1

    if spec.id == "starfield":
        # Starfield: borderless fullscreen uses bFull Screen=1 + bBorderless=1
        if borderless and full_screen:
            mode = "borderless"
        elif full_screen:
            mode = "fullscreen"
        else:
            mode = "windowed"
    else:
        if full_screen:
            mode = "fullscreen"
        elif borderless:
            mode = "borderless"
        else:
            mode = "windowed"

    location_x = _parse_int_ini(disp.get("ilocation x"), 0)
    location_y = _parse_int_ini(disp.get("ilocation y"), 0)
    vsync_key = "bEnableVSync" if spec.id == "starfield" else "iPresentInterval"
    if spec.id == "starfield":
        vsync = _parse_int_ini(disp.get("benablevsync"), 1) != 0
    else:
        raw_vsync = disp.get("ipresentinterval")
        if raw_vsync is None:
            raw_vsync = base_disp.get("ipresentinterval")
        vsync = _parse_int_ini(raw_vsync, 1) != 0

    borderless_note = ""
    if spec.id in ("newvegas", "fallout3"):
        borderless_note = (
            f"{spec.display_name} does not have native borderless mode; Borderless sets Windowed in INI "
            "(pair with OneTweak, NVTF, or Proton gamescope for true borderless fullscreen)."
        )
    elif spec.id == "starfield":
        borderless_note = "Starfield uses Borderless Fullscreen (bFull Screen=1, bBorderless=1) and bEnableVSync in StarfieldPrefs.ini."

    return {
        "game_id": spec.id,
        "game_name": spec.display_name,
        "prefs_ini_name": spec.prefs_ini_name,
        "vsync_key": vsync_key,
        "borderless_note": borderless_note,
        "configured": prefs_ini is not None,
        "prefs_ini_path": str(prefs_ini) if prefs_ini is not None else "",
        "prefs_ini_exists": prefs_exists,
        "has_saved_size": has_size,
        "width": width,
        "height": height,
        "mode": mode,
        "full_screen": full_screen,
        "borderless": borderless,
        "location_x": location_x,
        "location_y": location_y,
        "vsync": vsync,
        "detected_monitor": detected,
    }


def save_display_settings(
    config: AppConfig,
    *,
    width: int,
    height: int,
    mode: str = "fullscreen",
    location_x: int = 0,
    location_y: int = 0,
    vsync: bool | None = None,
) -> dict[str, Any]:
    """Safely update [Display] settings in the active game's Prefs INI with a timestamped backup."""
    spec = get_game(config.active_game)
    try:
        w = int(width)
        h = int(height)
        lx = int(location_x)
        ly = int(location_y)
    except (ValueError, TypeError) as exc:
        raise ValueError("Width, height, and window position must be valid integers.") from exc

    if not (640 <= w <= 15360) or not (480 <= h <= 8640):
        raise ValueError("Resolution must be between 640x480 and 15360x8640.")

    mode_clean = str(mode or "fullscreen").strip().lower()
    if mode_clean not in VALID_DISPLAY_MODES:
        raise ValueError(f"Display mode must be one of: {', '.join(VALID_DISPLAY_MODES)}.")

    paths = resolve_game_paths(config.install_path, config.proton_prefix, game_id=spec.id)
    if paths is None or paths.prefs_ini is None:
        raise ValueError(
            f"{spec.display_name} Proton prefix is not resolved yet. Save your Install Directory and Proton Prefix first."
        )

    paths.prefs_ini.parent.mkdir(parents=True, exist_ok=True)
    if spec.id == "starfield":
        updates: dict[str, str] = {
            "iSize W": str(w),
            "iSize H": str(h),
            "bFull Screen": "1" if mode_clean in ("fullscreen", "borderless") else "0",
            "bBorderless": "1" if mode_clean == "borderless" else "0",
            "iLocation X": str(lx),
            "iLocation Y": str(ly),
        }
        if vsync is not None:
            updates["bEnableVSync"] = "1" if vsync else "0"
    else:
        updates = {
            "iSize W": str(w),
            "iSize H": str(h),
            "bFull Screen": "1" if mode_clean == "fullscreen" else "0",
            "bBorderless": "1" if mode_clean == "borderless" else "0",
            "bMaximizeWindow": "0",
            "iLocation X": str(lx),
            "iLocation Y": str(ly),
        }
        if vsync is not None:
            updates["iPresentInterval"] = "1" if vsync else "0"

    patch_res = patch_ini_file(paths.prefs_ini, {"Display": updates}, create_backup=True)
    # On FO3 / FNV / Skyrim LE, also sync iPresentInterval into the base INI if present
    if (
        vsync is not None
        and spec.id in ("newvegas", "fallout3", "skyrim")
        and paths.base_ini is not None
        and paths.base_ini != paths.prefs_ini
        and paths.base_ini.is_file()
    ):
        patch_ini_file(
            paths.base_ini,
            {"Display": {"iPresentInterval": "1" if vsync else "0"}},
            create_backup=True,
        )
    current = get_display_settings(config)
    return {
        **current,
        "changed": bool(patch_res.get("changed")),
        "backup": patch_res.get("backup"),
    }
