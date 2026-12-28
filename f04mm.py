#!/usr/bin/env python3
"""VaultLink — Fallout 4 Mod Manager for Linux (Standalone Desktop App & CLI)."""

from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

# Ensure package root is importable regardless of current working directory
_ROOT_DIR = Path(__file__).resolve().parent
if str(_ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(_ROOT_DIR))

from f04mm import APP_DISPLAY_NAME, APP_VERSION  # noqa: E402
from f04mm.config import ConfigManager, StateStore  # noqa: E402
from f04mm.desktop import (  # noqa: E402
    DesktopBackendUnavailableError,
    detect_desktop_backends,
    has_gui_display,
    open_external_url,
    run_desktop_window,
)
from f04mm.diagnostics import run_health_checks  # noqa: E402
from f04mm.games import GAME_ORDER, get_game  # noqa: E402
from f04mm.nexus import register_nxm_handler  # noqa: E402
from f04mm.server import (  # noqa: E402
    VaultLinkApp,
    create_server,
    read_server_info,
)


def probe_running_server(timeout: float = 0.75) -> dict[str, Any] | None:
    """Return runtime metadata for an already-running local VaultLink server if reachable."""
    info = read_server_info()
    if not info:
        return None
    host = str(info.get("host") or "127.0.0.1")
    port = info.get("port")
    if not port:
        return None
    base_url = f"http://{host}:{int(port)}"
    token = str(info.get("token") or "").strip()
    headers = {"Accept": "application/json"}
    if token:
        headers["X-VaultLink-Token"] = token
    req = urllib.request.Request(f"{base_url}/api/status", headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status != 200:
                return None
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError):
        return None
    launch_url = f"{base_url}/?token={urllib.parse.quote(token)}" if token else base_url
    return {**info, "url": base_url, "launch_url": launch_url}


def forward_nxm_to_running_server(uri: str) -> tuple[bool, int, str]:
    """Try forwarding an nxm:// URI to an already-running VaultLink instance.

    Returns (server_was_reachable, exit_code, message).
    """
    info = read_server_info()
    if not info:
        return False, 0, ""

    host = str(info.get("host") or "127.0.0.1")
    port = info.get("port")
    if not port:
        return False, 0, ""

    endpoint = f"http://{host}:{int(port)}/api/nexus/nxm"
    payload = json.dumps({"uri": uri}).encode("utf-8")
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    token = str(info.get("token") or "").strip()
    if token:
        headers["X-VaultLink-Token"] = token
    req = urllib.request.Request(
        endpoint,
        data=payload,
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=8.0) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            try:
                data = json.loads(raw)
                # On SteamOS/browser mode, if the browser tab was closed (0 SSE clients), reopen UI so user sees it
                if (
                    str(info.get("mode") or "") == "browser"
                    and int(data.get("sse_subscribers", 1)) == 0
                    and has_gui_display()
                ):
                    launch_url = f"http://{host}:{int(port)}/?token={urllib.parse.quote(token)}" if token else f"http://{host}:{int(port)}"
                    open_external_url(launch_url)
                if data.get("mode") == "collection":
                    coll = data.get("collection") or {}
                    cname = coll.get("name") or coll.get("slug") or uri
                    return True, 0, f"Opened Nexus Collection in running VaultLink app: {cname}"
                dl = data.get("download") or {}
                mod_name = dl.get("mod_name") or dl.get("file_name") or uri
                return True, 0, f"Forwarded NXM download to running VaultLink app: {mod_name}"
            except json.JSONDecodeError:
                return True, 0, f"Forwarded NXM URI to running VaultLink app ({resp.status})."
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read().decode("utf-8", errors="replace")
            err = json.loads(body).get("error") or body
        except Exception:
            err = body or str(exc)
        return True, 1, f"Running VaultLink app rejected NXM URI (HTTP {exc.code}): {err}"
    except (urllib.error.URLError, TimeoutError, OSError):
        return False, 0, ""


