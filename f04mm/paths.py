"""Linux XDG paths, Steam/Proton auto-discovery, and Fallout 4 path resolution."""

from __future__ import annotations

import os
import re
import struct
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

from . import STEAM_APP_ID
from .games import (
    DEFAULT_GAME_ID,
    GAMES,
    GameSpec,
    detect_edition,
    get_game,
    list_games,
)


def get_config_dir() -> Path:
    env = os.environ.get("F04MM_CONFIG_DIR")
    if env:
        p = Path(env).expanduser()
    else:
        xdg = os.environ.get("XDG_CONFIG_HOME")
        base = Path(xdg).expanduser() if xdg else Path.home() / ".config"
        p = base / "f04mm"
    p.mkdir(parents=True, exist_ok=True)
    return p


def get_data_dir() -> Path:
    env = os.environ.get("F04MM_DATA_DIR")
    if env:
        p = Path(env).expanduser()
    else:
        xdg = os.environ.get("XDG_DATA_HOME")
        base = Path(xdg).expanduser() if xdg else Path.home() / ".local" / "share"
        p = base / "f04mm"
    p.mkdir(parents=True, exist_ok=True)
    return p


def get_cache_dir() -> Path:
    env = os.environ.get("F04MM_CACHE_DIR")
    if env:
        p = Path(env).expanduser()
    else:
        xdg = os.environ.get("XDG_CACHE_HOME")
        base = Path(xdg).expanduser() if xdg else Path.home() / ".cache"
        p = base / "f04mm"
    p.mkdir(parents=True, exist_ok=True)
    return p


def get_app_paths() -> dict[str, Path]:
    cfg = get_config_dir()
    data = get_data_dir()
    cache = get_cache_dir()
    paths = {
        "config_dir": cfg,
        "config_file": cfg / "config.json",
        "server_file": cfg / "server.json",
        "data_dir": data,
        "db_file": data / "state.db",
        "downloads_dir": data / "downloads",
        "staging_dir": data / "staging",
        "backups_dir": data / "backups",
        "cache_dir": cache,
        "thumbnails_dir": cache / "thumbnails",
    }
    for key in ("downloads_dir", "staging_dir", "backups_dir", "thumbnails_dir"):
        paths[key].mkdir(parents=True, exist_ok=True)
    return paths


def get_game_paths(game_id: str = DEFAULT_GAME_ID) -> dict[str, Path]:
    """Return isolated storage paths for a specific game.

    Fallout 4 retains the original top-level XDG paths for 100% backward compatibility.
    Other Bethesda games are isolated under ``<data_dir>/games/<game_id>/`` and
    ``<cache_dir>/games/<game_id>/``.
    """
    spec = get_game(game_id)
    base = get_app_paths()
    if spec.id == DEFAULT_GAME_ID:
        return {
            "db_file": base["db_file"],
            "downloads_dir": base["downloads_dir"],
            "staging_dir": base["staging_dir"],
            "backups_dir": base["backups_dir"],
            "cache_dir": base["cache_dir"],
            "se_manifest": base["backups_dir"] / "f4se_manifest.json",
            "loot_masterlist": base["cache_dir"] / "loot_masterlist.yaml",
            "loot_masterlist_meta": base["cache_dir"] / "loot_masterlist_meta.json",
        }

    game_data = base["data_dir"] / "games" / spec.id
    game_cache = base["cache_dir"] / "games" / spec.id
    gpaths = {
        "db_file": game_data / "state.db",
        "downloads_dir": game_data / "downloads",
        "staging_dir": game_data / "staging",
        "backups_dir": game_data / "backups",
        "cache_dir": game_cache,
        "se_manifest": game_data / "backups" / "se_manifest.json",
        "loot_masterlist": game_cache / "loot_masterlist.yaml",
        "loot_masterlist_meta": game_cache / "loot_masterlist_meta.json",
    }
    for key in ("downloads_dir", "staging_dir", "backups_dir", "cache_dir"):
        gpaths[key].mkdir(parents=True, exist_ok=True)
    return gpaths


def find_case_insensitive(parent: Path, name: str) -> Path | None:
    """Locate a direct child of `parent` matching `name` case-insensitively."""
    direct = parent / name
    if direct.exists():
        return direct
    if not parent.is_dir():
        return None
    target = name.lower()
    try:
        for entry in parent.iterdir():
            if entry.name.lower() == target:
                return entry
    except OSError:
        return None
    return None


