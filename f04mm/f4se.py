"""Fallout 4 Script Extender (F4SE) detector, downloader, installer, and Linux Steam launcher helper."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from . import APP_NAME, APP_VERSION, GAME_DOMAIN, STEAM_APP_ID
from .archive import ArchiveError, extract_archive
from .config import AppConfig, utc_now
from .nexus import NexusAPIError, NexusClient, manual_nexus_download_url, open_download_url
from .paths import (
    detect_game_version,
    find_case_insensitive,
    get_app_paths,
    is_valid_fallout4_dir,
    resolve_ci_subpath,
    resolve_fallout4_paths,
)

SILVERLOCK_BASE_URL = "https://f4se.silverlock.org/"
SILVERLOCK_ARCHIVE_URL = "https://f4se.silverlock.org/archive/"
F4SE_NEXUS_MOD_ID = 42147
F4SE_NEXUS_FILES_URL = f"https://www.nexusmods.com/{GAME_DOMAIN}/mods/{F4SE_NEXUS_MOD_ID}?tab=files"
LAUNCHER_BACKUP_SUFFIX = ".vaultlink.bak"
STEAM_LAUNCH_OPTION = 'eval $( echo "%command%" | sed "s/Fallout4Launcher.exe/f4se_loader.exe/" )'

# Known mapping of F4SE build versions -> Fallout 4 runtime versions (used for labeling & matching)
KNOWN_F4SE_RUNTIMES: dict[str, str] = {
    "0.7.9": "1.11.240",
    "0.7.8": "1.11.191",
    "0.7.7": "1.11.169",
    "0.7.6": "1.11.159",
    "0.7.5": "1.11.137",
    "0.7.2": "1.10.984",
    "0.7.1": "1.10.980",
    "0.6.23": "1.10.163",
}

_F4SE_DLL_RE = re.compile(r"^f4se_(\d+)_(\d+)_(\d+)\.dll$", re.IGNORECASE)
_F4SE_ARCHIVE_VER_RE = re.compile(r"f4se_(\d+)_(\d+)_(\d+)", re.IGNORECASE)
_RUNTIME_TEXT_RE = re.compile(r"(?:runtime|fallout\s*4(?:\s*runtime)?|game\s*version)\s*v?(\d+\.\d+\.\d+)", re.IGNORECASE)
_BARE_FO4_VER_RE = re.compile(r"\b(1\.(?:10|11|12)\.\d{2,4})\b")


class F4SEError(Exception):
    """Raised when F4SE detection, download, installation, or Steam shim setup fails."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int = 400,
        is_premium_required: bool = False,
        manual_url: str = "",
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.is_premium_required = is_premium_required
        self.manual_url = manual_url


def _manifest_path() -> Path:
    return get_app_paths()["backups_dir"] / "f4se_manifest.json"


