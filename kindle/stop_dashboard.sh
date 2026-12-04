#!/bin/sh
# Name: Stop Dashboard
# Author: solar_proj
# DontUseFBInk
#
# Stops the Solar Dashboard loop, its touch reader (touchd) and any update it started,
# re-enables the screensaver and brings back the normal Kindle UI. Run by the dashboard itself
# when its device token is revoked; never by a touch.

SOLAR_DIR=${SOLAR_DIR:-/mnt/us/solar}
PIDFILE=$SOLAR_DIR/pids
LOG=$SOLAR_DIR/log.txt

ours() {  # the dashboard loop, its touch loop or touchd; after a reboot old numbers may be reused
    tr '\000' ' ' < "/proc/$1/cmdline" 2> /dev/null | grep -q -e solar_dashboard -e touchd
}

if [ -f "$PIDFILE" ]; then
    mine=""
    for p in $(cat "$PIDFILE"); do ours "$p" && mine="$mine $p"; done
    for p in $mine; do kill "$p" 2> /dev/null; done
    sleep 1
    for p in $mine; do kill -9 "$p" 2> /dev/null; done
    rm -f "$PIDFILE"
fi
rm -f "$SOLAR_DIR/dashboard.tmp" "$SOLAR_DIR"/pages/*.tmp
rm -rf "$SOLAR_DIR"/state/*.lock
lipc-set-prop com.lab126.powerd preventScreenSaver 0 > /dev/null 2>&1

# Start the UI again (harmless if it is already running)
if [ -f /etc/upstart/lab126_gui.conf ]; then
    start lab126_gui
elif [ -f /etc/upstart/framework.conf ]; then
    start framework
elif [ -x /etc/init.d/framework ]; then
    /etc/init.d/framework start
fi > /dev/null 2>&1

echo "$(date -u '+%Y-%m-%d %H:%M:%S') UTC stopped" >> "$LOG"
exit 0
