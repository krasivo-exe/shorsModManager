"""LOOT Fallout 4 masterlist parser/cache and cycle-safe topological plugin auto-sorter."""

from __future__ import annotations

import heapq
import json
import re
import urllib.request
from collections import defaultdict
from pathlib import Path
from typing import Any

from . import APP_NAME, APP_VERSION
from .config import utc_now
from .games import DEFAULT_GAME_ID, GAMES, get_game
from .paths import get_game_paths

LOOT_MASTERLIST_URLS: tuple[str, ...] = GAMES["fallout4"].loot_masterlist_urls

# Built-in Bethesda ordering heuristics (used offline or alongside LOOT masterlist)
# Lower bucket number = loads earlier inside its Bethesda tier (default bucket = 500)
BUILTIN_EARLY_PATTERNS: list[tuple[re.Pattern[str], int, str]] = [
    (re.compile(r"^unofficial fallout 4 patch\.esp$", re.I), 10, "Unofficial Patch (early)"),
    (re.compile(r"^(?:hudframework|armorkeywords|workshopframework|simsettlements|f4se|mcm)", re.I), 40, "Framework / Core"),
    (re.compile(r"^(?:awkr|valdacil|def_ui|fallui|truestorms|nac|vivid weathers)", re.I), 120, "Major Overhaul"),
]

BUILTIN_LATE_PATTERNS: list[tuple[re.Pattern[str], int, str]] = [
    (re.compile(r"(?:patch|compat|compatibility|fix)\.es[plm]$", re.I), 750, "Compatibility Patch"),
    (re.compile(r"^(?:prp|previs|bostonfpsfix|fo4fi_fps_fix)", re.I), 860, "Previsibines / Optimization (late)"),
    (re.compile(r"(?:lighting|interiors|elx|ultralight|darker nights).*\.es[plm]$", re.I), 820, "Lighting / Atmosphere (late)"),
    (re.compile(r"^(?:scrap everything|scrapeverything|springcleaning)", re.I), 900, "Scrap Overhaul (very late)"),
    (re.compile(r"^(?:bashed patch|smashed patch|merged patch|synthesis|zpatch)", re.I), 980, "Merged / Dynamic Patch (bottom)"),
]