def _load_manifest() -> dict[str, Any] | None:
    mp = _manifest_path()
    if not mp.is_file():
        return None
    try:
        return json.loads(mp.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def _save_manifest(data: dict[str, Any]) -> None:
    mp = _manifest_path()
    mp.parent.mkdir(parents=True, exist_ok=True)
    mp.write_text(json.dumps(data, indent=2), encoding="utf-8")


def _normalize_runtime_prefix(version: str) -> str:
    """Normalize '1.10.984.0' -> '1.10.984' for F4SE compatibility comparisons."""
    parts = [p for p in re.findall(r"\d+", version or "")]
    if len(parts) >= 3:
        return ".".join(parts[:3])
    return version.strip()


def _parse_f4se_version_from_name(name: str) -> str:
    m = _F4SE_ARCHIVE_VER_RE.search(name or "")
    if not m:
        return ""
    return f"{int(m.group(1))}.{int(m.group(2))}.{int(m.group(3))}"


def _extract_runtime_from_text(*texts: str, f4se_version: str = "") -> str:
    combined = " ".join(t for t in texts if t)
    m = _RUNTIME_TEXT_RE.search(combined)
    if m:
        return m.group(1)
    m2 = _BARE_FO4_VER_RE.search(combined)
    if m2:
        return m2.group(1)
    if f4se_version and f4se_version in KNOWN_F4SE_RUNTIMES:
        return KNOWN_F4SE_RUNTIMES[f4se_version]
    return ""


def _find_f4se_dlls(directory: Path) -> list[dict[str, str]]:
    found: list[dict[str, str]] = []
    if not directory.is_dir():
        return found
    try:
        for entry in sorted(directory.iterdir(), key=lambda p: p.name.lower()):
            if not entry.is_file():
                continue
            m = _F4SE_DLL_RE.match(entry.name)
            if m:
                runtime = f"{int(m.group(1))}.{int(m.group(2))}.{int(m.group(3))}"
                found.append({"filename": entry.name, "path": str(entry), "runtime_version": runtime})
    except OSError:
        pass
    return found


def find_f4se_root_in_dir(extract_dir: Path) -> Path | None:
    """Locate the directory containing `f4se_loader.exe` inside an extracted archive (up to depth 3)."""
    if not extract_dir.is_dir():
        return None

    queue: list[tuple[Path, int]] = [(extract_dir, 0)]
    while queue:
        cur, depth = queue.pop(0)
        loader = find_case_insensitive(cur, "f4se_loader.exe")
        if loader is not None and loader.is_file():
            return cur
        if depth >= 3:
            continue
        try:
            for child in sorted(cur.iterdir(), key=lambda p: p.name.lower()):
                if child.is_dir() and child.name.lower() not in ("__macosx", "src", "source"):
                    queue.append((child, depth + 1))
        except OSError:
            continue
    return None


def is_f4se_directory(extract_dir: Path) -> bool:
    """Return True if an extracted directory contains an F4SE release."""
    root = find_f4se_root_in_dir(extract_dir)
    if root is None:
        return False
    return bool(_find_f4se_dlls(root)) or find_case_insensitive(root, "f4se_steam_loader.dll") is not None


def _detect_loader_version(loader_exe: Path) -> str:
    info = detect_game_version(loader_exe)
    ver = info.get("version", "unknown")
    if ver and ver != "unknown":
        parts = ver.split(".")
        if len(parts) >= 3:
            return f"{int(parts[0])}.{int(parts[1])}.{int(parts[2])}"
        return ver
    return ""


def get_f4se_status(config: AppConfig) -> dict[str, Any]:
    """Inspect Fallout 4 directory for F4SE installation, runtime match, and Steam shim status."""
    paths = resolve_fallout4_paths(config.install_path, config.proton_prefix)
    if paths is None or not is_valid_fallout4_dir(paths.install_dir):
        return {
            "game_configured": False,
            "installed": False,
            "f4se_version": "",
            "game_version": "unknown",
            "game_runtime": "",
            "game_edition": "Unknown",
            "dlls": [],
            "runtime_match": False,
            "runtime_mismatch": False,
            "scripts_installed": False,
            "plugins_dir_exists": False,
            "steam_shim_active": False,
            "steam_launcher_exists": False,
            "steam_launch_option": STEAM_LAUNCH_OPTION,
            "nexus_mod_id": F4SE_NEXUS_MOD_ID,
            "nexus_url": F4SE_NEXUS_FILES_URL,
            "silverlock_url": SILVERLOCK_BASE_URL,
            "managed_by_vaultlink": False,
            "installed_at": "",
        }

    game_ver_info = detect_game_version(paths.game_exe)
    game_version = game_ver_info.get("version", "unknown")
    game_runtime = _normalize_runtime_prefix(game_version) if game_version != "unknown" else ""

    loader_exe = find_case_insensitive(paths.install_dir, "f4se_loader.exe")
    dlls = _find_f4se_dlls(paths.install_dir)
    installed = bool(loader_exe and loader_exe.is_file() and dlls)

    manifest = _load_manifest()
    managed = bool(
        manifest
        and Path(manifest.get("install_dir", "")).resolve() == paths.install_dir.resolve()
        if manifest and manifest.get("install_dir")
        else False
    )

    f4se_version = ""
    if managed and manifest and manifest.get("f4se_version"):
        f4se_version = str(manifest["f4se_version"])
    elif loader_exe and loader_exe.is_file():
        f4se_version = _detect_loader_version(loader_exe)

    dll_runtimes = [d["runtime_version"] for d in dlls]
    runtime_match = bool(game_runtime and game_runtime in dll_runtimes)
    runtime_mismatch = bool(installed and game_runtime and not runtime_match)

    scripts_dir = resolve_ci_subpath(paths.data_dir, "Scripts")
    scripts_installed = False
    if scripts_dir.is_dir():
        try:
            scripts_installed = any(
                f.name.lower() == "f4se.pex" or f.name.lower().startswith("f4se")
                for f in scripts_dir.iterdir()
                if f.is_file()
            )
        except OSError:
            pass

    plugins_dir = resolve_ci_subpath(paths.data_dir, "F4SE", "Plugins")
    launcher_exe = find_case_insensitive(paths.install_dir, "Fallout4Launcher.exe")
    launcher_bak = find_case_insensitive(paths.install_dir, f"Fallout4Launcher.exe{LAUNCHER_BACKUP_SUFFIX}")

    return {
        "game_configured": True,
        "installed": installed,
        "loader_path": str(loader_exe) if loader_exe else "",
        "f4se_version": f4se_version,
        "game_version": game_version,
        "game_runtime": game_runtime,
        "game_edition": game_ver_info.get("edition", "Unknown"),
        "dlls": dlls,
        "runtime_match": runtime_match,
        "runtime_mismatch": runtime_mismatch,
        "scripts_installed": scripts_installed,
        "plugins_dir_exists": plugins_dir.is_dir(),
        "steam_shim_active": bool(launcher_bak and launcher_bak.is_file()),
        "steam_launcher_exists": bool(launcher_exe and launcher_exe.is_file()),
        "steam_launch_option": STEAM_LAUNCH_OPTION,
        "nexus_mod_id": F4SE_NEXUS_MOD_ID,
        "nexus_url": F4SE_NEXUS_FILES_URL,
        "silverlock_url": SILVERLOCK_BASE_URL,
        "managed_by_vaultlink": managed,
        "installed_at": str(manifest.get("installed_at", "")) if managed and manifest else "",
    }


def parse_silverlock_html(html: str, base_url: str = SILVERLOCK_BASE_URL) -> list[dict[str, Any]]:
    """Extract official F4SE archive links and runtime versions from f4se.silverlock.org HTML."""
    releases: list[dict[str, Any]] = []
    seen_urls: set[str] = set()

    link_re = re.compile(
        r'href=["\']([^"\']*f4se_\d+_\d+_\d+\.(?:7z|zip))["\']',
        re.IGNORECASE,
    )

    for match in link_re.finditer(html):
        raw_href = match.group(1)
        full_url = urllib.parse.urljoin(base_url, raw_href)
        if full_url in seen_urls:
            continue
        seen_urls.add(full_url)

        archive_name = Path(urllib.parse.urlparse(full_url).path).name
        f4se_ver = _parse_f4se_version_from_name(archive_name)

        # Prefer the closest runtime version preceding the link, then fall back to following text
        start = max(0, match.start() - 250)
        end = min(len(html), match.end() + 150)
        before_txt = re.sub(r"<[^>]+>", " ", html[start : match.start()])
        after_txt = re.sub(r"<[^>]+>", " ", html[match.end() : end])
        before_matches = list(_RUNTIME_TEXT_RE.finditer(before_txt))
        if before_matches:
            runtime_ver = before_matches[-1].group(1)
        else:
            after_match = _RUNTIME_TEXT_RE.search(after_txt)
            runtime_ver = after_match.group(1) if after_match else KNOWN_F4SE_RUNTIMES.get(f4se_ver, "")

        label = (
            f"F4SE {f4se_ver} — Fallout 4 v{runtime_ver} (Silverlock direct)"
            if runtime_ver
            else f"F4SE {f4se_ver} ({archive_name} · Silverlock)"
        )
        releases.append(
            {
                "f4se_version": f4se_ver,
                "runtime_version": runtime_ver,
                "label": label,
                "url": full_url,
                "archive_name": archive_name,
                "source": "silverlock.org",
                "download_type": "direct",
                "nexus_file_id": None,
                "manual_url": full_url,
            }
        )

    return releases


def _fetch_silverlock_page(url: str, timeout: float) -> list[dict[str, Any]]:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": f"{APP_NAME}/{APP_VERSION} (Linux)",
            "Accept": "text/html,application/xhtml+xml",
        },
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        html = resp.read().decode("utf-8", errors="replace")
        return parse_silverlock_html(html, url)


