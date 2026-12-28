"""Nexus Mods API v1 client, NXM/URL parsing, download manager, and Linux nxm:// handler."""

from __future__ import annotations

import ipaddress
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Callable

from . import APP_NAME, APP_VERSION, GAME_DOMAIN
from .config import ConfigManager, StateStore

NEXUS_API_BASE = "https://api.nexusmods.com/v1"
DESKTOP_FILE_NAME = "vaultlink-nxm.desktop"

_FILE_CATEGORY_ORDER: dict[str, int] = {
    "MAIN": 0,
    "UPDATE": 1,
    "OPTIONAL": 2,
    "MISCELLANEOUS": 3,
    "OLD_VERSION": 5,
    "ARCHIVED": 6,
    "REMOVED": 7,
}

_FILE_CATEGORY_ID_MAP: dict[int, str] = {
    1: "MAIN",
    2: "UPDATE",
    3: "OPTIONAL",
    4: "OLD_VERSION",
    5: "MISCELLANEOUS",
    6: "REMOVED",
    7: "ARCHIVED",
}

_ARCHIVE_EXTENSIONS = (".7z", ".zip", ".rar", ".fomod", ".tar.gz", ".tar.xz", ".tar.bz2", ".tar", ".gz", ".xz")

_RATE_LIMIT_HEADERS: dict[str, tuple[str, bool]] = {
    "x-rl-daily-limit": ("daily_limit", True),
    "x-rl-daily-remaining": ("daily_remaining", True),
    "x-rl-hourly-limit": ("hourly_limit", True),
    "x-rl-hourly-remaining": ("hourly_remaining", True),
    "x-rl-daily-reset": ("daily_reset", False),
    "x-rl-hourly-reset": ("hourly_reset", False),
}