BUILTIN_HEURISTICS_BY_GAME: dict[
    str,
    tuple[list[tuple[re.Pattern[str], int, str]], list[tuple[re.Pattern[str], int, str]]],
] = {
    "fallout4": (BUILTIN_EARLY_PATTERNS, BUILTIN_LATE_PATTERNS),
    "skyrimse": (
        [
            (re.compile(r"^unofficial skyrim special edition patch\.esp$", re.I), 10, "USSEP (early)"),
            (re.compile(r"^(?:skyui|racemenu|addresslibrary|jcontainers|mcmhelper|papyrusutil|lanterns of skyrim|campfire)", re.I), 40, "Framework / UI"),
            (re.compile(r"^(?:smim|obsidian weathers|cathedral weathers|vivid weathers|realisticwater)", re.I), 120, "Major Overhaul"),
        ],
        [
            (re.compile(r"(?:patch|compat|compatibility|fix)\.es[plm]$", re.I), 750, "Compatibility Patch"),
            (re.compile(r"(?:elfx|lux|lighting|interiors).*\.es[plm]$", re.I), 820, "Lighting (late)"),
            (re.compile(r"^(?:alternate start|live another life|realm of lorkhan)", re.I), 880, "Alternate Start (late)"),
            (re.compile(r"^(?:dyndolod|occlusion|bashed patch|smashed patch|synthesis|zpatch)", re.I), 980, "LOD / Merged Patch (bottom)"),
        ],
    ),
    "skyrim": (
        [
            (re.compile(r"^unofficial skyrim (?:legendary edition )?patch\.esp$", re.I), 10, "USLEEP (early)"),
            (re.compile(r"^(?:skyui|racemenu|jcontainers|campfire|frostfall)", re.I), 40, "Framework / UI"),
        ],
        [
            (re.compile(r"(?:patch|compat|compatibility|fix)\.es[pl]$", re.I), 750, "Compatibility Patch"),
            (re.compile(r"(?:elfx|lighting|interiors).*\.es[pl]$", re.I), 820, "Lighting (late)"),
            (re.compile(r"^(?:alternate start|live another life)", re.I), 880, "Alternate Start (late)"),
            (re.compile(r"^(?:dyndolod|bashed patch|merged patch|asisp)", re.I), 980, "Merged Patch (bottom)"),
        ],
    ),
    "newvegas": (
        [
            (re.compile(r"^(?:yukichigai unofficial patch|yup|unofficial patch nvse)", re.I), 10, "YUP / Unofficial Patch (early)"),
            (re.compile(r"^(?:jip|johnnyguitar|uio|the mod configuration menu|mcm|wmim|project nevada|nevada skies)", re.I), 40, "Framework / Core"),
        ],
        [
            (re.compile(r"(?:patch|compat|compatibility|fix)\.es[pl]$", re.I), 750, "Compatibility Patch"),
            (re.compile(r"(?:weather|lighting|nevada skies|desert natural|dnweathers|altitude)", re.I), 850, "Weather / Lighting (late)"),
            (re.compile(r"^(?:fnvlodgen|bashed patch|merged patch|fomm)", re.I), 980, "Merged Patch (bottom)"),
        ],
    ),
    "fallout3": (
        [
            (re.compile(r"^(?:unofficial fallout 3 patch|updated unofficial fallout 3 patch)", re.I), 10, "Unofficial FO3 Patch (early)"),
            (re.compile(r"^(?:craft|calibr|fo3 wanderers edition|fwe|mart'?s mutant mod|mmm)", re.I), 40, "Framework / Core"),
        ],
        [
            (re.compile(r"(?:patch|compat|compatibility|fix)\.es[pl]$", re.I), 750, "Compatibility Patch"),
            (re.compile(r"(?:fellout|lighting|weather|interiors)", re.I), 850, "Weather / Lighting (late)"),
            (re.compile(r"^(?:bashed patch|merged patch|blackened|paradox)", re.I), 980, "Merged Patch (bottom)"),
        ],
    ),
    "starfield": (
        [
            (re.compile(r"^(?:starfieldcommunitypatch|unofficial starfield patch)", re.I), 10, "Community Patch (early)"),
            (re.compile(r"^(?:sfse|starui|addresslibrary|framework)", re.I), 40, "Framework / Core"),
        ],
        [
            (re.compile(r"(?:patch|compat|compatibility|fix)\.es[plm]$", re.I), 750, "Compatibility Patch"),
            (re.compile(r"(?:lighting|lut|weather|interiors)", re.I), 840, "Lighting (late)"),
            (re.compile(r"^(?:bashed patch|merged patch|synthesis)", re.I), 980, "Merged Patch (bottom)"),
        ],
    ),
}


class SorterError(Exception):
    """Raised when LOOT masterlist download or plugin sorting fails."""


def _masterlist_path(game_id: str = DEFAULT_GAME_ID) -> Path:
    return get_game_paths(game_id)["loot_masterlist"]


def _masterlist_meta_path(game_id: str = DEFAULT_GAME_ID) -> Path:
    return get_game_paths(game_id)["loot_masterlist_meta"]


def _unquote_yaml_scalar(raw: str) -> str:
    s = raw.strip()
    if not s:
        return ""
    if len(s) >= 2 and s[0] == "'" and s[-1] == "'":
        return s[1:-1].replace("''", "'")
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        return s[1:-1].replace('\\"', '"').replace("\\\\", "\\")
    # Strip inline comment on unquoted value
    if " #" in s:
        s = s.split(" #", 1)[0].strip()
    return s


def _is_regex_plugin_name(name: str) -> bool:
    """Detect whether a LOOT plugin name entry is a regex pattern rather than a literal filename."""
    return any(ch in name for ch in ("\\", "^", "$", "*", "?", "[", "]", "(", ")", "|", "+"))