def _fetch_nexus_f4se_releases(api_key: str, timeout: float = 15.0) -> list[dict[str, Any]]:
    """Query official F4SE files directly from Nexus Mods #42147."""
    client = NexusClient(api_key=api_key, timeout=timeout)
    payload = client.get_mod_files(F4SE_NEXUS_MOD_ID, GAME_DOMAIN)
    files = payload.get("files") or []
    releases: list[dict[str, Any]] = []

    for f in files:
        cat = str(f.get("category_name") or "").upper()
        if cat == "DELETED" or f.get("is_primary") is False and cat == "ARCHIVED":
            continue
        file_id = f.get("file_id")
        if not file_id:
            continue
        file_name = str(f.get("file_name") or "")
        name = str(f.get("name") or file_name)
        desc = str(f.get("description") or "")
        ver = str(f.get("version") or "") or _parse_f4se_version_from_name(file_name)
        runtime_ver = _extract_runtime_from_text(name, desc, file_name, f4se_version=ver)

        label_core = name if name else f"F4SE {ver}"
        if runtime_ver and runtime_ver not in label_core:
            label = f"{label_core} — FO4 v{runtime_ver} (Nexus #{F4SE_NEXUS_MOD_ID})"
        else:
            label = f"{label_core} (Nexus #{F4SE_NEXUS_MOD_ID})"

        releases.append(
            {
                "f4se_version": ver,
                "runtime_version": runtime_ver,
                "label": label,
                "url": "",
                "archive_name": file_name or f"f4se_{file_id}.7z",
                "source": "Nexus Mods #42147",
                "download_type": "nexus",
                "nexus_file_id": int(file_id),
                "category": cat,
                "manual_url": manual_nexus_download_url(GAME_DOMAIN, F4SE_NEXUS_MOD_ID, int(file_id)),
            }
        )
    return releases


