"""Comprehensive tests for multi-game Bethesda polish and auto-configuration."""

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
from f04mm.deployer import deploy_mods, detect_unmanaged_data_plugins
from f04mm.diagnostics import (
    BSA_REDIRECTION_FILENAME,
    apply_fix,
    get_display_settings,
    read_ini_values,
    run_health_checks,
    save_display_settings,
)
from f04mm.f4se import _extract_runtime_from_text, parse_silverlock_html
from f04mm.games import GAMES, get_game
from f04mm.paths import is_pe_large_address_aware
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


def _make_pe_version_stub(
    path: Path,
    major: int,
    minor: int,
    build: int,
    rev: int = 0,
    *,
    large_address_aware: bool | None = None,
) -> None:
    ms = ((major & 0xFFFF) << 16) | (minor & 0xFFFF)
    ls = ((build & 0xFFFF) << 16) | (rev & 0xFFFF)
    fixed = struct.pack("<IIII", 0xFEEF04BD, 0x00010000, ms, ls) + (b"\x00" * 36)
    path.parent.mkdir(parents=True, exist_ok=True)
    if large_address_aware is None:
        path.write_bytes(b"MZ" + b"\x00" * 64 + fixed)
        return
    # Minimal valid DOS + PE COFF header with configurable IMAGE_FILE_LARGE_ADDRESS_AWARE (0x0020)
    dos = bytearray(64)
    dos[0:2] = b"MZ"
    struct.pack_into("<I", dos, 60, 64)
    characteristics = 0x0102 | (0x0020 if large_address_aware else 0)
    pe = b"PE\x00\x00" + struct.pack("<HHIIIHH", 0x014C, 1, 0, 0, 0, 0, characteristics)
    path.write_bytes(bytes(dos) + pe + fixed)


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

    def test_http_auto_configure_games_and_per_game_isolation(self) -> None:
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

            # Deploy under Fallout 4 so Alpha.esp is on disk
            code, _ = _http_json(f"{base}/api/deploy", method="POST", body={"ignore_missing_dependencies": True})
            self.assertEqual(code, 200)
            self.assertTrue((fo4_dir / "Data" / "Alpha.esp").exists())

            # Switch game to Skyrim SE -> isolated mod store without touching Fallout 4 mods
            code, sse = _http_json(
                f"{base}/api/games/select",
                method="POST",
                body={"game_id": "skyrimse"},
            )
            self.assertEqual(code, 200)
            self.assertEqual(sse["active_game"], "skyrimse")
            self.assertEqual(sse["mods_count"], 0)
            self.assertNotIn("profiles", sse)
            self.assertTrue((fo4_dir / "Data" / "Alpha.esp").exists())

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

        # Add a stray mod file in My Games/Starfield/Data -> must warn and be safely fixable!
        (sf_docs_data / "meshes").mkdir(parents=True, exist_ok=True)
        (sf_docs_data / "meshes" / "stray.nif").write_bytes(b"NIF")
        h_warn = {c["id"]: c for c in run_health_checks(sf_cfg, sf_store)["checks"]}
        self.assertEqual(h_warn["case_collisions"]["status"], "warn")
        self.assertTrue(h_warn["case_collisions"]["fixable"])

        # Applying case_collisions fix moves stray.nif into backup while preserving Photos!
        sf_fix = apply_fix("case_collisions", sf_cfg, sf_mgr, sf_store)
        self.assertTrue(sf_fix["results"]["case_collisions"]["fixed"])
        self.assertFalse((sf_docs_data / "meshes" / "stray.nif").exists())
        self.assertTrue((sf_docs_data / "Textures" / "Photos" / "snap01.png").is_file())
        h_fixed = {c["id"]: c for c in sf_fix["health"]["checks"]}
        self.assertEqual(h_fixed["case_collisions"]["status"], "ok")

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

    def test_complete_fnv_fo3_skyrim_starfield_diagnostics_bsa_4gb_and_display(self) -> None:
        mgr = ConfigManager()

        # 1. Fallout: New Vegas — 4GB LAA detection, 1-click BSA Redirection, copy-mode timestamp deploy, TTW advisor
        fnv_dir, fnv_pfx = self._make_game_fixture("newvegas", (1, 4, 0, 525))
        _make_pe_version_stub(fnv_dir / "FalloutNV.exe", 1, 4, 0, 525, large_address_aware=False)
        self.assertFalse(is_pe_large_address_aware(fnv_dir / "FalloutNV.exe"))

        mgr.set_active_game("newvegas")
        fnv_cfg = mgr.update(install_path=str(fnv_dir), proton_prefix=str(fnv_pfx), deploy_method="copy")
        fnv_store = StateStore(game_id="newvegas")

        h_fnv = {c["id"]: c for c in run_health_checks(fnv_cfg, fnv_store)["checks"]}
        self.assertEqual(h_fnv["game_tuning"]["status"], "warn")  # Unpatched 2GB exe
        self.assertEqual(h_fnv["custom_ini"]["status"], "error")

        # 1-click BSA Redirection creates valid 36-byte v104 BSA and patches Fallout.ini + FalloutCustom.ini
        fnv_docs = fnv_pfx / "drive_c" / "users" / "steamuser" / "Documents" / "My Games" / "FalloutNV"
        (fnv_docs / "FalloutCustom.ini").write_text("[General]\n", encoding="utf-8")
        fix_fnv = apply_fix("custom_ini", fnv_cfg, mgr, fnv_store)
        bsa_file = fnv_dir / "Data" / BSA_REDIRECTION_FILENAME
        self.assertTrue(bsa_file.is_file())
        self.assertEqual(len(bsa_file.read_bytes()), 36)
        self.assertTrue(bsa_file.read_bytes().startswith(b"BSA\x00"))
        ini_vals = read_ini_values(fnv_docs / "Fallout.ini")
        self.assertEqual(ini_vals["archive"]["binvalidateolderfiles"], "1")
        self.assertTrue(ini_vals["archive"]["sarchivelist"].startswith(BSA_REDIRECTION_FILENAME))
        self.assertEqual(ini_vals["general"]["bloadfacegenheadegtfiles"], "1")
        self.assertEqual(
            read_ini_values(fnv_docs / "FalloutCustom.ini")["archive"]["binvalidateolderfiles"], "1"
        )
        self.assertEqual(
            {c["id"]: c for c in fix_fnv["health"]["checks"]}["custom_ini"]["status"], "ok"
        )

        # Patch FalloutNV.exe with LAA -> game_tuning becomes ok
        _make_pe_version_stub(fnv_dir / "FalloutNV.exe", 1, 4, 0, 525, large_address_aware=True)
        self.assertTrue(is_pe_large_address_aware(fnv_dir / "FalloutNV.exe"))
        self.assertEqual(
            {c["id"]: c for c in run_health_checks(fnv_cfg, fnv_store)["checks"]}["game_tuning"]["status"],
            "ok",
        )

        # Copy-mode deploy on FNV stays intact on second deploy even after mtime timestamp rewrite
        _make_tes4_plugin(fnv_dir / "Data" / "FalloutNV.esm", flags=0x0001)
        m_fnv = self._stage_mod(fnv_store, "FNV Mod", {"Sample.esp": b"TES4" + b"\x00" * 20})
        _make_tes4_plugin(Path(m_fnv["staging_path"]) / "Sample.esp", flags=0, masters=["FalloutNV.esm"])
        d1 = deploy_mods(fnv_cfg, fnv_store)
        self.assertEqual(d1["deployed_count"], 1)
        d2 = deploy_mods(fnv_cfg, fnv_store)
        self.assertEqual(d2["removed_count"], 0)  # Kept intact, not needlessly re-copied!

        # 2. Fallout 3 — Multi-core freeze fix (bUseThreadedAI=1, iNumHWThreads=2) & BSA Redirection
        fo3_dir, fo3_pfx = self._make_game_fixture("fallout3", (1, 7, 0, 3))
        _make_pe_version_stub(fo3_dir / "Fallout3.exe", 1, 7, 0, 3, large_address_aware=True)
        mgr.set_active_game("fallout3")
        fo3_cfg = mgr.update(install_path=str(fo3_dir), proton_prefix=str(fo3_pfx))
        fo3_store = StateStore(game_id="fallout3")
        h_fo3 = {c["id"]: c for c in run_health_checks(fo3_cfg, fo3_store)["checks"]}
        self.assertEqual(h_fo3["game_tuning"]["status"], "warn")
        self.assertTrue(h_fo3["game_tuning"]["fixable"])
        fix_fo3 = apply_fix("game_tuning", fo3_cfg, mgr, fo3_store)
        self.assertEqual(
            {c["id"]: c for c in fix_fo3["health"]["checks"]}["game_tuning"]["status"], "ok"
        )
        fo3_ini = read_ini_values(
            fo3_pfx / "drive_c" / "users" / "steamuser" / "Documents" / "My Games" / "Fallout3" / "Fallout.ini"
        )
        self.assertEqual(fo3_ini["general"]["busethreadedai"], "1")
        self.assertEqual(fo3_ini["general"]["inumhwthreads"], "2")

        # 3. Skyrim LE — SKSE.ini memory patch check & 1-click auto-fix
        sle_dir, sle_pfx = self._make_game_fixture("skyrim", (1, 9, 32, 0))
        mgr.set_active_game("skyrim")
        sle_cfg = mgr.update(install_path=str(sle_dir), proton_prefix=str(sle_pfx))
        sle_store = StateStore(game_id="skyrim")
        h_sle = {c["id"]: c for c in run_health_checks(sle_cfg, sle_store)["checks"]}
        self.assertEqual(h_sle["game_tuning"]["status"], "warn")
        self.assertTrue(h_sle["game_tuning"]["fixable"])
        fix_sle = apply_fix("game_tuning", sle_cfg, mgr, sle_store)
        self.assertEqual(
            {c["id"]: c for c in fix_sle["health"]["checks"]}["game_tuning"]["status"], "ok"
        )
        skse_ini_vals = read_ini_values(sle_dir / "Data" / "SKSE" / "SKSE.ini")
        self.assertEqual(skse_ini_vals["memory"]["defaultheapinitialallocmb"], "768")
        self.assertEqual(skse_ini_vals["general"]["clearinvalidregistrations"], "1")

        # Skyrim SE GOG silverlock archive link parsing
        gog_html = '<a href="download/skse64_2_02_06_gog.7z">GOG build 1.6.1179</a>'
        gog_rels = parse_silverlock_html(gog_html, "https://skse.silverlock.org/", game_id="skyrimse")
        self.assertEqual(len(gog_rels), 1)
        self.assertEqual(gog_rels[0]["archive_name"], "skse64_2_02_06_gog.7z")

        # 4. Starfield — Display Settings (bEnableVSync + Borderless Fullscreen) & Runtime Advisor
        sf_dir, sf_pfx = self._make_game_fixture("starfield", (1, 14, 70, 0))
        mgr.set_active_game("starfield")
        sf_cfg = mgr.update(install_path=str(sf_dir), proton_prefix=str(sf_pfx))
        sf_store = StateStore(game_id="starfield")

        saved_disp = save_display_settings(sf_cfg, width=2560, height=1440, mode="borderless", vsync=False)
        self.assertEqual(saved_disp["vsync_key"], "bEnableVSync")
        self.assertEqual(saved_disp["mode"], "borderless")
        self.assertFalse(saved_disp["vsync"])
        sf_prefs = read_ini_values(
            sf_pfx / "drive_c" / "users" / "steamuser" / "Documents" / "My Games" / "Starfield" / "StarfieldPrefs.ini"
        )
        self.assertEqual(sf_prefs["display"]["bfull screen"], "1")
        self.assertEqual(sf_prefs["display"]["bborderless"], "1")
        self.assertEqual(sf_prefs["display"]["benablevsync"], "0")
        self.assertNotIn("ipresentinterval", sf_prefs["display"])

        # Starfield runtime advisor picks 1.14.70 build over 1.12.30 build
        with mock.patch("f04mm.advisor.fetch_nexus_requirements", return_value={"fetched": False, "dlc_requirements": [], "nexus_requirements": []}):
            sf_adv = analyze_nexus_mod(
                {"mod_id": 500, "domain_name": "starfield", "name": "Starfield SFSE Plugin"},
                [
                    {"file_id": 10, "name": "Plugin for 1.12.30", "file_name": "p_1_12_30.zip", "category_name": "MAIN"},
                    {"file_id": 11, "name": "Plugin for 1.14.70", "file_name": "p_1_14_70.zip", "category_name": "MAIN"},
                ],
                sf_cfg,
                sf_store,
            )
        self.assertEqual(sf_adv["recommended_file"]["file_id"], 11)


if __name__ == "__main__":
    unittest.main()
