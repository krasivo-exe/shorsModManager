"""Unit tests for f04mm.plugins and f04mm.deployer."""

from __future__ import annotations

import os
import stat
import struct
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from f04mm.config import ConfigManager, StateStore
from f04mm.deployer import (
    deploy_mods,
    detect_conflicts,
    purge_deployments,
    uninstall_mod,
)
from f04mm.plugins import (
    inspect_plugin_header,
    scan_and_sync_plugins,
    write_plugins_files,
)


def _build_tes4_plugin(flags: int = 0, masters: list[str] | None = None) -> bytes:
    """Build a minimal binary Bethesda TES4 header with optional flags and MAST subrecords."""
    payload = bytearray()
    for master in masters or []:
        raw = master.encode("utf-8") + b"\x00"
        payload += b"MAST" + struct.pack("<H", len(raw)) + raw
        # Standard DATA subrecord (8 zero bytes) following MAST
        payload += b"DATA" + struct.pack("<H", 8) + (b"\x00" * 8)

    header = b"TES4" + struct.pack("<IIIII", len(payload), flags, 0, 0, 0)
    return header + bytes(payload)


class TestPluginsAndDeployer(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="f04mm_test_plugdep_")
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

        self.fo4_dir = self.root / "Fallout 4"
        self.data_dir = self.fo4_dir / "Data"
        self.data_dir.mkdir(parents=True)
        (self.fo4_dir / "Fallout4.exe").write_bytes(b"MZ")

        self.pfx = self.root / "pfx"
        (self.pfx / "drive_c" / "users" / "steamuser" / "AppData" / "Local" / "Fallout4").mkdir(
            parents=True
        )

        self.cfg_mgr = ConfigManager()
        self.store = StateStore()
        self.cfg = self.cfg_mgr.update(
            install_path=str(self.fo4_dir),
            proton_prefix=str(self.pfx),
            deploy_method="symlink",
            normalize_case=True,
        )

    def tearDown(self) -> None:
        self._env_patch.stop()
        self._tmp.cleanup()

    def test_inspect_plugin_header_esm_esl_esp_and_masters(self) -> None:
        esm = self.data_dir / "Fallout4.esm"
        esm.write_bytes(_build_tes4_plugin(flags=0x00000001))
        info_esm = inspect_plugin_header(esm)
        self.assertTrue(info_esm["is_master"])
        self.assertFalse(info_esm["is_light"])
        self.assertTrue(info_esm["is_official"])
        self.assertEqual(info_esm["masters"], [])

        esl = self.data_dir / "MyLight.esl"
        esl.write_bytes(_build_tes4_plugin(flags=0x00000200, masters=["Fallout4.esm"]))
        info_esl = inspect_plugin_header(esl)
        self.assertTrue(info_esl["is_light"])
        self.assertFalse(info_esl["is_official"])
        self.assertEqual(info_esl["masters"], ["Fallout4.esm"])

        # ESP flagged as ESL (0x200) with multiple masters
        esp_fe = self.data_dir / "LightFlagged.esp"
        esp_fe.write_bytes(
            _build_tes4_plugin(flags=0x00000200, masters=["Fallout4.esm", "DLCRobot.esm"])
        )
        info_esp = inspect_plugin_header(esp_fe)
        self.assertFalse(info_esp["is_master"])
        self.assertTrue(info_esp["is_light"])
        self.assertEqual(info_esp["masters"], ["Fallout4.esm", "DLCRobot.esm"])

    def test_scan_and_sync_plugins_order_slots_and_missing_masters(self) -> None:
        (self.data_dir / "DLCCoast.esm").write_bytes(_build_tes4_plugin(flags=0x1, masters=["Fallout4.esm"]))
        (self.data_dir / "Fallout4.esm").write_bytes(_build_tes4_plugin(flags=0x1))
        (self.data_dir / "DLCRobot.esm").write_bytes(_build_tes4_plugin(flags=0x1, masters=["Fallout4.esm"]))
        (self.data_dir / "LightPatch.esp").write_bytes(
            _build_tes4_plugin(flags=0x200, masters=["Fallout4.esm"])
        )
        (self.data_dir / "BrokenMod.esp").write_bytes(
            _build_tes4_plugin(flags=0x0, masters=["Fallout4.esm", "NonExistent.esm"])
        )

        res = scan_and_sync_plugins(self.cfg, self.store)
        names = [p["filename"] for p in res["plugins"]]
        # Canonical official master order first
        self.assertEqual(names[:3], ["Fallout4.esm", "DLCRobot.esm", "DLCCoast.esm"])

        by_name = {p["filename"]: p for p in res["plugins"]}
        self.assertEqual(by_name["Fallout4.esm"]["load_slot"], "00")
        self.assertEqual(by_name["DLCRobot.esm"]["load_slot"], "01")
        self.assertEqual(by_name["DLCCoast.esm"]["load_slot"], "02")
        self.assertEqual(by_name["LightPatch.esp"]["load_slot"], "FE 000")
        self.assertEqual(by_name["BrokenMod.esp"]["missing_masters"], ["NonExistent.esm"])

        self.assertEqual(res["full_plugin_count"], 4)  # 3 official + BrokenMod.esp
        self.assertEqual(res["light_plugin_count"], 1)  # LightPatch.esp
        self.assertTrue(any("NonExistent.esm" in w for w in res["warnings"]))

    def test_write_plugins_files_crlf_lock_and_unlock_rewrite(self) -> None:
        (self.data_dir / "Fallout4.esm").write_bytes(_build_tes4_plugin(flags=0x1))
        (self.data_dir / "CustomMod.esp").write_bytes(
            _build_tes4_plugin(flags=0x0, masters=["Fallout4.esm"])
        )

        locked_cfg = self.cfg_mgr.update(lock_plugins_txt=True)
        write_res = write_plugins_files(locked_cfg, self.store)
        self.assertTrue(write_res["written"])
        self.assertTrue(write_res["locked"])
        self.assertEqual(write_res["active_count"], 1)

        ptxt = Path(write_res["plugins_txt"])
        ltxt = Path(write_res["loadorder_txt"])
        raw_ptxt = ptxt.read_bytes()
        self.assertIn(b"\r\n", raw_ptxt)
        self.assertNotIn(b"Fallout4.esm", raw_ptxt)
        self.assertIn(b"*CustomMod.esp\r\n", raw_ptxt)
        self.assertIn(b"Fallout4.esm\r\nCustomMod.esp\r\n", ltxt.read_bytes())

        # Verify read-only chmod 0444
        self.assertEqual(ptxt.stat().st_mode & 0o777, 0o444)
        self.assertEqual(ptxt.stat().st_mode & stat.S_IWUSR, 0)

        # Unlock and rewrite while file is currently 0444
        unlocked_cfg = self.cfg_mgr.update(lock_plugins_txt=False)
        write_res2 = write_plugins_files(
            unlocked_cfg,
            self.store,
            plugins=[
                {"filename": "Fallout4.esm", "enabled": True, "is_official": True},
                {"filename": "CustomMod.esp", "enabled": False, "is_official": False},
            ],
        )
        self.assertTrue(write_res2["written"])
        self.assertFalse(write_res2["locked"])
        self.assertEqual(write_res2["active_count"], 0)
        self.assertEqual(ptxt.stat().st_mode & 0o777, 0o644)
        self.assertNotIn(b"*CustomMod.esp", ptxt.read_bytes())

    def test_deploy_case_insensitive_conflicts_backup_uninstall_and_purge(self) -> None:
        # Pre-existing uppercase Data/Textures with a vanilla file
        upper_tex = self.data_dir / "Textures"
        upper_tex.mkdir(parents=True)
        vanilla_file = upper_tex / "vanilla.dds"
        vanilla_file.write_bytes(b"VANILLA-ORIGINAL")

        staging_root = self.cfg.effective_staging_dir()

        # Mod A (lower priority) provides vanilla.dds + shared.dds + only_a.dds
        mod_a_dir = staging_root / "mod_a"
        (mod_a_dir / "textures").mkdir(parents=True)
        (mod_a_dir / "textures" / "vanilla.dds").write_bytes(b"MOD-A-VANILLA")
        (mod_a_dir / "textures" / "shared.dds").write_bytes(b"MOD-A-SHARED")
        (mod_a_dir / "textures" / "only_a.dds").write_bytes(b"MOD-A-ONLY")
        mod_a = self.store.create_mod(
            name="Mod A",
            staging_path=str(mod_a_dir),
            files=[
                ("textures/only_a.dds", "textures/only_a.dds", 10),
                ("textures/shared.dds", "textures/shared.dds", 12),
                ("textures/vanilla.dds", "textures/vanilla.dds", 13),
            ],
        )

        # Mod B (higher priority) overrides shared.dds
        mod_b_dir = staging_root / "mod_b"
        (mod_b_dir / "textures").mkdir(parents=True)
        (mod_b_dir / "textures" / "shared.dds").write_bytes(b"MOD-B-SHARED-WINNER")
        mod_b = self.store.create_mod(
            name="Mod B",
            staging_path=str(mod_b_dir),
            files=[("textures/shared.dds", "textures/shared.dds", 19)],
        )

        # Conflict detection
        conflicts = detect_conflicts(self.store)
        self.assertEqual(conflicts["total_conflicts"], 1)
        self.assertEqual(conflicts["file_conflicts"][0]["norm_path"], "textures/shared.dds")
        self.assertEqual(conflicts["file_conflicts"][0]["winner"]["mod_id"], mod_b["id"])
        self.assertEqual(conflicts["by_mod"][mod_b["id"]]["wins"], 1)
        self.assertEqual(conflicts["by_mod"][mod_a["id"]]["losses"], 1)

        # Deploy
        dep = deploy_mods(self.cfg, self.store)
        self.assertEqual(dep["deployed_count"], 3)
        self.assertEqual(dep["backed_up_count"], 1)
        self.assertEqual(dep["conflict_count"], 1)

        # Verify case-insensitive deployment into existing Data/Textures (no duplicate Data/textures)
        self.assertFalse((self.data_dir / "textures").exists())
        self.assertTrue((upper_tex / "shared.dds").is_symlink())
        self.assertEqual((upper_tex / "shared.dds").read_bytes(), b"MOD-B-SHARED-WINNER")
        self.assertEqual((upper_tex / "vanilla.dds").read_bytes(), b"MOD-A-VANILLA")

        # Uninstall Mod B -> Mod A's shared.dds should be restored cleanly!
        un_res = uninstall_mod(mod_b["id"], self.cfg, self.store)
        self.assertTrue(un_res["deleted"])
        self.assertTrue(un_res["staging_deleted"])
        self.assertFalse(mod_b_dir.exists())
        self.assertEqual((upper_tex / "shared.dds").read_bytes(), b"MOD-A-SHARED")
        self.assertEqual((upper_tex / "vanilla.dds").read_bytes(), b"MOD-A-VANILLA")

        # Purge -> all mod files removed, vanilla.dds restored!
        purge_res = purge_deployments(self.cfg, self.store)
        self.assertEqual(purge_res["removed_count"], 3)
        self.assertEqual(purge_res["restored_count"], 1)
        self.assertFalse((upper_tex / "shared.dds").exists())
        self.assertFalse((upper_tex / "only_a.dds").exists())
        self.assertFalse(vanilla_file.is_symlink())
        self.assertTrue(vanilla_file.is_file())
        self.assertEqual(vanilla_file.read_bytes(), b"VANILLA-ORIGINAL")


if __name__ == "__main__":
    unittest.main()
