#!/bin/sh
# Name: Stop Dashboard
# Author: solar_proj
# DontUseFBInk
#
# Stops the Solar Dashboard loop, re-enables the screensaver and brings back the
# normal Kindle UI. Also run automatically when the screen is touched.

SOLAR_DIR=${SOLAR_DIR:-/mnt/us/solar}
PIDFILE=$SOLAR_DIR/pids
LOG=$SOLAR_DIR/log.txt

if [ -f "$PIDFILE" ]; then
    for p in $(cat "$PIDFILE"); do kill "$p" 2> /dev/null; done
    sleep 1
    for p in $(cat "$PIDFILE"); do kill -9 "$p" 2> /dev/null; done
    rm -f "$PIDFILE"
fi
rm -f "$SOLAR_DIR/dashboard.tmp"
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