def fetch_official_releases(
    game_runtime: str = "",
    *,
    nexus_api_key: str = "",
    timeout: float = 12.0,
) -> dict[str, Any]:
    """Fetch real official F4SE releases from Nexus Mods #42147 and f4se.silverlock.org."""
    norm_runtime = _normalize_runtime_prefix(game_runtime) if game_runtime else ""
    releases: list[dict[str, Any]] = []
    sources: list[str] = []
    errors: list[str] = []
    live_fetched = False

    # 1. Try live f4se.silverlock.org (direct downloads — works without Nexus Premium!)
    silverlock_found: list[dict[str, Any]] = []
    try:
        silverlock_found = _fetch_silverlock_page(SILVERLOCK_BASE_URL, timeout=timeout)
        live_fetched = True
        if silverlock_found:
            sources.append("f4se.silverlock.org")
    except Exception as exc:
        errors.append(f"silverlock.org: {exc}")

    # Also check /archive/ if we need an older runtime not listed on the front page
    if norm_runtime and not any(r.get("runtime_version") == norm_runtime for r in silverlock_found):
        try:
            archive_found = _fetch_silverlock_page(SILVERLOCK_ARCHIVE_URL, timeout=timeout)
            live_fetched = True
            seen_u = {r["url"] for r in silverlock_found}
            for item in archive_found:
                if item["url"] not in seen_u:
                    silverlock_found.append(item)
                    seen_u.add(item["url"])
        except Exception:
            pass

    releases.extend(silverlock_found)

    # 2. Query official Nexus Mods #42147 files when logged in (hosts all modern 0.7.x + legacy builds)
    if nexus_api_key:
        try:
            nexus_found = _fetch_nexus_f4se_releases(nexus_api_key, timeout=timeout)
            if nexus_found:
                live_fetched = True
                sources.append("Nexus Mods #42147")
                releases.extend(nexus_found)
        except Exception as exc:
            errors.append(f"Nexus #42147: {exc}")

    # Mark recommended releases matching detected Fallout4.exe runtime
    for entry in releases:
        entry["recommended"] = bool(
            norm_runtime and entry.get("runtime_version") == norm_runtime
        )

    # Sort: recommended first, prefer direct silverlock download when tied, then newest F4SE version
    def _sort_key(r: dict[str, Any]) -> tuple[int, int, tuple[int, ...]]:
        nums = tuple(int(x) for x in re.findall(r"\d+", r.get("f4se_version", "")))
        direct_bonus = 1 if r.get("download_type") == "direct" else 0
        return (1 if r.get("recommended") else 0, direct_bonus, nums)

    releases.sort(key=_sort_key, reverse=True)

    # If no direct/nexus release is available, provide a clean Nexus Mods link instead of a dead 404 URL
    if not releases:
        releases.append(
            {
                "f4se_version": "",
                "runtime_version": norm_runtime,
                "label": (
                    f"Download F4SE for FO4 v{norm_runtime} from Nexus Mods #{F4SE_NEXUS_MOD_ID}"
                    if norm_runtime
                    else f"Download Official F4SE from Nexus Mods #{F4SE_NEXUS_MOD_ID}"
                ),
                "url": "",
                "archive_name": "",
                "source": "Nexus Mods #42147",
                "download_type": "external",
                "nexus_file_id": None,
                "manual_url": F4SE_NEXUS_FILES_URL,
                "recommended": True,
            }
        )

    recommended = next((r for r in releases if r.get("recommended")), releases[0] if releases else None)

    return {
        "releases": releases,
        "recommended": recommended,
        "live_fetched": live_fetched,
        "sources": sources,
        "fetch_error": "; ".join(errors) if (errors and not live_fetched) else "",
        "game_runtime": norm_runtime,
        "nexus_connected": bool(nexus_api_key),
    }


def _stream_download(url: str, dest_dir: Path, filename_hint: str = "f4se_official.7z", timeout: float = 90.0) -> Path:
    dest_dir.mkdir(parents=True, exist_ok=True)
    parsed = urllib.parse.urlparse(url)
    archive_name = Path(parsed.path).name or filename_hint
    archive_name = re.sub(r"[^A-Za-z0-9._-]", "_", archive_name)
    if not archive_name or archive_name.startswith("."):
        archive_name = filename_hint
    dest_path = dest_dir / archive_name
    part_path = dest_dir / f"{archive_name}.part"

    try:
        with open_download_url(
            url,
            headers={"User-Agent": f"{APP_NAME}/{APP_VERSION} (Linux)"},
            timeout=timeout,
        ) as resp, part_path.open("wb") as fh:
            shutil.copyfileobj(resp, fh, length=65536)
        part_path.replace(dest_path)
    except urllib.error.HTTPError as exc:
        part_path.unlink(missing_ok=True)
        if exc.code == 404:
            raise F4SEError(
                f"F4SE archive was not found at {url} (HTTP 404). "
                "Modern F4SE builds are hosted on Nexus Mods (#42147) — sign in to Nexus or click "
                "'Lookup F4SE on Nexus (#42147)' to download the matching build.",
                status_code=404,
                manual_url=F4SE_NEXUS_FILES_URL,
            ) from exc
        raise F4SEError(f"Failed to download F4SE from {url}: HTTP {exc.code}") from exc
    except Exception as exc:
        part_path.unlink(missing_ok=True)
        raise F4SEError(f"Failed to download F4SE from {url}: {exc}") from exc

    return dest_path


