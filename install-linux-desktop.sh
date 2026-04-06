#!/bin/bash
# Optional: same .desktop install as build.sh (for fixing the menu without a full rebuild).
# On Linux, `bash build.sh` already updates ~/.local/share/applications/workpulse.desktop automatically.

set -e
AGENT_DIR="$(cd "$(dirname "$0")" && pwd)"
EXE="${AGENT_DIR}/dist/WorkPulseAgent"
# Prefer icon next to the binary (build.sh copies it there); fallback to assets
if [[ -f "${AGENT_DIR}/dist/workpulse_icon.png" ]]; then
    ICON="${AGENT_DIR}/dist/workpulse_icon.png"
else
    ICON="${AGENT_DIR}/assets/workpulse_icon.png"
fi
DESKTOP_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/applications"
DESKTOP_FILE="${DESKTOP_DIR}/workpulse.desktop"

if [[ ! -x "$EXE" ]]; then
    echo "Executable not found: $EXE"
    echo "Build first:  cd \"$AGENT_DIR\" && bash build.sh"
    exit 1
fi
if [[ ! -f "$ICON" ]]; then
    echo "Icon not found: $ICON"
    exit 1
fi

chmod +x "$EXE" 2>/dev/null || true
mkdir -p "$DESKTOP_DIR"
cat > "$DESKTOP_FILE" <<EOF
[Desktop Entry]
Name=WorkPulse Agent
Comment=HRMS desktop time tracking
Exec=$EXE
Icon=$ICON
Terminal=false
Type=Application
Categories=Office;
DBusActivatable=false
StartupNotify=false
EOF

chmod 644 "$DESKTOP_FILE"
if command -v gio >/dev/null 2>&1; then
    gio set "$DESKTOP_FILE" metadata::trusted true 2>/dev/null || true
fi
echo "Installed: $DESKTOP_FILE"
echo "  Exec=$EXE"
echo "  Icon=$ICON"
echo "If the icon does not appear immediately, log out and back in, or run: update-desktop-database $DESKTOP_DIR"
