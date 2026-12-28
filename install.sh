#!/usr/bin/env bash
# One-line installer for VaultLink / Shor's Mod Manager on Linux.
#
# Install:
#   curl -fsSL https://raw.githubusercontent.com/krasivo-exe/shorsModManager/main/install.sh | bash
#
# Uninstall (keeps your mods, staging, and config in ~/.config & ~/.local/share/f04mm):
#   curl -fsSL https://raw.githubusercontent.com/krasivo-exe/shorsModManager/main/install.sh | bash -s -- --uninstall

set -euo pipefail

REPO_OWNER="krasivo-exe"
REPO_NAME="shorsModManager"
REPO_URL="https://github.com/${REPO_OWNER}/${REPO_NAME}"

DATA_HOME="${XDG_DATA_HOME:-$HOME/.local/share}"
INSTALL_DIR="${SHORSMM_INSTALL_DIR:-$DATA_HOME/shors-mod-manager}"
BIN_DIR="${SHORSMM_BIN_DIR:-$HOME/.local/bin}"
APPS_DIR="$DATA_HOME/applications"
VERSION="${SHORSMM_VERSION:-latest}"

UNINSTALL=0
SKIP_DESKTOP=0
SKIP_CHECKSUM="${SHORSMM_SKIP_CHECKSUM:-0}"

for arg in "$@"; do
    case "$arg" in
        --uninstall) UNINSTALL=1 ;;
        --no-desktop) SKIP_DESKTOP=1 ;;
        --skip-checksum) SKIP_CHECKSUM=1 ;;
        --help|-h)
            cat <<EOF
VaultLink / Shor's Mod Manager Installer

Usage:
  curl -fsSL https://raw.githubusercontent.com/${REPO_OWNER}/${REPO_NAME}/main/install.sh | bash
  curl -fsSL https://raw.githubusercontent.com/${REPO_OWNER}/${REPO_NAME}/main/install.sh | bash -s -- [options]

Options:
  --uninstall      Remove installed application files, symlinks, and .desktop entries
                   (preserves your mods, downloads, and ~/.config/f04mm settings)
  --no-desktop     Skip installing the desktop menu launcher and nxm:// handler
  --skip-checksum  Skip SHA256SUMS.txt verification (not recommended)
  -h, --help       Show this help message

Environment variables:
  SHORSMM_INSTALL_DIR  Target directory (default: \$XDG_DATA_HOME/shors-mod-manager)
  SHORSMM_BIN_DIR      CLI symlink directory (default: ~/.local/bin)
  SHORSMM_VERSION      Release tag (e.g. v1.0.0) or "latest" (default: latest)
EOF
            exit 0
            ;;
        *)
            echo "Unknown option: $arg" >&2
            exit 1
            ;;
    esac
done

info()  { printf '\033[1;32m==>\033[0m %s\n' "$*"; }
warn()  { printf '\033[1;33m[warn]\033[0m %s\n' "$*" >&2; }
error() { printf '\033[1;31m[error]\033[0m %s\n' "$*" >&2; }

if [ "$UNINSTALL" -eq 1 ]; then
    info "Uninstalling VaultLink from $INSTALL_DIR..."
    rm -rf "$INSTALL_DIR"
    rm -f "$BIN_DIR/vaultlink" "$BIN_DIR/shors-mod-manager" "$BIN_DIR/f04mm"
    rm -f "$APPS_DIR/vaultlink-f04mm.desktop" "$APPS_DIR/vaultlink-nxm.desktop"
    MIMEAPPS="${XDG_CONFIG_HOME:-$HOME/.config}/mimeapps.list"
    if [ -f "$MIMEAPPS" ]; then
        sed -i '/vaultlink-nxm\.desktop/d' "$MIMEAPPS" 2>/dev/null || true
    fi
    if command -v update-desktop-database >/dev/null 2>&1 && [ -d "$APPS_DIR" ]; then
        update-desktop-database "$APPS_DIR" 2>/dev/null || true
    fi
    for ksycoca in kbuildsycoca6 kbuildsycoca5; do
        if command -v "$ksycoca" >/dev/null 2>&1; then
            "$ksycoca" 2>/dev/null || true
            break
        fi
    done
    info "Uninstalled! Your mods and config in ~/.config/f04mm and ~/.local/share/f04mm were preserved."
    exit 0