def download_official_f4se(url: str, dest_dir: Path, timeout: float = 60.0) -> Path:
    """Download an official F4SE archive from silverlock.org into `dest_dir`."""
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("https", "http") or not (parsed.hostname or "").lower().endswith("silverlock.org"):
        raise F4SEError("Direct F4SE downloads are restricted to f4se.silverlock.org URLs.")
    return _stream_download(url, dest_dir, timeout=timeout)


def _copy_ci_tree(src_dir: Path, dst_dir: Path, installed_files: list[str], install_root: Path) -> None:
    """Copy a directory tree into `dst_dir` respecting existing Linux directory casing."""
    dst_dir.mkdir(parents=True, exist_ok=True)
    for item in sorted(src_dir.iterdir(), key=lambda p: p.name.lower()):
        if item.name.lower() in ("__macosx", ".ds_store", "thumbs.db"):
            continue
        existing = find_case_insensitive(dst_dir, item.name)
        target = existing if existing is not None else (dst_dir / item.name)
        if item.is_dir():
            _copy_ci_tree(item, target, installed_files, install_root)
        elif item.is_file():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(item, target)
            try:
                rel = target.relative_to(install_root).as_posix()
            except ValueError:
                rel = str(target)
            installed_files.append(rel)


def install_f4se_from_archive(
    archive_path: Path,
    config: AppConfig,
    *,
    allow_mismatch: bool = True,
    enable_steam_shim: bool = False,
) -> dict[str, Any]:
    """Extract an F4SE archive (.7z or .zip) and install it into the Fallout 4 root directory."""
    paths = resolve_fallout4_paths(config.install_path, config.proton_prefix)
    if paths is None or not is_valid_fallout4_dir(paths.install_dir):
        raise F4SEError("Fallout 4 install location is not configured or invalid.")

    if not archive_path.is_file():
        raise F4SEError(f"F4SE archive not found: {archive_path}")

    game_ver_info = detect_game_version(paths.game_exe)
    game_version = game_ver_info.get("version", "unknown")
    game_runtime = _normalize_runtime_prefix(game_version) if game_version != "unknown" else ""

    with tempfile.TemporaryDirectory(prefix="vaultlink_f4se_") as tmp:
        extract_dir = Path(tmp) / "extracted"
        try:
            extract_archive(archive_path, extract_dir)
        except ArchiveError as exc:
            raise F4SEError(str(exc)) from exc

        f4se_root = find_f4se_root_in_dir(extract_dir)
        if f4se_root is None:
            raise F4SEError(
                "This archive does not look like an F4SE release (f4se_loader.exe was not found)."
            )

        dlls = _find_f4se_dlls(f4se_root)
        if not dlls:
            raise F4SEError(
                "This archive is missing the versioned F4SE runtime DLL (e.g. f4se_1_10_984.dll)."
            )

        dll_runtimes = [d["runtime_version"] for d in dlls]
        warnings: list[str] = []
        if game_runtime and game_runtime not in dll_runtimes:
            msg = (
                f"F4SE archive targets Fallout 4 {', '.join(dll_runtimes)}, "
                f"but your Fallout4.exe is v{game_version}."
            )
            if not allow_mismatch:
                raise F4SEError(msg, status_code=409)
            warnings.append(msg)

        # Remove older versioned f4se_*_*_*.dll files in install_dir so stale DLLs don't linger
        new_dll_names = {d["filename"].lower() for d in dlls}
        for old_dll in _find_f4se_dlls(paths.install_dir):
            if old_dll["filename"].lower() not in new_dll_names:
                try:
                    Path(old_dll["path"]).unlink()
                except OSError:
                    pass

        installed_files: list[str] = []

        # 1. Copy top-level F4SE binaries & docs into game root (NOT src/)
        for entry in sorted(f4se_root.iterdir(), key=lambda p: p.name.lower()):
            lname = entry.name.lower()
            if entry.is_file() and (
                lname == "f4se_loader.exe"
                or lname == "f4se_steam_loader.dll"
                or _F4SE_DLL_RE.match(entry.name)
                or lname in ("customcontrolmap.txt", "f4se_readme.txt", "f4se_whatsnew.txt")
            ):
                existing = find_case_insensitive(paths.install_dir, entry.name)
                target = existing if existing is not None else (paths.install_dir / entry.name)
                shutil.copy2(entry, target)
                installed_files.append(target.relative_to(paths.install_dir).as_posix())

        # 2. Copy Data/ (Scripts/*.pex, etc.) into game Data/ with Linux case-insensitive merging
        src_data = find_case_insensitive(f4se_root, "Data")
        if src_data is not None and src_data.is_dir():
            _copy_ci_tree(src_data, paths.data_dir, installed_files, paths.install_dir)

        # 3. Ensure Data/F4SE/Plugins exists so F4SE native plugins can drop right in
        plugins_dir = resolve_ci_subpath(paths.data_dir, "F4SE", "Plugins")
        plugins_dir.mkdir(parents=True, exist_ok=True)

        f4se_version = (
            _parse_f4se_version_from_name(archive_path.name)
            or _parse_f4se_version_from_name(f4se_root.name)
            or _detect_loader_version(paths.install_dir / "f4se_loader.exe")
        )

        # If Steam shim was ALREADY active, refresh the swapped Fallout4Launcher.exe with the new f4se_loader.exe
        shim_bak = find_case_insensitive(
            paths.install_dir, f"Fallout4Launcher.exe{LAUNCHER_BACKUP_SUFFIX}"
        )
        if shim_bak and shim_bak.is_file():
            launcher_exe = find_case_insensitive(paths.install_dir, "Fallout4Launcher.exe") or (
                paths.install_dir / "Fallout4Launcher.exe"
            )
            shutil.copy2(paths.install_dir / "f4se_loader.exe", launcher_exe)

        _save_manifest(
            {
                "install_dir": str(paths.install_dir.resolve()),
                "f4se_version": f4se_version,
                "runtime_versions": dll_runtimes,
                "archive_name": archive_path.name,
                "installed_files": sorted(set(installed_files)),
                "installed_at": utc_now(),
            }
        )

    shim_result = None
    if enable_steam_shim:
        shim_result = set_steam_launcher_shim(config, enabled=True)

    return {
        "installed": True,
        "f4se_version": f4se_version,
        "runtime_versions": dll_runtimes,
        "installed_file_count": len(set(installed_files)),
        "installed_files": sorted(set(installed_files)),
        "warnings": warnings,
        "shim": shim_result,
        "status": get_f4se_status(config),
    }


