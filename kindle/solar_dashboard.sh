#!/bin/sh
# Name: Solar Dashboard
# Author: solar_proj
# DontUseFBInk
#
# Shows the solar dashboard image full-screen and refreshes it (IST) at :02 and :32 from
# 06:02 to 19:32, once at 21:02, then nothing until 06:02: two minutes after the backend's
# SEMS syncs (and nightly ML at 21:00), so each request shares the database wake-up the sync
# caused instead of waking it again (Neon free scales to zero). Tapping this starts a
# background loop and returns at once. Touches are ignored (dedicated display): to stop it,
# revoke the device token from the laptop (exits at the next refresh) or hold the power button ~40 s.
# Config: /mnt/us/solar/config   Log: /mnt/us/solar/log.txt   See kindle/README.md.
# Written for BusyBox 1.17 ash: plain POSIX sh only.

SOLAR_DIR=${SOLAR_DIR:-/mnt/us/solar}
FBINK=${FBINK:-/mnt/us/libkh/bin/fbink}
CONFIG=$SOLAR_DIR/config
LOG=$SOLAR_DIR/log.txt
PIDFILE=$SOLAR_DIR/pids
IMG=$SOLAR_DIR/dashboard.png
TMP=$SOLAR_DIR/dashboard.tmp
OFFLINE=$SOLAR_DIR/offline.png
SELF=$0
[ -f "$SELF" ] || SELF=/mnt/us/documents/solar_dashboard.sh
HERE=$(dirname "$SELF")

log() {
    if [ -f "$LOG" ] && [ "$(wc -c < "$LOG")" -gt 65536 ]; then
        mv -f "$LOG" "$LOG.1"
    fi
    echo "$(date -u '+%Y-%m-%d %H:%M:%S') UTC $*" >> "$LOG"
}

say() {  # one line of text near the bottom of the screen
    "$FBINK" -q -m -y -4 "$*" > /dev/null 2>&1
}

load_config() {
    [ -f "$CONFIG" ] || return 1
    tr -d '\r' < "$CONFIG" > /tmp/solar_config  # tolerate Windows line endings
    . /tmp/solar_config
    BACKEND_URL=${BACKEND_URL%/}
    WIDTH=${WIDTH:-1072}
    HEIGHT=${HEIGHT:-1448}
    ROTATE=${ROTATE:-0}
    STOP_UI=${STOP_UI:-1}
    TOUCH_TO_EXIT=${TOUCH_TO_EXIT:-0}
    FULL_REFRESH_EVERY=${FULL_REFRESH_EVERY:-6}
    [ -n "$BACKEND_URL" ] && [ -n "$DEVICE_TOKEN" ]
}

running() {
    # The pid file survives a crash or a dead battery, and after a reboot another process may
    # have the same number: only a live process that is this script counts as "running".
    [ -f "$PIDFILE" ] || return 1
    p=$(head -n 1 "$PIDFILE")
    [ -n "$p" ] && kill -0 "$p" 2> /dev/null &&
        tr '\000' ' ' < "/proc/$p/cmdline" 2> /dev/null | grep -q solar_dashboard
}

# --- schedule (IST = UTC+5:30, independent of the Kindle's time zone setting) ---

# Day slots are HH:02 and HH:32 from 06:02 (362) to 19:32 (1172); evening slot 21:02 (1262).
next_slot() {  # $1 = seconds since IST midnight -> next refresh in the same unit (may be >= 86400)
    m=$(($1 / 60))
    if [ $m -lt 362 ]; then
        s=362
    elif [ $m -lt 1172 ]; then
        s=$((((m - 2) / 30 + 1) * 30 + 2))
    elif [ $m -lt 1262 ]; then
        s=1262
    else
        s=$((1440 + 362))
    fi
    echo $((s * 60))
}

hhmm() {
    m=$((($1 / 60) % 1440))
    printf '%02d:%02d' $((m / 60)) $((m % 60))
}

sleep_until() {  # $1 = epoch seconds; short naps so clock changes (NTP) are picked up
    while :; do
        left=$(($1 - $(date +%s)))
        [ $left -le 0 ] && return
        [ $left -gt 600 ] && left=600
        sleep $left
    done
}

# --- device ---

battery() {
    b=$(gasgauge-info -c 2> /dev/null | tr -cd '0-9')
    [ -n "$b" ] || b=$(lipc-get-prop com.lab126.powerd battLevel 2> /dev/null | tr -cd '0-9')
    echo "$b"
}

wifi_up() {
    lipc-set-prop com.lab126.cmd wirelessEnable 1 > /dev/null 2>&1
    i=0
    while [ $i -lt 30 ]; do
        [ "$(lipc-get-prop com.lab126.wifid cmState 2> /dev/null)" = "CONNECTED" ] && return 0
        sleep 2
        i=$((i + 1))
    done
    return 1
}

ui_stop() {
    # Stopping the UI may signal its whole process group: ignore TERM meanwhile
    trap '' TERM
    if [ -f /etc/upstart/lab126_gui.conf ]; then
        stop lab126_gui
    elif [ -f /etc/upstart/framework.conf ]; then
        stop framework
    elif [ -x /etc/init.d/framework ]; then
        /etc/init.d/framework stop
    fi > /dev/null 2>&1
    sleep 3
    trap - TERM
}