def print_health_report(game_id: str | None = None) -> int:
    """Run health checks and print a readable terminal summary."""
    cfg_mgr = ConfigManager()
    cfg = cfg_mgr.get()
    if game_id:
        cfg = cfg.for_game(game_id)
    spec = get_game(cfg.active_game)
    store = StateStore(game_id=spec.id)
    report = run_health_checks(cfg, store)

    use_color = sys.stdout.isatty() and not os.environ.get("NO_COLOR")
    status_badges: dict[str, str] = {
        "ok": "\033[32m[ OK ]\033[0m" if use_color else "[ OK ]",
        "warn": "\033[33m[WARN]\033[0m" if use_color else "[WARN]",
        "error": "\033[31m[ERR ]\033[0m" if use_color else "[ERR ]",
        "info": "\033[36m[INFO]\033[0m" if use_color else "[INFO]",
    }

    print(f"{APP_DISPLAY_NAME} v{APP_VERSION} — {spec.display_name} Health Check")
    print("=" * 64)
    for chk in report.get("checks", []):
        badge = status_badges.get(chk.get("status", "info"), "[INFO]")
        title = chk.get("title", chk.get("id", ""))
        msg = chk.get("message", "")
        details = chk.get("details", "")
        fixable = " (auto-fixable)" if chk.get("fixable") else ""
        print(f"{badge} {title}: {msg}{fixable}")
        if details:
            print(f"       {details}")

    print("-" * 64)
    game_info: dict[str, Any] = report.get("game_info") or {}
    print(
        f"Summary: {report.get('ok_count', 0)} ok, "
        f"{report.get('warn_count', 0)} warning(s), "
        f"{report.get('error_count', 0)} error(s) "
        f"| Ready: {'YES' if report.get('ready') else 'NO'}"
    )
    if game_info.get("version") and game_info.get("version") != "unknown":
        se_label = spec.se_name or "SE"
        se_str = "Installed" if game_info.get("f4se_installed") else "Not detected"
        print(f"Game:    {game_info.get('edition')} (v{game_info.get('version')}) | {se_label}: {se_str}")

    backends = detect_desktop_backends()
    print(
        f"Desktop: {', '.join(backends) if backends else 'browser auto-fallback (no native WebView required)'}"
    )
    return 0


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="f04mm.py",
        description=f"{APP_DISPLAY_NAME} v{APP_VERSION} — Standalone Linux Desktop Mod Manager",
    )
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="Interface to bind the internal local backend (default: 127.0.0.1).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="Port for the internal local backend (default: configured port, 8476).",
    )
    parser.add_argument(
        "--backend",
        choices=("auto", "gtk3", "gtk4", "pywebview", "pyqt6", "pyside6"),
        default="auto",
        help="Native desktop window backend (default: auto).",
    )
    parser.add_argument(
        "--browser",
        action="store_true",
        help="Open in your default web browser instead of the standalone desktop window.",
    )
    parser.add_argument(
        "--headless",
        "--no-browser",
        dest="headless",
        action="store_true",
        help="Run the local backend only without opening any GUI window.",
    )
    parser.add_argument(
        "--devtools",
        action="store_true",
        help="Enable WebView developer tools inside the standalone window.",
    )
    parser.add_argument(
        "--software-render",
        action="store_true",
        help="Disable WebKit GPU compositing (helpful if a blank window appears on some NVIDIA drivers).",
    )
    parser.add_argument(
        "--nxm",
        metavar="URI",
        default=None,
        help="Handle a Nexus Mods nxm:// download link (forwards to running instance if active).",
    )
    parser.add_argument(
        "--register-nxm",
        action="store_true",
        help="Register VaultLink as the Linux desktop handler for nxm:// links and exit.",
    )
    parser.add_argument(
        "--game",
        choices=GAME_ORDER,
        default=None,
        help="Select active Bethesda game on startup (e.g. fallout4, skyrimse, newvegas, fallout3, skyrim, starfield).",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Run Bethesda modding health checks and print a terminal summary.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    script_path = Path(__file__).resolve()

    if args.register_nxm:
        res = register_nxm_handler(script_path)
        print(f"Desktop entry: {res.get('desktop_file')}")
        print(f"Installed:     {res.get('installed')}")
        print(f"Default NXM:   {res.get('is_default')} (current: {res.get('current_default') or 'none'})")
        return 0

    if args.check:
        return print_health_report(game_id=args.game)

    if args.nxm:
        reachable, code, msg = forward_nxm_to_running_server(args.nxm)
        if reachable:
            print(msg, file=sys.stdout if code == 0 else sys.stderr)
            return code

    # Zero-friction browser fallback when no native WebView backend is installed
    # (e.g. SteamOS / Steam Machine / Steam Deck / Bazzite / immutable Linux).
    browser_fallback = (
        not args.headless
        and not args.browser
        and args.backend == "auto"
        and has_gui_display()
        and not detect_desktop_backends()
    )
    use_browser_mode = bool(args.browser or browser_fallback)

    # Single-instance reuse in browser mode so re-clicking the desktop icon
    # reopens the existing UI instead of spawning a duplicate backend server.
    if use_browser_mode and not args.headless and args.port is None and has_gui_display():
        existing = probe_running_server()
        if existing is not None:
            if args.game:
                try:
                    sel_headers = {"Content-Type": "application/json", "Accept": "application/json"}
                    existing_token = str(existing.get("token") or "").strip()
                    if existing_token:
                        sel_headers["X-VaultLink-Token"] = existing_token
                    sel_req = urllib.request.Request(
                        f"{existing['url']}/api/games/select",
                        data=json.dumps({"game_id": args.game}).encode("utf-8"),
                        headers=sel_headers,
                        method="POST",
                    )
                    with urllib.request.urlopen(sel_req, timeout=2.0):
                        pass
                except Exception:
                    pass
            open_external_url(existing["launch_url"])
            print(f"Opened already-running {APP_DISPLAY_NAME} at {existing['url']}.")
            return 0

    app = VaultLinkApp(launcher_script=script_path)
    if args.game:
        app.switch_game(args.game)
    desired_port = args.port if args.port is not None else int(app.config_mgr.get().port or 8476)
    launch_mode = "headless" if args.headless else ("browser" if use_browser_mode else "desktop")
    server, actual_port = create_server(host=args.host, port=desired_port, app=app, mode=launch_mode)
    url = f"http://{args.host}:{actual_port}"
    launch_url = f"{url}/?token={urllib.parse.quote(app.api_token)}" if app.api_token else url

    def _queue_startup_nxm() -> None:
        if not args.nxm:
            return
        nxm_uri = args.nxm

        def _worker() -> None:
            try:
                res = app.handle_nxm_uri(nxm_uri)
                if res.get("mode") == "collection":
                    app.broker.publish("collection_nxm_received", {"uri": nxm_uri, **res})
                    coll = res.get("collection") or {}
                    print(f"Loaded NXM collection: {coll.get('name') or coll.get('slug') or nxm_uri}")
                else:
                    app.broker.publish("nxm_received", {"uri": nxm_uri, **res})
                    dl = res.get("download") or {}
                    print(f"Started NXM download: {dl.get('mod_name') or dl.get('file_name') or nxm_uri}")
            except Exception as exc:
                app.broker.publish("nxm_error", {"uri": nxm_uri, "error": str(exc)})
                print(f"Failed to start NXM download: {exc}", file=sys.stderr)

        threading.Thread(target=_worker, name="vaultlink-startup-nxm", daemon=True).start()

    # Mode 1: Headless, explicit --browser, or automatic browser fallback
    if args.headless or use_browser_mode:
        print(f"{APP_DISPLAY_NAME} v{APP_VERSION}")
        if browser_fallback:
            print("No native WebView runtime detected; opening VaultLink in your default web browser.")
        print(f"Listening on {url}")
        if args.headless:
            print(f"Authenticated UI URL: {launch_url}")
        print("Press Ctrl+C to stop.")

        def _shutdown_handler(signum: int, _frame: Any) -> None:
            sig_name = signal.Signals(signum).name
            print(f"\nReceived {sig_name}; shutting down VaultLink...")
            server.shutdown_event.set()
            threading.Thread(target=server.shutdown, daemon=True).start()

        signal.signal(signal.SIGINT, _shutdown_handler)
        signal.signal(signal.SIGTERM, _shutdown_handler)

        if use_browser_mode:
            if has_gui_display():
                open_external_url(launch_url)
            else:
                print(f"No GUI display detected; open {launch_url} manually.")

        _queue_startup_nxm()

        try:
            server.serve_forever(poll_interval=0.25)
        finally:
            server.server_close()
        return 0

    # Mode 2 (Default): Standalone native desktop window (independent of any browser)
    server_thread = threading.Thread(
        target=server.serve_forever,
        kwargs={"poll_interval": 0.25},
        name="vaultlink-backend",
        daemon=True,
    )
    server_thread.start()
    _queue_startup_nxm()

    def _stop_server() -> None:
        server.shutdown_event.set()
        try:
            server.shutdown()
        except Exception:
            pass

    try:
        backend_used = run_desktop_window(
            launch_url,
            title=APP_DISPLAY_NAME,
            preferred_backend=args.backend,
            devtools=args.devtools,
            software_render=args.software_render,
            on_close=_stop_server,
        )
        print(f"Closed {APP_DISPLAY_NAME} ({backend_used}).")
        return 0
    except DesktopBackendUnavailableError as exc:
        print(str(exc), file=sys.stderr)
        _stop_server()
        return 2
    finally:
        _stop_server()
        server_thread.join(timeout=3.0)
        server.server_close()


if __name__ == "__main__":
    raise SystemExit(main())
