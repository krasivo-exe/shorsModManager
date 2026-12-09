"""Unit & HTTP integration tests for f04mm.nexus, f04mm.server, and f04mm.py CLI."""

from __future__ import annotations

import io
import json
import os
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from email.message import Message
from pathlib import Path
from unittest import mock

from f04mm.config import ConfigManager, StateStore
from f04mm.nexus import NexusAPIError, NexusClient, parse_nexus_input, sanitize_request_url
from f04mm.server import VaultLinkApp, create_server


def _build_tes4_plugin(flags: int = 0, masters: list[str] | None = None) -> bytes:
    payload = bytearray()
    for master in masters or []:
        raw = master.encode("utf-8") + b"\x00"
        payload += b"MAST" + struct.pack("<H", len(raw)) + raw
        payload += b"DATA" + struct.pack("<H", 8) + (b"\x00" * 8)
    header = b"TES4" + struct.pack("<IIIII", len(payload), flags, 0, 0, 0)
    return header + bytes(payload)


def _make_pe_stub(major: int, minor: int, build: int, rev: int) -> bytes:
    ms = ((major & 0xFFFF) << 16) | (minor & 0xFFFF)
    ls = ((build & 0xFFFF) << 16) | (rev & 0xFFFF)
    fixed = struct.pack(
        "<IIIIIIIIIIIII",
        0xFEEF04BD,
        0x00010000,
        ms,
        ls,
        ms,
        ls,
        0x3F,
        0,
        0x40004,
        1,
        0,
        0,
        0,
    )
    return b"MZ" + (b"\x00" * 64) + fixed + (b"\x00" * 16)


class _FakeHTTPResponse:
    def __init__(self, body: bytes, headers: dict[str, str], status: int = 200) -> None:
        self._body = body
        self.status = status
        msg = Message()
        for k, v in headers.items():
            msg[k] = v
        self.headers = msg

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> _FakeHTTPResponse:
        return self

    def __exit__(self, *args: object) -> None:
        return None


