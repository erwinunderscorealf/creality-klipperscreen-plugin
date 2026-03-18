#!/usr/bin/env bash
# Creality Cloud KlipperScreen Plugin — Uninstaller
set -euo pipefail

KS_DIR="$HOME/KlipperScreen"
KS_CONF="$HOME/printer_data/config/KlipperScreen.conf"

GREEN='\033[0;32m'; NC='\033[0m'
info() { echo -e "${GREEN}[INFO]${NC}  $*"; }

info "Removing panel and API files…"
rm -f "$KS_DIR/panels/creality_cloud.py"
rm -f "$KS_DIR/ks_includes/creality_cloud_api.py"

info "Removing icons…"
for theme_dir in "$KS_DIR/styles"/*/images; do
    rm -f "$theme_dir/creality_cloud.svg"
    rm -f "$theme_dir/cc_gcodes.svg"
    rm -f "$theme_dir/cc_library.svg"
done

info "Removing menu entry from KlipperScreen.conf…"
if [[ -f "$KS_CONF" ]]; then
    # Remove the 4-line menu block
    sed -i '/^\[menu __main creality_cloud\]/,/^panel: creality_cloud/d' "$KS_CONF"
fi

info "Restarting KlipperScreen…"
sudo systemctl restart KlipperScreen || true

echo ""
echo "Plugin removed. Your credentials and material profiles in"
echo "~/creality-klipper-plugin/ were NOT deleted."
echo "Remove that directory manually if you want a clean uninstall."
