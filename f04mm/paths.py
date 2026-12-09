"""Linux XDG paths, Steam/Proton auto-discovery, and Fallout 4 path resolution."""

from __future__ import annotations

import os
import re
import struct
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

from . import STEAM_APP_ID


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
        home / ".var" / "app" / "com.valvesoftware.Steam" / ".local" / "share" / "Steam",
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
    return libraries


def is_valid_fallout4_dir(path: Path) -> bool:
    if not path.is_dir():
        return False
    exe = find_case_insensitive(path, "Fallout4.exe")
    data = find_case_insensitive(path, "Data")
    return exe is not None and exe.is_file() and data is not None and data.is_dir()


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


def discover_proton_prefix(game_dir: Path | None = None, libraries: Iterable[Path] = ()) -> Path | None:
    """Find the Proton compatdata/377160/pfx prefix matching Fallout 4."""
    candidates: list[Path] = []
    if game_dir is not None:
        # Usually <Library>/steamapps/common/Fallout 4 -> <Library>/steamapps/compatdata/377160/pfx
        for parent in game_dir.parents:
            if parent.name.lower() == "steamapps":
                candidates.append(parent / "compatdata" / STEAM_APP_ID / "pfx")
                candidates.append(parent / "compatdata" / STEAM_APP_ID)
                break

    libs = list(libraries) if libraries else discover_steam_libraries()
    for lib in libs:
        candidates.append(lib / "steamapps" / "compatdata" / STEAM_APP_ID / "pfx")
        candidates.append(lib / "steamapps" / "compatdata" / STEAM_APP_ID)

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


def detect_game_version(game_exe: Path) -> dict[str, str]:
    """Read PE FileVersion from Fallout4.exe (pure Python, no external tools)."""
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
            if (major, minor) >= (1, 11):
                info["edition"] = f"Next-Gen / Anniversary ({major}.{minor}.{build})"
            elif (major, minor) == (1, 10):
                if build >= 980:
                    info["edition"] = "Next-Gen Update (1.10.980+)"
                elif build == 163:
                    info["edition"] = "Pre-Next-Gen (1.10.163)"
                else:
                    info["edition"] = f"Fallout 4 ({ver})"
            else:
                info["edition"] = f"Fallout 4 ({ver})"
            return info
        except struct.error:
            pass
    return info


def discover_fallout4_installs() -> list[DiscoveredInstall]:
    """Scan Steam libraries and common Linux game directories for Fallout 4."""
    libraries = discover_steam_libraries()
    candidates: list[tuple[Path, str]] = []
    for lib in libraries:
        candidates.append((lib / "steamapps" / "common" / "Fallout 4", "Steam"))

    home = Path.home()
    for extra, src in (
        (home / "Games" / "Fallout 4", "Games Folder"),
        (home / "Games" / "Heroic" / "Fallout 4", "Heroic"),
        (home / "Games" / "gog" / "fallout-4", "GOG / Lutris"),
    ):
        candidates.append((extra, src))

    seen: set[Path] = set()
    found: list[DiscoveredInstall] = []
    for path, src in candidates:
        if not is_valid_fallout4_dir(path):
            continue
        try:
            rp = path.resolve()
        except OSError:
            rp = path
        if rp in seen:
            continue
        seen.add(rp)
        pfx = discover_proton_prefix(rp, libraries)
        exe = find_case_insensitive(rp, "Fallout4.exe")
        ver_info = detect_game_version(exe) if exe else {"version": "unknown"}
        found.append(
            DiscoveredInstall(
                install_path=str(rp),
                proton_prefix=str(pfx) if pfx else "",
                source=src,
                version=ver_info.get("version", "unknown"),
            )
        )
    return found


@dataclass
class Fallout4Paths:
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