class TestNexusUnit(unittest.TestCase):
    def test_sanitize_request_url_encodes_spaces_without_double_encoding(self) -> None:
        raw = (
            "https://cf-files.nexusmods.com/cdn/1151/10484/"
            "Crossbows of the Commonwealth 1.4-10484-1-4.7z"
            "?expires=1796804462&md5=0jhoz09HulhGZ_FBbuFTXw&user_id=30455850"
        )
        safe = sanitize_request_url(raw)
        self.assertNotIn(" ", safe)
        self.assertIn("Crossbows%20of%20the%20Commonwealth%201.4-10484-1-4.7z", safe)
        self.assertIn("?expires=1796804462&md5=0jhoz09HulhGZ_FBbuFTXw&user_id=30455850", safe)
        # Idempotent: already-encoded URL is not double-encoded
        self.assertEqual(sanitize_request_url(safe), safe)

    def test_delete_failed_download_preserves_completed_archive_with_same_path(self) -> None:
        from f04mm.config import ConfigManager, StateStore
        from f04mm.nexus import DownloadManager

        with tempfile.TemporaryDirectory() as tmp:
            root_d = Path(tmp)
            cfg_mgr = ConfigManager(root_d / "config.json")
            cfg_mgr.update(downloads_dir=str(root_d / "dl"))
            store = StateStore(root_d / "state.db")
            dm = DownloadManager(cfg_mgr, store)

            archive = root_d / "dl" / "Crossbows of the Commonwealth 1.4-10484-1-4.7z"
            archive.parent.mkdir(parents=True, exist_ok=True)
            archive.write_bytes(b"REAL_7Z_CONTENT")

            store.upsert_download(
                {
                    "id": "old_failed",
                    "mod_name": "Crossbows",
                    "file_name": archive.name,
                    "dest_path": str(archive),
                    "status": "failed",
                    "error": "old error",
                }
            )
            store.upsert_download(
                {
                    "id": "new_completed",
                    "mod_name": "Crossbows",
                    "file_name": archive.name,
                    "dest_path": str(archive),
                    "status": "completed",
                    "bytes_downloaded": 15,
                    "total_bytes": 15,
                }
            )

            # Removing the old failed record even with delete_file=True MUST NOT delete the completed file!
            self.assertTrue(dm.delete_download("old_failed", delete_file=True))
            self.assertTrue(archive.is_file())
            listed = dm.list_downloads()
            self.assertEqual(len(listed), 1)
            self.assertTrue(listed[0]["file_exists"])

    def test_parse_nexus_input_variants(self) -> None:
        nxm = parse_nexus_input(
            "nxm://fallout4/mods/4598/files/12345?key=secretKey&expires=1700000000&user_id=77"
        )
        self.assertEqual(nxm["type"], "nxm")
        self.assertEqual(nxm["domain"], "fallout4")
        self.assertEqual(nxm["mod_id"], 4598)
        self.assertEqual(nxm["file_id"], 12345)
        self.assertEqual(nxm["key"], "secretKey")
        self.assertEqual(nxm["expires"], "1700000000")
        self.assertEqual(nxm["user_id"], "77")

        url_plain = parse_nexus_input("https://www.nexusmods.com/fallout4/mods/4598")
        self.assertEqual(url_plain["type"], "mod_url")
        self.assertEqual(url_plain["domain"], "fallout4")
        self.assertEqual(url_plain["mod_id"], 4598)
        self.assertIsNone(url_plain["file_id"])

        url_fid = parse_nexus_input(
            "https://www.nexusmods.com/fallout4/mods/4598?tab=files&file_id=98765"
        )
        self.assertEqual(url_fid["type"], "mod_url")
        self.assertEqual(url_fid["mod_id"], 4598)
        self.assertEqual(url_fid["file_id"], 98765)

        num = parse_nexus_input("4598")
        self.assertEqual(num["type"], "mod_id")
        self.assertEqual(num["domain"], "fallout4")
        self.assertEqual(num["mod_id"], 4598)

        for bad in ("", "   ", "0", "https://example.com/fallout4/mods/1", "not-a-nexus-link"):
            with self.assertRaises(ValueError):
                parse_nexus_input(bad)

    def test_nexus_client_rate_limits_and_403_premium(self) -> None:
        client = NexusClient(api_key="test-key-123456")

        fake_resp = _FakeHTTPResponse(
            body=json.dumps({"name": "SoleSurvivor", "is_premium": False}).encode("utf-8"),
            headers={
                "x-rl-daily-limit": "2500",
                "x-rl-daily-remaining": "2499",
                "x-rl-hourly-limit": "100",
                "x-rl-hourly-remaining": "99",
                "x-rl-daily-reset": "2026-12-10T00:00:00+00:00",
                "x-rl-hourly-reset": "2026-12-09T03:00:00+00:00",
            },
        )
        with mock.patch("urllib.request.urlopen", return_value=fake_resp):
            user = client.validate_key()
            self.assertEqual(user["name"], "SoleSurvivor")

        rl = client.get_rate_limits()
        self.assertEqual(rl["daily_limit"], 2500)
        self.assertEqual(rl["daily_remaining"], 2499)
        self.assertEqual(rl["hourly_limit"], 100)
        self.assertEqual(rl["hourly_remaining"], 99)

        # HTTP 403 without key/expires => is_premium_required=True
        err_headers = Message()
        err_headers["x-rl-hourly-remaining"] = "98"
        http_403 = urllib.error.HTTPError(
            url="https://api.nexusmods.com/v1/games/fallout4/mods/4598/files/1/download_link.json",
            code=403,
            msg="Forbidden",
            hdrs=err_headers,
            fp=io.BytesIO(b'{"message": "You don\'t have permission to get download links from the API without visiting nexusmods.com - this is for premium users only."}'),
        )
        with mock.patch("urllib.request.urlopen", side_effect=http_403):
            with self.assertRaises(NexusAPIError) as ctx:
                client.get_download_links(4598, 1)
            self.assertEqual(ctx.exception.status_code, 403)
            self.assertTrue(ctx.exception.is_premium_required)
        http_403.close()
        self.assertEqual(client.get_rate_limits()["hourly_remaining"], 98)

        # HTTP 403 WITH key & expires => expired NXM link (is_premium_required=False)
        http_403_nxm = urllib.error.HTTPError(
            url="https://api.nexusmods.com/v1/games/fallout4/mods/4598/files/1/download_link.json",
            code=403,
            msg="Forbidden",
            hdrs=Message(),
            fp=io.BytesIO(b'{"message": "Expired key"}'),
        )
        with mock.patch("urllib.request.urlopen", side_effect=http_403_nxm):
            with self.assertRaises(NexusAPIError) as ctx2:
                client.get_download_links(4598, 1, key="old", expires="123")
            self.assertEqual(ctx2.exception.status_code, 403)
            self.assertFalse(ctx2.exception.is_premium_required)
        http_403_nxm.close()