def parse_loot_masterlist(yaml_text: str) -> dict[str, Any]:
    """Parse the groups and plugins sections of a LOOT Fallout 4 masterlist.yaml (pure stdlib).

    Extracts:
      - ``groups``: ``{group_name: [after_group_names]}``
      - ``group_ranks``: topological rank integer for every LOOT group
      - ``plugins``: exact lowercase plugin name -> ``{group, after, req, inc, messages}``
      - ``regex_plugins``: list of ``(compiled_regex, entry_dict)``
    """
    groups: dict[str, list[str]] = {}
    exact_plugins: dict[str, dict[str, Any]] = {}
    regex_plugins: list[tuple[re.Pattern[str], dict[str, Any]]] = []

    section: str = ""  # "groups" | "plugins" | other
    cur_group: str | None = None
    cur_group_subkey: str = ""

    cur_plugin: dict[str, Any] | None = None
    cur_plugin_subkey: str = ""
    cur_msg_type: str = "say"

    def _flush_plugin() -> None:
        nonlocal cur_plugin
        if not cur_plugin or not cur_plugin.get("name"):
            cur_plugin = None
            return
        name = str(cur_plugin["name"]).strip()
        entry = {
            "name": name,
            "group": str(cur_plugin.get("group") or "default"),
            "after": list(cur_plugin.get("after") or []),
            "req": list(cur_plugin.get("req") or []),
            "inc": list(cur_plugin.get("inc") or []),
            "messages": list(cur_plugin.get("messages") or []),
        }
        if _is_regex_plugin_name(name):
            try:
                regex_plugins.append((re.compile(f"^{name}$", re.IGNORECASE), entry))
            except re.error:
                pass
        else:
            key = name.lower()
            if key in exact_plugins:
                # Merge duplicate entries for the same plugin
                existing = exact_plugins[key]
                if entry["group"] != "default":
                    existing["group"] = entry["group"]
                for field in ("after", "req", "inc", "messages"):
                    existing[field].extend(entry[field])
            else:
                exact_plugins[key] = entry
        cur_plugin = None

    for raw_line in yaml_text.splitlines():
        if not raw_line.strip() or raw_line.lstrip().startswith("#"):
            continue

        indent = len(raw_line) - len(raw_line.lstrip(" "))
        stripped = raw_line.strip()

        # Top-level section header
        if indent == 0 and stripped.endswith(":") and not stripped.startswith("-"):
            _flush_plugin()
            cur_group = None
            cur_group_subkey = ""
            cur_plugin_subkey = ""
            section = stripped[:-1].strip().lower()
            continue

        # ---- GROUPS SECTION ----
        if section == "groups":
            if indent <= 2 and stripped.startswith("- name:"):
                cur_group = _unquote_yaml_scalar(stripped[len("- name:") :])
                groups.setdefault(cur_group, [])
                cur_group_subkey = ""
            elif cur_group is not None:
                if stripped.startswith("after:"):
                    rest = stripped[len("after:") :].strip()
                    cur_group_subkey = "after"
                    if rest.startswith("[") and rest.endswith("]"):
                        for part in rest[1:-1].split(","):
                            v = _unquote_yaml_scalar(part)
                            if v:
                                groups[cur_group].append(v)
                        cur_group_subkey = ""
                elif cur_group_subkey == "after" and stripped.startswith("- "):
                    v = _unquote_yaml_scalar(stripped[2:])
                    if v:
                        groups[cur_group].append(v)
                elif indent <= 4 and ":" in stripped and not stripped.startswith("- "):
                    cur_group_subkey = ""
            continue

        # ---- PLUGINS SECTION ----
        if section == "plugins":
            if indent <= 2 and stripped.startswith("- name:"):
                _flush_plugin()
                pname = _unquote_yaml_scalar(stripped[len("- name:") :])
                cur_plugin = {
                    "name": pname,
                    "group": "default",
                    "after": [],
                    "req": [],
                    "inc": [],
                    "messages": [],
                }
                cur_plugin_subkey = ""
                cur_msg_type = "say"
                continue

            if cur_plugin is None:
                continue

            # Direct plugin attributes (typically indent 4)
            if indent == 4 and not stripped.startswith("-"):
                if stripped.startswith("group:"):
                    cur_plugin["group"] = _unquote_yaml_scalar(stripped[len("group:") :]) or "default"
                    cur_plugin_subkey = ""
                elif stripped.startswith(("after:", "req:", "inc:", "msg:")):
                    key = stripped.split(":", 1)[0]
                    rest = stripped.split(":", 1)[1].strip()
                    cur_plugin_subkey = key
                    if key in ("after", "req", "inc") and rest.startswith("[") and rest.endswith("]"):
                        for part in rest[1:-1].split(","):
                            v = _unquote_yaml_scalar(part)
                            if v:
                                cur_plugin[key].append(v)
                        cur_plugin_subkey = ""
                else:
                    cur_plugin_subkey = ""
                continue

            # Nested list items under after / req / inc / msg
            if cur_plugin_subkey in ("after", "req", "inc"):
                if stripped.startswith("- name:"):
                    v = _unquote_yaml_scalar(stripped[len("- name:") :])
                    if v:
                        cur_plugin[cur_plugin_subkey].append(v)
                elif stripped.startswith("- ") and not stripped.startswith("- {"):
                    v = _unquote_yaml_scalar(stripped[2:])
                    if v and ":" not in v:
                        cur_plugin[cur_plugin_subkey].append(v)
                elif stripped.startswith("name:"):
                    v = _unquote_yaml_scalar(stripped[len("name:") :])
                    if v:
                        cur_plugin[cur_plugin_subkey].append(v)
            elif cur_plugin_subkey == "msg":
                if stripped.startswith("- type:"):
                    cur_msg_type = _unquote_yaml_scalar(stripped[len("- type:") :]) or "say"
                elif stripped.startswith("type:"):
                    cur_msg_type = _unquote_yaml_scalar(stripped[len("type:") :]) or "say"
                elif stripped.startswith("content:"):
                    val = _unquote_yaml_scalar(stripped[len("content:") :])
                    if val and not val.startswith("["):
                        cur_plugin["messages"].append({"type": cur_msg_type, "text": val})
                elif stripped.startswith("text:"):
                    val = _unquote_yaml_scalar(stripped[len("text:") :])
                    if val:
                        cur_plugin["messages"].append({"type": cur_msg_type, "text": val})

    _flush_plugin()

    group_ranks = _compute_group_ranks(groups)
    return {
        "groups": groups,
        "group_ranks": group_ranks,
        "plugins": exact_plugins,
        "regex_plugins": regex_plugins,
    }


