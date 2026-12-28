"""Standalone native Linux desktop window host for VaultLink.

Embeds the local VaultLink UI inside a real OS window independent of any web
browser. Closing the window cleanly shuts down the local backend server.

Supported native backends (tried in order):
  1. GTK 3 + WebKit2GTK (4.1 or 4.0)  — native on Linux Mint, Ubuntu, Debian, Fedora, Arch
  2. GTK 4 + WebKitGTK (6.0)          — modern GNOME / Fedora / Arch systems
  3. pywebview                        — pip-installable cross-backend wrapper
  4. PyQt6 / PySide6 + QWebEngineView — Qt desktop environments
"""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import urllib.parse
import webbrowser
from pathlib import Path
from typing import Callable

from . import APP_DISPLAY_NAME

APP_ID = "vaultlink-f04mm"
DEFAULT_WIDTH = 1320
DEFAULT_HEIGHT = 840
MIN_WIDTH = 960
MIN_HEIGHT = 620

STEAM_DECK_WIDTH = 1200
STEAM_DECK_HEIGHT = 740
STEAM_DECK_MIN_WIDTH = 800
STEAM_DECK_MIN_HEIGHT = 560

_STEAM_DECK_DMI_MARKERS: tuple[str, ...] = ("jupiter", "galileo", "steam deck")


def _read_dmi_field(field_name: str) -> str:
    try:
        return Path(f"/sys/devices/virtual/dmi/id/{field_name}").read_text(encoding="utf-8", errors="ignore").strip()
    except OSError:
        return ""


def is_steam_deck() -> bool:
    """Return True only when running on a handheld Steam Deck (Jupiter / Galileo).

    Returns False on a Steam Machine or standard desktop PC running SteamOS.
    """
    override = os.environ.get("F04MM_STEAM_DECK", "").strip().lower()
    if override in ("1", "true", "yes", "on"):
        return True
    if override in ("0", "false", "no", "off"):
        return False

    for field in ("product_name", "board_name"):
        val = _read_dmi_field(field).lower()
        if any(marker in val for marker in _STEAM_DECK_DMI_MARKERS):
            return True
    return False


def is_steamos_or_immutable() -> bool:
    """Return True on SteamOS or immutable Linux distributions (Bazzite, Silverblue, Kinoite, etc.)."""
    if Path("/etc/steamos-release").is_file() or Path("/run/ostree-booted").exists():
        return True
    try:
        os_release = Path("/etc/os-release").read_text(encoding="utf-8", errors="ignore").lower()
    except OSError:
        return False
    for marker in ("steamos", "bazzite", "silverblue", "kinoite", "aurora", "bluefin"):
        if marker in os_release:
            return True
    return False


def default_window_geometry() -> tuple[int, int, int, int]:
    """Return (width, height, min_width, min_height) tailored to the current hardware."""
    if is_steam_deck():
        return (STEAM_DECK_WIDTH, STEAM_DECK_HEIGHT, STEAM_DECK_MIN_WIDTH, STEAM_DECK_MIN_HEIGHT)
    return (DEFAULT_WIDTH, DEFAULT_HEIGHT, MIN_WIDTH, MIN_HEIGHT)


class DesktopBackendUnavailableError(RuntimeError):
    """Raised when no native desktop WebView toolkit is installed."""


def has_gui_display() -> bool:
    return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def is_local_app_url(url: str, app_url: str) -> bool:
    """Return True if `url` belongs to our local VaultLink backend origin."""
    if not url:
        return True
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme in ("about", "blob", "data"):
        return True
    if parsed.scheme not in ("http", "https"):
        return False
    app_parsed = urllib.parse.urlparse(app_url)
    local_hosts = {"127.0.0.1", "localhost", "::1"}
    if app_parsed.hostname:
        local_hosts.add(app_parsed.hostname)
    return parsed.hostname in local_hosts and parsed.port == app_parsed.port


