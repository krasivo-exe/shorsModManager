"""Unit and HTTP integration tests for F4SE detection, installation, and Steam Play shim."""

from __future__ import annotations

import json
import os
import struct
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

from f04mm.config import ConfigManager, StateStore
from f04mm.diagnostics import run_health_checks
from f04mm.f4se import (
    F4SEError,
    get_f4se_status,
    install_f4se_from_archive,
    launch_via_f4se,
    parse_silverlock_html,
    set_steam_launcher_shim,
    uninstall_f4se,
)
from f04mm.server import VaultLinkApp, create_server


def _make_pe_version_blob(major: int, minor: int, build: int, rev: int = 0) -> bytes:
    """Create a minimal binary payload containing a valid VS_FIXEDFILEINFO block."""
    ms = ((major & 0xFFFF) << 16) | (minor & 0xFFFF)
    ls = ((build & 0xFFFF) << 16) | (rev & 0xFFFF)
    return b"MZ" + b"\x00" * 32 + struct.pack("<IIII", 0xFEEF04BD, 0x00010000, ms, ls) + b"\x00" * 40


def _make_f4se_zip(dest: Path, wrapper: str = "f4se_0_07_02", dll_name: str = "f4se_1_10_984.dll") -> Path:
    with zipfile.ZipFile(dest, "w") as zf:
        zf.writestr(f"{wrapper}/f4se_loader.exe", b"F4SE_LOADER_BINARY")
        zf.writestr(f"{wrapper}/{dll_name}", b"F4SE_RUNTIME_DLL")
        zf.writestr(f"{wrapper}/f4se_readme.txt", "F4SE readme")
        zf.writestr(f"{wrapper}/Data/Scripts/F4SE.pex", b"PEX_BYTECODE")
        zf.writestr(f"{wrapper}/Data/Scripts/Source/User/F4SE.psc", "Scriptname F4SE")
        zf.writestr(f"{wrapper}/src/f4se/main.cpp", "// source should not be copied to game root")
    return dest


