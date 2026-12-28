"""Unit & HTTP integration tests for Nexus Mods Collections (Premium support)."""

from __future__ import annotations

import io
import json
import os
import struct
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import zipfile
from email.message import Message
from pathlib import Path
from unittest import mock

from f04mm.collections import (
    check_collection_compatibility,
    compute_collection_priority_order,
    map_collection_fomod_choices,
    parse_collection_manifest,
)
from f04mm.config import AppConfig, ConfigManager, StateStore
from f04mm.fomod import install_fomod, parse_fomod
from f04mm.nexus import parse_collection_input, parse_nexus_input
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


class _FakeStreamResponse:
    def __init__(self, body: bytes, headers: dict[str, str] | None = None, status: int = 200) -> None:
        self._buf = io.BytesIO(body)
        self.status = status
        msg = Message()
        msg["Content-Length"] = str(len(body))
        for k, v in (headers or {}).items():
            msg[k] = v
        self.headers = msg

    def read(self, n: int = -1) -> bytes:
        return self._buf.read(n)

    def __enter__(self) -> _FakeStreamResponse:
        return self

    def __exit__(self, *args: object) -> None:
        return None


class TestCollectionsUnit(unittest.TestCase):
    def test_parse_collection_urls_nxm_and_slugs(self) -> None:
        u1 = parse_nexus_input("https://next.nexusmods.com/fallout4/collections/5atq9t")
        self.assertEqual(u1["type"], "collection_url")
        self.assertEqual(u1["domain"], "fallout4")
        self.assertEqual(u1["slug"], "5atq9t")
        self.assertIsNone(u1["revision"])

        u2 = parse_nexus_input("https://www.nexusmods.com/games/skyrimspecialedition/collections/abc123/revisions/12")
        self.assertEqual(u2["type"], "collection_url")
        self.assertEqual(u2["domain"], "skyrimspecialedition")
        self.assertEqual(u2["slug"], "abc123")
        self.assertEqual(u2["revision"], 12)

        u3 = parse_nexus_input("https://www.nexusmods.com/fallout4/collections/5atq9t?revision=42")
        self.assertEqual(u3["type"], "collection_url")
        self.assertEqual(u3["slug"], "5atq9t")
        self.assertEqual(u3["revision"], 42)

        n1 = parse_nexus_input("nxm://fallout4/collections/5atq9t/revisions/287")
        self.assertEqual(n1["type"], "collection_nxm")
        self.assertEqual(n1["domain"], "fallout4")
        self.assertEqual(n1["slug"], "5atq9t")
        self.assertEqual(n1["revision"], 287)

        n2 = parse_nexus_input("nxm://newvegas/collections/vnv01?revision=9")
        self.assertEqual(n2["type"], "collection_nxm")
        self.assertEqual(n2["domain"], "newvegas")
        self.assertEqual(n2["slug"], "vnv01")
        self.assertEqual(n2["revision"], 9)

        n3 = parse_nexus_input("nxm://fallout4/collections/5atq9t/revisions/latest")
        self.assertEqual(n3["type"], "collection_nxm")
        self.assertIsNone(n3["revision"])

        # Bare slug forms via parse_collection_input
        s1 = parse_collection_input("5atq9t", default_domain="fallout4")
        self.assertEqual(s1["domain"], "fallout4")
        self.assertEqual(s1["slug"], "5atq9t")
        self.assertIsNone(s1["revision"])

        s2 = parse_collection_input("5atq9t/287", default_domain="fallout4")
        self.assertEqual(s2["slug"], "5atq9t")
        self.assertEqual(s2["revision"], 287)

        s3 = parse_collection_input("skyrimspecialedition/abc123/4")
        self.assertEqual(s3["domain"], "skyrimspecialedition")
        self.assertEqual(s3["slug"], "abc123")
        self.assertEqual(s3["revision"], 4)

        # Rejects mod URL
        with self.assertRaises(ValueError):
            parse_collection_input("https://www.nexusmods.com/fallout4/mods/4598")

    def test_fomod_choice_mapping_and_install(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fomod_root = root / "mod"
            (fomod_root / "fomod").mkdir(parents=True)
            (fomod_root / "opt_a").mkdir(parents=True)
            (fomod_root / "opt_b").mkdir(parents=True)
            (fomod_root / "opt_a" / "choice.dds").write_bytes(b"ALPHA")
            (fomod_root / "opt_b" / "choice.dds").write_bytes(b"BETA")

            xml = """<?xml version="1.0" encoding="utf-8"?>
<config>
  <moduleName>Choice Test</moduleName>
  <installSteps order="Explicit">
    <installStep name="Step One">
      <optionalFileGroups order="Explicit">
        <group name="Quality" type="SelectExactlyOne">
          <plugins order="Explicit">
            <plugin name="Option Alpha">
              <files><file source="opt_a\\choice.dds" destination="Data\\Textures\\choice.dds" /></files>
              <typeDescriptor><type name="Recommended" /></typeDescriptor>
            </plugin>
            <plugin name="Option Beta">
              <files><file source="opt_b\\choice.dds" destination="Data\\Textures\\choice.dds" /></files>
              <typeDescriptor><type name="Optional" /></typeDescriptor>
            </plugin>
          </plugins>
        </group>
      </optionalFileGroups>
    </installStep>
  </installSteps>
</config>"""
            (fomod_root / "fomod" / "ModuleConfig.xml").write_text(xml, encoding="utf-8")

            spec = parse_fomod(fomod_root)
            choices = {
                "type": "fomod",
                "options": [
                    {
                        "name": "Step One",
                        "groups": [
                            {
                                "name": "Quality",
                                "choices": [{"name": "Option Beta", "idx": 1}],
                            }
                        ],
                    }
                ],
            }
            mapped = map_collection_fomod_choices(spec, choices)
            self.assertEqual(mapped["0:0"], [1])

            staged_dir = root / "staged"
            install_fomod(fomod_root, mapped, staged_dir)
            self.assertEqual((staged_dir / "textures" / "choice.dds").read_bytes(), b"BETA")

    def test_collection_mod_rules_topological_priority_and_cycle_safety(self) -> None:
        items = [
            {"installed_mod_id": 10, "nexus_mod_id": 100, "nexus_file_id": 1000, "mod_name": "Mod A", "phase": 0},
            {"installed_mod_id": 20, "nexus_mod_id": 200, "nexus_file_id": 2000, "mod_name": "Mod B", "phase": 0},
            {"installed_mod_id": 30, "nexus_mod_id": 300, "nexus_file_id": 3000, "mod_name": "Mod C", "phase": 0},
        ]
        all_mods = [{"id": 5}, {"id": 10}, {"id": 20}, {"id": 30}]
        # Mod A loads AFTER Mod B (A > B), Mod B loads AFTER Mod C (B > C) => C, B, A
        rules = [
            {"type": "after", "source": {"fileId": 1000}, "reference": {"fileId": 2000}},
            {"type": "before", "source": {"modId": 300}, "reference": {"modId": 200}},
        ]
        ordered = compute_collection_priority_order(items, rules, all_mods)
        self.assertEqual(ordered, [5, 30, 20, 10])

        # Cycle should not hang or lose any mod IDs
        cyclic_rules = [
            {"type": "after", "source": {"modId": 100}, "reference": {"modId": 200}},
            {"type": "after", "source": {"modId": 200}, "reference": {"modId": 100}},
        ]
        cyclic_ordered = compute_collection_priority_order(items, cyclic_rules, all_mods)
        self.assertEqual(set(cyclic_ordered), {5, 10, 20, 30})
        self.assertEqual(len(cyclic_ordered), 4)

    def test_parse_collection_manifest_with_bundled_mod(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "bundled" / "Custom Config" / "Data").mkdir(parents=True)
            (root / "bundled" / "Custom Config" / "Data" / "custom.ini").write_text("[Test]\na=1\n", encoding="utf-8")
            manifest_data = {
                "info": {"name": "Test Pack", "domainName": "fallout4"},
                "mods": [
                    {
                        "name": "Custom Config",
                        "phase": 1,
                        "optional": False,
                        "source": {"type": "bundle", "bundledPath": "Custom Config"},
                    }
                ],
                "modRules": [],
            }
            (root / "collection.json").write_text(json.dumps(manifest_data), encoding="utf-8")

            parsed = parse_collection_manifest(root)
            self.assertEqual(len(parsed["mods"]), 1)
            self.assertEqual(parsed["mods"][0]["source_type"], "bundle")
            self.assertTrue(Path(parsed["mods"][0]["bundled_path"]).is_dir())

    def test_game_version_compatibility_check(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fo4_dir = Path(tmp) / "Fallout 4"
            (fo4_dir / "Data").mkdir(parents=True)
            (fo4_dir / "Fallout4.exe").write_bytes(_make_pe_stub(1, 10, 163, 0))
            cfg = AppConfig(install_path=str(fo4_dir))

            res_ok = check_collection_compatibility(["1.10.163.0"], cfg)
            self.assertEqual(res_ok["status"], "match")

            res_bad = check_collection_compatibility(["1.10.984.0"], cfg)
            self.assertEqual(res_bad["status"], "mismatch")


class TestCollectionsHTTPIntegration(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="f04mm_test_coll_")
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
        self.app.config_mgr.update(
            install_path=str(self.fo4_dir),
            proton_prefix=str(self.pfx),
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

    def _json(self, method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"Content-Type": "application/json"} if data is not None else {}
        req = urllib.request.Request(f"{self.base_url}{path}", data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=10.0) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            try:
                return exc.code, json.loads(exc.read().decode("utf-8"))
            finally:
                exc.close()

    def _build_mod_a_zip(self) -> bytes:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("Data/Textures/shared.dds", b"MOD_A_WINS")
            zf.writestr("Data/Textures/vanilla.dds", b"MOD_A_VANILLA")
            zf.writestr("Data/ModA.esp", _build_tes4_plugin(flags=0x0, masters=["Fallout4.esm"]))
        return buf.getvalue()

    def _build_mod_b_fomod_zip(self) -> bytes:
        buf = io.BytesIO()
        xml = """<?xml version="1.0" encoding="utf-8"?>
<config>
  <moduleName>Mod B FOMOD</moduleName>
  <installSteps order="Explicit">
    <installStep name="Style">
      <optionalFileGroups order="Explicit">
        <group name="Variant" type="SelectExactlyOne">
          <plugins order="Explicit">
            <plugin name="Option Alpha">
              <files>
                <file source="opt_a\\shared.dds" destination="Data\\Textures\\shared.dds" />
                <file source="opt_a\\fomod_choice.dds" destination="Data\\Textures\\fomod_choice.dds" />
              </files>
              <typeDescriptor><type name="Recommended" /></typeDescriptor>
            </plugin>
            <plugin name="Option Beta">
              <files>
                <file source="opt_b\\shared.dds" destination="Data\\Textures\\shared.dds" />
                <file source="opt_b\\fomod_choice.dds" destination="Data\\Textures\\fomod_choice.dds" />
              </files>
              <typeDescriptor><type name="Optional" /></typeDescriptor>
            </plugin>
          </plugins>
        </group>
      </optionalFileGroups>
    </installStep>
  </installSteps>
</config>"""
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("fomod/ModuleConfig.xml", xml)
            zf.writestr("opt_a/shared.dds", b"MOD_B_ALPHA")
            zf.writestr("opt_a/fomod_choice.dds", b"ALPHA_ONLY")
            zf.writestr("opt_b/shared.dds", b"MOD_B_BETA")
            zf.writestr("opt_b/fomod_choice.dds", b"BETA_CURATOR_PICK")
        return buf.getvalue()

    def _build_manifest_zip(self) -> bytes:
        buf = io.BytesIO()
        manifest = {
            "info": {"name": "Wasteland Essential Pack", "domainName": "fallout4"},
            "mods": [
                {
                    "name": "Mod A Core",
                    "version": "1.0",
                    "author": "Alice",
                    "phase": 0,
                    "optional": False,
                    "source": {"type": "nexus", "modId": 1001, "fileId": 2001, "logicalFilename": "ModA.zip"},
                },
                {
                    "name": "Mod B FOMOD",
                    "version": "2.0",
                    "author": "Bob",
                    "phase": 0,
                    "optional": False,
                    "source": {"type": "nexus", "modId": 1002, "fileId": 2002, "logicalFilename": "ModB.zip"},
                    "choices": {
                        "type": "fomod",
                        "options": [
                            {
                                "name": "Style",
                                "groups": [
                                    {"name": "Variant", "choices": [{"name": "Option Beta", "idx": 1}]}
                                ],
                            }
                        ],
                    },
                },
                {
                    "name": "Bundled Tweaks",
                    "version": "1.0",
                    "author": "Curator",
                    "phase": 1,
                    "optional": False,
                    "source": {"type": "bundle", "bundledPath": "Bundled Tweaks"},
                },
            ],
            # Mod A must overwrite Mod B (Mod A loads AFTER Mod B)
            "modRules": [
                {"type": "after", "source": {"fileId": 2001}, "reference": {"fileId": 2002}},
            ],
        }
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("collection.json", json.dumps(manifest))
            zf.writestr("bundled/Bundled Tweaks/Data/Textures/bundled.dds", b"BUNDLED_DATA")
        return buf.getvalue()

    def _sample_graphql_revision(self, domain: str = "fallout4", slug: str = "wastepack", rev: int = 3) -> dict:
        return {
            "id": 9901,
            "revisionNumber": rev,
            "revisionStatus": "published",
            "downloadLink": "/v2/collections/99/revisions/9901/download_link",
            "fileSize": 1024,
            "totalSize": 10000,
            "modCount": 3,
            "adultContent": False,
            "installationInfo": "Run F4SE after installing.",
            "gameVersions": [{"reference": "1.10.163.0"}],
            "collection": {
                "id": 99,
                "slug": slug,
                "name": "Wasteland Essential Pack",
                "summary": "Curated Fallout 4 test collection",
                "description": "Full description",
                "endorsements": 500,
                "totalDownloads": 12000,
                "overallRating": "92.5",
                "overallRatingCount": 200,
                "user": {"name": "CuratorOne"},
                "game": {"domainName": domain, "name": "Fallout 4"},
                "tileImage": {"url": "https://media.nexusmods.com/test/cover.png"},
                "latestPublishedRevision": {"revisionNumber": rev},
            },
            "externalResources": [
                {
                    "id": 55,
                    "name": "External ENB Preset",
                    "author": "ExternalAuthor",
                    "version": "1.0",
                    "optional": False,
                    "resourceType": "external",
                    "resourceUrl": "https://example.org/enb-preset",
                }
            ],
            "modFiles": [
                {
                    "fileId": 2001,
                    "optional": False,
                    "updatePolicy": "exact",
                    "version": "1.0",
                    "file": {
                        "fileId": 2001,
                        "name": "Mod A Core",
                        "uri": "ModA.zip",
                        "sizeInBytes": 500,
                        "version": "1.0",
                        "modId": 1001,
                        "mod": {
                            "modId": 1001,
                            "name": "Mod A Core",
                            "author": "Alice",
                            "version": "1.0",
                            "summary": "",
                            "pictureUrl": "",
                            "adultContent": False,
                            "game": {"domainName": domain},
                        },
                    },
                },
                {
                    "fileId": 2002,
                    "optional": False,
                    "updatePolicy": "exact",
                    "version": "2.0",
                    "file": {
                        "fileId": 2002,
                        "name": "Mod B FOMOD",
                        "uri": "ModB.zip",
                        "sizeInBytes": 700,
                        "version": "2.0",
                        "modId": 1002,
                        "mod": {
                            "modId": 1002,
                            "name": "Mod B FOMOD",
                            "author": "Bob",
                            "version": "2.0",
                            "summary": "",
                            "pictureUrl": "",
                            "adultContent": False,
                            "game": {"domainName": domain},
                        },
                    },
                },
                {
                    "fileId": 2003,
                    "optional": False,
                    "updatePolicy": "exact",
                    "version": "1.0",
                    "file": {
                        "fileId": 2003,
                        "name": "Already Installed Mod",
                        "uri": "ModPre.zip",
                        "sizeInBytes": 300,
                        "version": "1.0",
                        "modId": 1003,
                        "mod": {
                            "modId": 1003,
                            "name": "Already Installed Mod",
                            "author": "PreAuthor",
                            "version": "1.0",
                            "summary": "",
                            "pictureUrl": "",
                            "adultContent": False,
                            "game": {"domainName": domain},
                        },
                    },
                },
                {
                    "fileId": 2004,
                    "optional": True,
                    "updatePolicy": "exact",
                    "version": "1.0",
                    "file": {
                        "fileId": 2004,
                        "name": "Optional Fancy Hat",
                        "uri": "Hat.zip",
                        "sizeInBytes": 200,
                        "version": "1.0",
                        "modId": 1004,
                        "mod": {
                            "modId": 1004,
                            "name": "Optional Fancy Hat",
                            "author": "HatMaker",
                            "version": "1.0",
                            "summary": "",
                            "pictureUrl": "",
                            "adultContent": False,
                            "game": {"domainName": domain},
                        },
                    },
                },
            ],
        }

    def test_premium_gate_and_full_collection_install_lifecycle(self) -> None:
        # Pre-install Mod 1003/2003 so skip_installed is tested
        pre_stage = self.root / "pre_stage"
        (pre_stage / "textures").mkdir(parents=True)
        (pre_stage / "textures" / "pre.dds").write_bytes(b"PRE")
        self.app.store.create_mod(
            name="Already Installed Mod",
            staging_path=str(pre_stage),
            nexus_mod_id=1003,
            nexus_file_id=2003,
            files=[("textures/pre.dds", "textures/pre.dds", 3)],
        )

        sample_rev = self._sample_graphql_revision()
        mod_a_bytes = self._build_mod_a_zip()
        mod_b_bytes = self._build_mod_b_fomod_zip()
        manifest_bytes = self._build_manifest_zip()

        # 1. Browse & Inspect work even for Free / unauthenticated users
        with mock.patch.object(
            self.app.collection_manager.gql,
            "browse_collections",
            return_value={"total_count": 1, "collections": [{"slug": "wastepack", "name": "Wasteland Essential Pack"}], "offset": 0, "count": 12},
        ):
            st, browse_res = self._json("GET", "/api/collections/browse?q=wasteland")
            self.assertEqual(st, 200)
            self.assertEqual(browse_res["total_count"], 1)

        with mock.patch.object(
            self.app.collection_manager.gql,
            "get_collection_revision",
            return_value=sample_rev,
        ):
            st, insp = self._json(
                "POST",
                "/api/collections/inspect",
                body={"input": "https://www.nexusmods.com/games/fallout4/collections/wastepack/revisions/3"},
            )
            self.assertEqual(st, 200)
            self.assertFalse(insp["is_premium"])
            self.assertEqual(insp["compatibility"]["status"], "match")
            self.assertEqual(insp["collection"]["already_installed_count"], 1)
            self.assertEqual(insp["collection"]["optional_count"], 1)
            self.assertEqual(insp["collection"]["external_count"], 1)

            # Lookup on /api/nexus/lookup with collection URL also returns mode == "collection"
            st, lk = self._json(
                "POST",
                "/api/nexus/lookup",
                body={"input": "https://next.nexusmods.com/fallout4/collections/wastepack"},
            )
            self.assertEqual(st, 200)
            self.assertEqual(lk["mode"], "collection")

            # 2. Unauthenticated install rejected with 401 + is_premium_required
            st, err_unauth = self._json("POST", "/api/collections/install", body={"input": "wastepack"})
            self.assertEqual(st, 401)
            self.assertTrue(err_unauth["is_premium_required"])

            # 3. Free account install rejected with 403 + is_premium_required
            self.app.config_mgr.update(
                nexus_api_key="free-key-123456",
                nexus_user={"name": "FreePlayer", "is_premium": False},
            )
            st, err_free = self._json("POST", "/api/collections/install", body={"input": "wastepack"})
            self.assertEqual(st, 403)
            self.assertTrue(err_free["is_premium_required"])

        # 4. Upgrade to Premium account and run full end-to-end collection installation!
        self.app.config_mgr.update(
            nexus_api_key="prem-key-987654",
            nexus_user={"name": "PremPlayer", "is_premium": True},
        )

        def _fake_download_links(mod_id: int, file_id: int, domain: str = "fallout4", **_kw):
            return [{"URI": f"https://cf-files.nexusmods.com/cdn/{mod_id}/{file_id}/mod_{file_id}.zip"}]

        def _fake_open_url(url: str, **_kw):
            if "manifest.zip" in url:
                return _FakeStreamResponse(manifest_bytes)
            if "/2001/" in url:
                return _FakeStreamResponse(mod_a_bytes)
            if "/2002/" in url:
                return _FakeStreamResponse(mod_b_bytes)
            raise AssertionError(f"Unexpected CDN URL: {url}")

        with mock.patch.object(
            self.app.collection_manager.gql,
            "get_collection_revision",
            return_value=sample_rev,
        ), mock.patch.object(
            self.app.collection_manager.gql,
            "resolve_revision_download_url",
            return_value="https://cf-files.nexusmods.com/collections/wastepack_manifest.zip",
        ), mock.patch.object(
            self.app.download_manager.client,
            "get_download_links",
            side_effect=_fake_download_links,
        ), mock.patch(
            "f04mm.collections.open_download_url",
            side_effect=_fake_open_url,
        ):
            st, start_res = self._json(
                "POST",
                "/api/collections/install",
                body={
                    "input": "wastepack",
                    "revision": 3,
                    "include_optional": False,
                    "skip_installed": True,
                    "auto_deploy": True,
                    "concurrency": 2,
                },
            )
            self.assertEqual(st, 200)
            cid = start_res["collection"]["id"]
            self.assertTrue(start_res["collection"]["manifest_loaded"])

            # Wait for background worker to finish
            deadline = time.time() + 10.0
            detail = None
            while time.time() < deadline:
                st, d_res = self._json("GET", f"/api/collections/{cid}")
                self.assertEqual(st, 200)
                detail = d_res["collection"]
                if detail["status"] in ("completed", "completed_with_errors", "failed", "cancelled"):
                    break
                time.sleep(0.05)

            assert detail is not None
            self.assertEqual(detail["status"], "completed", msg=detail)
            # 3 installed (Mod A, Mod B, Bundled Tweaks), 1 skipped (Already Installed), 1 manual (External ENB)
            self.assertEqual(detail["completed_mods"], 3)
            self.assertEqual(detail["skipped_mods"], 1)
            self.assertEqual(detail["manual_mods"], 1)
            self.assertEqual(detail["failed_mods"], 0)

        # Verify FOMOD curator choice (Option Beta!) was applied automatically
        self.assertEqual((self.data_dir / "Textures" / "fomod_choice.dds").read_bytes(), b"BETA_CURATOR_PICK")
        # Verify collection modRules ("Mod A after Mod B") gave Mod A higher priority so Mod A won shared.dds!
        self.assertEqual((self.data_dir / "Textures" / "shared.dds").read_bytes(), b"MOD_A_WINS")
        # Verify bundled mod was installed and deployed!
        self.assertEqual((self.data_dir / "Textures" / "bundled.dds").read_bytes(), b"BUNDLED_DATA")

        mods_now = self.app.store.list_mods()
        by_name = {m["name"]: m for m in mods_now}
        self.assertIn("Mod A Core", by_name)
        self.assertIn("Mod B FOMOD", by_name)
        self.assertIn("Bundled Tweaks", by_name)
        self.assertGreater(by_name["Mod A Core"]["priority"], by_name["Mod B FOMOD"]["priority"])

        # 5. Delete collection with uninstall_mods=1 removes installed collection mods cleanly (keeps pre-installed mod!)
        st, del_res = self._json("DELETE", f"/api/collections/{cid}?uninstall_mods=1")
        self.assertEqual(st, 200)
        self.assertTrue(del_res["deleted"])
        self.assertEqual(del_res["removed_mods"], 3)
        remaining_names = {m["name"] for m in self.app.store.list_mods()}
        self.assertEqual(remaining_names, {"Already Installed Mod"})

    def test_nxm_collection_uri_auto_switches_game(self) -> None:
        sse_rev = self._sample_graphql_revision(domain="skyrimspecialedition", slug="ssepack", rev=5)
        with mock.patch.object(
            self.app.collection_manager.gql,
            "get_collection_revision",
            return_value=sse_rev,
        ):
            st, res = self._json(
                "POST",
                "/api/nexus/nxm",
                body={"uri": "nxm://skyrimspecialedition/collections/ssepack/revisions/5"},
            )
            self.assertEqual(st, 200)
            self.assertEqual(res["mode"], "collection")
            self.assertEqual(res["game_id"], "skyrimse")
            self.assertTrue(res["switched_game"])
            self.assertEqual(res["collection"]["slug"], "ssepack")

    def test_collection_retry_failed_resume_flow(self) -> None:
        self.app.config_mgr.update(
            nexus_api_key="prem-key-retry",
            nexus_user={"name": "PremPlayer", "is_premium": True},
        )
        sample_rev = self._sample_graphql_revision()
        # Keep only Mod A for a fast deterministic failure -> retry -> success flow
        sample_rev["modFiles"] = [sample_rev["modFiles"][0]]
        sample_rev["externalResources"] = []
        sample_rev["downloadLink"] = ""
        mod_a_bytes = self._build_mod_a_zip()

        attempts = {"count": 0}

        def _flaky_links(mod_id: int, file_id: int, domain: str = "fallout4", **_kw):
            attempts["count"] += 1
            if attempts["count"] == 1:
                raise RuntimeError("Transient CDN timeout")
            return [{"URI": f"https://cf-files.nexusmods.com/cdn/{mod_id}/{file_id}/mod_{file_id}.zip"}]

        with mock.patch.object(
            self.app.collection_manager.gql,
            "get_collection_revision",
            return_value=sample_rev,
        ), mock.patch.object(
            self.app.download_manager.client,
            "get_download_links",
            side_effect=_flaky_links,
        ), mock.patch(
            "f04mm.collections.open_download_url",
            return_value=_FakeStreamResponse(mod_a_bytes),
        ):
            st, start_res = self._json(
                "POST",
                "/api/collections/install",
                body={"input": "wastepack", "auto_deploy": False},
            )
            self.assertEqual(st, 200)
            cid = start_res["collection"]["id"]

            # Wait for first run to finish with 1 failure
            deadline = time.time() + 10.0
            detail = None
            while time.time() < deadline:
                _, d_res = self._json("GET", f"/api/collections/{cid}")
                detail = d_res["collection"]
                if detail["status"] == "completed_with_errors":
                    break
                time.sleep(0.05)
            assert detail is not None
            self.assertEqual(detail["status"], "completed_with_errors")
            self.assertEqual(detail["failed_mods"], 1)

            # Now resume with retry_failed=True -> succeeds!
            st, res_resume = self._json(
                "POST",
                f"/api/collections/{cid}/resume",
                body={"retry_failed": True},
            )
            self.assertEqual(st, 200)

            deadline = time.time() + 10.0
            while time.time() < deadline:
                _, d_res = self._json("GET", f"/api/collections/{cid}")
                detail = d_res["collection"]
                if detail["status"] == "completed":
                    break
                time.sleep(0.05)
            self.assertEqual(detail["status"], "completed")
            self.assertEqual(detail["completed_mods"], 1)
            self.assertEqual(detail["failed_mods"], 0)

    def test_fomod_extension_magic_bytes_cold_start_nxm_replay_and_selected_keys(self) -> None:
        from f04mm.archive import extract_archive

        # 1. .fomod archive (ZIP magic bytes) extracts cleanly
        fomod_file = self.root / "SamplePack.fomod"
        fomod_file.write_bytes(self._build_mod_a_zip())
        out_dir = self.root / "fomod_out"
        extract_archive(fomod_file, out_dir)
        self.assertTrue((out_dir / "Data" / "ModA.esp").is_file())

        # 2. EventBroker buffers cold-start collection_nxm_received until first SSE subscriber connects
        self.app.broker.publish("collection_nxm_received", {"slug": "coldpack"})
        sub_q = self.app.broker.subscribe()
        try:
            evt_type, evt_payload = sub_q.get_nowait()
            self.assertEqual(evt_type, "collection_nxm_received")
            self.assertEqual(evt_payload["slug"], "coldpack")
        finally:
            self.app.broker.unsubscribe(sub_q)

        # 3. Locked keyring on load preserves nexus_api_key_storage == "keyring" across unrelated saves
        cfg_file = self.root / "locked_kr_cfg.json"
        cfg_file.write_text(
            json.dumps({"nexus_api_key": "", "nexus_api_key_storage": "keyring"}),
            encoding="utf-8",
        )
        with mock.patch.dict(os.environ, {"F04MM_USE_KEYRING": "1"}), \
             mock.patch("f04mm.config._keyring_load_api_key", return_value=None), \
             mock.patch("f04mm.config._keyring_clear_api_key") as clear_mock:
            mgr = ConfigManager(cfg_file)
            self.assertEqual(mgr.get().nexus_api_key_storage, "keyring")
            mgr.update(auto_deploy_on_change=True)
            clear_mock.assert_not_called()
            disk = json.loads(cfg_file.read_text(encoding="utf-8"))
            self.assertEqual(disk["nexus_api_key_storage"], "keyring")

        # 4. selected_keys keeps ALL required items (even after multi-phase + bundled manifest re-sorting)
        #    and strips mod_rules_json / fomod_choices_json from API responses
        self.app.config_mgr.update(
            nexus_api_key="prem-key-keys",
            nexus_user={"name": "PremPlayer", "is_premium": True},
        )
        sample_rev = self._sample_graphql_revision()
        manifest_bytes = self._build_manifest_zip()
        mod_a_bytes = self._build_mod_a_zip()
        mod_b_bytes = self._build_mod_b_fomod_zip()

        with mock.patch.object(
            self.app.collection_manager.gql,
            "get_collection_revision",
            return_value=sample_rev,
        ), mock.patch.object(
            self.app.collection_manager.gql,
            "resolve_revision_download_url",
            return_value="https://cf-files.nexusmods.com/collections/wastepack_manifest.zip",
        ), mock.patch.object(
            self.app.download_manager.client,
            "get_download_links",
            side_effect=lambda mod_id, file_id, domain="fallout4", **_kw: [
                {"URI": f"https://cf-files.nexusmods.com/cdn/{mod_id}/{file_id}/mod_{file_id}.zip"}
            ],
        ), mock.patch(
            "f04mm.collections.open_download_url",
            side_effect=lambda url, **_kw: _FakeStreamResponse(
                manifest_bytes if "manifest.zip" in url else (mod_a_bytes if "/2001/" in url else mod_b_bytes)
            ),
        ):
            # Pass selected_keys containing ONLY the optional hat — required mods + bundled mod MUST still be included!
            st, res = self._json(
                "POST",
                "/api/collections/install",
                body={
                    "input": "wastepack",
                    "selected_keys": ["nexus:1004:2004"],
                    "auto_deploy": False,
                },
            )
            self.assertEqual(st, 200)
            coll_obj = res["collection"]
            self.assertNotIn("mod_rules_json", coll_obj)
            self.assertNotIn("game_versions_json", coll_obj)
            cid = coll_obj["id"]

            # GET /api/collections returns lightweight summary (items_loaded=False)
            st, list_res = self._json("GET", "/api/collections")
            self.assertEqual(st, 200)
            match_row = next(c for c in list_res["collections"] if c["id"] == cid)
            self.assertNotIn("items", match_row)
            self.assertNotIn("mod_rules_json", match_row)

            # GET /api/collections/<id> returns full items without raw fomod_choices_json
            st, det_res = self._json("GET", f"/api/collections/{cid}")
            self.assertEqual(st, 200)
            item_names = {i["mod_name"] for i in det_res["collection"]["items"]}
            self.assertIn("Mod A Core", item_names)
            self.assertIn("Mod B FOMOD", item_names)
            self.assertIn("Bundled Tweaks", item_names)
            self.assertIn("Optional Fancy Hat", item_names)
            for it in det_res["collection"]["items"]:
                self.assertNotIn("fomod_choices_json", it)

            # Cancel & delete cleans up extracted manifest dir
            self._json("POST", f"/api/collections/{cid}/cancel")
            manifest_dir = Path(det_res["collection"]["manifest_dir"])
            self.assertTrue(manifest_dir.exists())
            self._json("DELETE", f"/api/collections/{cid}?uninstall_mods=0")
            self.assertFalse(manifest_dir.exists())


if __name__ == "__main__":
    unittest.main()