def resolve_ci_subpath(root: Path, *parts: str) -> Path:
    """Walk `parts` from `root` matching existing directory/file names case-insensitively."""
    cur = root
    for part in parts:
        found = find_case_insensitive(cur, part)
        cur = found if found is not None else cur / part
    return cur


def candidate_steam_roots() -> list[Path]:
    home = Path.home()
    candidates = [
        home / ".local" / "share" / "Steam",
        home / ".steam" / "steam",
        home / ".steam" / "root",
        home / ".steam" / "debian-installation",
        home / ".var" / "app" / "com.valvesoftware.Steam" / ".local" / "share" / "Steam",
        home / ".var" / "app" / "com.valvesoftware.Steam" / "data" / "Steam",
        home / ".var" / "app" / "com.valvesoftware.Steam" / ".steam" / "steam",
        home / "snap" / "steam" / "common" / ".local" / "share" / "Steam",
    ]
    seen: set[Path] = set()
    existing: list[Path] = []
    for c in candidates:
        if c.exists():
            try:
                resolved = c.resolve()
            except OSError:
                resolved = c
            if resolved not in seen:
                seen.add(resolved)
                existing.append(resolved)
    return existing


def parse_libraryfolders_vdf(vdf_path: Path) -> list[Path]:
    """Parse Steam's libraryfolders.vdf to extract all Steam library root paths."""
    libraries: list[Path] = []
    if not vdf_path.is_file():
        return libraries
    try:
        text = vdf_path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return libraries

    # Modern Steam VDF: "path"  "/mnt/games/SteamLibrary"
    for match in re.finditer(r'"path"\s+"([^"]+)"', text):
        raw = match.group(1).replace("\\\\", "\\")
        p = Path(raw)
        if p.exists() and p not in libraries:
            libraries.append(p)

    # Legacy Steam VDF: "1"  "/mnt/games/SteamLibrary"
    for match in re.finditer(r'"\d+"\s+"(/[^"]+)"', text):
        raw = match.group(1).replace("\\\\", "\\")
        p = Path(raw)
        if p.exists() and p not in libraries:
            libraries.append(p)

    return libraries


def discover_steam_libraries(extra_roots: Iterable[Path] = ()) -> list[Path]:
    seen: set[Path] = set()
    libraries: list[Path] = []

    def add(p: Path) -> None:
        if not p.exists():
            return
        try:
            rp = p.resolve()
        except OSError:
            rp = p
        if rp not in seen:
            seen.add(rp)
            libraries.append(rp)

    roots = list(candidate_steam_roots()) + list(extra_roots)
    for root in roots:
        add(root)
        for rel in (Path("steamapps") / "libraryfolders.vdf", Path("config") / "libraryfolders.vdf"):
            for lib in parse_libraryfolders_vdf(root / rel):
                add(lib)

    # Fallback scan for SteamOS SD cards (/run/media/mmcblk0p1, /run/media/$USER/*)
    # and Linux Mint/Ubuntu removable drives (/media/$USER/*)
    user = os.environ.get("USER") or ""
    media_bases = [Path("/run/media")]
    if user:
        media_bases.extend([Path("/run/media") / user, Path("/media") / user])
    for base in media_bases:
        if not base.is_dir():
            continue
        try:
            for child in base.iterdir():
                if not child.is_dir():
                    continue
                if (child / "steamapps").is_dir():
                    add(child)
                elif (child / "SteamLibrary" / "steamapps").is_dir():
                    add(child / "SteamLibrary")
        except OSError:
            continue
    return libraries


def is_valid_game_dir(path: Path, game_id: str = DEFAULT_GAME_ID) -> bool:
    """Return True if `path` contains the target game's executable and Data/ directory."""
    if not path.is_dir():
        return False
    spec = get_game(game_id)
    exe = find_case_insensitive(path, spec.exe_name)
    data = find_case_insensitive(path, spec.data_dir_name)
    return exe is not None and exe.is_file() and data is not None and data.is_dir()


def detect_game_in_dir(path: Path) -> GameSpec | None:
    """Identify which supported Bethesda game lives in `path`, if any."""
    if not path.is_dir():
        return None
    for spec in list_games():
        if is_valid_game_dir(path, spec.id):
            return spec
    return None


def is_valid_fallout4_dir(path: Path) -> bool:
    return is_valid_game_dir(path, DEFAULT_GAME_ID)


def normalize_prefix_path(path: Path) -> Path:
    """Normalize a Wine/Proton prefix path so it points to the directory containing `drive_c`."""
    if (path / "drive_c").is_dir():
        return path
    if (path / "pfx" / "drive_c").is_dir():
        return path / "pfx"
    if path.name == "drive_c" and path.is_dir():
        return path.parent
    return path