fi

# Verify core prerequisites
for cmd in curl tar python3; do
    if ! command -v "$cmd" >/dev/null 2>&1; then
        error "Required command '$cmd' was not found on PATH."
        exit 1
    fi
done

if ! python3 -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)'; then
    error "Python 3.10 or newer is required (found: $(python3 --version 2>&1))."
    exit 1
fi

TMP_DIR="$(mktemp -d -t shorsmm-install-XXXXXX)"
cleanup() {
    rm -rf "$TMP_DIR"
}
trap cleanup EXIT

TARBALL="$TMP_DIR/app.tar.gz"
SUMS_FILE="$TMP_DIR/SHA256SUMS.txt"
DOWNLOADED_FROM=""

if [ "$VERSION" = "latest" ]; then
    RELEASE_URL="${REPO_URL}/releases/latest/download/shors-mod-manager.tar.gz"
    SUMS_URL="${REPO_URL}/releases/latest/download/SHA256SUMS.txt"
else
    RELEASE_URL="${REPO_URL}/releases/download/${VERSION}/shors-mod-manager.tar.gz"
    SUMS_URL="${REPO_URL}/releases/download/${VERSION}/SHA256SUMS.txt"
fi

info "Downloading VaultLink (${VERSION})..."
if curl -fsSL "$RELEASE_URL" -o "$TARBALL" 2>/dev/null; then
    DOWNLOADED_FROM="release"
    if [ "$SKIP_CHECKSUM" != "1" ]; then
        if ! command -v sha256sum >/dev/null 2>&1; then
            error "sha256sum is required to verify release integrity (pass --skip-checksum to override)."
            exit 1
        fi
        if ! curl -fsSL "$SUMS_URL" -o "$SUMS_FILE" 2>/dev/null; then
            error "Failed to download SHA256SUMS.txt from $SUMS_URL (pass --skip-checksum to override)."
            exit 1
        fi
        EXPECTED_HASH="$(awk '/shors-mod-manager\.tar\.gz/{print $1; exit}' "$SUMS_FILE")"
        if [ -z "$EXPECTED_HASH" ]; then
            error "SHA256SUMS.txt did not contain an entry for shors-mod-manager.tar.gz."
            exit 1
        fi
        ACTUAL_HASH="$(sha256sum "$TARBALL" | awk '{print $1}')"
        if [ "$EXPECTED_HASH" != "$ACTUAL_HASH" ]; then
            error "SHA256 checksum mismatch! Expected $EXPECTED_HASH, got $ACTUAL_HASH."
            exit 1
        fi
        info "Verified SHA256 checksum."
    else
        warn "Skipping SHA256 checksum verification (--skip-checksum)."
    fi
else
    if [ "$VERSION" != "latest" ]; then
        error "Failed to download release $VERSION from $RELEASE_URL"
        exit 1
    fi
    warn "No GitHub Release archive published yet; downloading latest main branch..."
    MAIN_URL="${REPO_URL}/archive/refs/heads/main.tar.gz"
    curl -fsSL "$MAIN_URL" -o "$TARBALL"
    DOWNLOADED_FROM="main"
fi

EXTRACT_DIR="$TMP_DIR/extracted"
mkdir -p "$EXTRACT_DIR"
tar -xzf "$TARBALL" -C "$EXTRACT_DIR"

# Locate the extracted source root containing f04mm.py
SRC_ROOT=""
if [ -f "$EXTRACT_DIR/f04mm.py" ]; then
    SRC_ROOT="$EXTRACT_DIR"