class NexusAPIError(Exception):
    """Error raised when communicating with the Nexus Mods API."""

    def __init__(
        self,
        message: str,
        status_code: int = 0,
        *,
        is_premium_required: bool = False,
        raw_body: str = "",
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.message = message
        self.is_premium_required = is_premium_required
        self.raw_body = raw_body


def _parse_revision_token(raw_rev: str | None) -> int | None:
    if not raw_rev:
        return None
    token = raw_rev.strip().lower()
    if token in ("", "latest", "undefined", "null"):
        return None
    if re.fullmatch(r"\d+", token):
        val = int(token)
        return val if val > 0 else None
    return None


def collection_web_url(domain: str, slug: str, revision: int | None = None) -> str:
    """Return the Nexus Mods web URL for a collection (optionally pinned to a revision)."""
    game = domain or GAME_DOMAIN
    base = f"https://www.nexusmods.com/games/{game}/collections/{slug}"
    if revision is not None and int(revision) > 0:
        return f"{base}/revisions/{int(revision)}"
    return base


def parse_nexus_input(text: str, default_domain: str = GAME_DOMAIN) -> dict[str, Any]:
    """Parse an nxm:// URI, Nexus Mods web URL (mod or collection), or plain numeric mod ID.

    Returns a dictionary with keys:
      type: "nxm" | "mod_url" | "mod_id" | "collection_nxm" | "collection_url"
      domain: str
      mod_id: int | None
      file_id: int | None
      slug: str | None
      revision: int | None
      key: str | None
      expires: str | None
      user_id: str | None
    """
    raw = (text or "").strip().strip("\"'<>")
    if not raw:
        raise ValueError(
            "Input is empty. Enter a Nexus mod ID, a Nexus Mods URL, a collection URL, or an nxm:// link."
        )

    # 1. Plain integer mod ID
    if re.fullmatch(r"\d+", raw):
        mod_id = int(raw)
        if mod_id <= 0:
            raise ValueError("Nexus mod ID must be a positive integer.")
        return {
            "type": "mod_id",
            "domain": default_domain or GAME_DOMAIN,
            "mod_id": mod_id,
            "file_id": None,
            "slug": None,
            "revision": None,
            "key": None,
            "expires": None,
            "user_id": None,
        }

    # 2. nxm:// link (mod or collection)
    if raw.lower().startswith("nxm://"):
        parsed = urllib.parse.urlparse(raw)
        domain = (parsed.netloc or "").strip().lower()
        if not domain or not re.fullmatch(r"[a-z0-9_-]+", domain):
            raise ValueError(f"Invalid game domain in NXM link: {raw!r}")

        qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=False)

        def _first(name: str) -> str | None:
            vals = qs.get(name)
            return vals[0] if vals else None

        # 2a. Collection NXM URI:
        #   nxm://<game>/collections/<slug>/revisions/<rev|latest>
        #   nxm://<game>/collections/<slug>?revision=<rev>
        coll_match = re.fullmatch(
            r"/collections/([a-z0-9_-]+)(?:/revisions/([^/]+))?/?",
            parsed.path or "",
            flags=re.IGNORECASE,
        )
        if coll_match:
            slug = coll_match.group(1)
            rev = _parse_revision_token(coll_match.group(2) or _first("revision"))
            return {
                "type": "collection_nxm",
                "domain": domain,
                "mod_id": None,
                "file_id": None,
                "slug": slug,
                "revision": rev,
                "key": _first("key"),
                "expires": _first("expires"),
                "user_id": _first("user_id"),
            }

        # 2b. Mod file NXM URI
        path_match = re.fullmatch(
            r"/mods/(\d+)(?:/files/(\d+))?/?",
            parsed.path or "",
            flags=re.IGNORECASE,
        )
        if not path_match:
            raise ValueError(
                f"Invalid NXM link path (expected nxm://<game>/mods/<mod_id>/files/<file_id> "
                f"or nxm://<game>/collections/<slug>/revisions/<rev>): {raw!r}"
            )

        mod_id = int(path_match.group(1))
        file_id = int(path_match.group(2)) if path_match.group(2) else None

        return {
            "type": "nxm",
            "domain": domain,
            "mod_id": mod_id,
            "file_id": file_id,
            "slug": None,
            "revision": None,
            "key": _first("key"),
            "expires": _first("expires"),
            "user_id": _first("user_id"),
        }

    # 3. Nexus Mods web URL (with or without scheme)
    candidate = raw
    if re.match(r"^(?:(?:www|next)\.)?nexusmods\.com/", candidate, flags=re.IGNORECASE):
        candidate = "https://" + candidate

    parsed = urllib.parse.urlparse(candidate)
    host = (parsed.netloc or "").lower()
    if parsed.scheme in ("http", "https") and (
        host == "nexusmods.com" or host.endswith(".nexusmods.com")
    ):
        qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=False)

        # 3a. Collection URL:
        #   https://next.nexusmods.com/<game>/collections/<slug>[/revisions/<rev>]
        #   https://www.nexusmods.com/games/<game>/collections/<slug>[/revisions/<rev>]
        #   https://www.nexusmods.com/<game>/collections/<slug>[/revisions/<rev>]
        coll_url_match = re.match(
            r"^/(?:games/)?([a-z0-9_-]+)/collections/([a-z0-9_-]+)(?:/revisions/([^/?#]+))?(?:/.*)?$",
            parsed.path or "",
            flags=re.IGNORECASE,
        )
        if coll_url_match:
            domain = coll_url_match.group(1).lower()
            slug = coll_url_match.group(2)
            raw_rev = coll_url_match.group(3) or (qs.get("revision") or [None])[0]
            rev = _parse_revision_token(raw_rev)
            return {
                "type": "collection_url",
                "domain": domain,
                "mod_id": None,
                "file_id": None,
                "slug": slug,
                "revision": rev,
                "key": None,
                "expires": None,
                "user_id": None,
            }

        # 3b. Mod URL
        url_match = re.match(
            r"^/(?:games/)?([a-z0-9_-]+)/mods/(\d+)(?:/files/(\d+))?(?:/.*)?$",
            parsed.path or "",
            flags=re.IGNORECASE,
        )
        if not url_match:
            raise ValueError(
                f"Could not find a Nexus mod ID or collection slug in URL: {raw!r}"
            )
        domain = url_match.group(1).lower()
        mod_id = int(url_match.group(2))
        file_id: int | None = int(url_match.group(3)) if url_match.group(3) else None

        if file_id is None:
            raw_fid = (qs.get("file_id") or [None])[0]
            if raw_fid and raw_fid.isdigit():
                file_id = int(raw_fid)

        return {
            "type": "mod_url",
            "domain": domain,
            "mod_id": mod_id,
            "file_id": file_id,
            "slug": None,
            "revision": None,
            "key": None,
            "expires": None,
            "user_id": None,
        }

    raise ValueError(
        f"Unrecognized Nexus Mods input: {raw!r}. "
        "Provide an nxm:// link, a nexusmods.com mod/collection URL, or a numeric mod ID."
    )


