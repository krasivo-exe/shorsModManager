"""Bethesda game registry and per-game specifications for VaultLink.

Supports:
  - Fallout 4 (fallout4)
  - Skyrim Special Edition / Anniversary Edition (skyrimse)
  - Fallout: New Vegas (newvegas)
  - Fallout 3 / GOTY (fallout3)
  - Skyrim Legendary Edition / Original (skyrim)
  - Starfield (starfield)
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

DEFAULT_GAME_ID = "fallout4"

GAME_ORDER: tuple[str, ...] = (
    "fallout4",
    "skyrimse",
    "newvegas",
    "fallout3",
    "skyrim",
    "starfield",
)


@dataclass(frozen=True)
class DLCSpec:
    esm: str
    display_name: str
    pattern: str  # case-insensitive regex fragment for matching Nexus requirements/filenames


@dataclass(frozen=True)
class GameSpec:
    id: str
    display_name: str
    short_name: str
    nexus_domain: str
    steam_app_ids: tuple[str, ...]
    steam_folder_names: tuple[str, ...]
    extra_install_dirs: tuple[tuple[str, str], ...]
    exe_name: str
    launcher_exe_name: str = ""
    fallback_launcher_exes: tuple[str, ...] = ()
    data_dir_name: str = "Data"

    # Proton prefix relative paths (under drive_c/users/<user>/)
    documents_subdir: str = ""
    appdata_subdir: str = ""

    # INI configuration
    custom_ini_name: str = ""
    prefs_ini_name: str = ""
    base_ini_name: str = ""
    archive_invalidation_target: str = "custom_ini"  # "custom_ini" | "base_ini" | "none"
    archive_invalidation_ini: dict[str, dict[str, str]] = field(default_factory=dict)
    bsa_redirection_supported: bool = False
    bsa_default_archive_list: tuple[str, ...] = ()
    launcher_file_selection_required: bool = True

    # Plugin / load order engine
    load_order_mode: str = "text_asterisk"  # "text_asterisk" | "text_plain" | "timestamp"
    plugins_txt_name: str = "plugins.txt"
    plugins_txt_uses_asterisk: bool = True
    plugins_txt_includes_official: bool = False
    implicit_masters_only: tuple[str, ...] = ()  # when plugins_txt_includes_official=False, subset always omitted
    ccc_filename: str = ""
    supports_esl: bool = True
    esl_flag: int = 0x0200  # 0x0200 for FO4/SSE; 0x0100 for Starfield; 0 for FO3/FNV/Skyrim LE
    supports_medium_masters: bool = False
    medium_flag: int = 0  # 0x0400 for Starfield
    max_full_plugins: int = 254
    soft_plugin_warning_limit: int = 0  # e.g. 135 for FNV without Mod Limit Fix
    official_masters: tuple[str, ...] = ()
    official_dlcs: tuple[DLCSpec, ...] = ()
    creation_club_prefixes: tuple[str, ...] = ()
    bundled_cc_plugins: tuple[str, ...] = ()
    bundled_cc_label: str = ""
    archive_exts: tuple[str, ...] = (".ba2",)

    # Script extender configuration
    se_name: str = ""
    se_full_name: str = ""
    se_loader_exe: str = ""
    se_steam_loader_dll: str = ""
    se_dll_regex: str = ""
    se_archive_ver_regex: str = ""
    se_silverlock_link_regex: str = ""
    se_plugins_dir: tuple[str, ...] = ()
    se_script_prefix: str = ""
    se_silverlock_url: str = ""
    se_silverlock_archive_url: str = ""
    se_github_repo: str = ""
    se_nexus_mod_id: int | None = None
    se_supports_launcher_shim: bool = True
    se_runtime_version_check: bool = True
    se_extra_root_files: tuple[str, ...] = ()
    se_known_runtimes: dict[str, str] = field(default_factory=dict)

    # LOOT & Nexus UX
    loot_repo: str = ""
    loot_masterlist_urls: tuple[str, ...] = ()
    example_nexus_mod_id: int = 4598


def _loot_urls(repo: str) -> tuple[str, ...]:
    return (
        f"https://raw.githubusercontent.com/loot/{repo}/v0.29/masterlist.yaml",
        f"https://raw.githubusercontent.com/loot/{repo}/v0.26/masterlist.yaml",
        f"https://raw.githubusercontent.com/loot/{repo}/v0.21/masterlist.yaml",
        f"https://raw.githubusercontent.com/loot/{repo}/main/masterlist.yaml",
    )


GAMES: dict[str, GameSpec] = {
    "fallout4": GameSpec(
        id="fallout4",
        display_name="Fallout 4",
        short_name="FO4",
        nexus_domain="fallout4",
        steam_app_ids=("377160",),
        steam_folder_names=("Fallout 4",),
        extra_install_dirs=(
            ("Games/Fallout 4", "Games Folder"),
            ("Games/Heroic/Fallout 4", "Heroic"),
            ("Games/gog/fallout-4", "GOG / Lutris"),
        ),
        exe_name="Fallout4.exe",
        launcher_exe_name="Fallout4Launcher.exe",
        documents_subdir="Fallout4",
        appdata_subdir="Fallout4",
        custom_ini_name="Fallout4Custom.ini",
        prefs_ini_name="Fallout4Prefs.ini",
        base_ini_name="Fallout4.ini",
        archive_invalidation_target="custom_ini",
        archive_invalidation_ini={
            "Archive": {
                "bInvalidateOlderFiles": "1",
                "sResourceDataDirsFinal": "",
            }
        },
        launcher_file_selection_required=True,
        load_order_mode="text_asterisk",
        plugins_txt_name="plugins.txt",
        plugins_txt_uses_asterisk=True,
        plugins_txt_includes_official=False,
        ccc_filename="Fallout4.ccc",
        supports_esl=True,
        esl_flag=0x0200,
        supports_medium_masters=False,
        medium_flag=0,
        max_full_plugins=254,
        official_masters=(
            "Fallout4.esm",
            "DLCRobot.esm",
            "DLCworkshop01.esm",
            "DLCCoast.esm",
            "DLCworkshop02.esm",
            "DLCworkshop03.esm",
            "DLCNukaWorld.esm",
        ),
        official_dlcs=(
            DLCSpec("DLCRobot.esm", "Automatron", r"automatron|dlcrobot"),
            DLCSpec("DLCworkshop01.esm", "Wasteland Workshop", r"wasteland\s*workshop|dlcworkshop01"),
            DLCSpec("DLCCoast.esm", "Far Harbor", r"far\s*harbor|dlccoast"),
            DLCSpec("DLCworkshop02.esm", "Contraptions Workshop", r"contraptions|dlcworkshop02"),
            DLCSpec("DLCworkshop03.esm", "Vault-Tec Workshop", r"vault[\s-]*tec\s*workshop|dlcworkshop03"),
            DLCSpec("DLCNukaWorld.esm", "Nuka-World", r"nuka[\s-]*world|dlcnukaworld"),
        ),
        creation_club_prefixes=("cc",),
        bundled_cc_plugins=(
            "ccBGSFO4044-HellfirePowerArmor.esl",
            "ccBGSFO4046-TesCan.esl",
            "ccBGSFO4096-AS_Enclave.esl",
            "ccBGSFO4110-WS_Enclave.esl",
            "ccBGSFO4115-X02.esl",
            "ccBGSFO4116-HeavyFlamer.esl",
            "ccFSVFO4007-Halloween.esl",
            "ccOTMFO4001-Remnants.esl",
            "ccSBJFO4003-Grenade.esl",
        ),
        bundled_cc_label="Next-Gen CC",
        archive_exts=(".ba2",),
        se_name="F4SE",
        se_full_name="Fallout 4 Script Extender",
        se_loader_exe="f4se_loader.exe",
        se_steam_loader_dll="f4se_steam_loader.dll",
        se_dll_regex=r"^f4se_(\d+)_(\d+)_(\d+)\.dll$",
        se_archive_ver_regex=r"f4se_(\d+)_(\d+)_(\d+)",
        se_silverlock_link_regex=r"f4se_\d+_\d+_\d+\.(?:7z|zip)",
        se_plugins_dir=("F4SE", "Plugins"),
        se_script_prefix="f4se",
        se_silverlock_url="https://f4se.silverlock.org/",
        se_silverlock_archive_url="https://f4se.silverlock.org/archive/",
        se_nexus_mod_id=42147,
        se_supports_launcher_shim=True,
        se_runtime_version_check=True,
        se_known_runtimes={
            "0.7.9": "1.11.240",
            "0.7.8": "1.11.191",
            "0.7.7": "1.11.169",
            "0.7.6": "1.11.159",
            "0.7.5": "1.11.137",
            "0.7.2": "1.10.984",
            "0.7.1": "1.10.980",
            "0.6.23": "1.10.163",
        },
        loot_repo="fallout4",
        loot_masterlist_urls=_loot_urls("fallout4"),
        example_nexus_mod_id=4598,
    ),
    "skyrimse": GameSpec(
        id="skyrimse",
        display_name="Skyrim Special Edition",
        short_name="SSE",
        nexus_domain="skyrimspecialedition",
        steam_app_ids=("489830",),
        steam_folder_names=("Skyrim Special Edition",),
        extra_install_dirs=(
            ("Games/Skyrim Special Edition", "Games Folder"),
            ("Games/Heroic/Skyrim Special Edition", "Heroic"),
            ("Games/gog/skyrim-special-edition", "GOG / Lutris"),
        ),
        exe_name="SkyrimSE.exe",
        launcher_exe_name="SkyrimSELauncher.exe",
        documents_subdir="Skyrim Special Edition",
        appdata_subdir="Skyrim Special Edition",
        custom_ini_name="SkyrimCustom.ini",
        prefs_ini_name="SkyrimPrefs.ini",
        base_ini_name="Skyrim.ini",
        archive_invalidation_target="none",
        archive_invalidation_ini={},
        launcher_file_selection_required=False,
        load_order_mode="text_asterisk",
        plugins_txt_name="Plugins.txt",
        plugins_txt_uses_asterisk=True,
        plugins_txt_includes_official=False,
        ccc_filename="Skyrim.ccc",
        supports_esl=True,
        esl_flag=0x0200,
        supports_medium_masters=False,
        medium_flag=0,
        max_full_plugins=254,
        official_masters=(
            "Skyrim.esm",
            "Update.esm",
            "Dawnguard.esm",
            "HearthFires.esm",
            "Dragonborn.esm",
            "_ResourcePack.esl",
        ),
        official_dlcs=(
            DLCSpec("Dawnguard.esm", "Dawnguard", r"dawnguard"),
            DLCSpec("HearthFires.esm", "Hearthfire", r"hearthfire"),
            DLCSpec("Dragonborn.esm", "Dragonborn", r"dragonborn"),
        ),
        creation_club_prefixes=("cc",),
        bundled_cc_plugins=(
            "ccBGSSSE001-Fish.esm",
            "ccQDRSSE001-SurvivalMode.esl",
            "ccBGSSSE025-AdvDSGS.esm",
            "ccBGSSSE037-Curios.esl",
        ),
        bundled_cc_label="AE Free CC",
        archive_exts=(".bsa",),
        se_name="SKSE64",
        se_full_name="Skyrim Script Extender 64",
        se_loader_exe="skse64_loader.exe",
        se_steam_loader_dll="skse64_steam_loader.dll",
        se_dll_regex=r"^skse64_(\d+)_(\d+)_(\d+)\.dll$",
        se_archive_ver_regex=r"skse64_(\d+)_(\d+)_(\d+)",
        se_silverlock_link_regex=r"skse64_\d+_\d+_\d+(?:_[a-z0-9]+)?\.(?:7z|zip)",
        se_plugins_dir=("SKSE", "Plugins"),
        se_script_prefix="skse",
        se_silverlock_url="https://skse.silverlock.org/",
        se_silverlock_archive_url="https://skse.silverlock.org/download/archive/",
        se_nexus_mod_id=30379,
        se_supports_launcher_shim=True,
        se_runtime_version_check=True,
        se_known_runtimes={
            "2.2.6": "1.6.1170",
            "2.2.5": "1.6.1130",
            "2.2.3": "1.6.640",
            "2.1.5": "1.6.353",
            "2.0.20": "1.5.97",
        },
        loot_repo="skyrimse",
        loot_masterlist_urls=_loot_urls("skyrimse"),
        example_nexus_mod_id=266,
    ),
    "newvegas": GameSpec(
        id="newvegas",
        display_name="Fallout: New Vegas",
        short_name="FNV",
        nexus_domain="newvegas",
        steam_app_ids=("22380", "22490"),
        steam_folder_names=("Fallout New Vegas", "Fallout New Vegas enplczru"),
        extra_install_dirs=(
            ("Games/Fallout New Vegas", "Games Folder"),
            ("Games/Heroic/Fallout New Vegas", "Heroic"),
            ("Games/gog/fallout-new-vegas", "GOG / Lutris"),
        ),
        exe_name="FalloutNV.exe",
        launcher_exe_name="FalloutNVLauncher.exe",
        documents_subdir="FalloutNV",
        appdata_subdir="FalloutNV",
        custom_ini_name="FalloutCustom.ini",
        prefs_ini_name="FalloutPrefs.ini",
        base_ini_name="Fallout.ini",
        archive_invalidation_target="base_ini",
        archive_invalidation_ini={
            "Archive": {
                "bInvalidateOlderFiles": "1",
                "SInvalidationFile": "",
            },
            "General": {
                "bLoadFaceGenHeadEGTFiles": "1",
            },
        },
        bsa_redirection_supported=True,
        bsa_default_archive_list=(
            "Fallout - Textures.bsa",
            "Fallout - Textures2.bsa",
            "Fallout - Meshes.bsa",
            "Fallout - Voices1.bsa",
            "Fallout - Sound.bsa",
            "Fallout - Misc.bsa",
        ),
        launcher_file_selection_required=False,
        load_order_mode="timestamp",
        plugins_txt_name="plugins.txt",
        plugins_txt_uses_asterisk=False,
        plugins_txt_includes_official=True,
        supports_esl=False,
        esl_flag=0,
        supports_medium_masters=False,
        medium_flag=0,
        max_full_plugins=255,
        soft_plugin_warning_limit=135,
        official_masters=(
            "FalloutNV.esm",
            "DeadMoney.esm",
            "HonestHearts.esm",
            "OldWorldBlues.esm",
            "LonesomeRoad.esm",
            "GunRunnersArsenal.esm",
            "ClassicPack.esm",
            "MercenaryPack.esm",
            "TribalPack.esm",
            "CaravanPack.esm",
        ),
        official_dlcs=(
            DLCSpec("DeadMoney.esm", "Dead Money", r"dead\s*money"),
            DLCSpec("HonestHearts.esm", "Honest Hearts", r"honest\s*hearts"),
            DLCSpec("OldWorldBlues.esm", "Old World Blues", r"old\s*world\s*blues"),
            DLCSpec("LonesomeRoad.esm", "Lonesome Road", r"lonesome\s*road"),
            DLCSpec("GunRunnersArsenal.esm", "Gun Runners' Arsenal", r"gun\s*runners"),
            DLCSpec("ClassicPack.esm", "Courier's Stash (Classic)", r"classic\s*pack|courier'?s?\s*stash"),
            DLCSpec("MercenaryPack.esm", "Courier's Stash (Mercenary)", r"mercenary\s*pack"),
            DLCSpec("TribalPack.esm", "Courier's Stash (Tribal)", r"tribal\s*pack"),
            DLCSpec("CaravanPack.esm", "Courier's Stash (Caravan)", r"caravan\s*pack"),
        ),
        creation_club_prefixes=(),
        bundled_cc_plugins=(),
        bundled_cc_label="",
        archive_exts=(".bsa",),
        se_name="xNVSE",
        se_full_name="New Vegas Script Extender (xNVSE)",
        se_loader_exe="nvse_loader.exe",
        se_steam_loader_dll="nvse_steam_loader.dll",
        se_dll_regex=r"^nvse_(\d+)_(\d+)(?:_(\d+))?(?:ng)?\.dll$",
        se_archive_ver_regex=r"(?:x?nvse)[_\-v]*(\d+)[._](\d+)(?:[._](\d+))?",
        se_silverlock_link_regex=r"nvse_\d+_\d+[^\"']*\.(?:7z|zip)",
        se_plugins_dir=("NVSE", "Plugins"),
        se_script_prefix="",
        se_silverlock_url="https://github.com/xNVSE/NVSE/releases",
        se_silverlock_archive_url="",
        se_github_repo="xNVSE/NVSE",
        se_nexus_mod_id=67883,
        se_supports_launcher_shim=True,
        se_runtime_version_check=False,
        se_extra_root_files=("nvse_editor_1_4.dll", "nvse_1_4ng.dll"),
        loot_repo="falloutnv",
        loot_masterlist_urls=_loot_urls("falloutnv"),
        example_nexus_mod_id=51664,
    ),
    "fallout3": GameSpec(
        id="fallout3",
        display_name="Fallout 3",
        short_name="FO3",
        nexus_domain="fallout3",
        steam_app_ids=("22370", "22300"),
        steam_folder_names=("Fallout 3 goty", "Fallout 3"),
        extra_install_dirs=(
            ("Games/Fallout 3 goty", "Games Folder"),
            ("Games/Fallout 3", "Games Folder"),
            ("Games/Heroic/Fallout 3", "Heroic"),
            ("Games/gog/fallout-3", "GOG / Lutris"),
        ),
        exe_name="Fallout3.exe",
        launcher_exe_name="Fallout3Launcher.exe",
        fallback_launcher_exes=("FalloutLauncher.exe",),
        documents_subdir="Fallout3",
        appdata_subdir="Fallout3",
        custom_ini_name="Fallout.ini",
        prefs_ini_name="FalloutPrefs.ini",
        base_ini_name="Fallout.ini",
        archive_invalidation_target="base_ini",
        archive_invalidation_ini={
            "Archive": {
                "bInvalidateOlderFiles": "1",
                "SInvalidationFile": "",
            },
            "General": {
                "bLoadFaceGenHeadEGTFiles": "1",
            },
        },
        bsa_redirection_supported=True,
        bsa_default_archive_list=(
            "Fallout - Textures.bsa",
            "Fallout - Meshes.bsa",
            "Fallout - Voices.bsa",
            "Fallout - Sound.bsa",
            "Fallout - MenuVoices.bsa",
            "Fallout - Misc.bsa",
        ),
        launcher_file_selection_required=False,
        load_order_mode="timestamp",
        plugins_txt_name="plugins.txt",
        plugins_txt_uses_asterisk=False,
        plugins_txt_includes_official=True,
        supports_esl=False,
        esl_flag=0,
        supports_medium_masters=False,
        medium_flag=0,
        max_full_plugins=255,
        official_masters=(
            "Fallout3.esm",
            "Anchorage.esm",
            "ThePitt.esm",
            "BrokenSteel.esm",
            "PointLookout.esm",
            "Zeta.esm",
        ),
        official_dlcs=(
            DLCSpec("Anchorage.esm", "Operation: Anchorage", r"anchorage"),
            DLCSpec("ThePitt.esm", "The Pitt", r"the\s*pitt"),
            DLCSpec("BrokenSteel.esm", "Broken Steel", r"broken\s*steel"),
            DLCSpec("PointLookout.esm", "Point Lookout", r"point\s*lookout"),
            DLCSpec("Zeta.esm", "Mothership Zeta", r"zeta"),
        ),
        creation_club_prefixes=(),
        bundled_cc_plugins=(),
        bundled_cc_label="",
        archive_exts=(".bsa",),
        se_name="FOSE",
        se_full_name="Fallout Script Extender",
        se_loader_exe="fose_loader.exe",
        se_steam_loader_dll="fose_steam_loader.dll",
        se_dll_regex=r"^fose_(\d+)_(\d+)(?:_(\d+))?(?:b|ng)?\.dll$",
        se_archive_ver_regex=r"fose[_\-v]*(\d+)[._](\d+)(?:[._]?b?(\d+))?",
        se_silverlock_link_regex=r"fose_v?\d+[^\"']*\.(?:7z|zip)",
        se_plugins_dir=("FOSE", "Plugins"),
        se_script_prefix="",
        se_silverlock_url="https://fose.silverlock.org/",
        se_silverlock_archive_url="",
        se_nexus_mod_id=8606,
        se_supports_launcher_shim=True,
        se_runtime_version_check=False,
        se_extra_root_files=("fose_editor_1_5.dll", "fose_1_7ng.dll"),
        loot_repo="fallout3",
        loot_masterlist_urls=_loot_urls("fallout3"),
        example_nexus_mod_id=19122,
    ),
    "skyrim": GameSpec(
        id="skyrim",
        display_name="Skyrim (Original / LE)",
        short_name="Skyrim",
        nexus_domain="skyrim",
        steam_app_ids=("72850",),
        steam_folder_names=("Skyrim",),
        extra_install_dirs=(
            ("Games/Skyrim", "Games Folder"),
            ("Games/Skyrim Legendary Edition", "Games Folder"),
        ),
        exe_name="TESV.exe",
        launcher_exe_name="SkyrimLauncher.exe",
        documents_subdir="Skyrim",
        appdata_subdir="Skyrim",
        custom_ini_name="SkyrimCustom.ini",
        prefs_ini_name="SkyrimPrefs.ini",
        base_ini_name="Skyrim.ini",
        archive_invalidation_target="base_ini",
        archive_invalidation_ini={
            "Archive": {
                "bInvalidateOlderFiles": "1",
            }
        },
        launcher_file_selection_required=True,
        load_order_mode="text_plain",
        plugins_txt_name="plugins.txt",
        plugins_txt_uses_asterisk=False,
        plugins_txt_includes_official=True,
        implicit_masters_only=("Skyrim.esm",),
        supports_esl=False,
        esl_flag=0,
        supports_medium_masters=False,
        medium_flag=0,
        max_full_plugins=255,
        official_masters=(
            "Skyrim.esm",
            "Update.esm",
            "Dawnguard.esm",
            "HearthFires.esm",
            "Dragonborn.esm",
        ),
        official_dlcs=(
            DLCSpec("Dawnguard.esm", "Dawnguard", r"dawnguard"),
            DLCSpec("HearthFires.esm", "Hearthfire", r"hearthfire"),
            DLCSpec("Dragonborn.esm", "Dragonborn", r"dragonborn"),
        ),
        creation_club_prefixes=(),
        bundled_cc_plugins=(),
        bundled_cc_label="",
        archive_exts=(".bsa",),
        se_name="SKSE",
        se_full_name="Skyrim Script Extender (Classic 32-bit)",
        se_loader_exe="skse_loader.exe",
        se_steam_loader_dll="skse_steam_loader.dll",
        se_dll_regex=r"^skse_(\d+)_(\d+)_(\d+)\.dll$",
        se_archive_ver_regex=r"skse_(\d+)_(\d+)_(\d+)",
        se_silverlock_link_regex=r"skse_\d+_\d+_\d+\.(?:7z|zip)",
        se_plugins_dir=("SKSE", "Plugins"),
        se_script_prefix="skse",
        se_silverlock_url="https://skse.silverlock.org/",
        se_silverlock_archive_url="https://skse.silverlock.org/download/archive/",
        se_nexus_mod_id=None,
        se_supports_launcher_shim=True,
        se_runtime_version_check=True,
        se_known_runtimes={
            "1.7.3": "1.9.32",
        },
        loot_repo="skyrim",
        loot_masterlist_urls=_loot_urls("skyrim"),
        example_nexus_mod_id=71214,
    ),
    "starfield": GameSpec(
        id="starfield",
        display_name="Starfield",
        short_name="Starfield",
        nexus_domain="starfield",
        steam_app_ids=("1716740",),
        steam_folder_names=("Starfield",),
        extra_install_dirs=(
            ("Games/Starfield", "Games Folder"),
        ),
        exe_name="Starfield.exe",
        launcher_exe_name="",
        documents_subdir="Starfield",
        appdata_subdir="Starfield",
        custom_ini_name="StarfieldCustom.ini",
        prefs_ini_name="StarfieldPrefs.ini",
        base_ini_name="Starfield.ini",
        archive_invalidation_target="custom_ini",
        archive_invalidation_ini={
            "Archive": {
                "bInvalidateOlderFiles": "1",
                "sResourceDataDirsFinal": "",
            }
        },
        launcher_file_selection_required=False,
        load_order_mode="text_asterisk",
        plugins_txt_name="Plugins.txt",
        plugins_txt_uses_asterisk=True,
        plugins_txt_includes_official=False,
        ccc_filename="Starfield.ccc",
        supports_esl=True,
        esl_flag=0x0100,  # Starfield shifted Small/Light Master flag from 0x0200 to 0x0100
        supports_medium_masters=True,
        medium_flag=0x0400,  # Medium Master (FD slot)
        max_full_plugins=253,
        official_masters=(
            "Starfield.esm",
            "ShatteredSpace.esm",
            "Constellation.esm",
            "OldMars.esm",
            "BlueprintShips-Starfield.esm",
            "SFBGS003.esm",
            "SFBGS004.esm",
            "SFBGS006.esm",
            "SFBGS007.esm",
            "SFBGS008.esm",
        ),
        official_dlcs=(
            DLCSpec("ShatteredSpace.esm", "Shattered Space", r"shattered\s*space"),
        ),
        creation_club_prefixes=("sfbgs",),
        bundled_cc_plugins=(),
        bundled_cc_label="",
        archive_exts=(".ba2",),
        se_name="SFSE",
        se_full_name="Starfield Script Extender",
        se_loader_exe="sfse_loader.exe",
        se_steam_loader_dll="",
        se_dll_regex=r"^sfse_(\d+)_(\d+)_(\d+)\.dll$",
        se_archive_ver_regex=r"sfse_(\d+)_(\d+)_(\d+)",
        se_silverlock_link_regex=r"sfse_\d+_\d+_\d+\.(?:7z|zip)",
        se_plugins_dir=("SFSE", "Plugins"),
        se_script_prefix="",
        se_silverlock_url="https://sfse.silverlock.org/",
        se_silverlock_archive_url="https://sfse.silverlock.org/archive/",
        se_github_repo="ianpatt/sfse",
        se_nexus_mod_id=106,
        se_supports_launcher_shim=False,  # Starfield has NO launcher exe; never overwrite Starfield.exe!
        se_runtime_version_check=True,
        se_known_runtimes={
            "0.2.15": "1.14.74",
            "0.2.14": "1.14.70",
            "0.2.11": "1.12.36",
            "0.2.9": "1.12.30",
        },
        loot_repo="starfield",
        loot_masterlist_urls=_loot_urls("starfield"),
        example_nexus_mod_id=106,
    ),
}

_DOMAIN_ALIASES: dict[str, str] = {
    "fallout4": "fallout4",
    "skyrimspecialedition": "skyrimse",
    "skyrimse": "skyrimse",
    "newvegas": "newvegas",
    "falloutnv": "newvegas",
    "fallout3": "fallout3",
    "skyrim": "skyrim",
    "starfield": "starfield",
}


def get_game(game_id: str | None = None) -> GameSpec:
    """Resolve a canonical GameSpec by ID (or alias). Defaults to Fallout 4."""
    if not game_id:
        return GAMES[DEFAULT_GAME_ID]
    key = game_id.strip().lower()
    if key in GAMES:
        return GAMES[key]
    mapped = _DOMAIN_ALIASES.get(key)
    if mapped and mapped in GAMES:
        return GAMES[mapped]
    raise ValueError(
        f"Unknown game '{game_id}'. Supported games: {', '.join(GAME_ORDER)}"
    )


def get_game_by_nexus_domain(domain: str) -> GameSpec | None:
    """Resolve a GameSpec from a Nexus Mods game domain string."""
    if not domain:
        return None
    key = domain.strip().lower()
    mapped = _DOMAIN_ALIASES.get(key)
    if mapped and mapped in GAMES:
        return GAMES[mapped]
    for spec in GAMES.values():
        if spec.nexus_domain.lower() == key:
            return spec
    return None


def list_games() -> list[GameSpec]:
    """Return all supported Bethesda games in display order."""
    return [GAMES[gid] for gid in GAME_ORDER]


def steam_launch_option(spec: GameSpec) -> str:
    """Return the recommended non-destructive Steam Launch Option for launching via Script Extender."""
    if not spec.se_loader_exe:
        return ""
    if spec.launcher_exe_name:
        if spec.id == "fallout4":
            return 'eval $( echo "%command%" | sed "s/Fallout4Launcher.exe/f4se_loader.exe/" )'
        return f"bash -c 'exec \"${{@/{spec.launcher_exe_name}/{spec.se_loader_exe}}}\"' -- %command%"
    return f"bash -c 'exec \"${{@/{spec.exe_name}/{spec.se_loader_exe}}}\"' -- %command%"


def detect_edition(spec: GameSpec, version: str) -> str:
    """Classify a game's human-readable edition from its PE FileVersion string."""
    if not version or version == "unknown":
        return "Unknown"
    parts = [int(p) for p in version.split(".") if p.isdigit()]
    if len(parts) < 3:
        return f"{spec.display_name} ({version})"
    major, minor, build = parts[0], parts[1], parts[2]

    if spec.id == "fallout4":
        if (major, minor) >= (1, 11):
            return f"Next-Gen / Anniversary ({major}.{minor}.{build})"
        if (major, minor) == (1, 10):
            if build >= 980:
                return "Next-Gen Update (1.10.980+)"
            if build == 163:
                return "Pre-Next-Gen (1.10.163)"
        return f"Fallout 4 ({version})"

    if spec.id == "skyrimse":
        if (major, minor, build) == (1, 6, 1179):
            return f"Anniversary / GOG ({major}.{minor}.{build})"
        if (major, minor) >= (1, 6):
            return f"Anniversary / AE ({major}.{minor}.{build})"
        if (major, minor, build) == (1, 5, 97):
            return "Special Edition (1.5.97)"
        return f"Skyrim SE ({version})"

    if spec.id == "fallout3":
        if (major, minor, build) == (1, 7, 0) and len(parts) >= 4 and parts[3] >= 4:
            return f"Steam 1.7.0.{parts[3]} (Anniversary Patcher needed for FOSE)"
        return f"Fallout 3 ({version})"

    if spec.id == "newvegas":
        return f"Fallout: New Vegas ({version})"

    if spec.id == "skyrim":
        return f"Skyrim Classic / LE ({version})"

    if spec.id == "starfield":
        return f"Starfield ({major}.{minor}.{build})"

    return f"{spec.display_name} ({version})"


