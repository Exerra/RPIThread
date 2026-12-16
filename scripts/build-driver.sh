#!/usr/bin/env bash
# Build the patched brcmfmac driver for a kernel.
#
#   build-driver.sh [KERNEL_RELEASE] [OUTPUT_DIR]
#
# Takes the driver source of exactly this kernel version from the stable kernel tree, applies
# driver/brcmfmac.patch and compiles it against the installed kernel headers.
# Environment: KDIR (headers), DRIVER_SRC (an existing .../broadcom/brcm80211 directory).
set -euo pipefail
. "$(dirname "$0")/common.sh"

KVER="${1:-$(uname -r)}"
OUT="${2:-$(driver_dir "$KVER")}"
KDIR="${KDIR:-/lib/modules/$KVER/build}"
VERSION="$(echo "$KVER" | grep -oE '^[0-9]+\.[0-9]+(\.[0-9]+)?')"
TAG="v${VERSION%.0}"                   # 6.12.25+rpt-rpi-v8 -> v6.12.25
LINUX_REPO="${LINUX_REPO:-https://github.com/gregkh/linux.git}"
SUBDIR=drivers/net/wireless/broadcom/brcm80211

[ -e "$KDIR/Makefile" ] || die "no kernel headers for $KVER (looked in $KDIR)"
WORK="$(mktemp -d "${TMPDIR:-/var/tmp}/rpithread-driver.XXXXXX")"
trap 'rm -rf "$WORK"' EXIT

if [ -n "${DRIVER_SRC:-}" ]; then
    cp -R "$DRIVER_SRC" "$WORK/brcm80211"
else
    log "fetching the driver source of Linux $TAG (about 10 MB)"
    git init -q "$WORK/linux"
    (
        cd "$WORK/linux"
        git remote add origin "$LINUX_REPO"
        git config core.sparseCheckout true
        echo "/$SUBDIR/" > .git/info/sparse-checkout
        git fetch -q --depth 1 --filter=blob:none origin "refs/tags/$TAG" &&
            git checkout -q FETCH_HEAD
    ) || die "could not fetch $TAG from $LINUX_REPO"
    mv "$WORK/linux/$SUBDIR" "$WORK/brcm80211"
    rm -rf "$WORK/linux"
fi

SRC="$WORK/brcm80211/brcmfmac"
patch -s -p1 -d "$SRC" < "$ROOT/driver/brcmfmac.patch" ||
    die "driver/brcmfmac.patch does not apply to Linux $TAG (see CLAUDE.md, 'Other kernels')"
cp "$ROOT/driver/rpithread.c" "$ROOT/driver/rpithread.h" "$SRC/"
# Older trees look for their headers below the kernel source; ours are in a work directory.
# shellcheck disable=SC2016
find "$SRC" -name Makefile -exec sed -i 's#\$(srctree)/\$(src)#$(src)#g' {} +
sed -i 's#^\(\s*\)common\.o \\#\1common.o \\\n\1rpithread.o \\#' "$SRC/Makefile"
# Normally set by the parent directory's Makefile, which we do not use.
# shellcheck disable=SC2016
echo 'subdir-ccflags-$(CONFIG_BRCMDBG) += -DDEBUG' >> "$SRC/Makefile"
grep -q 'rpithread\.o' "$SRC/Makefile" || die "could not add rpithread.o to the driver's Makefile"

log "compiling the driver for $KVER"
make -C "$KDIR" ARCH=arm64 M="$SRC" -j"$(nproc)" modules > "$WORK/build.log" 2>&1 || {
    grep -E 'error|Error' "$WORK/build.log" | head -n 20 >&2
    cp "$WORK/build.log" /var/tmp/rpithread-driver-build.log
    die "the driver did not compile; full log: /var/tmp/rpithread-driver-build.log"
}

install -d "$OUT"
rm -f "$OUT"/*.ko
find "$SRC" -name '*.ko' -exec install -m 644 {} "$OUT/" \;
got="$(/sbin/modinfo -F vermagic "$OUT/brcmfmac.ko" | cut -d' ' -f1)"
[ "$got" = "$KVER" ] || { rm -f "$OUT"/*.ko; die "the headers in $KDIR are for $got, not $KVER"; }
sync "$OUT"/*.ko
log "installed the driver in $OUT"