def detect_prefix_user_dir(prefix_dir: Path) -> Path:
    """Locate `drive_c/users/<username>` inside a Proton/Wine prefix."""
    pfx = normalize_prefix_path(prefix_dir)
    users_dir = resolve_ci_subpath(pfx, "drive_c", "users")
    steamuser = find_case_insensitive(users_dir, "steamuser")
    if steamuser is not None and steamuser.is_dir():
        return steamuser
    # Fallback for Lutris/Heroic/Wine prefixes using local username or single user dir
    cur_user = os.environ.get("USER", "")
    if cur_user:
        u = find_case_insensitive(users_dir, cur_user)
        if u is not None and u.is_dir():
            return u
    if users_dir.is_dir():
        for child in sorted(users_dir.iterdir()):
            if child.is_dir() and child.name.lower() not in ("public", "default", "all users"):
                return child
    return users_dir / "steamuser"


def discover_proton_prefix(
    game_dir: Path | None = None,
    libraries: Iterable[Path] = (),
    game_id: str = DEFAULT_GAME_ID,
) -> Path | None:
    """Find the Proton compatdata/<AppID>/pfx prefix matching the specified game."""
    spec = get_game(game_id)
    app_ids = spec.steam_app_ids or (STEAM_APP_ID,)
    candidates: list[Path] = []
    if game_dir is not None:
        # Usually <Library>/steamapps/common/<Game> -> <Library>/steamapps/compatdata/<AppID>/pfx
        for parent in game_dir.parents:
            if parent.name.lower() == "steamapps":
                for aid in app_ids:
                    candidates.append(parent / "compatdata" / aid / "pfx")
                    candidates.append(parent / "compatdata" / aid)
                break

    libs = list(libraries) if libraries else discover_steam_libraries()
    for lib in libs:
        for aid in app_ids:
            candidates.append(lib / "steamapps" / "compatdata" / aid / "pfx")
            candidates.append(lib / "steamapps" / "compatdata" / aid)

    for c in candidates:
        norm = normalize_prefix_path(c)
        if (norm / "drive_c").is_dir():
            return norm
    return None


@dataclass
class DiscoveredInstall:
    install_path: str
    proton_prefix: str
    source: str
    version: str
    game_id: str = DEFAULT_GAME_ID


def detect_game_version(game_exe: Path, game_id: str = DEFAULT_GAME_ID) -> dict[str, str]:
    """Read PE FileVersion from a Bethesda game executable (pure Python, no external tools)."""
    spec = get_game(game_id)
    info = {"version": "unknown", "edition": "Unknown"}
    if not game_exe.is_file():
        return info
    try:
        data = game_exe.read_bytes()
    except OSError:
        return info

    # VS_FIXEDFILEINFO signature: 0xFEEF04BD (little-endian: bd 04 ef fe)
    sig = b"\xbd\x04\xef\xfe"
    idx = data.rfind(sig)
    if idx != -1 and idx + 52 <= len(data):
        try:
            # struct VS_FIXEDFILEINFO:
            # dwSignature(I), dwStrucVersion(I), dwFileVersionMS(I), dwFileVersionLS(I)
            _, _, ms, ls = struct.unpack_from("<IIII", data, idx)
            major = (ms >> 16) & 0xFFFF
            minor = ms & 0xFFFF
            build = (ls >> 16) & 0xFFFF
            rev = ls & 0xFFFF
            ver = f"{major}.{minor}.{build}.{rev}"
            info["version"] = ver
            info["edition"] = detect_edition(spec, ver)
            return info
        except struct.error:
            pass
    return info


def is_pe_large_address_aware(game_exe: Path) -> bool | None:
    """Return True if a Windows PE executable has IMAGE_FILE_LARGE_ADDRESS_AWARE (0x0020) set.

    Used to detect whether 32-bit Bethesda games (Fallout: New Vegas, Fallout 3) have the 4GB Patch applied.
    Returns None if the file cannot be read or does not contain a standard PE COFF header.
    """
    if not game_exe.is_file():
        return None
    try:
        with game_exe.open("rb") as fh:
            dos = fh.read(64)
            if len(dos) < 64 or dos[:2] != b"MZ":
                return None
            pe_offset = struct.unpack_from("<I", dos, 60)[0]
            if pe_offset <= 0 or pe_offset > 16 * 1024 * 1024:
                return None
            fh.seek(pe_offset)
            pe_hdr = fh.read(24)
            if len(pe_hdr) < 24 or pe_hdr[:4] != b"PE\x00\x00":
                return None
            characteristics = struct.unpack_from("<H", pe_hdr, 22)[0]
            return bool(characteristics & 0x0020)
    except (OSError, struct.error):
        return None


