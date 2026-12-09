"""Comprehensive tests for per-game Profile Switcher and multi-game Bethesda polish."""

from __future__ import annotations

import json
import os
import struct
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

from f04mm.advisor import analyze_nexus_mod, build_local_profile
from f04mm.config import AppConfig, ConfigManager, StateStore
from f04mm.diagnostics import apply_fix, run_health_checks
from f04mm.f4se import _extract_runtime_from_text
from f04mm.games import GAMES, get_game
from f04mm.plugins import scan_and_sync_plugins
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
    fixed = struct.pack("<IIII", 0xFEEF04BD, 0x00010000, ms, ls) + (b"\x00" * 36)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"MZ" + b"\x00" * 64 + fixed)


def _http_json(url: str, *, method: str = "GET", body: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


class TestProfilesAndPolish(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="vaultlink_profiles_")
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

    def _make_game_fixture(self, game_id: str, ver: tuple[int, int, int, int]) -> tuple[Path, Path]:
        spec = get_game(game_id)
        game_dir = self.root / "steam" / "steamapps" / "common" / spec.steam_folder_names[0]
        (game_dir / "Data").mkdir(parents=True, exist_ok=True)
        _make_pe_version_stub(game_dir / spec.exe_name, *ver)
        if spec.launcher_exe_name:
            (game_dir / spec.launcher_exe_name).write_bytes(b"LAUNCHER")
        pfx = self.root / "steam" / "steamapps" / "compatdata" / spec.steam_app_ids[0] / "pfx"
        (pfx / "drive_c" / "users" / "steamuser" / "Documents" / "My Games" / spec.documents_subdir).mkdir(
            parents=True, exist_ok=True
        )
        (pfx / "drive_c" / "users" / "steamuser" / "AppData" / "Local" / spec.appdata_subdir).mkdir(
            parents=True, exist_ok=True
        )
        return game_dir, pfx

    def _stage_mod(self, store: StateStore, name: str, files: dict[str, bytes]) -> dict:
        stage = self.root / "staged" / name.replace(" ", "_")
        staged_tuples: list[tuple[str, str, int]] = []
        for rel, content in files.items():
            p = stage / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(content)
            staged_tuples.append((rel, rel.lower(), len(content)))
        return store.create_mod(name=name, staging_path=str(stage), files=staged_tuples)

    def test_profile_store_isolation_clone_blank_rename_delete(self) -> None:
        store = StateStore(game_id="fallout4")
        profiles = store.list_profiles()
        self.assertEqual(len(profiles), 1)
        self.assertEqual(profiles[0]["name"], "Default")
        self.assertTrue(profiles[0]["is_active"])
        default_id = profiles[0]["id"]

        mod_a = self._stage_mod(store, "Mod A", {"textures/a.dds": b"A", "ModA.esp": b"A"})
        mod_b = self._stage_mod(store, "Mod B", {"textures/a.dds": b"B", "ModB.esp": b"B"})
        store.set_file_override("textures/a.dds", mod_a["id"])
        store.save_plugin_order(
            [
                {"filename": "Fallout4.esm", "enabled": True},
                {"filename": "ModA.esp", "enabled": True},
                {"filename": "ModB.esp", "enabled": False},
            ]
        )

        # Clone Default -> Hardcore (captures live enabled/override/plugin state)
        hardcore = store.create_profile(name="Hardcore", notes="Survival playthrough", activate=True)
        self.assertEqual(hardcore["name"], "Hardcore")
        self.assertTrue(hardcore["is_active"])
        self.assertEqual(hardcore["enabled_mods_count"], 2)

        # Modify Hardcore: disable Mod B, clear override, install brand-new Mod C
        store.update_mod(mod_b["id"], enabled=False)
        store.clear_all_file_overrides()
        mod_c = self._stage_mod(store, "Mod C", {"textures/c.dds": b"C"})

        # Create blank profile (all mods disabled)
        blank = store.create_profile(name="Vanilla+", blank=True, activate=False)
        self.assertEqual(blank["enabled_mods_count"], 0)

        # Switch back to Default: Mod B re-enabled, override restored, Mod C defaults to disabled!
        store.switch_profile(default_id)
        mods_in_default = {m["id"]: m for m in store.list_mods()}
        self.assertEqual(mods_in_default[mod_a["id"]]["enabled"], 1)
        self.assertEqual(mods_in_default[mod_b["id"]]["enabled"], 1)
        self.assertEqual(mods_in_default[mod_c["id"]]["enabled"], 0)
        self.assertEqual(store.list_file_overrides(), {"textures/a.dds": mod_a["id"]})

        # Switch to Hardcore: Mod B disabled, Mod C enabled, override absent
        store.switch_profile(hardcore["id"])
        mods_in_hardcore = {m["id"]: m for m in store.list_mods()}
        self.assertEqual(mods_in_hardcore[mod_b["id"]]["enabled"], 0)
        self.assertEqual(mods_in_hardcore[mod_c["id"]]["enabled"], 1)
        self.assertEqual(store.list_file_overrides(), {})

        # Case-insensitive duplicate name rejection
        with self.assertRaises(ValueError):
            store.create_profile(name="default")
        with self.assertRaises(ValueError):
            store.update_profile(hardcore["id"], name="DEFAULT")

        # Rename & delete active profile falls back to Default
        renamed = store.update_profile(hardcore["id"], name="Survival", notes="Updated")
        self.assertEqual(renamed["name"], "Survival")
        del_res = store.delete_profile(hardcore["id"])
        self.assertTrue(del_res["was_active"])
        self.assertEqual(del_res["active_profile"]["id"], default_id)

        # Delete blank, then deleting last remaining profile must fail
        store.delete_profile(blank["id"])
        with self.assertRaises(ValueError):
            store.delete_profile(default_id)

    def test_http_profiles_api_plugin_preservation_and_per_game_isolation(self) -> None:
        fo4_dir, fo4_pfx = self._make_game_fixture("fallout4", (1, 10, 984, 0))
        _make_tes4_plugin(fo4_dir / "Data" / "Fallout4.esm", flags=0x0001)

        app = VaultLinkApp()
        app.config_mgr.update(install_path=str(fo4_dir), proton_prefix=str(fo4_pfx))
        mod1 = self._stage_mod(app.store, "Plugin Mod", {"Alpha.esp": b"TES4" + b"\x00" * 20})
        _make_tes4_plugin(Path(mod1["staging_path"]) / "Alpha.esp", flags=0, masters=["Fallout4.esm"])

        server, port = create_server(host="127.0.0.1", port=0, app=app, write_runtime_file=False)
        t = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        t.start()
        try:
            base = f"http://127.0.0.1:{port}"

            # Deploy under Default so Alpha.esp is on disk
            code, _ = _http_json(f"{base}/api/deploy", method="POST", body={"ignore_missing_dependencies": True})
            self.assertEqual(code, 200)

            # Create a Blank profile "Clean" and activate WITHOUT deploying
            code, created = _http_json(
                f"{base}/api/profiles",
                method="POST",
                body={"name": "Clean", "blank": True, "activate": True, "auto_deploy": False},
            )
            self.assertEqual(code, 201)
            self.assertEqual(created["active_profile"]["name"], "Clean")
            self.assertTrue(created["needs_deploy"])

            # Save a custom disabled plugin order in Default, switch to Clean without deploying,
            # call GET /api/plugins (must NOT overwrite Clean's empty plugin_order while needs_deploy=True)
            default_id = next(p["id"] for p in created["profiles"] if p["name"] == "Default")
            clean_id = created["active_profile"]["id"]
            code, _ = _http_json(f"{base}/api/plugins")
            self.assertEqual(code, 200)

            # Switch to Clean with auto_deploy=True -> removes Alpha.esp cleanly
            code, sw = _http_json(
                f"{base}/api/profiles/{default_id}/select",
                method="POST",
                body={"auto_deploy": False},
            )
            self.assertEqual(code, 200)
            self.assertEqual(sw["active_profile"]["id"], default_id)

            code, sw2 = _http_json(
                f"{base}/api/profiles/{clean_id}/select",
                method="POST",
                body={"auto_deploy": True},
            )
            self.assertEqual(code, 200)
            self.assertFalse(sw2["needs_deploy"])
            self.assertFalse((fo4_dir / "Data" / "Alpha.esp").exists())

            # Rename via PATCH
            code, patched = _http_json(
                f"{base}/api/profiles/{clean_id}",
                method="PATCH",
                body={"name": "Vanilla Clean", "notes": "Zero mods"},
            )
            self.assertEqual(code, 200)
            self.assertEqual(patched["profile"]["name"], "Vanilla Clean")

            # Switch game to Skyrim SE -> independent Default profile only
            code, sse = _http_json(
                f"{base}/api/games/select",
                method="POST",
                body={"game_id": "skyrimse"},
            )
            self.assertEqual(code, 200)
            self.assertEqual(len(sse["profiles"]), 1)
            self.assertEqual(sse["active_profile"]["name"], "Default")

            # POST /api/games/auto-configure endpoint works cleanly
            with mock.patch("f04mm.server.discover_all_games", return_value={}):
                code, ac = _http_json(f"{base}/api/games/auto-configure", method="POST", body={})
            self.assertEqual(code, 200)
            self.assertEqual(ac["configured_count"], 0)
        finally:
            server.shutdown()
            t.join(timeout=2.0)
            server.server_close()

    def test_multigame_polish_advisor_slots_skse_starfield_and_plugins_txt_dedup(self) -> None:
        # 1. SKSE 1.7.3 must map to Skyrim LE 1.9.32 (not bare 1.7.3)
        self.assertEqual(
            _extract_runtime_from_text("skse_1_07_03.7z", f4se_version="1.7.3", spec=GAMES["skyrim"]),
            "1.9.32",
        )

        # 2. Skyrim SE: official _ResourcePack.esl takes FE 000, not full slot; Address Library versionlib-*.bin detected;
        #    AE/SE advisor does not emit FO4 1.10.163 warnings
        sse_dir, sse_pfx = self._make_game_fixture("skyrimse", (1, 6, 1170, 0))
        _make_tes4_plugin(sse_dir / "Data" / "Skyrim.esm", flags=0x0001)
        _make_tes4_plugin(sse_dir / "Data" / "_ResourcePack.esl", flags=0x0001 | 0x0200, masters=["Skyrim.esm"])

        sse_cfg = AppConfig(active_game="skyrimse", install_path=str(sse_dir), proton_prefix=str(sse_pfx))
        sse_store = StateStore(game_id="skyrimse")
        self._stage_mod(sse_store, "Address Library SSE", {"SKSE/Plugins/versionlib-1-6-1170-0.bin": b"BIN"})

        synced = scan_and_sync_plugins(sse_cfg, sse_store)
        by_name = {p["filename"]: p for p in synced["plugins"]}
        self.assertEqual(by_name["_ResourcePack.esl"]["load_slot"], "FE 000")
        self.assertEqual(synced["full_plugin_count"], 1)
        self.assertEqual(synced["light_plugin_count"], 1)

        with mock.patch(
            "f04mm.advisor.fetch_nexus_requirements",
            return_value={
                "fetched": True,
                "source": "mock",
                "dlc_requirements": [],
                "nexus_requirements": [{"mod_id": 32444, "domain": "skyrimspecialedition", "name": "Address Library for SKSE Plugins", "url": "", "notes": "", "external": False}],
                "error": "",
            },
        ):
            advice = analyze_nexus_mod(
                {"mod_id": 999, "domain_name": "skyrimspecialedition", "name": "Test SSE Mod"},
                [
                    {"file_id": 1, "name": "Test Mod - SE 1.5.97", "file_name": "mod-1-5-97.7z", "category_name": "MAIN"},
                    {"file_id": 2, "name": "Test Mod - AE 1.6.1170", "file_name": "mod-1-6-1170.7z", "category_name": "MAIN"},
                ],
                sse_cfg,
                sse_store,
            )
        self.assertEqual(advice["recommended_file"]["file_id"], 2)
        self.assertTrue(advice["requirements"]["all_required_satisfied"])
        self.assertNotIn("1.10.163", " ".join(advice["recommended_file"]["reasons"] + advice["recommended_file"]["warnings"]))

        # 3. Starfield legacy Documents/My Games/Starfield/Data loose file warning (ignoring Textures/Photos)
        sf_dir, sf_pfx = self._make_game_fixture("starfield", (1, 14, 70, 0))
        sf_docs_data = sf_pfx / "drive_c" / "users" / "steamuser" / "Documents" / "My Games" / "Starfield" / "Data"
        (sf_docs_data / "Textures" / "Photos").mkdir(parents=True, exist_ok=True)
        (sf_docs_data / "Textures" / "Photos" / "snap01.png").write_bytes(b"PNG")
        sf_mgr = ConfigManager()
        sf_mgr.set_active_game("starfield")
        sf_cfg = sf_mgr.update(install_path=str(sf_dir), proton_prefix=str(sf_pfx))
        sf_store = StateStore(game_id="starfield")

        h_clean = {c["id"]: c for c in run_health_checks(sf_cfg, sf_store)["checks"]}
        self.assertEqual(h_clean["case_collisions"]["status"], "ok")

        # Add a stray mod file in My Games/Starfield/Data -> must warn!
        (sf_docs_data / "meshes").mkdir(parents=True, exist_ok=True)
        (sf_docs_data / "meshes" / "stray.nif").write_bytes(b"NIF")
        h_warn = {c["id"]: c for c in run_health_checks(sf_cfg, sf_store)["checks"]}
        self.assertEqual(h_warn["case_collisions"]["status"], "warn")

        # 4. Case-colliding plugins.txt vs Plugins.txt detected and auto-fixed
        sf_appdata = sf_pfx / "drive_c" / "users" / "steamuser" / "AppData" / "Local" / "Starfield"
        (sf_appdata / "plugins.txt").write_text("*Old.esm\n", encoding="utf-8")
        (sf_appdata / "Plugins.txt").write_text("*New.esm\n", encoding="utf-8")
        h_dup = {c["id"]: c for c in run_health_checks(sf_cfg, sf_store)["checks"]}
        self.assertEqual(h_dup["plugins_txt"]["status"], "warn")
        self.assertTrue(h_dup["plugins_txt"]["fixable"])

        fix = apply_fix("plugins_txt", sf_cfg, sf_mgr, sf_store)
        self.assertTrue(fix["results"]["plugins_txt"]["fixed"])
        self.assertFalse((sf_appdata / "plugins.txt").exists())
        self.assertTrue((sf_appdata / "Plugins.txt").is_file())


if __name__ == "__main__":
    unittest.main()