def open_external_url(url: str) -> bool:
    """Open an external HTTP(S) link (e.g. Nexus Mods) in the user's default system browser."""
    raw = (url or "").strip()
    if not raw or any(ch in raw for ch in ("\r", "\n", "\x00")) or raw.startswith("-"):
        return False
    parsed = urllib.parse.urlparse(raw)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return False
    xdg_open = shutil.which("xdg-open")
    if xdg_open:
        try:
            subprocess.Popen(
                [xdg_open, raw],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            return True
        except OSError:
            pass
    try:
        return bool(webbrowser.open(raw))
    except Exception:
        return False


def _icon_path() -> Path | None:
    candidate = Path(__file__).resolve().parent / "web" / "favicon.svg"
    return candidate if candidate.is_file() else None


def _has_nvidia_gpu() -> bool:
    """Detect NVIDIA proprietary Linux kernel driver (WebKit2GTK DMABUF blank-window guard)."""
    return Path("/proc/driver/nvidia/version").exists() or Path("/sys/module/nvidia").is_dir()


def _probe_gtk3_webkit() -> tuple[str, str] | None:
    try:
        import gi  # type: ignore[import-not-found]
        from gi.repository import GIRepository  # type: ignore[import-not-found]

        repo = GIRepository.Repository.get_default()
        gtk_vers = set(repo.enumerate_versions("Gtk") or [])
        wk_vers = set(repo.enumerate_versions("WebKit2") or [])
        if "3.0" in gtk_vers:
            for wk_ver in ("4.1", "4.0"):
                if wk_ver in wk_vers:
                    return ("gtk3", wk_ver)
        return None
    except Exception:
        pass
    try:
        import gi  # type: ignore[import-not-found]
    except Exception:
        return None
    for wk_ver in ("4.1", "4.0"):
        try:
            gi.require_version("Gtk", "3.0")
            gi.require_version("WebKit2", wk_ver)
            from gi.repository import Gtk, WebKit2  # type: ignore[import-not-found]

            _ = (Gtk, WebKit2)
            return ("gtk3", wk_ver)
        except Exception:
            continue
    return None


def _probe_gtk4_webkit() -> bool:
    try:
        from gi.repository import GIRepository  # type: ignore[import-not-found]

        repo = GIRepository.Repository.get_default()
        gtk_vers = set(repo.enumerate_versions("Gtk") or [])
        wk_vers = set(repo.enumerate_versions("WebKit") or [])
        return "4.0" in gtk_vers and "6.0" in wk_vers
    except Exception:
        pass
    try:
        import gi  # type: ignore[import-not-found]

        gi.require_version("Gtk", "4.0")
        gi.require_version("WebKit", "6.0")
        from gi.repository import Gtk, WebKit  # type: ignore[import-not-found]

        _ = (Gtk, WebKit)
        return True
    except Exception:
        return False


def _probe_pywebview() -> bool:
    try:
        import webview  # type: ignore[import-not-found]

        _ = webview
    except Exception:
        return False
    # On Linux, pywebview requires a GTK/WebKit2 or Qt WebEngine backend to actually open a window
    if _probe_gtk3_webkit() is not None or _probe_qt_webengine() is not None:
        return True
    try:
        __import__("qtpy")
        return True
    except Exception:
        return False


def _probe_qt_webengine() -> str | None:
    for pkg in ("PyQt6", "PySide6"):
        try:
            __import__(f"{pkg}.QtWidgets")
            __import__(f"{pkg}.QtWebEngineWidgets")
            return pkg.lower()
        except Exception:
            continue
    return None


def detect_desktop_backends() -> list[str]:
    """Return installed native desktop WebView backends in preference order."""
    available: list[str] = []
    if _probe_gtk3_webkit() is not None:
        available.append("gtk3")
    if _probe_gtk4_webkit():
        available.append("gtk4")
    if _probe_pywebview():
        available.append("pywebview")
    qt = _probe_qt_webengine()
    if qt is not None:
        available.append(qt)
    return available


def install_instructions_text() -> str:
    return (
        "No native Linux WebView runtime was found for standalone window mode.\n"
        "On SteamOS / Steam Machine / immutable Linux, VaultLink automatically opens in your web browser with zero extra packages.\n"
        "For a native standalone window on mutable Linux distros, install one of:\n"
        "  • Linux Mint / Ubuntu / Debian:\n"
        "      sudo apt install python3-gi gir1.2-webkit2-4.1\n"
        "      (on older Mint 21 / Ubuntu 22.04: sudo apt install python3-gi gir1.2-webkit2-4.0)\n"
        "  • Fedora:\n"
        "      sudo dnf install python3-gobject webkit2gtk4.1\n"
        "  • Arch / Manjaro:\n"
        "      sudo pacman -S python-gobject webkit2gtk-4.1\n"
        "  • Or via pip:\n"
        "      pip install pywebview\n\n"
        "Alternatively, run with --browser to open in your web browser right now."
    )


def _run_gtk3(
    url: str,
    *,
    title: str,
    width: int,
    height: int,
    min_width: int = MIN_WIDTH,
    min_height: int = MIN_HEIGHT,
    devtools: bool,
    on_close: Callable[[], None] | None,
) -> str:
    import gi  # type: ignore[import-not-found]

    wk_ver = "4.1"
    probe = _probe_gtk3_webkit()
    if probe is not None:
        wk_ver = probe[1]

    gi.require_version("Gtk", "3.0")
    gi.require_version("Gdk", "3.0")
    gi.require_version("WebKit2", wk_ver)
    from gi.repository import Gdk, GLib, Gtk, WebKit2  # type: ignore[import-not-found]

    GLib.set_prgname(APP_ID)
    GLib.set_application_name("VaultLink")

    gtk_settings = Gtk.Settings.get_default()
    if gtk_settings is not None:
        try:
            gtk_settings.set_property("gtk-application-prefer-dark-theme", True)
        except Exception:
            pass

    window = Gtk.Window(title=title)
    window.set_default_size(width, height)
    window.set_size_request(min_width, min_height)
    window.set_position(Gtk.WindowPosition.CENTER)
    try:
        window.set_wmclass(APP_ID, "VaultLink")
    except Exception:
        pass

    icon = _icon_path()
    if icon is not None:
        try:
            window.set_icon_from_file(str(icon))
        except Exception:
            pass

    settings = WebKit2.Settings()
    settings.set_enable_javascript(True)
    settings.set_enable_html5_local_storage(True)
    settings.set_enable_smooth_scrolling(True)
    settings.set_enable_developer_extras(bool(devtools))
    settings.set_javascript_can_open_windows_automatically(False)

    webview = WebKit2.WebView.new_with_settings(settings)

    # Dark background to avoid white flash while initial assets load
    bg = Gdk.RGBA()
    if bg.parse("#0d1117"):
        webview.set_background_color(bg)

    def _on_decide_policy(_wv, decision, decision_type):
        if decision_type in (
            WebKit2.PolicyDecisionType.NAVIGATION_ACTION,
            WebKit2.PolicyDecisionType.NEW_WINDOW_ACTION,
        ):
            try:
                action = decision.get_navigation_action()
                req = action.get_request()
                target_uri = req.get_uri() if req else ""
            except Exception:
                target_uri = ""
            if target_uri and not is_local_app_url(target_uri, url):
                decision.ignore()
                open_external_url(target_uri)
                return True
        return False

    def _on_create(_wv, navigation_action):
        try:
            req = navigation_action.get_request()
            target_uri = req.get_uri() if req else ""
        except Exception:
            target_uri = ""
        if target_uri:
            if is_local_app_url(target_uri, url):
                webview.load_uri(target_uri)
            else:
                open_external_url(target_uri)
        return None

    def _on_context_menu(_wv, _menu, _event, _hit_test):
        # Hide browser navigation chrome unless devtools are explicitly enabled
        return not devtools

    webview.connect("decide-policy", _on_decide_policy)
    webview.connect("create", _on_create)
    webview.connect("context-menu", _on_context_menu)

    window.add(webview)

    def _on_destroy(*_args):
        Gtk.main_quit()

    window.connect("destroy", _on_destroy)

    # Allow Ctrl+C / SIGTERM to exit Gtk.main() cleanly
    try:
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGINT, lambda *_: (window.destroy(), False)[1])
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGTERM, lambda *_: (window.destroy(), False)[1])
    except Exception:
        pass

    webview.load_uri(url)
    window.show_all()

    try:
        Gtk.main()
    finally:
        if on_close is not None:
            on_close()
    return f"gtk3+webkit2-{wk_ver}"