class TestVaultLinkServerIntegration(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="f04mm_test_srv_")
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

        # Mock Fallout 4 installation & Proton prefix
        self.fo4_dir = self.root / "Fallout 4"
        self.data_dir = self.fo4_dir / "Data"
        (self.data_dir / "Textures").mkdir(parents=True)
        (self.fo4_dir / "Fallout4.exe").write_bytes(_make_pe_stub(1, 10, 163, 0))
        (self.data_dir / "Fallout4.esm").write_bytes(_build_tes4_plugin(flags=0x1))
        (self.data_dir / "Textures" / "vanilla.dds").write_bytes(b"VANILLA")

        self.pfx = self.root / "pfx"
        (self.pfx / "drive_c" / "users" / "steamuser").mkdir(parents=True)

        self.app = VaultLinkApp(
            config_mgr=ConfigManager(),
            store=StateStore(),
            launcher_script=Path(__file__).resolve().parent.parent / "f04mm.py",
        )
        self.server, self.port = create_server(
            host="127.0.0.1",
            port=0,
            app=self.app,
            write_runtime_file=False,
        )
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self._thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self._thread.join(timeout=5.0)
        self._env_patch.stop()
        self._tmp.cleanup()

    def _req(
        self,
        method: str,
        path: str,
        *,
        json_body: dict | None = None,
        raw_body: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        hdrs = dict(headers or {})
        data: bytes | None = raw_body
        if json_body is not None:
            data = json.dumps(json_body).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
        req = urllib.request.Request(f"{self.base_url}{path}", data=data, headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(req, timeout=10.0) as resp:
                return resp.status, dict(resp.headers.items()), resp.read()
        except urllib.error.HTTPError as exc:
            try:
                return exc.code, dict(exc.headers.items()), exc.read()
            finally:
                exc.close()

    def _json(
        self,
        method: str,
        path: str,
        *,
        json_body: dict | None = None,
        raw_body: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict]:
        status, _hdrs, raw = self._req(
            method, path, json_body=json_body, raw_body=raw_body, headers=headers
        )
        return status, json.loads(raw.decode("utf-8"))

    def _build_standard_mod_zip(self) -> bytes:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("Data/Textures/vanilla.dds", b"MOD1-VANILLA")
            zf.writestr("Data/Textures/shared.dds", b"MOD1-SHARED")
            zf.writestr("Data/ModOne.esp", _build_tes4_plugin(flags=0x0, masters=["Fallout4.esm"]))
        return buf.getvalue()

    def _build_fomod_zip(self) -> bytes:
        buf = io.BytesIO()
        xml = """<?xml version="1.0" encoding="utf-8"?>
<config>
  <moduleName>Fomod Test Pack</moduleName>
  <requiredInstallFiles>
    <file source="req\\ModTwo.esp" destination="Data\\ModTwo.esp" />
  </requiredInstallFiles>
  <installSteps order="Explicit">
    <installStep name="Choose Variant">
      <optionalFileGroups order="Explicit">
        <group name="Variant" type="SelectExactlyOne">
          <plugins order="Explicit">
            <plugin name="Option Alpha">
              <description>Alpha texture</description>
              <image path="fomod\\preview.png" />
              <files>
                <file source="opt_a\\shared.dds" destination="Data\\Textures\\shared.dds" />
              </files>
              <typeDescriptor><type name="Recommended" /></typeDescriptor>
            </plugin>
            <plugin name="Option Beta">
              <description>Beta texture</description>
              <files>
                <file source="opt_b\\shared.dds" destination="Data\\Textures\\shared.dds" />
              </files>
              <typeDescriptor><type name="Optional" /></typeDescriptor>
            </plugin>
          </plugins>
        </group>
      </optionalFileGroups>
    </installStep>
  </installSteps>
</config>
"""
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("fomod/ModuleConfig.xml", xml)
            zf.writestr("fomod/preview.png", b"\x89PNG\r\n\x1a\nFAKEPNG")
            zf.writestr("req/ModTwo.esp", _build_tes4_plugin(flags=0x200, masters=["Fallout4.esm"]))
            zf.writestr("opt_a/shared.dds", b"FOMOD-ALPHA-SHARED")
            zf.writestr("opt_b/shared.dds", b"FOMOD-BETA-SHARED")
        return buf.getvalue()

    def test_full_http_api_lifecycle(self) -> None:
        # 1. Static assets
        for path, expected_ct in (
            ("/", "text/html"),
            ("/styles.css", "text/css"),
            ("/app.js", "application/javascript"),
        ):
            st, hdrs, body = self._req("GET", path)
            self.assertEqual(st, 200)
            self.assertIn(expected_ct, hdrs.get("Content-Type", ""))
            self.assertGreater(len(body), 100)

        # 2. Initial status & config update
        st, status_data = self._json("GET", "/api/status")
        self.assertEqual(st, 200)
        self.assertIn("config", status_data)
        self.assertIn("health", status_data)
        self.assertIn("archive_tools", status_data)

        st, cfg_res = self._json(
            "POST",
            "/api/config",
            json_body={
                "install_path": str(self.fo4_dir),
                "proton_prefix": str(self.pfx),
            },
        )
        self.assertEqual(st, 200)
        self.assertEqual(cfg_res["config"]["install_path"], str(self.fo4_dir))

        # 3. Health & fix all (mocking xdg-mime so host desktop is untouched)
        with mock.patch("f04mm.diagnostics._query_xdg_nxm_default", return_value=(False, "")), \
             mock.patch("f04mm.nexus.shutil.which", return_value=None):
            st, health_before = self._json("GET", "/api/health")
            self.assertEqual(st, 200)
            self.assertFalse(health_before["ready"])

            st, fix_res = self._json("POST", "/api/health/fix", json_body={"check_id": "all"})
            self.assertEqual(st, 200)
            self.assertTrue(fix_res["health"]["ready"])
            self.assertEqual(fix_res["health"]["error_count"], 0)

        # 4. Filesystem browse (with archive detection)
        sample_zip_disk = self.root / "browse_sample.zip"
        sample_zip_disk.write_bytes(self._build_standard_mod_zip())
        browse_qs = urllib.parse.urlencode({"path": str(self.root), "files": "1"})
        st, browse_data = self._json("GET", f"/api/fs/browse?{browse_qs}")
        self.assertEqual(st, 200)
        entries_by_name = {e["name"]: e for e in browse_data["entries"]}
        self.assertTrue(entries_by_name["Fallout 4"]["is_valid_fo4"])
        self.assertTrue(entries_by_name["browse_sample.zip"]["is_archive"])

        # 5. Upload standard mod zip with URL-encoded X-Filename header
        std_filename = "My Standard Mod + Patch.zip"
        st, prep_std = self._json(
            "POST",
            "/api/install/upload",
            raw_body=self._build_standard_mod_zip(),
            headers={
                "X-Filename": urllib.parse.quote(std_filename),
                "Content-Type": "application/octet-stream",
            },
        )
        self.assertEqual(st, 200)
        self.assertEqual(prep_std["status"], "ready")
        self.assertTrue(Path(prep_std["uploaded_archive"]).name == std_filename)

        st, commit_std = self._json(
            "POST",
            "/api/install/commit",
            json_body={
                "session_id": prep_std["session_id"],
                "name": "Standard Mod One",
                "version": "1.0",
                "author": "Tester",
                "auto_deploy": False,
            },
        )
        self.assertEqual(st, 200)
        self.assertEqual(commit_std["status"], "installed")
        mod1_id = commit_std["mod"]["id"]

        # 6. Upload FOMOD zip with URL-encoded X-Filename header
        fomod_filename = "FOMOD Pack v2.zip"
        st, prep_fomod = self._json(
            "POST",
            "/api/install/upload",
            raw_body=self._build_fomod_zip(),
            headers={
                "X-Filename": urllib.parse.quote(fomod_filename),
                "Content-Type": "application/octet-stream",
            },
        )
        self.assertEqual(st, 200)
        self.assertEqual(prep_fomod["status"], "fomod_required")
        fomod_sid = prep_fomod["session_id"]

        # 7. FOMOD preview image serving + path traversal rejection
        img_qs = urllib.parse.urlencode({"session": fomod_sid, "path": "fomod/preview.png"})
        st, img_hdrs, img_bytes = self._req("GET", f"/api/fomod-image?{img_qs}")
        self.assertEqual(st, 200)
        self.assertEqual(img_hdrs.get("Content-Type"), "image/png")
        self.assertTrue(img_bytes.startswith(b"\x89PNG"))

        bad_qs = urllib.parse.urlencode({"session": fomod_sid, "path": "../../etc/passwd"})
        st, _bad_hdrs, _bad_bytes = self._req("GET", f"/api/fomod-image?{bad_qs}")
        self.assertIn(st, (400, 403))

        # 8. Commit FOMOD with Option Beta selected
        st, commit_fomod = self._json(
            "POST",
            "/api/install/commit",
            json_body={
                "session_id": fomod_sid,
                "name": "Fomod Pack Two",
                "version": "2.0",
                "fomod_selections": {"0:0": [1]},
                "auto_deploy": False,
            },
        )
        self.assertEqual(st, 200)
        mod2_id = commit_fomod["mod"]["id"]

        # 9. Mods list, details, conflicts, reorder, deploy
        st, mods_data = self._json("GET", "/api/mods")
        self.assertEqual(st, 200)
        self.assertEqual(len(mods_data["mods"]), 2)
        self.assertTrue(mods_data["needs_deploy"])

        st, mod1_detail = self._json("GET", f"/api/mods/{mod1_id}")
        self.assertEqual(st, 200)
        self.assertEqual(mod1_detail["mod"]["name"], "Standard Mod One")
        self.assertEqual(len(mod1_detail["files"]), 3)

        st, conf_before = self._json("GET", "/api/conflicts")
        self.assertEqual(st, 200)
        self.assertEqual(conf_before["total_conflicts"], 1)
        self.assertEqual(conf_before["file_conflicts"][0]["winner"]["mod_id"], mod2_id)

        # Reorder so mod1 wins over mod2
        st, reord = self._json(
            "POST",
            "/api/mods/reorder",
            json_body={"ordered_ids": [mod2_id, mod1_id]},
        )
        self.assertEqual(st, 200)
        self.assertEqual(reord["conflicts"]["file_conflicts"][0]["winner"]["mod_id"], mod1_id)

        # Deploy
        st, dep = self._json("POST", "/api/deploy")
        self.assertEqual(st, 200)
        self.assertFalse(dep["needs_deploy"])
        self.assertEqual(dep["deploy"]["deployed_count"], 4)
        self.assertEqual((self.data_dir / "Textures" / "shared.dds").read_bytes(), b"MOD1-SHARED")

        # 10. Plugins list & save with read-only lock
        st, plug_data = self._json("GET", "/api/plugins")
        self.assertEqual(st, 200)
        plug_names = [p["filename"] for p in plug_data["plugins"]]
        self.assertIn("Fallout4.esm", plug_names)
        self.assertIn("ModOne.esp", plug_names)
        self.assertIn("ModTwo.esp", plug_names)

        st, save_plug = self._json(
            "POST",
            "/api/plugins/save",
            json_body={
                "plugins": [
                    {
                        "filename": p["filename"],
                        "enabled": p["enabled"],
                        "mod_id": p["mod_id"],
                        "is_official": p["is_official"],
                    }
                    for p in plug_data["plugins"]
                ],
                "lock_plugins_txt": True,
            },
        )
        self.assertEqual(st, 200)
        self.assertTrue(save_plug["write"]["written"])
        self.assertTrue(save_plug["write"]["locked"])
        ptxt_path = Path(save_plug["write"]["plugins_txt"])
        self.assertEqual(ptxt_path.stat().st_mode & stat.S_IWUSR, 0)

        # 11. PATCH mod metadata & toggle enabled
        st, patched = self._json(
            "PATCH",
            f"/api/mods/{mod1_id}",
            json_body={"notes": "Updated note", "enabled": False},
        )
        self.assertEqual(st, 200)
        self.assertEqual(patched["mod"]["notes"], "Updated note")
        self.assertEqual(patched["mod"]["enabled"], 0)
        self.assertTrue(patched["needs_deploy"])

        # 12. Purge deployments -> vanilla.dds restored
        st, purge_res = self._json("POST", "/api/purge")
        self.assertEqual(st, 200)
        self.assertEqual(purge_res["purge"]["restored_count"], 1)
        self.assertEqual((self.data_dir / "Textures" / "vanilla.dds").read_bytes(), b"VANILLA")

        # 13. DELETE mod
        st, del_res = self._json("DELETE", f"/api/mods/{mod2_id}")
        self.assertEqual(st, 200)
        self.assertTrue(del_res["result"]["deleted"])
        self.assertEqual(len(del_res["mods"]), 1)

        # 14. Downloads endpoint lists uploaded archives
        st, dl_res = self._json("GET", "/api/downloads")
        self.assertEqual(st, 200)
        self.assertIn("downloads", dl_res)
        local_names = {a["name"] for a in dl_res["local_archives"]}
        self.assertIn(std_filename, local_names)
        self.assertIn(fomod_filename, local_names)

        # 15. Cancel install session via DELETE /api/install/session/<sid>
        st, prep_cancel = self._json(
            "POST",
            "/api/install/prepare",
            json_body={"archive_path": prep_std["uploaded_archive"]},
        )
        self.assertEqual(st, 200)
        cancel_sid = prep_cancel["session_id"]
        st, del_sess = self._json("DELETE", f"/api/install/session/{cancel_sid}")
        self.assertEqual(st, 200)
        self.assertTrue(del_sess["deleted"])

        # 16. POST /api/nexus/download returns 403 with is_premium_required & manual_url for free account
        self.app.config_mgr.update(nexus_api_key="dummy-free-key")
        with mock.patch.object(
            self.app.download_manager.client,
            "_request",
            side_effect=NexusAPIError("Premium required", status_code=403),
        ):
            st, prem_err = self._json(
                "POST",
                "/api/nexus/download",
                json_body={"mod_id": 4598, "file_id": 10, "domain": "fallout4"},
            )
        self.assertEqual(st, 403)
        self.assertTrue(prem_err["is_premium_required"])
        self.assertIn("nexusmods.com/fallout4/mods/4598", prem_err["manual_url"])
        self.assertIn("file_id=10", prem_err["manual_url"])

    def test_cli_check_subprocess(self) -> None:
        script = Path(__file__).resolve().parent.parent / "f04mm.py"
        env = dict(os.environ)
        env["F04MM_CONFIG_DIR"] = str(self.root / "cli_cfg")
        env["F04MM_DATA_DIR"] = str(self.root / "cli_data")
        env["F04MM_CACHE_DIR"] = str(self.root / "cli_cache")
        env["XDG_DATA_HOME"] = str(self.root / "cli_xdg_data")
        env["NO_COLOR"] = "1"

        proc = subprocess.run(
            [sys.executable, str(script), "--check"],
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertIn("Health Check", proc.stdout)
        self.assertIn("Summary:", proc.stdout)


if __name__ == "__main__":
    unittest.main()
