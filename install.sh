#!/usr/bin/env bash
# Turn a Raspberry Pi 4B or Pi 5B into a Thread border router that uses only the onboard Wi-Fi chip.
#
#   sudo ./install.sh [--yes] [--no-start] [--channel N] [--backbone IFACE]
#
# Safe to run again (it updates).  Undo with: sudo /opt/rpithread/uninstall.sh
if [ -z "${BASH_VERSION:-}" ]; then
    echo "[rpithread] ERROR: run this with bash (for example: sudo bash ./install.sh)." >&2
    exit 1
fi
set -euo pipefail
SELF="$(cd "$(dirname "$0")" && pwd)"
. "$SELF/scripts/common.sh"
DEST=/opt/rpithread
YES=no START=yes CHANNEL="" IFACE=""
while [ $# -gt 0 ]; do
    case "$1" in
        --yes|-y) YES=yes ;;
        --no-start) START=no ;;
        --channel) CHANNEL="${2:?}"; shift ;;
        --backbone) IFACE="${2:?}"; shift ;;
        *) sed -n '2,7s/^# \{0,1\}//p' "$0"; exit 2 ;;
    esac
    shift
done

# --- can this work here? --------------------------------------------------------------------
need_root
command -v apt-get > /dev/null 2>&1 && command -v dpkg > /dev/null 2>&1 ||
    die "this installer needs a Debian-based Raspberry Pi OS (apt-get and dpkg are missing).  Home Assistant OS has no package manager or kernel headers for the patched driver; use Raspberry Pi OS and run Home Assistant there, or keep Home Assistant OS and use a USB Thread dongle"
supported_board ||
    die "unsupported board '$(board_model)': need a Raspberry Pi 4 Model B or Raspberry Pi 5 Model B.  Other models have other chips or wiring; see 'Other boards' in CLAUDE.md"
[ "$(dpkg --print-architecture)" = arm64 ] || die "a 64-bit Raspberry Pi OS is needed (this one is $(dpkg --print-architecture))"
[ -z "$CHANNEL" ] || { [[ "$CHANNEL" =~ ^[0-9]+$ ]] && [ "$CHANNEL" -ge 12 ] && [ "$CHANNEL" -le 24 ]; } ||
    die "the channel must be 12 to 24"
KVER="$(uname -r)"
[ -z "$IFACE" ] || BACKBONE_IF="$IFACE"
LAN="$(backbone_if)"
[ -n "$LAN" ] && [ -e "/sys/class/net/$LAN" ] || die "no network connection found; name the LAN interface with --backbone"
[ "$LAN" != "$(radio_if || true)" ] ||
    die "the Pi is connected through its onboard Wi-Fi, which is about to become the Thread radio.  Connect Ethernet first."
if [ -e "/sys/class/net/$THREAD_IF" ] && ! systemctl is-active --quiet rpithread.service; then
    die "there already is an interface $THREAD_IF, so another border router is running; stop it first"
fi
avail="$(df --output=avail -m / | tail -n1)"
[ "$avail" -gt 1000 ] || die "only $avail MB free on the SD card; 1000 MB are needed"

cat << EOF

This will
  * take the onboard Wi-Fi away from the system: it becomes the Thread radio ($LAN stays the LAN)
  * install packages (compiler, kernel headers, docker if missing), download the Wi-Fi chip's
    firmware and patch it, and compile a patched Wi-Fi driver
  * install to $DEST and start the border router at every boot

It is an experimental use of the chip that nobody has certified.  You are responsible for
following the radio rules where you live.

EOF
if [ "$YES" != yes ]; then
    read -r -p "Continue? [y/N] " answer < /dev/tty
    [[ "$answer" =~ ^[Yy] ]] || exit 1
fi

# --- packages -------------------------------------------------------------------------------
export DEBIAN_FRONTEND=noninteractive
want=()
for p in git curl ca-certificates patch make gcc kmod rfkill iproute2 iptables python3 python3-cryptography; do
    dpkg -s "$p" > /dev/null 2>&1 || want+=("$p")
