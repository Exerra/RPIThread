#!/usr/bin/env bash
# Remove RPIThread and give the Wi-Fi chip back to the system.
#   sudo ./uninstall.sh [--purge]        --purge also deletes the Thread network's keys
set -euo pipefail
. "$(cd "$(dirname "$0")" && pwd)/scripts/common.sh"
need_root
systemctl disable --now rpithread.timer 2> /dev/null || true
systemctl stop rpithread.service 2> /dev/null || true
docker rm -f "$CONTAINER" > /dev/null 2>&1 || true

log "switching the Wi-Fi chip back to the stock driver and firmware"
rm -f /etc/modprobe.d/rpithread.conf /etc/NetworkManager/conf.d/rpithread.conf
[ ! -e /etc/dhcpcd.conf ] || sed -i '/^# rpithread begin$/,/^# rpithread end$/d' /etc/dhcpcd.conf
chip_off
modprobe brcmfmac
chip_on || warn "Wi-Fi did not come back; a reboot should fix that"
if command -v nmcli > /dev/null; then nmcli general reload conf 2> /dev/null || true; fi

rm -f /etc/systemd/system/rpithread.{service,timer} /usr/local/bin/rpithread "$CONF"
systemctl daemon-reload
rm -rf "$RUN_DIR" "/lib/firmware/$FW_NAME" "$STATE_DIR/driver" "$STATE_DIR/unfinished-starts" /opt/rpithread
if [ "${1:-}" = --purge ]; then
    rm -rf "$STATE_DIR"
elif [ -d "$STATE_DIR" ]; then
    log "kept the Thread network's keys in $OTBR_DATA (--purge deletes them)"
fi
log "removed.  Docker and the installed packages are still there."