def discover_game_installs(
    game_id: str = DEFAULT_GAME_ID,
    libraries: Iterable[Path] | None = None,
) -> list[DiscoveredInstall]:
    """Scan Steam libraries and common Linux game directories for the specified Bethesda game."""
    spec = get_game(game_id)
    libs = list(libraries) if libraries is not None else discover_steam_libraries()
    candidates: list[tuple[Path, str]] = []
    for lib in libs:
        for folder in spec.steam_folder_names:
            candidates.append((lib / "steamapps" / "common" / folder, "Steam"))

    home = Path.home()
    for rel_dir, src in spec.extra_install_dirs:
        candidates.append((home / rel_dir, src))

    seen: set[Path] = set()
    found: list[DiscoveredInstall] = []
    for path, src in candidates:
        if not is_valid_game_dir(path, spec.id):
            continue
        try:
            rp = path.resolve()
        except OSError:
            rp = path
        if rp in seen:
            continue
        seen.add(rp)
        pfx = discover_proton_prefix(rp, libs, game_id=spec.id)
        exe = find_case_insensitive(rp, spec.exe_name)
        ver_info = detect_game_version(exe, game_id=spec.id) if exe else {"version": "unknown"}
        found.append(
            DiscoveredInstall(
                install_path=str(rp),
                proton_prefix=str(pfx) if pfx else "",
                source=src,
                version=ver_info.get("version", "unknown"),
                game_id=spec.id,
            )
        )
    return found


def discover_all_games() -> dict[str, list[DiscoveredInstall]]:
    """Scan for installed copies of every supported Bethesda game."""
    libs = discover_steam_libraries()
    return {spec.id: discover_game_installs(spec.id, libraries=libs) for spec in list_games()}


def discover_fallout4_installs() -> list[DiscoveredInstall]:
    """Scan Steam libraries and common Linux game directories for Fallout 4."""
    return discover_game_installs(DEFAULT_GAME_ID)


@dataclass
class GamePaths:
    install_dir: Path
    game_exe: Path
    data_dir: Path
    f4se_exe: Path | None
    proton_prefix: Path | None
    user_dir: Path | None
    documents_dir: Path | None
    appdata_dir: Path | None
    custom_ini: Path | None
    prefs_ini: Path | None
    base_ini: Path | None
    plugins_txt: Path | None
    loadorder_txt: Path | None
    game_id: str = DEFAULT_GAME_ID

    @property
    def se_exe(self) -> Path | None:
        return self.f4se_exe


# Backward-compatible alias
Fallout4Paths = GamePaths


