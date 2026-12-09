"""Security and architectural regression tests for VaultLink."""

from __future__ import annotations

import http.client
import json
import os
import sqlite3
import stat
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from f04mm.archive import ArchiveError, _extract_zip
from f04mm.config import ConfigManager, StateStore
from f04mm.desktop import open_external_url
from f04mm.fomod import FomodError, _parse_xml_file
from f04mm.nexus import _validate_download_url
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
            def raw_req(method: str, path: str, headers: dict[str, str], body: bytes = b"") -> tuple[int, dict[str, str], bytes]:
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                try:
                    conn.request(method, path, body=body, headers=headers)
                    resp = conn.getresponse()
                    data = resp.read()
                    hdrs = {k.lower(): v for k, v in resp.getheaders()}
                    return resp.status, hdrs, data
                finally:
                    conn.close()

            # 1. DNS rebinding: non-loopback Host header rejected with 403
            st, _, _ = raw_req("GET", "/api/status", {"Host": "evil.attacker.example:8476"})
            self.assertEqual(st, 403)

            # 2. Cross-origin POST rejected with 403
            st, _, _ = raw_req(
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
            st, _, _ = raw_req(
                "POST",
                "/api/purge",
                {"Host": f"127.0.0.1:{port}", "Origin": "null"},
                b"{}",
            )
            self.assertEqual(st, 403)

            # 4. Wrong local port Origin rejected with 403
            st, _, _ = raw_req(
                "GET",
                "/api/status",
                {"Host": f"127.0.0.1:{port}", "Origin": f"http://127.0.0.1:{port + 1}"},
            )
            self.assertEqual(st, 403)

            # 5. Sec-Fetch-Site: cross-site rejected with 403
            st, _, _ = raw_req(
                "GET",
                "/api/status",
                {"Host": f"127.0.0.1:{port}", "Sec-Fetch-Site": "cross-site"},
            )
            self.assertEqual(st, 403)

            # 6. Legitimate same-origin API request succeeds and returns security headers
            st, hdrs, _ = raw_req(
                "GET",
                "/api/games",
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
            st, html_hdrs, _ = raw_req("GET", "/", {"Host": f"127.0.0.1:{port}"})
            self.assertEqual(st, 200)
            self.assertIn("script-src 'self'", html_hdrs.get("content-security-policy", ""))
        finally:
            server.shutdown()
            t.join(timeout=2.0)
            server.server_close()

    def test_per_session_api_token_auth_bootstrap_and_rejection(self) -> None:
        app = VaultLinkApp()
        self.assertTrue(len(app.api_token) >= 32)
        server, port = create_server(
            host="127.0.0.1",
            port=0,
            app=app,
            write_runtime_file=False,
            require_auth=True,
        )
        t = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        t.start()
        try:
            def raw_req(method: str, path: str, headers: dict[str, str], body: bytes = b"") -> tuple[int, dict[str, str], bytes]:
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                try:
                    conn.request(method, path, body=body, headers=headers)
                    resp = conn.getresponse()
                    data = resp.read()
                    hdrs = {k.lower(): v for k, v in resp.getheaders()}
                    return resp.status, hdrs, data
                finally:
                    conn.close()

            host_hdr = {"Host": f"127.0.0.1:{port}"}

            # Unauthenticated GET / and /api/status must return 401 and never leak the token
            st, _, body = raw_req("GET", "/", host_hdr)
            self.assertEqual(st, 401)
            self.assertNotIn(app.api_token.encode("utf-8"), body)

            st, _, _ = raw_req("GET", "/api/status", host_hdr)
            self.assertEqual(st, 401)

            st, _, _ = raw_req(
                "POST",
                "/api/purge",
                {**host_hdr, "X-VaultLink-Token": "wrong-token"},
                b"{}",
            )
            self.assertEqual(st, 401)

            # Bootstrap URL /?token=<valid> issues HttpOnly SameSite=Strict cookie & redirects to /
            st, hdrs, _ = raw_req("GET", f"/?token={app.api_token}", host_hdr)
            self.assertEqual(st, 302)
            self.assertEqual(hdrs.get("location"), "/")
            set_cookie = hdrs.get("set-cookie", "")
            self.assertIn(f"vaultlink_session={app.api_token}", set_cookie)
            self.assertIn("HttpOnly", set_cookie)
            self.assertIn("SameSite=Strict", set_cookie)

            # Authenticated GET / with session cookie injects meta tag
            st, _, html_body = raw_req(
                "GET",
                "/",
                {**host_hdr, "Cookie": f"vaultlink_session={app.api_token}"},
            )
            self.assertEqual(st, 200)
            self.assertIn(f'content="{app.api_token}"'.encode("utf-8"), html_body)

            # Authenticated API call via X-VaultLink-Token header succeeds
            st, _, _ = raw_req(
                "GET",
                "/api/games",
                {**host_hdr, "X-VaultLink-Token": app.api_token},
            )
            self.assertEqual(st, 200)
        finally:
            server.shutdown()
            t.join(timeout=2.0)
            server.server_close()

    def test_os_keyring_api_key_storage_and_fallback(self) -> None:
        stored_secret: dict[str, str] = {}

        def fake_store(val: str) -> bool:
            stored_secret["key"] = val
            return True

        def fake_load() -> str | None:
            return stored_secret.get("key")

        def fake_clear() -> None:
            stored_secret.clear()

        with mock.patch.dict(os.environ, {"F04MM_USE_KEYRING": "1"}), \
             mock.patch("f04mm.config._keyring_store_api_key", side_effect=fake_store), \
             mock.patch("f04mm.config._keyring_load_api_key", side_effect=fake_load), \
             mock.patch("f04mm.config._keyring_clear_api_key", side_effect=fake_clear):
            mgr = ConfigManager()
            cfg = mgr.update(nexus_api_key="my-super-secret-nexus-key")
            self.assertEqual(cfg.nexus_api_key, "my-super-secret-nexus-key")
            self.assertEqual(cfg.nexus_api_key_storage, "keyring")
            self.assertEqual(stored_secret.get("key"), "my-super-secret-nexus-key")

            # Disk JSON must NOT contain the plaintext API key!
            disk_json = json.loads(mgr.path.read_text(encoding="utf-8"))
            self.assertEqual(disk_json["nexus_api_key"], "")
            self.assertEqual(disk_json["nexus_api_key_storage"], "keyring")

            # Fresh ConfigManager transparently reloads from keyring
            mgr2 = ConfigManager()
            self.assertEqual(mgr2.get().nexus_api_key, "my-super-secret-nexus-key")

            # Clearing key removes it from keyring too
            mgr2.update(nexus_api_key="")
            self.assertNotIn("key", stored_secret)

    def test_zip_bomb_size_and_file_count_limits(self) -> None:
        zpath = self.root / "bomb.zip"
        with zipfile.ZipFile(zpath, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("big.bin", b"A" * 10240)
        dest = self.root / "out_size"
        dest.mkdir()
        with self.assertRaises(ArchiveError):
            _extract_zip(zpath, dest, max_bytes=1024)
        self.assertEqual(list(dest.iterdir()), [])

        zcount = self.root / "many.zip"
        with zipfile.ZipFile(zcount, "w") as zf:
            for i in range(10):
                zf.writestr(f"f{i}.txt", b"x")
        dest2 = self.root / "out_count"
        dest2.mkdir()
        with self.assertRaises(ArchiveError):
            _extract_zip(zcount, dest2, max_files=5)
        self.assertEqual(list(dest2.iterdir()), [])

    def test_https_only_cdn_download_and_ssrf_guard(self) -> None:
        for bad in (
            "http://cf-files.nexusmods.com/file.zip",
            "file:///etc/passwd",
            "https://127.0.0.1/secret.zip",
            "https://localhost/secret.zip",
            "https://169.254.169.254/latest/meta-data/",
            "https://10.0.0.5/internal.zip",
            "https://[::1]/local.zip",
        ):
            with self.assertRaises(ValueError, msg=f"Should reject {bad!r}"):
                _validate_download_url(bad)

        ok = _validate_download_url("https://cf-files.nexusmods.com/cdn/1151/My Mod.7z")
        self.assertEqual(ok, "https://cf-files.nexusmods.com/cdn/1151/My%20Mod.7z")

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
