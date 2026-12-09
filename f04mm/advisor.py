"""Smart Nexus mod requirement checker and setup-aware file recommendation advisor."""

from __future__ import annotations

import json
import re
import time
import urllib.request
from pathlib import Path
from typing import Any

from . import APP_NAME, APP_VERSION, GAME_DOMAIN
from .config import AppConfig, StateStore
from .f4se import F4SE_NEXUS_MOD_ID, get_f4se_status
from .games import DEFAULT_GAME_ID, get_game
from .nexus import manual_nexus_download_url
from .plugins import inspect_plugin_header
from .paths import (
    detect_game_content,
    detect_game_version,
    get_app_paths,
    is_valid_game_dir,
    resolve_ci_subpath,
    resolve_game_paths,
)

NEXUS_GRAPHQL_URL = "https://api.nexusmods.com/v2/graphql"

# Map Nexus DLC expansion names to canonical Fallout 4 DLC ESM filenames
DLC_NAME_TO_ESM: list[tuple[re.Pattern[str], str, str]] = [
    (re.compile(r"automatron|dlcrobot", re.I), "DLCRobot.esm", "Automatron"),
    (re.compile(r"wasteland\s*workshop|dlcworkshop01", re.I), "DLCworkshop01.esm", "Wasteland Workshop"),
    (re.compile(r"far\s*harbor|dlccoast", re.I), "DLCCoast.esm", "Far Harbor"),
    (re.compile(r"contraptions|dlcworkshop02", re.I), "DLCworkshop02.esm", "Contraptions Workshop"),
    (re.compile(r"vault[- ]?tec|dlcworkshop03", re.I), "DLCworkshop03.esm", "Vault-Tec Workshop"),
    (re.compile(r"nuka[- ]?world|dlcnukaworld", re.I), "DLCNukaWorld.esm", "Nuka-World"),
]

_GQL_REQUIREMENTS_QUERIES: tuple[tuple[str, str], ...] = (
    (
        "mods_filter",
        """
        query GetModRequirements($gameDomain: String!, $modId: Int!) {
          mods(filter: {
            gameDomainName: { value: $gameDomain, op: EQUALS },
            modId: { value: $modId, op: EQUALS }
          }, count: 1) {
            nodes {
              name
              modRequirements {
                nexusRequirements {
                  nodes {
                    id
                    modId
                    modName
                    url
                    notes
                    externalRequirement
                  }
                }
                dlcRequirements {
                  gameExpansion {
                    id
                    name
                  }
                  notes
                }
              }
            }
          }
        }
        """,
    ),
    (
        "legacy_mods",
        """
        query GetModRequirements($gameDomain: String!, $modId: Int!) {
          legacyMods(ids: [{ gameDomain: $gameDomain, modId: $modId }]) {
            nodes {
              name
              modRequirements {
                nexusRequirements {
                  nodes {
                    id
                    modId
                    modName
                    url
                    notes
                    externalRequirement
                  }
                }
                dlcRequirements {
                  gameExpansion {
                    id
                    name
                  }
                  notes
                }
              }
            }
          }
        }
        """,
    ),
)

_NEXUS_MOD_LINK_RE = re.compile(
    r"https?://(?:www\.)?nexusmods\.com/([a-z0-9_-]+)/mods/(\d+)",
    re.IGNORECASE,
)