def parse_collection_input(
    text: str,
    default_domain: str = GAME_DOMAIN,
    explicit_revision: int | None = None,
) -> dict[str, Any]:
    """Parse a Nexus Collection URL, nxm:// collection URI, or collection slug.

    Accepts:
      - https://www.nexusmods.com/games/fallout4/collections/5atq9t
      - https://next.nexusmods.com/fallout4/collections/5atq9t/revisions/287
      - nxm://fallout4/collections/5atq9t/revisions/287
      - nxm://fallout4/collections/5atq9t?revision=287
      - 5atq9t  |  5atq9t/287  |  5atq9t@287  |  fallout4/5atq9t  |  fallout4/5atq9t/287
    """
    raw = (text or "").strip().strip("\"'<>")
    if not raw:
        raise ValueError(
            "Enter a Nexus Mods collection URL, collection slug (e.g. '5atq9t'), or nxm:// collection link."
        )

    # Try URL / nxm:// first via parse_nexus_input
    if raw.lower().startswith(("nxm://", "http://", "https://")) or re.match(
        r"^(?:(?:www|next)\.)?nexusmods\.com/", raw, flags=re.IGNORECASE
    ):
        parsed = parse_nexus_input(raw, default_domain=default_domain)
        if parsed["type"] not in ("collection_url", "collection_nxm") or not parsed.get("slug"):
            raise ValueError(
                f"Input looks like a Nexus mod link rather than a Collection link: {raw!r}"
            )
        rev = explicit_revision if explicit_revision is not None else parsed.get("revision")
        return {
            "type": parsed["type"],
            "domain": str(parsed.get("domain") or default_domain or GAME_DOMAIN),
            "slug": str(parsed["slug"]),
            "revision": int(rev) if rev is not None else None,
        }

    # Bare slug formats:
    #   <slug>
    #   <slug>/<rev> or <slug>@<rev>
    #   <domain>/<slug>[/<rev>]
    m_dom_slug = re.fullmatch(
        r"([a-z0-9_-]+)/([a-z0-9_-]+)(?:/(\d+))?",
        raw,
        flags=re.IGNORECASE,
    )
    if m_dom_slug:
        first, second, third = m_dom_slug.group(1), m_dom_slug.group(2), m_dom_slug.group(3)
        if third is not None:
            domain = first.lower()
            slug = second
            rev = _parse_revision_token(third)
        elif second.isdigit():
            domain = default_domain or GAME_DOMAIN
            slug = first
            rev = _parse_revision_token(second)
        else:
            domain = first.lower()
            slug = second
            rev = None
        if explicit_revision is not None:
            rev = int(explicit_revision)
        return {
            "type": "collection_slug",
            "domain": domain,
            "slug": slug,
            "revision": rev,
        }

    m_slug_at = re.fullmatch(r"([a-z0-9_-]+)(?:@(\d+))?", raw, flags=re.IGNORECASE)
    if m_slug_at:
        slug = m_slug_at.group(1)
        rev = _parse_revision_token(m_slug_at.group(2))
        if explicit_revision is not None:
            rev = int(explicit_revision)
        return {
            "type": "collection_slug",
            "domain": default_domain or GAME_DOMAIN,
            "slug": slug,
            "revision": rev,
        }

    raise ValueError(
        f"Unrecognized Nexus Collection input: {raw!r}. "
        "Paste a Nexus Collection URL, collection slug, or nxm:// collection link."
    )


def sanitize_request_url(url: str) -> str:
    """Percent-encode spaces/control/unicode chars in URL path & query without double-encoding."""
    parts = urllib.parse.urlsplit(url.strip())
    encoded_path = urllib.parse.quote(parts.path, safe="/:@!$&'()*+,;=-._~%")
    encoded_query = urllib.parse.quote(parts.query, safe="=&/:@!$'*+,;?-._~%")
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, encoded_path, encoded_query, parts.fragment))


def _validate_download_url(url: str) -> str:
    """Enforce HTTPS-only external download URLs and block SSRF to loopback/private/link-local hosts."""
    cleaned = sanitize_request_url(url)
    parts = urllib.parse.urlsplit(cleaned)
    if parts.scheme.lower() != "https":
        raise ValueError(f"Refused non-HTTPS download URL: {cleaned!r}")
    host = (parts.hostname or "").strip().lower()
    if not host:
        raise ValueError(f"Download URL is missing a hostname: {cleaned!r}")
    if host in ("localhost", "localhost.localdomain") or host.endswith(".localhost"):
        raise ValueError(f"Refused loopback download URL: {cleaned!r}")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None and (
        ip.is_loopback or ip.is_private or ip.is_link_local or ip.is_reserved or ip.is_unspecified
    ):
        raise ValueError(f"Refused non-public IP download URL: {cleaned!r}")
    return cleaned


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Sanitize spaces/special chars and enforce HTTPS-only public hosts across redirects."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        validated = _validate_download_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, validated)


def open_download_url(url: str, *, headers: dict[str, str] | None = None, timeout: float = 60.0):
    """Open an HTTPS download URL safely, encoding spaces and validating any redirects."""
    safe_url = _validate_download_url(url)
    req = urllib.request.Request(
        safe_url,
        headers=headers
        or {
            "User-Agent": f"{APP_NAME}/{APP_VERSION} (Linux)",
            "Accept": "*/*",
        },
        method="GET",
    )
    opener = urllib.request.build_opener(_SafeRedirectHandler())
    return opener.open(req, timeout=timeout)


def manual_nexus_download_url(
    domain: str,
    mod_id: int,
    file_id: int | None = None,
) -> str:
    """Return the browser URL for manually downloading a mod or specific file on Nexus Mods."""
    game = domain or GAME_DOMAIN
    if file_id is not None:
        return f"https://www.nexusmods.com/{game}/mods/{mod_id}?tab=files&file_id={file_id}&nmm=1"
    return f"https://www.nexusmods.com/{game}/mods/{mod_id}?tab=files"


def _file_sort_key(file_entry: dict[str, Any]) -> tuple[int, int, int, int]:
    cat_name = str(file_entry.get("category_name") or "").strip().upper()
    if not cat_name:
        cat_id = file_entry.get("category_id")
        if isinstance(cat_id, int):
            cat_name = _FILE_CATEGORY_ID_MAP.get(cat_id, "")
    cat_rank = _FILE_CATEGORY_ORDER.get(cat_name, 4)
    is_primary = 0 if file_entry.get("is_primary") else 1
    uploaded_ts = int(file_entry.get("uploaded_timestamp") or 0)
    fid = int(file_entry.get("file_id") or file_entry.get("id") or 0)
    return (cat_rank, is_primary, -uploaded_ts, -fid)