def install_official_f4se(
    config: AppConfig,
    *,
    url: str = "",
    nexus_file_id: int | None = None,
    allow_mismatch: bool = False,
    enable_steam_shim: bool = False,
) -> dict[str, Any]:
    """Download the matching (or requested) official F4SE build from Silverlock or Nexus #42147 and install it."""
    status = get_f4se_status(config)
    if not status.get("game_configured"):
        raise F4SEError("Configure your Fallout 4 install path first before installing F4SE.")

    target_url = url.strip()
    target_nexus_file_id = int(nexus_file_id) if nexus_file_id else None

    if not target_url and not target_nexus_file_id:
        rel_info = fetch_official_releases(
            status.get("game_runtime", ""),
            nexus_api_key=config.nexus_api_key,
        )
        rec = rel_info.get("recommended")
        if not rec:
            raise F4SEError(
                "Could not find a direct F4SE download for your Fallout 4 version. "
                "Sign in to Nexus Mods or download F4SE (#42147) manually and install the .7z here.",
                manual_url=F4SE_NEXUS_FILES_URL,
            )
        dtype = rec.get("download_type")
        if dtype == "direct" and rec.get("url"):
            target_url = str(rec["url"])
        elif dtype == "nexus" and rec.get("nexus_file_id"):
            target_nexus_file_id = int(rec["nexus_file_id"])
        else:
            raise F4SEError(
                "Modern F4SE builds are hosted on Nexus Mods (#42147). "
                "Sign in to Nexus Mods in the Nexus tab, or open Nexus #42147 to download the .7z "
                "and install it via 'Install from Local .7z / .zip'.",
                manual_url=str(rec.get("manual_url") or F4SE_NEXUS_FILES_URL),
            )

    if target_nexus_file_id:
        if not config.nexus_api_key:
            raise F4SEError(
                "Connect your Nexus Mods API key first, or download F4SE manually from Nexus #42147.",
                status_code=401,
                manual_url=manual_nexus_download_url(GAME_DOMAIN, F4SE_NEXUS_MOD_ID, target_nexus_file_id),
            )
        client = NexusClient(api_key=config.nexus_api_key)
        try:
            links = client.get_download_links(F4SE_NEXUS_MOD_ID, target_nexus_file_id, GAME_DOMAIN)
        except NexusAPIError as exc:
            if exc.is_premium_required:
                raise F4SEError(
                    "Nexus Mods requires a Premium account for direct API downloads. "
                    "Click 'Open F4SE Download on Nexus (NXM)' to download with your free account "
                    "(triggers VaultLink's nxm:// handler), or drop the .7z file here.",
                    status_code=403,
                    is_premium_required=True,
                    manual_url=manual_nexus_download_url(GAME_DOMAIN, F4SE_NEXUS_MOD_ID, target_nexus_file_id),
                ) from exc
            raise F4SEError(
                f"Nexus Mods API error while fetching F4SE download link: {exc.message}",
                status_code=exc.status_code or 400,
                manual_url=manual_nexus_download_url(GAME_DOMAIN, F4SE_NEXUS_MOD_ID, target_nexus_file_id),
            ) from exc

        cdn_url = next((l.get("URI") for l in links if isinstance(l, dict) and l.get("URI")), "")
        if not cdn_url:
            raise F4SEError("Nexus Mods returned no download mirrors for F4SE.")
        archive_path = _stream_download(
            str(cdn_url),
            config.effective_downloads_dir(),
            filename_hint=f"f4se_nexus_{target_nexus_file_id}.7z",
        )
        download_source = str(cdn_url)
    else:
        archive_path = download_official_f4se(target_url, config.effective_downloads_dir())
        download_source = target_url

    result = install_f4se_from_archive(
        archive_path,
        config,
        allow_mismatch=allow_mismatch,
        enable_steam_shim=enable_steam_shim,
    )
    result["archive_path"] = str(archive_path)
    result["download_url"] = download_source
    return result