def _run_gtk4(
    url: str,
    *,
    title: str,
    width: int,
    height: int,
    min_width: int = MIN_WIDTH,
    min_height: int = MIN_HEIGHT,
    devtools: bool,
    on_close: Callable[[], None] | None,
) -> str:
    import gi  # type: ignore[import-not-found]

    gi.require_version("Gtk", "4.0")
    gi.require_version("Gdk", "4.0")
    gi.require_version("WebKit", "6.0")
    from gi.repository import Gdk, GLib, Gtk, WebKit  # type: ignore[import-not-found]

    GLib.set_prgname(APP_ID)
    GLib.set_application_name("VaultLink")

    app = Gtk.Application(application_id="org.vaultlink.f04mm")

    def _on_activate(gtk_app):
        gtk_settings = Gtk.Settings.get_default()
        if gtk_settings is not None:
            try:
                gtk_settings.set_property("gtk-application-prefer-dark-theme", True)
            except Exception:
                pass
        window = Gtk.ApplicationWindow(application=gtk_app, title=title)
        window.set_default_size(width, height)
        window.set_size_request(min_width, min_height)

        settings = WebKit.Settings()
        settings.set_enable_javascript(True)
        settings.set_enable_developer_extras(bool(devtools))

        webview = WebKit.WebView(settings=settings)
        bg = Gdk.RGBA()
        if bg.parse("#0d1117"):
            webview.set_background_color(bg)

        def _on_decide_policy(_wv, decision, decision_type):
            if decision_type in (
                WebKit.PolicyDecisionType.NAVIGATION_ACTION,
                WebKit.PolicyDecisionType.NEW_WINDOW_ACTION,
            ):
                try:
                    req = decision.get_navigation_action().get_request()
                    target_uri = req.get_uri() if req else ""
                except Exception:
                    target_uri = ""
                if target_uri and not is_local_app_url(target_uri, url):
                    decision.ignore()
                    open_external_url(target_uri)
                    return True
            return False

        def _on_create(_wv, navigation_action):
            try:
                req = navigation_action.get_request()
                target_uri = req.get_uri() if req else ""
            except Exception:
                target_uri = ""
            if target_uri:
                if is_local_app_url(target_uri, url):
                    webview.load_uri(target_uri)
                else:
                    open_external_url(target_uri)
            return None

        webview.connect("decide-policy", _on_decide_policy)
        webview.connect("create", _on_create)
        window.set_child(webview)
        webview.load_uri(url)
        window.present()

    app.connect("activate", _on_activate)
    try:
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGINT, lambda *_: (app.quit(), False)[1])
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGTERM, lambda *_: (app.quit(), False)[1])
    except Exception:
        pass

    try:
        app.run([])
    finally:
        if on_close is not None:
            on_close()
    return "gtk4+webkit-6.0"


