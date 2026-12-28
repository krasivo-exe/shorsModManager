"""Nexus Mods Collections (v2 GraphQL + manifest.7z) support for Premium accounts."""

from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Callable

from . import APP_NAME, APP_VERSION, GAME_DOMAIN
from .archive import ArchiveError, analyze_extracted_layout, extract_archive, stage_directory
from .config import AppConfig, ConfigManager, StateStore
from .deployer import DeployError, deploy_mods, uninstall_mod
from .f4se import get_f4se_status, install_f4se_from_archive, is_f4se_directory
from .fomod import FomodError, install_fomod, parse_fomod
from .games import game_spec_to_dict, get_game, get_game_by_nexus_domain
from .nexus import (
    NexusAPIError,
    NexusClient,
    _extract_extension_from_url,
    _has_archive_extension,
    _sanitize_filename,
    _unique_dest_path,
    collection_web_url,
    open_download_url,
    parse_collection_input,
)
from .paths import find_case_insensitive

NEXUS_GRAPHQL_URL = "https://api.nexusmods.com/v2/graphql"
NEXUS_API_HOST = "api.nexusmods.com"

_COLLECTION_SORT_MAP: dict[str, str] = {
    "endorsements": "endorsements",
    "downloads": "downloads",
    "rating": "rating",
    "recent_rating": "recentRating",
    "updated": "updatedAt",
    "created": "createdAt",
    "relevance": "relevance",
}

_BROWSE_COLLECTIONS_QUERY = """
query BrowseCollections(
  $filter: CollectionsSearchFilter
  $sort: [CollectionsSearchSort!]
  $count: Int
  $offset: Int
) {
  collectionsV2(filter: $filter, sort: $sort, count: $count, offset: $offset) {
    totalCount
    nodes {
      id
      slug
      name
      summary
      endorsements
      totalDownloads
      overallRating
      overallRatingCount
      user {
        name
      }
      game {
        domainName
        name
      }
      tileImage {
        url
      }
      latestPublishedRevision {
        revisionNumber
        modCount
        totalSize
        adultContent
        gameVersions {
          reference
        }
      }
    }
  }
}
"""

_GET_COLLECTION_REVISION_QUERY = """
query GetCollectionRevision(
  $slug: String!
  $revision: Int
  $domainName: String
  $viewAdultContent: Boolean
) {
  collectionRevision(
    slug: $slug
    revision: $revision
    domainName: $domainName
    viewAdultContent: $viewAdultContent
  ) {
    id
    revisionNumber
    revisionStatus
    downloadLink
    fileSize
    totalSize
    modCount
    adultContent
    installationInfo
    gameVersions {
      reference
    }
    collection {
      id
      slug
      name
      summary
      description
      endorsements
      totalDownloads
      overallRating
      overallRatingCount
      user {
        name
      }
      game {
        domainName
        name
      }
      tileImage {
        url
      }
      latestPublishedRevision {
        revisionNumber
      }
    }
    externalResources {
      id
      name
      author
      version
      optional
      resourceType
      resourceUrl
    }
    modFiles {
      fileId
      optional
      updatePolicy
      version
      file {
        fileId
        name
        uri
        sizeInBytes
        version
        modId
        mod {
          modId
          name
          author
          version
          summary
          pictureUrl
          adultContent
          game {
            domainName
          }
        }
      }
    }
  }
}
"""


def _make_item_key(item: dict[str, Any]) -> str:
    """Return a stable, manifest-order-independent identity key for a collection item."""
    src = str(item.get("source_type") or "nexus").strip().lower()
    mid = item.get("nexus_mod_id")
    fid = item.get("nexus_file_id")
    if src == "nexus" and mid and fid:
        return f"nexus:{int(mid)}:{int(fid)}"
    ext_url = str(item.get("external_url") or "").strip().lower()
    if ext_url:
        return f"ext:{ext_url}"
    name = str(item.get("mod_name") or item.get("name") or "").strip().lower()
    fname = str(item.get("file_name") or "").strip().lower()
    return f"{src}:{name}:{fname}"


def _safe_int(val: Any, default: int = 0) -> int:
    try:
        if val is None or val == "":
            return default
        return int(val)
    except (TypeError, ValueError):
        return default


def _normalize_ver(ver: str) -> tuple[int, ...]:
    parts = [int(p) for p in re.findall(r"\d+", str(ver or ""))]
    while len(parts) > 3 and parts[-1] == 0:
        parts.pop()
    return tuple(parts)


def check_collection_compatibility(
    game_versions: list[str],
    cfg: AppConfig,
) -> dict[str, Any]:
    """Compare a collection's target game versions against the installed executable version."""
    targets = [str(v).strip() for v in (game_versions or []) if str(v).strip()]
    se_status = get_f4se_status(cfg)
    installed_runtime = str(se_status.get("game_runtime") or "").strip()
    installed_edition = str(se_status.get("game_edition") or "").strip()

    if not targets:
        return {
            "status": "unknown",
            "installed_version": installed_runtime,
            "installed_edition": installed_edition,
            "target_versions": [],
            "message": "Collection does not specify a required game runtime version.",
        }

    if not installed_runtime or installed_runtime == "unknown":
        return {
            "status": "unknown",
            "installed_version": "",
            "installed_edition": installed_edition,
            "target_versions": targets,
            "message": f"Collection targets game version {', '.join(targets)} (configure your game path to verify).",
        }

    inst_norm = _normalize_ver(installed_runtime)
    matched = any(_normalize_ver(t) == inst_norm for t in targets)
    if matched:
        return {
            "status": "match",
            "installed_version": installed_runtime,
            "installed_edition": installed_edition,
            "target_versions": targets,
            "message": f"Matches your installed game version ({installed_runtime}).",
        }

    return {
        "status": "mismatch",
        "installed_version": installed_runtime,
        "installed_edition": installed_edition,
        "target_versions": targets,
        "message": (
            f"Version mismatch: Collection targets {', '.join(targets)}, "
            f"but your installed game is {installed_runtime} ({installed_edition})."
        ),
    }


def _validate_nexus_api_url(path_or_url: str) -> str:
    raw = (path_or_url or "").strip()
    if not raw:
        raise ValueError("Missing Nexus API download link.")
    if raw.startswith("/"):
        raw = f"https://{NEXUS_API_HOST}{raw}"
    parts = urllib.parse.urlsplit(raw)
    if parts.scheme.lower() != "https":
        raise ValueError(f"Refused non-HTTPS Nexus API URL: {raw!r}")
    host = (parts.hostname or "").lower()
    if host != NEXUS_API_HOST and not host.endswith(".nexusmods.com"):
        raise ValueError(f"Refused unexpected host for Nexus collection link: {host!r}")
    return raw


