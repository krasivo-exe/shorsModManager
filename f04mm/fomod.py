"""Pure-stdlib Bethesda FOMOD ModuleConfig.xml parser and installer."""

from __future__ import annotations

import os
import re
import shutil
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

from .archive import JUNK_NAMES, normalize_rel_path, resolve_staged_target
from .paths import find_case_insensitive, resolve_ci_subpath


class FomodError(Exception):
    """Raised when a FOMOD installer cannot be parsed or executed."""


_XML_DECL_RE = re.compile(r"^\s*<\?xml\b[^>]*\?>", re.IGNORECASE)
_XML_UNSAFE_DTD_RE = re.compile(r"<!\s*(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)
_MAX_FOMOD_XML_BYTES = 16 * 1024 * 1024  # 16 MiB safety cap
_BOOL_TRUE = {"true", "1", "yes"}


def _decode_xml_bytes(raw: bytes) -> str:
    """Decode XML bytes supporting UTF-8, UTF-8-BOM, UTF-16LE, UTF-16BE, and Latin-1."""
    text: str | None = None

    if raw.startswith(b"\xff\xfe"):
        text = raw.decode("utf-16-le", errors="strict").lstrip("\ufeff")
    elif raw.startswith(b"\xfe\xff"):
        text = raw.decode("utf-16-be", errors="strict").lstrip("\ufeff")
    elif raw.startswith(b"\xef\xbb\xbf"):
        text = raw.decode("utf-8-sig", errors="strict")
    elif b"\x00" in raw[:200]:
        # UTF-16 without BOM heuristic
        for enc in ("utf-16-le", "utf-16-be"):
            try:
                candidate = raw.decode(enc, errors="strict").lstrip("\ufeff")
                if "<" in candidate and ">" in candidate:
                    text = candidate
                    break
            except UnicodeDecodeError:
                continue

    if text is None:
        for enc in ("utf-8", "utf-8-sig", "latin-1"):
            try:
                text = raw.decode(enc, errors="strict").lstrip("\ufeff")
                break
            except UnicodeDecodeError:
                continue

    if text is None:
        text = raw.decode("latin-1", errors="replace").lstrip("\ufeff")

    # Strip any XML declaration encoding attribute so ET.fromstring (which parses
    # str as UTF-8) does not reject encoding="utf-16" or encoding="iso-8859-1".
    text = text.lstrip("\ufeff \t\r\n")
    text = _XML_DECL_RE.sub("", text, count=1).lstrip()
    return text


def _parse_xml_file(xml_path: Path) -> ET.Element:
    """Read and parse an XML file robustly across encodings with DTD/entity expansion guards."""
    try:
        st_size = xml_path.stat().st_size
        if st_size > _MAX_FOMOD_XML_BYTES:
            raise FomodError(f"FOMOD XML '{xml_path.name}' exceeds maximum safe size ({_MAX_FOMOD_XML_BYTES} bytes).")
        raw = xml_path.read_bytes()
    except FomodError:
        raise
    except OSError as exc:
        raise FomodError(f"Failed to read XML file '{xml_path}': {exc}") from exc

    text = _decode_xml_bytes(raw)
    if _XML_UNSAFE_DTD_RE.search(text):
        raise FomodError(
            f"Rejected unsafe XML DTD/ENTITY declaration in '{xml_path.name}'."
        )
    try:
        return ET.fromstring(text)
    except ET.ParseError as exc:
        # Retry after stripping illegal control characters occasionally present in mod XMLs
        cleaned = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", text)
        try:
            return ET.fromstring(cleaned)
        except ET.ParseError:
            raise FomodError(f"Malformed FOMOD XML in '{xml_path.name}': {exc}") from exc


def _local_tag(elem: ET.Element) -> str:
    tag = elem.tag
    if not isinstance(tag, str):
        return ""
    if "}" in tag:
        tag = tag.split("}", 1)[1]
    return tag.lower()


def _find_child(elem: ET.Element, name: str) -> ET.Element | None:
    target = name.lower()
    for child in elem:
        if _local_tag(child) == target:
            return child
    return None


def _findall_children(elem: ET.Element, name: str) -> list[ET.Element]:
    target = name.lower()
    return [child for child in elem if _local_tag(child) == target]


def _get_attr(elem: ET.Element, name: str, default: str = "") -> str:
    if name in elem.attrib:
        return elem.attrib[name]
    target = name.lower()
    for k, v in elem.attrib.items():
        key_local = k.split("}", 1)[-1].lower()
        if key_local == target:
            return v
    return default


def _parse_bool(val: str, default: bool = False) -> bool:
    if not val:
        return default
    return val.strip().lower() in _BOOL_TRUE


def _parse_int(val: str, default: int = 0) -> int:
    try:
        return int(val.strip())
    except (ValueError, AttributeError):
        return default


def _clean_fomod_path(raw: str) -> str:
    """Normalize Windows slashes and trim outer whitespace while preserving trailing slash intent."""
    cleaned = raw.strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    cleaned = cleaned.lstrip("/")
    return cleaned


def _parse_file_entries(files_elem: ET.Element | None) -> list[dict[str, Any]]:
    """Parse <file> and <folder> entries inside a <files> or <requiredInstallFiles> element."""
    if files_elem is None:
        return []
    entries: list[dict[str, Any]] = []
    for child in files_elem:
        tag = _local_tag(child)
        if tag not in ("file", "folder"):
            continue
        source = _clean_fomod_path(_get_attr(child, "source", ""))
        raw_dest = _get_attr(child, "destination", "")
        dest_trailing_slash = raw_dest.replace("\\", "/").endswith("/")
        dest = _clean_fomod_path(raw_dest).rstrip("/")
        if dest == ".":
            dest = ""
        entries.append(
            {
                "kind": tag,
                "source": source,
                "destination": dest,
                "destination_is_dir": dest_trailing_slash,
                "priority": _parse_int(_get_attr(child, "priority", "0"), 0),
                "always_install": _parse_bool(_get_attr(child, "alwaysInstall", "false")),
                "install_if_usable": _parse_bool(_get_attr(child, "installIfUsable", "false")),
            }
        )
    return entries


def _parse_type_descriptor(plugin_elem: ET.Element) -> str:
    """Extract plugin typeDescriptor: Optional | Recommended | Required | NotUsable | CouldBeUsable."""
    td = _find_child(plugin_elem, "typeDescriptor")
    if td is None:
        return "Optional"
    t = _find_child(td, "type")
    if t is not None:
        name = _get_attr(t, "name", "Optional").strip()
        if name:
            return name
    dep_type = _find_child(td, "dependencyType")
    if dep_type is not None:
        default_t = _find_child(dep_type, "defaultType")
        if default_t is not None:
            name = _get_attr(default_t, "name", "Optional").strip()
            if name:
                return name
    return "Optional"


def _parse_dependencies(dep_elem: ET.Element | None) -> dict[str, Any]:
    """Parse <dependencies operator='And|Or'> recursively."""
    if dep_elem is None:
        return {"operator": "And", "flags": [], "nested": []}

    operator = _get_attr(dep_elem, "operator", "And").strip() or "And"
    flags: list[dict[str, str]] = []
    nested: list[dict[str, Any]] = []

    for child in dep_elem:
        tag = _local_tag(child)
        if tag == "flagdependency":
            flags.append(
                {
                    "flag": _get_attr(child, "flag", ""),
                    "value": _get_attr(child, "value", ""),
                }
            )
        elif tag == "dependencies":
            nested.append(_parse_dependencies(child))

    return {
        "operator": operator,
        "flags": flags,
        "nested": nested,
    }


def _resolve_fomod_image(fomod_root: Path, raw_image_path: str) -> str:
    """Resolve an image path relative to `fomod_root` case-insensitively on Linux."""
    cleaned = _clean_fomod_path(raw_image_path).rstrip("/")
    if not cleaned:
        return ""
    parts = [p for p in cleaned.split("/") if p and p != "."]
    if not parts or ".." in parts:
        return ""
    resolved = resolve_ci_subpath(fomod_root, *parts)
    try:
        if resolved.is_file() and resolved.resolve().is_relative_to(fomod_root.resolve()):
            return resolved.relative_to(fomod_root).as_posix()
    except OSError:
        pass
    return "/".join(parts)


def _apply_fomod_order(items: list[dict[str, Any]], order_attr: str) -> list[dict[str, Any]]:
    order = order_attr.strip().lower()
    if order == "ascending":
        return sorted(items, key=lambda x: str(x.get("name", "")).lower())
    if order == "descending":
        return sorted(items, key=lambda x: str(x.get("name", "")).lower(), reverse=True)
    return items


def _read_info_xml_name(fomod_dir: Path) -> str:
    info_path = find_case_insensitive(fomod_dir, "info.xml")
    if info_path is None or not info_path.is_file():
        return ""
    try:
        root = _parse_xml_file(info_path)
    except FomodError:
        return ""
    name_elem = _find_child(root, "Name")
    if name_elem is not None and name_elem.text:
        return name_elem.text.strip()
    return ""


def _apply_default_selections(group_type: str, plugins: list[dict[str, Any]]) -> None:
    """Set sensible `default_selected` flags according to FOMOD group type and descriptors."""
    gtype = group_type.strip()
    for p in plugins:
        td = p["type_descriptor"]
        if td == "NotUsable":
            p["default_selected"] = False
        elif gtype == "SelectAll":
            p["default_selected"] = True
        elif td in ("Required", "Recommended"):
            p["default_selected"] = True
        else:
            p["default_selected"] = False

    if gtype in ("SelectExactlyOne", "SelectAtMostOne"):
        selected_indices = [i for i, p in enumerate(plugins) if p["default_selected"]]
        if len(selected_indices) > 1:
            keep = selected_indices[0]
            for i in selected_indices[1:]:
                plugins[i]["default_selected"] = False
            plugins[keep]["default_selected"] = True
        elif not selected_indices and gtype == "SelectExactlyOne":
            for p in plugins:
                if p["type_descriptor"] != "NotUsable":
                    p["default_selected"] = True
                    break
    elif gtype == "SelectAtLeastOne":
        if not any(p["default_selected"] for p in plugins):
            for p in plugins:
                if p["type_descriptor"] != "NotUsable":
                    p["default_selected"] = True
                    break


def parse_fomod(fomod_root: Path) -> dict[str, Any]:
    """Parse `fomod/ModuleConfig.xml` inside `fomod_root` into a JSON-serializable dict."""
    fomod_root = Path(fomod_root)
    fomod_dir = find_case_insensitive(fomod_root, "fomod")
    if fomod_dir is None or not fomod_dir.is_dir():
        raise FomodError(f"No 'fomod' directory found inside '{fomod_root}'.")

    config_path = find_case_insensitive(fomod_dir, "ModuleConfig.xml")
    if config_path is None or not config_path.is_file():
        raise FomodError(f"No 'ModuleConfig.xml' found inside '{fomod_dir}'.")

    root = _parse_xml_file(config_path)

    # Module name (fall back to fomod/info.xml then folder name)
    module_name = ""
    name_elem = _find_child(root, "moduleName")
    if name_elem is not None and name_elem.text:
        module_name = name_elem.text.strip()
    if not module_name:
        module_name = _read_info_xml_name(fomod_dir) or fomod_root.name

    required_files = _parse_file_entries(_find_child(root, "requiredInstallFiles"))

    steps: list[dict[str, Any]] = []
    install_steps_elem = _find_child(root, "installSteps")
    if install_steps_elem is not None:
        steps_order = _get_attr(install_steps_elem, "order", "Explicit")
        for step_elem in _findall_children(install_steps_elem, "installStep"):
            step_name = _get_attr(step_elem, "name", "Install Step").strip() or "Install Step"
            groups: list[dict[str, Any]] = []
            groups_elem = _find_child(step_elem, "optionalFileGroups")
            if groups_elem is not None:
                groups_order = _get_attr(groups_elem, "order", "Explicit")
                for group_elem in _findall_children(groups_elem, "group"):
                    group_name = _get_attr(group_elem, "name", "Options").strip() or "Options"
                    group_type = _get_attr(group_elem, "type", "SelectAny").strip() or "SelectAny"
                    plugins: list[dict[str, Any]] = []
                    plugins_elem = _find_child(group_elem, "plugins")
                    if plugins_elem is not None:
                        plugins_order = _get_attr(plugins_elem, "order", "Explicit")
                        for plugin_elem in _findall_children(plugins_elem, "plugin"):
                            plugin_name = _get_attr(plugin_elem, "name", "Option").strip() or "Option"
                            desc_elem = _find_child(plugin_elem, "description")
                            description = (desc_elem.text or "").strip() if desc_elem is not None else ""
                            img_elem = _find_child(plugin_elem, "image")
                            raw_img = _get_attr(img_elem, "path", "") if img_elem is not None else ""
                            image_rel = _resolve_fomod_image(fomod_root, raw_img)
                            type_desc = _parse_type_descriptor(plugin_elem)
                            p_files = _parse_file_entries(_find_child(plugin_elem, "files"))

                            flags: dict[str, str] = {}
                            cf_elem = _find_child(plugin_elem, "conditionFlags")
                            if cf_elem is not None:
                                for flag_elem in _findall_children(cf_elem, "flag"):
                                    fname = _get_attr(flag_elem, "name", "").strip()
                                    if fname:
                                        flags[fname] = (flag_elem.text or "").strip()

                            plugins.append(
                                {
                                    "name": plugin_name,
                                    "description": description,
                                    "image": image_rel,
                                    "type_descriptor": type_desc,
                                    "default_selected": False,
                                    "files": p_files,
                                    "flags": flags,
                                }
                            )
                        plugins = _apply_fomod_order(plugins, plugins_order)
                    _apply_default_selections(group_type, plugins)
                    groups.append(
                        {
                            "name": group_name,
                            "type": group_type,
                            "plugins": plugins,
                        }
                    )
                groups = _apply_fomod_order(groups, groups_order)
            steps.append(
                {
                    "name": step_name,
                    "groups": groups,
                }
            )
        steps = _apply_fomod_order(steps, steps_order)

    conditional_installs: list[dict[str, Any]] = []
    cfi_elem = _find_child(root, "conditionalFileInstalls")
    if cfi_elem is not None:
        patterns_elem = _find_child(cfi_elem, "patterns")
        if patterns_elem is not None:
            for pattern_elem in _findall_children(patterns_elem, "pattern"):
                deps = _parse_dependencies(_find_child(pattern_elem, "dependencies"))
                p_files = _parse_file_entries(_find_child(pattern_elem, "files"))
                conditional_installs.append(
                    {
                        "dependencies": deps,
                        "files": p_files,
                    }
                )

    return {
        "module_name": module_name,
        "fomod_root": str(fomod_root),
        "required_files": required_files,
        "steps": steps,
        "conditional_installs": conditional_installs,
    }


def _eval_dependencies(deps: dict[str, Any], active_flags: dict[str, str]) -> bool:
    """Evaluate parsed <dependencies> against collected condition flags."""
    operator = str(deps.get("operator", "And")).strip().lower()
    results: list[bool] = []

    for fdep in deps.get("flags", []):
        flag_name = fdep.get("flag", "")
        expected = fdep.get("value", "")
        actual = active_flags.get(flag_name, "")
        results.append(actual == expected)

    for sub in deps.get("nested", []):
        results.append(_eval_dependencies(sub, active_flags))

    if not results:
        return True
    if operator == "or":
        return any(results)
    return all(results)


def _extract_selected_indices(
    selections: dict[str, Any] | list[Any] | None,
    step_idx: int,
    group_idx: int,
    group: dict[str, Any],
) -> set[int]:
    """Resolve selected plugin indices for (step_idx, group_idx) from dict or list selections."""
    raw: Any = None
    found = False

    if isinstance(selections, dict):
        key = f"{step_idx}:{group_idx}"
        if key in selections:
            raw = selections[key]
            found = True
        elif (step_idx, group_idx) in selections:
            raw = selections[(step_idx, group_idx)]
            found = True
    elif isinstance(selections, list):
        if step_idx < len(selections):
            step_sel = selections[step_idx]
            if isinstance(step_sel, list):
                if group_idx < len(step_sel) and isinstance(step_sel[group_idx], (list, tuple, set)):
                    raw = step_sel[group_idx]
                    found = True
                elif len(group.get("plugins", [])) > 0 and all(isinstance(x, int) for x in step_sel):
                    # Flat list-of-lists where each entry corresponds to a single group per step
                    if group_idx == 0:
                        raw = step_sel
                        found = True

    if not found:
        return {
            idx
            for idx, plugin in enumerate(group.get("plugins", []))
            if plugin.get("default_selected")
        }

    if isinstance(raw, int):
        return {raw}
    if isinstance(raw, (list, tuple, set)):
        result: set[int] = set()
        for item in raw:
            try:
                result.add(int(item))
            except (TypeError, ValueError):
                continue
        return result
    return set()


def _strip_leading_data_prefix(parts: list[str]) -> list[str]:
    """Strip a leading `Data` segment (case-insensitive) from FOMOD destinations."""
    if parts and parts[0].lower() == "data":
        return parts[1:]
    return parts


def _resolve_fomod_source(fomod_root: Path, source_rel: str) -> Path | None:
    """Resolve a FOMOD source path case-insensitively inside `fomod_root` safely."""
    cleaned = _clean_fomod_path(source_rel).rstrip("/")
    if not cleaned:
        return fomod_root
    parts = [p for p in cleaned.split("/") if p and p != "."]
    if ".." in parts:
        raise FomodError(f"Unsafe FOMOD source path: {source_rel!r}")
    candidate = resolve_ci_subpath(fomod_root, *parts)
    try:
        if not candidate.resolve().is_relative_to(fomod_root.resolve()):
            raise FomodError(f"FOMOD source path escapes installer root: {source_rel!r}")
    except OSError:
        return None
    return candidate if candidate.exists() else None


def _copy_single_file(
    src_file: Path,
    dest_parts: list[str],
    staging_dir: Path,
    normalize_case: bool,
    staged: dict[str, tuple[str, str, int]],
) -> None:
    if not dest_parts:
        return
    if ".." in dest_parts:
        raise FomodError(f"Unsafe FOMOD destination path: {'/'.join(dest_parts)!r}")
    if any(p.lower() in JUNK_NAMES for p in dest_parts):
        return

    dest_file, rel_posix = resolve_staged_target(
        staging_dir, dest_parts, normalize_case=normalize_case
    )
    dest_file.parent.mkdir(parents=True, exist_ok=True)
    try:
        if dest_file.exists() or dest_file.is_symlink():
            dest_file.unlink()
        os.link(str(src_file), str(dest_file))
    except OSError:
        shutil.copy2(src_file, dest_file)
    size = dest_file.stat().st_size
    norm = normalize_rel_path(rel_posix)
    staged[norm] = (rel_posix, norm, size)


def install_fomod(
    fomod_root: Path,
    selections: dict[str, Any] | list[Any],
    staging_dir: Path,
    normalize_case: bool = True,
) -> list[tuple[str, str, int]]:
    """Execute a FOMOD installation into `staging_dir` according to user `selections`.

    `selections` accepts ``{"stepIndex:groupIndex": [pluginIndex, ...]}`` or a nested
    list of lists. Returns a sorted list of ``(rel_path, norm_path, size)`` tuples.
    """
    fomod_root = Path(fomod_root)
    staging_dir = Path(staging_dir)

    spec = parse_fomod(fomod_root)

    # Collect (priority, sequence_order, file_op)
    operations: list[tuple[int, int, dict[str, Any]]] = []
    seq = 0

    # 1. Required install files
    for op in spec["required_files"]:
        operations.append((int(op.get("priority", 0)), seq, op))
        seq += 1

    # 2. Selected plugins and their condition flags
    active_flags: dict[str, str] = {}
    for step_idx, step in enumerate(spec["steps"]):
        for group_idx, group in enumerate(step["groups"]):
            selected_set = _extract_selected_indices(selections, step_idx, group_idx, group)
            for plugin_idx, plugin in enumerate(group["plugins"]):
                is_selected = plugin_idx in selected_set
                if is_selected:
                    for op in plugin["files"]:
                        operations.append((int(op.get("priority", 0)), seq, op))
                        seq += 1
                    for flag_k, flag_v in plugin["flags"].items():
                        active_flags[flag_k] = flag_v
                else:
                    usable = plugin.get("type_descriptor") != "NotUsable"
                    for op in plugin["files"]:
                        if op.get("always_install") or (op.get("install_if_usable") and usable):
                            operations.append((int(op.get("priority", 0)), seq, op))
                            seq += 1

    # 3. Conditional file installs matching collected flags
    for pattern in spec["conditional_installs"]:
        if _eval_dependencies(pattern["dependencies"], active_flags):
            for op in pattern["files"]:
                operations.append((int(op.get("priority", 0)), seq, op))
                seq += 1

    # Sort deterministically by priority ASC, then declaration order
    operations.sort(key=lambda item: (item[0], item[1]))

    if staging_dir.exists() and staging_dir.resolve() != fomod_root.resolve():
        shutil.rmtree(staging_dir)
    staging_dir.mkdir(parents=True, exist_ok=True)

    staged: dict[str, tuple[str, str, int]] = {}

    for _prio, _seq, op in operations:
        src_path = _resolve_fomod_source(fomod_root, op["source"])
        if src_path is None:
            continue

        raw_dest = op.get("destination", "")
        dest_parts = [p for p in raw_dest.split("/") if p and p != "."]
        if ".." in dest_parts:
            raise FomodError(f"Unsafe FOMOD destination path: {raw_dest!r}")
        dest_parts = _strip_leading_data_prefix(dest_parts)

        kind = op.get("kind", "file")
        if kind == "file" and src_path.is_file():
            if not dest_parts:
                target_parts = [src_path.name]
            elif op.get("destination_is_dir"):
                target_parts = dest_parts + [src_path.name]
            else:
                target_parts = dest_parts
            _copy_single_file(src_path, target_parts, staging_dir, normalize_case, staged)
        elif src_path.is_dir():
            for root, dirs, files in os.walk(src_path, topdown=True, followlinks=False):
                root_path = Path(root)
                rel_dir = root_path.relative_to(src_path)
                is_top = len(rel_dir.parts) == 0
                dirs[:] = sorted(
                    d
                    for d in dirs
                    if d.lower() not in JUNK_NAMES and not (is_top and d.lower() == "fomod")
                )
                for fname in sorted(files):
                    if fname.lower() in JUNK_NAMES:
                        continue
                    f_src = root_path / fname
                    if f_src.is_symlink() or not f_src.is_file():
                        continue
                    target_parts = dest_parts + list(rel_dir.parts) + [fname]
                    _copy_single_file(f_src, target_parts, staging_dir, normalize_case, staged)
        elif src_path.is_file():
            # Fallback when <folder> mistakenly points to a single file in a mod's ModuleConfig.xml
            target_parts = dest_parts + [src_path.name]
            _copy_single_file(src_path, target_parts, staging_dir, normalize_case, staged)

    return sorted(staged.values(), key=lambda item: item[1])