watch_touch() {  # the first touch or button press runs stop_dashboard.sh
    for dev in /dev/input/event*; do
        [ -e "$dev" ] || continue
        (
            dd if="$dev" of=/dev/null bs=64 count=1 2> /dev/null &
            echo $! >> "$PIDFILE"
            wait $! && sh "$HERE/stop_dashboard.sh"
        ) &
        echo $! >> "$PIDFILE"
    done
}

fetch() {  # $1 = next refresh HH:MM. 0 = ok, 2 = token invalid (401), 3 = token revoked (403), 1 = failed
    delay=${RETRY_DELAY:-20}
    n=1
    while [ $n -le 4 ]; do  # Render free sleeps when idle: the first request can take ~1 min
        code=$(curl -sS -m 120 -o "$TMP" -w '%{http_code}' \
            -H "X-Device-Token: $DEVICE_TOKEN" -H "X-Battery: $(battery)" -H "X-Next-Refresh: $1" \
            "$BACKEND_URL/api/kindle/dashboard.png?w=$WIDTH&h=$HEIGHT&rotate=$ROTATE" 2>> "$LOG")
        if [ "$code" = "200" ] && [ -s "$TMP" ]; then
            mv -f "$TMP" "$IMG"  # atomic: the screen never gets a half-written file
            return 0
        fi
        rm -f "$TMP"
        log "fetch attempt $n failed (HTTP $code)"
        case "$code" in 401) return 2 ;; 403) return 3 ;; esac
        sleep $delay
        delay=$((delay * 2))
        n=$((n + 1))
    done
    return 1
}

fetch_offline_copy() {  # spare calm screen marked "Not connected", shown when a later update fails
    code=$(curl -sS -m 90 -o "$OFFLINE.tmp" -w '%{http_code}' -H "X-Device-Token: $DEVICE_TOKEN" \
        "$BACKEND_URL/api/kindle/dashboard.png?w=$WIDTH&h=$HEIGHT&rotate=$ROTATE&layout=offline" 2>> "$LOG")
    if [ "$code" = "200" ] && [ -s "$OFFLINE.tmp" ]; then
        mv -f "$OFFLINE.tmp" "$OFFLINE"
    else
        rm -f "$OFFLINE.tmp"
        log "offline copy not refreshed (HTTP $code)"
    fi
}

show() {  # $1 = 1 for a full flashing refresh (clears e-ink ghosting), $2 = image (default: dashboard)
    if [ "$1" = 1 ]; then
        "$FBINK" -q -f -g file="${2:-$IMG}" > /dev/null 2>&1
    else
        "$FBINK" -q -g file="${2:-$IMG}" > /dev/null 2>&1
    fi
}

main_loop() {
    echo $$ > "$PIDFILE"
    load_config
    log "loop started (pid $$, stop UI: $STOP_UI, touch to exit: $TOUCH_TO_EXIT)"
    lipc-set-prop com.lab126.powerd preventScreenSaver 1
    if [ "$STOP_UI" = 1 ]; then
        ui_stop
        say "Solar Dashboard: loading..."
    fi
    count=0
    armed=0
    offline_shown=0
    while :; do
        load_config || log "config incomplete"
        now=$(date +%s)
        ist=$(((now + 19800) % 86400))
        slot=$(next_slot $ist)
        nxt=$(hhmm $slot)
        wifi_up || log "wifi not connected yet"
        fetch "$nxt"
        rc=$?
        if [ $rc = 0 ]; then
            count=$((count + 1))
            # full flash on the first image, every Nth one, and when coming back from the offline copy
            if [ $count = 1 ] || [ $offline_shown = 1 ] || [ $((count % FULL_REFRESH_EVERY)) = 0 ]; then
                show 1
            else
                show 0
            fi
            offline_shown=0
            log "updated (#$count), next $nxt IST"
            fetch_offline_copy
        elif [ $rc = 3 ]; then
            # Revoked from the laptop: the remote "off switch". Leave the dashboard for good.
            log "device token revoked: stopping the dashboard"
            sh "$HERE/stop_dashboard.sh"
            exit 0
        elif [ $rc = 2 ]; then
            say "Solar: device token rejected - see README"
            log "device token rejected; fix DEVICE_TOKEN in $CONFIG"
        else
            # No Wi-Fi or no server: show the calm offline copy (today's kWh + total, marked
            # "Not connected") instead of an error. Without one yet, the current image stays up.
            if [ -s "$OFFLINE" ] && [ $offline_shown = 0 ]; then
                show 1 "$OFFLINE"
                offline_shown=1
            fi
            log "update failed, showing the offline copy; next try $nxt IST"
        fi
        if [ $armed = 0 ] && [ "$STOP_UI" = 1 ] && [ "$TOUCH_TO_EXIT" = 1 ]; then
            watch_touch
            armed=1
        fi
        sleep_until $((now + slot - ist))
    done
}

mkdir -p "$SOLAR_DIR"
if [ "$1" = loop ]; then
    main_loop
    exit 0
fi
if running; then
    say "Solar Dashboard is already running"
    exit 0
fi
if ! load_config; then
    say "Solar: set BACKEND_URL and DEVICE_TOKEN in $CONFIG"
    log "missing or incomplete $CONFIG"
    exit 1
fi
log "starting"
if which setsid > /dev/null 2>&1; then
    setsid nohup sh "$SELF" loop > /dev/null 2>&1 &
else
    nohup sh "$SELF" loop > /dev/null 2>&1 &
fi
echo $! > "$PIDFILE"
say "Solar Dashboard starting..."
exit 0
