#!/bin/bash
# Adds BoofDrive to the Mint menu and starts it at login. Undo with: ./install.sh --remove
set -e
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
menu="${XDG_DATA_HOME:-$HOME/.local/share}/applications/boofdrive.desktop"
auto="${XDG_CONFIG_HOME:-$HOME/.config}/autostart/boofdrive.desktop"
if [ "$1" = "--remove" ]; then
    rm -f "$menu" "$auto"
    echo "Removed the menu entry and autostart. Settings and history were left alone."
    exit 0
fi
mkdir -p "$(dirname "$menu")" "$(dirname "$auto")"
cat > "$menu" <<DESKTOP
[Desktop Entry]
Type=Application
Name=BoofDrive
Comment=Sync folders with OneDrive when you choose to
Exec=python3 "$here/run.py"
Icon=$here/boofdrive/icons/boofdrive.svg
Categories=Utility;FileTools;
DESKTOP
cp "$menu" "$auto"
echo "Installed. Find BoofDrive in the menu; it will also start at login."
