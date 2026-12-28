"""Archive extraction, layout analysis, and mod staging for VaultLink."""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import tarfile
import zipfile
from pathlib import Path
from typing import Any

from .paths import find_case_insensitive

KNOWN_DATA_DIRS: set[str] = {
    "textures",
    "meshes",
    "materials",
    "geometries",
    "scripts",
    "sound",
    "music",
    "interface",
    "menus",
    "strings",
    "vis",
    "lodsettings",
    "distantlod",
    "terrain",
    "planetdata",
    "facegen",
    "programs",
    "config",
    "f4se",
    "skse",
    "nvse",
    "fose",
    "sfse",
    "mcm",
    "tools",
    "calientetools",
    "netscriptframework",
    "nemesis_engine",
    "seq",
    "video",
    "docs",
    "shadersfx",
    "grass",
    "misc",
}

KNOWN_DATA_EXTS: set[str] = {".esp", ".esm", ".esl", ".ba2", ".bsa"}
PLUGIN_EXTS: set[str] = {".esp", ".esm", ".esl"}
JUNK_NAMES: set[str] = {"__macosx", ".ds_store", "thumbs.db"}

ARCHIVE_TOOL_NAMES: tuple[str, ...] = ("7zzs", "7zz", "7z", "bsdtar", "unrar", "unar", "unzip")
MAX_EXTRACTED_BYTES: int = 25 * 1024 * 1024 * 1024  # 25 GiB decompression bomb limit
MAX_EXTRACTED_FILES: int = 150_000  # Max extracted file entries limit

_REPO_ROOT = Path(__file__).resolve().parent.parent


class ArchiveError(Exception):
    """Raised when an archive cannot be extracted or contains unsafe paths."""


def _find_archive_binary(name: str) -> str | None:
    """Locate an archive binary on PATH or user-space tool directories (SteamOS / .desktop safe)."""
    found = shutil.which(name)
    if found:
        return found
    home = Path.home()
    xdg_data = Path(os.environ.get("XDG_DATA_HOME") or (home / ".local" / "share")).expanduser()
    for directory in (
        _REPO_ROOT / "bin",
        xdg_data / "f04mm" / "bin",
        home / ".local" / "bin",
    ):
        cand = directory / name
        try:
            if cand.is_file() and os.access(cand, os.X_OK):
                return str(cand)
        except OSError:
            continue
    return None


