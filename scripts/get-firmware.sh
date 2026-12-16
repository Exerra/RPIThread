#!/usr/bin/env bash
# Create the patched firmware: fetch the original 7.45.189 firmware from the Nexmon project,
# check it, apply firmware/rpithread.fwpatch and install the result into a directory of its
# own.  The stock Wi-Fi firmware is not touched.
#   get-firmware.sh [OUTPUT_DIR]       Environment: ORIGINAL_FIRMWARE (use this file instead)
set -euo pipefail
. "$(dirname "$0")/common.sh"
OUT="${1:-$FW_DIR}"
URL="https://raw.githubusercontent.com/seemoo-lab/nexmon/$NEXMON_COMMIT/firmwares/bcm43455c0/7_45_189/brcmfmac43455-sdio.bin"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

if [ -n "${ORIGINAL_FIRMWARE:-}" ]; then
    cp "$ORIGINAL_FIRMWARE" "$WORK/original"
else
    log "fetching the original firmware (600 KB)"
    curl -fsSL --retry 3 -o "$WORK/original" "$URL" || die "could not download $URL"
fi
python3 "$ROOT/tools/fwpatch.py" apply "$WORK/original" "$ROOT/firmware/rpithread.fwpatch" "$WORK/patched"

install -d "$OUT"
# The board settings and channel table come with the system; newer and older releases name
# them differently.
pick() {
    local f
    for f in "$@"; do [ -s "$STOCK_FW/$f" ] && { echo "$STOCK_FW/$f"; return; }; done
    die "none of these exist in $STOCK_FW: $* (install the package firmware-brcm80211)"
}
txt="$(pick 'brcmfmac43455-sdio.raspberrypi,4-model-b.txt' brcmfmac43455-sdio.txt)"
install -m 644 "$txt" "$OUT/brcmfmac43455-sdio.txt"
clm="$(pick 'brcmfmac43455-sdio.raspberrypi,4-model-b.clm_blob' brcmfmac43455-sdio.clm_blob)"
install -m 644 "$clm" "$OUT/brcmfmac43455-sdio.clm_blob"
# Flushed and renamed into place: half a firmware file after a power cut is no fun.
install -m 644 "$WORK/patched" "$OUT/.new"
sync "$OUT/.new" "$OUT"/*.txt "$OUT"/*.clm_blob
mv "$OUT/.new" "$OUT/brcmfmac43455-sdio.bin"
sync "$OUT"
log "firmware installed in $OUT"