def set_steam_launcher_shim(config: AppConfig, enabled: bool) -> dict[str, Any]:
    """Enable or disable the Linux Steam Play shim (backs up Fallout4Launcher.exe and copies f4se_loader.exe)."""
    paths = resolve_fallout4_paths(config.install_path, config.proton_prefix)
    if paths is None or not is_valid_fallout4_dir(paths.install_dir):
        raise F4SEError("Fallout 4 install location is not configured or invalid.")

    launcher_exe = find_case_insensitive(paths.install_dir, "Fallout4Launcher.exe") or (
        paths.install_dir / "Fallout4Launcher.exe"
    )
    backup_exe = find_case_insensitive(
        paths.install_dir, f"Fallout4Launcher.exe{LAUNCHER_BACKUP_SUFFIX}"
    ) or (paths.install_dir / f"Fallout4Launcher.exe{LAUNCHER_BACKUP_SUFFIX}")
    loader_exe = find_case_insensitive(paths.install_dir, "f4se_loader.exe")

    if enabled:
        if loader_exe is None or not loader_exe.is_file():
            raise F4SEError("Install F4SE first before enabling the Steam Play launcher shim.")
        if not backup_exe.is_file():
            if not launcher_exe.is_file():
                raise F4SEError(
                    "Fallout4Launcher.exe was not found in your Fallout 4 directory; cannot create backup."
                )
            shutil.copy2(launcher_exe, backup_exe)
        shutil.copy2(loader_exe, launcher_exe)
        return {
            "enabled": True,
            "backup_path": str(backup_exe),
            "message": "Steam Play shim enabled (original Fallout4Launcher.exe backed up).",
            "status": get_f4se_status(config),
        }

    if backup_exe.is_file():
        shutil.move(str(backup_exe), str(launcher_exe))
        return {
            "enabled": False,
            "restored": True,
            "message": "Restored original Fallout4Launcher.exe from backup.",
            "status": get_f4se_status(config),
        }
    return {
        "enabled": False,
        "restored": False,
        "message": "Steam Play shim was not active.",
        "status": get_f4se_status(config),
    }


def uninstall_f4se(config: AppConfig) -> dict[str, Any]:
    """Cleanly uninstall F4SE files and restore Fallout4Launcher.exe if the Steam shim was active."""
    paths = resolve_fallout4_paths(config.install_path, config.proton_prefix)
    if paths is None or not is_valid_fallout4_dir(paths.install_dir):
        raise F4SEError("Fallout 4 install location is not configured or invalid.")

    set_steam_launcher_shim(config, enabled=False)

    removed: list[str] = []
    manifest = _load_manifest()
    if manifest and manifest.get("install_dir"):
        try:
            if Path(manifest["install_dir"]).resolve() == paths.install_dir.resolve():
                for rel in manifest.get("installed_files", []):
                    candidate = (paths.install_dir / rel).resolve()
                    try:
                        candidate.relative_to(paths.install_dir.resolve())
                    except ValueError:
                        continue
                    if candidate.is_file() or candidate.is_symlink():
                        candidate.unlink()
                        removed.append(rel)
        except OSError:
            pass

    for name in ("f4se_loader.exe", "f4se_steam_loader.dll"):
        p = find_case_insensitive(paths.install_dir, name)
        if p and p.is_file():
            p.unlink()
            removed.append(p.name)
    for dll in _find_f4se_dlls(paths.install_dir):
        p = Path(dll["path"])
        if p.is_file():
            p.unlink()
            removed.append(p.name)

    try:
        _manifest_path().unlink(missing_ok=True)
    except OSError:
        pass

    return {
        "uninstalled": True,
        "removed_count": len(set(removed)),
        "removed_files": sorted(set(removed)),
        "status": get_f4se_status(config),
    }