done
command -v docker > /dev/null || want+=(docker.io)
if [ ! -e "/lib/modules/$KVER/build/Makefile" ]; then
    apt-get update -q
    case "$KVER" in
        *2712*) meta=linux-headers-rpi-2712 ;;
        *v8*)   meta=linux-headers-rpi-v8 ;;
        *)      if is_pi5; then meta=linux-headers-rpi-2712; else meta=linux-headers-rpi-v8; fi ;;
    esac
    if apt-cache show "linux-headers-$KVER" > /dev/null 2>&1; then
        want+=("linux-headers-$KVER")
        # The second one keeps the headers in step with future kernel updates.
        apt-cache show "$meta" > /dev/null 2>&1 && want+=("$meta")
    elif apt-cache show "$meta" > /dev/null 2>&1; then
        want+=("$meta")
    elif apt-cache show raspberrypi-kernel-headers > /dev/null 2>&1; then
        want+=(raspberrypi-kernel-headers)
    else
        die "no package with kernel headers for $KVER; update and reboot first, or see 'Other kernels' in CLAUDE.md"
    fi
elif [ ${#want[@]} -gt 0 ]; then
    apt-get update -q
fi
[ ${#want[@]} = 0 ] || { log "installing ${want[*]}"; apt-get install -y -q "${want[@]}"; }
[ -e "/lib/modules/$KVER/build/Makefile" ] ||
    die "the headers do not match the running kernel $KVER: run 'apt full-upgrade', reboot, try again"
systemctl enable --now docker.service

# --- files ----------------------------------------------------------------------------------
if [ "$SELF" != "$DEST" ]; then
    log "installing to $DEST"
    rm -rf "$DEST.new"
    mkdir -p "$DEST.new"
    tar -C "$SELF" --exclude=.git --exclude=__pycache__ -cf - . | tar -C "$DEST.new" --no-same-owner -xf -
    rm -rf "$DEST"
    mv "$DEST.new" "$DEST"
fi
[ -e "$CONF" ] || install -m 644 "$DEST/rpithread.conf" "$CONF"
[ -z "$CHANNEL" ] || sed -i "s/^THREAD_CHANNEL=.*/THREAD_CHANNEL=$CHANNEL/" "$CONF"
[ -z "$IFACE" ] || sed -i "s/^BACKBONE_IF=.*/BACKBONE_IF=\"$IFACE\"/" "$CONF"
ln -sf "$DEST/bin/rpithread" /usr/local/bin/rpithread
install -d -m 700 "$STATE_DIR"

[ -e "$(driver_dir)/brcmfmac.ko" ] && [ "$(driver_dir)/brcmfmac.ko" -nt "$DEST/driver/rpithread.c" ] ||
    "$DEST/scripts/build-driver.sh"
"$DEST/scripts/get-firmware.sh"
docker image inspect "$OTBR_IMAGE" > /dev/null 2>&1 || docker pull "$OTBR_IMAGE"

# --- keep the system's hands off the chip ------------------------------------------------------
cat > /etc/modprobe.d/rpithread.conf << 'EOF'
# The onboard Wi-Fi chip is the Thread radio; rpithread.service loads its driver.
blacklist brcmfmac
EOF
if [ -d /etc/NetworkManager/conf.d ]; then
    printf '[device-rpithread]\nmatch-device=driver:brcmfmac\nmanaged=0\n' > /etc/NetworkManager/conf.d/rpithread.conf
    nmcli general reload conf 2> /dev/null || true
fi
if [ -e /etc/dhcpcd.conf ] && ! grep -q '^# rpithread' /etc/dhcpcd.conf; then
    # At the top: denyinterfaces must come before any "interface" block.
    sed -i '1i # rpithread begin\ndenyinterfaces wlan0 wpan0\n# rpithread end' /etc/dhcpcd.conf
fi

install -m 644 "$DEST"/systemd/rpithread.{service,timer} /etc/systemd/system/
systemctl daemon-reload
systemctl enable rpithread.timer
if [ "$START" = yes ]; then
    log "starting"
    systemctl reset-failed rpithread.service 2> /dev/null || true
    systemctl restart rpithread.service ||
        die "it did not start.  'rpithread logs' says why, 'rpithread doctor' checks the parts"
    rpithread status
    cat << 'EOF'

Done.  Next:
  rpithread test      see the radio at work
  rpithread pair ...  or use your phone; "Pairing devices" in README.md explains both
EOF
else
    log "installed.  It starts at the next boot, or now with: sudo rpithread start"
fi
