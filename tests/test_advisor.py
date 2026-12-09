"""Unit tests for the Smart Mod Advisor (Nexus requirements & setup-aware file recommender)."""

from __future__ import annotations

import io
import json
import os
import struct
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import zipfile
import threading
import urllib.error
import urllib.request
from f04mm.advisor import (
    analyze_nexus_mod,
    check_all_enabled_mods_dependencies,
    check_archive_dependencies,
    fetch_nexus_requirements,
)
from f04mm.server import VaultLinkApp, create_server
from f04mm.config import ConfigManager, StateStore
from f04mm.paths import NEXT_GEN_CC_PLUGINS, OFFICIAL_DLC_ESMS


def _make_pe_version_blob(major: int, minor: int, build: int, rev: int = 0) -> bytes:
    ms = ((major & 0xFFFF) << 16) | (minor & 0xFFFF)
    ls = ((build & 0xFFFF) << 16) | (rev & 0xFFFF)
    return b"MZ" + b"\x00" * 32 + struct.pack("<IIII", 0xFEEF04BD, 0x00010000, ms, ls) + b"\x00" * 40


class _FakeHttpResp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class TestSmartAdvisor(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="vaultlink_advisor_test_")
        self.root = Path(self._tmp.name)
        self._old_env = {
            k: os.environ.get(k) for k in ("F04MM_CONFIG_DIR", "F04MM_DATA_DIR", "F04MM_CACHE_DIR")
        }
        os.environ["F04MM_CONFIG_DIR"] = str(self.root / "cfg")
        os.environ["F04MM_DATA_DIR"] = str(self.root / "data")
        os.environ["F04MM_CACHE_DIR"] = str(self.root / "cache")

        self.game_dir = self.root / "Fallout 4"
        (self.game_dir / "Data").mkdir(parents=True)
        (self.game_dir / "Fallout4.exe").write_bytes(_make_pe_version_blob(1, 10, 984, 0))
        for dlc in OFFICIAL_DLC_ESMS:
            (self.game_dir / "Data" / dlc).write_bytes(b"TES4")
        for cc in NEXT_GEN_CC_PLUGINS:
            (self.game_dir / "Data" / cc).write_bytes(b"TES4")

        self.cfg_mgr = ConfigManager()
        self.cfg = self.cfg_mgr.update(install_path=str(self.game_dir))
        self.store = StateStore()

    def tearDown(self) -> None:
        for k, v in self._old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self._tmp.cleanup()

    def test_homemaker_style_recommendation_and_dependencies(self) -> None:
        mod_info = {
            "mod_id": 1478,
            "domain_name": "fallout4",
            "name": "Homemaker - Expanded Settlements",
            "summary": "Adds 1000+ craftable settlement objects.",
        }
        files = [
            {
                "file_id": 101,
                "name": "Homemaker 1.75 - All DLCs (Next-Gen)",
                "file_name": "Homemaker_1.75_AllDLC_NG.7z",
                "category_name": "MAIN",
                "is_primary": True,
                "uploaded_timestamp": 1720000000,
                "version": "1.75",
            },
            {
                "file_id": 102,
                "name": "Homemaker 1.73 - No DLC",
                "file_name": "Homemaker_1.73_NoDLC.7z",
                "category_name": "MAIN",
                "is_primary": False,
                "uploaded_timestamp": 1700000000,
                "version": "1.73",
            },
            {
                "file_id": 103,
                "name": "Homemaker 1.73 - Pre-Next-Gen (1.10.163)",
                "file_name": "Homemaker_1.73_1.10.163.7z",
                "category_name": "OLD_VERSION",
                "is_primary": False,
                "uploaded_timestamp": 1690000000,
                "version": "1.73",
            },
            {
                "file_id": 104,
                "name": "Homemaker - Settlement Menu Manager Patch",
                "file_name": "Homemaker_SMM_Patch.zip",
                "category_name": "OPTIONAL",
                "is_primary": False,
                "uploaded_timestamp": 1720000050,
                "version": "1.0",
            },
            {
                "file_id": 105,
                "name": "Homemaker Spanish Translation",
                "file_name": "Homemaker_ES.zip",
                "category_name": "OPTIONAL",
                "is_primary": False,
                "uploaded_timestamp": 1720000060,
                "version": "1.75",
            },
        ]

        fake_gql = {
            "data": {
                "mods": {
                    "nodes": [
                        {
                            "name": "Homemaker - Expanded Settlements",
                            "modRequirements": {
                                "nexusRequirements": {
                                    "nodes": [
                                        {
                                            "id": "1",
                                            "modId": 24204,
                                            "modName": "Settlement Menu Manager",
                                            "url": "https://www.nexusmods.com/fallout4/mods/24204",
                                            "notes": "Required for workshop menu stability",
                                            "externalRequirement": False,
                                        }
                                    ]
                                },
                                "dlcRequirements": [
                                    {"gameExpansion": {"id": "1", "name": "Automatron"}, "notes": ""},
                                    {"gameExpansion": {"id": "3", "name": "Far Harbor"}, "notes": ""},
                                    {"gameExpansion": {"id": "6", "name": "Nuka-World"}, "notes": ""},
                                ],
                            },
                        }
                    ]
                }
            }
        }

        with mock.patch(
            "f04mm.advisor.urllib.request.urlopen",
            return_value=_FakeHttpResp(json.dumps(fake_gql).encode("utf-8")),
        ):
            # 1. Before installing SMM: recommends file 101, marks all DLCs ✓, flags SMM missing!
            advice = analyze_nexus_mod(mod_info, files, self.cfg, self.store, fetch_requirements_live=True)
            self.assertEqual(advice["recommended_file"]["file_id"], 101)
            self.assertTrue(advice["file_advice"]["101"]["is_recommended"])
            self.assertTrue(advice["file_advice"]["103"]["is_mismatch"])
            self.assertEqual(advice["requirements"]["missing_required_count"], 1)
            self.assertTrue(all(d["satisfied"] for d in advice["requirements"]["dlc_requirements"]))
            self.assertFalse(advice["requirements"]["nexus_requirements"][0]["satisfied"])
            self.assertEqual(advice["verdict_level"], "warn")

            # 2. Install Settlement Menu Manager (#24204) -> now requirements satisfied AND SMM optional patch recommended!
            stage_smm = self.cfg.effective_staging_dir() / "smm"
            stage_smm.mkdir(parents=True)
            self.store.create_mod(
                name="Settlement Menu Manager",
                staging_path=str(stage_smm),
                nexus_mod_id=24204,
                enabled=True,
            )

        with mock.patch(
            "f04mm.advisor.urllib.request.urlopen",
            return_value=_FakeHttpResp(json.dumps(fake_gql).encode("utf-8")),
        ):
            advice2 = analyze_nexus_mod(mod_info, files, self.cfg, self.store, fetch_requirements_live=True)
            self.assertEqual(advice2["requirements"]["missing_required_count"], 0)
            self.assertTrue(advice2["requirements"]["all_required_satisfied"])
            self.assertEqual(advice2["verdict_level"], "ok")
            extra_ids = [e["file_id"] for e in advice2["recommended_extras"]]
            self.assertIn(104, extra_ids)
            self.assertNotIn(105, extra_ids)

    def test_pre_next_gen_and_no_cc_picks_matching_build(self) -> None:
        # Downgrade mock Fallout4.exe to 1.10.163 and remove Next-Gen CC plugins
        (self.game_dir / "Fallout4.exe").write_bytes(_make_pe_version_blob(1, 10, 163, 0))
        for cc in NEXT_GEN_CC_PLUGINS:
            (self.game_dir / "Data" / cc).unlink()

        files = [
            {
                "file_id": 201,
                "name": "MyMod - Next-Gen CC Bundle (1.10.984)",
                "file_name": "MyMod_NG_CC.7z",
                "category_name": "MAIN",
                "is_primary": True,
                "uploaded_timestamp": 1725000000,
            },
            {
                "file_id": 202,
                "name": "MyMod - Pre-Next-Gen (1.10.163, No CC)",
                "file_name": "MyMod_1.10.163_NoCC.7z",
                "category_name": "OLD_VERSION",
                "is_primary": False,
                "uploaded_timestamp": 1690000000,
            },
        ]

        advice = analyze_nexus_mod(
            {"mod_id": 9999, "name": "MyMod"},
            files,
            self.cfg,
            self.store,
            fetch_requirements_live=False,
        )
        self.assertEqual(advice["recommended_file"]["file_id"], 202)
        self.assertTrue(advice["file_advice"]["201"]["is_mismatch"])

    def test_fetch_nexus_requirements_handles_offline_gracefully(self) -> None:
        with mock.patch("f04mm.advisor.urllib.request.urlopen", side_effect=OSError("offline")):
            res = fetch_nexus_requirements(1478, "fallout4")
            self.assertFalse(res["fetched"])
            self.assertEqual(res["nexus_requirements"], [])


    def test_pre_install_blocks_missing_master_and_f4se_until_acknowledged(self) -> None:
        # Build a mod archive with an .esp requiring MissingMaster.esm AND an F4SE DLL plugin
        sub = b"MAST" + struct.pack("<H", len(b"MissingMaster.esm\x00")) + b"MissingMaster.esm\x00"
        esp_bytes = b"TES4" + struct.pack("<IIIII", len(sub), 0, 0, 0, 0) + sub

        archive = self.root / "CoolMod-106373-1-0.zip"
        with zipfile.ZipFile(archive, "w") as zf:
            zf.writestr("Data/CoolMod.esp", esp_bytes)
            zf.writestr("Data/F4SE/Plugins/CoolMod.dll", b"MZ_DLL")

        app = VaultLinkApp(config_mgr=self.cfg_mgr, store=self.store)
        with mock.patch("f04mm.advisor.fetch_nexus_requirements", return_value={"fetched": False, "nexus_requirements": [], "dlc_requirements": []}):
            prep = app.prepare_install_session(archive)

        self.assertEqual(prep["status"], "ready")
        dep = prep["dependency_check"]
        self.assertTrue(dep["has_missing"])
        self.assertTrue(dep["missing_f4se"])
        self.assertEqual(dep["missing_masters"], [{"plugin": "CoolMod.esp", "master": "MissingMaster.esm"}])
        self.assertEqual(dep["nexus_mod_id"], 106373)

        # Commit MUST be rejected unless ignore_missing_dependencies=True
        with self.assertRaises(ValueError):
            app.commit_install_session(prep["session_id"])

        # Explicit acknowledgement allows install to proceed
        installed = app.commit_install_session(prep["session_id"], ignore_missing_dependencies=True)
        self.assertEqual(installed["status"], "installed")


    def test_deploy_gate_checks_all_enabled_mods_and_blocks_until_ignored(self) -> None:
        # Stage an enabled mod with a missing master plugin + F4SE DLL
        stage_bad = self.cfg.effective_staging_dir() / "bad_mod"
        (stage_bad / "f4se" / "plugins").mkdir(parents=True)
        sub = b"MAST" + struct.pack("<H", len(b"UninstalledLib.esm\x00")) + b"UninstalledLib.esm\x00"
        esp_bytes = b"TES4" + struct.pack("<IIIII", len(sub), 0, 0, 0, 0) + sub
        (stage_bad / "BadMod.esp").write_bytes(esp_bytes)
        (stage_bad / "f4se" / "plugins" / "BadPlugin.dll").write_bytes(b"MZ")

        self.store.create_mod(
            name="BadMod",
            staging_path=str(stage_bad),
            enabled=True,
            files=[
                ("BadMod.esp", "badmod.esp", len(esp_bytes)),
                ("f4se/plugins/BadPlugin.dll", "f4se/plugins/badplugin.dll", 2),
            ],
        )

        # Also stage a disabled broken mod — should NOT be flagged
        stage_off = self.cfg.effective_staging_dir() / "off_mod"
        stage_off.mkdir(parents=True)
        (stage_off / "OffMod.esp").write_bytes(esp_bytes)
        self.store.create_mod(
            name="DisabledMod",
            staging_path=str(stage_off),
            enabled=False,
            files=[("OffMod.esp", "offmod.esp", len(esp_bytes))],
        )

        app = VaultLinkApp(config_mgr=self.cfg_mgr, store=self.store)
        server, port = create_server(host="127.0.0.1", port=0, app=app, write_runtime_file=False)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{port}"

        try:
            with mock.patch("f04mm.advisor.fetch_nexus_requirements_cached", return_value={"fetched": False}):
                # 1. GET /api/mods/dependencies catches BadMod only
                with urllib.request.urlopen(f"{base}/api/mods/dependencies", timeout=10.0) as resp:
                    rep = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(rep["has_missing"])
                self.assertEqual(rep["affected_mod_count"], 1)
                self.assertEqual(rep["issues"][0]["mod_name"], "BadMod")
                self.assertTrue(rep["issues"][0]["missing_f4se"])
                self.assertEqual(
                    rep["issues"][0]["missing_masters"],
                    [{"plugin": "BadMod.esp", "master": "UninstalledLib.esm"}],
                )

                # 2. POST /api/deploy is blocked with HTTP 409 and does NOT deploy BadMod.esp
                req = urllib.request.Request(
                    f"{base}/api/deploy",
                    data=json.dumps({}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(req, timeout=10.0)
                self.assertEqual(ctx.exception.code, 409)
                err_payload = json.loads(ctx.exception.read().decode("utf-8"))
                self.assertTrue(err_payload["missing_dependencies"])
                self.assertFalse((self.game_dir / "Data" / "BadMod.esp").exists())

                # 3. POST /api/deploy with ignore_missing_dependencies=True proceeds cleanly
                req2 = urllib.request.Request(
                    f"{base}/api/deploy",
                    data=json.dumps({"ignore_missing_dependencies": True}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req2, timeout=10.0) as resp2:
                    self.assertEqual(resp2.status, 200)
                self.assertTrue((self.game_dir / "Data" / "BadMod.esp").exists())
        finally:
            server.shutdown_event.set()
            server.shutdown()
            thread.join(timeout=3.0)
            server.server_close()


    def test_external_reqs_and_single_word_mods_do_not_falsely_block_dependencies(self) -> None:
        # Install a single-word dependency mod from a local Nexus-named archive (without passing nexus_mod_id)
        dep_zip = self.root / "Munitions-66051-1-0.zip"
        with zipfile.ZipFile(dep_zip, "w") as zf:
            zf.writestr("Data/Munitions - An Ammo Expansion.esl", b"TES4" + struct.pack("<IIIII", 0, 0x200, 0, 0, 0))

        # Mock GraphQL returning an external requirement (VC++ Redist) — MUST NOT block install!
        ext_gql = {
            "fetched": True,
            "source": "nexus-graphql-v2",
            "dlc_requirements": [{"name": "Fallout 4", "notes": ""}],
            "nexus_requirements": [
                {
                    "mod_id": None,
                    "domain": "fallout4",
                    "name": "Microsoft Visual C++ Redistributable",
                    "url": "https://learn.microsoft.com/cpp",
                    "notes": "",
                    "external": True,
                }
            ],
        }
        app = VaultLinkApp(config_mgr=self.cfg_mgr, store=self.store)
        with mock.patch("f04mm.advisor.fetch_nexus_requirements", return_value=ext_gql):
            prep = app.prepare_install_session(dep_zip)
            self.assertFalse(prep["dependency_check"]["has_missing"])
            self.assertFalse(prep["dependency_check"]["has_hard_missing"])
            # Must install cleanly without needing ignore_missing_dependencies!
            res = app.commit_install_session(prep["session_id"])
            self.assertEqual(res["mod"]["nexus_mod_id"], 66051)

        # Now another mod requiring Munitions (single-word name!) recognizes it as satisfied!
        req_gql = {
            "fetched": True,
            "source": "nexus-graphql-v2",
            "dlc_requirements": [],
            "nexus_requirements": [
                {
                    "mod_id": 66051,
                    "domain": "fallout4",
                    "name": "Munitions",
                    "url": "https://www.nexusmods.com/fallout4/mods/66051",
                    "notes": "",
                    "external": False,
                }
            ],
        }
        child_zip = self.root / "MyGun-99999-1-0.zip"
        with zipfile.ZipFile(child_zip, "w") as zf:
            zf.writestr("Data/textures/gun.dds", b"DDS")
        with mock.patch("f04mm.advisor.fetch_nexus_requirements", return_value=req_gql):
            prep2 = app.prepare_install_session(child_zip)
            self.assertFalse(prep2["dependency_check"]["has_missing"])


    def test_awkcr_main_file_recommended_over_optional_nextgen_cc_patch(self) -> None:
        mod_info = {
            "mod_id": 6091,
            "domain_name": "fallout4",
            "name": "Armor and Weapon Keywords Community Resource (AWKCR)",
        }
        files = [
            {
                "file_id": 601,
                "name": "Armor and Weapon Keywords Community Resource v9.0.0",
                "file_name": "AWKCR_v9.0.0.7z",
                "category_name": "MAIN",
                "is_primary": False,
                "uploaded_timestamp": 1700000000,
                "version": "9.0.0",
            },
            {
                "file_id": 602,
                "name": "ArmorKeywords - Next Gen CC Bundle patch",
                "file_name": "ArmorKeywords - Next Gen CC Bundle patch.7z",
                "category_name": "OPTIONAL",
                "is_primary": False,
                "uploaded_timestamp": 1720000000,
                "version": "1.0",
            },
            {
                "file_id": 603,
                "name": "ArmorKeywords - Next Gen CC Bundle patch (Main)",
                "file_name": "ArmorKeywords_NG_CC_Patch.7z",
                "category_name": "MAIN",
                "is_primary": False,
                "uploaded_timestamp": 1720000000,
                "version": "1.0",
            },
        ]
        advice = analyze_nexus_mod(mod_info, files, self.cfg, self.store, fetch_requirements_live=False)
        # Main AWKCR archive MUST be #1 pick, NEVER the patch file!
        self.assertEqual(advice["recommended_file"]["file_id"], 601)
        # Optional Next-Gen CC Bundle patch should be surfaced under recommended_extras!
        extra_ids = [e["file_id"] for e in advice["recommended_extras"]]
        self.assertIn(602, extra_ids)


    def test_fomod_unselected_optional_patches_do_not_falsely_block_install(self) -> None:
        # Realistic FOMOD archive (like AWKCR) containing a main .esm plus an optional patch for an uninstalled mod
        sub = b"MAST" + struct.pack("<H", len(b"SomeUninstalledMod.esm\x00")) + b"SomeUninstalledMod.esm\x00"
        patch_esp = b"TES4" + struct.pack("<IIIII", len(sub), 0, 0, 0, 0) + sub
        core_esm = b"TES4" + struct.pack("<IIIII", 0, 0x01, 0, 0, 0)

        fomod_xml = '''<?xml version="1.0" encoding="utf-8"?>
<config>
  <moduleName>AWKCR</moduleName>
  <requiredInstallFiles>
    <folder source="00 Core" destination="" />
  </requiredInstallFiles>
  <installSteps>
    <installStep name="Patches">
      <optionalFileGroups>
        <group name="Optional Patches" type="SelectAny">
          <plugins>
            <plugin name="Patch for SomeUninstalledMod">
              <description>Optional patch</description>
              <files><folder source="01 Optional" destination="" /></files>
              <typeDescriptor><type name="Optional"/></typeDescriptor>
            </plugin>
          </plugins>
        </group>
      </optionalFileGroups>
    </installStep>
  </installSteps>
</config>'''

        archive = self.root / "AWKCR-6091-8-6-0.zip"
        with zipfile.ZipFile(archive, "w") as zf:
            zf.writestr("fomod/ModuleConfig.xml", fomod_xml)
            zf.writestr("00 Core/ArmorKeywords.esm", core_esm)
            zf.writestr("01 Optional/OptionalPatch.esp", patch_esp)

        app = VaultLinkApp(config_mgr=self.cfg_mgr, store=self.store)
        with mock.patch("f04mm.advisor.fetch_nexus_requirements", return_value={"fetched": False, "nexus_requirements": [], "dlc_requirements": []}):
            prep = app.prepare_install_session(archive)

        self.assertEqual(prep["status"], "fomod_required")
        # Unselected optional patch inside the FOMOD MUST NOT block installing AWKCR!
        self.assertFalse(prep["dependency_check"]["has_hard_missing"])
        res = app.commit_install_session(prep["session_id"], fomod_selections={"0:0": []})
        self.assertEqual(res["status"], "installed")


if __name__ == "__main__":
    unittest.main()
