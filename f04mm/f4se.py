"""Bethesda Script Extender (F4SE, SKSE64, xNVSE, FOSE, SKSE, SFSE) manager for Linux/Proton."""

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
from .games import DEFAULT_GAME_ID, GAMES, GameSpec, get_game, steam_launch_option
from .nexus import NexusAPIError, NexusClient, manual_nexus_download_url, open_download_url
from .paths import (
    detect_game_version,
    find_case_insensitive,
    get_game_paths,
    is_pe_large_address_aware,
    is_valid_game_dir,
    resolve_ci_subpath,
    resolve_game_paths,
)

# Preserved Fallout 4 module-level constants for backward compatibility
SILVERLOCK_BASE_URL = GAMES["fallout4"].se_silverlock_url
SILVERLOCK_ARCHIVE_URL = GAMES["fallout4"].se_silverlock_archive_url
F4SE_NEXUS_MOD_ID = int(GAMES["fallout4"].se_nexus_mod_id or 42147)
F4SE_NEXUS_FILES_URL = f"https://www.nexusmods.com/{GAME_DOMAIN}/mods/{F4SE_NEXUS_MOD_ID}?tab=files"
LAUNCHER_BACKUP_SUFFIX = ".vaultlink.bak"
STEAM_LAUNCH_OPTION = steam_launch_option(GAMES["fallout4"])
KNOWN_F4SE_RUNTIMES: dict[str, str] = dict(GAMES["fallout4"].se_known_runtimes)

_F4SE_DLL_RE = re.compile(GAMES["fallout4"].se_dll_regex, re.IGNORECASE)
_F4SE_ARCHIVE_VER_RE = re.compile(GAMES["fallout4"].se_archive_ver_regex, re.IGNORECASE)
_RUNTIME_TEXT_RE = re.compile(
    r"(?:runtime|fallout\s*4(?:\s*runtime)?|skyrim(?:\s*se)?(?:\s*runtime)?|starfield(?:\s*runtime)?|game\s*version)\s*v?(\d+\.\d+\.\d+)",
    re.IGNORECASE,
)
_BARE_FO4_VER_RE = re.compile(r"\b(1\.(?:4|5|6|7|9|10|11|12|13|14|15|16|17|18|19)\.\d{1,4})\b")


class F4SEError(Exception):
    """Raised when Script Extender detection, download, installation, or Steam shim setup fails."""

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


# Generic alias
ScriptExtenderError = F4SEError


def _manifest_path(game_id: str = DEFAULT_GAME_ID) -> Path:
    return get_game_paths(game_id)["se_manifest"]


