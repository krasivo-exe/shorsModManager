"""Unit tests for f04mm.paths and f04mm.diagnostics."""

from __future__ import annotations

import os
import struct
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from f04mm.config import ConfigManager, StateStore
from f04mm.diagnostics import (
    apply_fix,
    find_case_collisions,
    fix_case_collisions,
    patch_ini_file,
    read_ini_values,
    run_health_checks,
)
from f04mm.paths import (
    detect_game_version,
    detect_prefix_user_dir,
    discover_proton_prefix,
    normalize_prefix_path,
    parse_libraryfolders_vdf,
)


def _make_pe_version_stub(major: int, minor: int, build: int, rev: int) -> bytes:
    """Build synthetic PE bytes containing a valid VS_FIXEDFILEINFO block."""
    ms = ((major & 0xFFFF) << 16) | (minor & 0xFFFF)
    ls = ((build & 0xFFFF) << 16) | (rev & 0xFFFF)
    fixed_info = struct.pack(
        "<IIIIIIIIIIIII",
        0xFEEF04BD,  # dwSignature
        0x00010000,  # dwStrucVersion
        ms,          # dwFileVersionMS
        ls,          # dwFileVersionLS
        ms,          # dwProductVersionMS
        ls,          # dwProductVersionLS
        0x3F,        # dwFileFlagsMask
        0,           # dwFileFlags
        0x40004,     # dwFileOS
        1,           # dwFileType
        0,           # dwFileSubtype
        0,           # dwFileDateMS
        0,           # dwFileDateLS
    )
    return b"MZ" + (b"\x00" * 64) + fixed_info + (b"\x00" * 16)


