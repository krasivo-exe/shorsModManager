"""Unit tests for the standalone native desktop window host (f04mm/desktop.py)."""

from __future__ import annotations

import os
import unittest
from unittest import mock

from f04mm import desktop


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
            mock.patch.dict(os.environ, {"DISPLAY": ":0"}, clear=False),
            mock.patch.object(desktop, "detect_desktop_backends", return_value=["gtk3", "pywebview"]),
            mock.patch.object(desktop, "_run_gtk3", return_value="gtk3+webkit2-4.1") as mock_gtk3,
        ):
            res = desktop.run_desktop_window("http://127.0.0.1:8476", devtools=True)
            self.assertEqual(res, "gtk3+webkit2-4.1")
            mock_gtk3.assert_called_once()


if __name__ == "__main__":
    unittest.main()