class NexusClient:
    """Thread-safe HTTP client for the Nexus Mods v1 REST API."""

    BASE_URL = NEXUS_API_BASE

    def __init__(self, api_key: str = "", timeout: float = 20.0) -> None:
        self.api_key = api_key
        self.timeout = timeout
        self._rl_lock = threading.Lock()
        self._rate_limits: dict[str, Any] = {
            "daily_limit": None,
            "daily_remaining": None,
            "hourly_limit": None,
            "hourly_remaining": None,
            "daily_reset": "",
            "hourly_reset": "",
        }

    def get_rate_limits(self) -> dict[str, Any]:
        with self._rl_lock:
            return dict(self._rate_limits)

    def _capture_rate_limits(self, headers: Any) -> None:
        if headers is None:
            return
        updates: dict[str, Any] = {}
        for header_name, (key, as_int) in _RATE_LIMIT_HEADERS.items():
            val = headers.get(header_name)
            if val is None:
                continue
            if as_int:
                try:
                    updates[key] = int(val)
                except (ValueError, TypeError):
                    pass
            else:
                updates[key] = str(val)
        if updates:
            with self._rl_lock:
                self._rate_limits.update(updates)

    def _headers(self, api_key: str) -> dict[str, str]:
        return {
            "accept": "application/json",
            "apikey": api_key,
            "Application-Name": APP_NAME,
            "Application-Version": APP_VERSION,
            "User-Agent": f"{APP_NAME}/{APP_VERSION} (Linux)",
        }

    def _request(
        self,
        path: str,
        *,
        query: dict[str, str] | None = None,
        api_key: str | None = None,
    ) -> Any:
        key = self.api_key if api_key is None else api_key
        if not key:
            raise NexusAPIError(
                "Nexus Mods API key is not configured. Add your personal API key in Settings.",
                status_code=401,
            )

        url = f"{self.BASE_URL}{path}"
        if query:
            url = f"{url}?{urllib.parse.urlencode(query)}"

        req = urllib.request.Request(url, headers=self._headers(key), method="GET")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                self._capture_rate_limits(resp.headers)
                raw = resp.read().decode("utf-8", errors="replace")
                try:
                    return json.loads(raw)
                except json.JSONDecodeError as exc:
                    raise NexusAPIError(
                        f"Invalid JSON response from Nexus Mods API: {exc}",
                        status_code=getattr(resp, "status", 200),
                        raw_body=raw,
                    ) from exc
        except urllib.error.HTTPError as exc:
            self._capture_rate_limits(exc.headers)
            raw_body = ""
            try:
                raw_body = exc.read().decode("utf-8", errors="replace")
            except Exception:
                pass
            detail = self._extract_error_message(raw_body, exc.code, exc.reason)
            raise NexusAPIError(
                detail,
                status_code=exc.code,
                raw_body=raw_body,
            ) from exc
        except urllib.error.URLError as exc:
            raise NexusAPIError(
                f"Unable to reach Nexus Mods API: {exc.reason}",
                status_code=0,
            ) from exc
        except (TimeoutError, OSError) as exc:
            raise NexusAPIError(
                f"Network error contacting Nexus Mods API: {exc}",
                status_code=0,
            ) from exc

    @staticmethod
    def _extract_error_message(raw_body: str, status_code: int, reason: Any) -> str:
        if raw_body:
            try:
                data = json.loads(raw_body)
                if isinstance(data, dict):
                    msg = data.get("message") or data.get("error")
                    if msg:
                        return str(msg)
            except json.JSONDecodeError:
                pass
        if status_code == 401:
            return "Invalid or expired Nexus Mods API key."
        if status_code == 403:
            return "Access forbidden by Nexus Mods API."
        if status_code == 404:
            return "Requested mod or file was not found on Nexus Mods."
        if status_code == 429:
            return "Nexus Mods API rate limit exceeded. Please wait before retrying."
        return f"Nexus Mods API error (HTTP {status_code}: {reason})."

    def validate_key(self, api_key: str | None = None) -> dict[str, Any]:
        result = self._request("/users/validate.json", api_key=api_key)
        return result if isinstance(result, dict) else {}

    def get_mod(self, mod_id: int, domain: str = GAME_DOMAIN) -> dict[str, Any]:
        result = self._request(f"/games/{domain}/mods/{mod_id}.json")
        return result if isinstance(result, dict) else {}

    def get_mod_files(self, mod_id: int, domain: str = GAME_DOMAIN) -> dict[str, Any]:
        result = self._request(f"/games/{domain}/mods/{mod_id}/files.json")
        if not isinstance(result, dict):
            return {"files": [], "file_updates": []}
        files = result.get("files")
        if isinstance(files, list):
            result["files"] = sorted(files, key=_file_sort_key)
        return result

    def get_download_links(
        self,
        mod_id: int,
        file_id: int,
        domain: str = GAME_DOMAIN,
        key: str | None = None,
        expires: str | None = None,
    ) -> list[dict[str, Any]]:
        query: dict[str, str] = {}
        if key:
            query["key"] = str(key)
        if expires:
            query["expires"] = str(expires)

        try:
            result = self._request(
                f"/games/{domain}/mods/{mod_id}/files/{file_id}/download_link.json",
                query=query or None,
            )
        except NexusAPIError as exc:
            if exc.status_code == 403 and not (key and expires):
                raise NexusAPIError(
                    "Direct API downloads require a Nexus Mods Premium account. "
                    "Free accounts can download via the 'Mod Manager Download' (nxm://) button "
                    "on Nexus Mods or by using Manual Download.",
                    status_code=403,
                    is_premium_required=True,
                    raw_body=exc.raw_body,
                ) from exc
            if exc.status_code == 403 and (key and expires):
                raise NexusAPIError(
                    "This NXM download link has expired or been rejected by Nexus Mods. "
                    "Click 'Mod Manager Download' on Nexus Mods again to generate a fresh link.",
                    status_code=403,
                    is_premium_required=False,
                    raw_body=exc.raw_body,
                ) from exc
            raise

        return result if isinstance(result, list) else []

    def get_trending(self, domain: str = GAME_DOMAIN) -> list[dict[str, Any]]:
        result = self._request(f"/games/{domain}/mods/trending.json")
        return result if isinstance(result, list) else []

    def get_latest_updated(self, domain: str = GAME_DOMAIN) -> list[dict[str, Any]]:
        result = self._request(f"/games/{domain}/mods/latest_updated.json")
        return result if isinstance(result, list) else []