class TestPathsAndDiagnostics(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="f04mm_test_diag_")
        self.root = Path(self._tmp.name)
        self._env_patch = mock.patch.dict(
            os.environ,
            {
                "F04MM_CONFIG_DIR": str(self.root / "cfg"),
                "F04MM_DATA_DIR": str(self.root / "data"),
                "F04MM_CACHE_DIR": str(self.root / "cache"),
                "XDG_DATA_HOME": str(self.root / "xdg_data"),
            },
            clear=False,
        )
        self._env_patch.start()

    def tearDown(self) -> None:
        self._env_patch.stop()
        self._tmp.cleanup()

    def test_parse_libraryfolders_vdf_modern_and_legacy(self) -> None:
        lib_a = self.root / "SteamLibA"
        lib_b = self.root / "SteamLibB"
        lib_a.mkdir()
        lib_b.mkdir()
        missing = self.root / "DoesNotExist"

        modern_vdf = self.root / "modern_libraryfolders.vdf"
        modern_vdf.write_text(
            f'''"libraryfolders"
{{
    "0"
    {{
        "path"      "{lib_a}"
    }}
    "1"
    {{
        "path"      "{missing}"
    }}
    "2"
    {{
        "path"      "{lib_b}"
    }}
}}
''',
            encoding="utf-8",
        )
        parsed_modern = parse_libraryfolders_vdf(modern_vdf)
        self.assertEqual(parsed_modern, [lib_a, lib_b])

        legacy_vdf = self.root / "legacy_libraryfolders.vdf"
        legacy_vdf.write_text(
            f'''"LibraryFolders"
{{
    "TimeNextStatsReport"   "1700000000"
    "1"     "{lib_b}"
    "2"     "{missing}"
    "3"     "{lib_a}"
}}
''',
            encoding="utf-8",
        )
        parsed_legacy = parse_libraryfolders_vdf(legacy_vdf)
        self.assertEqual(parsed_legacy, [lib_b, lib_a])

    def test_prefix_helpers_and_discovery(self) -> None:
        steam_lib = self.root / "Steam"
        fo4_dir = steam_lib / "steamapps" / "common" / "Fallout 4"
        compat = steam_lib / "steamapps" / "compatdata" / "377160"
        pfx = compat / "pfx"
        drive_c = pfx / "drive_c"
        steamuser = drive_c / "users" / "steamuser"
        fo4_dir.mkdir(parents=True)
        steamuser.mkdir(parents=True)

        self.assertEqual(normalize_prefix_path(pfx), pfx)
        self.assertEqual(normalize_prefix_path(compat), pfx)
        self.assertEqual(normalize_prefix_path(drive_c), pfx)

        self.assertEqual(detect_prefix_user_dir(compat), steamuser)

        # Fallback user dir when steamuser does not exist
        alt_pfx = self.root / "wine_pfx"
        (alt_pfx / "drive_c" / "users" / "Public").mkdir(parents=True)
        alt_user = alt_pfx / "drive_c" / "users" / "vaultdweller"
        alt_user.mkdir(parents=True)
        with mock.patch.dict(os.environ, {"USER": "someone_else"}):
            self.assertEqual(detect_prefix_user_dir(alt_pfx), alt_user)

        discovered = discover_proton_prefix(game_dir=fo4_dir, libraries=[])
        self.assertEqual(discovered, pfx)

    def test_detect_game_version(self) -> None:
        pre_ng = self.root / "Fallout4_pre.exe"
        pre_ng.write_bytes(_make_pe_version_stub(1, 10, 163, 0))
        info_pre = detect_game_version(pre_ng)
        self.assertEqual(info_pre["version"], "1.10.163.0")
        self.assertEqual(info_pre["edition"], "Pre-Next-Gen (1.10.163)")

        next_gen = self.root / "Fallout4_ng.exe"
        next_gen.write_bytes(_make_pe_version_stub(1, 10, 984, 0))
        info_ng = detect_game_version(next_gen)
        self.assertEqual(info_ng["version"], "1.10.984.0")
        self.assertEqual(info_ng["edition"], "Next-Gen Update (1.10.980+)")

        non_pe = self.root / "not_pe.exe"
        non_pe.write_bytes(b"plain text")
        self.assertEqual(detect_game_version(non_pe), {"version": "unknown", "edition": "Unknown"})

    def test_patch_ini_file_preserves_formatting_and_backups(self) -> None:
        ini = self.root / "Fallout4Custom.ini"
        original = (
            "; Top comment\r\n"
            "\r\n"
            "[Display]\r\n"
            "iSize W=1920\r\n"
            "\r\n"
            "[archive]\r\n"
            "; Keep this comment\r\n"
            "BINVALIDATEOLDERFILES=0\r\n"
            "sExisting=keep\r\n"
        )
        ini.write_bytes(original.encode("utf-8"))

        res = patch_ini_file(
            ini,
            {
                "Archive": {
                    "bInvalidateOlderFiles": "1",
                    "sResourceDataDirsFinal": "",
                },
                "Launcher": {
                    "bEnableFileSelection": "1",
                },
            },
            create_backup=True,
        )
        self.assertTrue(res["changed"])
        self.assertIsNotNone(res["backup"])
        backup_path = Path(res["backup"])
        self.assertTrue(backup_path.is_file())
        self.assertEqual(backup_path.read_bytes(), original.encode("utf-8"))

        patched_raw = ini.read_bytes()
        self.assertIn(b"\r\n", patched_raw)
        self.assertNotIn(b"\r\r\n", patched_raw)
        patched_text = patched_raw.decode("utf-8")
        self.assertIn("; Top comment", patched_text)
        self.assertIn("; Keep this comment", patched_text)
        self.assertIn("iSize W=1920", patched_text)
        self.assertIn("sExisting=keep", patched_text)
        self.assertIn("BINVALIDATEOLDERFILES=1", patched_text)

        vals = read_ini_values(ini)
        self.assertEqual(vals["archive"]["binvalidateolderfiles"], "1")
        self.assertEqual(vals["archive"]["sresourcedatadirsfinal"], "")
        self.assertEqual(vals["launcher"]["benablefileselection"], "1")

        # Second identical patch is a no-op with no new backup
        res2 = patch_ini_file(
            ini,
            {
                "Archive": {
                    "bInvalidateOlderFiles": "1",
                    "sResourceDataDirsFinal": "",
                },
                "Launcher": {
                    "bEnableFileSelection": "1",
                },
            },
            create_backup=True,
        )
        self.assertFalse(res2["changed"])
        self.assertIsNone(res2["backup"])

    def test_find_and_fix_case_collisions(self) -> None:
        data_dir = self.root / "Data"
        upper_tex = data_dir / "Textures"
        lower_tex = data_dir / "textures"
        upper_tex.mkdir(parents=True)
        lower_tex.mkdir(parents=True)

        (lower_tex / "base.dds").write_bytes(b"base")
        (upper_tex / "extra.dds").write_bytes(b"extra")

        # Shared file where lower_tex has newer content; should NOT be clobbered
        lower_shared = lower_tex / "shared.dds"
        upper_shared = upper_tex / "shared.dds"
        upper_shared.write_bytes(b"older")
        lower_shared.write_bytes(b"newer")
        os.utime(upper_shared, (1000, 1000))
        os.utime(lower_shared, (2000, 2000))

        # Identical file should be deduplicated cleanly
        (lower_tex / "same.dds").write_bytes(b"same-bytes")
        (upper_tex / "same.dds").write_bytes(b"same-bytes")

        cols = find_case_collisions(data_dir)
        self.assertEqual(len(cols), 1)
        self.assertEqual(cols[0]["canonical"], "textures")
        self.assertEqual(cols[0]["duplicates"], ["Textures"])

        fix_res = fix_case_collisions(data_dir)
        self.assertEqual(fix_res["merged"], 1)
        self.assertTrue((lower_tex / "base.dds").is_file())
        self.assertTrue((lower_tex / "extra.dds").is_file())
        self.assertEqual((lower_tex / "shared.dds").read_bytes(), b"newer")
        self.assertEqual(fix_res["skipped_files"], 1)

        # Clean up skipped older file and re-verify complete merge
        upper_shared.unlink()
        fix_res2 = fix_case_collisions(data_dir)
        self.assertEqual(fix_res2["remaining"], [])
        self.assertFalse(upper_tex.exists())

    def test_run_health_checks_and_apply_fix_all(self) -> None:
        fo4_dir = self.root / "Steam" / "steamapps" / "common" / "Fallout 4"
        (fo4_dir / "Data").mkdir(parents=True)
        (fo4_dir / "Fallout4.exe").write_bytes(_make_pe_version_stub(1, 10, 163, 0))
        pfx = self.root / "Steam" / "steamapps" / "compatdata" / "377160" / "pfx"
        (pfx / "drive_c" / "users" / "steamuser").mkdir(parents=True)

        cfg_mgr = ConfigManager()
        store = StateStore()
        cfg = cfg_mgr.update(install_path=str(fo4_dir), proton_prefix=str(pfx))

        # Isolate xdg-mime / desktop-database calls from host desktop environment
        with mock.patch("f04mm.diagnostics._query_xdg_nxm_default", return_value=(False, "")), \
             mock.patch("f04mm.nexus.shutil.which", return_value=None):
            before = run_health_checks(cfg, store)
            self.assertFalse(before["ready"])
            by_id = {c["id"]: c for c in before["checks"]}
            self.assertEqual(by_id["install_dir"]["status"], "ok")
            self.assertEqual(by_id["custom_ini"]["status"], "error")
            self.assertEqual(by_id["prefs_ini"]["status"], "warn")
            self.assertEqual(by_id["plugins_txt"]["status"], "warn")
            self.assertEqual(before["game_info"]["version"], "1.10.163.0")

            fix_report = apply_fix(
                "all",
                cfg,
                cfg_mgr,
                store,
                launcher_script=self.root / "f04mm.py",
            )
            after = fix_report["health"]
            self.assertTrue(after["ready"])
            self.assertEqual(after["error_count"], 0)
            self.assertEqual(after["warn_count"], 0)

            custom_ini = Path(after["resolved_paths"]["custom_ini"])
            prefs_ini = Path(after["resolved_paths"]["prefs_ini"])
            plugins_txt = Path(after["resolved_paths"]["plugins_txt"])
            self.assertTrue(custom_ini.is_file())
            self.assertTrue(prefs_ini.is_file())
            self.assertTrue(plugins_txt.is_file())

            c_vals = read_ini_values(custom_ini)
            self.assertEqual(c_vals["archive"]["binvalidateolderfiles"], "1")
            self.assertEqual(c_vals["archive"]["sresourcedatadirsfinal"], "")
            p_vals = read_ini_values(prefs_ini)
            self.assertEqual(p_vals["launcher"]["benablefileselection"], "1")


    def test_detect_game_content_dlcs_and_next_gen_cc(self) -> None:
        from f04mm.paths import NEXT_GEN_CC_PLUGINS, OFFICIAL_DLC_ESMS, detect_game_content

        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "Data"
            data_dir.mkdir()
            # Empty Data/ -> no DLCs, no Next-Gen CC
            empty = detect_game_content(data_dir)
            self.assertFalse(empty["has_next_gen_cc"])
            self.assertEqual(empty["dlc_count"], 0)

            # Populate all 6 DLCs and all 9 Next-Gen CC plugins (mixed case)
            for dlc in OFFICIAL_DLC_ESMS:
                (data_dir / dlc.lower()).write_bytes(b"TES4")
            for cc in NEXT_GEN_CC_PLUGINS:
                (data_dir / cc).write_bytes(b"TES4")

            full = detect_game_content(data_dir)
            self.assertTrue(full["has_all_dlcs"])
            self.assertEqual(full["dlc_count"], 6)
            self.assertTrue(full["has_next_gen_cc"])
            self.assertEqual(full["next_gen_cc_count"], 9)

    def test_display_settings_read_save_and_api(self) -> None:
        import json
        import threading
        import urllib.request
        from f04mm.diagnostics import get_display_settings, save_display_settings
        from f04mm.server import create_server

        fo4_dir = self.root / "SteamDisp" / "steamapps" / "common" / "Fallout 4"
        (fo4_dir / "Data").mkdir(parents=True)
        (fo4_dir / "Fallout4.exe").write_bytes(_make_pe_version_stub(1, 10, 984, 0))
        pfx = self.root / "SteamDisp" / "steamapps" / "compatdata" / "377160" / "pfx"
        docs = pfx / "drive_c" / "users" / "steamuser" / "Documents" / "My Games" / "Fallout4"
        docs.mkdir(parents=True)
        prefs_ini = docs / "Fallout4Prefs.ini"
        prefs_ini.write_text(
            "; User comment\r\n"
            "[Display]\r\n"
            "bFull Screen=0\r\n"
            "bBorderless=1\r\n"
            "iSize W=1280\r\n"
            "iSize H=720\r\n"
            "[Launcher]\r\n"
            "bEnableFileSelection=1\r\n",
            encoding="utf-8",
        )

        cfg_mgr = ConfigManager()
        cfg = cfg_mgr.update(install_path=str(fo4_dir), proton_prefix=str(pfx))

        initial = get_display_settings(cfg)
        self.assertTrue(initial["configured"])
        self.assertEqual(initial["width"], 1280)
        self.assertEqual(initial["height"], 720)
        self.assertEqual(initial["mode"], "borderless")

        saved = save_display_settings(cfg, width=2560, height=1440, mode="fullscreen", vsync=False)
        self.assertTrue(saved["changed"])
        self.assertEqual(saved["width"], 2560)
        self.assertEqual(saved["height"], 1440)
        self.assertEqual(saved["mode"], "fullscreen")
        self.assertFalse(saved["vsync"])

        text = prefs_ini.read_text(encoding="utf-8")
        self.assertIn("; User comment", text)
        vals = read_ini_values(prefs_ini)
        self.assertEqual(vals["display"]["isize w"], "2560")
        self.assertEqual(vals["display"]["isize h"], "1440")
        self.assertEqual(vals["display"]["bfull screen"], "1")
        self.assertEqual(vals["display"]["bborderless"], "0")
        self.assertEqual(vals["display"]["ipresentinterval"], "0")
        self.assertEqual(vals["launcher"]["benablefileselection"], "1")

        # Verify GET & POST /api/display (with default session token auth)
        server, _port = create_server(host="127.0.0.1", port=0)
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            base = f"http://127.0.0.1:{server.server_address[1]}"
            auth_headers = {"X-VaultLink-Token": server.app.api_token}
            get_req = urllib.request.Request(f"{base}/api/display", headers=auth_headers)
            with urllib.request.urlopen(get_req, timeout=5) as resp:
                got = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(got["width"], 2560)
            self.assertEqual(got["mode"], "fullscreen")

            req = urllib.request.Request(
                f"{base}/api/display",
                data=json.dumps({"width": 3840, "height": 2160, "mode": "borderless", "vsync": True}).encode("utf-8"),
                headers={"Content-Type": "application/json", **auth_headers},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                post_res = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(post_res["width"], 3840)
            self.assertEqual(post_res["height"], 2160)
            self.assertEqual(post_res["mode"], "borderless")
            self.assertTrue(post_res["vsync"])
        finally:
            server.shutdown()
            server.server_close()
            t.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