else
    for candidate in "$EXTRACT_DIR"/*; do
        if [ -d "$candidate" ] && [ -f "$candidate/f04mm.py" ]; then
            SRC_ROOT="$candidate"
            break
        fi
    done
fi

if [ -z "$SRC_ROOT" ]; then
    error "Downloaded archive did not contain f04mm.py."
    exit 1
fi

info "Installing to $INSTALL_DIR..."
mkdir -p "$(dirname "$INSTALL_DIR")"
STAGE_DIR="${INSTALL_DIR}.new.$$"
rm -rf "$STAGE_DIR"
mkdir -p "$STAGE_DIR"

cp -R "$SRC_ROOT/f04mm" "$STAGE_DIR/f04mm"
cp "$SRC_ROOT/f04mm.py" "$STAGE_DIR/f04mm.py"
[ -f "$SRC_ROOT/install_desktop.sh" ] && cp "$SRC_ROOT/install_desktop.sh" "$STAGE_DIR/install_desktop.sh"
[ -f "$SRC_ROOT/README.md" ] && cp "$SRC_ROOT/README.md" "$STAGE_DIR/README.md"
[ -f "$SRC_ROOT/LICENSE" ] && cp "$SRC_ROOT/LICENSE" "$STAGE_DIR/LICENSE"

chmod +x "$STAGE_DIR/f04mm.py"
[ -f "$STAGE_DIR/install_desktop.sh" ] && chmod +x "$STAGE_DIR/install_desktop.sh"

# Cleanly swap in the new installation
rm -rf "$INSTALL_DIR"
mv "$STAGE_DIR" "$INSTALL_DIR"

# Install convenient CLI symlinks
mkdir -p "$BIN_DIR"
ln -sfn "$INSTALL_DIR/f04mm.py" "$BIN_DIR/vaultlink"
ln -sfn "$INSTALL_DIR/f04mm.py" "$BIN_DIR/shors-mod-manager"
info "Linked commands: $BIN_DIR/vaultlink and $BIN_DIR/shors-mod-manager"

if [ "$SKIP_DESKTOP" -eq 0 ] && [ -f "$INSTALL_DIR/install_desktop.sh" ]; then
    info "Installing desktop launcher & nxm:// handler..."
    "$INSTALL_DIR/install_desktop.sh"
fi

# Check desktop WebView runtime & archive tools and print distro-specific hints
HAS_WEBVIEW=0
if python3 -c 'import sys; sys.path.insert(0, sys.argv[1]); from f04mm.desktop import detect_desktop_backends; raise SystemExit(0 if detect_desktop_backends() else 1)' "$INSTALL_DIR" 2>/dev/null; then
    HAS_WEBVIEW=1
fi

DISTRO_ID=""
if [ -r /etc/os-release ]; then
    # shellcheck disable=SC1091
    DISTRO_ID="$(. /etc/os-release && printf '%s' "${ID:-} ${ID_LIKE:-}" | tr '[:upper:]' '[:lower:]')"
fi

IS_IMMUTABLE=0
if [ -f /etc/steamos-release ] || [ -e /run/ostree-booted ]; then
    IS_IMMUTABLE=1
fi
case "$DISTRO_ID" in
    *steamos*|*bazzite*|*silverblue*|*kinoite*|*aurora*|*bluefin*)
        IS_IMMUTABLE=1
        ;;
esac

if [ "$HAS_WEBVIEW" -eq 0 ]; then
    if [ "$IS_IMMUTABLE" -eq 1 ]; then
        info "SteamOS / immutable Linux detected — VaultLink will auto-open in your default browser (no sudo or rootfs changes needed)."
    else
        warn "No native desktop WebView runtime detected (VaultLink will auto-open in your default browser)."
        case "$DISTRO_ID" in
            *arch*|*manjaro*|*cachyos*|*endeavouros*)
                echo "  Optional: for a standalone native window on Arch Linux, run:"
                echo "    sudo pacman -S python-gobject webkit2gtk-4.1 7zip unrar xdg-utils desktop-file-utils"
                ;;
            *fedora*|*rhel*)
                echo "  Optional: for a standalone native window on Fedora, run:"
                echo "    sudo dnf install python3-gobject webkit2gtk4.1 p7zip p7zip-plugins unrar"
                ;;
            *debian*|*ubuntu*|*mint*|*pop*)
                echo "  Optional: for a standalone native window on Linux Mint / Ubuntu / Debian, run:"
                echo "    sudo apt install python3-gi gir1.2-webkit2-4.1 p7zip-full unrar"
                echo "    (Linux Mint 21 / Ubuntu 22.04: use gir1.2-webkit2-4.0 instead of 4.1)"
                ;;
            *)
                echo "  Optional: install GTK3/WebKit2GTK (python-gobject + webkit2gtk-4.1) or PyQt6 WebEngine for a native window."
                ;;
        esac
    fi
fi

# Always check .7z / .rar extractors (required for Nexus Collections manifests and most Bethesda mods)
ARCHIVE_STATUS="$(python3 -c '
import sys
sys.path.insert(0, sys.argv[1])
from f04mm.archive import detect_archive_tools
t = detect_archive_tools()
if not t.get("supports_7z"):
    print("missing_7z")
elif not t.get("has_full_rar"):
    print("missing_rar")
else:
    print("ok")
' "$INSTALL_DIR" 2>/dev/null || echo "ok")"

if [ "$ARCHIVE_STATUS" = "missing_7z" ]; then
    warn "No .7z extractor detected (required for Nexus Collections manifests and .7z mods)."
    if [ "$IS_IMMUTABLE" -eq 1 ]; then
        echo "  SteamOS / immutable Linux: drop the official static '7zzs' binary from 7-zip.org into ~/.local/share/f04mm/bin/"
    else
        case "$DISTRO_ID" in
            *debian*|*ubuntu*|*mint*|*pop*)
                echo "  Install on Linux Mint / Ubuntu: sudo apt install p7zip-full unrar"
                ;;
            *arch*|*manjaro*|*cachyos*|*endeavouros*)
                echo "  Install on Arch Linux: sudo pacman -S 7zip unrar"
                ;;
            *fedora*|*rhel*)
                echo "  Install on Fedora: sudo dnf install p7zip p7zip-plugins unrar"
                ;;
        esac
    fi
elif [ "$ARCHIVE_STATUS" = "missing_rar" ]; then
    if [ "$IS_IMMUTABLE" -eq 1 ]; then
        info ".7z extraction ready (bsdtar). For full RAR5 mod support on SteamOS, you can place static '7zzs' in ~/.local/share/f04mm/bin/."
    else
        case "$DISTRO_ID" in
            *debian*|*ubuntu*|*mint*|*pop*)
                warn "Full .rar extractor not detected — for .rar mods on Linux Mint / Ubuntu, run: sudo apt install unrar"
                ;;
            *arch*|*manjaro*|*cachyos*|*endeavouros*)
                warn "Full .rar extractor not detected — for .rar mods on Arch, run: sudo pacman -S unrar"
                ;;
        esac
    fi
fi

case ":${PATH}:" in
    *":${BIN_DIR}:"*) ;;
    *)
        warn "$BIN_DIR is not currently in your PATH. Add this to your shell profile (~/.bashrc or ~/.zshrc):"
        echo "  export PATH=\"\$HOME/.local/bin:\$PATH\""
        ;;
esac

echo ""
info "VaultLink installed successfully (${DOWNLOADED_FROM})!"
echo "  Run now:  $BIN_DIR/vaultlink"
echo "  Or launch 'VaultLink' from your desktop application menu."