def _run_pywebview(
    url: str,
    *,
    title: str,
    width: int,
    height: int,
    min_width: int = MIN_WIDTH,
    min_height: int = MIN_HEIGHT,
    devtools: bool,
    on_close: Callable[[], None] | None,
) -> str:
    import webview  # type: ignore[import-not-found]

    webview.create_window(
        title,
        url=url,
        width=width,
        height=height,
        min_size=(min_width, min_height),
        background_color="#0d1117",
    )
    try:
        webview.start(debug=bool(devtools))
    finally:
        if on_close is not None:
            on_close()
    return "pywebview"


def _run_qt(
    pkg_name: str,
    url: str,
    *,
    title: str,
    width: int,
    height: int,
    min_width: int = MIN_WIDTH,
    min_height: int = MIN_HEIGHT,
    on_close: Callable[[], None] | None,
) -> str:
    if pkg_name == "pyqt6":
        from PyQt6.QtCore import QUrl  # type: ignore[import-not-found]
        from PyQt6.QtGui import QColor, QIcon  # type: ignore[import-not-found]
        from PyQt6.QtWebEngineCore import QWebEnginePage  # type: ignore[import-not-found]
        from PyQt6.QtWebEngineWidgets import QWebEngineView  # type: ignore[import-not-found]
        from PyQt6.QtWidgets import QApplication  # type: ignore[import-not-found]
    else:
        from PySide6.QtCore import QUrl  # type: ignore[import-not-found]
        from PySide6.QtGui import QColor, QIcon  # type: ignore[import-not-found]
        from PySide6.QtWebEngineCore import QWebEnginePage  # type: ignore[import-not-found]
        from PySide6.QtWebEngineWidgets import QWebEngineView  # type: ignore[import-not-found]
        from PySide6.QtWidgets import QApplication  # type: ignore[import-not-found]

    qt_app = QApplication(sys.argv[:1])
    qt_app.setApplicationName("VaultLink")
    qt_app.setDesktopFileName(APP_ID)

    class _VaultLinkPage(QWebEnginePage):
        def acceptNavigationRequest(self, qurl, nav_type, is_main_frame):  # noqa: N802
            target = qurl.toString()
            if is_main_frame and target and not is_local_app_url(target, url):
                open_external_url(target)
                return False
            return super().acceptNavigationRequest(qurl, nav_type, is_main_frame)

        def createWindow(self, _win_type):  # noqa: N802
            popup = _VaultLinkPage(self.profile(), self)

            def _open_and_discard(qurl):
                target = qurl.toString()
                if target:
                    if is_local_app_url(target, url):
                        view.setUrl(qurl)
                    else:
                        open_external_url(target)
                popup.deleteLater()

            popup.urlChanged.connect(_open_and_discard)
            return popup

    view = QWebEngineView()
    page = _VaultLinkPage(view)
    page.setBackgroundColor(QColor("#0d1117"))
    view.setPage(page)
    view.setWindowTitle(title)
    view.resize(width, height)
    view.setMinimumSize(min_width, min_height)

    icon = _icon_path()
    if icon is not None:
        view.setWindowIcon(QIcon(str(icon)))

    view.setUrl(QUrl(url))
    view.show()

    try:
        qt_app.exec()
    finally:
        if on_close is not None:
            on_close()
    return f"{pkg_name}+webengine"


