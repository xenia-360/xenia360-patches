#!/usr/bin/env bash
# Xenia360 Patch Studio (Linux). Sets itself up on first run, then opens.
#   ./studio.sh            open the Studio
#   ./studio.sh --install  also add "Xenia360 Patch Studio" to the app menu
set -euo pipefail
cd "$(dirname "$0")"
here="$(pwd)"
venv="$here/.venv"
if [ ! -x "$venv/bin/python" ] || ! "$venv/bin/python" -c "import PySide6, capstone, keystone, xxhash" 2>/dev/null; then
    echo "First run: setting up Patch Studio (a few minutes, needs internet once)..."
    python3 -m venv "$venv"
    "$venv/bin/python" -m pip install --quiet --upgrade pip
    "$venv/bin/python" -m pip install --quiet -r tools/requirements.txt
fi
# The game unpacker (x360dump): build it if Rust is installed, else download it.
if [ ! -x tools/bin/x360dump ]; then
    mkdir -p tools/bin
    if command -v cargo >/dev/null 2>&1; then
        echo "Building the game unpacker (x360dump)..."
        cargo build --quiet --release --manifest-path tools/x360dump/Cargo.toml
        cp tools/x360dump/target/release/x360dump tools/bin/x360dump
    else
        echo "Downloading the game unpacker (x360dump)..."
        curl -fsSL -o tools/bin/x360dump \
            https://github.com/xenia-360/xenia360-patches/releases/download/x360dump-v1.0.0/x360dump-linux-x86_64
        chmod +x tools/bin/x360dump
    fi
fi
if [ "${1:-}" = "--install" ]; then
    apps="${XDG_DATA_HOME:-$HOME/.local/share}/applications"
    mkdir -p "$apps"
    cat > "$apps/xenia360-patch-studio.desktop" <<DESKTOP
[Desktop Entry]
Type=Application
Name=Xenia360 Patch Studio
Comment=Make, test and publish Xenia game patches
Exec=$here/studio.sh
Icon=$here/tools/studio-icon.svg
Terminal=false
Categories=Development;Game;
DESKTOP
    echo "Added Xenia360 Patch Studio to your application menu."
fi
exec "$venv/bin/python" tools/studio.py