def _sanitize_filename(name: str, fallback: str) -> str:
    base = Path(name.replace("\\", "/")).name.strip()
    cleaned = re.sub(r"[^\w.\- ()\[\]+]", "_", base)
    cleaned = cleaned.strip(" .")
    if not cleaned or cleaned in (".", ".."):
        return fallback
    return cleaned


def _has_archive_extension(name: str) -> bool:
    lower = name.lower()
    return any(lower.endswith(ext) for ext in _ARCHIVE_EXTENSIONS)


def _extract_extension_from_url(url: str) -> str:
    url_name = urllib.parse.unquote(Path(urllib.parse.urlparse(url).path).name)
    lower = url_name.lower()
    for ext in _ARCHIVE_EXTENSIONS:
        if lower.endswith(ext):
            return url_name[len(url_name) - len(ext) :]
    return Path(url_name).suffix


def _unique_dest_path(directory: Path, filename: str) -> Path:
    candidate = directory / filename
    if not candidate.exists() and not candidate.with_name(candidate.name + ".part").exists():
        return candidate
    stem = candidate.stem
    suffix = candidate.suffix
    counter = 1
    while True:
        alt = directory / f"{stem} ({counter}){suffix}"
        if not alt.exists() and not alt.with_name(alt.name + ".part").exists():
            return alt
        counter += 1