def run_desktop_window(
    url: str,
    *,
    title: str = APP_DISPLAY_NAME,
    width: int | None = None,
    height: int | None = None,
    preferred_backend: str = "auto",
    devtools: bool = False,
    software_render: bool = False,
    on_close: Callable[[], None] | None = None,
) -> str:
    """Launch VaultLink inside a standalone native desktop window.

    Blocks until the user closes the window, then invokes `on_close`.
    Raises DesktopBackendUnavailableError if no native WebView runtime is installed.
    """
    if not has_gui_display():
        raise DesktopBackendUnavailableError(
            "No graphical display detected (DISPLAY / WAYLAND_DISPLAY is unset)."
        )

    if software_render:
        os.environ.setdefault("WEBKIT_DISABLE_DMABUF_RENDERER", "1")
        os.environ.setdefault("WEBKIT_DISABLE_COMPOSITING_MODE", "1")
        os.environ.setdefault("QTWEBENGINE_CHROMIUM_FLAGS", "--disable-gpu")
    elif _has_nvidia_gpu():
        # Mitigate WebKit2GTK 4.1 / WebKitGTK 6.0 blank-window/GBM crash on NVIDIA (e.g. Linux Mint 22)
        os.environ.setdefault("WEBKIT_DISABLE_DMABUF_RENDERER", "1")

    available = detect_desktop_backends()
    if not available:
        raise DesktopBackendUnavailableError(install_instructions_text())

    if preferred_backend and preferred_backend != "auto":
        if preferred_backend not in available:
            raise DesktopBackendUnavailableError(
                f"Requested backend '{preferred_backend}' is not installed. "
                f"Available backends: {', '.join(available)}"
            )
        chosen = preferred_backend
    else:
        chosen = available[0]

    def_w, def_h, min_w, min_h = default_window_geometry()
    win_w = def_w if width is None else int(width)
    win_h = def_h if height is None else int(height)

    if chosen == "gtk3":
        return _run_gtk3(
            url,
            title=title,
            width=win_w,
            height=win_h,
            min_width=min_w,
            min_height=min_h,
            devtools=devtools,
            on_close=on_close,
        )
    if chosen == "gtk4":
        return _run_gtk4(
            url,
            title=title,
            width=win_w,
            height=win_h,
            min_width=min_w,
            min_height=min_h,
            devtools=devtools,
            on_close=on_close,
        )
    if chosen == "pywebview":
        return _run_pywebview(
            url,
            title=title,
            width=win_w,
            height=win_h,
            min_width=min_w,
            min_height=min_h,
            devtools=devtools,
            on_close=on_close,
        )
    if chosen in ("pyqt6", "pyside6"):
        return _run_qt(
            chosen,
            url,
            title=title,
            width=win_w,
            height=win_h,
            min_width=min_w,
            min_height=min_h,
            on_close=on_close,
        )

    raise DesktopBackendUnavailableError(install_instructions_text())
