# shellcheck shell=bash
# Shared settings and helpers.  Sourced by the other scripts.
# shellcheck disable=SC2034
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CONF="${RPITHREAD_CONF:-/etc/rpithread.conf}"

# shellcheck disable=SC2034  # used by the scripts that source this file
{
# Defaults; /etc/rpithread.conf overrides them.
BACKBONE_IF=""                         # empty = the interface of the default route
THREAD_CHANNEL=15                      # only used when a new network is formed, 12..24
AUTO_FORM=yes                          # form a new Thread network if none is stored
REST_LISTEN=127.0.0.1                  # OTBR REST API; it hands out the network key!
REST_PORT=8081
WEB_UI=no                              # OTBR web page; no login, reachable from your LAN
WEB_PORT=8082
# The version this was tested with.  openthread/border-router:latest should work as well.
OTBR_IMAGE="openthread/border-router@sha256:46a12c45e88bf326e984e6e59d8fe1895e354ef534771689ae2670078544463f"
STATE_DIR=/var/lib/rpithread
OTBR_DATA=""                           # empty = $STATE_DIR/otbr
VERBOSE=no                             # log every radio frame
}
# shellcheck disable=SC1090
[ -r "$CONF" ] && . "$CONF"
: "${OTBR_DATA:=$STATE_DIR/otbr}"

# shellcheck disable=SC2034  # used by the scripts that source this file
{
FW_NAME=rpithread                      # private directory under /lib/firmware
FW_DIR=/lib/firmware/$FW_NAME/brcm
STOCK_FW=/lib/firmware/brcm
RUN_DIR=/run/rpithread
NEXMON_COMMIT=fe7c7481dc15dac1e4fee69576e961982cb0064b
CONTAINER=rpithread-otbr
THREAD_IF=wpan0
MMC_DRV=/sys/bus/platform/drivers/mmc-bcm2835
MMC_DEV=fe300000.mmcnr                 # the SDIO host the Wi-Fi chip of a Pi 4 hangs off
}

log()  { echo "[rpithread] $*"; }
die()  { echo "[rpithread] ERROR: $*" >&2; exit 1; }
warn() { echo "[rpithread] WARNING: $*" >&2; }
need_root() { [ "$(id -u)" = 0 ] || die "run this as root (sudo)"; }
driver_dir() { echo "$STATE_DIR/driver/${1:-$(uname -r)}"; }

# The network interface of the onboard chip (it need not be called wlan0).
radio_if() {
    local d
    for d in "/sys/bus/platform/devices/$MMC_DEV"/mmc_host/mmc*/mmc*/mmc*/net/*; do
        [ -e "$d" ] && { basename "$d"; return 0; }
    done
    return 1
}

backbone_if() {
    if [ -n "$BACKBONE_IF" ]; then echo "$BACKBONE_IF"; return; fi
    ip -4 route show default | sed -n 's/.* dev \([^ ]*\).*/\1/p' | head -n1
}

ot() { docker exec "$CONTAINER" ot-ctl "$@" | tr -d '\r'; }

# Cut and restore the chip's power.  WL_ON is line 1 of the GPIO expander that the Pi's
# firmware drives; the number Linux gives it differs between kernels.
wl_on() {
    local chip base n
    for chip in /sys/class/gpio/gpiochip*; do
        [ "$(cat "$chip/label")" = raspberrypi-exp-gpio ] || continue
        base="$(cat "$chip/base")"
        n=$((base + 1))
        [ -e "/sys/class/gpio/gpio$n" ] || echo "$n" > /sys/class/gpio/export || return 1
        echo "$1" > "/sys/class/gpio/gpio$n/direction"
        return
    done
    return 1
}

# Is the kernel still busy starting (or stopping) the chip?  It does that in the background,
# and with a chip that hangs it takes a while to give up.
chip_busy() {
    grep -qsE 'brcmf_(sdio_firmware_callback|fw_request_done|attach|sdio_bus_preinit|ops_sdio_(probe|remove))' /proc/[0-9]*/stack
}

# Take the running Wi-Fi driver (stock or ours) off the chip and switch the chip off.  The
# order matters: resetting the chip, or taking the driver off it, while the driver is still
# starting it crashes the kernel so badly that only a reboot helps.
chip_off() {
    local ifc m
    for _ in $(seq 90); do
        chip_busy || break
        sleep 1
    done
    chip_busy && die "the kernel is stuck starting the Wi-Fi chip; leaving it alone.  Only a reboot helps"
    if ifc="$(radio_if)"; then ip link set "$ifc" down || true; fi
    [ -e "$MMC_DRV/$MMC_DEV" ] && echo "$MMC_DEV" > "$MMC_DRV/unbind"
    wl_on low || die "cannot switch the Wi-Fi chip off (no raspberrypi-exp-gpio expander?)"
    sleep 1
    for m in brcmfmac_wcc brcmfmac_cyw brcmfmac_bca brcmfmac; do
        [ -d "/sys/module/$m" ] && rmmod "$m"
    done
    return 0
}

chip_on() {
    wl_on high || die "cannot switch the Wi-Fi chip on"
    sleep 0.3
    echo "$MMC_DEV" > "$MMC_DRV/bind"
    for _ in $(seq 40); do
        radio_if > /dev/null && { sleep 1; return 0; }
        sleep 0.5
    done
    return 1
}