def resolve_fallout4_paths(install_path: str, proton_prefix: str = "") -> Fallout4Paths | None:
    if not install_path:
        return None
    root = Path(install_path).expanduser()
    game_exe = find_case_insensitive(root, "Fallout4.exe") or (root / "Fallout4.exe")
    data_dir = find_case_insensitive(root, "Data") or (root / "Data")
    f4se = find_case_insensitive(root, "f4se_loader.exe")

    pfx: Path | None = None
    if proton_prefix:
        pfx = normalize_prefix_path(Path(proton_prefix).expanduser())
    else:
        pfx = discover_proton_prefix(root)

    user_dir = detect_prefix_user_dir(pfx) if pfx else None
    documents_dir = (
        resolve_ci_subpath(user_dir, "Documents", "My Games", "Fallout4") if user_dir else None
    )
    appdata_dir = (
        resolve_ci_subpath(user_dir, "AppData", "Local", "Fallout4") if user_dir else None
    )

    return Fallout4Paths(
        install_dir=root,
        game_exe=game_exe,
        data_dir=data_dir,
        f4se_exe=f4se if (f4se and f4se.is_file()) else None,
        proton_prefix=pfx,
        user_dir=user_dir,
        documents_dir=documents_dir,
        appdata_dir=appdata_dir,
        custom_ini=(find_case_insensitive(documents_dir, "Fallout4Custom.ini") or documents_dir / "Fallout4Custom.ini")
        if documents_dir
        else None,
        prefs_ini=(find_case_insensitive(documents_dir, "Fallout4Prefs.ini") or documents_dir / "Fallout4Prefs.ini")
        if documents_dir
        else None,
        base_ini=(find_case_insensitive(documents_dir, "Fallout4.ini") or documents_dir / "Fallout4.ini")
        if documents_dir
        else None,
        plugins_txt=(find_case_insensitive(appdata_dir, "plugins.txt") or appdata_dir / "plugins.txt")
        if appdata_dir
        else None,
        loadorder_txt=(find_case_insensitive(appdata_dir, "loadorder.txt") or appdata_dir / "loadorder.txt")
        if appdata_dir
        else None,
    )
OFFICIAL_DLC_ESMS: tuple[str, ...] = (
    "DLCRobot.esm",
    "DLCworkshop01.esm",
    "DLCCoast.esm",
    "DLCworkshop02.esm",
    "DLCworkshop03.esm",
    "DLCNukaWorld.esm",
)

NEXT_GEN_CC_PLUGINS: tuple[str, ...] = (
    "ccBGSFO4044-HellfirePowerArmor.esl",
    "ccBGSFO4046-TesCan.esl",
    "ccBGSFO4096-AS_Enclave.esl",
    "ccBGSFO4110-WS_Enclave.esl",
    "ccBGSFO4115-X02.esl",
    "ccBGSFO4116-HeavyFlamer.esl",
    "ccFSVFO4007-Halloween.esl",
    "ccOTMFO4001-Remnants.esl",
    "ccSBJFO4003-Grenade.esl",
)


def detect_game_content(data_dir: Path) -> dict[str, object]:
    """Inspect Data/ for official DLCs and the Next-Gen Creation Club bundle."""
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

        for dlc in OFFICIAL_DLC_ESMS:
            if dlc.lower() in entries_lower:
                dlcs.append(entries_lower[dlc.lower()])

        for cc in NEXT_GEN_CC_PLUGINS:
            if cc.lower() in entries_lower:
                next_gen_cc.append(entries_lower[cc.lower()])

        total_cc_count = sum(
            1
            for low in entries_lower
            if low.startswith("cc") and low.endswith((".esl", ".esm", ".esp"))
        )

    ng_low = {c.lower() for c in next_gen_cc}
    has_next_gen_cc = len(next_gen_cc) >= 5 or "ccotmfo4001-remnants.esl" in ng_low

    return {
        "dlcs": dlcs,
        "dlc_count": len(dlcs),
        "dlc_total": len(OFFICIAL_DLC_ESMS),
        "has_all_dlcs": len(dlcs) == len(OFFICIAL_DLC_ESMS),
        "next_gen_cc": next_gen_cc,
        "next_gen_cc_count": len(next_gen_cc),
        "next_gen_cc_total": len(NEXT_GEN_CC_PLUGINS),
        "has_next_gen_cc": has_next_gen_cc,
        "total_cc_count": total_cc_count,
    }
