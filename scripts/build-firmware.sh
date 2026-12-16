#!/usr/bin/env bash
# For developers: compile firmware/*.c with Nexmon and renew firmware/rpithread.fwpatch.
# Not needed for installing; get-firmware.sh uses the finished patch.
#
#   build-firmware.sh [NEXMON_DIR]
#
# Runs on a Raspberry Pi (Nexmon's compiler for it is a 32-bit program).  Downloads about
# 600 MB on the first run.  As root it installs the missing packages itself.
set -euo pipefail
. "$(dirname "$0")/common.sh"
NEXMON="${1:-${NEXMON:-$HOME/.cache/rpithread/nexmon}}"
P=patches/bcm43455c0/7_45_189/nexmon

if [ ! -d "$NEXMON/.git" ]; then
    log "fetching Nexmon $NEXMON_COMMIT into $NEXMON"
    mkdir -p "$NEXMON"
    git init -q "$NEXMON"
    git -C "$NEXMON" remote add origin https://github.com/seemoo-lab/nexmon.git
    git -C "$NEXMON" fetch -q --depth 1 origin "$NEXMON_COMMIT"
    git -C "$NEXMON" checkout -q FETCH_HEAD
fi

# The bundled arm-none-eabi compiler needs 32-bit libraries with old version numbers.
LIB=/usr/lib/arm-linux-gnueabihf
if [ ! -e $LIB/libisl.so.10 ] || [ ! -e $LIB/libmpfr.so.4 ]; then
    [ "$(id -u)" = 0 ] || die "missing 32-bit libraries; run this once as root, or see firmware/README.md"
    dpkg --add-architecture armhf
    apt-get update -q
    apt-get install -y -q libc6:armhf libstdc++6:armhf zlib1g:armhf libgmp10:armhf libisl23:armhf \
        libmpfr6:armhf gawk qpdf flex bison make gcc xxd
    ln -sf $LIB/libisl.so.23 $LIB/libisl.so.10
    ln -sf $LIB/libmpfr.so.6 $LIB/libmpfr.so.4
fi

cp "$ROOT"/firmware/{ioctl.c,rx154.h,ieee802154_lut.h} "$NEXMON/$P/src/"
cd "$NEXMON"
touch DISABLE_STATISTICS                 # Nexmon's build reports to its authors otherwise
set +u; . ./setup_env.sh; set -u
[ -x buildtools/flash_patch_extractor/fpext ] || make -C buildtools/flash_patch_extractor > /dev/null
make -C firmwares/bcm43455c0/7_45_189 > /dev/null
rm -f $P/brcmfmac43455-sdio.bin $P/obj/ioctl.o
make -C $P brcmfmac43455-sdio.bin > /tmp/rpithread-firmware.log 2>&1 ||
    { grep -hE 'error' $P/log/compiler.log /tmp/rpithread-firmware.log | head -n 20 >&2; die "the build failed"; }
[ -s $P/brcmfmac43455-sdio.bin ] || die "the build failed, see $NEXMON/$P/log"
python3 "$ROOT/tools/fwpatch.py" make firmwares/bcm43455c0/7_45_189/brcmfmac43455-sdio.bin \
    $P/brcmfmac43455-sdio.bin > "$ROOT/firmware/rpithread.fwpatch.new"
mv "$ROOT/firmware/rpithread.fwpatch.new" "$ROOT/firmware/rpithread.fwpatch"
log "renewed firmware/rpithread.fwpatch; 'sudo scripts/get-firmware.sh' installs it"