def fetch_nexus_requirements(
    mod_id: int,
    domain: str = GAME_DOMAIN,
    *,
    api_key: str = "",
    timeout: float = 10.0,
) -> dict[str, Any]:
    """Fetch DLC & Nexus mod requirements via Nexus Mods GraphQL v2 API.

    Fails softly (returns empty requirements with `fetched: False`) so lookup never breaks
    if Nexus's GraphQL endpoint is unavailable or changes schema.
    """
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "Application-Name": APP_NAME,
        "Application-Version": APP_VERSION,
        "User-Agent": f"{APP_NAME}/{APP_VERSION} (Linux)",
    }
    if api_key:
        headers["apikey"] = api_key

    last_err = ""
    for _variant, query in _GQL_REQUIREMENTS_QUERIES:
        payload = json.dumps(
            {
                "query": query,
                "variables": {"gameDomain": domain, "modId": int(mod_id)},
            }
        ).encode("utf-8")
        req = urllib.request.Request(NEXUS_GRAPHQL_URL, data=payload, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
        except Exception as exc:
            last_err = str(exc)
            continue

        if data.get("errors"):
            last_err = str(data["errors"][0].get("message", "GraphQL error"))
            continue

        root_data = data.get("data") or {}
        container = root_data.get("mods") or root_data.get("legacyMods") or {}
        nodes = container.get("nodes") or []
        if not nodes:
            continue

        mod_node = nodes[0] or {}
        req_block = mod_node.get("modRequirements") or {}
        nx_nodes = ((req_block.get("nexusRequirements") or {}).get("nodes")) or []
        dlc_nodes = req_block.get("dlcRequirements") or []

        nexus_reqs: list[dict[str, Any]] = []
        for n in nx_nodes:
            if not isinstance(n, dict):
                continue
            r_url = str(n.get("url") or "")
            r_mod_id = n.get("modId")
            r_domain = domain
            if r_url:
                m = _NEXUS_MOD_LINK_RE.search(r_url)
                if m:
                    r_domain = m.group(1).lower()
                    if not r_mod_id:
                        r_mod_id = int(m.group(2))
            nexus_reqs.append(
                {
                    "mod_id": int(r_mod_id) if r_mod_id else None,
                    "domain": r_domain,
                    "name": str(n.get("modName") or f"Mod #{r_mod_id}" if r_mod_id else "External Requirement"),
                    "url": r_url
                    or (f"https://www.nexusmods.com/{r_domain}/mods/{r_mod_id}" if r_mod_id else ""),
                    "notes": str(n.get("notes") or "").strip(),
                    "external": bool(n.get("externalRequirement", False)),
                }
            )

        dlc_reqs: list[dict[str, Any]] = []
        for d in dlc_nodes:
            if not isinstance(d, dict):
                continue
            exp = d.get("gameExpansion") or {}
            d_name = str(exp.get("name") or "").strip()
            if not d_name:
                continue
            dlc_reqs.append(
                {
                    "name": d_name,
                    "notes": str(d.get("notes") or "").strip(),
                }
            )

        return {
            "fetched": True,
            "source": "nexus-graphql-v2",
            "nexus_requirements": nexus_reqs,
            "dlc_requirements": dlc_reqs,
            "error": "",
        }

    return {
        "fetched": False,
        "source": "description-fallback",
        "nexus_requirements": [],
        "dlc_requirements": [],
        "error": last_err,
    }


def build_local_profile(config: AppConfig, store: StateStore) -> dict[str, Any]:
    """Build a snapshot of the user's local game runtime, DLCs, CC bundle, Script Extender, and mods."""
    spec = get_game(config.active_game)
    paths = resolve_game_paths(config.install_path, config.proton_prefix, game_id=spec.id)
    configured = bool(paths and is_valid_game_dir(paths.install_dir, spec.id))

    ver_info = (
        detect_game_version(paths.game_exe, game_id=spec.id)
        if configured and paths
        else {"version": "unknown", "edition": "Unknown"}
    )
    content = (
        detect_game_content(paths.data_dir, game_id=spec.id)
        if configured and paths
        else {
            "dlcs": [],
            "dlc_count": 0,
            "dlc_total": len(spec.official_dlcs),
            "has_all_dlcs": len(spec.official_dlcs) == 0,
            "next_gen_cc": [],
            "next_gen_cc_count": 0,
            "next_gen_cc_total": len(spec.bundled_cc_plugins),
            "has_next_gen_cc": False,
            "total_cc_count": 0,
        }
    )
    f4se = get_f4se_status(config)

    version = str(ver_info.get("version", "unknown"))
    nums = [int(x) for x in re.findall(r"\d+", version)]
    is_next_gen = False
    is_pre_next_gen = False
    short_ver = ""
    if len(nums) >= 3:
        short_ver = f"{nums[0]}.{nums[1]}.{nums[2]}"
        if spec.id == "fallout4":
            if (nums[0], nums[1]) >= (1, 11) or ((nums[0], nums[1]) == (1, 10) and nums[2] >= 980):
                is_next_gen = True
            elif (nums[0], nums[1]) == (1, 10) and nums[2] <= 163:
                is_pre_next_gen = True
        elif spec.id == "skyrimse":
            if (nums[0], nums[1]) >= (1, 6):
                is_next_gen = True
            elif (nums[0], nums[1], nums[2]) == (1, 5, 97):
                is_pre_next_gen = True

    mods = store.list_mods()
    installed_mod_ids: set[int] = set()
    installed_mod_names: list[str] = []
    installed_staged_files: set[str] = set()
    for m in mods:
        if not m.get("enabled"):
            continue
        nmid = m.get("nexus_mod_id")
        if not nmid and m.get("archive_path"):
            nmid = infer_nexus_mod_id_from_filename(Path(str(m["archive_path"])).name)
        if nmid:
            installed_mod_ids.add(int(nmid))
        if m.get("name"):
            installed_mod_names.append(str(m["name"]))
        if m.get("archive_path"):
            installed_mod_names.append(Path(str(m["archive_path"])).stem)
    for row in store.get_enabled_mod_files():
        norm = str(row.get("norm_path") or "")
        if norm:
            installed_staged_files.add(norm)
            installed_staged_files.add(Path(norm).name)

    installed_plugins: set[str] = set()
    if configured and paths and paths.data_dir.is_dir():
        try:
            for entry in paths.data_dir.iterdir():
                if entry.is_file() and entry.suffix.lower() in (".esm", ".esl", ".esp"):
                    installed_plugins.add(entry.name.lower())
        except OSError:
            pass
        # Also include manually installed Script Extender plugin files (DLLs, Address Library .bin)
        if spec.se_plugins_dir:
            se_pdir = resolve_ci_subpath(paths.data_dir, *spec.se_plugins_dir)
            if se_pdir.is_dir():
                try:
                    for entry in se_pdir.iterdir():
                        if entry.is_file() or entry.is_symlink():
                            installed_staged_files.add(entry.name.lower())
                            installed_mod_names.append(entry.stem)
                except OSError:
                    pass

    has_ttw = spec.id == "newvegas" and (
        "taleoftwowastelands.esm" in installed_plugins or "fallout3.esm" in installed_plugins
    )

    return {
        "game_id": spec.id,
        "game_name": spec.display_name,
        "nexus_domain": spec.nexus_domain,
        "se_name": spec.se_name,
        "se_full_name": spec.se_full_name,
        "se_nexus_mod_id": spec.se_nexus_mod_id,
        "se_plugins_dir": spec.se_plugins_dir,
        "configured": configured,
        "version": version,
        "short_version": short_ver,
        "edition": str(ver_info.get("edition", "Unknown")),
        "is_next_gen": is_next_gen,
        "is_pre_next_gen": is_pre_next_gen,
        "dlcs": list(content["dlcs"]),
        "dlcs_lower": {str(d).lower() for d in content["dlcs"]},
        "dlc_count": int(content["dlc_count"]),
        "dlc_total": int(content["dlc_total"]),
        "has_all_dlcs": bool(content["has_all_dlcs"]),
        "has_next_gen_cc": bool(content["has_next_gen_cc"]),
        "next_gen_cc_count": int(content["next_gen_cc_count"]),
        "f4se_installed": bool(f4se.get("installed")),
        "f4se_version": str(f4se.get("f4se_version") or ""),
        "installed_mod_ids": installed_mod_ids,
        "installed_mod_names": installed_mod_names,
        "installed_plugins": installed_plugins,
        "installed_staged_files": installed_staged_files,
        "has_ttw": has_ttw,
    }


def _is_optional_note(notes: str) -> bool:
    return bool(re.search(r"\b(optional|only\s+if|recommended|patch|not\s+required)\b", notes or "", re.I))


def _evaluate_requirements(
    raw_reqs: dict[str, Any],
    mod_info: dict[str, Any],
    profile: dict[str, Any],
) -> dict[str, Any]:
    """Cross-check Nexus DLC & mod requirements against the user's active game, DLCs, SE, and mods."""
    spec = get_game(profile.get("game_id") or DEFAULT_GAME_ID)
    game_dlcs = [
        (re.compile(d.pattern, re.I), d.esm, d.display_name)
        for d in spec.official_dlcs
    ] or DLC_NAME_TO_ESM
    se_name = spec.se_name or "F4SE"
    se_full = spec.se_full_name or "Script Extender"
    se_mod_id = spec.se_nexus_mod_id
    se_regex = re.compile(
        rf"\b({re.escape(se_name.lower())}|{re.escape(se_full.lower())}|script\s+extender)\b",
        re.I,
    )

    dlc_items: list[dict[str, Any]] = []
    mod_items: list[dict[str, Any]] = []
    seen_dlcs: set[str] = set()

    for d in raw_reqs.get("dlc_requirements", []):
        raw_name = str(d.get("name") or "")
        notes = str(d.get("notes") or "")
        matched_esm = ""
        display_name = raw_name
        for rx, esm, canon in game_dlcs:
            if rx.search(raw_name):
                matched_esm = esm
                display_name = canon
                break
        key = matched_esm.lower() or display_name.lower()
        if key in seen_dlcs:
            continue
        seen_dlcs.add(key)

        is_opt = _is_optional_note(notes)
        if matched_esm:
            satisfied = matched_esm.lower() in profile["dlcs_lower"]
        elif re.search(r"^(fallout\s*(?:3|4|new\s*vegas)|skyrim(?:\s*special\s*edition)?|starfield|base\s*game)$", raw_name.strip(), re.I):
            satisfied = bool(profile["configured"])
        elif re.search(r"(next[- ]?gen|anniversary|creation\s*club|enclave|hellfire|x-02|remnants)", raw_name, re.I):
            satisfied = bool(profile["has_next_gen_cc"])
        else:
            # Unmapped/special expansion entry (e.g. High-Res Texture Pack): treat as advisory, not a hard block
            satisfied = False
            is_opt = True
        dlc_items.append(
            {
                "name": display_name,
                "esm": matched_esm,
                "notes": notes,
                "optional": is_opt,
                "satisfied": satisfied,
            }
        )

    # Check Nexus mod requirements
    installed_names_low = [n.lower() for n in profile["installed_mod_names"]]
    for nr in raw_reqs.get("nexus_requirements", []):
        rmid = nr.get("mod_id")
        rname = str(nr.get("name") or "")
        rname_low = rname.lower()
        notes = str(nr.get("notes") or "")
        is_f4se = (se_mod_id is not None and rmid == se_mod_id) or bool(se_regex.search(rname_low))
        is_external = bool(nr.get("external", False))
        # External tools (VC++ redist, 7-Zip, Steam, etc.) cannot be verified locally — treat as advisory
        optional = _is_optional_note(notes) or (is_external and not is_f4se)

        satisfied = False
        satisfied_reason = ""
        staged_files = profile.get("installed_staged_files") or set()
        if is_f4se:
            satisfied = bool(profile["f4se_installed"])
            satisfied_reason = f"{se_name} {profile['f4se_version'] or 'installed'}" if satisfied else ""
        elif rmid and int(rmid) in profile["installed_mod_ids"]:
            satisfied = True
            satisfied_reason = f"Installed (Nexus #{rmid})"
        elif "address library" in rname_low and any(
            f.lower().startswith(("version-", "versionlib-")) and f.lower().endswith(".bin")
            for f in staged_files
        ):
            satisfied = True
            satisfied_reason = "Address Library database detected"
        else:
            # Fuzzy name match against enabled installed mod names, archive stems, and plugin names
            stop = {
                "for", "the", "and", "fallout", "skyrim", "starfield", "vegas",
                "mod", "f4se", "skse", "skse64", "nvse", "xnvse", "fose", "sfse",
                "plugins", "plugin", "edition", "special", "next", "gen",
            }
            tokens = [t for t in re.findall(r"[a-z0-9]+", rname_low) if len(t) >= 3 and t not in stop]
            all_installed_haystacks = list(installed_names_low) + [
                Path(p).stem.lower() for p in profile["installed_plugins"]
            ]
            if len(tokens) >= 2:
                for hay in all_installed_haystacks:
                    if all(tok in hay for tok in tokens[:3]):
                        satisfied = True
                        satisfied_reason = "Matched installed mod"
                        break
            elif len(tokens) == 1 and len(tokens[0]) >= 4:
                tok = tokens[0]
                for hay in all_installed_haystacks:
                    if tok in hay:
                        satisfied = True
                        satisfied_reason = "Matched installed mod"
                        break

        mod_items.append(
            {
                "mod_id": rmid,
                "domain": nr.get("domain") or spec.nexus_domain,
                "name": rname,
                "url": nr.get("url") or "",
                "notes": notes,
                "external": bool(nr.get("external", False)),
                "is_f4se": is_f4se,
                "optional": optional,
                "satisfied": satisfied,
                "satisfied_reason": satisfied_reason,
            }
        )

    # Fallback: if GraphQL wasn't available, scan description for obvious SE / All DLC hints
    if not raw_reqs.get("fetched"):
        desc = f"{mod_info.get('summary') or ''} {mod_info.get('description') or ''}"
        se_desc_re = re.compile(
            rf"\b(requires?\s+{re.escape(se_name)}|{re.escape(se_name)}\s+is\s+required|{re.escape(se_full)})\b",
            re.I,
        )
        if se_desc_re.search(desc):
            mod_items.append(
                {
                    "mod_id": se_mod_id,
                    "domain": spec.nexus_domain,
                    "name": f"{se_full} ({se_name})",
                    "url": (
                        f"https://www.nexusmods.com/{spec.nexus_domain}/mods/{se_mod_id}"
                        if se_mod_id
                        else spec.se_silverlock_url
                    ),
                    "notes": "Mentioned in mod description",
                    "external": False,
                    "is_f4se": True,
                    "optional": False,
                    "satisfied": bool(profile["f4se_installed"]),
                    "satisfied_reason": f"{se_name} installed" if profile["f4se_installed"] else "",
                }
            )
        if spec.official_dlcs and re.search(r"\b(requires?\s+all\s+dlcs?|all\s+\d+\s+dlcs?\s+required)\b", desc, re.I):
            dlc_items.append(
                {
                    "name": f"All {len(spec.official_dlcs)} Official DLCs",
                    "esm": "",
                    "notes": "Mentioned in mod description",
                    "optional": False,
                    "satisfied": bool(profile["has_all_dlcs"]),
                }
            )

    missing_required = [
        item for item in dlc_items + mod_items if not item["satisfied"] and not item["optional"]
    ]
    missing_optional = [
        item for item in dlc_items + mod_items if not item["satisfied"] and item["optional"]
    ]

    return {
        "fetched": bool(raw_reqs.get("fetched")),
        "source": raw_reqs.get("source", ""),
        "dlc_requirements": dlc_items,
        "nexus_requirements": mod_items,
        "missing_required_count": len(missing_required),
        "missing_optional_count": len(missing_optional),
        "all_required_satisfied": len(missing_required) == 0,
    }


def _score_file_for_profile(
    file_obj: dict[str, Any],
    profile: dict[str, Any],
    newest_ts: int,
) -> dict[str, Any]:
    """Score a single Nexus file against the user's active Bethesda game runtime, DLCs, CC bundle, and mods."""
    spec = get_game(profile.get("game_id") or DEFAULT_GAME_ID)
    fid = int(file_obj.get("file_id") or file_obj.get("id") or 0)
    cat = str(file_obj.get("category_name") or "").upper()
    name = str(file_obj.get("name") or "")
    fname = str(file_obj.get("file_name") or "")
    desc = str(file_obj.get("description") or "")
    text = f"{name} {fname} {desc}"
    low = text.lower()

    score = 0
    reasons: list[str] = []
    warnings: list[str] = []

    # 1. Category base score
    if cat == "MAIN":
        score += 100
    elif cat == "UPDATE":
        score += 45
    elif cat == "OPTIONAL":
        score += 20
    elif cat == "MISCELLANEOUS":
        score += 5
    elif cat == "OLD_VERSION":
        score -= 40
    else:
        score += 10

    if file_obj.get("is_primary") and cat == "MAIN":
        score += 12
        reasons.append("Primary main file")

    # 2. Runtime version matching (game-specific)
    if spec.id == "fallout4":
        mentions_pre_ng = bool(
            re.search(r"\b(pre[- ]?next[- ]?gen|old[- ]?gen|og\b|1\.10\.163|downgrad)", low)
        )
        mentions_ng = bool(
            re.search(r"\b(next[- ]?gen|1\.10\.98\d|1\.11\.\d+|anniversary|\bng\b)", low)
        ) and not mentions_pre_ng

        if profile["is_next_gen"]:
            if mentions_ng:
                score += 45
                reasons.append(f"Built for Next-Gen ({profile['short_version']})")
            elif mentions_pre_ng:
                score -= 60
                warnings.append(f"Targets Pre-Next-Gen (1.10.163), you are on {profile['short_version']}")
        elif profile["is_pre_next_gen"]:
            if mentions_pre_ng:
                score += 65
                reasons.append("Built for Pre-Next-Gen (1.10.163)")
                if cat == "OLD_VERSION":
                    score += 45  # On 1.10.163, the compatible build is often in OLD_VERSION!
            elif mentions_ng:
                score -= 65
                warnings.append("Targets Next-Gen (1.10.980+), you are on 1.10.163")
    elif spec.id == "skyrimse":
        mentions_both_se_ae = bool(
            re.search(r"\b(?:se\s*[/&+]\s*ae|ae\s*[/&+]\s*se|se\s+and\s+ae|ae\s+and\s+se)\b", low)
        )
        low_no_skyrim_se = re.sub(r"\bskyrim\s+se\b", " ", low)
        ae_versions_found = re.findall(r"\b(1\.6\.\d{2,4})\b", low)
        mentions_ae_generic = bool(
            re.search(r"\b(?:1\.6(?:\.x\b|\+)|anniversary(?:\s+edition)?\b|ae\b)", low)
        )
        mentions_ae = bool(ae_versions_found) or mentions_ae_generic
        mentions_se_1597 = bool(
            re.search(r"\b(?:1\.5\.97\b|1\.5\.x\b|pre[- ]?ae\b|pre[- ]?anniversary\b|downgrad)", low)
        ) or (bool(re.search(r"\bse\b", low_no_skyrim_se)) and not mentions_ae)
        is_dual = mentions_both_se_ae or (mentions_se_1597 and mentions_ae)
        short_ver = str(profile.get("short_version") or "")

        if profile["is_next_gen"]:
            if is_dual:
                score += 35
                reasons.append(f"Supports Skyrim AE/SE ({short_ver or '1.6+'})")
            elif mentions_ae:
                if ae_versions_found and short_ver and re.fullmatch(r"1\.6\.\d+", short_ver):
                    user_tuple = tuple(int(x) for x in short_ver.split(".")[:3])
                    if short_ver in ae_versions_found:
                        score += 55
                        reasons.append(f"Matches Skyrim AE ({short_ver})")
                    elif any(
                        re.search(rf"\b{re.escape(v)}\s*(?:\+|and\s+(?:up|newer|above|higher)\b)", low)
                        and user_tuple >= tuple(int(x) for x in v.split(".")[:3])
                        for v in ae_versions_found
                    ):
                        score += 45
                        reasons.append(f"Built for Skyrim AE ({short_ver})")
                    else:
                        uniq_vers = ", ".join(dict.fromkeys(ae_versions_found))
                        score -= 30
                        warnings.append(f"Targets Skyrim AE ({uniq_vers}), you are on {short_ver}")
                else:
                    score += 45
                    reasons.append(f"Built for Skyrim AE ({short_ver or '1.6+'})")
            elif mentions_se_1597:
                score -= 60
                warnings.append(f"Targets Skyrim SE (1.5.97), you are on {short_ver or '1.6+'}")
        elif profile["is_pre_next_gen"]:
            if is_dual:
                score += 35
                reasons.append("Supports Skyrim SE/AE (1.5.97)")
            elif mentions_se_1597:
                score += 65
                reasons.append("Built for Skyrim SE (1.5.97)")
                if cat == "OLD_VERSION":
                    score += 45  # On 1.5.97, the compatible build is often in OLD_VERSION!
            elif mentions_ae:
                score -= 65
                warnings.append("Targets Skyrim AE (1.6+), you are on 1.5.97")
    elif spec.id == "starfield":
        short_ver = str(profile.get("short_version") or "")
        sf_versions_found = re.findall(r"\b(1\.(?:7|8|9|10|11|12|13|14|15|16|17)\.\d{1,4})\b", low)
        if sf_versions_found and short_ver and re.fullmatch(r"1\.\d+\.\d+", short_ver):
            user_tuple = tuple(int(x) for x in short_ver.split(".")[:3])
            if short_ver in sf_versions_found:
                score += 55
                reasons.append(f"Matches Starfield v{short_ver}")
            elif any(
                re.search(rf"\b{re.escape(v)}\s*(?:\+|and\s+(?:up|newer|above|higher)\b)", low)
                and user_tuple >= tuple(int(x) for x in v.split(".")[:3])
                for v in sf_versions_found
            ):
                score += 40
                reasons.append(f"Supports Starfield v{short_ver}")
            else:
                uniq_vers = ", ".join(dict.fromkeys(sf_versions_found))
                score -= 28
                warnings.append(f"Targets Starfield ({uniq_vers}), you are on {short_ver}")
    elif spec.id == "newvegas":
        mentions_ttw = bool(re.search(r"\b(ttw|tale\s+of\s+two\s+wastelands)\b", low))
        mentions_fnv_only = bool(re.search(r"\b(fnv\s+only|non[- ]?ttw|without\s+ttw)\b", low))
        if profile.get("has_ttw"):
            if mentions_ttw and not mentions_fnv_only:
                score += 45
                reasons.append("Built for Tale of Two Wastelands (TTW)")
            elif mentions_fnv_only:
                score -= 25
                warnings.append("Non-TTW variant (Tale of Two Wastelands detected)")
        else:
            if mentions_ttw and not mentions_fnv_only:
                score -= 45
                warnings.append("Targets Tale of Two Wastelands (TTW not detected)")
            elif mentions_fnv_only:
                score += 20
                reasons.append("Standard Fallout: New Vegas variant")
    elif spec.id == "fallout3":
        if re.search(r"\b(ttw|tale\s+of\s+two\s+wastelands)\b", low):
            score -= 35
            warnings.append("Targets Tale of Two Wastelands (FNV), not standalone Fallout 3")

    # 3. DLC matching
    mentions_all_dlc = bool(re.search(r"\b(all\s*dlcs?|goty|complete\s*edition|full\s*dlc)\b", low))
    mentions_no_dlc = bool(re.search(r"\b(no\s*dlcs?|without\s*dlc|vanilla\s*only|base\s*game\s*only)\b", low))

    mentioned_specific_dlcs: list[tuple[str, str]] = []
    for dlc_spec in spec.official_dlcs:
        if re.search(dlc_spec.pattern, low, re.I):
            mentioned_specific_dlcs.append((dlc_spec.esm, dlc_spec.display_name))

    dlc_total = int(profile.get("dlc_total", len(spec.official_dlcs)))
    if profile["configured"] and dlc_total > 0:
        dlc_word = "DLC" if dlc_total == 1 else "DLCs"
        if profile["has_all_dlcs"]:
            if mentions_all_dlc:
                score += 25
                reasons.append(f"Matches All {dlc_total} {dlc_word}")
            elif mentions_no_dlc:
                score -= 22
                warnings.append(f"No-DLC edition (you own all {dlc_total} {dlc_word})")
        else:
            if mentions_all_dlc:
                score -= 35
                warnings.append(
                    f"Requires all {dlc_total} {dlc_word} (you have {profile['dlc_count']}/{dlc_total})"
                )
            elif mentions_no_dlc:
                score += 25
                reasons.append("No DLC required")
            missing_spec = [
                canon for esm, canon in mentioned_specific_dlcs if esm.lower() not in profile["dlcs_lower"]
            ]
            if missing_spec:
                score -= 30
                warnings.append(f"Requires missing DLC: {', '.join(missing_spec)}")

    # 4. Bundled Creation Club content matching (FO4 Next-Gen CC / SSE AE Free CC)
    if spec.bundled_cc_plugins:
        cc_label = spec.bundled_cc_label or "Next-Gen CC"
        mentions_no_cc = bool(re.search(r"\b(no\s*(?:ng\s*)?cc|without\s*cc)\b", low))
        if spec.id == "fallout4":
            cc_pattern = r"\b(next[- ]?gen\s*cc|cc\s*bundle|with\s*cc|enclave\s*remnants)\b"
        else:
            cc_pattern = (
                r"\b(ae\s*(?:free\s*)?cc|cc\s*bundle|with\s*cc|creation\s*club\s*bundle|"
                r"rare\s*curios|saints\s*and\s*seducers)\b"
            )
        mentions_ng_cc = bool(re.search(cc_pattern, low)) and not mentions_no_cc

        if profile["configured"]:
            if profile["has_next_gen_cc"]:
                if mentions_ng_cc:
                    score += 22
                    reasons.append(f"Matches {cc_label} bundle")
                elif mentions_no_cc:
                    score -= 15
                    warnings.append(f"No-CC variant (you have the {cc_label} bundle)")
            else:
                if mentions_ng_cc:
                    score -= 30
                    warnings.append(f"Requires {cc_label} bundle (not detected)")
                elif mentions_no_cc:
                    score += 18
                    reasons.append(f"Does not require {cc_label}")

    # 5. Compatibility patch detection (for OPTIONAL / UPDATE files matching installed mods)
    is_patch_file = bool(re.search(r"\b(patch|compat|compatibility|hotfix|translation|spanish|french|german|russian|chinese|japanese|korean|polish|italian|portuguese|esp\s*replacer)\b", low))
    is_translation = bool(
        re.search(r"\b(translation|spanish|french|german|russian|chinese|japanese|korean|polish|italian|portuguese|turkish|czech|українська|русский|中文|日本語)\b", low)
    )
    if is_translation:
        score -= 45
        warnings.append("Translation file")
    elif is_patch_file and cat == "MAIN":
        # Avoid picking a tiny patch/addon over the core main archive if both are in MAIN
        score -= 18

    matched_installed_for_patch: list[str] = []
    if cat in ("OPTIONAL", "UPDATE") and not is_translation:
        for inst_name in profile["installed_mod_names"]:
            clean_inst = re.sub(r"[^a-z0-9 ]+", " ", inst_name.lower()).strip()
            if len(clean_inst) >= 5 and clean_inst in low:
                matched_installed_for_patch.append(inst_name)
                break

    # 6. FOMOD / Installer bonus (all-in-one installers usually adapt automatically)
    if re.search(r"\b(fomod|installer|all[- ]in[- ]one|aio)\b", low):
        score += 10
        reasons.append("All-in-one / FOMOD installer")

    # 7. Recency tie-breaker (up to +8 points for newest main upload)
    ts = int(file_obj.get("uploaded_timestamp") or 0)
    if newest_ts > 0 and ts > 0 and cat == "MAIN":
        if ts == newest_ts:
            score += 8
            reasons.append("Latest main upload")

    return {
        "file_id": fid,
        "name": name or fname or f"File #{fid}",
        "file_name": fname,
        "version": str(file_obj.get("version") or ""),
        "category": cat,
        "score": score,
        "reasons": reasons,
        "warnings": warnings,
        "is_mismatch": len(warnings) > 0 and score < 80,
        "matched_installed_mods": matched_installed_for_patch,
        "manual_url": str(file_obj.get("manual_url") or ""),
    }


def analyze_nexus_mod(
    mod_info: dict[str, Any],
    files: list[dict[str, Any]],
    config: AppConfig,
    store: StateStore,
    *,
    fetch_requirements_live: bool = True,
) -> dict[str, Any]:
    """Analyze a Nexus mod's requirements and recommend the best file(s) for the user's local game setup."""
    profile = build_local_profile(config, store)
    spec = get_game(profile.get("game_id") or DEFAULT_GAME_ID)
    mod_id = int(mod_info.get("mod_id") or 0)
    domain = str(mod_info.get("domain_name") or profile.get("nexus_domain") or GAME_DOMAIN)

    if fetch_requirements_live and mod_id > 0:
        raw_reqs = fetch_nexus_requirements(mod_id, domain, api_key=config.nexus_api_key)
    else:
        raw_reqs = {"fetched": False, "source": "offline", "nexus_requirements": [], "dlc_requirements": []}

    requirements = _evaluate_requirements(raw_reqs, mod_info, profile)

    visible = [
        f
        for f in files
        if str(f.get("category_name") or "").upper() not in ("REMOVED", "DELETED", "ARCHIVED")
    ]
    main_timestamps = [
        int(f.get("uploaded_timestamp") or 0)
        for f in visible
        if str(f.get("category_name") or "").upper() == "MAIN"
    ]
    newest_main_ts = max(main_timestamps) if main_timestamps else 0

    scored: list[dict[str, Any]] = []
    for f in visible:
        fid = int(f.get("file_id") or f.get("id") or 0)
        if not f.get("manual_url") and mod_id and fid:
            f = {**f, "manual_url": manual_nexus_download_url(domain, mod_id, fid)}
        scored.append(_score_file_for_profile(f, profile, newest_main_ts))

    # Pick #1 recommended primary file:
    # Always prefer MAIN files over OPTIONAL / UPDATE / MISCELLANEOUS patches.
    # Only consider OLD_VERSION as primary candidate when user is on Pre-Next-Gen (FO4 1.10.163)
    # or Skyrim SE (1.5.97) and an OLD_VERSION file explicitly targets it while MAIN targets newer builds.
    recommended_file: dict[str, Any] | None = None
    if scored:
        main_candidates = [x for x in scored if x["category"] == "MAIN"]
        if profile["is_pre_next_gen"]:
            pre_ng_olds = [
                x for x in scored
                if x["category"] == "OLD_VERSION"
                and any(("1.10.163" in r or "1.5.97" in r) for r in x["reasons"])
            ]
            pool = main_candidates + pre_ng_olds if (main_candidates or pre_ng_olds) else scored
        else:
            pool = main_candidates if main_candidates else scored

        ranked = sorted(
            pool,
            key=lambda x: (
                0 if re.search(r"\b(patch|hotfix|translation)\b", x["name"], re.I) else 1,
                x["score"],
                x["category"] == "MAIN",
            ),
            reverse=True,
        )
        recommended_file = ranked[0]

    # Pick recommended optional patches / updates (to install AFTER the main file!)
    recommended_extras: list[dict[str, Any]] = []
    cc_label = spec.bundled_cc_label or "Next-Gen CC"
    for item in scored:
        if recommended_file and item["file_id"] == recommended_file["file_id"]:
            continue
        if item["warnings"]:
            continue
        item_low = f"{item['name']} {item['file_name']}".lower()
        is_ng_cc_patch = (
            bool(spec.bundled_cc_plugins)
            and profile["has_next_gen_cc"]
            and item["category"] in ("OPTIONAL", "UPDATE")
            and bool(re.search(r"(next[- ]?gen\s*cc|ae\s*(?:free\s*)?cc|cc\s*bundle|creation\s*club)", item_low))
        )
        if item["category"] == "UPDATE":
            recommended_extras.append(
                {**item, "extra_reason": "Official Update file (install after main file)"}
            )
        elif is_ng_cc_patch:
            recommended_extras.append(
                {**item, "extra_reason": f"Matches your {cc_label} Bundle (install after main file)"}
            )
        elif item["matched_installed_mods"]:
            recommended_extras.append(
                {
                    **item,
                    "extra_reason": f"Compatibility patch for installed mod: {', '.join(item['matched_installed_mods'])} (install after main file)",
                }
            )

    file_advice_by_id: dict[str, dict[str, Any]] = {}
    rec_id = recommended_file["file_id"] if recommended_file else None
    extra_ids = {e["file_id"] for e in recommended_extras}
    for item in scored:
        fid = item["file_id"]
        file_advice_by_id[str(fid)] = {
            "is_recommended": fid == rec_id,
            "is_recommended_extra": fid in extra_ids,
            "is_mismatch": item["is_mismatch"] and fid != rec_id,
            "reasons": item["reasons"],
            "warnings": item["warnings"],
            "score": item["score"],
        }

    # Build a crisp summary verdict
    if not profile["configured"]:
        verdict = f"Configure your {profile.get('game_name') or 'game'} path in Setup & Health for tailored version/DLC matching."
        verdict_level = "info"
    elif requirements["missing_required_count"] > 0:
        verdict = (
            f"Missing {requirements['missing_required_count']} required dependency/dependencies — "
            "grab those first, then install the recommended file below."
        )
        verdict_level = "warn"
    elif recommended_file and recommended_file["warnings"]:
        verdict = (
            f"Best available match is '{recommended_file['name']}', "
            f"but check note: {recommended_file['warnings'][0]}"
        )
        verdict_level = "warn"
    elif recommended_file:
        verdict = f"Ready for your setup — VaultLink recommends '{recommended_file['name']}'."
        verdict_level = "ok"
    else:
        verdict = "No downloadable files found for this mod."
        verdict_level = "info"

    return {
        "verdict": verdict,
        "verdict_level": verdict_level,
        "profile_summary": {
            "configured": profile["configured"],
            "short_version": profile["short_version"],
            "edition": profile["edition"],
            "is_next_gen": profile["is_next_gen"],
            "is_pre_next_gen": profile["is_pre_next_gen"],
            "dlc_count": profile["dlc_count"],
            "dlc_total": profile["dlc_total"],
            "has_all_dlcs": profile["has_all_dlcs"],
            "has_next_gen_cc": profile["has_next_gen_cc"],
            "f4se_installed": profile["f4se_installed"],
        },
        "requirements": requirements,
        "recommended_file": recommended_file,
        "recommended_extras": recommended_extras,
        "file_advice": file_advice_by_id,
    }
_NEXUS_ARCHIVE_MODID_RE = re.compile(r"-(\d{2,7})-(?:\d|[A-Za-z])")


def infer_nexus_mod_id_from_filename(filename: str) -> int | None:
    """Extract Nexus mod ID from standard Nexus archive names like 'ModName-106373-1-0.7z'."""
    stem = Path(filename).stem
    m = _NEXUS_ARCHIVE_MODID_RE.search(stem)
    if not m:
        return None
    try:
        mid = int(m.group(1))
        return mid if mid > 0 else None
    except ValueError:
        return None


def check_archive_dependencies(
    extract_dir: Path,
    config: AppConfig,
    store: StateStore,
    *,
    nexus_mod_id: int | None = None,
    domain: str = "",
    archive_name: str = "",
    has_fomod: bool = False,
    fetch_nexus: bool = True,
) -> dict[str, Any]:
    """Inspect an extracted mod archive for missing plugin masters, Script Extender DLLs, DLCs, and Nexus reqs."""
    spec = get_game(config.active_game)
    eff_domain = domain or spec.nexus_domain
    se_dir_part = spec.se_plugins_dir[0].lower() if spec.se_plugins_dir else "f4se"
    profile = build_local_profile(config, store)

    # Collect all plugins currently available in Data/ + enabled staged mods + inside this archive
    available_plugins: set[str] = set(profile["installed_plugins"])
    for row in store.get_enabled_mod_files():
        rel = str(row.get("norm_path") or "")
        if rel.endswith((".esm", ".esl", ".esp")):
            available_plugins.add(Path(rel).name.lower())

    archive_plugin_paths: list[Path] = []
    has_f4se_dll = False
    if not has_fomod and extract_dir.is_dir():
        for p in sorted(extract_dir.rglob("*")):
            if not p.is_file():
                continue
            parts_low = [part.lower() for part in p.relative_to(extract_dir).parts]
            if "__macosx" in parts_low or "fomod" in parts_low:
                continue
            if p.suffix.lower() in (".esm", ".esl", ".esp"):
                archive_plugin_paths.append(p)
                available_plugins.add(p.name.lower())
            if p.suffix.lower() == ".dll" and se_dir_part in parts_low and "plugins" in parts_low:
                has_f4se_dll = True

    # 1. Check binary TES4 MAST headers on every plugin in the archive
    missing_masters: list[dict[str, str]] = []
    seen_mm: set[tuple[str, str]] = set()
    for ppath in archive_plugin_paths:
        info = inspect_plugin_header(ppath, game_id=spec.id)
        for mast in info.get("masters", []):
            m_low = str(mast).lower()
            if m_low not in available_plugins:
                key = (ppath.name.lower(), m_low)
                if key not in seen_mm:
                    seen_mm.add(key)
                    missing_masters.append({"plugin": ppath.name, "master": str(mast)})

    # 2. Check Script Extender native plugin DLL requirement
    missing_f4se = bool(has_f4se_dll and not profile["f4se_installed"])

    # 3. Check Nexus GraphQL requirements (if nexus_mod_id is known or inferred from filename)
    effective_mod_id = nexus_mod_id or (infer_nexus_mod_id_from_filename(archive_name) if archive_name else None)
    missing_dlcs: list[dict[str, Any]] = []
    missing_nexus_reqs: list[dict[str, Any]] = []

    if fetch_nexus and effective_mod_id:
        raw_reqs = fetch_nexus_requirements(int(effective_mod_id), eff_domain, api_key=config.nexus_api_key)
        if raw_reqs.get("fetched"):
            evaluated = _evaluate_requirements(raw_reqs, {}, profile)
            for d in evaluated["dlc_requirements"]:
                if not d["satisfied"] and not d["optional"]:
                    missing_dlcs.append(d)
            for nr in evaluated["nexus_requirements"]:
                if not nr["satisfied"] and not nr["optional"]:
                    if nr.get("is_f4se"):
                        missing_f4se = True
                    else:
                        missing_nexus_reqs.append(nr)

    hard_missing_count = len(missing_masters) + (1 if missing_f4se else 0) + len(missing_dlcs)
    missing_count = hard_missing_count + len(missing_nexus_reqs)
    has_missing = missing_count > 0
    has_hard_missing = hard_missing_count > 0

    parts: list[str] = []
    if missing_masters:
        parts.append(f"{len(missing_masters)} missing plugin master(s)")
    if missing_f4se:
        parts.append(f"{spec.se_name or 'Script Extender'} required")
    if missing_dlcs:
        parts.append(f"{len(missing_dlcs)} missing DLC(s)")
    if missing_nexus_reqs:
        parts.append(f"{len(missing_nexus_reqs)} missing Nexus mod requirement(s)")

    summary = (
        "Missing dependencies detected: " + ", ".join(parts) + "."
        if has_missing
        else "All detected dependencies are satisfied."
    )

    return {
        "has_missing": has_missing,
        "has_hard_missing": has_hard_missing,
        "hard_missing_count": hard_missing_count,
        "missing_count": missing_count,
        "missing_masters": missing_masters,
        "missing_f4se": missing_f4se,
        "missing_se": missing_f4se,
        "se_name": spec.se_name,
        "missing_dlcs": missing_dlcs,
        "missing_nexus_reqs": missing_nexus_reqs,
        "nexus_mod_id": effective_mod_id,
        "summary": summary,
    }
_REQS_CACHE_TTL_SEC = 6 * 3600  # 6 hours


def _reqs_cache_path() -> Path:
    return get_app_paths()["cache_dir"] / "nexus_reqs_cache.json"


def _load_reqs_cache() -> dict[str, Any]:
    p = _reqs_cache_path()
    if not p.is_file():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _save_reqs_cache(cache: dict[str, Any]) -> None:
    p = _reqs_cache_path()
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(cache, indent=2), encoding="utf-8")
    except OSError:
        pass


