#!/usr/bin/env bash
# Install VaultLink — Fallout 4 Mod Manager desktop launcher and nxm:// protocol handler.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LAUNCHER="$SCRIPT_DIR/f04mm.py"

if ! command -v python3 >/dev/null 2>&1; then
    echo "Error: python3 is required but was not found on PATH." >&2
    exit 1
fi

PYTHON_BIN="$(command -v python3)"
DATA_HOME="${XDG_DATA_HOME:-$HOME/.local/share}"
APPS_DIR="$DATA_HOME/applications"
APP_DESKTOP="$APPS_DIR/vaultlink-f04mm.desktop"

mkdir -p "$APPS_DIR"
chmod +x "$LAUNCHER" 2>/dev/null || true

ICON_PATH="$SCRIPT_DIR/f04mm/web/favicon.svg"
if [ -f "$ICON_PATH" ]; then
    ICON_ENTRY="$ICON_PATH"
else
    ICON_ENTRY="applications-games"
fi

STARTUP_NOTIFY="true"
if ! "$PYTHON_BIN" -c 'import sys; sys.path.insert(0, sys.argv[1]); from f04mm.desktop import detect_desktop_backends; raise SystemExit(0 if detect_desktop_backends() else 1)' "$SCRIPT_DIR" 2>/dev/null; then
    STARTUP_NOTIFY="false"
fi

cat > "$APP_DESKTOP" <<EOF
[Desktop Entry]
Type=Application
Name=VaultLink — Bethesda Mod Manager
GenericName=Bethesda Mod Manager
Comment=Standalone Linux mod manager for Fallout 4, Skyrim SE/LE, Fallout NV, Fallout 3, and Starfield
Exec="$PYTHON_BIN" "$LAUNCHER"
Path=$SCRIPT_DIR
Icon=$ICON_ENTRY
Terminal=false
Categories=Game;Utility;
Keywords=Fallout;Fallout4;NewVegas;Fallout3;Skyrim;Starfield;Mods;Nexus;FOMOD;Proton;
StartupNotify=$STARTUP_NOTIFY
StartupWMClass=vaultlink-f04mm
EOF

echo "Installed application launcher: $APP_DESKTOP"

echo "Registering nxm:// protocol handler..."
"$PYTHON_BIN" "$LAUNCHER" --register-nxm

if command -v update-desktop-database >/dev/null 2>&1; then
    update-desktop-database "$APPS_DIR" 2>/dev/null || true
fi

for ksycoca in kbuildsycoca6 kbuildsycoca5; do
    if command -v "$ksycoca" >/dev/null 2>&1; then
        "$ksycoca" 2>/dev/null || true
        break
    fi
done

echo "Done! VaultLink is now available in your application menu and registered for nxm:// links."
