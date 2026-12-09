"""Unit and HTTP integration tests for per-file conflict overrides and LOOT plugin auto-sorting."""

from __future__ import annotations

import json
import os
import struct
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path

from f04mm.config import ConfigManager, StateStore
from f04mm.deployer import deploy_mods, detect_conflicts
from f04mm.server import VaultLinkApp, create_server
from f04mm.sorter import parse_loot_masterlist, sort_plugins


def _make_tes4_plugin(flags: int = 0, masters: list[str] | None = None) -> bytes:
    """Build a minimal valid Fallout 4 binary TES4 header with optional MAST subrecords."""
    subrecords = bytearray()
    for m in masters or []:
        raw = m.encode("utf-8") + b"\x00"
        subrecords += b"MAST" + struct.pack("<H", len(raw)) + raw
    header = b"TES4" + struct.pack("<IIIII", len(subrecords), flags, 0, 0, 0)
    return header + bytes(subrecords)


class TestOverridesAndSorter(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="vaultlink_bestpractice_")
        self.root = Path(self._tmp.name)
        self._old_env = {
            k: os.environ.get(k) for k in ("F04MM_CONFIG_DIR", "F04MM_DATA_DIR", "F04MM_CACHE_DIR")
        }
        os.environ["F04MM_CONFIG_DIR"] = str(self.root / "cfg")
        os.environ["F04MM_DATA_DIR"] = str(self.root / "data")
        os.environ["F04MM_CACHE_DIR"] = str(self.root / "cache")

        self.game_dir = self.root / "Fallout 4"
        (self.game_dir / "Data").mkdir(parents=True)
        (self.game_dir / "Fallout4.exe").write_bytes(b"MZ_FO4")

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
            deploy_method="copy",
        )
        self.store = StateStore()

    def tearDown(self) -> None:
        for k, v in self._old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self._tmp.cleanup()

    def test_per_file_conflict_override_deployment_and_fallback(self) -> None:
        stage_a = self.cfg.effective_staging_dir() / "mod_a"
        stage_b = self.cfg.effective_staging_dir() / "mod_b"
        (stage_a / "textures").mkdir(parents=True)
        (stage_b / "textures").mkdir(parents=True)
        (stage_a / "textures" / "gun.dds").write_bytes(b"MOD_A_GUN")
        (stage_a / "textures" / "armor.dds").write_bytes(b"MOD_A_ARMOR")
        (stage_b / "textures" / "gun.dds").write_bytes(b"MOD_B_GUN")
        (stage_b / "textures" / "armor.dds").write_bytes(b"MOD_B_ARMOR")

        mod_a = self.store.create_mod(
            name="Mod A",
            staging_path=str(stage_a),
            files=[
                ("textures/gun.dds", "textures/gun.dds", 9),
                ("textures/armor.dds", "textures/armor.dds", 11),
            ],
        )
        mod_b = self.store.create_mod(
            name="Mod B",
            staging_path=str(stage_b),
            files=[
                ("textures/gun.dds", "textures/gun.dds", 9),
                ("textures/armor.dds", "textures/armor.dds", 11),
            ],
        )

        # Default priority: Mod B (priority 1) wins both files
        deploy_mods(self.cfg, self.store)
        self.assertEqual((self.game_dir / "Data" / "textures" / "gun.dds").read_bytes(), b"MOD_B_GUN")
        self.assertEqual((self.game_dir / "Data" / "textures" / "armor.dds").read_bytes(), b"MOD_B_ARMOR")

        # Pin textures/gun.dds to Mod A while leaving armor.dds on Mod B
        self.store.set_file_override("textures/gun.dds", mod_a["id"])
        conflicts = detect_conflicts(self.store)
        self.assertEqual(conflicts["total_conflicts"], 2)
        self.assertEqual(conflicts["override_count"], 1)
        by_path = {c["norm_path"]: c for c in conflicts["file_conflicts"]}
        self.assertTrue(by_path["textures/gun.dds"]["is_overridden"])
        self.assertEqual(by_path["textures/gun.dds"]["winner"]["mod_id"], mod_a["id"])
        self.assertFalse(by_path["textures/armor.dds"]["is_overridden"])
        self.assertEqual(by_path["textures/armor.dds"]["winner"]["mod_id"], mod_b["id"])

        deploy_mods(self.cfg, self.store)
        self.assertEqual((self.game_dir / "Data" / "textures" / "gun.dds").read_bytes(), b"MOD_A_GUN")
        self.assertEqual((self.game_dir / "Data" / "textures" / "armor.dds").read_bytes(), b"MOD_B_ARMOR")

        # Disabling Mod A falls back cleanly to Mod B without crashing
        self.store.update_mod(mod_a["id"], enabled=False)
        deploy_mods(self.cfg, self.store)
        self.assertEqual((self.game_dir / "Data" / "textures" / "gun.dds").read_bytes(), b"MOD_B_GUN")

        # Re-enable Mod A and clear override -> Mod B wins again
        self.store.update_mod(mod_a["id"], enabled=True)
        self.assertTrue(self.store.clear_file_override("textures/gun.dds"))
        conflicts2 = detect_conflicts(self.store)
        self.assertEqual(conflicts2["override_count"], 0)
        self.assertEqual(
            {c["norm_path"]: c["winner"]["mod_id"] for c in conflicts2["file_conflicts"]}["textures/gun.dds"],
            mod_b["id"],
        )

    def test_loot_masterlist_parser_and_topological_cycle_safe_sorter(self) -> None:
        sample_yaml = """
groups:
  - name: default
  - name: early_overhauls
    after:
      - default
  - name: late_fixes
    after:
      - early_overhauls
  - name: dynamic_patches
    after:
      - late_fixes

plugins:
  - name: 'BaseWeather.esp'
    group: early_overhauls
    msg:
      - type: say
        content: 'Compatible with lighting patches.'
  - name: 'WeatherPatch.esp'
    group: late_fixes
    after:
      - 'BaseWeather.esp'
    req:
      - 'RequiredFramework.esm'
  - name: 'BadConflict.esp'
    inc:
      - 'BaseWeather.esp'
  - name: 'CycleA.esp'
    after:
      - 'CycleB.esp'
  - name: 'CycleB.esp'
    after:
      - 'CycleA.esp'
"""
        rules = parse_loot_masterlist(sample_yaml)
        self.assertLess(rules["group_ranks"]["default"], rules["group_ranks"]["early_overhauls"])
        self.assertLess(rules["group_ranks"]["early_overhauls"], rules["group_ranks"]["late_fixes"])
        self.assertIn("weatherpatch.esp", rules["plugins"])

        # Deliberately scramble input order
        plugins = [
            {"filename": "Bashed Patch, 0.esp", "enabled": True, "is_official": False, "is_master": False, "masters": ["Fallout4.esm"]},
            {"filename": "WeatherPatch.esp", "enabled": True, "is_official": False, "is_master": False, "masters": ["Fallout4.esm", "BaseWeather.esp"]},
            {"filename": "PRP.esp", "enabled": True, "is_official": False, "is_master": False, "masters": ["Fallout4.esm"]},
            {"filename": "BaseWeather.esp", "enabled": True, "is_official": False, "is_master": False, "masters": ["Fallout4.esm"]},
            {"filename": "BadConflict.esp", "enabled": True, "is_official": False, "is_master": False, "masters": ["Fallout4.esm"]},
            {"filename": "CycleA.esp", "enabled": True, "is_official": False, "is_master": False, "masters": ["Fallout4.esm"]},
            {"filename": "CycleB.esp", "enabled": True, "is_official": False, "is_master": False, "masters": ["Fallout4.esm"]},
            {"filename": "Unofficial Fallout 4 Patch.esp", "enabled": True, "is_official": False, "is_master": False, "masters": ["Fallout4.esm"]},
            {"filename": "CustomFramework.esm", "enabled": True, "is_official": False, "is_master": True, "masters": ["Fallout4.esm"]},
            {"filename": "DLCRobot.esm", "enabled": True, "is_official": True, "is_master": True, "masters": ["Fallout4.esm"]},
            {"filename": "Fallout4.esm", "enabled": True, "is_official": True, "is_master": True, "masters": []},
        ]

        res = sort_plugins(plugins, loot_rules=rules)
        order = [p["filename"] for p in res["plugins"]]

        # 1. Official masters first in canonical order, then custom ESM
        self.assertEqual(order[0], "Fallout4.esm")
        self.assertEqual(order[1], "DLCRobot.esm")
        self.assertEqual(order[2], "CustomFramework.esm")

        # 2. Unofficial patch loads before PRP and Bashed Patch; BaseWeather loads before WeatherPatch
        self.assertLess(order.index("Unofficial Fallout 4 Patch.esp"), order.index("PRP.esp"))
        self.assertLess(order.index("BaseWeather.esp"), order.index("WeatherPatch.esp"))
        self.assertLess(order.index("PRP.esp"), order.index("Bashed Patch, 0.esp"))

        # 3. CycleA and CycleB both present cleanly without crashing
        self.assertIn("CycleA.esp", order)
        self.assertIn("CycleB.esp", order)

        # 4. LOOT diagnostics populated accurately
        self.assertEqual(len(res["incompatibilities"]), 1)
        self.assertEqual(len(res["missing_requirements"]), 1)
        self.assertEqual(res["missing_requirements"][0]["requires"], "RequiredFramework.esm")
        self.assertEqual(len(res["messages"]), 1)
        self.assertGreater(res["moved_count"], 0)

    def test_http_override_and_plugin_sort_endpoints(self) -> None:
        # Set up 2 conflicting mods and 3 TES4 plugins in Data/
        stage_a = self.cfg.effective_staging_dir() / "a"
        stage_b = self.cfg.effective_staging_dir() / "b"
        stage_a.mkdir(parents=True)
        stage_b.mkdir(parents=True)
        (stage_a / "shared.txt").write_text("A", encoding="utf-8")
        (stage_b / "shared.txt").write_text("B", encoding="utf-8")

        mod_a = self.store.create_mod(name="A", staging_path=str(stage_a), files=[("shared.txt", "shared.txt", 1)])
        self.store.create_mod(name="B", staging_path=str(stage_b), files=[("shared.txt", "shared.txt", 1)])
        deploy_mods(self.cfg, self.store)

        (self.game_dir / "Data" / "Fallout4.esm").write_bytes(_make_tes4_plugin(flags=0x01))
        (self.game_dir / "Data" / "Z_Child.esp").write_bytes(_make_tes4_plugin(masters=["Fallout4.esm", "A_Parent.esp"]))
        (self.game_dir / "Data" / "A_Parent.esp").write_bytes(_make_tes4_plugin(masters=["Fallout4.esm"]))
        # Put Z_Child before A_Parent initially
        self.store.save_plugin_order(
            [
                {"filename": "Fallout4.esm", "enabled": True},
                {"filename": "Z_Child.esp", "enabled": True},
                {"filename": "A_Parent.esp", "enabled": True},
            ]
        )

        app = VaultLinkApp(config_mgr=self.cfg_mgr, store=self.store)
        server, port = create_server(host="127.0.0.1", port=0, app=app, write_runtime_file=False)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{port}"

        def _req(method: str, path: str, body: dict | None = None):
            data = json.dumps(body).encode("utf-8") if body is not None else None
            hdrs = {"Content-Type": "application/json"} if data is not None else {}
            req = urllib.request.Request(f"{base}{path}", data=data, headers=hdrs, method=method)
            with urllib.request.urlopen(req, timeout=10.0) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))

        try:
            # 1. Pin override -> needs_deploy becomes True
            code, ov = _req("POST", "/api/conflicts/override", {"norm_path": "shared.txt", "mod_id": mod_a["id"]})
            self.assertEqual(code, 200)
            self.assertTrue(ov["needs_deploy"])
            self.assertEqual(ov["conflicts"]["override_count"], 1)
            self.assertEqual(ov["conflicts"]["file_conflicts"][0]["winner"]["mod_id"], mod_a["id"])

            # 2. Clear all overrides -> needs_deploy becomes False again (since B was deployed)
            code, clr = _req("DELETE", "/api/conflicts/overrides")
            self.assertEqual(code, 200)
            self.assertEqual(clr["cleared"], 1)
            self.assertFalse(clr["needs_deploy"])

            # 3. Auto-sort plugins places A_Parent.esp before Z_Child.esp (via TES4 MAST!)
            code, srt = _req("POST", "/api/plugins/sort", {"save": True})
            self.assertEqual(code, 200)
            order = [p["filename"] for p in srt["plugins"]]
            self.assertLess(order.index("A_Parent.esp"), order.index("Z_Child.esp"))
            self.assertTrue(srt["write"]["written"])
        finally:
            server.shutdown_event.set()
            server.shutdown()
            thread.join(timeout=3.0)
            server.server_close()


if __name__ == "__main__":
    unittest.main()
