#!/usr/bin/env bash
# Load the patched driver and firmware, starting from a switched-off chip.
set -euo pipefail
. "$(dirname "$0")/common.sh"
need_root
DIR="$(driver_dir)"

[ -e "$DIR/brcmfmac.ko" ] || {
    log "no driver for kernel $(uname -r) yet (new kernel?); building it"
    "$ROOT/scripts/build-driver.sh"
}
[ -s "$FW_DIR/brcmfmac43455-sdio.bin" ] || "$ROOT/scripts/get-firmware.sh"
[ "$(/sbin/modinfo -F vermagic "$DIR/brcmfmac.ko" | cut -d' ' -f1)" = "$(uname -r)" ] ||
    die "$DIR/brcmfmac.ko was not built for this kernel"

chip_off
modprobe -a cfg80211 brcmutil
insmod "$DIR/brcmfmac.ko" "alternative_fw_path=$FW_NAME/"
# Kernels from 6.2 split off vendor modules.  They must be ours too, and be there first.
for m in wcc cyw bca; do
    [ -e "$DIR/brcmfmac-$m.ko" ] && insmod "$DIR/brcmfmac-$m.ko"
done
chip_on || die "the Wi-Fi chip did not start; see 'dmesg | grep brcmfmac'"
IFC="$(radio_if)"
if command -v rfkill > /dev/null; then rfkill unblock wifi || true; fi
if command -v nmcli > /dev/null; then nmcli dev set "$IFC" managed no 2> /dev/null || true; fi
ip link set "$IFC" up
log "radio loaded ($IFC)"
