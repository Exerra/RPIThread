#!/usr/bin/env bash
# The service: load the radio, then keep the radio daemon and the border router running.
# If either ends, everything is torn down and systemd starts over.
set -euo pipefail
. "$(dirname "$0")/common.sh"
need_root
# Loading the patched Wi-Fi driver can, at worst, crash the kernel.  Each attempt is noted on
# disk first and the note removed afterwards, so that after two attempts in a row that never
# came back we stop trying instead of crashing the Pi at every boot.
NOTE="$STATE_DIR/unfinished-starts"
mkdir -p "$STATE_DIR" "$OTBR_DATA" "$RUN_DIR"
n="$(cat "$NOTE" 2> /dev/null || true)"
[[ "$n" =~ ^[0-9]+$ ]] || n=0
[ "$n" -lt 2 ] || die "the last $n starts did not finish; not trying again.  To retry: sudo rm $NOTE && sudo rpithread restart"

BACKBONE="$(backbone_if)"
[ -n "$BACKBONE" ] || die "no network connection found; set BACKBONE_IF in $CONF"
[ "$BACKBONE" != "$(radio_if || true)" ] || die "the Pi is connected through its onboard Wi-Fi, which is about to become the Thread radio; use Ethernet"

FORWARD=()
cleanup() {
    trap - EXIT
    docker rm -f "$CONTAINER" > /dev/null 2>&1 || true
    [ -n "${RCP:-}" ] && { kill "$RCP" 2> /dev/null || true; wait "$RCP" || true; }
    for d in "${FORWARD[@]}"; do ip6tables -D FORWARD "-$d" "$THREAD_IF" -j ACCEPT || true; done
    rm -f "$RUN_DIR"/rx-*
}
trap cleanup EXIT
trap 'exit 0' TERM INT

docker image inspect "$OTBR_IMAGE" > /dev/null 2>&1 || docker pull -q "$OTBR_IMAGE"

# Nothing may talk to the radio while it is being reloaded.
docker rm -f "$CONTAINER" > /dev/null 2>&1 || true
rm -f "${RUN_DIR:?}"/*
echo $((n + 1)) > "$NOTE"
sync "$NOTE" "$STATE_DIR"
rc=0
"$ROOT/scripts/load-radio.sh" || rc=$?
rm -f "$NOTE"                            # still alive, so an ordinary error is not a crash
sync "$STATE_DIR"
[ "$rc" = 0 ] || exit "$rc"

verbose=()
[ "$VERBOSE" = yes ] && verbose=(--verbose)
python3 -u "$ROOT/src/rcp.py" --run-dir "$RUN_DIR" --interface "$BACKBONE" "${verbose[@]}" &
RCP=$!
for _ in $(seq 60); do
    [ -e "$RUN_DIR/tty" ] && break
    kill -0 "$RCP" 2> /dev/null || die "the radio daemon ended"
    sleep 0.25
done
[ -e "$RUN_DIR/tty" ] || die "the radio daemon did not get ready"

# A border router forwards between the two networks and follows router advertisements.
sysctl -qw net.ipv6.conf.all.forwarding=1 "net.ipv6.conf.$BACKBONE.accept_ra=2" \
    "net.ipv6.conf.$BACKBONE.accept_ra_rt_info_max_plen=64"
policy="$(ip6tables -S FORWARD 2> /dev/null || true)"
if [[ "$policy" == *"-P FORWARD DROP"* ]]; then                                # Docker 27+, ufw
    for d in i o; do ip6tables -I FORWARD "-$d" "$THREAD_IF" -j ACCEPT && FORWARD+=("$d"); done
fi

# --network host and --privileged: it creates the interface, routes and firewall of this host.
docker run --rm --name "$CONTAINER" --network host --privileged --log-driver none \
    -v /dev/pts:/dev/pts -v "$OTBR_DATA:/var/lib/thread" \
    --entrypoint otbr-agent "$OTBR_IMAGE" \
    -I "$THREAD_IF" -B "$BACKBONE" -d 5 -s -v --vendor-name RPIThread --model-name BCM43455 \
    --rest-listen-address "$REST_LISTEN" --rest-listen-port "$REST_PORT" \
    "spinel+hdlc+uart://$(readlink -f "$RUN_DIR/tty")?uart-baudrate=115200" &
OTBR=$!

state=""
for _ in $(seq 120); do
    state="$(ot state 2> /dev/null | head -n1 || true)"
    [[ "$state" =~ ^(disabled|detached|child|router|leader)$ ]] && break
    kill -0 "$OTBR" 2> /dev/null || die "the border router ended"
    sleep 0.5
done
[ -n "$state" ] || die "the border router did not answer"

# Only an explicit "NotFound" counts: forming a network by mistake would lose the old one.
dataset="$(ot dataset active 2>&1 || true)"
if [[ "$dataset" == *NotFound* ]]; then
    if [ "$AUTO_FORM" = yes ]; then
        log "no Thread network stored; forming a new one on channel $THREAD_CHANNEL"
        ot dataset init new > /dev/null
        ot dataset channel "$THREAD_CHANNEL" > /dev/null
        ot dataset commit active > /dev/null
        ot ifconfig up > /dev/null
        ot thread start > /dev/null
    else
        log "no Thread network stored and AUTO_FORM=no: set one with 'rpithread ot dataset set active ...'"
    fi
fi
if [ "$WEB_UI" = yes ]; then
    docker exec -d "$CONTAINER" otbr-web -I "$THREAD_IF" -p "$WEB_PORT"
fi

[ -z "${NOTIFY_SOCKET:-}" ] || systemd-notify --ready
log "border router running (Thread on $THREAD_IF, LAN on $BACKBONE)"
rc=0
wait -n "$RCP" "$OTBR" || rc=$?
warn "a part of the border router ended (code $rc)"
exit 1
