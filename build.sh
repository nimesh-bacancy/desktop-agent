#!/bin/bash
# Clean and rebuild WorkPulse Agent (PyInstaller one-file).
# Use a venv with: pip install -r requirements.txt pyinstaller
set -e
cd "$(dirname "$0")"

PY="${PYTHON:-python3}"
if ! command -v "$PY" &>/dev/null; then
    PY="python"
fi

echo "Installing dependencies (includes pyotp for 2FA)..."
"$PY" -m pip install -q -r requirements.txt pyinstaller

echo "Cleaning previous build..."
rm -rf build dist
rm -f WorkPulse.log

echo "Building agent..."
"$PY" -m PyInstaller WorkPulseAgent.spec

# Ensure the one-file binary is runnable from the file manager (single/double-click depends on Files settings)
if [[ -f dist/WorkPulseAgent ]]; then
    chmod +x dist/WorkPulseAgent
fi

# Linux: PyInstaller cannot embed an icon in the ELF binary; ship PNG for menus / .desktop
cp -f assets/workpulse_icon.png dist/workpulse_icon.png 2>/dev/null || true

# Linux: auto-refresh app menu entry (Exec + Icon) so you never have to edit .desktop by hand
AGENT_DIR="$(pwd)"
EXE="${AGENT_DIR}/dist/WorkPulseAgent"
ICON="${AGENT_DIR}/dist/workpulse_icon.png"
_mark_trusted() {
    local f="$1"
    # GNOME/Nautilus: without this, a .desktop may open in a text editor instead of launching on click
    if command -v gio >/dev/null 2>&1; then
        gio set "$f" metadata::trusted true 2>/dev/null || true
    fi
}

_write_desktop() {
    local f="$1"
    mkdir -p "$(dirname "$f")"
    cat > "$f" <<EOF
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
    chmod 644 "$f"
    _mark_trusted "$f"
}

if [[ "$(uname -s)" = Linux ]] && [[ -f "$EXE" ]] && [[ -f "$ICON" ]]; then
    DESKTOP_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/applications"
    DESKTOP_FILE="${DESKTOP_DIR}/workpulse.desktop"
    _write_desktop "$DESKTOP_FILE"
    # Copy next to the binary so you can open dist/ and launch without hunting for the menu entry
    _write_desktop "${AGENT_DIR}/dist/workpulse.desktop"
    if command -v update-desktop-database >/dev/null 2>&1; then
        update-desktop-database "$DESKTOP_DIR" >/dev/null 2>&1 || true
    fi
    echo "Linux launcher updated: $DESKTOP_FILE"
    echo "Also: dist/workpulse.desktop (trusted for GNOME when gio is available)"
fi

echo "Done! Executable: dist/WorkPulseAgent"
echo "Icon: Windows/macOS use assets/workpulse.ico in the exe. Linux: menu entry refreshed on each build (workpulse.desktop)."
echo "Linux click tip: In Files, most setups use double-click to run a file; use dist/workpulse.desktop or launch from Activities."
echo "If a .desktop opens as text: right-click → Allow Launching (GNOME), or run: gio set FILE metadata::trusted true"
echo "Tip: on Windows use the same script from Git Bash or adjust PY/python path."