def resolve_game_paths(
    install_path: str,
    proton_prefix: str = "",
    game_id: str = DEFAULT_GAME_ID,
) -> GamePaths | None:
    if not install_path:
        return None
    spec = get_game(game_id)
    root = Path(install_path).expanduser()
    game_exe = find_case_insensitive(root, spec.exe_name) or (root / spec.exe_name)
    data_dir = find_case_insensitive(root, spec.data_dir_name) or (root / spec.data_dir_name)
    se = find_case_insensitive(root, spec.se_loader_exe) if spec.se_loader_exe else None

    pfx: Path | None = None
    if proton_prefix:
        pfx = normalize_prefix_path(Path(proton_prefix).expanduser())
    else:
        pfx = discover_proton_prefix(root, game_id=spec.id)

    user_dir = detect_prefix_user_dir(pfx) if pfx else None
    documents_dir = (
        resolve_ci_subpath(user_dir, "Documents", "My Games", spec.documents_subdir) if user_dir else None
    )
    appdata_dir = (
        resolve_ci_subpath(user_dir, "AppData", "Local", spec.appdata_subdir) if user_dir else None
    )
    if user_dir is not None and spec.id == "skyrimse":
        _sse_alt_subdirs = ("Skyrim Special Edition GOG", "Skyrim Special Edition EPIC")
        if documents_dir is not None and not documents_dir.is_dir():
            for alt in _sse_alt_subdirs:
                cand = resolve_ci_subpath(user_dir, "Documents", "My Games", alt)
                if cand.is_dir():
                    documents_dir = cand
                    break
        if appdata_dir is not None and not appdata_dir.is_dir():
            for alt in _sse_alt_subdirs:
                cand = resolve_ci_subpath(user_dir, "AppData", "Local", alt)
                if cand.is_dir():
                    appdata_dir = cand
                    break

    custom_ini_name = spec.custom_ini_name or spec.base_ini_name
    prefs_ini_name = spec.prefs_ini_name
    base_ini_name = spec.base_ini_name
    ptxt_name = spec.plugins_txt_name or "plugins.txt"

    return GamePaths(
        install_dir=root,
        game_exe=game_exe,
        data_dir=data_dir,
        f4se_exe=se if (se and se.is_file()) else None,
        proton_prefix=pfx,
        user_dir=user_dir,
        documents_dir=documents_dir,
        appdata_dir=appdata_dir,
        custom_ini=(
            (find_case_insensitive(documents_dir, custom_ini_name) or documents_dir / custom_ini_name)
            if (documents_dir and custom_ini_name)
            else None
        ),
        prefs_ini=(
            (find_case_insensitive(documents_dir, prefs_ini_name) or documents_dir / prefs_ini_name)
            if (documents_dir and prefs_ini_name)
            else None
        ),
        base_ini=(
            (find_case_insensitive(documents_dir, base_ini_name) or documents_dir / base_ini_name)
            if (documents_dir and base_ini_name)
            else None
        ),
        plugins_txt=(
            (find_case_insensitive(appdata_dir, ptxt_name) or appdata_dir / ptxt_name)
            if appdata_dir
            else None
        ),
        loadorder_txt=(
            (find_case_insensitive(appdata_dir, "loadorder.txt") or appdata_dir / "loadorder.txt")
            if appdata_dir
            else None
        ),
        game_id=spec.id,
    )


def resolve_fallout4_paths(install_path: str, proton_prefix: str = "") -> GamePaths | None:
    return resolve_game_paths(install_path, proton_prefix, game_id=DEFAULT_GAME_ID)


OFFICIAL_DLC_ESMS: tuple[str, ...] = tuple(d.esm for d in GAMES["fallout4"].official_dlcs)
NEXT_GEN_CC_PLUGINS: tuple[str, ...] = GAMES["fallout4"].bundled_cc_plugins


def detect_game_content(data_dir: Path, game_id: str = DEFAULT_GAME_ID) -> dict[str, object]:
    """Inspect Data/ for official DLCs and Creation Club / bundled plugins for the active game."""
    spec = get_game(game_id)
    dlcs: list[str] = []
    next_gen_cc: list[str] = []
    total_cc_count = 0

    if data_dir.is_dir():
        try:
            entries_lower = {
                entry.name.lower(): entry.name
                for entry in data_dir.iterdir()
                if entry.is_file() or entry.is_symlink()
            }
        except OSError:
            entries_lower = {}

        for dlc_spec in spec.official_dlcs:
            if dlc_spec.esm.lower() in entries_lower:
                dlcs.append(entries_lower[dlc_spec.esm.lower()])

        for cc in spec.bundled_cc_plugins:
            if cc.lower() in entries_lower:
                next_gen_cc.append(entries_lower[cc.lower()])

        if spec.creation_club_prefixes:
            total_cc_count = sum(
                1
                for low in entries_lower
                if any(low.startswith(pref) for pref in spec.creation_club_prefixes)
                and low.endswith((".esl", ".esm", ".esp"))
            )

    ng_low = {c.lower() for c in next_gen_cc}
    if spec.id == "fallout4":
        has_next_gen_cc = len(next_gen_cc) >= 5 or "ccotmfo4001-remnants.esl" in ng_low
    elif spec.bundled_cc_plugins:
        has_next_gen_cc = len(next_gen_cc) >= max(1, len(spec.bundled_cc_plugins) // 2)
    else:
        has_next_gen_cc = False

    dlc_total = len(spec.official_dlcs)
    return {
        "dlcs": dlcs,
        "dlc_count": len(dlcs),
        "dlc_total": dlc_total,
        "has_all_dlcs": (len(dlcs) == dlc_total) if dlc_total > 0 else True,
        "next_gen_cc": next_gen_cc,
        "next_gen_cc_count": len(next_gen_cc),
        "next_gen_cc_total": len(spec.bundled_cc_plugins),
        "has_next_gen_cc": has_next_gen_cc,
        "bundled_cc_label": spec.bundled_cc_label,
        "total_cc_count": total_cc_count,
    }