class DownloadManager:
    """Manages asynchronous Nexus Mods downloads with progress tracking and cancellation."""

    CHUNK_SIZE = 65536
    UPDATE_INTERVAL_SEC = 0.25

    def __init__(
        self,
        config_mgr: ConfigManager,
        store: StateStore,
        on_event: Callable[[str, dict[str, Any]], None] | None = None,
    ) -> None:
        self.config_mgr = config_mgr
        self.store = store
        self.on_event = on_event
        self._lock = threading.RLock()
        self._active: dict[str, dict[str, Any]] = {}
        self.client = NexusClient(api_key=self.config_mgr.get().nexus_api_key)

    def _get_client(self) -> NexusClient:
        self.client.api_key = self.config_mgr.get().nexus_api_key
        return self.client

    def _emit(self, event_type: str, payload: dict[str, Any]) -> None:
        if self.on_event is None:
            return
        try:
            self.on_event(event_type, payload)
        except Exception:
            pass

    def _decorate_record(
        self,
        record: dict[str, Any],
        bytes_per_sec: float | None = None,
    ) -> dict[str, Any]:
        out = dict(record)
        dl_id = out.get("id", "")
        if bytes_per_sec is None:
            with self._lock:
                active = self._active.get(dl_id)
                speed = float(active["bytes_per_sec"]) if active else 0.0
        else:
            speed = float(bytes_per_sec)

        status = out.get("status", "")
        downloaded = int(out.get("bytes_downloaded") or 0)
        total = int(out.get("total_bytes") or 0)
        if status == "completed":
            percent = 100.0
            speed = 0.0
        elif total > 0:
            percent = round(min(100.0, (downloaded / total) * 100.0), 1)
        else:
            percent = 0.0

        out["bytes_per_sec"] = int(speed)
        out["percent"] = percent
        dest_raw = str(out.get("dest_path") or "")
        out["file_exists"] = bool(dest_raw and Path(dest_raw).is_file())
        return out

    def list_downloads(self) -> list[dict[str, Any]]:
        records = self.store.list_downloads()
        return [self._decorate_record(r) for r in records]

    def start_nexus_download(
        self,
        mod_id: int,
        file_id: int,
        domain: str = GAME_DOMAIN,
        mod_name: str = "",
        file_name: str = "",
        key: str | None = None,
        expires: str | None = None,
    ) -> dict[str, Any]:
        client = self._get_client()
        # Synchronous CDN link lookup so auth / Premium 403 errors propagate immediately.
        links = client.get_download_links(
            mod_id=mod_id,
            file_id=file_id,
            domain=domain,
            key=key,
            expires=expires,
        )
        uri = ""
        for item in links:
            if isinstance(item, dict):
                candidate = item.get("URI") or item.get("uri") or ""
                if candidate:
                    uri = str(candidate)
                    break
        if not uri:
            raise NexusAPIError(
                "Nexus Mods returned no download mirror URLs for this file.",
                status_code=502,
            )

        cfg = self.config_mgr.get()
        game_id = cfg.active_game
        target_store = self.store
        downloads_dir = cfg.effective_downloads_dir()
        downloads_dir.mkdir(parents=True, exist_ok=True)

        url_basename = urllib.parse.unquote(Path(urllib.parse.urlparse(uri).path).name)
        fallback_name = url_basename or f"mod_{mod_id}_file_{file_id}.zip"
        chosen_name = file_name.strip() if file_name else fallback_name
        if chosen_name and not _has_archive_extension(chosen_name):
            ext = _extract_extension_from_url(uri)
            if ext and not chosen_name.lower().endswith(ext.lower()):
                chosen_name = f"{chosen_name}{ext}"

        safe_name = _sanitize_filename(chosen_name, f"mod_{mod_id}_file_{file_id}.zip")
        dest_path = _unique_dest_path(downloads_dir, safe_name)

        download_id = uuid.uuid4().hex[:12]
        cancel_event = threading.Event()

        record = target_store.upsert_download(
            {
                "id": download_id,
                "nexus_mod_id": mod_id,
                "nexus_file_id": file_id,
                "mod_name": mod_name or f"Nexus Mod #{mod_id}",
                "file_name": dest_path.name,
                "url": uri,
                "dest_path": str(dest_path),
                "status": "downloading",
                "bytes_downloaded": 0,
                "total_bytes": 0,
                "error": "",
            }
        )

        with self._lock:
            self._active[download_id] = {
                "cancel_event": cancel_event,
                "bytes_per_sec": 0.0,
                "deleted": False,
            }

        decorated = self._decorate_record(record, bytes_per_sec=0.0)
        decorated["game_id"] = game_id
        self._emit("download_update", decorated)

        worker = threading.Thread(
            target=self._download_worker,
            args=(download_id, uri, dest_path, cancel_event, target_store, game_id),
            name=f"vaultlink-dl-{download_id}",
            daemon=True,
        )
        worker.start()
        return decorated

    def _is_deleted(self, download_id: str) -> bool:
        with self._lock:
            entry = self._active.get(download_id)
            return bool(entry and entry.get("deleted"))

    def _download_worker(
        self,
        download_id: str,
        uri: str,
        dest_path: Path,
        cancel_event: threading.Event,
        target_store: StateStore | None = None,
        game_id: str = "",
    ) -> None:
        store_ref = target_store or self.store
        part_path = dest_path.with_name(dest_path.name + ".part")
        bytes_downloaded = 0
        total_bytes = 0
        speed_ema = 0.0

        def _persist(
            status: str,
            *,
            downloaded: int,
            total: int,
            error: str = "",
            speed: float = 0.0,
        ) -> None:
            if self._is_deleted(download_id):
                return
            current = store_ref.get_download(download_id)
            if current is None:
                return
            current["status"] = status
            current["bytes_downloaded"] = downloaded
            current["total_bytes"] = total
            current["error"] = error
            saved = store_ref.upsert_download(current)
            payload = self._decorate_record(saved, bytes_per_sec=speed)
            if game_id:
                payload["game_id"] = game_id
            self._emit("download_update", payload)

        try:
            dest_path.parent.mkdir(parents=True, exist_ok=True)
            with open_download_url(
                uri,
                headers={
                    "User-Agent": f"{APP_NAME}/{APP_VERSION} (Linux)",
                    "Accept": "*/*",
                },
                timeout=60.0,
            ) as resp:
                cl = resp.headers.get("Content-Length")
                if cl:
                    try:
                        total_bytes = max(0, int(cl))
                    except ValueError:
                        total_bytes = 0

                if total_bytes > 0:
                    _persist(
                        "downloading",
                        downloaded=0,
                        total=total_bytes,
                        speed=0.0,
                    )

                last_tick = time.monotonic()
                bytes_since_tick = 0

                with open(part_path, "wb") as out_f:
                    while True:
                        if cancel_event.is_set():
                            break
                        chunk = resp.read(self.CHUNK_SIZE)
                        if not chunk:
                            break
                        out_f.write(chunk)
                        n = len(chunk)
                        bytes_downloaded += n
                        bytes_since_tick += n

                        now = time.monotonic()
                        dt = now - last_tick
                        if dt >= self.UPDATE_INTERVAL_SEC:
                            instant_speed = bytes_since_tick / dt if dt > 0 else 0.0
                            speed_ema = (
                                instant_speed
                                if speed_ema <= 0.0
                                else (0.4 * instant_speed + 0.6 * speed_ema)
                            )
                            with self._lock:
                                if download_id in self._active:
                                    self._active[download_id]["bytes_per_sec"] = speed_ema
                            _persist(
                                "downloading",
                                downloaded=bytes_downloaded,
                                total=total_bytes,
                                speed=speed_ema,
                            )
                            last_tick = now
                            bytes_since_tick = 0

            if cancel_event.is_set():
                part_path.unlink(missing_ok=True)
                _persist(
                    "cancelled",
                    downloaded=bytes_downloaded,
                    total=total_bytes,
                    error="",
                    speed=0.0,
                )
                return

            os.replace(part_path, dest_path)
            if total_bytes <= 0:
                total_bytes = bytes_downloaded
            _persist(
                "completed",
                downloaded=bytes_downloaded,
                total=total_bytes,
                error="",
                speed=0.0,
            )
        except Exception as exc:
            try:
                part_path.unlink(missing_ok=True)
            except OSError:
                pass
            if cancel_event.is_set():
                _persist(
                    "cancelled",
                    downloaded=bytes_downloaded,
                    total=total_bytes,
                    error="",
                    speed=0.0,
                )
            else:
                _persist(
                    "failed",
                    downloaded=bytes_downloaded,
                    total=total_bytes,
                    error=str(exc),
                    speed=0.0,
                )
        finally:
            with self._lock:
                self._active.pop(download_id, None)

    def handle_nxm_uri(self, uri: str) -> dict[str, Any]:
        parsed = parse_nexus_input(uri)
        mod_id = parsed.get("mod_id")
        file_id = parsed.get("file_id")
        if not mod_id or not file_id:
            raise ValueError(
                "NXM URI must specify both a mod ID and a file ID "
                "(expected nxm://<game>/mods/<mod_id>/files/<file_id>)."
            )

        domain = str(parsed.get("domain") or GAME_DOMAIN)
        mod_name = ""
        file_name = ""

        cfg = self.config_mgr.get()
        if cfg.nexus_api_key:
            client = self._get_client()
            try:
                mod_info = client.get_mod(mod_id, domain=domain)
                mod_name = str(mod_info.get("name") or "")
            except Exception:
                pass
            try:
                files_info = client.get_mod_files(mod_id, domain=domain)
                for f in files_info.get("files", []):
                    if isinstance(f, dict) and int(f.get("file_id") or 0) == file_id:
                        file_name = str(f.get("file_name") or f.get("name") or "")
                        break
            except Exception:
                pass

        record = self.start_nexus_download(
            mod_id=mod_id,
            file_id=file_id,
            domain=domain,
            mod_name=mod_name,
            file_name=file_name,
            key=parsed.get("key"),
            expires=parsed.get("expires"),
        )
        return {"parsed": parsed, "download": record}

    def cancel_download(self, download_id: str) -> bool:
        was_active = False
        with self._lock:
            entry = self._active.get(download_id)
            if entry is not None:
                entry["cancel_event"].set()
                entry["bytes_per_sec"] = 0.0
                was_active = True

        existing = self.store.get_download(download_id)
        if existing is None:
            return was_active

        if existing.get("status") in ("queued", "downloading"):
            existing["status"] = "cancelled"
            existing["error"] = ""
            saved = self.store.upsert_download(existing)
            payload = self._decorate_record(saved, bytes_per_sec=0.0)
            payload["game_id"] = self.config_mgr.get().active_game
            self._emit("download_update", payload)
            return True

        return was_active

    def delete_download(self, download_id: str, delete_file: bool = False) -> bool:
        with self._lock:
            entry = self._active.get(download_id)
            if entry is not None:
                entry["deleted"] = True
                entry["cancel_event"].set()

        existing = self.store.get_download(download_id)
        if existing is None:
            return False

        deleted = self.store.delete_download(download_id)
        if delete_file and existing.get("dest_path"):
            dest = Path(existing["dest_path"])
            dest_str = str(dest)
            remaining = self.store.list_downloads()
            still_referenced = any(str(r.get("dest_path") or "") == dest_str for r in remaining)
            was_incomplete = str(existing.get("status") or "").lower() in ("failed", "cancelled")

            # Never delete the final archive when removing a failed/cancelled entry or when another
            # download record still owns that same file path on disk.
            if not still_referenced:
                targets = (
                    (dest.with_name(dest.name + ".part"),)
                    if was_incomplete
                    else (dest, dest.with_name(dest.name + ".part"))
                )
                for target in targets:
                    try:
                        target.unlink(missing_ok=True)
                    except OSError:
                        pass

        if deleted:
            self._emit(
                "download_deleted",
                {"id": download_id, "game_id": self.config_mgr.get().active_game},
            )
        return deleted