class NexusGraphQLClient:
    """Thread-safe pure-stdlib client for the Nexus Mods v2 GraphQL API."""

    ENDPOINT = NEXUS_GRAPHQL_URL

    def __init__(self, api_key: str = "", timeout: float = 25.0) -> None:
        self.api_key = api_key
        self.timeout = timeout

    def _headers(self, *, include_content_type: bool = True) -> dict[str, str]:
        hdrs = {
            "Accept": "application/json",
            "Application-Name": APP_NAME,
            "Application-Version": APP_VERSION,
            "User-Agent": f"{APP_NAME}/{APP_VERSION} (Linux)",
        }
        if include_content_type:
            hdrs["Content-Type"] = "application/json"
        if self.api_key:
            hdrs["apikey"] = self.api_key
        return hdrs

    def execute(self, query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        payload = json.dumps({"query": query, "variables": variables or {}}).encode("utf-8")
        req = urllib.request.Request(
            self.ENDPOINT,
            data=payload,
            headers=self._headers(include_content_type=True),
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            body = ""
            try:
                body = exc.read().decode("utf-8", errors="replace")
            except Exception:
                pass
            raise NexusAPIError(
                f"Nexus GraphQL API error (HTTP {exc.code}: {exc.reason}).",
                status_code=exc.code,
                raw_body=body,
            ) from exc
        except urllib.error.URLError as exc:
            raise NexusAPIError(
                f"Unable to reach Nexus Mods GraphQL API: {exc.reason}",
                status_code=0,
            ) from exc
        except (TimeoutError, OSError) as exc:
            raise NexusAPIError(
                f"Network error contacting Nexus Mods GraphQL API: {exc}",
                status_code=0,
            ) from exc

        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise NexusAPIError(
                f"Invalid JSON returned from Nexus GraphQL API: {exc}",
                status_code=502,
                raw_body=raw,
            ) from exc

        if isinstance(parsed, dict) and parsed.get("errors"):
            errs = parsed["errors"]
            first_msg = ""
            if isinstance(errs, list) and errs:
                first_msg = str((errs[0] or {}).get("message") or errs[0])
            else:
                first_msg = str(errs)
            status_code = 404 if "not found" in first_msg.lower() else 400
            raise NexusAPIError(
                f"Nexus Mods GraphQL error: {first_msg}",
                status_code=status_code,
                raw_body=raw,
            )

        data = parsed.get("data") if isinstance(parsed, dict) else None
        return data if isinstance(data, dict) else {}

    def browse_collections(
        self,
        domain: str = GAME_DOMAIN,
        *,
        search: str = "",
        sort: str = "endorsements",
        count: int = 12,
        offset: int = 0,
        include_adult: bool = True,
    ) -> dict[str, Any]:
        flt: dict[str, Any] = {
            "gameDomain": [{"value": domain or GAME_DOMAIN, "op": "EQUALS"}],
        }
        q_str = (search or "").strip()
        if q_str:
            flt["generalSearch"] = [{"value": q_str, "op": "WILDCARD"}]
        if not include_adult:
            flt["adultContent"] = [{"value": False, "op": "EQUALS"}]

        sort_key = _COLLECTION_SORT_MAP.get((sort or "endorsements").strip().lower(), "endorsements")
        variables = {
            "filter": flt,
            "sort": [{sort_key: {"direction": "DESC"}}],
            "count": max(1, min(30, int(count))),
            "offset": max(0, int(offset)),
        }
        data = self.execute(_BROWSE_COLLECTIONS_QUERY, variables)
        page = data.get("collectionsV2") or {}
        nodes = page.get("nodes") or []
        results: list[dict[str, Any]] = []
        for node in nodes:
            if not isinstance(node, dict):
                continue
            rev = node.get("latestPublishedRevision") or {}
            game_info = node.get("game") or {}
            g_domain = str(game_info.get("domainName") or domain or GAME_DOMAIN)
            slug = str(node.get("slug") or "")
            rev_num = _safe_int(rev.get("revisionNumber"), 1)
            g_vers = [
                str(gv.get("reference") or "")
                for gv in (rev.get("gameVersions") or [])
                if isinstance(gv, dict) and gv.get("reference")
            ]
            results.append(
                {
                    "id": _safe_int(node.get("id")),
                    "slug": slug,
                    "name": str(node.get("name") or slug),
                    "summary": str(node.get("summary") or ""),
                    "author": str((node.get("user") or {}).get("name") or "Unknown"),
                    "domain": g_domain,
                    "game_name": str(game_info.get("name") or g_domain),
                    "picture_url": str((node.get("tileImage") or {}).get("url") or ""),
                    "endorsements": _safe_int(node.get("endorsements")),
                    "total_downloads": _safe_int(node.get("totalDownloads")),
                    "overall_rating": str(node.get("overallRating") or ""),
                    "overall_rating_count": _safe_int(node.get("overallRatingCount")),
                    "latest_revision": rev_num,
                    "mod_count": _safe_int(rev.get("modCount")),
                    "total_size": _safe_int(rev.get("totalSize")),
                    "adult_content": bool(rev.get("adultContent")),
                    "game_versions": g_vers,
                    "web_url": collection_web_url(g_domain, slug),
                }
            )
        return {
            "total_count": _safe_int(page.get("totalCount"), len(results)),
            "collections": results,
            "offset": variables["offset"],
            "count": variables["count"],
        }

    def get_collection_revision(
        self,
        slug: str,
        *,
        domain: str | None = None,
        revision: int | None = None,
        include_adult: bool = True,
    ) -> dict[str, Any]:
        variables: dict[str, Any] = {
            "slug": slug,
            "revision": int(revision) if revision is not None else None,
            "domainName": domain or None,
            "viewAdultContent": bool(include_adult),
        }
        data = self.execute(_GET_COLLECTION_REVISION_QUERY, variables)
        cr = data.get("collectionRevision")
        if not isinstance(cr, dict):
            raise NexusAPIError(
                f"Collection '{slug}' (revision {revision or 'latest'}) was not found on Nexus Mods.",
                status_code=404,
            )
        return cr

    def resolve_revision_download_url(self, download_link: str) -> str:
        """Resolve a CollectionRevision.downloadLink path into a signed HTTPS CDN URL."""
        if not self.api_key:
            raise NexusAPIError(
                "Nexus Mods API key is required to download collection manifests.",
                status_code=401,
            )
        url = _validate_nexus_api_url(download_link)
        req = urllib.request.Request(
            url,
            headers=self._headers(include_content_type=False),
            method="GET",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            body = ""
            try:
                body = exc.read().decode("utf-8", errors="replace")
            except Exception:
                pass
            raise NexusAPIError(
                f"Failed to resolve collection manifest download link (HTTP {exc.code}).",
                status_code=exc.code,
                is_premium_required=(exc.code == 403),
                raw_body=body,
            ) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise NexusAPIError(
                f"Unable to reach Nexus API for collection manifest: {exc}",
                status_code=0,
            ) from exc

        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise NexusAPIError(f"Invalid manifest download_link JSON: {exc}", status_code=502) from exc

        links: list[Any] = []
        if isinstance(parsed, dict):
            dl = parsed.get("download_links")
            if isinstance(dl, list):
                links = dl
            elif parsed.get("URI") or parsed.get("uri"):
                links = [parsed]
        elif isinstance(parsed, list):
            links = parsed

        for item in links:
            if isinstance(item, dict):
                uri = item.get("URI") or item.get("uri")
                if uri:
                    return str(uri)
        raise NexusAPIError(
            "Nexus Mods returned no CDN download URL for this collection manifest.",
            status_code=502,
        )


# ================= COLLECTION MANIFEST & FOMOD MAPPING =================


def parse_collection_manifest(extracted_dir: Path) -> dict[str, Any]:
    """Parse an extracted Nexus collection `.7z` directory containing `collection.json`."""
    extracted_dir = Path(extracted_dir)
    manifest_file = find_case_insensitive(extracted_dir, "collection.json")
    if manifest_file is None or not manifest_file.is_file():
        # Check one directory deep in case archive wrapped collection.json in a folder
        for child in extracted_dir.iterdir():
            if child.is_dir():
                nested = find_case_insensitive(child, "collection.json")
                if nested is not None and nested.is_file():
                    manifest_file = nested
                    extracted_dir = child
                    break
    if manifest_file is None or not manifest_file.is_file():
        raise ArchiveError("Collection archive does not contain a collection.json manifest.")

    try:
        raw = json.loads(manifest_file.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ArchiveError(f"Invalid collection.json manifest: {exc}") from exc
    if not isinstance(raw, dict):
        raise ArchiveError("collection.json root must be a JSON object.")

    info = raw.get("info") if isinstance(raw.get("info"), dict) else {}
    raw_mods = raw.get("mods") if isinstance(raw.get("mods"), list) else []
    raw_rules = raw.get("modRules") if isinstance(raw.get("modRules"), list) else []
    raw_plugins = raw.get("plugins") if isinstance(raw.get("plugins"), list) else []

    bundled_root = find_case_insensitive(extracted_dir, "bundled")

    mods: list[dict[str, Any]] = []
    for idx, entry in enumerate(raw_mods):
        if not isinstance(entry, dict):
            continue
        source = entry.get("source") if isinstance(entry.get("source"), dict) else {}
        src_type = str(source.get("type") or "nexus").strip().lower()
        mod_id = _safe_int(source.get("modId"), 0) or None
        file_id = _safe_int(source.get("fileId"), 0) or None
        domain = str(entry.get("domainName") or info.get("domainName") or GAME_DOMAIN).strip().lower()
        phase = _safe_int(entry.get("phase"), 0)
        optional = bool(entry.get("optional", False))
        name = str(entry.get("name") or source.get("logicalFilename") or f"Collection Mod #{idx + 1}").strip()
        file_name = str(source.get("logicalFilename") or source.get("fileExpression") or "").strip()
        version = str(entry.get("version") or "").strip()
        author = str(entry.get("author") or "").strip()
        size_bytes = _safe_int(source.get("fileSize"), 0)
        ext_url = str(source.get("url") or "").strip()
        choices = entry.get("choices") if isinstance(entry.get("choices"), dict) else None

        bundled_path = ""
        if src_type == "bundle":
            raw_bpath = str(source.get("bundledPath") or name).strip()
            candidate: Path | None = None
            if bundled_root and bundled_root.is_dir():
                candidate = find_case_insensitive(bundled_root, raw_bpath)
                if candidate is None:
                    candidate = find_case_insensitive(bundled_root, name)
            if candidate is None:
                direct_cand = extracted_dir / raw_bpath
                if direct_cand.exists():
                    candidate = direct_cand
            if candidate is not None:
                try:
                    if candidate.resolve().is_relative_to(extracted_dir.resolve()):
                        bundled_path = str(candidate.resolve())
                except OSError:
                    pass

        mods.append(
            {
                "manifest_index": idx,
                "name": name,
                "file_name": file_name,
                "version": version,
                "author": author,
                "domain": domain,
                "source_type": src_type,
                "nexus_mod_id": mod_id,
                "nexus_file_id": file_id,
                "external_url": ext_url,
                "size_bytes": size_bytes,
                "phase": phase,
                "optional": optional,
                "choices": choices,
                "bundled_path": bundled_path,
            }
        )

    return {
        "info": info,
        "mods": mods,
        "mod_rules": [r for r in raw_rules if isinstance(r, dict)],
        "plugins": [p for p in raw_plugins if isinstance(p, dict)],
        "extracted_dir": str(extracted_dir),
    }


def map_collection_fomod_choices(
    fomod_spec: dict[str, Any],
    choices_obj: dict[str, Any] | None,
) -> dict[str, list[int]]:
    """Map Vortex collection.json FOMOD `choices` onto VaultLink's `{"step:group": [pluginIdx]}` format.

    Falls back cleanly to each group's default selections for any step/group not matched.
    """
    steps = fomod_spec.get("steps") if isinstance(fomod_spec, dict) else []
    if not isinstance(steps, list):
        return {}

    # Build baseline defaults from parsed FOMOD
    result: dict[str, list[int]] = {}
    for s_idx, step in enumerate(steps):
        for g_idx, group in enumerate(step.get("groups") or []):
            plugins = group.get("plugins") or []
            defaults = [
                p_idx
                for p_idx, p in enumerate(plugins)
                if p.get("default_selected") and p.get("type_descriptor") != "NotUsable"
            ]
            result[f"{s_idx}:{g_idx}"] = defaults

    if not isinstance(choices_obj, dict):
        return result
    if str(choices_obj.get("type") or "").strip().lower() not in ("fomod", ""):
        return result

    saved_steps = choices_obj.get("options")
    if not isinstance(saved_steps, list):
        return result

    for saved_idx, saved_step in enumerate(saved_steps):
        if not isinstance(saved_step, dict):
            continue
        saved_step_name = str(saved_step.get("name") or "").strip().lower()
        target_s_idx: int | None = None
        if saved_step_name:
            for idx, st in enumerate(steps):
                if str(st.get("name") or "").strip().lower() == saved_step_name:
                    target_s_idx = idx
                    break
        if target_s_idx is None and saved_idx < len(steps):
            target_s_idx = saved_idx
        if target_s_idx is None:
            continue

        target_groups = steps[target_s_idx].get("groups") or []
        saved_groups = saved_step.get("groups") or []
        if not isinstance(saved_groups, list):
            continue

        for saved_g_idx, saved_group in enumerate(saved_groups):
            if not isinstance(saved_group, dict):
                continue
            saved_g_name = str(saved_group.get("name") or "").strip().lower()
            target_g_idx: int | None = None
            if saved_g_name:
                for idx, grp in enumerate(target_groups):
                    if str(grp.get("name") or "").strip().lower() == saved_g_name:
                        target_g_idx = idx
                        break
            if target_g_idx is None and saved_g_idx < len(target_groups):
                target_g_idx = saved_g_idx
            if target_g_idx is None:
                continue

            group_spec = target_groups[target_g_idx]
            plugins = group_spec.get("plugins") or []
            g_type = str(group_spec.get("type") or "SelectAny").strip()
            saved_choices = saved_group.get("choices")
            if not isinstance(saved_choices, list):
                continue

            matched_indices: list[int] = []
            seen: set[int] = set()
            for ch in saved_choices:
                if not isinstance(ch, dict):
                    continue
                ch_name = str(ch.get("name") or "").strip().lower()
                picked: int | None = None
                if ch_name:
                    for p_idx, plug in enumerate(plugins):
                        if str(plug.get("name") or "").strip().lower() == ch_name:
                            picked = p_idx
                            break
                if picked is None and ch.get("idx") is not None:
                    raw_i = _safe_int(ch.get("idx"), -1)
                    if 0 <= raw_i < len(plugins):
                        picked = raw_i
                if picked is not None and picked not in seen:
                    if plugins[picked].get("type_descriptor") != "NotUsable":
                        seen.add(picked)
                        matched_indices.append(picked)

            # Enforce FOMOD group cardinality constraints
            if g_type == "SelectAll":
                matched_indices = [
                    i for i, p in enumerate(plugins) if p.get("type_descriptor") != "NotUsable"
                ]
            elif g_type in ("SelectExactlyOne", "SelectAtMostOne"):
                if len(matched_indices) > 1:
                    matched_indices = matched_indices[:1]
                elif not matched_indices and g_type == "SelectExactlyOne":
                    matched_indices = result.get(f"{target_s_idx}:{target_g_idx}", [])
                    if not matched_indices and plugins:
                        for i, p in enumerate(plugins):
                            if p.get("type_descriptor") != "NotUsable":
                                matched_indices = [i]
                                break
            elif g_type == "SelectAtLeastOne" and not matched_indices:
                matched_indices = result.get(f"{target_s_idx}:{target_g_idx}", [])

            result[f"{target_s_idx}:{target_g_idx}"] = matched_indices

    return result


def compute_collection_priority_order(
    installed_items: list[dict[str, Any]],
    mod_rules: list[dict[str, Any]],
    all_mods: list[dict[str, Any]],
) -> list[int]:
    """Compute a cycle-safe mod priority ordering incorporating collection phases and Vortex modRules.

    In VaultLink, higher priority (later in the ordered list) wins file conflicts.
    In Vortex modRules:
      - type == 'after':  `source` loads AFTER `reference` (source has higher priority -> edge ref -> source)
      - type == 'before': `source` loads BEFORE `reference` (source has lower priority -> edge source -> ref)
    """
    coll_mod_ids: list[int] = []
    seen_ids: set[int] = set()
    by_file_id: dict[int, int] = {}
    by_mod_id: dict[int, int] = {}
    by_name: dict[str, int] = {}
    by_fname: dict[str, int] = {}
    phase_by_local_id: dict[int, int] = {}
    item_order: dict[int, int] = {}

    for idx, item in enumerate(installed_items):
        local_id = item.get("installed_mod_id")
        if local_id is None:
            continue
        lid = int(local_id)
        if lid not in seen_ids:
            seen_ids.add(lid)
            coll_mod_ids.append(lid)
            item_order[lid] = idx
            phase_by_local_id[lid] = _safe_int(item.get("phase"), 0)
        if item.get("nexus_file_id"):
            by_file_id[int(item["nexus_file_id"])] = lid
        if item.get("nexus_mod_id"):
            by_mod_id[int(item["nexus_mod_id"])] = lid
        if item.get("mod_name"):
            by_name[str(item["mod_name"]).strip().lower()] = lid
        if item.get("file_name"):
            by_fname[str(item["file_name"]).strip().lower()] = lid

    existing_ids = [int(m["id"]) for m in all_mods]
    existing_set = set(existing_ids)
    coll_mod_ids = [mid for mid in coll_mod_ids if mid in existing_set]
    if len(coll_mod_ids) <= 1:
        return existing_ids

    def _resolve_ref(ref: Any) -> int | None:
        if not isinstance(ref, dict):
            return None
        fid = _safe_int(ref.get("fileId") or ref.get("file_id"), 0)
        if fid and fid in by_file_id:
            return by_file_id[fid]
        mid = _safe_int(ref.get("modId") or ref.get("mod_id"), 0)
        if mid and mid in by_mod_id:
            return by_mod_id[mid]
        for key in ("logicalFileName", "fileExpression", "tag", "id", "name"):
            val = str(ref.get(key) or "").strip().lower()
            if not val:
                continue
            if val in by_fname:
                return by_fname[val]
            if val in by_name:
                return by_name[val]
        return None

    # Build directed graph where edge u -> v means u loads BEFORE v (v overwrites u)
    adj: dict[int, set[int]] = {mid: set() for mid in coll_mod_ids}
    indeg: dict[int, int] = {mid: 0 for mid in coll_mod_ids}

    for rule in mod_rules or []:
        if not isinstance(rule, dict):
            continue
        rtype = str(rule.get("type") or "").strip().lower()
        if rtype not in ("after", "before"):
            continue
        src = _resolve_ref(rule.get("source"))
        ref = _resolve_ref(rule.get("reference"))
        if src is None or ref is None or src == ref:
            continue
        if src not in adj or ref not in adj:
            continue
        u, v = (ref, src) if rtype == "after" else (src, ref)
        if v not in adj[u]:
            adj[u].add(v)
            indeg[v] += 1

    # Kahn's topological sort with deterministic tie-breaking by (phase, item_order)
    def _sort_key(mid: int) -> tuple[int, int]:
        return (phase_by_local_id.get(mid, 0), item_order.get(mid, 0))

    ready = sorted([mid for mid in coll_mod_ids if indeg[mid] == 0], key=_sort_key)
    ordered_coll: list[int] = []
    while ready:
        cur = ready.pop(0)
        ordered_coll.append(cur)
        for nxt in adj[cur]:
            indeg[nxt] -= 1
            if indeg[nxt] == 0:
                ready.append(nxt)
                ready.sort(key=_sort_key)

    # Append any nodes involved in a rule cycle in deterministic phase/item order
    if len(ordered_coll) < len(coll_mod_ids):
        done = set(ordered_coll)
        remaining = sorted([mid for mid in coll_mod_ids if mid not in done], key=_sort_key)
        ordered_coll.extend(remaining)

    # Splice ordered collection mods back into the full mod list preserving non-collection mods
    coll_set = set(ordered_coll)
    non_coll = [mid for mid in existing_ids if mid not in coll_set]
    return non_coll + ordered_coll


# ================= COLLECTION MANAGER =================


class CollectionManager:
    """Orchestrates inspecting, downloading, installing, pausing, resuming, and removing Nexus Collections."""

    CHUNK_SIZE = 65536
    UPDATE_INTERVAL_SEC = 0.3

    def __init__(
        self,
        app: Any,
        config_mgr: ConfigManager,
        store: StateStore,
        on_event: Callable[[str, dict[str, Any]], None] | None = None,
    ) -> None:
        self.app = app
        self.config_mgr = config_mgr
        self.store = store
        self.on_event = on_event
        self._lock = threading.RLock()
        self._jobs: dict[str, dict[str, Any]] = {}
        self._item_speeds: dict[int, float] = {}
        self.gql = NexusGraphQLClient(api_key=self.config_mgr.get().nexus_api_key)

    def _get_gql(self) -> NexusGraphQLClient:
        self.gql.api_key = self.config_mgr.get().nexus_api_key
        return self.gql

    def _emit(self, event_type: str, payload: dict[str, Any]) -> None:
        if self.on_event is None:
            return
        try:
            self.on_event(event_type, payload)
        except Exception:
            pass

    def _is_premium(self, cfg: AppConfig) -> bool:
        user = cfg.nexus_user if isinstance(cfg.nexus_user, dict) else {}
        return bool(cfg.nexus_api_key and user.get("is_premium"))

    def _require_premium(self, cfg: AppConfig) -> None:
        if not cfg.nexus_api_key:
            raise NexusAPIError(
                "Sign in with your Nexus Mods Personal API Key first to install Collections.",
                status_code=401,
                is_premium_required=True,
            )
        if not self._is_premium(cfg):
            raise NexusAPIError(
                "Automated 1-click Nexus Collection installation requires a Nexus Mods Premium account. "
                "Free accounts can browse and inspect collections here, or open the collection on nexusmods.com.",
                status_code=403,
                is_premium_required=True,
            )

    def _find_installed_lookup(self, store: StateStore) -> tuple[dict[tuple[int, int], dict[str, Any]], dict[int, dict[str, Any]]]:
        by_mod_file: dict[tuple[int, int], dict[str, Any]] = {}
        by_mod: dict[int, dict[str, Any]] = {}
        for m in store.list_mods():
            n_mid = m.get("nexus_mod_id")
            n_fid = m.get("nexus_file_id")
            if n_mid is not None:
                mid_i = int(n_mid)
                by_mod[mid_i] = m
                if n_fid is not None:
                    by_mod_file[(mid_i, int(n_fid))] = m
        return by_mod_file, by_mod

    def _build_collection_items_from_revision(
        self,
        cr: dict[str, Any],
        manifest: dict[str, Any] | None,
        store: StateStore,
    ) -> list[dict[str, Any]]:
        coll_meta = cr.get("collection") or {}
        coll_domain = str((coll_meta.get("game") or {}).get("domainName") or GAME_DOMAIN).lower()
        by_mod_file, by_mod = self._find_installed_lookup(store)

        manifest_by_key: dict[tuple[int, int], dict[str, Any]] = {}
        manifest_extras: list[dict[str, Any]] = []
        if manifest and isinstance(manifest.get("mods"), list):
            for entry in manifest["mods"]:
                mid = entry.get("nexus_mod_id")
                fid = entry.get("nexus_file_id")
                if entry.get("source_type") == "nexus" and mid and fid:
                    manifest_by_key[(int(mid), int(fid))] = entry
                else:
                    manifest_extras.append(entry)

        items: list[dict[str, Any]] = []
        seen_keys: set[tuple[int, int]] = set()
        idx = 0

        # 1. Nexus mod files from GraphQL collectionRevision.modFiles
        for mf in cr.get("modFiles") or []:
            if not isinstance(mf, dict):
                continue
            file_obj = mf.get("file") if isinstance(mf.get("file"), dict) else {}
            mod_obj = file_obj.get("mod") if isinstance(file_obj.get("mod"), dict) else {}
            mod_id = _safe_int(file_obj.get("modId") or mod_obj.get("modId"), 0) or None
            file_id = _safe_int(mf.get("fileId") or file_obj.get("fileId"), 0) or None
            item_domain = str((mod_obj.get("game") or {}).get("domainName") or coll_domain).lower()
            mod_name = str(mod_obj.get("name") or file_obj.get("name") or f"Nexus Mod #{mod_id or idx + 1}").strip()
            file_name = str(file_obj.get("uri") or file_obj.get("name") or "").strip()
            version = str(mf.get("version") or file_obj.get("version") or mod_obj.get("version") or "").strip()
            author = str(mod_obj.get("author") or "").strip()
            size_bytes = _safe_int(file_obj.get("sizeInBytes"), 0)
            optional = bool(mf.get("optional", False))

            m_entry = manifest_by_key.get((mod_id, file_id)) if (mod_id and file_id) else None
            phase = _safe_int(m_entry.get("phase"), 0) if m_entry else (1 if optional else 0)
            choices = m_entry.get("choices") if m_entry else None

            existing_mod = None
            if mod_id and file_id:
                existing_mod = by_mod_file.get((mod_id, file_id))
                seen_keys.add((mod_id, file_id))
            if existing_mod is None and mod_id:
                existing_mod = by_mod.get(mod_id)

            items.append(
                {
                    "item_index": idx,
                    "phase": phase,
                    "mod_name": mod_name,
                    "file_name": file_name,
                    "version": version,
                    "author": author,
                    "nexus_mod_id": mod_id,
                    "nexus_file_id": file_id,
                    "domain": item_domain,
                    "source_type": "nexus",
                    "external_url": (
                        f"https://www.nexusmods.com/{item_domain}/mods/{mod_id}?tab=files&file_id={file_id}"
                        if mod_id and file_id
                        else ""
                    ),
                    "size_bytes": size_bytes,
                    "optional": optional,
                    "already_installed": existing_mod is not None,
                    "installed_mod_id": int(existing_mod["id"]) if existing_mod else None,
                    "has_fomod_choices": bool(choices),
                    "fomod_choices_json": json.dumps(choices) if choices else "",
                    "bundled_path": "",
                    "picture_url": str(mod_obj.get("pictureUrl") or ""),
                }
            )
            idx += 1

        # 2. Bundled / direct / manual entries from collection.json manifest not in modFiles
        seen_ext_urls: set[str] = set()
        for entry in manifest_extras:
            src_type = str(entry.get("source_type") or "external").lower()
            ext_url = str(entry.get("external_url") or "").strip()
            if ext_url:
                seen_ext_urls.add(ext_url.lower())
            items.append(
                {
                    "item_index": idx,
                    "phase": _safe_int(entry.get("phase"), 0),
                    "mod_name": str(entry.get("name") or f"Collection Item #{idx + 1}"),
                    "file_name": str(entry.get("file_name") or ""),
                    "version": str(entry.get("version") or ""),
                    "author": str(entry.get("author") or ""),
                    "nexus_mod_id": entry.get("nexus_mod_id"),
                    "nexus_file_id": entry.get("nexus_file_id"),
                    "domain": str(entry.get("domain") or coll_domain),
                    "source_type": src_type if src_type in ("bundle", "direct", "browse", "manual") else "external",
                    "external_url": ext_url,
                    "size_bytes": _safe_int(entry.get("size_bytes"), 0),
                    "optional": bool(entry.get("optional", False)),
                    "already_installed": False,
                    "installed_mod_id": None,
                    "has_fomod_choices": bool(entry.get("choices")),
                    "fomod_choices_json": json.dumps(entry["choices"]) if entry.get("choices") else "",
                    "bundled_path": str(entry.get("bundled_path") or ""),
                    "picture_url": "",
                }
            )
            idx += 1

        # 3. GraphQL externalResources (deduplicated against manifest extras)
        for ext in cr.get("externalResources") or []:
            if not isinstance(ext, dict):
                continue
            rurl = str(ext.get("resourceUrl") or "").strip()
            if rurl and rurl.lower() in seen_ext_urls:
                continue
            items.append(
                {
                    "item_index": idx,
                    "phase": 1 if ext.get("optional") else 0,
                    "mod_name": str(ext.get("name") or f"External Resource #{idx + 1}"),
                    "file_name": "",
                    "version": str(ext.get("version") or ""),
                    "author": str(ext.get("author") or ""),
                    "nexus_mod_id": None,
                    "nexus_file_id": None,
                    "domain": coll_domain,
                    "source_type": "external",
                    "external_url": rurl,
                    "size_bytes": 0,
                    "optional": bool(ext.get("optional", False)),
                    "already_installed": False,
                    "installed_mod_id": None,
                    "has_fomod_choices": False,
                    "fomod_choices_json": "",
                    "bundled_path": "",
                    "picture_url": "",
                }
            )
            idx += 1

        items.sort(key=lambda x: (x["phase"], 1 if x["optional"] else 0, x["item_index"]))
        for new_idx, it in enumerate(items):
            it["item_index"] = new_idx
            it["item_key"] = _make_item_key(it)
        return items

    def _download_and_extract_manifest(
        self,
        cr: dict[str, Any],
        cfg: AppConfig,
    ) -> tuple[dict[str, Any] | None, str]:
        """Download and extract a collection revision's `.7z` manifest bundle.

        Returns (parsed_manifest_or_None, note_message).
        """
        dl_link = str(cr.get("downloadLink") or "").strip()
        if not dl_link:
            return None, "Collection revision has no manifest archive link; using GraphQL file list."
        if not cfg.nexus_api_key:
            return None, "Sign in with a Nexus API key to fetch collection.json FOMOD choices & conflict rules."

        gql = self._get_gql()
        coll_meta = cr.get("collection") or {}
        slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", str(coll_meta.get("slug") or "collection"))
        rev_num = _safe_int(cr.get("revisionNumber"), 1)

        try:
            cdn_url = gql.resolve_revision_download_url(dl_link)
        except NexusAPIError as exc:
            return None, f"Could not resolve collection manifest ({exc}); falling back to GraphQL mod list."

        manifest_root = cfg.effective_staging_dir() / ".collections" / f"{slug}_rev{rev_num}"
        manifest_root.mkdir(parents=True, exist_ok=True)
        url_ext = _extract_extension_from_url(cdn_url).lower()
        manifest_ext = url_ext if url_ext in (".7z", ".zip", ".tar.gz", ".tar") else ".7z"
        archive_path = manifest_root / f"{slug}_rev{rev_num}{manifest_ext}"
        extract_dir = manifest_root / "extracted"

        try:
            with open_download_url(cdn_url, timeout=60.0) as resp, archive_path.open("wb") as out_f:
                while True:
                    chunk = resp.read(self.CHUNK_SIZE)
                    if not chunk:
                        break
                    out_f.write(chunk)
            extract_archive(archive_path, extract_dir)
            manifest = parse_collection_manifest(extract_dir)
            # Remove the temporary manifest archive once extracted to save disk space
            archive_path.unlink(missing_ok=True)
            return manifest, "Loaded collection.json (includes FOMOD choices, phases, and conflict rules)."
        except (ArchiveError, ValueError, OSError, urllib.error.URLError) as exc:
            archive_path.unlink(missing_ok=True)
            return None, f"Manifest archive could not be extracted ({exc}); using GraphQL mod list with default FOMOD options."

    def browse_collections(
        self,
        *,
        domain: str | None = None,
        search: str = "",
        sort: str = "endorsements",
        count: int = 12,
        offset: int = 0,
        include_adult: bool = True,
    ) -> dict[str, Any]:
        cfg = self.config_mgr.get()
        spec = get_game(cfg.active_game)
        target_domain = domain or spec.nexus_domain
        gql = self._get_gql()
        res = gql.browse_collections(
            domain=target_domain,
            search=search,
            sort=sort,
            count=count,
            offset=offset,
            include_adult=include_adult,
        )
        res["game_id"] = spec.id
        res["domain"] = target_domain
        res["is_premium"] = self._is_premium(cfg)
        return res

    def inspect_collection(
        self,
        raw_input: str,
        *,
        revision: int | None = None,
        domain: str | None = None,
        fetch_manifest: bool = False,
        include_adult: bool = True,
    ) -> dict[str, Any]:
        cfg = self.config_mgr.get()
        active_spec = get_game(cfg.active_game)
        parsed = parse_collection_input(
            raw_input,
            default_domain=domain or active_spec.nexus_domain,
            explicit_revision=revision,
        )
        slug = str(parsed["slug"])
        req_domain = str(parsed["domain"])
        req_rev = parsed.get("revision")

        gql = self._get_gql()
        cr = gql.get_collection_revision(
            slug=slug,
            domain=req_domain,
            revision=req_rev,
            include_adult=include_adult,
        )

        coll_meta = cr.get("collection") or {}
        game_info = coll_meta.get("game") or {}
        actual_domain = str(game_info.get("domainName") or req_domain).lower()
        rev_num = _safe_int(cr.get("revisionNumber"), req_rev or 1)
        latest_rev = _safe_int(
            (coll_meta.get("latestPublishedRevision") or {}).get("revisionNumber"),
            rev_num,
        )

        matched_spec = get_game_by_nexus_domain(actual_domain)
        domain_mismatch = bool(matched_spec and matched_spec.id != active_spec.id)
        unsupported_game = matched_spec is None

        if matched_spec is not None and matched_spec.id != active_spec.id:
            target_cfg = cfg.for_game(matched_spec.id)
            target_store = self.app.get_store(matched_spec.id)
        else:
            target_cfg = cfg
            target_store = self.store

        manifest: dict[str, Any] | None = None
        manifest_note = ""
        if fetch_manifest:
            manifest, manifest_note = self._download_and_extract_manifest(cr, target_cfg)

        items = self._build_collection_items_from_revision(cr, manifest, target_store)
        game_versions = [
            str(gv.get("reference") or "")
            for gv in (cr.get("gameVersions") or [])
            if isinstance(gv, dict) and gv.get("reference")
        ]
        compat = check_collection_compatibility(game_versions, target_cfg)

        req_items = [i for i in items if not i["optional"]]
        opt_items = [i for i in items if i["optional"]]
        ext_items = [i for i in items if i["source_type"] not in ("nexus", "bundle")]
        already_count = sum(1 for i in items if i.get("already_installed"))
        required_size = sum(int(i.get("size_bytes") or 0) for i in req_items)
        optional_size = sum(int(i.get("size_bytes") or 0) for i in opt_items)
        total_size = _safe_int(cr.get("totalSize"), required_size + optional_size)

        # Estimate free disk space on staging drive (2x archive size recommended for download + staging)
        disk_space: dict[str, Any] = {"free_bytes": None, "low_space": False, "path": ""}
        try:
            staging_p = target_cfg.effective_staging_dir()
            du = shutil.disk_usage(staging_p)
            disk_space = {
                "free_bytes": int(du.free),
                "total_bytes": int(du.total),
                "recommended_bytes": int(required_size * 2),
                "low_space": bool(required_size > 0 and du.free < required_size * 2),
                "path": str(staging_p),
            }
        except OSError:
            pass

        # Strip raw fomod_choices_json from inspect preview items
        public_items = [{k: v for k, v in it.items() if k != "fomod_choices_json"} for it in items]

        return {
            "parsed": parsed,
            "is_premium": self._is_premium(cfg),
            "has_api_key": bool(cfg.nexus_api_key),
            "domain_mismatch": domain_mismatch,
            "unsupported_game": unsupported_game,
            "mismatch_game": game_spec_to_dict(matched_spec) if domain_mismatch and matched_spec else None,
            "manifest_loaded": manifest is not None,
            "manifest_note": manifest_note,
            "compatibility": compat,
            "disk_space": disk_space,
            "collection": {
                "id": _safe_int(coll_meta.get("id")),
                "slug": str(coll_meta.get("slug") or slug),
                "name": str(coll_meta.get("name") or slug),
                "summary": str(coll_meta.get("summary") or ""),
                "description": str(coll_meta.get("description") or ""),
                "installation_info": str(cr.get("installationInfo") or ""),
                "author": str((coll_meta.get("user") or {}).get("name") or "Unknown"),
                "domain": actual_domain,
                "game_name": str(game_info.get("name") or actual_domain),
                "picture_url": str((coll_meta.get("tileImage") or {}).get("url") or ""),
                "endorsements": _safe_int(coll_meta.get("endorsements")),
                "total_downloads": _safe_int(coll_meta.get("totalDownloads")),
                "overall_rating": str(coll_meta.get("overallRating") or ""),
                "overall_rating_count": _safe_int(coll_meta.get("overallRatingCount")),
                "revision_number": rev_num,
                "latest_revision": latest_rev,
                "revision_status": str(cr.get("revisionStatus") or "published"),
                "adult_content": bool(cr.get("adultContent")),
                "game_versions": game_versions,
                "mod_count": len(items),
                "required_count": len(req_items),
                "optional_count": len(opt_items),
                "external_count": len(ext_items),
                "already_installed_count": already_count,
                "required_size": required_size,
                "optional_size": optional_size,
                "total_size": total_size,
                "web_url": collection_web_url(actual_domain, str(coll_meta.get("slug") or slug), rev_num),
            },
            "items": public_items,
        }

    def _decorate_item(self, it: dict[str, Any]) -> dict[str, Any]:
        d_it = {k: v for k, v in it.items() if k != "fomod_choices_json"}
        d_it["optional"] = bool(it.get("optional"))
        d_it["selected"] = bool(it.get("selected"))
        d_it["has_fomod_choices"] = bool(it.get("fomod_choices_json"))
        d_it["item_key"] = _make_item_key(it)
        with self._lock:
            d_it["bytes_per_sec"] = int(self._item_speeds.get(int(it["id"]), 0.0))
        sz = int(it.get("size_bytes") or 0)
        dl_b = int(it.get("bytes_downloaded") or 0)
        if it.get("status") in ("installed", "skipped"):
            d_it["percent"] = 100.0
        elif sz > 0:
            d_it["percent"] = round(min(100.0, (dl_b / sz) * 100.0), 1)
        else:
            d_it["percent"] = 0.0
        return d_it

    def _decorate_collection(
        self,
        rec: dict[str, Any],
        items: list[dict[str, Any]] | None = None,
        *,
        include_items: bool = True,
    ) -> dict[str, Any]:
        out = {
            k: v
            for k, v in rec.items()
            if k not in ("mod_rules_json", "game_versions_json")
        }
        cid = out["id"]
        with self._lock:
            job = self._jobs.get(cid)
            is_running = bool(job and job["thread"].is_alive())
            current_phase = int(job.get("current_phase", 0)) if job else 0
            current_stage = str(job.get("stage", "")) if job else ""

        try:
            out["game_versions"] = json.loads(rec.get("game_versions_json") or "[]")
        except json.JSONDecodeError:
            out["game_versions"] = []
        out["include_optional"] = bool(rec.get("include_optional"))
        out["skip_installed"] = bool(rec.get("skip_installed"))
        out["auto_deploy"] = bool(rec.get("auto_deploy"))
        out["manifest_loaded"] = bool(rec.get("manifest_loaded"))
        out["is_running"] = is_running
        out["current_phase"] = current_phase
        out["stage"] = current_stage or out.get("status", "")
        out["web_url"] = collection_web_url(
            str(out.get("domain") or GAME_DOMAIN),
            str(out.get("slug") or ""),
            _safe_int(out.get("revision_number"), 1),
        )

        # If persisted as running/downloading/installing from a prior crashed session, mark paused
        if not is_running and out.get("status") in ("queued", "preparing", "running", "downloading", "installing"):
            out["status"] = "paused"

        total = int(out.get("total_mods") or 0)
        done = (
            int(out.get("completed_mods") or 0)
            + int(out.get("skipped_mods") or 0)
            + int(out.get("manual_mods") or 0)
        )
        out["processed_mods"] = done
        out["percent"] = round(min(100.0, (done / total) * 100.0), 1) if total > 0 else (100.0 if out.get("status") == "completed" else 0.0)

        if items is not None:
            active_decorated = [
                self._decorate_item(it)
                for it in items
                if it.get("status") in ("downloading", "installing")
            ]
            out["active_items"] = active_decorated
            if include_items:
                out["items"] = [self._decorate_item(it) for it in items]
                out["items_loaded"] = True
            else:
                out["items_loaded"] = False
        else:
            out["active_items"] = []
            out["items_loaded"] = False
        return out

    def list_collections(self, *, include_items: bool = True) -> list[dict[str, Any]]:
        rows = self.store.list_collections()
        out: list[dict[str, Any]] = []
        for r in rows:
            cid = r["id"]
            with self._lock:
                job = self._jobs.get(cid)
                is_running = bool(job and job["thread"].is_alive())
            if include_items or is_running:
                items = self.store.list_collection_items(cid)
                out.append(self._decorate_collection(r, items=items, include_items=include_items))
            else:
                out.append(self._decorate_collection(r, items=None, include_items=False))
        return out

    def get_collection_detail(self, collection_id: str) -> dict[str, Any] | None:
        rec = self.store.get_collection(collection_id)
        if rec is None:
            return None
        items = self.store.list_collection_items(collection_id)
        return self._decorate_collection(rec, items=items, include_items=True)

    def start_collection_install(
        self,
        raw_input: str,
        *,
        revision: int | None = None,
        domain: str | None = None,
        include_optional: bool = False,
        selected_keys: list[str] | None = None,
        selected_indices: list[int] | None = None,
        skip_installed: bool = True,
        auto_deploy: bool = True,
        concurrency: int = 3,
        include_adult: bool = True,
    ) -> dict[str, Any]:
        cfg = self.config_mgr.get()
        self._require_premium(cfg)

        active_spec = get_game(cfg.active_game)
        parsed = parse_collection_input(
            raw_input,
            default_domain=domain or active_spec.nexus_domain,
            explicit_revision=revision,
        )
        slug = str(parsed["slug"])
        req_domain = str(parsed["domain"])
        req_rev = parsed.get("revision")

        gql = self._get_gql()
        cr = gql.get_collection_revision(
            slug=slug,
            domain=req_domain,
            revision=req_rev,
            include_adult=include_adult,
        )

        coll_meta = cr.get("collection") or {}
        game_info = coll_meta.get("game") or {}
        actual_domain = str(game_info.get("domainName") or req_domain).lower()
        matched_spec = get_game_by_nexus_domain(actual_domain)
        if matched_spec is None:
            raise ValueError(
                f"Game domain '{actual_domain}' is not currently supported by VaultLink."
            )
        if matched_spec.id != active_spec.id:
            self.app.switch_game(matched_spec.id)
            cfg = self.config_mgr.get()

        # Download and extract manifest.7z for FOMOD choices, phases, bundled mods, and conflict rules
        manifest, manifest_note = self._download_and_extract_manifest(cr, cfg)
        items = self._build_collection_items_from_revision(cr, manifest, self.store)

        selected_key_set = {str(k) for k in selected_keys} if selected_keys is not None else None
        selected_idx_set = {int(i) for i in selected_indices} if (selected_key_set is None and selected_indices is not None) else None
        filtered_items: list[dict[str, Any]] = []
        for it in items:
            # Required items (including post-manifest bundled/multi-phase required mods) are ALWAYS included
            if not it["optional"]:
                is_sel = True
            elif selected_key_set is not None:
                is_sel = it.get("item_key") in selected_key_set
            elif selected_idx_set is not None:
                is_sel = it["item_index"] in selected_idx_set
            else:
                is_sel = bool(include_optional)
            if not is_sel:
                continue
            it_copy = dict(it)
            it_copy["selected"] = True
            if skip_installed and it_copy.get("already_installed") and it_copy.get("installed_mod_id"):
                it_copy["status"] = "skipped"
            elif it_copy["source_type"] not in ("nexus", "bundle"):
                it_copy["status"] = "manual_required"
            else:
                it_copy["status"] = "pending"
            filtered_items.append(it_copy)

        if not filtered_items:
            raise ValueError("No mods were selected to install from this collection.")

        rev_num = _safe_int(cr.get("revisionNumber"), req_rev or 1)
        game_versions = [
            str(gv.get("reference") or "")
            for gv in (cr.get("gameVersions") or [])
            if isinstance(gv, dict) and gv.get("reference")
        ]
        mod_rules = (manifest or {}).get("mod_rules") or []
        manifest_dir = str((manifest or {}).get("extracted_dir") or "")

        collection_id = uuid.uuid4().hex[:12]
        safe_conc = max(1, min(5, int(concurrency or 3)))
        skipped_cnt = sum(1 for i in filtered_items if i["status"] == "skipped")
        manual_cnt = sum(1 for i in filtered_items if i["status"] == "manual_required")

        rec = self.store.upsert_collection(
            {
                "id": collection_id,
                "slug": str(coll_meta.get("slug") or slug),
                "revision_number": rev_num,
                "name": str(coll_meta.get("name") or slug),
                "author": str((coll_meta.get("user") or {}).get("name") or "Unknown"),
                "summary": str(coll_meta.get("summary") or ""),
                "domain": actual_domain,
                "picture_url": str((coll_meta.get("tileImage") or {}).get("url") or ""),
                "status": "running",
                "total_mods": len(filtered_items),
                "completed_mods": 0,
                "failed_mods": 0,
                "skipped_mods": skipped_cnt,
                "manual_mods": manual_cnt,
                "include_optional": include_optional,
                "skip_installed": skip_installed,
                "auto_deploy": auto_deploy,
                "concurrency": safe_conc,
                "game_versions_json": json.dumps(game_versions),
                "mod_rules_json": json.dumps(mod_rules),
                "manifest_loaded": manifest is not None,
                "manifest_dir": manifest_dir,
                "error": "",
            }
        )
        saved_items = self.store.set_collection_items(collection_id, filtered_items)
        self._launch_worker(collection_id, self.store, cfg.active_game)
        # Emit summary-only SSE update; return summary + manifest_note to caller
        decorated = self._decorate_collection(rec, items=saved_items, include_items=False)
        decorated["game_id"] = cfg.active_game
        decorated["manifest_note"] = manifest_note
        self._emit("collection_update", decorated)
        return decorated

    def _launch_worker(self, collection_id: str, target_store: StateStore, game_id: str) -> None:
        pause_event = threading.Event()
        cancel_event = threading.Event()
        worker = threading.Thread(
            target=self._run_collection_worker,
            args=(collection_id, target_store, game_id, pause_event, cancel_event),
            name=f"vaultlink-coll-{collection_id}",
            daemon=True,
        )
        with self._lock:
            self._jobs[collection_id] = {
                "thread": worker,
                "pause_event": pause_event,
                "cancel_event": cancel_event,
                "current_phase": 0,
                "stage": "running",
            }
        worker.start()

    def _recount_and_emit(
        self,
        collection_id: str,
        store: StateStore,
        game_id: str,
        *,
        status: str | None = None,
        error: str | None = None,
        changed_item_id: int | None = None,
    ) -> dict[str, Any] | None:
        items = store.list_collection_items(collection_id)
        completed = sum(1 for i in items if i["status"] == "installed")
        failed = sum(1 for i in items if i["status"] == "failed")
        skipped = sum(1 for i in items if i["status"] == "skipped")
        manual = sum(1 for i in items if i["status"] == "manual_required")
        updates: dict[str, Any] = {
            "total_mods": len(items),
            "completed_mods": completed,
            "failed_mods": failed,
            "skipped_mods": skipped,
            "manual_mods": manual,
        }
        if status is not None:
            updates["status"] = status
        if error is not None:
            updates["error"] = error
        rec = store.update_collection(collection_id, **updates)
        if rec is None:
            return None
        # Keep SSE frames compact (summary + active_items + optional changed_item delta, never 944 full items)
        payload = self._decorate_collection(rec, items=items, include_items=False)
        payload["game_id"] = game_id
        if changed_item_id is not None:
            for it in items:
                if int(it["id"]) == int(changed_item_id):
                    payload["changed_item"] = self._decorate_item(it)
                    break
        self._emit("collection_update", payload)
        return payload

    def _download_collection_item(
        self,
        item: dict[str, Any],
        collection_id: str,
        store: StateStore,
        cfg: AppConfig,
        game_id: str,
        pause_event: threading.Event,
        cancel_event: threading.Event,
    ) -> tuple[dict[str, Any], Path | None, str, bool]:
        """Download a single Nexus mod archive for a collection item.

        Returns (item, archive_path_or_None, error_message, is_premium_error).
        """
        item_id = int(item["id"])
        if cancel_event.is_set() or pause_event.is_set():
            return item, None, "", False

        # Reuse archive on disk if previously downloaded in an earlier paused attempt
        prev_archive = str(item.get("archive_path") or "").strip()
        if prev_archive and Path(prev_archive).is_file():
            return item, Path(prev_archive), "", False

        mod_id = item.get("nexus_mod_id")
        file_id = item.get("nexus_file_id")
        domain = str(item.get("domain") or GAME_DOMAIN)
        if not mod_id or not file_id:
            return item, None, "Missing Nexus mod ID or file ID.", False

        client = self.app.get_nexus_client()
        store.update_collection_item(item_id, status="downloading", error="")
        self._emit(
            "collection_item_update",
            {
                "collection_id": collection_id,
                "game_id": game_id,
                "item_id": item_id,
                "status": "downloading",
                "bytes_downloaded": 0,
                "size_bytes": int(item.get("size_bytes") or 0),
                "bytes_per_sec": 0,
                "percent": 0.0,
            },
        )

        # Resolve CDN download links with polite 429 retry
        links: list[dict[str, Any]] = []
        for attempt in range(3):
            if cancel_event.is_set() or pause_event.is_set():
                return item, None, "", False
            try:
                links = client.get_download_links(
                    mod_id=int(mod_id),
                    file_id=int(file_id),
                    domain=domain,
                )
                break
            except NexusAPIError as exc:
                if exc.is_premium_required:
                    return item, None, str(exc), True
                if exc.status_code == 429 and attempt < 2:
                    time.sleep(2.0 * (attempt + 1))
                    continue
                return item, None, str(exc), False
            except Exception as exc:
                return item, None, str(exc), False

        uri = ""
        for entry in links:
            if isinstance(entry, dict):
                cand = entry.get("URI") or entry.get("uri") or ""
                if cand:
                    uri = str(cand)
                    break
        if not uri:
            return item, None, "Nexus Mods returned no download mirror URLs for this file.", False

        downloads_dir = cfg.effective_downloads_dir()
        downloads_dir.mkdir(parents=True, exist_ok=True)
        url_basename = urllib.parse.unquote(Path(urllib.parse.urlparse(uri).path).name)
        chosen_name = str(item.get("file_name") or "").strip() or url_basename or f"mod_{mod_id}_file_{file_id}.zip"
        if chosen_name and not _has_archive_extension(chosen_name):
            ext = _extract_extension_from_url(uri)
            if ext and not chosen_name.lower().endswith(ext.lower()):
                chosen_name = f"{chosen_name}{ext}"
        safe_name = _sanitize_filename(chosen_name, f"mod_{mod_id}_file_{file_id}.zip")
        dest_path = _unique_dest_path(downloads_dir, safe_name)
        part_path = dest_path.with_name(dest_path.name + ".part")

        bytes_dl = 0
        total_bytes = int(item.get("size_bytes") or 0)
        speed_ema = 0.0

        try:
            with open_download_url(uri, timeout=90.0) as resp:
                cl = resp.headers.get("Content-Length")
                if cl:
                    try:
                        cl_int = max(0, int(cl))
                        if cl_int > 0:
                            total_bytes = cl_int
                    except ValueError:
                        pass

                last_tick = time.monotonic()
                bytes_since_tick = 0
                with part_path.open("wb") as out_f:
                    while True:
                        if cancel_event.is_set() or pause_event.is_set():
                            break
                        chunk = resp.read(self.CHUNK_SIZE)
                        if not chunk:
                            break
                        out_f.write(chunk)
                        n = len(chunk)
                        bytes_dl += n
                        bytes_since_tick += n

                        now = time.monotonic()
                        dt = now - last_tick
                        if dt >= self.UPDATE_INTERVAL_SEC:
                            inst_spd = bytes_since_tick / dt if dt > 0 else 0.0
                            speed_ema = inst_spd if speed_ema <= 0.0 else (0.4 * inst_spd + 0.6 * speed_ema)
                            with self._lock:
                                self._item_speeds[item_id] = speed_ema
                            pct = round(min(100.0, (bytes_dl / total_bytes) * 100.0), 1) if total_bytes > 0 else 0.0
                            self._emit(
                                "collection_item_update",
                                {
                                    "collection_id": collection_id,
                                    "game_id": game_id,
                                    "item_id": item_id,
                                    "status": "downloading",
                                    "bytes_downloaded": bytes_dl,
                                    "size_bytes": total_bytes,
                                    "bytes_per_sec": int(speed_ema),
                                    "percent": pct,
                                },
                            )
                            last_tick = now
                            bytes_since_tick = 0

            if cancel_event.is_set() or pause_event.is_set():
                part_path.unlink(missing_ok=True)
                store.update_collection_item(item_id, status="pending", bytes_downloaded=0)
                return item, None, "", False

            os.replace(part_path, dest_path)
            final_size = total_bytes or bytes_dl
            store.update_collection_item(
                item_id,
                archive_path=str(dest_path),
                bytes_downloaded=bytes_dl,
                size_bytes=final_size,
            )
            return item, dest_path, "", False
        except Exception as exc:
            part_path.unlink(missing_ok=True)
            return item, None, str(exc), False
        finally:
            with self._lock:
                self._item_speeds.pop(item_id, None)

    def _install_collection_item(
        self,
        item: dict[str, Any],
        archive_or_dir: Path,
        coll_rec: dict[str, Any],
        store: StateStore,
        cfg: AppConfig,
        game_id: str,
    ) -> int | None:
        """Extract/stage and register a single mod item from a collection."""
        item_id = int(item["id"])
        coll_id = str(coll_rec["id"])
        coll_name = str(coll_rec.get("name") or coll_rec.get("slug") or "Collection")
        rev_num = _safe_int(coll_rec.get("revision_number"), 1)
        spec = get_game(game_id)

        store.update_collection_item(item_id, status="installing", error="")
        self._emit(
            "collection_item_update",
            {
                "collection_id": coll_id,
                "game_id": game_id,
                "item_id": item_id,
                "status": "installing",
                "percent": 100.0,
                "bytes_per_sec": 0,
            },
        )

        mod_name = str(item.get("mod_name") or "").strip() or archive_or_dir.stem
        slug = re.sub(r"[^a-zA-Z0-9._-]+", "_", mod_name).strip("._-")[:48].lower() or "mod"
        staging_root = cfg.effective_staging_dir()
        staging_dir = staging_root / f"mod_{uuid.uuid4().hex[:10]}_{slug}"

        # Case A: Bundled directory inside extracted collection manifest
        if archive_or_dir.is_dir():
            analysis = analyze_extracted_layout(archive_or_dir)
            staged_files = stage_directory(
                Path(analysis["content_root"]),
                staging_dir,
                normalize_case=cfg.normalize_case,
            )
            with self.app._game_lock:
                mod = store.create_mod(
                    name=mod_name,
                    staging_path=str(staging_dir),
                    version=str(item.get("version") or ""),
                    author=str(item.get("author") or ""),
                    nexus_mod_id=item.get("nexus_mod_id"),
                    nexus_file_id=item.get("nexus_file_id"),
                    nexus_domain=str(item.get("domain") or spec.nexus_domain),
                    archive_path=str(archive_or_dir),
                    enabled=True,
                    notes=f"Collection: {coll_name} (rev {rev_num})",
                    files=staged_files,
                )
            store.update_collection_item(
                item_id,
                status="installed",
                installed_mod_id=int(mod["id"]),
                error="",
            )
            return int(mod["id"])

        # Case B: Archive file (.zip / .7z / .rar / .tar.*)
        tmp_parent = staging_root / ".tmp"
        tmp_parent.mkdir(parents=True, exist_ok=True)
        temp_dir = Path(tempfile.mkdtemp(prefix="vaultlink_coll_mod_", dir=str(tmp_parent)))
        try:
            extract_archive(archive_or_dir, temp_dir)

            # Handle Script Extender packages cleanly (install into game root instead of Data/)
            if is_f4se_directory(temp_dir, game_id=spec.id):
                if cfg.install_path:
                    install_f4se_from_archive(
                        archive_or_dir,
                        cfg,
                        allow_mismatch=True,
                        enable_steam_shim=False,
                    )
                store.update_collection_item(
                    item_id,
                    status="installed",
                    installed_mod_id=None,
                    error="",
                )
                return None

            analysis = analyze_extracted_layout(temp_dir)
            if analysis.get("has_fomod") and analysis.get("fomod_root"):
                fomod_root = Path(analysis["fomod_root"])
                fomod_spec = parse_fomod(fomod_root)
                saved_choices = None
                raw_cj = str(item.get("fomod_choices_json") or "").strip()
                if raw_cj:
                    try:
                        saved_choices = json.loads(raw_cj)
                    except json.JSONDecodeError:
                        saved_choices = None
                selections = map_collection_fomod_choices(fomod_spec, saved_choices)
                staged_files = install_fomod(
                    fomod_root,
                    selections,
                    staging_dir,
                    normalize_case=cfg.normalize_case,
                )
            else:
                staged_files = stage_directory(
                    Path(analysis["content_root"]),
                    staging_dir,
                    normalize_case=cfg.normalize_case,
                )

            with self.app._game_lock:
                mod = store.create_mod(
                    name=mod_name,
                    staging_path=str(staging_dir),
                    version=str(item.get("version") or ""),
                    author=str(item.get("author") or ""),
                    nexus_mod_id=item.get("nexus_mod_id"),
                    nexus_file_id=item.get("nexus_file_id"),
                    nexus_domain=str(item.get("domain") or spec.nexus_domain),
                    archive_path=str(archive_or_dir),
                    enabled=True,
                    notes=f"Collection: {coll_name} (rev {rev_num})",
                    files=staged_files,
                )
            store.update_collection_item(
                item_id,
                status="installed",
                installed_mod_id=int(mod["id"]),
                error="",
            )
            return int(mod["id"])
        except Exception:
            if staging_dir.exists():
                shutil.rmtree(staging_dir, ignore_errors=True)
            raise
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

    def _run_collection_worker(
        self,
        collection_id: str,
        store: StateStore,
        game_id: str,
        pause_event: threading.Event,
        cancel_event: threading.Event,
    ) -> None:
        premium_aborted = False
        abort_error = ""
        try:
            coll_rec = store.get_collection(collection_id)
            if coll_rec is None:
                return
            cfg = self.config_mgr.get().for_game(game_id)
            concurrency = max(1, min(5, int(coll_rec.get("concurrency") or 3)))

            all_items = store.list_collection_items(collection_id)
            phases = sorted({int(i.get("phase") or 0) for i in all_items})

            for phase in phases:
                if cancel_event.is_set() or pause_event.is_set() or premium_aborted:
                    break

                with self._lock:
                    if collection_id in self._jobs:
                        self._jobs[collection_id]["current_phase"] = phase
                        self._jobs[collection_id]["stage"] = f"phase_{phase}"

                phase_items = [
                    i
                    for i in store.list_collection_items(collection_id)
                    if int(i.get("phase") or 0) == phase and i.get("status") == "pending"
                ]
                if not phase_items:
                    continue

                # 1. Install bundled items in this phase immediately
                nexus_items: list[dict[str, Any]] = []
                for it in phase_items:
                    if cancel_event.is_set() or pause_event.is_set():
                        break
                    src_type = str(it.get("source_type") or "nexus")
                    if src_type == "bundle":
                        bpath = Path(str(it.get("bundled_path") or ""))
                        if not bpath.exists():
                            store.update_collection_item(
                                int(it["id"]),
                                status="failed",
                                error="Bundled mod files were not found in the extracted collection archive.",
                            )
                        else:
                            try:
                                self._install_collection_item(it, bpath, coll_rec, store, cfg, game_id)
                            except Exception as exc:
                                store.update_collection_item(
                                    int(it["id"]),
                                    status="failed",
                                    error=str(exc),
                                )
                        self._recount_and_emit(collection_id, store, game_id, status="running")
                    elif src_type == "nexus":
                        nexus_items.append(it)
                    else:
                        store.update_collection_item(int(it["id"]), status="manual_required")
                        self._recount_and_emit(collection_id, store, game_id, status="running")

                if not nexus_items or cancel_event.is_set() or pause_event.is_set():
                    continue

                # 2. Download Nexus items concurrently, installing each as soon as its archive finishes
                install_lock = threading.Lock()
                with ThreadPoolExecutor(max_workers=concurrency) as pool:
                    futures = {
                        pool.submit(
                            self._download_collection_item,
                            it,
                            collection_id,
                            store,
                            cfg,
                            game_id,
                            pause_event,
                            cancel_event,
                        ): it
                        for it in nexus_items
                    }
                    for fut in as_completed(futures):
                        item_obj, archive_path, err_msg, is_prem_err = fut.result()
                        item_id = int(item_obj["id"])
                        if is_prem_err:
                            premium_aborted = True
                            abort_error = err_msg
                            pause_event.set()
                            store.update_collection_item(item_id, status="failed", error=err_msg)
                            self._recount_and_emit(collection_id, store, game_id, status="failed", error=err_msg)
                            continue
                        if cancel_event.is_set() or pause_event.is_set():
                            continue
                        if err_msg or archive_path is None:
                            store.update_collection_item(
                                item_id,
                                status="failed",
                                error=err_msg or "Download did not produce an archive.",
                            )
                            self._recount_and_emit(
                                collection_id, store, game_id, status="running", changed_item_id=item_id
                            )
                            continue

                        with install_lock:
                            try:
                                self._install_collection_item(
                                    item_obj, archive_path, coll_rec, store, cfg, game_id
                                )
                            except (ArchiveError, FomodError, Exception) as exc:
                                store.update_collection_item(
                                    item_id,
                                    status="failed",
                                    error=str(exc),
                                )
                            self._recount_and_emit(
                                collection_id, store, game_id, status="running", changed_item_id=item_id
                            )

            # Post-processing: determine final status, apply modRules priority order, optional auto-deploy
            if premium_aborted:
                self._recount_and_emit(collection_id, store, game_id, status="failed", error=abort_error)
                return
            if cancel_event.is_set():
                for it in store.list_collection_items(collection_id):
                    if it["status"] in ("pending", "downloading", "installing"):
                        store.update_collection_item(int(it["id"]), status="cancelled")
                self._recount_and_emit(collection_id, store, game_id, status="cancelled")
                return
            if pause_event.is_set():
                for it in store.list_collection_items(collection_id):
                    if it["status"] in ("downloading", "installing"):
                        store.update_collection_item(int(it["id"]), status="pending")
                self._recount_and_emit(collection_id, store, game_id, status="paused")
                return

            # Apply collection modRules priority ordering
            final_items = store.list_collection_items(collection_id)
            try:
                raw_rules = json.loads(coll_rec.get("mod_rules_json") or "[]")
            except json.JSONDecodeError:
                raw_rules = []
            installed_or_skipped = [
                i for i in final_items if i.get("status") in ("installed", "skipped") and i.get("installed_mod_id")
            ]
            if installed_or_skipped:
                with self.app._game_lock:
                    ordered_ids = compute_collection_priority_order(
                        installed_or_skipped,
                        raw_rules if isinstance(raw_rules, list) else [],
                        store.list_mods(),
                    )
                    store.set_mod_priorities(ordered_ids)

            failed_cnt = sum(1 for i in final_items if i["status"] == "failed")
            manual_cnt = sum(1 for i in final_items if i["status"] == "manual_required")
            final_status = "completed_with_errors" if failed_cnt > 0 else "completed"

            # Auto-deploy if requested and game path is valid
            if coll_rec.get("auto_deploy") and cfg.install_path:
                try:
                    with self.app._game_lock:
                        dep_res = deploy_mods(cfg, store)
                        self._emit("deploy_complete", {"action": "deploy", **dep_res})
                except DeployError:
                    pass

            summary_err = ""
            if failed_cnt > 0:
                summary_err = f"{failed_cnt} mod(s) failed to download or install. Click Retry Failed to try again."
            elif manual_cnt > 0:
                summary_err = f"{manual_cnt} external resource(s) require manual download."

            self._recount_and_emit(collection_id, store, game_id, status=final_status, error=summary_err)
        except Exception as exc:
            self._recount_and_emit(collection_id, store, game_id, status="failed", error=str(exc))
        finally:
            with self._lock:
                self._jobs.pop(collection_id, None)

    def pause_collection(self, collection_id: str) -> dict[str, Any]:
        rec = self.store.get_collection(collection_id)
        if rec is None:
            raise LookupError(f"Collection '{collection_id}' not found.")
        with self._lock:
            job = self._jobs.get(collection_id)
            if job is not None:
                job["pause_event"].set()
        updated = self.store.update_collection(collection_id, status="paused")
        items = self.store.list_collection_items(collection_id)
        payload = self._decorate_collection(updated or rec, items=items, include_items=False)
        payload["game_id"] = self.config_mgr.get().active_game
        self._emit("collection_update", payload)
        return payload

    def cancel_collection(self, collection_id: str) -> dict[str, Any]:
        rec = self.store.get_collection(collection_id)
        if rec is None:
            raise LookupError(f"Collection '{collection_id}' not found.")
        with self._lock:
            job = self._jobs.get(collection_id)
            if job is not None:
                job["cancel_event"].set()
        for it in self.store.list_collection_items(collection_id):
            if it["status"] in ("pending", "downloading", "installing"):
                self.store.update_collection_item(int(it["id"]), status="cancelled")
        payload = self._recount_and_emit(
            collection_id,
            self.store,
            self.config_mgr.get().active_game,
            status="cancelled",
            error="",
        )
        return payload or self._decorate_collection(rec)

    def resume_collection(self, collection_id: str, *, retry_failed: bool = True) -> dict[str, Any]:
        cfg = self.config_mgr.get()
        self._require_premium(cfg)

        rec = self.store.get_collection(collection_id)
        if rec is None:
            raise LookupError(f"Collection '{collection_id}' not found.")
        with self._lock:
            job = self._jobs.get(collection_id)
            if job is not None and job["thread"].is_alive():
                items = self.store.list_collection_items(collection_id)
                return self._decorate_collection(rec, items=items)

        reset_statuses = {"cancelled", "downloading", "installing"}
        if retry_failed:
            reset_statuses.add("failed")

        items = self.store.list_collection_items(collection_id)
        has_work = False
        for it in items:
            if it["status"] in reset_statuses and it["source_type"] in ("nexus", "bundle"):
                self.store.update_collection_item(int(it["id"]), status="pending", error="")
                has_work = True
            elif it["status"] == "pending":
                has_work = True

        if not has_work:
            return self._decorate_collection(rec, items=self.store.list_collection_items(collection_id))

        self.store.update_collection(collection_id, status="running", error="")
        self._launch_worker(collection_id, self.store, cfg.active_game)
        payload = self._recount_and_emit(collection_id, self.store, cfg.active_game, status="running", error="")
        return payload or self._decorate_collection(rec)

    def delete_collection(
        self,
        collection_id: str,
        *,
        uninstall_mods: bool = False,
        delete_archives: bool = False,
    ) -> dict[str, Any]:
        rec = self.store.get_collection(collection_id)
        if rec is None:
            raise LookupError(f"Collection '{collection_id}' not found.")

        with self._lock:
            job = self._jobs.get(collection_id)
            if job is not None:
                job["cancel_event"].set()
                thread = job["thread"]
            else:
                thread = None
        if thread is not None and thread.is_alive():
            thread.join(timeout=3.0)

        removed_mods = 0
        if uninstall_mods:
            cfg = self.config_mgr.get()
            items = self.store.list_collection_items(collection_id)
            mod_ids = sorted(
                {
                    int(it["installed_mod_id"])
                    for it in items
                    if it.get("installed_mod_id") and it.get("status") == "installed"
                },
                reverse=True,
            )
            with self.app._game_lock:
                for mid in mod_ids:
                    if self.store.get_mod(mid) is not None:
                        try:
                            uninstall_mod(mid, cfg, self.store, delete_archive=delete_archives)
                            removed_mods += 1
                        except Exception:
                            pass

        manifest_dir_raw = str(rec.get("manifest_dir") or "").strip()
        self.store.delete_collection(collection_id)

        # Clean up extracted manifest directory under staging/.collections/ if no other collection references it
        if manifest_dir_raw:
            try:
                cfg = self.config_mgr.get()
                coll_root = (cfg.effective_staging_dir() / ".collections").resolve()
                m_path = Path(manifest_dir_raw).resolve()
                target_rm = m_path.parent if m_path.name == "extracted" else m_path
                still_used = any(
                    str(other.get("manifest_dir") or "").strip() == manifest_dir_raw
                    for other in self.store.list_collections()
                )
                if not still_used and target_rm.is_relative_to(coll_root) and target_rm != coll_root:
                    shutil.rmtree(target_rm, ignore_errors=True)
            except OSError:
                pass

        self._emit(
            "collection_deleted",
            {"id": collection_id, "game_id": self.config_mgr.get().active_game},
        )
        return {
            "deleted": True,
            "id": collection_id,
            "removed_mods": removed_mods,
        }

    def stop_all(self) -> None:
        with self._lock:
            jobs = list(self._jobs.values())
        for job in jobs:
            job["pause_event"].set()
        for job in jobs:
            try:
                job["thread"].join(timeout=2.0)
            except Exception:
                pass
