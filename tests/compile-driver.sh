#!/usr/bin/env bash
# Compile the driver against the newest Raspberry Pi OS kernel of a Debian release, inside a
# container:   tests/compile-driver.sh bookworm|trixie [v8|2712]
# v8 is the Pi 4 (4K pages) kernel, 2712 the Pi 5 (16K pages) kernel; default v8.
# Compiling does not prove that it runs; see "Tested with" in the README.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
flavour="${2:-v8}"
case "$flavour" in
    v8)   meta=linux-headers-rpi-v8;   pattern='rpi-v8$' ;;
    2712) meta=linux-headers-rpi-2712; pattern='rpi-2712$' ;;
    *)    echo "usage: $0 bookworm|trixie [v8|2712]" >&2; exit 2 ;;
esac
docker run --rm --platform linux/arm64 -v "$ROOT:/src:ro" "debian:${1:?release}-slim"     env META="$meta" PATTERN="$pattern" bash -euc '
    export DEBIAN_FRONTEND=noninteractive
    apt-get update -qq
    apt-get install -y -qq --no-install-recommends ca-certificates curl git patch make gcc kmod python3 >/dev/null
    . /etc/os-release
    echo "deb [trusted=yes] https://archive.raspberrypi.com/debian $VERSION_CODENAME main" > /etc/apt/sources.list.d/rpi.list
    apt-get update -qq
    apt-get install -y -qq --no-install-recommends "$META" >/dev/null
    kver="$(ls /lib/modules | grep -E "$PATTERN" | sort -V | tail -n1)"
    /src/scripts/build-driver.sh "$kver" /tmp/out
    modinfo -F vermagic /tmp/out/brcmfmac.ko
    modinfo -p /tmp/out/brcmfmac.ko | grep alternative_fw_path
    nm /tmp/out/brcmfmac.ko | grep -c " [tT] rpithread_"
'