def _is_unrar_free(unrar_path: str) -> bool:
    try:
        proc = subprocess.run(
            [unrar_path, "--version"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        out = f"{proc.stdout}\n{proc.stderr}".lower()
        return "unrar-free" in out or "freeware" not in out and "rarlab" not in out and "gnu" in out
    except (OSError, subprocess.SubprocessError):
        return False


def _sevenzip_supports_rar(bin_path: str) -> bool:
    """Return True if a 7z/7zz/7zzs binary supports RAR extraction (official 7zz/7zzs or Rar.so plugin)."""
    name = Path(bin_path).name.lower()
    if name in ("7zz", "7zzs"):
        return True
    try:
        proc = subprocess.run(
            [bin_path, "i"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        out = proc.stdout or ""
        return bool(any(line.strip().lower().endswith(" rar") or " rar5" in line.lower() or " rar " in line.lower() for line in out.splitlines()))
    except (OSError, subprocess.SubprocessError):
        return False


def detect_archive_tools() -> dict[str, Any]:
    """Locate CLI archive tools (including user-space 7zzs) and summarize format support."""
    tools: dict[str, Any] = {name: _find_archive_binary(name) for name in ARCHIVE_TOOL_NAMES}
    has_7zip_bin = bool(tools.get("7zzs") or tools.get("7zz") or tools.get("7z"))
    supports_7z = bool(has_7zip_bin or tools.get("bsdtar") or tools.get("unar"))
    sevenz_rar = False
    for k in ("7zzs", "7zz", "7z"):
        if tools.get(k) and _sevenzip_supports_rar(str(tools[k])):
            sevenz_rar = True
            break
    supports_rar = bool(tools.get("unrar") or sevenz_rar or tools.get("unar") or tools.get("bsdtar"))
    tools["supports_7z"] = supports_7z
    tools["supports_rar"] = supports_rar
    tools["has_full_rar"] = bool(tools.get("unrar") or sevenz_rar or tools.get("unar"))
    return tools


def _sniff_archive_format(archive_path: Path) -> str | None:
    """Identify ZIP, 7z, or RAR format by magic bytes (handles .fomod and misnamed archives)."""
    try:
        with archive_path.open("rb") as f:
            head = f.read(16)
    except OSError:
        return None
    if head.startswith((b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")):
        return "zip"
    if head.startswith(b"7z\xbc\xaf\x27\x1c"):
        return "7z"
    if head.startswith(b"Rar!\x1a\x07"):
        return "rar"
    return None


def normalize_rel_path(rel_path: str) -> str:
    """Normalize a relative mod path for Linux case-insensitive matching.

    Replaces backslashes with forward slashes, strips leading ``./`` and ``/``,
    collapses empty/``.`` segments, and returns a lowercased POSIX path.
    """
    cleaned = rel_path.replace("\\", "/").strip()
    while cleaned.startswith("./") or cleaned.startswith("/"):
        if cleaned.startswith("./"):
            cleaned = cleaned[2:]
        elif cleaned.startswith("/"):
            cleaned = cleaned[1:]
    parts = [p for p in cleaned.split("/") if p and p != "."]
    return "/".join(parts).lower()


def _split_safe_rel_parts(raw_path: str) -> list[str]:
    """Split an archive member path safely, rejecting path traversal."""
    normalized = raw_path.replace("\\", "/")
    parts: list[str] = []
    for part in normalized.split("/"):
        if not part or part == ".":
            continue
        if part == "..":
            raise ArchiveError(f"Unsafe path traversal entry in archive: {raw_path!r}")
        parts.append(part)
    return parts


def _extract_zip(
    archive_path: Path,
    dest_dir: Path,
    *,
    max_bytes: int = MAX_EXTRACTED_BYTES,
    max_files: int = MAX_EXTRACTED_FILES,
) -> None:
    """Extract a .zip archive using stdlib zipfile with strict Zip-Slip and zip-bomb protection."""
    dest_root = dest_dir.resolve()
    total_bytes = 0
    total_files = 0
    try:
        with zipfile.ZipFile(archive_path, "r") as zf:
            for info in zf.infolist():
                raw_name = info.filename
                if not raw_name:
                    continue

                # Skip symlink entries embedded in zip archives
                unix_mode = (info.external_attr >> 16) & 0o170000
                if unix_mode == stat.S_IFLNK:
                    continue

                parts = _split_safe_rel_parts(raw_name)
                if not parts:
                    continue

                target = dest_root.joinpath(*parts)
                try:
                    resolved_target = target.resolve()
                except OSError as exc:
                    raise ArchiveError(f"Invalid archive member path {raw_name!r}: {exc}") from exc

                if not resolved_target.is_relative_to(dest_root):
                    raise ArchiveError(f"Archive member escapes destination directory: {raw_name!r}")

                if info.is_dir() or raw_name.replace("\\", "/").endswith("/"):
                    resolved_target.mkdir(parents=True, exist_ok=True)
                    continue

                total_files += 1
                if total_files > max_files:
                    raise ArchiveError(
                        f"Archive '{archive_path.name}' exceeds maximum safe file count ({max_files} files)."
                    )

                resolved_target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info, "r") as src, resolved_target.open("wb") as dst:
                    while True:
                        chunk = src.read(65536)
                        if not chunk:
                            break
                        total_bytes += len(chunk)
                        if total_bytes > max_bytes:
                            raise ArchiveError(
                                f"Archive '{archive_path.name}' exceeds maximum safe extracted size ({max_bytes} bytes)."
                            )
                        dst.write(chunk)
    except ArchiveError:
        _clean_dir(dest_dir)
        raise
    except (zipfile.BadZipFile, OSError) as exc:
        raise ArchiveError(f"Failed to extract ZIP archive '{archive_path.name}': {exc}") from exc


def _extract_tar_stdlib(
    archive_path: Path,
    dest_dir: Path,
    *,
    max_bytes: int = MAX_EXTRACTED_BYTES,
    max_files: int = MAX_EXTRACTED_FILES,
) -> None:
    """Extract standard tar/tar.gz/tar.bz2/tar.xz archives safely with size/count caps."""
    dest_root = dest_dir.resolve()
    total_bytes = 0
    total_files = 0
    try:
        with tarfile.open(archive_path, "r:*") as tf:
            for member in tf.getmembers():
                if member.issym() or member.islnk() or member.isdev():
                    continue
                parts = _split_safe_rel_parts(member.name)
                if not parts:
                    continue
                target = dest_root.joinpath(*parts)
                resolved_target = target.resolve()
                if not resolved_target.is_relative_to(dest_root):
                    raise ArchiveError(f"Archive member escapes destination directory: {member.name!r}")
                if member.isdir():
                    resolved_target.mkdir(parents=True, exist_ok=True)
                elif member.isfile():
                    total_files += 1
                    if total_files > max_files:
                        raise ArchiveError(
                            f"Archive '{archive_path.name}' exceeds maximum safe file count ({max_files} files)."
                        )
                    resolved_target.parent.mkdir(parents=True, exist_ok=True)
                    src = tf.extractfile(member)
                    if src is not None:
                        with src, resolved_target.open("wb") as dst:
                            while True:
                                chunk = src.read(65536)
                                if not chunk:
                                    break
                                total_bytes += len(chunk)
                                if total_bytes > max_bytes:
                                    raise ArchiveError(
                                        f"Archive '{archive_path.name}' exceeds maximum safe extracted size ({max_bytes} bytes)."
                                    )
                                dst.write(chunk)
    except ArchiveError:
        _clean_dir(dest_dir)
        raise
    except (tarfile.TarError, OSError) as exc:
        raise ArchiveError(f"Failed to extract TAR archive '{archive_path.name}': {exc}") from exc


def _run_cli_tool(cmd: list[str], *, timeout: float = 1800.0) -> tuple[bool, str]:
    """Run an external extraction command non-interactively, returning (success, stderr_or_stdout)."""
    try:
        proc = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return False, f"extractor timed out after {int(timeout)}s (possibly password-protected or corrupt)"
    except OSError as exc:
        return False, str(exc)

    if proc.returncode == 0:
        return True, ""
    detail = (proc.stderr or proc.stdout or f"exit code {proc.returncode}").strip()
    return False, detail


def _sanitize_extracted_tree(
    dest_dir: Path,
    *,
    max_bytes: int = MAX_EXTRACTED_BYTES,
    max_files: int = MAX_EXTRACTED_FILES,
) -> None:
    """Verify no symlinks or files escape dest_dir and enforce extracted size/file-count caps."""
    dest_root = dest_dir.resolve()
    total_bytes = 0
    total_files = 0
    for root, dirs, files in os.walk(dest_root, topdown=True, followlinks=False):
        root_path = Path(root)

        # Inspect directory entries first so os.walk does not traverse unsafe symlinks
        safe_dirs: list[str] = []
        for dname in dirs:
            entry = root_path / dname
            if entry.is_symlink():
                try:
                    link_target = os.readlink(entry)
                    resolved = entry.resolve()
                    is_safe = not os.path.isabs(link_target) and resolved.is_relative_to(dest_root)
                except OSError:
                    is_safe = False
                if not is_safe:
                    try:
                        entry.unlink()
                    except OSError:
                        pass
                # Never walk through symlinked directories
                continue

            try:
                resolved = entry.resolve()
            except OSError as exc:
                raise ArchiveError(f"Unsafe directory in extracted archive: {entry}") from exc
            if not resolved.is_relative_to(dest_root):
                raise ArchiveError(f"Extracted directory escapes destination: {entry}")
            safe_dirs.append(dname)
        dirs[:] = safe_dirs

        for fname in files:
            entry = root_path / fname
            if entry.is_symlink():
                try:
                    link_target = os.readlink(entry)
                    resolved = entry.resolve()
                    is_safe = (
                        not os.path.isabs(link_target)
                        and resolved.exists()
                        and resolved.is_relative_to(dest_root)
                    )
                except OSError:
                    is_safe = False
                if not is_safe:
                    try:
                        entry.unlink()
                    except OSError:
                        pass
                continue

            try:
                resolved = entry.resolve()
            except OSError as exc:
                raise ArchiveError(f"Unsafe file in extracted archive: {entry}") from exc
            if not resolved.is_relative_to(dest_root):
                try:
                    entry.unlink()
                except OSError:
                    pass
                raise ArchiveError(f"Extracted file escapes destination: {entry}")
            total_files += 1
            if total_files > max_files:
                _clean_dir(dest_dir)
                raise ArchiveError(f"Extracted archive exceeds maximum safe file count ({max_files} files).")
            try:
                total_bytes += entry.stat().st_size
            except OSError:
                pass
            if total_bytes > max_bytes:
                _clean_dir(dest_dir)
                raise ArchiveError(f"Extracted archive exceeds maximum safe size ({max_bytes} bytes).")


def _clean_dir(dest_dir: Path) -> None:
    if dest_dir.exists():
        shutil.rmtree(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)


def extract_archive(archive_path: Path, dest_dir: Path) -> Path:
    """Extract an archive cleanly into `dest_dir` with path traversal protection."""
    archive_path = Path(archive_path)
    dest_dir = Path(dest_dir)

    if not archive_path.is_file():
        raise ArchiveError(f"Archive file not found: {archive_path}")

    _clean_dir(dest_dir)

    name_lower = archive_path.name.lower()
    tools = detect_archive_tools()
    sniffed = _sniff_archive_format(archive_path)

    # Determine effective format: magic bytes override .fomod or misnamed extensions
    tar_suffixes = (".tar", ".tar.gz", ".tgz", ".tar.xz", ".tar.bz2", ".tar.zst")
    is_tar_ext = any(name_lower.endswith(sfx) for sfx in tar_suffixes)
    if sniffed in ("zip", "7z", "rar"):
        fmt = sniffed
    elif name_lower.endswith(".zip"):
        fmt = "zip"
    elif name_lower.endswith(".7z"):
        fmt = "7z"
    elif name_lower.endswith(".rar"):
        fmt = "rar"
    elif is_tar_ext:
        fmt = "tar"
    elif name_lower.endswith(".fomod"):
        fmt = "zip"
    else:
        fmt = ""

    # 1. ZIP archives: prefer stdlib zipfile, fall back to CLI tools on unsupported codecs (e.g. Deflate64)
    if fmt == "zip":
        try:
            _extract_zip(archive_path, dest_dir)
            return dest_dir
        except NotImplementedError:
            # Unsupported compression codec in stdlib zipfile; try CLI fallbacks
            _clean_dir(dest_dir)
            attempts: list[tuple[str, list[str]]] = []
            for key in ("7zzs", "7zz", "7z"):
                if tools.get(key):
                    attempts.append((key, [str(tools[key]), "x", "-y", "-p", f"-o{dest_dir}", str(archive_path)]))
            if tools.get("bsdtar"):
                attempts.append(("bsdtar", [str(tools["bsdtar"]), "-xf", str(archive_path), "-C", str(dest_dir)]))
            if tools.get("unzip"):
                attempts.append(("unzip", [str(tools["unzip"]), "-oq", str(archive_path), "-d", str(dest_dir)]))
            if not attempts:
                raise ArchiveError(
                    f"ZIP archive '{archive_path.name}' uses an unsupported compression method and no CLI "
                    "extractor (7zzs, 7zz, 7z, bsdtar, unzip) was found. Install 7zip/p7zip-full or libarchive-tools."
                )
            errors: list[str] = []
            for tool_name, cmd in attempts:
                _clean_dir(dest_dir)
                ok, err = _run_cli_tool(cmd)
                if ok:
                    _sanitize_extracted_tree(dest_dir)
                    return dest_dir
                errors.append(f"{tool_name}: {err}")
            raise ArchiveError(f"Failed to extract ZIP archive '{archive_path.name}': {'; '.join(errors)}")

    # 2. 7-Zip archives
    if fmt == "7z":
        attempts = []
        for key in ("7zzs", "7zz", "7z"):
            if tools.get(key):
                attempts.append((key, [str(tools[key]), "x", "-y", "-p", f"-o{dest_dir}", str(archive_path)]))
        if tools.get("bsdtar"):
            attempts.append(("bsdtar", [str(tools["bsdtar"]), "-xf", str(archive_path), "-C", str(dest_dir)]))
        if tools.get("unar"):
            attempts.append(("unar", [str(tools["unar"]), "-f", "-q", "-o", str(dest_dir), str(archive_path)]))

        if not attempts:
            raise ArchiveError(
                "Cannot extract .7z archive: no extractor found. "
                "On Linux Mint/Ubuntu run 'sudo apt install p7zip-full unrar' (or '7zip unrar'). "
                "On SteamOS/immutable Linux, place the static 7zzs binary in ~/.local/share/f04mm/bin/ or install bsdtar."
            )

        errors = []
        for tool_name, cmd in attempts:
            _clean_dir(dest_dir)
            ok, err = _run_cli_tool(cmd)
            if ok:
                _sanitize_extracted_tree(dest_dir)
                return dest_dir
            errors.append(f"{tool_name}: {err}")
        raise ArchiveError(f"Failed to extract .7z archive '{archive_path.name}': {'; '.join(errors)}")

    # 3. RAR archives
    if fmt == "rar":
        attempts = []
        if tools.get("unrar"):
            unrar_bin = str(tools["unrar"])
            dest_arg = str(dest_dir).rstrip(os.sep) + os.sep
            if _is_unrar_free(unrar_bin):
                attempts.append(("unrar-free", [unrar_bin, "-x", "-f", str(archive_path), dest_arg]))
            else:
                attempts.append(("unrar", [unrar_bin, "x", "-o+", "-y", "-p-", str(archive_path), dest_arg]))
                attempts.append(("unrar-free-fallback", [unrar_bin, "-x", "-f", str(archive_path), dest_arg]))
        for key in ("7zzs", "7zz", "7z"):
            if tools.get(key):
                attempts.append((key, [str(tools[key]), "x", "-y", "-p", f"-o{dest_dir}", str(archive_path)]))
        if tools.get("unar"):
            attempts.append(("unar", [str(tools["unar"]), "-f", "-q", "-o", str(dest_dir), str(archive_path)]))
        if tools.get("bsdtar"):
            attempts.append(("bsdtar", [str(tools["bsdtar"]), "-xf", str(archive_path), "-C", str(dest_dir)]))

        if not attempts:
            raise ArchiveError(
                "Cannot extract .rar archive: no extractor found. "
                "On Linux Mint/Ubuntu run 'sudo apt install unrar p7zip-full'. "
                "On SteamOS/immutable Linux, place the official static 7zzs binary in ~/.local/share/f04mm/bin/."
            )

        errors = []
        for tool_name, cmd in attempts:
            _clean_dir(dest_dir)
            ok, err = _run_cli_tool(cmd)
            if ok:
                _sanitize_extracted_tree(dest_dir)
                return dest_dir
            errors.append(f"{tool_name}: {err}")
        raise ArchiveError(f"Failed to extract .rar archive '{archive_path.name}': {'; '.join(errors)}")

    # 4. TAR family (.tar, .tar.gz, .tgz, .tar.xz, .tar.bz2, .tar.zst)
    if fmt == "tar":
        errors = []
        if tools.get("bsdtar"):
            ok, err = _run_cli_tool([str(tools["bsdtar"]), "-xf", str(archive_path), "-C", str(dest_dir)])
            if ok:
                _sanitize_extracted_tree(dest_dir)
                return dest_dir
            errors.append(f"bsdtar: {err}")

        # Stdlib tarfile handles .tar, .tar.gz, .tgz, .tar.xz, .tar.bz2
        if not name_lower.endswith(".tar.zst"):
            try:
                _clean_dir(dest_dir)
                _extract_tar_stdlib(archive_path, dest_dir)
                return dest_dir
            except ArchiveError as exc:
                errors.append(f"tarfile: {exc}")

        # 7z/7zz handles plain .tar directly (and compressed tar if single-layer)
        if name_lower.endswith(".tar"):
            for key in ("7zzs", "7zz", "7z"):
                if tools.get(key):
                    _clean_dir(dest_dir)
                    ok, err = _run_cli_tool([str(tools[key]), "x", "-y", "-p", f"-o{dest_dir}", str(archive_path)])
                    if ok:
                        _sanitize_extracted_tree(dest_dir)
                        return dest_dir
                    errors.append(f"{key}: {err}")

        if not errors:
            raise ArchiveError(
                f"Cannot extract '{archive_path.name}': install bsdtar (libarchive-tools / libarchive) "
                "to extract .tar.zst archives."
            )
        raise ArchiveError(f"Failed to extract archive '{archive_path.name}': {'; '.join(errors)}")

    raise ArchiveError(
        f"Unsupported archive format for '{archive_path.name}'. "
        "Supported formats: .zip, .7z, .rar, .fomod, .tar, .tar.gz, .tgz, .tar.xz, .tar.bz2, .tar.zst."
    )


def _is_junk_name(name: str) -> bool:
    return name.lower() in JUNK_NAMES


def _non_junk_children(directory: Path) -> list[Path]:
    if not directory.is_dir():
        return []
    return sorted(
        [child for child in directory.iterdir() if not _is_junk_name(child.name)],
        key=lambda p: p.name.lower(),
    )


def _has_fomod_config(directory: Path) -> bool:
    fomod_dir = find_case_insensitive(directory, "fomod")
    if fomod_dir is None or not fomod_dir.is_dir():
        return False
    cfg = find_case_insensitive(fomod_dir, "ModuleConfig.xml")
    return cfg is not None and cfg.is_file()


def _find_fomod_root(extract_dir: Path, max_depth: int = 2) -> Path | None:
    cur = extract_dir
    for depth in range(max_depth + 1):
        if _has_fomod_config(cur):
            return cur
        if depth == max_depth:
            break
        children = _non_junk_children(cur)
        if len(children) == 1 and children[0].is_dir():
            cur = children[0]
        else:
            break
    return None


def _has_data_markers(directory: Path) -> bool:
    for child in _non_junk_children(directory):
        if child.is_dir() and child.name.lower() in KNOWN_DATA_DIRS:
            return True
        if child.is_file() and child.suffix.lower() in KNOWN_DATA_EXTS:
            return True
    return False


def _find_content_root(extract_dir: Path) -> Path:
    """Locate the best Fallout 4 `Data` content root inside an extracted archive."""
    cur = extract_dir

    # Check for a `Data` directory at root or inside a single wrapper directory
    data_direct = find_case_insensitive(cur, "Data")
    if data_direct is not None and data_direct.is_dir():
        return data_direct

    children = _non_junk_children(cur)
    if len(children) == 1 and children[0].is_dir():
        nested_data = find_case_insensitive(children[0], "Data")
        if nested_data is not None and nested_data.is_dir():
            return nested_data

    # Otherwise unwrap single-child wrapper folders until hitting data markers or multiple entries
    for _ in range(8):
        if _has_data_markers(cur):
            return cur
        data_here = find_case_insensitive(cur, "Data")
        if data_here is not None and data_here.is_dir():
            return data_here
        children = _non_junk_children(cur)
        if len(children) == 1 and children[0].is_dir() and children[0].name.lower() != "fomod":
            cur = children[0]
        else:
            break
    return cur


def analyze_extracted_layout(extract_dir: Path) -> dict[str, Any]:
    """Inspect an extracted mod archive for FOMOD metadata, content root, and plugins."""
    extract_dir = Path(extract_dir)
    fomod_root = _find_fomod_root(extract_dir, max_depth=2)
    content_root = _find_content_root(extract_dir)

    all_files: list[str] = []
    detected_plugins_seen: set[str] = set()
    detected_plugins: list[str] = []

    scan_root = content_root
    if scan_root.is_dir():
        for root, dirs, files in os.walk(scan_root, topdown=True, followlinks=False):
            root_path = Path(root)
            rel_dir = root_path.relative_to(scan_root)
            is_top = len(rel_dir.parts) == 0

            # Filter out junk directories and top-level fomod directory
            dirs[:] = sorted(
                d
                for d in dirs
                if not _is_junk_name(d) and not (is_top and d.lower() == "fomod")
            )
            for fname in sorted(files):
                if _is_junk_name(fname):
                    continue
                fpath = root_path / fname
                rel_posix = fpath.relative_to(scan_root).as_posix()
                all_files.append(rel_posix)
                if fpath.suffix.lower() in PLUGIN_EXTS:
                    key = fname.lower()
                    if key not in detected_plugins_seen:
                        detected_plugins_seen.add(key)
                        detected_plugins.append(fname)

    all_files.sort()
    detected_plugins.sort(key=str.lower)

    return {
        "has_fomod": fomod_root is not None,
        "fomod_root": str(fomod_root) if fomod_root is not None else None,
        "content_root": str(content_root),
        "detected_plugins": detected_plugins,
        "file_count": len(all_files),
        "preview_files": all_files[:50],
    }


def resolve_staged_target(
    staging_dir: Path,
    rel_parts: list[str],
    normalize_case: bool = True,
) -> tuple[Path, str]:
    """Compute target path inside `staging_dir` for `rel_parts` without case collisions.

    When `normalize_case` is True, top-level Bethesda folder names (e.g. ``Textures``,
    ``Meshes``) are lowercased, while preserving original casing for plugin/archive
    files (``.esp``, ``.esm``, ``.esl``, ``.ba2``) and other filenames. Existing
    directories inside `staging_dir` are matched case-insensitively to prevent
    duplicate folders within the same staged mod.
    """
    if not rel_parts:
        raise ArchiveError("Empty relative path for staging.")

    parts = list(rel_parts)
    if normalize_case and len(parts) >= 2 and parts[0].lower() in KNOWN_DATA_DIRS:
        parts[0] = parts[0].lower()

    cur = staging_dir
    actual_parts: list[str] = []
    for seg in parts[:-1]:
        existing = find_case_insensitive(cur, seg)
        if existing is not None and existing.is_dir():
            cur = existing
            actual_parts.append(existing.name)
        else:
            cur = cur / seg
            actual_parts.append(seg)

    fname = parts[-1]
    existing_file = find_case_insensitive(cur, fname)
    if existing_file is not None and existing_file.is_file() and existing_file.name != fname:
        # Remove differently-cased duplicate inside the same mod before overwriting
        try:
            existing_file.unlink()
        except OSError:
            pass

    target = cur / fname
    actual_parts.append(fname)
    return target, "/".join(actual_parts)


def stage_directory(
    source_root: Path,
    staging_dir: Path,
    normalize_case: bool = True,
) -> list[tuple[str, str, int]]:
    """Copy mod content from `source_root` into `staging_dir`.

    Skips ``fomod/``, ``__MACOSX/``, ``.DS_Store``, and ``Thumbs.db``.
    Returns a sorted list of ``(rel_path, norm_path, size)`` tuples.
    """
    source_root = Path(source_root)
    staging_dir = Path(staging_dir)

    if not source_root.is_dir():
        raise ArchiveError(f"Source directory does not exist: {source_root}")

    if staging_dir.exists() and staging_dir.resolve() != source_root.resolve():
        shutil.rmtree(staging_dir)
    staging_dir.mkdir(parents=True, exist_ok=True)

    staged: dict[str, tuple[str, str, int]] = {}

    for root, dirs, files in os.walk(source_root, topdown=True, followlinks=False):
        root_path = Path(root)
        rel_dir = root_path.relative_to(source_root)
        is_top = len(rel_dir.parts) == 0

        dirs[:] = sorted(
            d
            for d in dirs
            if not _is_junk_name(d) and not (is_top and d.lower() == "fomod")
        )

        for fname in sorted(files):
            if _is_junk_name(fname):
                continue
            src_file = root_path / fname
            if src_file.is_symlink() or not src_file.is_file():
                continue

            rel_parts = list(rel_dir.parts) + [fname]
            dest_file, rel_posix = resolve_staged_target(
                staging_dir, rel_parts, normalize_case=normalize_case
            )
            dest_file.parent.mkdir(parents=True, exist_ok=True)
            _link_or_copy_file(src_file, dest_file)
            size = dest_file.stat().st_size
            norm = normalize_rel_path(rel_posix)
            staged[norm] = (rel_posix, norm, size)

    return sorted(staged.values(), key=lambda item: item[1])


def _link_or_copy_file(src_file: Path, dest_file: Path) -> None:
    """Hardlink on same filesystem (saves 3x peak disk usage on Steam Deck), falling back to copy2."""
    try:
        if dest_file.exists() or dest_file.is_symlink():
            dest_file.unlink()
        os.link(str(src_file), str(dest_file))
    except OSError:
        shutil.copy2(src_file, dest_file)
