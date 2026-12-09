"""Comprehensive multi-game Bethesda tests (FO4, Skyrim SE, FNV, FO3, Skyrim LE, Starfield)."""

from __future__ import annotations

import json
import os
import struct
import tempfile
import threading
import unittest
import urllib.request
import zipfile
from pathlib import Path
from unittest import mock

from f04mm.config import AppConfig, ConfigManager, StateStore
from f04mm.diagnostics import apply_fix, run_health_checks
from f04mm.f4se import (
    F4SEError,
    get_f4se_status,
    install_f4se_from_archive,
    set_steam_launcher_shim,
)
from f04mm.games import (
    GAME_ORDER,
    GAMES,
    get_game,
    get_game_by_nexus_domain,
    list_games,
)
from f04mm.paths import (
    detect_game_in_dir,
    get_game_paths,
    is_valid_game_dir,
    resolve_game_paths,
)
from f04mm.plugins import inspect_plugin_header, scan_and_sync_plugins, write_plugins_files
from f04mm.server import VaultLinkApp, create_server


def _make_tes4_plugin(path: Path, *, flags: int = 0, masters: list[str] | None = None) -> None:
    payload = bytearray()
    for m in masters or []:
        raw = m.encode("utf-8") + b"\x00"
        payload += b"MAST" + struct.pack("<H", len(raw)) + raw
    header = b"TES4" + struct.pack("<IIIII", len(payload), flags, 0, 0, 0)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(header + bytes(payload))


def _make_pe_version_stub(path: Path, major: int, minor: int, build: int, rev: int = 0) -> None:
    ms = ((major & 0xFFFF) << 16) | (minor & 0xFFFF)
    ls = ((build & 0xFFFF) << 16) | (rev & 0xFFFF)
    # VS_FIXEDFILEINFO (52 bytes)
    fixed = struct.pack("<IIII", 0xFEEF04BD, 0x00010000, ms, ls) + (b"\x00" * 36)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"MZ" + b"\x00" * 64 + fixed)