class TestF4SEModule(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="vaultlink_f4se_test_")
        self.root = Path(self._tmp.name)
        self._old_env = {
            k: os.environ.get(k) for k in ("F04MM_CONFIG_DIR", "F04MM_DATA_DIR", "F04MM_CACHE_DIR")
        }
        os.environ["F04MM_CONFIG_DIR"] = str(self.root / "cfg")
        os.environ["F04MM_DATA_DIR"] = str(self.root / "data")
        os.environ["F04MM_CACHE_DIR"] = str(self.root / "cache")

        self.game_dir = self.root / "Fallout 4"
        (self.game_dir / "Data" / "scripts").mkdir(parents=True)
        (self.game_dir / "Fallout4.exe").write_bytes(_make_pe_version_blob(1, 10, 984, 0))
        (self.game_dir / "Fallout4Launcher.exe").write_bytes(b"ORIGINAL_STEAM_LAUNCHER")

        self.prefix_dir = self.root / "compatdata" / "377160" / "pfx"
        (self.prefix_dir / "drive_c" / "users" / "steamuser" / "Documents" / "My Games" / "Fallout4").mkdir(
            parents=True
        )
        (self.prefix_dir / "drive_c" / "users" / "steamuser" / "AppData" / "Local" / "Fallout4").mkdir(
            parents=True
        )

        self.cfg_mgr = ConfigManager()
        self.cfg = self.cfg_mgr.update(
            install_path=str(self.game_dir),
            proton_prefix=str(self.prefix_dir),
        )
        self.store = StateStore()

    def tearDown(self) -> None:
        for k, v in self._old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self._tmp.cleanup()

    def test_parse_silverlock_html(self) -> None:
        html = """
        <p>Current next-gen build 0.7.2 (runtime 1.10.984):
          <a href="beta/f4se_0_07_02.7z">7z archive</a></p>
        <p>Fallout 4 runtime 1.10.163 - build 0.6.23:
          <a href="beta/f4se_0_06_23.7z">7z archive</a></p>
        """
        releases = parse_silverlock_html(html)
        self.assertEqual(len(releases), 2)
        self.assertEqual(releases[0]["f4se_version"], "0.7.2")
        self.assertEqual(releases[0]["runtime_version"], "1.10.984")
        self.assertEqual(releases[0]["url"], "https://f4se.silverlock.org/beta/f4se_0_07_02.7z")
        self.assertEqual(releases[1]["f4se_version"], "0.6.23")
        self.assertEqual(releases[1]["runtime_version"], "1.10.163")

    def test_install_shim_diagnostics_and_uninstall(self) -> None:
        archive = _make_f4se_zip(self.root / "f4se_0_07_02.zip")

        res = install_f4se_from_archive(archive, self.cfg, allow_mismatch=False, enable_steam_shim=True)
        self.assertTrue(res["installed"])
        self.assertEqual(res["f4se_version"], "0.7.2")
        self.assertEqual(res["warnings"], [])

        # Files placed cleanly in game root & case-matched Data/scripts (NOT duplicate Data/Scripts!)
        self.assertTrue((self.game_dir / "f4se_loader.exe").is_file())
        self.assertTrue((self.game_dir / "f4se_1_10_984.dll").is_file())
        self.assertTrue((self.game_dir / "Data" / "scripts" / "F4SE.pex").is_file())
        self.assertFalse((self.game_dir / "Data" / "Scripts").exists())
        self.assertTrue((self.game_dir / "Data" / "F4SE" / "Plugins").is_dir())
        self.assertFalse((self.game_dir / "src").exists())

        # Steam shim backed up original launcher and copied f4se_loader.exe
        bak = self.game_dir / "Fallout4Launcher.exe.vaultlink.bak"
        self.assertTrue(bak.is_file())
        self.assertEqual(bak.read_bytes(), b"ORIGINAL_STEAM_LAUNCHER")
        self.assertEqual((self.game_dir / "Fallout4Launcher.exe").read_bytes(), b"F4SE_LOADER_BINARY")

        status = get_f4se_status(self.cfg)
        self.assertTrue(status["installed"])
        self.assertTrue(status["runtime_match"])
        self.assertFalse(status["runtime_mismatch"])
        self.assertTrue(status["scripts_installed"])
        self.assertTrue(status["plugins_dir_exists"])
        self.assertTrue(status["steam_shim_active"])

        # Diagnostics health check should report F4SE as ok
        health = run_health_checks(self.cfg, self.store)
        f4se_chk = next(c for c in health["checks"] if c["id"] == "f4se")
        self.assertEqual(f4se_chk["status"], "ok")
        self.assertIn("0.7.2", f4se_chk["message"])

        # Toggle shim off restores original launcher
        off_res = set_steam_launcher_shim(self.cfg, enabled=False)
        self.assertFalse(off_res["enabled"])
        self.assertFalse(bak.exists())
        self.assertEqual((self.game_dir / "Fallout4Launcher.exe").read_bytes(), b"ORIGINAL_STEAM_LAUNCHER")

        # Re-enable shim then uninstall F4SE -> restores launcher & removes F4SE files, keeps Fallout4.exe
        set_steam_launcher_shim(self.cfg, enabled=True)
        un_res = uninstall_f4se(self.cfg)
        self.assertTrue(un_res["uninstalled"])
        self.assertGreaterEqual(un_res["removed_count"], 3)
        self.assertFalse((self.game_dir / "f4se_loader.exe").exists())
        self.assertFalse((self.game_dir / "f4se_1_10_984.dll").exists())
        self.assertFalse((self.game_dir / "Data" / "scripts" / "F4SE.pex").exists())
        self.assertEqual((self.game_dir / "Fallout4Launcher.exe").read_bytes(), b"ORIGINAL_STEAM_LAUNCHER")
        self.assertTrue((self.game_dir / "Fallout4.exe").is_file())

    def test_runtime_mismatch_blocked_or_warned(self) -> None:
        old_archive = _make_f4se_zip(
            self.root / "f4se_0_06_23.zip",
            wrapper="f4se_0_06_23",
            dll_name="f4se_1_10_163.dll",
        )
        with self.assertRaises(F4SEError):
            install_f4se_from_archive(old_archive, self.cfg, allow_mismatch=False)

        res = install_f4se_from_archive(old_archive, self.cfg, allow_mismatch=True)
        self.assertTrue(res["installed"])
        self.assertTrue(res["warnings"])
        self.assertTrue(res["status"]["runtime_mismatch"])

        health = run_health_checks(self.cfg, self.store)
        f4se_chk = next(c for c in health["checks"] if c["id"] == "f4se")
        self.assertEqual(f4se_chk["status"], "warn")

    def test_http_f4se_endpoints_and_smart_upload_detection(self) -> None:
        app = VaultLinkApp(config_mgr=self.cfg_mgr, store=self.store)
        server, port = create_server(host="127.0.0.1", port=0, app=app, write_runtime_file=False)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{port}"

        def _req(method: str, path: str, body: bytes | dict | None = None, headers: dict | None = None):
            hdrs = dict(headers or {})
            data = None
            if isinstance(body, dict):
                data = json.dumps(body).encode("utf-8")
                hdrs.setdefault("Content-Type", "application/json")
            elif isinstance(body, bytes):
                data = body
            req = urllib.request.Request(f"{base}{path}", data=data, headers=hdrs, method=method)
            with urllib.request.urlopen(req, timeout=10.0) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))

        try:
            # 1. Status includes f4se block
            code, st = _req("GET", "/api/status")
            self.assertEqual(code, 200)
            self.assertIn("f4se", st)
            self.assertFalse(st["f4se"]["installed"])

            # 2. Uploading an F4SE archive via normal /api/install/upload detects F4SE!
            archive = _make_f4se_zip(self.root / "f4se_0_07_02.zip")
            raw_zip = archive.read_bytes()
            code, prep = _req(
                "POST",
                "/api/install/upload",
                body=raw_zip,
                headers={"X-Filename": "f4se_0_07_02.zip", "Content-Type": "application/octet-stream"},
            )
            self.assertEqual(code, 200)
            self.assertEqual(prep["status"], "f4se_detected")

            # 3. Installing via /api/f4se/install-archive installs into game root
            code, inst = _req(
                "POST",
                "/api/f4se/install-archive",
                body={"archive_path": prep["archive_path"], "enable_steam_shim": True},
            )
            self.assertEqual(code, 200)
            self.assertTrue(inst["installed"])
            self.assertTrue(inst["status"]["steam_shim_active"])

            # 4. Toggle Steam shim off via /api/f4se/steam-shim
            code, shim = _req("POST", "/api/f4se/steam-shim", body={"enabled": False})
            self.assertEqual(code, 200)
            self.assertFalse(shim["status"]["steam_shim_active"])

            # 5. Uninstall via DELETE /api/f4se
            code, un = _req("DELETE", "/api/f4se")
            self.assertEqual(code, 200)
            self.assertTrue(un["uninstalled"])
            self.assertFalse(un["status"]["installed"])
        finally:
            server.shutdown_event.set()
            server.shutdown()
            thread.join(timeout=3.0)
            server.server_close()


    def test_launch_via_f4se_enables_shim_and_invokes_steam(self) -> None:
        from unittest import mock

        with self.assertRaises(F4SEError):
            launch_via_f4se(self.cfg)

        archive = _make_f4se_zip(self.root / "f4se_0_07_02.zip")
        install_f4se_from_archive(archive, self.cfg, allow_mismatch=False, enable_steam_shim=False)
        self.assertFalse(get_f4se_status(self.cfg)["steam_shim_active"])

        with (
            mock.patch("f04mm.f4se._find_steam_launch_cmd", return_value=["steam", "steam://rungameid/377160"]),
            mock.patch("f04mm.f4se.subprocess.Popen") as mock_popen,
        ):
            res = launch_via_f4se(self.cfg, auto_enable_shim=True)
            self.assertTrue(res["launched"])
            self.assertEqual(res["method"], "steam")
            self.assertTrue(res["shim_auto_enabled"])
            self.assertTrue(res["status"]["steam_shim_active"])
            mock_popen.assert_called_once()
            self.assertEqual(mock_popen.call_args[0][0], ["steam", "steam://rungameid/377160"])


if __name__ == "__main__":
    unittest.main()
