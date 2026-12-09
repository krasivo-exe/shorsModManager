"""Security and architectural regression tests for VaultLink."""

from __future__ import annotations

import http.client
import os
import sqlite3
import stat
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from f04mm.config import ConfigManager, StateStore
from f04mm.desktop import open_external_url
from f04mm.fomod import FomodError, _parse_xml_file
from f04mm.server import VaultLinkApp, create_server


class TestSecurityAndArchitecture(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="vaultlink_sec_")
        self.root = Path(self._tmp.name)
        self._env_patch = mock.patch.dict(
            os.environ,
            {
                "F04MM_CONFIG_DIR": str(self.root / "cfg"),
                "F04MM_DATA_DIR": str(self.root / "data"),
                "F04MM_CACHE_DIR": str(self.root / "cache"),
                "XDG_DATA_HOME": str(self.root / "xdg_data"),
            },
        )
        self._env_patch.start()

    def tearDown(self) -> None:
        self._env_patch.stop()
        self._tmp.cleanup()

    def test_http_dns_rebinding_csrf_origin_and_security_headers(self) -> None:
        app = VaultLinkApp()
        server, port = create_server(host="127.0.0.1", port=0, app=app, write_runtime_file=False)
        t = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        t.start()
        try:
            def raw_req(method: str, path: str, headers: dict[str, str], body: bytes = b"") -> tuple[int, dict[str, str]]:
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                try:
                    conn.request(method, path, body=body, headers=headers)
                    resp = conn.getresponse()
                    resp.read()
                    hdrs = {k.lower(): v for k, v in resp.getheaders()}
                    return resp.status, hdrs
                finally:
                    conn.close()

            # 1. DNS rebinding: non-loopback Host header rejected with 403
            st, _ = raw_req("GET", "/api/status", {"Host": "evil.attacker.example:8476"})
            self.assertEqual(st, 403)

            # 2. Cross-origin POST rejected with 403
            st, _ = raw_req(
                "POST",
                "/api/purge",
                {
                    "Host": f"127.0.0.1:{port}",
                    "Origin": "https://evil.attacker.example",
                    "Content-Type": "application/json",
                },
                b"{}",
            )
            self.assertEqual(st, 403)

            # 3. Origin: null rejected with 403
            st, _ = raw_req(
                "POST",
                "/api/purge",
                {"Host": f"127.0.0.1:{port}", "Origin": "null"},
                b"{}",
            )
            self.assertEqual(st, 403)

            # 4. Wrong local port Origin rejected with 403
            st, _ = raw_req(
                "GET",
                "/api/status",
                {"Host": f"127.0.0.1:{port}", "Origin": f"http://127.0.0.1:{port + 1}"},
            )
            self.assertEqual(st, 403)

            # 5. Sec-Fetch-Site: cross-site rejected with 403
            st, _ = raw_req(
                "GET",
                "/api/status",
                {"Host": f"127.0.0.1:{port}", "Sec-Fetch-Site": "cross-site"},
            )
            self.assertEqual(st, 403)

            # 6. Legitimate same-origin API request succeeds and returns security headers
            st, hdrs = raw_req(
                "GET",
                "/api/profiles",
                {
                    "Host": f"127.0.0.1:{port}",
                    "Origin": f"http://127.0.0.1:{port}",
                    "Sec-Fetch-Site": "same-origin",
                },
            )
            self.assertEqual(st, 200)
            self.assertEqual(hdrs.get("x-content-type-options"), "nosniff")
            self.assertEqual(hdrs.get("x-frame-options"), "DENY")
            self.assertEqual(hdrs.get("referrer-policy"), "no-referrer")

            # 7. Root HTML includes Content-Security-Policy
            st, html_hdrs = raw_req("GET", "/", {"Host": f"127.0.0.1:{port}"})
            self.assertEqual(st, 200)
            self.assertIn("script-src 'self'", html_hdrs.get("content-security-policy", ""))
        finally:
            server.shutdown()
            t.join(timeout=2.0)
            server.server_close()

    def test_open_external_url_blocks_non_http_and_option_injection(self) -> None:
        with mock.patch("f04mm.desktop.shutil.which", return_value="/usr/bin/xdg-open"), \
             mock.patch("f04mm.desktop.subprocess.Popen") as popen_mock, \
             mock.patch("f04mm.desktop.webbrowser.open") as wb_mock:
            for bad in (
                "",
                "file:///etc/passwd",
                "javascript:alert(1)",
                "smb://evil/share",
                "--version",
                "https://nexusmods.com/foo\nbar",
                "http:///missing-host",
            ):
                self.assertFalse(open_external_url(bad), f"Should reject {bad!r}")
            popen_mock.assert_not_called()
            wb_mock.assert_not_called()

            self.assertTrue(open_external_url("https://www.nexusmods.com/newvegas/mods/51664"))
            popen_mock.assert_called_once()

    def test_fomod_xml_rejects_doctype_and_entity_expansion(self) -> None:
        xml_path = self.root / "ModuleConfig.xml"
        xml_path.write_text(
            '<?xml version="1.0"?>'
            '<!DOCTYPE lolz [<!ENTITY lol "lol">]>'
            '<config><moduleName>&lol;</moduleName></config>',
            encoding="utf-8",
        )
        with self.assertRaises(FomodError):
            _parse_xml_file(xml_path)

    def test_config_permissions_0600_and_sqlite_wal_mode(self) -> None:
        mgr = ConfigManager()
        mgr.update(nexus_api_key="secret-test-key")
        mode = stat.S_IMODE(mgr.path.stat().st_mode)
        self.assertEqual(mode, 0o600)

        store = StateStore(game_id="newvegas")
        conn = sqlite3.connect(str(store.db_path))
        try:
            journal_mode = str(conn.execute("PRAGMA journal_mode;").fetchone()[0]).lower()
        finally:
            conn.close()
        self.assertEqual(journal_mode, "wal")


if __name__ == "__main__":
    unittest.main()