class TestMultiGameBethesda(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="vaultlink_multigame_")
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

    def _make_game_fixture(self, game_id: str, ver: tuple[int, int, int, int] = (1, 0, 0, 0)) -> tuple[Path, Path]:
        spec = get_game(game_id)
        game_dir = self.root / "steam" / "steamapps" / "common" / spec.steam_folder_names[0]
        data_dir = game_dir / "Data"
        data_dir.mkdir(parents=True, exist_ok=True)
        _make_pe_version_stub(game_dir / spec.exe_name, *ver)
        if spec.launcher_exe_name:
            (game_dir / spec.launcher_exe_name).write_bytes(b"ORIG_LAUNCHER")

        pfx = self.root / "steam" / "steamapps" / "compatdata" / spec.steam_app_ids[0] / "pfx"
        (pfx / "drive_c" / "users" / "steamuser" / "Documents" / "My Games" / spec.documents_subdir).mkdir(
            parents=True, exist_ok=True
        )
        (pfx / "drive_c" / "users" / "steamuser" / "AppData" / "Local" / spec.appdata_subdir).mkdir(
            parents=True, exist_ok=True
        )
        return game_dir, pfx

    def test_registry_integrity_and_nexus_domains(self) -> None:
        self.assertEqual(len(list_games()), 6)
        self.assertEqual(tuple(g.id for g in list_games()), GAME_ORDER)
        self.assertEqual(get_game_by_nexus_domain("newvegas").id, "newvegas")
        self.assertEqual(get_game_by_nexus_domain("falloutnv").id, "newvegas")
        self.assertEqual(get_game_by_nexus_domain("skyrimspecialedition").id, "skyrimse")
        self.assertEqual(get_game_by_nexus_domain("skyrim").id, "skyrim")
        self.assertEqual(get_game_by_nexus_domain("fallout3").id, "fallout3")
        self.assertEqual(get_game_by_nexus_domain("starfield").id, "starfield")
        self.assertEqual(GAMES["starfield"].esl_flag, 0x0100)
        self.assertEqual(GAMES["starfield"].medium_flag, 0x0400)
        self.assertFalse(GAMES["starfield"].se_supports_launcher_shim)

    def test_config_legacy_migration_and_per_game_isolation(self) -> None:
        cfg_file = self.root / "cfg" / "config.json"
        cfg_file.parent.mkdir(parents=True, exist_ok=True)
        # Write a legacy v1.0 single-game Fallout 4 config.json
        cfg_file.write_text(
            json.dumps(
                {
                    "install_path": "/games/Fallout 4",
                    "proton_prefix": "/pfx/377160/pfx",
                    "deploy_method": "hardlink",
                    "nexus_api_key": "secret-key-12345678",
                    "nexus_user": {"name": "tester", "key": "secret-key-12345678", "email": "a@b.com"},
                }
            ),
            encoding="utf-8",
        )
        mgr = ConfigManager(cfg_file)
        fo4_cfg = mgr.get()
        self.assertEqual(fo4_cfg.active_game, "fallout4")
        self.assertEqual(fo4_cfg.install_path, "/games/Fallout 4")
        self.assertEqual(fo4_cfg.deploy_method, "hardlink")
        # Public dict must strip raw key & email from nexus_user (security H-1)
        pub = fo4_cfg.to_public_dict()
        self.assertNotIn("key", pub["nexus_user"])
        self.assertNotIn("email", pub["nexus_user"])

        # Switch to Skyrim SE and set independent paths
        sse_cfg = mgr.set_active_game("skyrimse")
        self.assertEqual(sse_cfg.active_game, "skyrimse")
        self.assertEqual(sse_cfg.install_path, "")
        self.assertEqual(sse_cfg.nexus_api_key, "secret-key-12345678")
        mgr.update(install_path="/games/Skyrim SE", deploy_method="copy")

        # Switch back to Fallout 4 — original settings preserved intact
        back_fo4 = mgr.set_active_game("fallout4")
        self.assertEqual(back_fo4.install_path, "/games/Fallout 4")
        self.assertEqual(back_fo4.deploy_method, "hardlink")

        # Storage paths are isolated between Fallout 4 (legacy root) and other games
        self.assertEqual(get_game_paths("fallout4")["db_file"], self.root / "data" / "state.db")
        self.assertEqual(
            get_game_paths("skyrimse")["db_file"],
            self.root / "data" / "games" / "skyrimse" / "state.db",
        )

    def test_fnv_and_fo3_timestamp_load_order_and_plain_plugins_txt(self) -> None:
        game_dir, pfx = self._make_game_fixture("newvegas", (1, 4, 0, 525))
        data_dir = game_dir / "Data"
        _make_tes4_plugin(data_dir / "FalloutNV.esm", flags=0x0001)
        _make_tes4_plugin(data_dir / "DeadMoney.esm", flags=0x0001, masters=["FalloutNV.esm"])
        # Even if bit 0x0200 is set, FNV does NOT support ESL
        _make_tes4_plugin(data_dir / "MyQuest.esp", flags=0x0200, masters=["FalloutNV.esm"])

        hdr = inspect_plugin_header(data_dir / "MyQuest.esp", game_id="newvegas")
        self.assertFalse(hdr["is_light"])

        cfg = AppConfig(active_game="newvegas", install_path=str(game_dir), proton_prefix=str(pfx))
        store = StateStore(game_id="newvegas")
        synced = scan_and_sync_plugins(cfg, store)
        self.assertFalse(synced["supports_esl"])
        self.assertEqual(synced["load_order_mode"], "timestamp")
        self.assertEqual(synced["full_plugin_count"], 3)
        self.assertEqual(synced["light_plugin_count"], 0)

        wres = write_plugins_files(cfg, store, synced["plugins"])
        self.assertTrue(wres["written"])
        self.assertEqual(wres["timestamps_applied"], 3)
        ptxt = Path(wres["plugins_txt"]).read_text(encoding="utf-8")
        # No leading asterisks, official ESMs MUST be included
        self.assertNotIn("*MyQuest.esp", ptxt)
        self.assertIn("FalloutNV.esm", ptxt)
        self.assertIn("DeadMoney.esm", ptxt)
        self.assertIn("MyQuest.esp", ptxt)

        # Verify ascending mtime timestamps on disk
        t0 = (data_dir / "FalloutNV.esm").stat().st_mtime
        t1 = (data_dir / "DeadMoney.esm").stat().st_mtime
        t2 = (data_dir / "MyQuest.esp").stat().st_mtime
        self.assertLess(t0, t1)
        self.assertLess(t1, t2)

    def test_skyrim_le_plain_plugins_txt_omits_skyrim_esm_keeps_dlcs(self) -> None:
        game_dir, pfx = self._make_game_fixture("skyrim", (1, 9, 32, 0))
        data_dir = game_dir / "Data"
        _make_tes4_plugin(data_dir / "Skyrim.esm", flags=0x0001)
        _make_tes4_plugin(data_dir / "Dawnguard.esm", flags=0x0001, masters=["Skyrim.esm"])
        _make_tes4_plugin(data_dir / "SkyUI.esp", flags=0, masters=["Skyrim.esm"])

        cfg = AppConfig(active_game="skyrim", install_path=str(game_dir), proton_prefix=str(pfx))
        store = StateStore(game_id="skyrim")
        wres = write_plugins_files(cfg, store)
        ptxt = Path(wres["plugins_txt"]).read_text(encoding="utf-8")
        self.assertNotIn("Skyrim.esm", ptxt)
        self.assertIn("Dawnguard.esm", ptxt)
        self.assertIn("SkyUI.esp", ptxt)
        self.assertNotIn("*SkyUI.esp", ptxt)

    def test_starfield_shifted_esl_and_medium_master_slots_and_no_shim(self) -> None:
        game_dir, pfx = self._make_game_fixture("starfield", (1, 14, 70, 0))
        data_dir = game_dir / "Data"
        _make_tes4_plugin(data_dir / "Starfield.esm", flags=0x0001)
        # Starfield: 0x0100 = Light (FE), 0x0200 = Update (NOT light), 0x0400 = Medium (FD)
        _make_tes4_plugin(data_dir / "SmallMod.esm", flags=0x0001 | 0x0100, masters=["Starfield.esm"])
        _make_tes4_plugin(data_dir / "UpdateMod.esm", flags=0x0001 | 0x0200, masters=["Starfield.esm"])
        _make_tes4_plugin(data_dir / "MediumMod.esm", flags=0x0001 | 0x0400, masters=["Starfield.esm"])

        self.assertTrue(inspect_plugin_header(data_dir / "SmallMod.esm", "starfield")["is_light"])
        self.assertFalse(inspect_plugin_header(data_dir / "UpdateMod.esm", "starfield")["is_light"])
        self.assertTrue(inspect_plugin_header(data_dir / "MediumMod.esm", "starfield")["is_medium"])

        cfg = AppConfig(active_game="starfield", install_path=str(game_dir), proton_prefix=str(pfx))
        store = StateStore(game_id="starfield")
        synced = scan_and_sync_plugins(cfg, store)
        self.assertEqual(synced["limit"], 253)
        self.assertEqual(synced["medium_plugin_count"], 1)
        self.assertEqual(synced["light_plugin_count"], 1)
        by_name = {p["filename"]: p for p in synced["plugins"]}
        self.assertEqual(by_name["MediumMod.esm"]["load_slot"], "FD 00")
        self.assertEqual(by_name["SmallMod.esm"]["load_slot"], "FE 000")

        # Starfield uses * prefix in Plugins.txt and omits Starfield.esm
        wres = write_plugins_files(cfg, store, synced["plugins"])
        ptxt = Path(wres["plugins_txt"]).read_text(encoding="utf-8")
        self.assertIn("*MediumMod.esm", ptxt)
        self.assertIn("*SmallMod.esm", ptxt)
        self.assertNotIn("Starfield.esm", ptxt)

        # Starfield MUST refuse launcher shim (no launcher exe — never overwrite Starfield.exe!)
        with self.assertRaises(F4SEError):
            set_steam_launcher_shim(cfg, enabled=True)

        # SFSE archive installation works cleanly
        sfse_zip = self.root / "sfse_0_2_14.zip"
        with zipfile.ZipFile(sfse_zip, "w") as zf:
            zf.writestr("sfse_0_2_14/sfse_loader.exe", b"SFSE_LOADER")
            zf.writestr("sfse_0_2_14/sfse_1_14_70.dll", b"SFSE_DLL")
        res = install_f4se_from_archive(sfse_zip, cfg, allow_mismatch=False)
        self.assertTrue(res["installed"])
        self.assertEqual(res["se_name"], "SFSE")
        self.assertTrue(res["status"]["runtime_match"])
        self.assertFalse(res["status"]["supports_launcher_shim"])

    def test_skyrimse_health_and_skse64_and_fo3_1704_warning(self) -> None:
        # 1. Skyrim SE: native loose files (custom_ini OK without edits) + SKSE64 install & shim
        sse_dir, sse_pfx = self._make_game_fixture("skyrimse", (1, 6, 1170, 0))
        self.assertTrue(is_valid_game_dir(sse_dir, "skyrimse"))
        self.assertEqual(detect_game_in_dir(sse_dir).id, "skyrimse")

        mgr = ConfigManager()
        mgr.set_active_game("skyrimse")
        sse_cfg = mgr.update(install_path=str(sse_dir), proton_prefix=str(sse_pfx))
        sse_store = StateStore(game_id="skyrimse")

        health = run_health_checks(sse_cfg, sse_store)
        by_id = {c["id"]: c for c in health["checks"]}
        self.assertEqual(by_id["install_dir"]["status"], "ok")
        self.assertEqual(by_id["custom_ini"]["status"], "ok")  # SSE loads loose files natively

        skse_zip = self.root / "skse64_2_02_06.zip"
        with zipfile.ZipFile(skse_zip, "w") as zf:
            zf.writestr("skse64_2_02_06/skse64_loader.exe", b"SKSE64_LOADER")
            zf.writestr("skse64_2_02_06/skse64_1_6_1170.dll", b"SKSE64_DLL")
            zf.writestr("skse64_2_02_06/Data/Scripts/SKSE.pex", b"PEX")
        res = install_f4se_from_archive(skse_zip, sse_cfg, allow_mismatch=False, enable_steam_shim=True)
        self.assertTrue(res["installed"])
        self.assertTrue(res["status"]["steam_shim_active"])
        self.assertTrue((sse_dir / "SkyrimSELauncher.exe.vaultlink.bak").is_file())

        # 2. Fallout 3 v1.7.0.4: FOSE install warns about Anniversary Patcher & INI fix patches Fallout.ini
        fo3_dir, fo3_pfx = self._make_game_fixture("fallout3", (1, 7, 0, 4))
        mgr.set_active_game("fallout3")
        fo3_cfg = mgr.update(install_path=str(fo3_dir), proton_prefix=str(fo3_pfx))
        fo3_store = StateStore(game_id="fallout3")

        fix_res = apply_fix("custom_ini", fo3_cfg, mgr, fo3_store)
        self.assertTrue(fix_res["results"]["custom_ini"]["fixed"])
        fo3_paths = resolve_game_paths(str(fo3_dir), str(fo3_pfx), game_id="fallout3")
        self.assertIn("bInvalidateOlderFiles=1", fo3_paths.base_ini.read_text(encoding="utf-8"))

        fose_zip = self.root / "fose_v1_3_b2.zip"
        with zipfile.ZipFile(fose_zip, "w") as zf:
            zf.writestr("fose_loader.exe", b"FOSE_LOADER")
            zf.writestr("fose_1_7.dll", b"FOSE_DLL")
        fo3_se = install_f4se_from_archive(fose_zip, fo3_cfg, allow_mismatch=False)
        self.assertTrue(fo3_se["installed"])
        self.assertTrue(fo3_se["status"]["fo3_anniversary_warning"])
        self.assertFalse(fo3_se["status"]["runtime_mismatch"])

    def test_http_api_game_switching_and_nxm_auto_routing(self) -> None:
        sse_dir, sse_pfx = self._make_game_fixture("skyrimse", (1, 6, 1170, 0))
        app = VaultLinkApp()
        server, port = create_server(host="127.0.0.1", port=0, app=app, write_runtime_file=False)
        t = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        t.start()
        try:
            base = f"http://127.0.0.1:{port}"

            # 1. GET /api/games lists all 6 games
            with urllib.request.urlopen(f"{base}/api/games") as resp:
                gdata = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(gdata["active_game"], "fallout4")
            self.assertEqual(len(gdata["games"]), 6)

            # 2. POST /api/games/select switches to skyrimse
            req = urllib.request.Request(
                f"{base}/api/games/select",
                data=json.dumps({"game_id": "skyrimse"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req) as resp:
                sdata = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(sdata["active_game"], "skyrimse")
            self.assertEqual(sdata["game"]["se_name"], "SKSE64")

            # Configure SSE path and query generic /api/script-extender/status alias
            app.config_mgr.update(install_path=str(sse_dir), proton_prefix=str(sse_pfx))
            with urllib.request.urlopen(f"{base}/api/script-extender/status") as resp:
                se_data = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(se_data["se_name"], "SKSE64")
            self.assertTrue(se_data["game_configured"])

            # 3. Incoming nxm://newvegas/... auto-switches VaultLink to Fallout: New Vegas
            with mock.patch.object(
                app.download_manager,
                "handle_nxm_uri",
                return_value={"parsed": {"domain": "newvegas", "mod_id": 51664, "file_id": 100}, "download": {"id": "dl1"}},
            ):
                nxm_req = urllib.request.Request(
                    f"{base}/api/nexus/nxm",
                    data=json.dumps({"uri": "nxm://newvegas/mods/51664/files/100?key=k&expires=999"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(nxm_req) as resp:
                    ndata = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(ndata["switched_game"])
            self.assertEqual(ndata["game_id"], "newvegas")
            self.assertEqual(app.active_game_id, "newvegas")
        finally:
            server.shutdown()
            t.join(timeout=2.0)
            server.server_close()


if __name__ == "__main__":
    unittest.main()
