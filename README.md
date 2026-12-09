# VaultLink — Bethesda Mod Manager for Linux

A **standalone Linux desktop** mod manager for Bethesda games built specifically for Steam Proton, Flatpak Steam, Wine/Lutris, and SteamOS — independent of your web browser, with zero `pip` dependencies required.

### Supported Games
| Game | Steam App ID(s) | Script Extender | Load Order Engine | LOOT Masterlist |
|---|---|---|---|---|
| **Fallout 4** | `377160` | F4SE | `*Plugins.txt` + ESL (`FE`) | `loot/fallout4` |
| **Skyrim Special Edition / AE** | `489830` | SKSE64 | `*Plugins.txt` + `Skyrim.ccc` + ESL (`FE`) | `loot/skyrimse` |
| **Fallout: New Vegas** | `22380`, `22490` | xNVSE (GitHub + Nexus) | Timestamp (`mtime`) + plain `plugins.txt` | `loot/falloutnv` |
| **Fallout 3 / GOTY** | `22370`, `22300` | FOSE | Timestamp (`mtime`) + plain `plugins.txt` | `loot/fallout3` |
| **Skyrim (Original / LE)** | `72850` | SKSE | Plain `plugins.txt` + `loadorder.txt` | `loot/skyrim` |
| **Starfield** | `1716740` | SFSE (Launch Options) | `*Plugins.txt` + Medium (`FD`) + Light (`FE`) | `loot/starfield` |

Each game gets its own **isolated SQLite database, staging folder, downloads folder, vanilla backups, and LOOT cache**, with a one-click **Game Switcher** in the sidebar and automatic `nxm://` game routing.

## Why VaultLink?
Vortex runs through Wine/Proton and frequently breaks on Linux with broken symlinks, case-sensitivity bugs, missing `compatdata` detection, and flaky `nxm://` protocol handling. VaultLink runs natively on Linux inside its own standalone GTK/WebKit desktop window (completely independent of your browser) and handles every Linux/Proton quirk automatically.

## Features
- **Standalone Native Desktop Window & Zero-Friction SteamOS Support**: Opens in its own OS window with its own icon, taskbar entry, and lifecycle when a native WebView (GTK/WebKit or Qt WebEngine) is available. On **SteamOS (Steam Machine & Steam Deck)** and immutable Linux distros without a native WebView runtime, VaultLink automatically falls back to your default browser with single-instance reuse — 100% user-space, zero `sudo`, and survives OS updates intact (with automatic `1200×740` window sizing only when a handheld Steam Deck is detected). External Nexus links automatically open in your system browser so your Nexus login & `nxm://` downloads work seamlessly.
- **Full Multi-Game Bethesda Support & Scan All Games Modal**: Auto-discovers **Fallout 4**, **Skyrim SE/AE (incl. GOG)**, **Fallout: New Vegas**, **Fallout 3 / GOTY**, **Skyrim LE**, and **Starfield** across native Steam, Flatpak Steam, Snap Steam, Heroic/GOG, and custom `libraryfolders.vdf` libraries — each with its own isolated database, staging folder, downloads, and load order, plus 1-click multi-game setup and automatic `nxm://` game routing.
- **Security Hardening**:
  - Per-session random local API auth token (`HttpOnly; SameSite=Strict` session cookie + `X-VaultLink-Token` header) plus strict loopback `Host`, `Origin`, `Sec-Fetch-Site`, and CSP headers to block CSRF, DNS rebinding, and unauthorized local process access.
  - Linux OS keyring storage (`secret-tool` / Secret Service) for your Nexus API key with atomic `0600` `config.json` fallback.
  - Zip-Slip, symlink-escape, decompression bomb (size & file count caps), FOMOD XML DTD/entity-expansion, and HTTPS-only anti-SSRF CDN download guards, plus fail-closed SHA-256 verification in `install.sh`.
- **Game-Tailored Linux Modding Readiness Checker & One-Click Auto-Fixer**:
  - Verifies game executable, `Data/`, DLCs, Creation Club bundles, and game edition (FO4 Pre-Next-Gen `1.10.163` vs Next-Gen `1.10.980+`, Skyrim SE `1.5.97` vs AE `1.6.1170` vs GOG `1.6.1179`, FO3 `1.7.0.4` Anniversary Patcher warning, Starfield `1.12.30+` native `Plugins.txt`).
  - **Fallout 3 & Fallout: New Vegas**: 1-click **BSA Redirection** (generates valid `ArchiveInvalidationInvalidated!.bsa`, updates `SArchiveList` & `bLoadFaceGenHeadEGTFiles=1`), PE **4GB Patch (`LARGE_ADDRESS_AWARE`)** detection, FO3 multi-core freeze fix (`bUseThreadedAI=1`, `iNumHWThreads=2`), and NVSE stability plugin detection (JIP LN NVSE, JohnnyGuitar, NVTF, Mod Limit Fix).
  - **Skyrim LE & SE/AE**: 1-click **SKSE.ini** memory patch for Classic Skyrim LE, Address Library & SSE Engine Fixes detection, and `Skyrim.ccc` + ESL (`FE`) support.
  - **Starfield**: `StarfieldCustom.ini` archive invalidation, `StarfieldPrefs.ini` `bEnableVSync` & borderless fullscreen handling, Medium (`FD`) & shifted Light (`FE`) master slots, `Plugins.txt` case deduplication, and safe backup/migration of stray loose files in `Documents/My Games/Starfield/Data`.
  - Locates and creates Proton prefix config directories, detects & merges Linux **case-colliding directories** (`Textures/` vs `textures/`), manages Script Extenders (`F4SE`, `SKSE64`, `xNVSE`, `FOSE`, `SKSE`, `SFSE`), and registers the Linux `nxm://` protocol handler.