def get_desktop_file_path() -> Path:
    """Return the XDG desktop entry path for the VaultLink nxm:// handler."""
    xdg = os.environ.get("XDG_DATA_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".local" / "share"
    return base / "applications" / DESKTOP_FILE_NAME


def check_nxm_handler() -> dict[str, Any]:
    """Check whether the Linux x-scheme-handler/nxm desktop entry is installed and default."""
    desktop_path = get_desktop_file_path()
    installed = desktop_path.is_file()
    current_default = ""

    if shutil.which("xdg-mime"):
        try:
            proc = subprocess.run(
                ["xdg-mime", "query", "default", "x-scheme-handler/nxm"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            if proc.returncode == 0:
                current_default = proc.stdout.strip()
        except (OSError, subprocess.SubprocessError):
            current_default = ""

    is_default = installed and (current_default == DESKTOP_FILE_NAME)
    return {
        "installed": installed,
        "is_default": is_default,
        "desktop_file": str(desktop_path),
        "current_default": current_default,
    }


def _escape_desktop_exec_arg(arg: str) -> str:
    """Quote an Exec= argument per Freedesktop Desktop Entry specification."""
    escaped = (
        arg.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("$", "\\$")
        .replace("`", "\\`")
    )
    return f'"{escaped}"'


def _write_mimeapps_nxm_default(desktop_name: str) -> None:
    """Pure-Python fallback to register x-scheme-handler/nxm in ~/.config/mimeapps.list."""
    xdg_cfg = os.environ.get("XDG_CONFIG_HOME")
    cfg_dir = Path(xdg_cfg).expanduser() if xdg_cfg else Path.home() / ".config"
    mimeapps = cfg_dir / "mimeapps.list"
    try:
        cfg_dir.mkdir(parents=True, exist_ok=True)
        lines = mimeapps.read_text(encoding="utf-8", errors="ignore").splitlines() if mimeapps.is_file() else []
        out: list[str] = []
        in_default = False
        replaced = False
        found_section = False
        for line in lines:
            stripped = line.strip()
            if stripped.startswith("[") and stripped.endswith("]"):
                if in_default and not replaced:
                    out.append(f"x-scheme-handler/nxm={desktop_name}")
                    replaced = True
                in_default = stripped == "[Default Applications]"
                if in_default:
                    found_section = True
                out.append(line)
                continue
            if in_default and stripped.startswith("x-scheme-handler/nxm="):
                out.append(f"x-scheme-handler/nxm={desktop_name}")
                replaced = True
                continue
            out.append(line)
        if in_default and not replaced:
            out.append(f"x-scheme-handler/nxm={desktop_name}")
            replaced = True
        if not found_section:
            if out and out[-1].strip():
                out.append("")
            out.append("[Default Applications]")
            out.append(f"x-scheme-handler/nxm={desktop_name}")
        mimeapps.write_text("\n".join(out) + "\n", encoding="utf-8")
    except OSError:
        pass


def register_nxm_handler(launcher_script: Path) -> dict[str, Any]:
    """Register VaultLink as the Linux desktop handler for nxm:// URLs (Mint Cinnamon & SteamOS KDE)."""
    script_path = Path(launcher_script).expanduser().resolve()
    desktop_path = get_desktop_file_path()
    desktop_path.parent.mkdir(parents=True, exist_ok=True)

    icon_candidate = Path(__file__).resolve().parent / "web" / "favicon.svg"
    icon_line = f"Icon={icon_candidate}\n" if icon_candidate.is_file() else "Icon=applications-games\n"
    exec_line = f"Exec={_escape_desktop_exec_arg(sys.executable)} {_escape_desktop_exec_arg(str(script_path))} --nxm %u\n"

    desktop_content = (
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Name=VaultLink NXM Handler\n"
        "Comment=Open Nexus Mods nxm:// links in VaultLink\n"
        f"{exec_line}"
        f"{icon_line}"
        "Terminal=false\n"
        "NoDisplay=true\n"
        "Categories=Game;Utility;\n"
        "MimeType=x-scheme-handler/nxm;\n"
    )
    desktop_path.write_text(desktop_content, encoding="utf-8")

    xdg_ok = False
    if shutil.which("xdg-mime"):
        try:
            proc = subprocess.run(
                ["xdg-mime", "default", DESKTOP_FILE_NAME, "x-scheme-handler/nxm"],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            xdg_ok = proc.returncode == 0
        except (OSError, subprocess.SubprocessError):
            xdg_ok = False
    if not xdg_ok:
        _write_mimeapps_nxm_default(DESKTOP_FILE_NAME)

    if shutil.which("update-desktop-database"):
        try:
            subprocess.run(
                ["update-desktop-database", str(desktop_path.parent)],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            pass

    # Refresh KDE Plasma KSycoca cache so SteamOS / Flatpak browsers (xdg-desktop-portal-kde) pick it up immediately
    for ksycoca in ("kbuildsycoca6", "kbuildsycoca5"):
        if shutil.which(ksycoca):
            try:
                subprocess.run(
                    [ksycoca],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=10,
                    check=False,
                )
            except (OSError, subprocess.SubprocessError):
                pass
            break

    return check_nxm_handler()