def _find_steam_launch_cmd() -> list[str] | None:
    """Locate the best command to launch Steam AppID 377160 on Linux."""
    uri = f"steam://rungameid/{STEAM_APP_ID}"
    steam_bin = shutil.which("steam")
    if steam_bin:
        return [steam_bin, uri]
    xdg_open = shutil.which("xdg-open")
    if xdg_open:
        return [xdg_open, uri]
    flatpak = shutil.which("flatpak")
    flatpak_steam = Path.home() / ".var" / "app" / "com.valvesoftware.Steam"
    if flatpak and flatpak_steam.exists():
        return [flatpak, "run", "com.valvesoftware.Steam", uri]
    return None


def launch_via_f4se(
    config: AppConfig,
    *,
    method: str = "auto",
    auto_enable_shim: bool = True,
) -> dict[str, Any]:
    """Launch Fallout 4 through F4SE on Linux (Steam Proton or direct Wine fallback).

    For Steam installs (recommended), ensures the reversible Steam Play launcher shim is
    active (when `auto_enable_shim=True`) and launches ``steam://rungameid/377160`` so
    F4SE runs inside Steam's exact Proton & Linux Runtime container.
    """
    paths = resolve_fallout4_paths(config.install_path, config.proton_prefix)
    if paths is None or not is_valid_fallout4_dir(paths.install_dir):
        raise F4SEError("Fallout 4 install location is not configured or invalid.")

    loader_exe = find_case_insensitive(paths.install_dir, "f4se_loader.exe")
    if loader_exe is None or not loader_exe.is_file():
        raise F4SEError("F4SE is not installed yet. Install F4SE in Setup & Health first.")

    status = get_f4se_status(config)
    install_str = str(paths.install_dir).lower()
    prefix_str = str(paths.proton_prefix or "").lower()
    is_steam_install = (
        "steamapps" in install_str
        or f"compatdata/{STEAM_APP_ID}" in prefix_str
        or status.get("steam_launcher_exists", False)
    )

    shim_auto_enabled = False
    if method in ("auto", "steam") and is_steam_install:
        steam_cmd = _find_steam_launch_cmd()
        if steam_cmd is not None:
            if not status.get("steam_shim_active") and auto_enable_shim and status.get("steam_launcher_exists"):
                set_steam_launcher_shim(config, enabled=True)
                shim_auto_enabled = True
            try:
                subprocess.Popen(
                    steam_cmd,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
            except OSError as exc:
                raise F4SEError(f"Failed to invoke Steam launcher ({steam_cmd[0]}): {exc}") from exc

            new_status = get_f4se_status(config)
            msg = "Launching Fallout 4 via F4SE through Steam Proton."
            if shim_auto_enabled:
                msg = "Enabled Steam Play shim (original launcher backed up) and launched Fallout 4 via F4SE."
            elif not new_status.get("steam_shim_active"):
                msg = (
                    "Triggered Steam launch (ensure Steam Launch Options point to f4se_loader.exe "
                    "or enable the Steam Play shim)."
                )
            return {
                "launched": True,
                "method": "steam",
                "command": " ".join(steam_cmd),
                "shim_auto_enabled": shim_auto_enabled,
                "message": msg,
                "status": new_status,
            }

    # Direct Wine fallback (for non-Steam GOG/Lutris/Wine installs or explicit method='wine')
    wine_bin = shutil.which("wine64") or shutil.which("wine")
    if wine_bin is None:
        raise F4SEError(
            "Neither Steam nor Wine was found on PATH. Launch Fallout 4 from Steam directly "
            "(with the Steam Play shim enabled or Steam Launch Options set)."
        )

    env = dict(os.environ)
    if paths.proton_prefix is not None:
        env["WINEPREFIX"] = str(paths.proton_prefix)

    cmd = [wine_bin, str(loader_exe)]
    try:
        subprocess.Popen(
            cmd,
            cwd=str(paths.install_dir),
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError as exc:
        raise F4SEError(f"Failed to launch f4se_loader.exe via Wine: {exc}") from exc

    return {
        "launched": True,
        "method": "wine",
        "command": " ".join(cmd),
        "shim_auto_enabled": False,
        "message": "Launched f4se_loader.exe via Wine.",
        "status": get_f4se_status(config),
    }