- **Nexus Mods Integration (Free & Premium Accounts)**:
  - Log in securely with your **Nexus Personal API Key** (shows username, Premium/Free status, and live hourly/daily API rate limits).
  - Paste any **Nexus Mod URL**, **Mod ID**, or **`nxm://` URI** to inspect mod details and categorized files.
  - **Premium accounts**: One-click direct downloads right inside VaultLink.
  - **Free accounts**: One-click "Download via Nexus (NXM)" opens the exact file page in your browser, where clicking **Slow Download** triggers VaultLink's registered Linux `nxm://` handler to download automatically — or drag-and-drop manually downloaded archives directly into the window.
- **Smart Archive Extraction & Full FOMOD Installer Wizard**:
  - Supports `.zip` (built-in) plus `.7z`, `.rar`, `.tar.*` via `bsdtar`, `7z`, or `unrar`.
  - Automatically detects and unwraps `Data/` and wrapper folders.
  - Full interactive multi-step **FOMOD `ModuleConfig.xml` Wizard** with preview images, descriptions, selection validation, and conditional flag installs.
- **Safe Staging, Case-Insensitive Deployment & Conflict Resolution**:
  - Keeps every mod isolated in its own staging folder.
  - Deploys via **Symlinks** (cross-filesystem friendly for `/mnt` Steam libraries), **Hardlinks**, or **Copy**.
  - Matches existing casing inside `Data/` so Linux never ends up with duplicate `Textures`/`textures` folders.
  - Automatically backs up any overwritten vanilla files and restores them cleanly on uninstall or purge.
- **Plugin Load Order Manager**:
  - Reads binary `TES4` headers directly from `.esm`/`.esl`/`.esp` files to detect Master flags, ESL light-plugin flags, and required `MAST` dependencies (warning on missing masters and tracking the 254 full-plugin limit).

## Quick Start

### One-Line Linux Install (`curl`)
```bash
curl -fsSL https://raw.githubusercontent.com/krasivo-exe/shorsModManager/main/install.sh | bash
```
Or, once a GitHub Release is published:
```bash
curl -fsSL https://github.com/krasivo-exe/shorsModManager/releases/latest/download/install.sh | bash
```
To uninstall later (your mods, downloads, and `~/.config/f04mm` settings are preserved):
```bash
curl -fsSL https://raw.githubusercontent.com/krasivo-exe/shorsModManager/main/install.sh | bash -s -- --uninstall
```

### Requirements
- Linux with **Python 3.10+** (pure stdlib backend — zero `pip` packages required)
- Native WebView runtime for the standalone window (already pre-installed on most Linux Mint / Ubuntu desktops; if missing, install with one command):
  - **Arch / EndeavourOS / CachyOS / Manjaro**: `sudo pacman -S python-gobject webkit2gtk-4.1 7zip unrar xdg-utils desktop-file-utils`
  - **Linux Mint 22 / Ubuntu 24.04 / Debian**: `sudo apt install python3-gi gir1.2-webkit2-4.1 p7zip-full`
  - **Linux Mint 21 / Ubuntu 22.04**: `sudo apt install python3-gi gir1.2-webkit2-4.0 p7zip-full`
  - **Fedora**: `sudo dnf install python3-gobject webkit2gtk4.1 p7zip p7zip-plugins`
  - *(Also automatically supports GTK4/WebKit 6.0, `pywebview`, or PyQt6/PySide6 WebEngine if installed.)*
- Optional for `.7z` / `.rar` archives: `7zip` (`7z`), `unrar`, or `bsdtar` (`libarchive`) — `.zip` works out of the box.

### Launch the Standalone Desktop App
```bash
./f04mm.py
```
*(On some NVIDIA driver setups, if the WebKit window renders blank, run `./f04mm.py --software-render`.)*

### Optional: Install Application Menu Launcher & `nxm://` Handler
```bash
./install_desktop.sh
```
Or register the `nxm://` handler directly from inside the app (**Setup & Health** → **Register `nxm://` Handler**) or via CLI:
```bash
./f04mm.py --register-nxm
```

### CLI Options
```bash
./f04mm.py --help
./f04mm.py --check                # Run Fallout 4 modding health checks & detect desktop backends
./f04mm.py --software-render      # Disable WebKit GPU compositing (NVIDIA fallback)
./f04mm.py --devtools             # Enable WebView inspector inside the desktop window
./f04mm.py --browser              # Open in your default web browser instead of standalone window
./f04mm.py --headless             # Run local backend only without opening any window
./f04mm.py --nxm "nxm://..."      # Forward an NXM link to the running app
```

## Connecting Your Nexus Mods Account
1. Open the **Nexus Mods** tab in VaultLink.
2. Click **Get Personal API Key** (opens `https://www.nexusmods.com/users/myaccount?tab=api` in your browser).
3. Scroll to **Personal API Key**, click **Request an API Key** (if not generated yet), copy it, and paste it into VaultLink.
4. Click **Sign In**. Your key is stored locally in `~/.config/f04mm/config.json` with `0600` (user-only) permissions.

## Running the Automated Tests
```bash
python3 -m unittest discover -s tests -t . -v
```

## License
Released under the [MIT License](LICENSE).