def _compute_group_ranks(groups: dict[str, list[str]]) -> dict[str, int]:
    """Assign topological rank integers to LOOT groups (higher rank loads later)."""
    all_groups: set[str] = set(groups.keys()) | {"default"}
    for afters in groups.values():
        all_groups.update(afters)

    adj: dict[str, list[str]] = defaultdict(list)
    indeg: dict[str, int] = {g: 0 for g in all_groups}
    for grp, afters in groups.items():
        for dep in afters:
            if dep == grp:
                continue
            adj[dep].append(grp)
            indeg[grp] += 1

    heap: list[str] = [g for g, d in indeg.items() if d == 0]
    heapq.heapify(heap)
    ranks: dict[str, int] = {}
    rank = 0
    while heap:
        g = heapq.heappop(heap)
        ranks[g] = rank
        rank += 1
        for nxt in adj[g]:
            indeg[nxt] -= 1
            if indeg[nxt] == 0:
                heapq.heappush(heap, nxt)

    # Any cycle remnants get placed at the end deterministically
    for g in sorted(all_groups):
        if g not in ranks:
            ranks[g] = rank
            rank += 1

    return ranks


def get_masterlist_status(game_id: str = DEFAULT_GAME_ID) -> dict[str, Any]:
    """Return status metadata for the locally cached LOOT masterlist for `game_id`."""
    spec = get_game(game_id)
    mp = _masterlist_path(spec.id)
    meta_p = _masterlist_meta_path(spec.id)
    if not mp.is_file():
        return {
            "cached": False,
            "game_id": spec.id,
            "updated_at": "",
            "source_url": "",
            "group_count": 0,
            "plugin_count": 0,
            "path": str(mp),
        }
    meta: dict[str, Any] = {}
    if meta_p.is_file():
        try:
            meta = json.loads(meta_p.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            meta = {}
    return {
        "cached": True,
        "game_id": spec.id,
        "updated_at": str(meta.get("updated_at", "")),
        "source_url": str(meta.get("source_url", "")),
        "group_count": int(meta.get("group_count", 0)),
        "plugin_count": int(meta.get("plugin_count", 0)),
        "path": str(mp),
    }


def update_loot_masterlist(timeout: float = 25.0, game_id: str = DEFAULT_GAME_ID) -> dict[str, Any]:
    """Download the latest LOOT masterlist.yaml from GitHub for `game_id` and cache it locally."""
    spec = get_game(game_id)
    urls = spec.loot_masterlist_urls or LOOT_MASTERLIST_URLS
    last_err = ""
    downloaded_text = ""
    used_url = ""

    for url in urls:
        req = urllib.request.Request(
            url,
            headers={"User-Agent": f"{APP_NAME}/{APP_VERSION} (Linux)", "Accept": "text/plain"},
            method="GET",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                downloaded_text = resp.read().decode("utf-8", errors="replace")
                if "plugins:" in downloaded_text or "groups:" in downloaded_text:
                    used_url = url
                    break
        except Exception as exc:
            last_err = f"{url}: {exc}"
            continue

    if not used_url or not downloaded_text:
        raise SorterError(f"Failed to download LOOT {spec.display_name} masterlist: {last_err}")

    parsed = parse_loot_masterlist(downloaded_text)
    mp = _masterlist_path(spec.id)
    mp.parent.mkdir(parents=True, exist_ok=True)
    mp.write_text(downloaded_text, encoding="utf-8")

    meta = {
        "game_id": spec.id,
        "updated_at": utc_now(),
        "source_url": used_url,
        "group_count": len(parsed["groups"]),
        "plugin_count": len(parsed["plugins"]) + len(parsed["regex_plugins"]),
    }
    _masterlist_meta_path(spec.id).write_text(json.dumps(meta, indent=2), encoding="utf-8")
    return get_masterlist_status(spec.id)


def load_cached_loot_rules(game_id: str = DEFAULT_GAME_ID) -> dict[str, Any] | None:
    mp = _masterlist_path(game_id)
    if not mp.is_file():
        return None
    try:
        return parse_loot_masterlist(mp.read_text(encoding="utf-8", errors="replace"))
    except OSError:
        return None


def _lookup_loot_entry(filename: str, loot_rules: dict[str, Any] | None) -> dict[str, Any] | None:
    if not loot_rules:
        return None
    low = filename.lower()
    exact = loot_rules["plugins"].get(low)
    merged = (
        {
            "group": exact["group"],
            "after": list(exact["after"]),
            "req": list(exact["req"]),
            "inc": list(exact["inc"]),
            "messages": list(exact["messages"]),
        }
        if exact
        else None
    )
    for rx, entry in loot_rules.get("regex_plugins", []):
        if rx.match(filename):
            if merged is None:
                merged = {
                    "group": entry["group"],
                    "after": list(entry["after"]),
                    "req": list(entry["req"]),
                    "inc": list(entry["inc"]),
                    "messages": list(entry["messages"]),
                }
            else:
                if merged["group"] == "default" and entry["group"] != "default":
                    merged["group"] = entry["group"]
                for k in ("after", "req", "inc", "messages"):
                    merged[k].extend(entry[k])
    return merged


def _plugin_tier(p: dict[str, Any], game_id: str = DEFAULT_GAME_ID) -> tuple[int, int]:
    """Return strict Bethesda engine tier: (tier_num, official_index)."""
    spec = get_game(game_id)
    low = str(p.get("filename", "")).lower()
    official_lower = [m.lower() for m in spec.official_masters]
    if low in official_lower:
        return (0, official_lower.index(low))
    if p.get("is_cc") or (
        spec.creation_club_prefixes
        and any(low.startswith(pref) for pref in spec.creation_club_prefixes)
    ):
        return (1, 0)
    if p.get("is_master") or low.endswith(".esm"):
        return (2, 0)
    return (3, 0)


def _builtin_bucket(filename: str, game_id: str = DEFAULT_GAME_ID) -> int:
    early, late = BUILTIN_HEURISTICS_BY_GAME.get(
        game_id, (BUILTIN_EARLY_PATTERNS, BUILTIN_LATE_PATTERNS)
    )
    for rx, bucket, _label in early:
        if rx.search(filename):
            return bucket
    for rx, bucket, _label in late:
        if rx.search(filename):
            return bucket
    return 500


def _would_create_cycle(adj: dict[str, set[str]], src: str, dst: str) -> bool:
    """Return True if adding edge src -> dst creates a cycle (i.e. src is reachable from dst)."""
    if src == dst:
        return True
    visited: set[str] = set()
    stack = [dst]
    while stack:
        cur = stack.pop()
        if cur == src:
            return True
        if cur in visited:
            continue
        visited.add(cur)
        stack.extend(adj.get(cur, ()))
    return False


def sort_plugins(
    plugins: list[dict[str, Any]],
    loot_rules: dict[str, Any] | None = None,
    game_id: str = DEFAULT_GAME_ID,
) -> dict[str, Any]:
    """Sort plugins using Bethesda tiers, binary TES4 MAST dependencies, LOOT rules, and game heuristics.

    Guaranteed cycle-safe: hard TES4 master dependencies are always respected within
    and across tiers, and any conflicting soft rule is skipped rather than failing.
    """
    spec = get_game(game_id)
    if not plugins:
        return {
            "plugins": [],
            "moved_count": 0,
            "used_loot_masterlist": bool(loot_rules),
            "incompatibilities": [],
            "missing_requirements": [],
            "messages": [],
            "masterlist": get_masterlist_status(spec.id),
        }

    orig_index: dict[str, int] = {str(p["filename"]).lower(): idx for idx, p in enumerate(plugins)}
    by_low: dict[str, dict[str, Any]] = {str(p["filename"]).lower(): dict(p) for p in plugins}
    enabled_low: set[str] = {
        str(p["filename"]).lower() for p in plugins if p.get("enabled", True)
    }

    # Partition into strict Bethesda tiers so a regular .esp NEVER jumps ahead of an .esm
    tiers: dict[int, list[str]] = defaultdict(list)
    for p in plugins:
        low = str(p["filename"]).lower()
        t_num, _ = _plugin_tier(p, spec.id)
        tiers[t_num].append(low)

    group_ranks: dict[str, int] = (loot_rules or {}).get("group_ranks", {})
    default_group_rank = group_ranks.get("default", 0)

    # Collect LOOT metadata & advisories for all present plugins
    loot_meta: dict[str, dict[str, Any]] = {}
    incompatibilities: list[dict[str, str]] = []
    missing_requirements: list[dict[str, str]] = []
    messages: list[dict[str, str]] = []
    seen_incompat: set[tuple[str, str]] = set()

    for low, p in by_low.items():
        fname = str(p["filename"])
        entry = _lookup_loot_entry(fname, loot_rules)
        if entry:
            loot_meta[low] = entry
            if low in enabled_low:
                for req_name in entry.get("req", []):
                    req_low = req_name.lower()
                    if req_low not in enabled_low:
                        missing_requirements.append(
                            {
                                "plugin": fname,
                                "requires": req_name,
                                "source": "LOOT",
                            }
                        )
                for inc_name in entry.get("inc", []):
                    inc_low = inc_name.lower()
                    if inc_low in enabled_low and inc_low != low:
                        pair = tuple(sorted((low, inc_low)))
                        if pair not in seen_incompat:
                            seen_incompat.add(pair)
                            incompatibilities.append(
                                {
                                    "plugin": fname,
                                    "incompatible_with": str(by_low[inc_low]["filename"]),
                                }
                            )
                for msg in entry.get("messages", []):
                    text = str(msg.get("text") or "").strip()
                    if text:
                        messages.append(
                            {
                                "plugin": fname,
                                "type": str(msg.get("type") or "say"),
                                "text": text,
                            }
                        )

    sorted_lows: list[str] = []

    for tier_num in sorted(tiers.keys()):
        nodes = tiers[tier_num]
        if tier_num == 0:
            # Canonical official Bethesda master order
            official_lower = [m.lower() for m in spec.official_masters]
            nodes_sorted = sorted(nodes, key=lambda n: official_lower.index(n))
            sorted_lows.extend(nodes_sorted)
            continue

        node_set = set(nodes)
        adj: dict[str, set[str]] = {n: set() for n in nodes}
        indeg: dict[str, int] = {n: 0 for n in nodes}

        def _add_edge(src: str, dst: str) -> bool:
            if src not in node_set or dst not in node_set or src == dst:
                return False
            if dst in adj[src]:
                return True
            if _would_create_cycle(adj, src, dst):
                return False
            adj[src].add(dst)
            indeg[dst] += 1
            return True

        # 1. Hard edges: binary TES4 MAST dependencies within this tier
        for low in nodes:
            for mast in by_low[low].get("masters", []):
                m_low = str(mast).lower()
                if m_low in node_set:
                    _add_edge(m_low, low)

        # 2. Soft edges: LOOT `after:` and `req:` rules (cycle-checked!)
        for low in nodes:
            entry = loot_meta.get(low)
            if not entry:
                continue
            for dep in list(entry.get("after", [])) + list(entry.get("req", [])):
                d_low = str(dep).lower()
                if d_low in node_set:
                    _add_edge(d_low, low)

        # Priority key for Kahn's heap:
        # (LOOT group rank relative to default, builtin heuristic bucket, original index)
        def _priority_key(low: str) -> tuple[int, int, int]:
            entry = loot_meta.get(low)
            if entry and entry.get("group") in group_ranks:
                g_rank = group_ranks[entry["group"]]
            else:
                g_rank = default_group_rank
            bucket = _builtin_bucket(str(by_low[low]["filename"]), spec.id)
            return (g_rank, bucket, orig_index.get(low, 0))

        heap: list[tuple[tuple[int, int, int], str]] = []
        for n in nodes:
            if indeg[n] == 0:
                heapq.heappush(heap, (_priority_key(n), n))

        tier_out: list[str] = []
        while heap:
            _, cur = heapq.heappop(heap)
            tier_out.append(cur)
            for nxt in adj[cur]:
                indeg[nxt] -= 1
                if indeg[nxt] == 0:
                    heapq.heappush(heap, (_priority_key(nxt), nxt))

        # Defensive fallback (should never happen since _add_edge prevents cycles)
        if len(tier_out) < len(nodes):
            remaining = [n for n in nodes if n not in set(tier_out)]
            remaining.sort(key=_priority_key)
            tier_out.extend(remaining)

        sorted_lows.extend(tier_out)

    # Build final sorted plugin list and count moved plugins
    sorted_plugins: list[dict[str, Any]] = []
    moved_count = 0
    for new_idx, low in enumerate(sorted_lows):
        item = dict(by_low[low])
        if orig_index.get(low) != new_idx:
            moved_count += 1
        entry = loot_meta.get(low)
        if entry:
            item["loot_group"] = entry.get("group", "default")
        sorted_plugins.append(item)

    return {
        "plugins": sorted_plugins,
        "moved_count": moved_count,
        "used_loot_masterlist": bool(loot_rules),
        "incompatibilities": incompatibilities,
        "missing_requirements": missing_requirements,
        "messages": messages,
        "masterlist": get_masterlist_status(spec.id),
    }
