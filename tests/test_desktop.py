"""Unit tests for the standalone native desktop window host (f04mm/desktop.py)."""

from __future__ import annotations

import importlib.util
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from f04mm import desktop
from f04mm.server import create_server


def _load_cli_module():
    cli_path = Path(__file__).resolve().parent.parent / "f04mm.py"
    spec = importlib.util.spec_from_file_location("vaultlink_cli_test", cli_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestDesktopHost(unittest.TestCase):
    def test_is_local_app_url(self) -> None:
        app_url = "http://127.0.0.1:8476"
        self.assertTrue(desktop.is_local_app_url("http://127.0.0.1:8476/", app_url))
        self.assertTrue(desktop.is_local_app_url("http://127.0.0.1:8476/api/status", app_url))
        self.assertTrue(desktop.is_local_app_url("http://localhost:8476/#mods", app_url))
        self.assertTrue(desktop.is_local_app_url("about:blank", app_url))
        self.assertTrue(desktop.is_local_app_url("blob:http://127.0.0.1:8476/123", app_url))

        # External Nexus links & other ports must NOT be treated as local app URLs
        self.assertFalse(
            desktop.is_local_app_url("https://www.nexusmods.com/users/myaccount?tab=api", app_url)
        )
        self.assertFalse(
            desktop.is_local_app_url("https://www.nexusmods.com/fallout4/mods/4598", app_url)
        )
        self.assertFalse(desktop.is_local_app_url("http://127.0.0.1:9999/", app_url))
        self.assertFalse(desktop.is_local_app_url("nxm://fallout4/mods/4598/files/1", app_url))

    def test_run_desktop_window_headless_raises_clear_error(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(desktop.DesktopBackendUnavailableError) as ctx:
                desktop.run_desktop_window("http://127.0.0.1:8476")
            self.assertIn("No graphical display", str(ctx.exception))

    def test_run_desktop_window_missing_backends_shows_install_hint(self) -> None:
        with (
            mock.patch.dict(os.environ, {"DISPLAY": ":0"}, clear=False),
            mock.patch.object(desktop, "detect_desktop_backends", return_value=[]),
        ):
            with self.assertRaises(desktop.DesktopBackendUnavailableError) as ctx:
                desktop.run_desktop_window("http://127.0.0.1:8476")
            msg = str(ctx.exception)
            self.assertIn("gir1.2-webkit2-4.1", msg)
            self.assertIn("pywebview", msg)

    def test_run_desktop_window_dispatches_preferred_backend(self) -> None:
        with (
            mock.patch.dict(os.environ, {"DISPLAY": ":0", "F04MM_STEAM_DECK": "0"}, clear=False),
            mock.patch.object(desktop, "detect_desktop_backends", return_value=["gtk3", "pywebview"]),
            mock.patch.object(desktop, "_run_gtk3", return_value="gtk3+webkit2-4.1") as mock_gtk3,
        ):
            res = desktop.run_desktop_window("http://127.0.0.1:8476", devtools=True)
            self.assertEqual(res, "gtk3+webkit2-4.1")
            mock_gtk3.assert_called_once()
            _, kwargs = mock_gtk3.call_args
            self.assertEqual(kwargs["width"], desktop.DEFAULT_WIDTH)
            self.assertEqual(kwargs["height"], desktop.DEFAULT_HEIGHT)
            self.assertEqual(kwargs["min_width"], desktop.MIN_WIDTH)
            self.assertEqual(kwargs["min_height"], desktop.MIN_HEIGHT)

    def test_window_geometry_caps_only_on_steam_deck_not_steam_machine(self) -> None:
        # Steam Deck LCD (Jupiter) and OLED (Galileo) -> capped for 1280x800
        for product in ("Jupiter", "Galileo", "Steam Deck"):
            with (
                mock.patch.dict(os.environ, {"F04MM_STEAM_DECK": ""}, clear=False),
                mock.patch.object(desktop, "_read_dmi_field", side_effect=lambda f, p=product: p if f == "product_name" else ""),
            ):
                self.assertTrue(desktop.is_steam_deck())
                self.assertEqual(
                    desktop.default_window_geometry(),
                    (
                        desktop.STEAM_DECK_WIDTH,
                        desktop.STEAM_DECK_HEIGHT,
                        desktop.STEAM_DECK_MIN_WIDTH,
                        desktop.STEAM_DECK_MIN_HEIGHT,
                    ),
                )

        # Steam Machine / standard desktop PC -> full spacious 1320x840 default
        for product in ("Fremont", "B650E-F GAMING WIFI", ""):
            with (
                mock.patch.dict(os.environ, {"F04MM_STEAM_DECK": ""}, clear=False),
                mock.patch.object(desktop, "_read_dmi_field", side_effect=lambda f, p=product: p if f == "product_name" else ""),
            ):
                self.assertFalse(desktop.is_steam_deck())
                self.assertEqual(
                    desktop.default_window_geometry(),
                    (desktop.DEFAULT_WIDTH, desktop.DEFAULT_HEIGHT, desktop.MIN_WIDTH, desktop.MIN_HEIGHT),
                )

    def test_cli_auto_browser_fallback_and_single_instance_reuse(self) -> None:
        cli = _load_cli_module()
        with tempfile.TemporaryDirectory(prefix="vaultlink-steamos-test-") as td:
            env = {
                "F04MM_CONFIG_DIR": str(Path(td) / "cfg"),
                "F04MM_DATA_DIR": str(Path(td) / "data"),
                "F04MM_CACHE_DIR": str(Path(td) / "cache"),
                "DISPLAY": ":0",
            }
            with mock.patch.dict(os.environ, env, clear=False):
                # 1. Start a live browser-mode server (simulating an earlier SteamOS launch)
                server, port = create_server(host="127.0.0.1", port=0, write_runtime_file=True, mode="browser")
                t = threading.Thread(target=server.serve_forever, daemon=True)
                t.start()
                try:
                    # 2. Re-launching with no native WebView runtime must reuse the running server
                    #    and immediately open its authenticated URL in the browser (exit 0).
                    with (
                        mock.patch.object(cli, "detect_desktop_backends", return_value=[]),
                        mock.patch.object(cli, "open_external_url", return_value=True) as mock_open,
                    ):
                        rc = cli.main([])
                        self.assertEqual(rc, 0)
                        mock_open.assert_called_once()
                        opened_url = mock_open.call_args[0][0]
                        self.assertIn(f"http://127.0.0.1:{port}/?token=", opened_url)
                        self.assertIn(server.app.api_token, opened_url)
                finally:
                    server.shutdown()
                    server.server_close()
                    t.join(timeout=2)

                # 3. With no server running and no native WebView runtime, auto-fallback launches
                #    browser mode instead of exiting with DesktopBackendUnavailableError.
                opened_urls: list[str] = []

                def _fake_create_server(*args, **kwargs):
                    srv, actual_port = create_server(*args, **kwargs)
                    orig_serve = srv.serve_forever

                    def _serve_briefly(*s_args, **s_kwargs):
                        threading.Timer(0.05, srv.shutdown).start()
                        return orig_serve(*s_args, **s_kwargs)

                    srv.serve_forever = _serve_briefly  # type: ignore[method-assign]
                    return srv, actual_port

                with (
                    mock.patch.object(cli, "detect_desktop_backends", return_value=[]),
                    mock.patch.object(cli, "create_server", side_effect=_fake_create_server),
                    mock.patch.object(cli, "open_external_url", side_effect=lambda u: opened_urls.append(u) or True),
                ):
                    rc = cli.main(["--port", "0"])
                    self.assertEqual(rc, 0)
                    self.assertEqual(len(opened_urls), 1)
                    self.assertIn("/?token=", opened_urls[0])


if __name__ == "__main__":
    unittest.main()
