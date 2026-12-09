"""Unit tests for f04mm.archive and f04mm.fomod."""

from __future__ import annotations

import shutil
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path

from f04mm.archive import (
    ArchiveError,
    analyze_extracted_layout,
    extract_archive,
)
from f04mm.fomod import install_fomod, parse_fomod


class TestArchiveAndFomod(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="f04mm_test_arc_")
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_zip_slip_rejected(self) -> None:
        evil_zip = self.root / "evil.zip"
        with zipfile.ZipFile(evil_zip, "w") as zf:
            zf.writestr("../../evil.txt", "pwned")

        dest = self.root / "out_evil"
        with self.assertRaises(ArchiveError):
            extract_archive(evil_zip, dest)
        self.assertFalse((self.root.parent / "evil.txt").exists())

    def test_windows_backslash_zip_extraction(self) -> None:
        win_zip = self.root / "win_mod.zip"
        with zipfile.ZipFile(win_zip, "w") as zf:
            zf.writestr(r"Wrapper\Data\Textures\hero.dds", b"DDSDATA")
            zf.writestr(r"Wrapper\Data\Hero.esp", b"ESP")

        dest = self.root / "out_win"
        extract_archive(win_zip, dest)
        self.assertTrue((dest / "Wrapper" / "Data" / "Textures" / "hero.dds").is_file())
        self.assertTrue((dest / "Wrapper" / "Data" / "Hero.esp").is_file())

    def test_bsdtar_archive_extraction(self) -> None:
        src_file = self.root / "payload.txt"
        src_file.write_text("hello tar", encoding="utf-8")

        tar_path = self.root / "sample_mod.tar.gz"
        with tarfile.open(tar_path, "w:gz") as tf:
            tf.add(src_file, arcname="Data/textures/sample.dds")

        dest = self.root / "out_tar"
        extract_archive(tar_path, dest)
        extracted = dest / "Data" / "textures" / "sample.dds"
        self.assertTrue(extracted.is_file())
        self.assertEqual(extracted.read_text(encoding="utf-8"), "hello tar")

        # Confirm bsdtar was available on host when present
        if shutil.which("bsdtar"):
            dest2 = self.root / "out_tar2"
            extract_archive(tar_path, dest2)
            self.assertTrue((dest2 / "Data" / "textures" / "sample.dds").is_file())

    def test_analyze_extracted_layout_wrapper_data_and_fomod(self) -> None:
        # 1. Wrapper + Data/ unwrapping
        mod_dir = self.root / "extracted_normal"
        (mod_dir / "MyMod-1234" / "Data" / "Textures").mkdir(parents=True)
        (mod_dir / "MyMod-1234" / "Data" / "Textures" / "wall.dds").write_bytes(b"123")
        (mod_dir / "MyMod-1234" / "Data" / "CoolMod.esp").write_bytes(b"esp")
        (mod_dir / "__MACOSX").mkdir()
        (mod_dir / "__MACOSX" / ".DS_Store").write_bytes(b"junk")

        analysis = analyze_extracted_layout(mod_dir)
        self.assertFalse(analysis["has_fomod"])
        self.assertIsNone(analysis["fomod_root"])
        self.assertEqual(Path(analysis["content_root"]), mod_dir / "MyMod-1234" / "Data")
        self.assertEqual(analysis["detected_plugins"], ["CoolMod.esp"])
        self.assertEqual(analysis["file_count"], 2)

        # 2. FOMOD detection inside wrapper
        fomod_dir = self.root / "extracted_fomod"
        (fomod_dir / "NestedPack" / "FOMOD").mkdir(parents=True)
        (fomod_dir / "NestedPack" / "FOMOD" / "ModuleConfig.xml").write_text(
            "<config><moduleName>Pack</moduleName></config>", encoding="utf-8"
        )
        f_analysis = analyze_extracted_layout(fomod_dir)
        self.assertTrue(f_analysis["has_fomod"])
        self.assertEqual(Path(f_analysis["fomod_root"]), fomod_dir / "NestedPack")

    def test_parse_and_install_utf16le_fomod_with_conditions(self) -> None:
        fomod_root = self.root / "fomod_pkg"
        (fomod_root / "fomod" / "images").mkdir(parents=True)
        (fomod_root / "fomod" / "images" / "Preview.png").write_bytes(b"\x89PNG\r\n\x1a\n")
        (fomod_root / "core" / "Meshes").mkdir(parents=True)
        (fomod_root / "core" / "Meshes" / "base.nif").write_bytes(b"BASE-NIF")
        (fomod_root / "opt_hi" / "Textures").mkdir(parents=True)
        (fomod_root / "opt_hi" / "Textures" / "skin.dds").write_bytes(b"HI-RES-DDS")
        (fomod_root / "opt_lo" / "Textures").mkdir(parents=True)
        (fomod_root / "opt_lo" / "Textures" / "skin.dds").write_bytes(b"LO-RES-DDS")
        (fomod_root / "patches").mkdir(parents=True)
        (fomod_root / "patches" / "HiResDLC.esp").write_bytes(b"PATCH-AND")
        (fomod_root / "patches" / "AnyPatch.esp").write_bytes(b"PATCH-OR")

        xml_str = """<?xml version="1.0" encoding="utf-16"?>
<config xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">
  <moduleName>VaultSuit Overhaul</moduleName>
  <requiredInstallFiles>
    <folder source="core\\Meshes" destination="Data\\Meshes" priority="0" />
  </requiredInstallFiles>
  <installSteps order="Explicit">
    <installStep name="Quality &amp; DLC">
      <optionalFileGroups order="Explicit">
        <group name="Texture Resolution" type="SelectExactlyOne">
          <plugins order="Explicit">
            <plugin name="4K High-Res">
              <description>Crisp 4K textures</description>
              <image path="fomod\\images\\preview.png" />
              <conditionFlags>
                <flag name="RES">4K</flag>
              </conditionFlags>
              <files>
                <file source="opt_hi\\Textures\\skin.dds" destination="Data\\Textures\\skin.dds" priority="1" />
              </files>
              <typeDescriptor><type name="Recommended" /></typeDescriptor>
            </plugin>
            <plugin name="1K Performance">
              <description>Lightweight 1K textures</description>
              <conditionFlags>
                <flag name="RES">1K</flag>
              </conditionFlags>
              <files>
                <file source="opt_lo\\Textures\\skin.dds" destination="Data\\Textures\\skin.dds" priority="1" />
              </files>
              <typeDescriptor><type name="Optional" /></typeDescriptor>
            </plugin>
          </plugins>
        </group>
        <group name="DLC Support" type="SelectAny">
          <plugins order="Explicit">
            <plugin name="Far Harbor Support">
              <description>Enable Far Harbor compatibility</description>
              <conditionFlags>
                <flag name="DLC_FH">ON</flag>
              </conditionFlags>
              <files />
              <typeDescriptor><type name="Optional" /></typeDescriptor>
            </plugin>
          </plugins>
        </group>
      </optionalFileGroups>
    </installStep>
  </installSteps>
  <conditionalFileInstalls>
    <patterns>
      <pattern>
        <dependencies operator="And">
          <flagDependency flag="RES" value="4K" />
          <flagDependency flag="DLC_FH" value="ON" />
        </dependencies>
        <files>
          <file source="patches\\HiResDLC.esp" destination="Data\\HiResDLC.esp" priority="5" />
        </files>
      </pattern>
      <pattern>
        <dependencies operator="Or">
          <flagDependency flag="RES" value="1K" />
          <flagDependency flag="DLC_FH" value="ON" />
        </dependencies>
        <files>
          <file source="patches\\AnyPatch.esp" destination="Data\\AnyPatch.esp" priority="5" />
        </files>
      </pattern>
    </patterns>
  </conditionalFileInstalls>
</config>
"""
        # Write UTF-16LE with BOM
        (fomod_root / "fomod" / "ModuleConfig.xml").write_bytes(
            b"\xff\xfe" + xml_str.encode("utf-16-le")
        )

        spec = parse_fomod(fomod_root)
        self.assertEqual(spec["module_name"], "VaultSuit Overhaul")
        self.assertEqual(len(spec["steps"]), 1)
        g0 = spec["steps"][0]["groups"][0]
        self.assertEqual(g0["type"], "SelectExactlyOne")
        self.assertTrue(g0["plugins"][0]["default_selected"])
        self.assertFalse(g0["plugins"][1]["default_selected"])
        # Case-insensitive image resolution on Linux
        self.assertEqual(g0["plugins"][0]["image"], "fomod/images/Preview.png")

        # Case 1: 4K + Far Harbor -> triggers BOTH And and Or conditional installs; Data/ stripped
        stage1 = self.root / "stage_4k_fh"
        files1 = install_fomod(fomod_root, {"0:0": [0], "0:1": [0]}, stage1, normalize_case=True)
        norms1 = {norm for _rel, norm, _sz in files1}
        self.assertEqual(
            norms1,
            {"meshes/base.nif", "textures/skin.dds", "hiresdlc.esp", "anypatch.esp"},
        )
        self.assertEqual((stage1 / "textures" / "skin.dds").read_bytes(), b"HI-RES-DDS")
        self.assertFalse((stage1 / "Data").exists())

        # Case 2: 1K without Far Harbor -> triggers ONLY Or conditional install, NOT And
        stage2 = self.root / "stage_1k"
        files2 = install_fomod(fomod_root, {"0:0": [1], "0:1": []}, stage2, normalize_case=True)
        norms2 = {norm for _rel, norm, _sz in files2}
        self.assertEqual(norms2, {"meshes/base.nif", "textures/skin.dds", "anypatch.esp"})
        self.assertEqual((stage2 / "textures" / "skin.dds").read_bytes(), b"LO-RES-DDS")


if __name__ == "__main__":
    unittest.main()