def _load_manifest(game_id: str = DEFAULT_GAME_ID) -> dict[str, Any] | None:
    mp = _manifest_path(game_id)
    if not mp.is_file():
        return None
    try:
        return json.loads(mp.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def _save_manifest(data: dict[str, Any], game_id: str = DEFAULT_GAME_ID) -> None:
    mp = _manifest_path(game_id)
    mp.parent.mkdir(parents=True, exist_ok=True)
    mp.write_text(json.dumps(data, indent=2), encoding="utf-8")


def _normalize_runtime_prefix(version: str) -> str:
    """Normalize '1.10.984.0' -> '1.10.984' for Script Extender compatibility comparisons."""
    parts = [p for p in re.findall(r"\d+", version or "")]
    if len(parts) >= 3:
        return ".".join(parts[:3])
    return version.strip()


def _parse_se_version_from_name(name: str, spec: GameSpec | None = None) -> str:
    rx_str = spec.se_archive_ver_regex if spec and spec.se_archive_ver_regex else GAMES["fallout4"].se_archive_ver_regex
    m = re.search(rx_str, name or "", re.IGNORECASE)
    if not m:
        return ""
    groups = [g for g in m.groups() if g is not None and g != ""]
    if not groups:
        return ""
    return ".".join(str(int(g)) if g.isdigit() else g for g in groups)


def _parse_f4se_version_from_name(name: str) -> str:
    return _parse_se_version_from_name(name, GAMES["fallout4"])


def _extract_runtime_from_text(*texts: str, f4se_version: str = "", spec: GameSpec | None = None) -> str:
    sp = spec or GAMES["fallout4"]
    combined = " ".join(t for t in texts if t)
    m = _RUNTIME_TEXT_RE.search(combined)
    if m:
        return m.group(1)
    if f4se_version and f4se_version in sp.se_known_runtimes:
        return sp.se_known_runtimes[f4se_version]
    if sp.se_runtime_version_check:
        norm_se_ver = _normalize_runtime_prefix(f4se_version) if f4se_version else ""
        for m2 in _BARE_FO4_VER_RE.finditer(combined):
            cand = m2.group(1)
            if norm_se_ver and _normalize_runtime_prefix(cand) == norm_se_ver:
                continue
            return cand
    return ""


def _is_fo3_anniversary_version(spec: GameSpec, game_version: str) -> bool:
    """Return True for Fallout 3 v1.7.0.4+ (post-2021 Steam builds incompatible with stock FOSE)."""
    if spec.id != "fallout3" or not game_version or game_version == "unknown":
        return False
    parts = [int(p) for p in game_version.split(".") if p.isdigit()]
    return len(parts) >= 4 and (parts[0], parts[1], parts[2]) == (1, 7, 0) and parts[3] >= 4


def _find_se_dlls(directory: Path, spec: GameSpec) -> list[dict[str, str]]:
    found: list[dict[str, str]] = []
    if not directory.is_dir() or not spec.se_dll_regex:
        return found
    dll_re = re.compile(spec.se_dll_regex, re.IGNORECASE)
    try:
        for entry in sorted(directory.iterdir(), key=lambda p: p.name.lower()):
            if not entry.is_file():
                continue
            m = dll_re.match(entry.name)
            if m:
                nums = [str(int(g)) for g in m.groups() if g is not None and g.isdigit()]
                runtime = ".".join(nums)
                found.append({"filename": entry.name, "path": str(entry), "runtime_version": runtime})
    except OSError:
        pass
    return found


def _find_f4se_dlls(directory: Path) -> list[dict[str, str]]:
    return _find_se_dlls(directory, GAMES["fallout4"])


def _find_launcher_exe(install_dir: Path, spec: GameSpec) -> tuple[Path | None, str]:
    """Locate the game's Steam launcher executable (or fallback name), returning (path, canonical_name)."""
    names: list[str] = []
    if spec.launcher_exe_name:
        names.append(spec.launcher_exe_name)
    names.extend(spec.fallback_launcher_exes)
    for name in names:
        found = find_case_insensitive(install_dir, name)
        if found is not None and found.is_file():
            return found, name
    return None, (spec.launcher_exe_name or "")


def _find_launcher_backup(install_dir: Path, spec: GameSpec) -> tuple[Path | None, str]:
    names: list[str] = []
    if spec.launcher_exe_name:
        names.append(spec.launcher_exe_name)
    names.extend(spec.fallback_launcher_exes)
    for name in names:
        bak = find_case_insensitive(install_dir, f"{name}{LAUNCHER_BACKUP_SUFFIX}")
        if bak is not None and bak.is_file():
            return bak, name
    return None, (spec.launcher_exe_name or "")


def find_f4se_root_in_dir(extract_dir: Path, game_id: str = DEFAULT_GAME_ID) -> Path | None:
    """Locate the directory containing the game's Script Extender loader exe inside an extracted archive."""
    spec = get_game(game_id)
    if not extract_dir.is_dir() or not spec.se_loader_exe:
        return None

    queue: list[tuple[Path, int]] = [(extract_dir, 0)]
    while queue:
        cur, depth = queue.pop(0)
        loader = find_case_insensitive(cur, spec.se_loader_exe)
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


def is_f4se_directory(extract_dir: Path, game_id: str = DEFAULT_GAME_ID) -> bool:
    """Return True if an extracted directory contains a Script Extender release for `game_id`."""
    spec = get_game(game_id)
    root = find_f4se_root_in_dir(extract_dir, game_id=spec.id)
    if root is None:
        return False
    if _find_se_dlls(root, spec):
        return True
    if spec.se_steam_loader_dll and find_case_insensitive(root, spec.se_steam_loader_dll) is not None:
        return True
    return False


def _detect_loader_version(loader_exe: Path, game_id: str = DEFAULT_GAME_ID) -> str:
    info = detect_game_version(loader_exe, game_id=game_id)
    ver = info.get("version", "unknown")
    if ver and ver != "unknown":
        parts = ver.split(".")
        if len(parts) >= 3:
            return f"{int(parts[0])}.{int(parts[1])}.{int(parts[2])}"
        return ver
    return ""


def _nexus_se_files_url(spec: GameSpec) -> str:
    if not spec.se_nexus_mod_id:
        return ""
    return f"https://www.nexusmods.com/{spec.nexus_domain}/mods/{spec.se_nexus_mod_id}?tab=files"


def get_f4se_status(config: AppConfig) -> dict[str, Any]:
    """Inspect active game directory for Script Extender installation, runtime match, and Steam shim status."""
    spec = get_game(config.active_game)
    paths = resolve_game_paths(config.install_path, config.proton_prefix, game_id=spec.id)
    nexus_url = _nexus_se_files_url(spec)
    launch_opt = steam_launch_option(spec)
    source_url = spec.se_silverlock_url or (
        f"https://github.com/{spec.se_github_repo}/releases" if spec.se_github_repo else ""
    )

    if paths is None or not is_valid_game_dir(paths.install_dir, spec.id):
        return {
            "game_id": spec.id,
            "game_name": spec.display_name,
            "exe_name": spec.exe_name,
            "se_name": spec.se_name,
            "se_full_name": spec.se_full_name,
            "se_loader_exe": spec.se_loader_exe,
            "se_plugins_dir": "/".join(spec.se_plugins_dir),
            "launcher_exe_name": spec.launcher_exe_name,
            "supports_launcher_shim": spec.se_supports_launcher_shim,
            "game_configured": False,
            "installed": False,
            "f4se_version": "",
            "se_version": "",
            "game_version": "unknown",
            "game_runtime": "",
            "game_edition": "Unknown",
            "dlls": [],
            "runtime_match": False,
            "runtime_mismatch": False,
            "scripts_installed": False,
            "scripts_required": bool(spec.se_script_prefix),
            "plugins_dir_exists": False,
            "steam_shim_active": False,
            "steam_launcher_exists": False,
            "steam_launch_option": launch_opt,
            "nexus_mod_id": spec.se_nexus_mod_id,
            "nexus_url": nexus_url,
            "silverlock_url": source_url,
            "source_url": source_url,
            "github_url": f"https://github.com/{spec.se_github_repo}/releases" if spec.se_github_repo else "",
            "managed_by_vaultlink": False,
            "installed_at": "",
            "fo3_anniversary_warning": False,
            "laa_4gb_patched": None,
        }

    game_ver_info = detect_game_version(paths.game_exe, game_id=spec.id)
    game_version = game_ver_info.get("version", "unknown")
    game_runtime = _normalize_runtime_prefix(game_version) if game_version != "unknown" else ""

    loader_exe = find_case_insensitive(paths.install_dir, spec.se_loader_exe) if spec.se_loader_exe else None
    dlls = _find_se_dlls(paths.install_dir, spec)
    installed = bool(loader_exe and loader_exe.is_file() and dlls)

    manifest = _load_manifest(spec.id)
    managed = bool(
        manifest
        and manifest.get("install_dir")
        and Path(manifest["install_dir"]).resolve() == paths.install_dir.resolve()
    )

    se_version = ""
    if managed and manifest and (manifest.get("se_version") or manifest.get("f4se_version")):
        se_version = str(manifest.get("se_version") or manifest.get("f4se_version") or "")
    elif loader_exe and loader_exe.is_file():
        se_version = _detect_loader_version(loader_exe, game_id=spec.id)

    dll_runtimes = [d["runtime_version"] for d in dlls]
    if spec.se_runtime_version_check:
        runtime_match = bool(game_runtime and game_runtime in dll_runtimes)
        runtime_mismatch = bool(installed and game_runtime and not runtime_match)
    else:
        runtime_match = installed
        runtime_mismatch = False

    # Special FO3 Steam 1.7.0.4+ check: FOSE does not work until Anniversary Patcher downgrades to 1.7.0.3
    fo3_anniversary_warning = _is_fo3_anniversary_version(spec, game_version)
    laa_4gb_patched = (
        is_pe_large_address_aware(paths.game_exe)
        if spec.id in ("newvegas", "fallout3")
        else None
    )

    scripts_installed = False
    if spec.se_script_prefix:
        scripts_dir = resolve_ci_subpath(paths.data_dir, "Scripts")
        if scripts_dir.is_dir():
            pref = spec.se_script_prefix.lower()
            try:
                scripts_installed = any(
                    f.name.lower() == f"{pref}.pex" or f.name.lower().startswith(pref)
                    for f in scripts_dir.iterdir()
                    if f.is_file()
                )
            except OSError:
                pass
    else:
        scripts_installed = installed

    plugins_dir = (
        resolve_ci_subpath(paths.data_dir, *spec.se_plugins_dir)
        if spec.se_plugins_dir
        else paths.data_dir
    )
    launcher_exe, _ = _find_launcher_exe(paths.install_dir, spec)
    launcher_bak, bak_launcher_name = _find_launcher_backup(paths.install_dir, spec)
    effective_launcher_name = (
        launcher_exe.name
        if launcher_exe is not None
        else (bak_launcher_name if launcher_bak is not None else spec.launcher_exe_name)
    )
    if (
        effective_launcher_name
        and effective_launcher_name.lower() != spec.launcher_exe_name.lower()
        and spec.se_loader_exe
    ):
        launch_opt = (
            f"bash -c 'exec \"${{@/{effective_launcher_name}/{spec.se_loader_exe}}}\"' -- %command%"
        )

    return {
        "game_id": spec.id,
        "game_name": spec.display_name,
        "exe_name": spec.exe_name,
        "se_name": spec.se_name,
        "se_full_name": spec.se_full_name,
        "se_loader_exe": spec.se_loader_exe,
        "se_plugins_dir": "/".join(spec.se_plugins_dir),
        "launcher_exe_name": effective_launcher_name,
        "supports_launcher_shim": spec.se_supports_launcher_shim,
        "game_configured": True,
        "installed": installed,
        "loader_path": str(loader_exe) if loader_exe else "",
        "f4se_version": se_version,
        "se_version": se_version,
        "game_version": game_version,
        "game_runtime": game_runtime,
        "game_edition": game_ver_info.get("edition", "Unknown"),
        "dlls": dlls,
        "runtime_match": runtime_match,
        "runtime_mismatch": runtime_mismatch,
        "scripts_installed": scripts_installed,
        "scripts_required": bool(spec.se_script_prefix),
        "plugins_dir_exists": plugins_dir.is_dir(),
        "steam_shim_active": bool(spec.se_supports_launcher_shim and launcher_bak and launcher_bak.is_file()),
        "steam_launcher_exists": bool(spec.se_supports_launcher_shim and launcher_exe and launcher_exe.is_file()),
        "steam_launch_option": launch_opt,
        "nexus_mod_id": spec.se_nexus_mod_id,
        "nexus_url": nexus_url,
        "silverlock_url": source_url,
        "source_url": source_url,
        "github_url": f"https://github.com/{spec.se_github_repo}/releases" if spec.se_github_repo else "",
        "managed_by_vaultlink": managed,
        "installed_at": str(manifest.get("installed_at", "")) if managed and manifest else "",
        "fo3_anniversary_warning": fo3_anniversary_warning,
        "laa_4gb_patched": laa_4gb_patched,
    }


def parse_silverlock_html(
    html: str,
    base_url: str = SILVERLOCK_BASE_URL,
    game_id: str = DEFAULT_GAME_ID,
) -> list[dict[str, Any]]:
    """Extract official Script Extender archive links and runtime versions from silverlock.org HTML."""
    spec = get_game(game_id)
    if not spec.se_silverlock_link_regex:
        return []
    releases: list[dict[str, Any]] = []
    seen_urls: set[str] = set()

    link_re = re.compile(
        r'href=["\']([^"\']*' + spec.se_silverlock_link_regex + r')["\']',
        re.IGNORECASE,
    )

    for match in link_re.finditer(html):
        raw_href = match.group(1)
        full_url = urllib.parse.urljoin(base_url, raw_href)
        if full_url in seen_urls:
            continue
        seen_urls.add(full_url)

        archive_name = Path(urllib.parse.urlparse(full_url).path).name
        se_ver = _parse_se_version_from_name(archive_name, spec)

        start = max(0, match.start() - 250)
        end = min(len(html), match.end() + 150)
        before_txt = re.sub(r"<[^>]+>", " ", html[start : match.start()])
        after_txt = re.sub(r"<[^>]+>", " ", html[match.end() : end])
        before_matches = list(_RUNTIME_TEXT_RE.finditer(before_txt))
        if before_matches:
            runtime_ver = before_matches[-1].group(1)
        else:
            after_match = _RUNTIME_TEXT_RE.search(after_txt)
            runtime_ver = after_match.group(1) if after_match else spec.se_known_runtimes.get(se_ver, "")

        label = (
            f"{spec.se_name} {se_ver} — {spec.display_name} v{runtime_ver} (Silverlock direct)"
            if runtime_ver
            else f"{spec.se_name} {se_ver} ({archive_name} · Silverlock)"
        )
        releases.append(
            {
                "f4se_version": se_ver,
                "se_version": se_ver,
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


def _fetch_silverlock_page(url: str, timeout: float, game_id: str = DEFAULT_GAME_ID) -> list[dict[str, Any]]:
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
        return parse_silverlock_html(html, url, game_id=game_id)


def _fetch_github_se_releases(spec: GameSpec, timeout: float = 12.0) -> list[dict[str, Any]]:
    """Query direct archive downloads from GitHub Releases (used by xNVSE and SFSE)."""
    if not spec.se_github_repo:
        return []
    api_url = f"https://api.github.com/repos/{spec.se_github_repo}/releases?per_page=10"
    req = urllib.request.Request(
        api_url,
        headers={
            "User-Agent": f"{APP_NAME}/{APP_VERSION} (Linux)",
            "Accept": "application/vnd.github+json",
        },
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8", errors="replace"))
    if not isinstance(data, list):
        return []

    releases: list[dict[str, Any]] = []
    for rel in data:
        if not isinstance(rel, dict) or rel.get("draft"):
            continue
        tag = str(rel.get("tag_name") or "").lstrip("vV")
        rel_name = str(rel.get("name") or tag)
        body = str(rel.get("body") or "")
        for asset in rel.get("assets") or []:
            if not isinstance(asset, dict):
                continue
            aname = str(asset.get("name") or "")
            dl_url = str(asset.get("browser_download_url") or "")
            low = aname.lower()
            if not dl_url or not low.endswith((".7z", ".zip")):
                continue
            if "pdb" in low or "source" in low or "src" in low:
                continue
            se_ver = tag or _parse_se_version_from_name(aname, spec)
            runtime_ver = _extract_runtime_from_text(rel_name, body, aname, f4se_version=se_ver, spec=spec)
            label = (
                f"{spec.se_name} {se_ver} — {spec.short_name} v{runtime_ver} (GitHub direct)"
                if runtime_ver
                else f"{spec.se_name} {se_ver} ({aname} · GitHub)"
            )
            releases.append(
                {
                    "f4se_version": se_ver,
                    "se_version": se_ver,
                    "runtime_version": runtime_ver,
                    "label": label,
                    "url": dl_url,
                    "archive_name": aname,
                    "source": f"GitHub ({spec.se_github_repo})",
                    "download_type": "direct",
                    "nexus_file_id": None,
                    "manual_url": str(rel.get("html_url") or dl_url),
                }
            )
    return releases


def _fetch_nexus_f4se_releases(
    api_key: str,
    timeout: float = 15.0,
    game_id: str = DEFAULT_GAME_ID,
) -> list[dict[str, Any]]:
    """Query official Script Extender files directly from Nexus Mods."""
    spec = get_game(game_id)
    if not spec.se_nexus_mod_id:
        return []
    client = NexusClient(api_key=api_key, timeout=timeout)
    payload = client.get_mod_files(spec.se_nexus_mod_id, spec.nexus_domain)
    files = payload.get("files") or []
    releases: list[dict[str, Any]] = []

    for f in files:
        cat = str(f.get("category_name") or "").upper()
        if cat == "DELETED" or (f.get("is_primary") is False and cat == "ARCHIVED"):
            continue
        file_id = f.get("file_id")
        if not file_id:
            continue
        file_name = str(f.get("file_name") or "")
        name = str(f.get("name") or file_name)
        desc = str(f.get("description") or "")
        ver = str(f.get("version") or "") or _parse_se_version_from_name(file_name, spec)
        runtime_ver = _extract_runtime_from_text(name, desc, file_name, f4se_version=ver, spec=spec)

        label_core = name if name else f"{spec.se_name} {ver}"
        if runtime_ver and runtime_ver not in label_core:
            label = f"{label_core} — {spec.short_name} v{runtime_ver} (Nexus #{spec.se_nexus_mod_id})"
        else:
            label = f"{label_core} (Nexus #{spec.se_nexus_mod_id})"

        releases.append(
            {
                "f4se_version": ver,
                "se_version": ver,
                "runtime_version": runtime_ver,
                "label": label,
                "url": "",
                "archive_name": file_name or f"{spec.se_name.lower()}_{file_id}.7z",
                "source": f"Nexus Mods #{spec.se_nexus_mod_id}",
                "download_type": "nexus",
                "nexus_file_id": int(file_id),
                "category": cat,
                "manual_url": manual_nexus_download_url(
                    spec.nexus_domain, spec.se_nexus_mod_id, int(file_id)
                ),
            }
        )
    return releases


def fetch_official_releases(
    game_runtime: str = "",
    *,
    nexus_api_key: str = "",
    timeout: float = 12.0,
    game_id: str = DEFAULT_GAME_ID,
) -> dict[str, Any]:
    """Fetch official Script Extender releases from Silverlock, GitHub, and/or Nexus Mods."""
    spec = get_game(game_id)
    norm_runtime = _normalize_runtime_prefix(game_runtime) if game_runtime else ""
    releases: list[dict[str, Any]] = []
    sources: list[str] = []
    errors: list[str] = []
    live_fetched = False

    # 1. Try silverlock.org if configured for this game
    silverlock_found: list[dict[str, Any]] = []
    if spec.se_silverlock_url and "silverlock.org" in spec.se_silverlock_url:
        try:
            silverlock_found = _fetch_silverlock_page(
                spec.se_silverlock_url, timeout=timeout, game_id=spec.id
            )
            live_fetched = True
            if silverlock_found:
                sources.append(urllib.parse.urlparse(spec.se_silverlock_url).hostname or "silverlock.org")
        except Exception as exc:
            errors.append(f"silverlock.org: {exc}")

        if (
            spec.se_silverlock_archive_url
            and norm_runtime
            and not any(r.get("runtime_version") == norm_runtime for r in silverlock_found)
        ):
            try:
                archive_found = _fetch_silverlock_page(
                    spec.se_silverlock_archive_url, timeout=timeout, game_id=spec.id
                )
                live_fetched = True
                seen_u = {r["url"] for r in silverlock_found}
                for item in archive_found:
                    if item["url"] not in seen_u:
                        silverlock_found.append(item)
                        seen_u.add(item["url"])
            except Exception:
                pass
        releases.extend(silverlock_found)

    # 2. Try GitHub Releases (direct downloads for xNVSE, SFSE)
    if spec.se_github_repo:
        try:
            gh_found = _fetch_github_se_releases(spec, timeout=timeout)
            if gh_found:
                live_fetched = True
                sources.append(f"GitHub ({spec.se_github_repo})")
                releases.extend(gh_found)
        except Exception as exc:
            errors.append(f"GitHub {spec.se_github_repo}: {exc}")

    # 3. Query official Nexus Mods files when logged in
    if nexus_api_key and spec.se_nexus_mod_id:
        try:
            nexus_found = _fetch_nexus_f4se_releases(
                nexus_api_key, timeout=timeout, game_id=spec.id
            )
            if nexus_found:
                live_fetched = True
                sources.append(f"Nexus Mods #{spec.se_nexus_mod_id}")
                releases.extend(nexus_found)
        except Exception as exc:
            errors.append(f"Nexus #{spec.se_nexus_mod_id}: {exc}")

    # Mark recommended releases matching detected game runtime (or newest for FNV/FO3)
    for entry in releases:
        if spec.se_runtime_version_check:
            entry["recommended"] = bool(
                norm_runtime and entry.get("runtime_version") == norm_runtime
            )
        else:
            entry["recommended"] = False

    def _sort_key(r: dict[str, Any]) -> tuple[int, int, tuple[int, ...]]:
        nums = tuple(int(x) for x in re.findall(r"\d+", r.get("f4se_version", "")))
        direct_bonus = 1 if r.get("download_type") == "direct" else 0
        return (1 if r.get("recommended") else 0, direct_bonus, nums)

    releases.sort(key=_sort_key, reverse=True)
    if releases and not spec.se_runtime_version_check:
        releases[0]["recommended"] = True

    if not releases:
        fallback_url = _nexus_se_files_url(spec) or spec.se_silverlock_url
        fallback_source = (
            f"Nexus Mods #{spec.se_nexus_mod_id}"
            if spec.se_nexus_mod_id
            else (spec.se_silverlock_url or spec.se_name)
        )
        releases.append(
            {
                "f4se_version": "",
                "se_version": "",
                "runtime_version": norm_runtime,
                "label": (
                    f"Download {spec.se_name} for {spec.short_name} v{norm_runtime} ({fallback_source})"
                    if norm_runtime
                    else f"Download Official {spec.se_name} ({fallback_source})"
                ),
                "url": "",
                "archive_name": "",
                "source": fallback_source,
                "download_type": "external",
                "nexus_file_id": None,
                "manual_url": fallback_url,
                "recommended": True,
            }
        )

    recommended = next((r for r in releases if r.get("recommended")), releases[0] if releases else None)

    return {
        "game_id": spec.id,
        "se_name": spec.se_name,
        "releases": releases,
        "recommended": recommended,
        "live_fetched": live_fetched,
        "sources": sources,
        "fetch_error": "; ".join(errors) if (errors and not live_fetched) else "",
        "game_runtime": norm_runtime,
        "nexus_connected": bool(nexus_api_key),
    }


def _stream_download(
    url: str,
    dest_dir: Path,
    filename_hint: str = "se_official.7z",
    timeout: float = 90.0,
    spec: GameSpec | None = None,
) -> Path:
    sp = spec or GAMES["fallout4"]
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
            fallback_url = _nexus_se_files_url(sp) or sp.se_silverlock_url
            raise F4SEError(
                f"{sp.se_name} archive was not found at {url} (HTTP 404). "
                f"Download {sp.se_name} manually or via Nexus Mods and install the archive here.",
                status_code=404,
                manual_url=fallback_url,
            ) from exc
        raise F4SEError(f"Failed to download {sp.se_name} from {url}: HTTP {exc.code}") from exc
    except Exception as exc:
        part_path.unlink(missing_ok=True)
        raise F4SEError(f"Failed to download {sp.se_name} from {url}: {exc}") from exc

    return dest_path


def _is_allowed_direct_se_url(url: str) -> bool:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https":
        return False
    host = (parsed.hostname or "").lower()
    if host == "silverlock.org" or host.endswith(".silverlock.org"):
        return True
    if host in ("github.com", "objects.githubusercontent.com", "release-assets.githubusercontent.com"):
        return True
    return False


def download_official_f4se(
    url: str,
    dest_dir: Path,
    timeout: float = 60.0,
    game_id: str = DEFAULT_GAME_ID,
) -> Path:
    """Download an official Script Extender archive from silverlock.org or GitHub Releases."""
    spec = get_game(game_id)
    if not _is_allowed_direct_se_url(url):
        raise F4SEError(
            f"Direct {spec.se_name} downloads are restricted to HTTPS silverlock.org or GitHub release URLs."
        )
    return _stream_download(
        url,
        dest_dir,
        filename_hint=f"{spec.se_name.lower()}_official.7z",
        timeout=timeout,
        spec=spec,
    )


def _copy_ci_tree(src_dir: Path, dst_dir: Path, installed_files: list[str], install_root: Path) -> None:
    """Copy a directory tree into `dst_dir` respecting existing Linux directory casing."""
    dst_dir.mkdir(parents=True, exist_ok=True)
    for item in sorted(src_dir.iterdir(), key=lambda p: p.name.lower()):
        if item.is_symlink() or item.name.lower() in ("__macosx", ".ds_store", "thumbs.db"):
            continue
        existing = find_case_insensitive(dst_dir, item.name)
        target = existing if existing is not None else (dst_dir / item.name)
        if item.is_dir():
            _copy_ci_tree(item, target, installed_files, install_root)
        elif item.is_file():
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.is_symlink():
                target.unlink()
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
    """Extract a Script Extender archive (.7z or .zip) and install it into the active game root."""
    spec = get_game(config.active_game)
    paths = resolve_game_paths(config.install_path, config.proton_prefix, game_id=spec.id)
    if paths is None or not is_valid_game_dir(paths.install_dir, spec.id):
        raise F4SEError(f"{spec.display_name} install location is not configured or invalid.")

    if not archive_path.is_file():
        raise F4SEError(f"{spec.se_name} archive not found: {archive_path}")

    game_ver_info = detect_game_version(paths.game_exe, game_id=spec.id)
    game_version = game_ver_info.get("version", "unknown")
    game_runtime = _normalize_runtime_prefix(game_version) if game_version != "unknown" else ""

    with tempfile.TemporaryDirectory(prefix=f"vaultlink_{spec.se_name.lower()}_") as tmp:
        extract_dir = Path(tmp) / "extracted"
        try:
            extract_archive(archive_path, extract_dir)
        except ArchiveError as exc:
            raise F4SEError(str(exc)) from exc

        se_root = find_f4se_root_in_dir(extract_dir, game_id=spec.id)
        if se_root is None:
            raise F4SEError(
                f"This archive does not look like a {spec.se_name} release ({spec.se_loader_exe} was not found)."
            )

        dlls = _find_se_dlls(se_root, spec)
        if not dlls:
            raise F4SEError(
                f"This archive is missing the {spec.se_name} runtime DLL."
            )

        dll_runtimes = [d["runtime_version"] for d in dlls]
        warnings: list[str] = []
        if spec.se_runtime_version_check and game_runtime and game_runtime not in dll_runtimes:
            msg = (
                f"{spec.se_name} archive targets {spec.display_name} {', '.join(dll_runtimes)}, "
                f"but your {spec.exe_name} is v{game_version}."
            )
            if not allow_mismatch:
                raise F4SEError(msg, status_code=409)
            warnings.append(msg)

        if _is_fo3_anniversary_version(spec, game_version):
            warnings.append(
                f"Fallout 3 v{game_version} (Steam post-2021 update) is incompatible with stock FOSE. "
                "Apply the Fallout Anniversary Patcher (Nexus #24913) to enable FOSE."
            )

        # Remove older versioned SE DLLs in install_dir so stale DLLs don't linger
        new_dll_names = {d["filename"].lower() for d in dlls}
        for old_dll in _find_se_dlls(paths.install_dir, spec):
            if old_dll["filename"].lower() not in new_dll_names:
                try:
                    Path(old_dll["path"]).unlink()
                except OSError:
                    pass

        installed_files: list[str] = []
        dll_re = re.compile(spec.se_dll_regex, re.IGNORECASE)
        allowed_lower = {
            spec.se_loader_exe.lower(),
            "customcontrolmap.txt",
            f"{spec.se_name.lower()}_readme.txt",
            f"{spec.se_name.lower()}_whatsnew.txt",
            "f4se_readme.txt",
            "f4se_whatsnew.txt",
            "skse_readme.txt",
            "skse_whatsnew.txt",
            "sfse_readme.txt",
            "sfse_whatsnew.txt",
            "nvse_readme.txt",
            "nvse_whatsnew.txt",
            "fose_readme.txt",
            "fose_whatsnew.txt",
        }
        if spec.se_steam_loader_dll:
            allowed_lower.add(spec.se_steam_loader_dll.lower())
        for extra in spec.se_extra_root_files:
            allowed_lower.add(extra.lower())

        # 1. Copy top-level Script Extender binaries & docs into game root (NOT src/)
        for entry in sorted(se_root.iterdir(), key=lambda p: p.name.lower()):
            if entry.is_symlink() or not entry.is_file():
                continue
            lname = entry.name.lower()
            if lname in allowed_lower or dll_re.match(entry.name):
                existing = find_case_insensitive(paths.install_dir, entry.name)
                target = existing if existing is not None else (paths.install_dir / entry.name)
                if target.is_symlink():
                    target.unlink()
                shutil.copy2(entry, target)
                installed_files.append(target.relative_to(paths.install_dir).as_posix())

        # 2. Copy Data/ (Scripts/*.pex, etc.) into game Data/ with Linux case-insensitive merging
        src_data = find_case_insensitive(se_root, "Data")
        if src_data is not None and src_data.is_dir():
            _copy_ci_tree(src_data, paths.data_dir, installed_files, paths.install_dir)

        # 3. Ensure Data/<SE>/Plugins exists so native plugins can drop right in
        if spec.se_plugins_dir:
            plugins_dir = resolve_ci_subpath(paths.data_dir, *spec.se_plugins_dir)
            plugins_dir.mkdir(parents=True, exist_ok=True)

        installed_loader = find_case_insensitive(paths.install_dir, spec.se_loader_exe) or (
            paths.install_dir / spec.se_loader_exe
        )
        se_version = (
            _parse_se_version_from_name(archive_path.name, spec)
            or _parse_se_version_from_name(se_root.name, spec)
            or (_detect_loader_version(installed_loader, game_id=spec.id) if installed_loader.is_file() else "")
        )

        # Refresh Steam Play shim if already active on a supported game
        if spec.se_supports_launcher_shim:
            shim_bak, launcher_name = _find_launcher_backup(paths.install_dir, spec)
            if shim_bak and shim_bak.is_file() and launcher_name and installed_loader.is_file():
                launcher_exe = find_case_insensitive(paths.install_dir, launcher_name) or (
                    paths.install_dir / launcher_name
                )
                shutil.copy2(installed_loader, launcher_exe)

        _save_manifest(
            {
                "game_id": spec.id,
                "se_name": spec.se_name,
                "install_dir": str(paths.install_dir.resolve()),
                "f4se_version": se_version,
                "se_version": se_version,
                "runtime_versions": dll_runtimes,
                "archive_name": archive_path.name,
                "installed_files": sorted(set(installed_files)),
                "installed_at": utc_now(),
            },
            game_id=spec.id,
        )

    shim_result = None
    if enable_steam_shim and spec.se_supports_launcher_shim:
        shim_result = set_steam_launcher_shim(config, enabled=True)

    return {
        "installed": True,
        "game_id": spec.id,
        "se_name": spec.se_name,
        "f4se_version": se_version,
        "se_version": se_version,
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
    """Download the matching (or requested) official Script Extender build and install it."""
    spec = get_game(config.active_game)
    status = get_f4se_status(config)
    if not status.get("game_configured"):
        raise F4SEError(f"Configure your {spec.display_name} install path first before installing {spec.se_name}.")

    target_url = url.strip()
    target_nexus_file_id = int(nexus_file_id) if nexus_file_id else None
    fallback_url = _nexus_se_files_url(spec) or spec.se_silverlock_url

    if not target_url and not target_nexus_file_id:
        rel_info = fetch_official_releases(
            status.get("game_runtime", ""),
            nexus_api_key=config.nexus_api_key,
            game_id=spec.id,
        )
        rec = rel_info.get("recommended")
        if not rec:
            raise F4SEError(
                f"Could not find a direct {spec.se_name} download for your {spec.display_name} version. "
                f"Download {spec.se_name} manually and install the archive here.",
                manual_url=fallback_url,
            )
        dtype = rec.get("download_type")
        if dtype == "direct" and rec.get("url"):
            target_url = str(rec["url"])
        elif dtype == "nexus" and rec.get("nexus_file_id"):
            target_nexus_file_id = int(rec["nexus_file_id"])
        else:
            raise F4SEError(
                f"{spec.se_name} builds require downloading from {rec.get('source') or fallback_url}. "
                "Sign in to Nexus Mods or download the archive manually and install via 'Install from Local .7z / .zip'.",
                manual_url=str(rec.get("manual_url") or fallback_url),
            )

    if target_nexus_file_id:
        if not spec.se_nexus_mod_id:
            raise F4SEError(f"{spec.se_name} does not have an official Nexus Mods release configured.")
        if not config.nexus_api_key:
            raise F4SEError(
                f"Connect your Nexus Mods API key first, or download {spec.se_name} manually from Nexus #{spec.se_nexus_mod_id}.",
                status_code=401,
                manual_url=manual_nexus_download_url(
                    spec.nexus_domain, spec.se_nexus_mod_id, target_nexus_file_id
                ),
            )
        client = NexusClient(api_key=config.nexus_api_key)
        try:
            links = client.get_download_links(
                spec.se_nexus_mod_id, target_nexus_file_id, spec.nexus_domain
            )
        except NexusAPIError as exc:
            if exc.is_premium_required:
                raise F4SEError(
                    "Nexus Mods requires a Premium account for direct API downloads. "
                    f"Click 'Open {spec.se_name} Download on Nexus (NXM)' to download with your free account "
                    "(triggers VaultLink's nxm:// handler), or drop the archive here.",
                    status_code=403,
                    is_premium_required=True,
                    manual_url=manual_nexus_download_url(
                        spec.nexus_domain, spec.se_nexus_mod_id, target_nexus_file_id
                    ),
                ) from exc
            raise F4SEError(
                f"Nexus Mods API error while fetching {spec.se_name} download link: {exc.message}",
                status_code=exc.status_code or 400,
                manual_url=manual_nexus_download_url(
                    spec.nexus_domain, spec.se_nexus_mod_id, target_nexus_file_id
                ),
            ) from exc

        cdn_url = next((l.get("URI") for l in links if isinstance(l, dict) and l.get("URI")), "")
        if not cdn_url:
            raise F4SEError(f"Nexus Mods returned no download mirrors for {spec.se_name}.")
        archive_path = _stream_download(
            str(cdn_url),
            config.effective_downloads_dir(),
            filename_hint=f"{spec.se_name.lower()}_nexus_{target_nexus_file_id}.7z",
            spec=spec,
        )
        download_source = str(cdn_url)
    else:
        archive_path = download_official_f4se(
            target_url, config.effective_downloads_dir(), game_id=spec.id
        )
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
    """Enable or disable the reversible Linux Steam Play launcher shim for the active game."""
    spec = get_game(config.active_game)
    if not spec.se_supports_launcher_shim:
        if not enabled:
            return {
                "enabled": False,
                "restored": False,
                "message": f"{spec.display_name} does not use a launcher shim.",
                "status": get_f4se_status(config),
            }
        raise F4SEError(
            f"{spec.display_name} launches {spec.exe_name} directly without a separate launcher executable. "
            f"Do NOT swap {spec.exe_name}; set Steam Launch Options instead: {steam_launch_option(spec)}"
        )

    paths = resolve_game_paths(config.install_path, config.proton_prefix, game_id=spec.id)
    if paths is None or not is_valid_game_dir(paths.install_dir, spec.id):
        raise F4SEError(f"{spec.display_name} install location is not configured or invalid.")

    launcher_exe, launcher_name = _find_launcher_exe(paths.install_dir, spec)
    backup_exe, bak_launcher_name = _find_launcher_backup(paths.install_dir, spec)
    eff_name = launcher_name or bak_launcher_name or spec.launcher_exe_name
    if launcher_exe is None:
        launcher_exe = paths.install_dir / eff_name
    if backup_exe is None:
        backup_exe = paths.install_dir / f"{eff_name}{LAUNCHER_BACKUP_SUFFIX}"

    loader_exe = find_case_insensitive(paths.install_dir, spec.se_loader_exe)

    if enabled:
        if loader_exe is None or not loader_exe.is_file():
            raise F4SEError(f"Install {spec.se_name} first before enabling the Steam Play launcher shim.")
        if not backup_exe.is_file():
            if not launcher_exe.is_file():
                raise F4SEError(
                    f"{eff_name} was not found in your {spec.display_name} directory; cannot create backup."
                )
            shutil.copy2(launcher_exe, backup_exe)
        shutil.copy2(loader_exe, launcher_exe)
        return {
            "enabled": True,
            "backup_path": str(backup_exe),
            "message": f"Steam Play shim enabled (original {eff_name} backed up).",
            "status": get_f4se_status(config),
        }

    if backup_exe.is_file():
        shutil.move(str(backup_exe), str(launcher_exe))
        return {
            "enabled": False,
            "restored": True,
            "message": f"Restored original {eff_name} from backup.",
            "status": get_f4se_status(config),
        }
    return {
        "enabled": False,
        "restored": False,
        "message": "Steam Play shim was not active.",
        "status": get_f4se_status(config),
    }


def uninstall_f4se(config: AppConfig) -> dict[str, Any]:
    """Cleanly uninstall the active game's Script Extender and restore the Steam launcher if shimmed."""
    spec = get_game(config.active_game)
    paths = resolve_game_paths(config.install_path, config.proton_prefix, game_id=spec.id)
    if paths is None or not is_valid_game_dir(paths.install_dir, spec.id):
        raise F4SEError(f"{spec.display_name} install location is not configured or invalid.")

    if spec.se_supports_launcher_shim:
        set_steam_launcher_shim(config, enabled=False)

    removed: list[str] = []
    manifest = _load_manifest(spec.id)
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

    direct_names = [n for n in (spec.se_loader_exe, spec.se_steam_loader_dll, *spec.se_extra_root_files) if n]
    for name in direct_names:
        p = find_case_insensitive(paths.install_dir, name)
        if p and p.is_file():
            p.unlink()
            removed.append(p.name)
    for dll in _find_se_dlls(paths.install_dir, spec):
        p = Path(dll["path"])
        if p.is_file():
            p.unlink()
            removed.append(p.name)

    try:
        _manifest_path(spec.id).unlink(missing_ok=True)
    except OSError:
        pass

    return {
        "uninstalled": True,
        "game_id": spec.id,
        "se_name": spec.se_name,
        "removed_count": len(set(removed)),
        "removed_files": sorted(set(removed)),
        "status": get_f4se_status(config),
    }


def _find_steam_launch_cmd(
    steam_app_id: str = STEAM_APP_ID,
    install_dir: Path | None = None,
) -> list[str] | None:
    """Locate the best command to launch a Steam AppID on Linux (native or Flatpak Steam)."""
    uri = f"steam://rungameid/{steam_app_id}"
    flatpak = shutil.which("flatpak")
    flatpak_steam = Path.home() / ".var" / "app" / "com.valvesoftware.Steam"
    if install_dir and ".var/app/com.valvesoftware.steam" in str(install_dir).lower() and flatpak:
        return [flatpak, "run", "com.valvesoftware.Steam", uri]
    steam_bin = shutil.which("steam")
    if steam_bin:
        return [steam_bin, uri]
    xdg_open = shutil.which("xdg-open")
    if xdg_open:
        return [xdg_open, uri]
    if flatpak and flatpak_steam.exists():
        return [flatpak, "run", "com.valvesoftware.Steam", uri]
    return None


def _detect_matching_steam_app_id(spec: GameSpec, paths: Any) -> str:
    """Pick the specific Steam AppID matching the user's install/prefix (e.g. FO3 22370 vs 22300)."""
    prefix_str = str(paths.proton_prefix or "").lower()
    install_str = str(paths.install_dir).lower()
    for aid in spec.steam_app_ids:
        if f"compatdata/{aid}" in prefix_str:
            return aid
    if spec.id == "fallout3" and "goty" not in install_str and "22300" in spec.steam_app_ids:
        return "22300"
    if spec.id == "newvegas" and "enplczru" in install_str and "22490" in spec.steam_app_ids:
        return "22490"
    return spec.steam_app_ids[0] if spec.steam_app_ids else STEAM_APP_ID


def launch_via_f4se(
    config: AppConfig,
    *,
    method: str = "auto",
    auto_enable_shim: bool = True,
) -> dict[str, Any]:
    """Launch the active game through its Script Extender on Linux (Steam Proton or Wine fallback)."""
    spec = get_game(config.active_game)
    paths = resolve_game_paths(config.install_path, config.proton_prefix, game_id=spec.id)
    if paths is None or not is_valid_game_dir(paths.install_dir, spec.id):
        raise F4SEError(f"{spec.display_name} install location is not configured or invalid.")

    loader_exe = find_case_insensitive(paths.install_dir, spec.se_loader_exe)
    if loader_exe is None or not loader_exe.is_file():
        raise F4SEError(f"{spec.se_name} is not installed yet. Install {spec.se_name} in Setup & Health first.")

    status = get_f4se_status(config)
    app_id = _detect_matching_steam_app_id(spec, paths)
    install_str = str(paths.install_dir).lower()
    prefix_str = str(paths.proton_prefix or "").lower()
    is_steam_install = (
        "steamapps" in install_str
        or any(f"compatdata/{aid}" in prefix_str for aid in spec.steam_app_ids)
        or status.get("steam_launcher_exists", False)
    )

    shim_auto_enabled = False
    if method in ("auto", "steam") and is_steam_install:
        is_flatpak_steam = (
            ".var/app/com.valvesoftware.steam" in install_str
            or ".var/app/com.valvesoftware.steam" in prefix_str
        )
        # Preserve zero-arg call for Fallout 4 so existing unittest patches on _find_steam_launch_cmd work
        if spec.id == DEFAULT_GAME_ID and not is_flatpak_steam:
            steam_cmd = _find_steam_launch_cmd()
        else:
            flatpak_hint = (
                paths.install_dir
                if ".var/app/com.valvesoftware.steam" in install_str
                else (paths.proton_prefix or paths.install_dir)
            )
            steam_cmd = _find_steam_launch_cmd(steam_app_id=app_id, install_dir=flatpak_hint)
        if steam_cmd is not None:
            if (
                spec.se_supports_launcher_shim
                and not status.get("steam_shim_active")
                and auto_enable_shim
                and status.get("steam_launcher_exists")
            ):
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
            msg = f"Launching {spec.display_name} via {spec.se_name} through Steam Proton."
            if shim_auto_enabled:
                msg = (
                    f"Enabled Steam Play shim (original launcher backed up) and launched "
                    f"{spec.display_name} via {spec.se_name}."
                )
            elif not spec.se_supports_launcher_shim:
                msg = (
                    f"Triggered Steam launch for {spec.display_name}. Ensure Steam Launch Options are set to: "
                    f"{steam_launch_option(spec)}"
                )
            elif not new_status.get("steam_shim_active"):
                msg = (
                    f"Triggered Steam launch (ensure Steam Launch Options point to {spec.se_loader_exe} "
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

    wine_bin = shutil.which("wine64") or shutil.which("wine")
    if wine_bin is None:
        raise F4SEError(
            f"Neither Steam nor Wine was found on PATH. Launch {spec.display_name} from Steam directly "
            f"(with Steam Launch Options set for {spec.se_loader_exe})."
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
        raise F4SEError(f"Failed to launch {spec.se_loader_exe} via Wine: {exc}") from exc

    return {
        "launched": True,
        "method": "wine",
        "command": " ".join(cmd),
        "shim_auto_enabled": False,
        "message": f"Launched {spec.se_loader_exe} via Wine.",
        "status": get_f4se_status(config),
    }