def game_spec_to_dict(spec: GameSpec) -> dict[str, Any]:
    """Serialize GameSpec to a JSON-safe dictionary for the frontend UI and API."""
    return {
        "id": spec.id,
        "display_name": spec.display_name,
        "short_name": spec.short_name,
        "nexus_domain": spec.nexus_domain,
        "steam_app_ids": list(spec.steam_app_ids),
        "primary_steam_app_id": spec.steam_app_ids[0] if spec.steam_app_ids else "",
        "steam_folder_names": list(spec.steam_folder_names),
        "exe_name": spec.exe_name,
        "launcher_exe_name": spec.launcher_exe_name,
        "documents_subdir": spec.documents_subdir,
        "appdata_subdir": spec.appdata_subdir,
        "custom_ini_name": spec.custom_ini_name,
        "prefs_ini_name": spec.prefs_ini_name,
        "base_ini_name": spec.base_ini_name,
        "archive_invalidation_target": spec.archive_invalidation_target,
        "bsa_redirection_supported": spec.bsa_redirection_supported,
        "load_order_mode": spec.load_order_mode,
        "plugins_txt_name": spec.plugins_txt_name,
        "plugins_txt_uses_asterisk": spec.plugins_txt_uses_asterisk,
        "supports_esl": spec.supports_esl,
        "supports_medium_masters": spec.supports_medium_masters,
        "max_full_plugins": spec.max_full_plugins,
        "soft_plugin_warning_limit": spec.soft_plugin_warning_limit,
        "dlc_total": len(spec.official_dlcs),
        "bundled_cc_label": spec.bundled_cc_label,
        "bundled_cc_total": len(spec.bundled_cc_plugins),
        "se_name": spec.se_name,
        "se_full_name": spec.se_full_name,
        "se_loader_exe": spec.se_loader_exe,
        "se_plugins_dir": "/".join(spec.se_plugins_dir),
        "se_silverlock_url": spec.se_silverlock_url,
        "se_github_repo": spec.se_github_repo,
        "se_nexus_mod_id": spec.se_nexus_mod_id,
        "se_supports_launcher_shim": spec.se_supports_launcher_shim,
        "steam_launch_option": steam_launch_option(spec),
        "loot_repo": spec.loot_repo,
        "example_nexus_mod_id": spec.example_nexus_mod_id,
    }