def fetch_nexus_requirements_cached(
    mod_id: int,
    domain: str = GAME_DOMAIN,
    *,
    api_key: str = "",
    timeout: float = 8.0,
) -> dict[str, Any]:
    """Fetch Nexus GraphQL requirements with a local disk cache so Deploy stays fast."""
    key = f"{domain.lower()}:{int(mod_id)}"
    cache = _load_reqs_cache()
    now = time.time()
    cached = cache.get(key)
    if isinstance(cached, dict) and (now - float(cached.get("_cached_at", 0))) < _REQS_CACHE_TTL_SEC:
        return dict(cached.get("payload") or {})

    res = fetch_nexus_requirements(mod_id, domain, api_key=api_key, timeout=timeout)
    if res.get("fetched"):
        cache[key] = {"_cached_at": now, "payload": res}
        _save_reqs_cache(cache)
    return res


def check_all_enabled_mods_dependencies(
    config: AppConfig,
    store: StateStore,
    *,
    fetch_nexus: bool = True,
) -> dict[str, Any]:
    """Audit ALL currently enabled installed mods for missing plugin masters, Script Extender, DLCs, and Nexus reqs."""
    spec = get_game(config.active_game)
    se_dll_substr = (
        "/".join(spec.se_plugins_dir).lower() + "/" if spec.se_plugins_dir else "f4se/plugins/"
    )
    profile = build_local_profile(config, store)
    mods = [m for m in store.list_mods() if m.get("enabled")]

    deployed_mod_ids = {int(d["mod_id"]) for d in store.list_deployed_files()}
    enabled_mod_ids = {int(m["id"]) for m in mods}
    disabled_deployed_plugins = {
        Path(str(d["norm_path"])).name.lower()
        for d in store.list_deployed_files()
        if int(d["mod_id"]) not in enabled_mod_ids
        and str(d["norm_path"]).endswith((".esm", ".esl", ".esp"))
    }

    available_plugins: set[str] = {
        p for p in profile["installed_plugins"] if p not in disabled_deployed_plugins
    }
    mod_files_by_id: dict[int, list[dict[str, Any]]] = {}
    for m in mods:
        mid = int(m["id"])
        files = store.get_mod_files(mid)
        mod_files_by_id[mid] = files
        for f in files:
            norm = str(f.get("norm_path") or "")
            if norm.endswith((".esm", ".esl", ".esp")):
                available_plugins.add(Path(norm).name.lower())

    issues: list[dict[str, Any]] = []
    total_missing = 0

    for m in mods:
        mid = int(m["id"])
        mod_name = str(m.get("name") or f"Mod #{mid}")
        staging = Path(str(m.get("staging_path") or ""))
        files = mod_files_by_id.get(mid, [])

        missing_masters: list[dict[str, str]] = []
        seen_mm: set[tuple[str, str]] = set()
        has_f4se_dll = False

        for f in files:
            norm = str(f.get("norm_path") or "")
            rel = str(f.get("rel_path") or "")
            if norm.endswith(".dll") and se_dll_substr in norm:
                has_f4se_dll = True
            if norm.endswith((".esm", ".esl", ".esp")):
                plugin_path = staging / rel
                if plugin_path.is_file():
                    info = inspect_plugin_header(plugin_path, game_id=spec.id)
                    for mast in info.get("masters", []):
                        m_low = str(mast).lower()
                        if m_low not in available_plugins:
                            key = (plugin_path.name.lower(), m_low)
                            if key not in seen_mm:
                                seen_mm.add(key)
                                missing_masters.append({"plugin": plugin_path.name, "master": str(mast)})

        missing_f4se = bool(has_f4se_dll and not profile["f4se_installed"])
        missing_dlcs: list[dict[str, Any]] = []
        missing_nexus_reqs: list[dict[str, Any]] = []

        nmid = m.get("nexus_mod_id")
        if not nmid and m.get("archive_path"):
            nmid = infer_nexus_mod_id_from_filename(Path(str(m["archive_path"])).name)
        domain = str(m.get("nexus_domain") or spec.nexus_domain)

        if fetch_nexus and nmid:
            raw_reqs = fetch_nexus_requirements_cached(
                int(nmid),
                domain,
                api_key=config.nexus_api_key,
            )
            if raw_reqs.get("fetched"):
                evaluated = _evaluate_requirements(raw_reqs, {}, profile)
                for d in evaluated["dlc_requirements"]:
                    if not d["satisfied"] and not d["optional"]:
                        missing_dlcs.append(d)
                for nr in evaluated["nexus_requirements"]:
                    if not nr["satisfied"] and not nr["optional"]:
                        if nr.get("is_f4se"):
                            missing_f4se = True
                        else:
                            missing_nexus_reqs.append(nr)

        mod_missing_count = (
            len(missing_masters)
            + (1 if missing_f4se else 0)
            + len(missing_dlcs)
            + len(missing_nexus_reqs)
        )
        if mod_missing_count > 0:
            total_missing += mod_missing_count
            issues.append(
                {
                    "mod_id": mid,
                    "mod_name": mod_name,
                    "nexus_mod_id": int(nmid) if nmid else None,
                    "missing_count": mod_missing_count,
                    "missing_masters": missing_masters,
                    "missing_f4se": missing_f4se,
                    "missing_se": missing_f4se,
                    "se_name": spec.se_name,
                    "missing_dlcs": missing_dlcs,
                    "missing_nexus_reqs": missing_nexus_reqs,
                }
            )

    has_missing = len(issues) > 0
    if has_missing:
        summary = (
            f"{len(issues)} enabled mod(s) have {total_missing} missing dependency/dependencies."
        )
    else:
        summary = f"All {len(mods)} enabled mod(s) passed dependency checks."

    return {
        "has_missing": has_missing,
        "checked_mod_count": len(mods),
        "affected_mod_count": len(issues),
        "total_missing_count": total_missing,
        "issues": issues,
        "summary": summary,
    }
