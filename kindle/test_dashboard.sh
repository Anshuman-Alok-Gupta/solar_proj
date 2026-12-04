#!/bin/sh
# Dry run of solar_dashboard.sh's touch pages under a plain POSIX shell (dash, like BusyBox ash):
# stub fbink / curl / lipc / gasgauge, and a fake touchd that replays taps from a file.
# Checks the tap zones, wrap-around, the full refresh every 6th flip, the refresh-now rate limit,
# going back to Today, ignored taps on the calm (night) screen, the token-revoke stop, and a
# scheduled refresh end to end (all four pages in one go, Today first).
#
#   sh kindle/test_dashboard.sh            (needs dash; uses $TMPDIR)
set -u
HERE=$(cd "$(dirname "$0")" && pwd)
DASH=${DASH:-$(command -v dash)}
[ -n "$DASH" ] || { echo "dash not found" >&2; exit 2; }
T=$(mktemp -d "${TMPDIR:-/tmp}/solar_test.XXXXXX")
export T
trap 'rm -rf "$T"' EXIT
mkdir -p "$T/bin" "$T/solar/pages" "$T/solar/state"

cat > "$T/bin/sh" << EOF
#!$DASH
exec $DASH "\$@"
EOF
cat > "$T/bin/fbink" << 'EOF'
#!/bin/sh
full=0 file= text=
for a in "$@"; do
    case $a in -f) full=1 ;; file=*) file=${a#file=} ;; -*) ;; *) text=$a ;; esac
done
if [ -n "$file" ]; then
    n=$(basename "$file" .png)
    [ $full = 1 ] && echo "full $n" >> "$T/fbink.log" || echo "fast $n" >> "$T/fbink.log"
else
    echo "say $text" >> "$T/fbink.log"
fi
EOF
cat > "$T/bin/curl" << 'EOF'
#!/bin/sh
out= hdr= url=
while [ $# -gt 0 ]; do
    case $1 in -o) out=$2; shift ;; -D) hdr=$2; shift ;; -w | -m | -H) shift ;; -*) ;; *) url=$1 ;; esac
    shift
done
case $url in *layout=offline*) page=offline ;; *) page=$(echo "$url" | sed -n 's/.*[?&]page=\([a-z]*\).*/\1/p') ;; esac
echo "$page" >> "$T/requests.log"
case $(cat "$T/server") in
revoked) printf 403; exit 0 ;;
down) printf 000; exit 7 ;;
esac
echo "PNG $page" > "$out"
[ -n "$hdr" ] && printf 'HTTP/1.1 200 OK\r\nX-Screen: %s\r\n\r\n' "$(cat "$T/server")" > "$hdr"
printf 200
EOF
{ echo "#!$DASH"; cat; } > "$T/bin/touchd" << 'EOF'
# fake touchd: replays $T/taps: "tap X Y", "idle", "sleep N", "waitfor FILE TEXT" (until TEXT is in
# $T/FILE), "stop" (remove the pid file and end, which ends the touch loop)
echo "$*" > "$T/touchd.args"
pidfile=
while [ $# -gt 0 ]; do [ "$1" = -P ] && pidfile=$2; shift; done
[ -n "$pidfile" ] && echo $$ >> "$pidfile"
while read -r a b c; do
    case $a in
    sleep) sleep "$b" & wait $! ;;  # interruptible, like the real touchd blocked in read()
    waitfor)
        i=0
        while ! grep -q "$c" "$T/$b" 2> /dev/null && [ $i -lt 300 ]; do sleep 0.1; i=$((i + 1)); done
        ;;
    stop) rm -f "$pidfile"; exit 0 ;;
    tap | idle) echo "$a $b $c" ;;
    esac
done < "$T/taps"
EOF
printf '#!/bin/sh\nexit 0\n' > "$T/bin/lipc-set-prop"
printf '#!/bin/sh\necho CONNECTED\n' > "$T/bin/lipc-get-prop"
printf '#!/bin/sh\necho 80\n' > "$T/bin/gasgauge-info"
chmod +x "$T/bin/"*
export PATH="$T/bin:$PATH" SOLAR_DIR="$T/solar" FBINK="$T/bin/fbink" TOUCHD="$T/bin/touchd"
S=$T/solar
cat > "$S/config" << 'EOF'
BACKEND_URL=http://backend.test
DEVICE_TOKEN=kd_test
STOP_UI=0
RETRY_DELAY=1
TOUCH_TO_EXIT=1
EOF

fail=0
check() {  # $1 = what, $2 = expected, $3 = actual
    if [ "$2" = "$3" ]; then
        echo "ok   - $1"
    else
        echo "FAIL - $1"
        echo "       expected: $(echo "$2" | tr '\n' '|')"
        echo "       actual:   $(echo "$3" | tr '\n' '|')"
        fail=1
    fi
}
reset() {  # $1 = screen kind, $2 = seconds since the last download
    rm -f "$T/fbink.log" "$T/requests.log" "$S/log.txt"
    : > "$T/fbink.log"
    : > "$T/requests.log"
    for p in today week savings health; do echo "PNG $p" > "$S/pages/$p.png"; done
    echo "$1" > "$S/state/screen"
    echo today > "$S/state/page"
    echo 0 > "$S/state/flips"
    echo $(($(date +%s) - $2)) > "$S/state/last_fetch"
    echo pages > "$T/server"
    echo $$ > "$S/pids"
}
taps() { printf '%s\n' "$@" > "$T/taps"; }
wait_for() {  # $1 = file in $T, $2 = text: up to 30 s
    i=0
    while ! grep -q "$2" "$T/$1" 2> /dev/null && [ $i -lt 300 ]; do sleep 0.1; i=$((i + 1)); done
}
run_touch() { "$DASH" "$HERE/solar_dashboard.sh" touch "$T/bin/touchd"; }
R=1000 L=50 MID=536 Y=700  # right edge, left edge, middle; a y below the header

# 1. zones, wrap-around, full refresh every 6th flip, header rate limit, back to Today
reset pages 5
taps "tap $R $Y" "tap $R $Y" "tap $R $Y" "tap $R $Y" "tap $L $Y" "tap $MID $Y" "tap $L 1400" \
    "tap $R $Y" "tap $MID 60" "idle" "tap $R $Y" "idle" "tap $L 100" stop
run_touch
check "flips: right x4 wraps, left wraps back, middle/footer ignored, 6th flip is full, idle -> Today" \
    "fast week
fast savings
fast health
fast today
fast health
full today
fast week
fast today" "$(cat "$T/fbink.log")"
check "header tap within 60 s of the last download is ignored" "" "$(cat "$T/requests.log")"
check "the rate limit is logged" 2 "$(grep -c 'refresh tap ignored' "$S/log.txt")"
check "touchd gets the screen size, rotation and the 120 s idle timer" \
    "-P $S/pids -w 1072 -h 1448 -r 0 -i 120" "$(cat "$T/touchd.args")"

# 2. header tap refreshes all pages (Today first) and redraws the current page with a full flash
reset pages 120
taps "tap $R $Y" "tap 500 40" "waitfor fbink.log full week" "tap 900 40" stop
run_touch
check "refresh now downloads all four pages, Today first" "today
week
savings
health" "$(cat "$T/requests.log")"
check "refresh shows 'Updating...' then the current page in full" "fast week
say Updating...
full week" "$(cat "$T/fbink.log")"
check "a second header tap right after is rate limited" 1 "$(grep -c 'refresh tap ignored' "$S/log.txt")"
check "the new download time is stored" 1 "$([ $(($(date +%s) - $(cat "$S/state/last_fetch"))) -lt 10 ] && echo 1)"

# 3. night / calm screen: every tap is ignored
reset calm 300
taps "tap $R $Y" "tap $L $Y" "tap 500 40" "idle" stop
run_touch
check "calm screen ignores flips, refresh and idle" "" "$(cat "$T/fbink.log")$(cat "$T/requests.log")"

# 4. pages not downloaded yet are skipped; a lone Today page cannot flip
reset pages 5
rm -f "$S/pages/week.png" "$S/pages/savings.png"
taps "tap $R $Y" "tap $R $Y" stop
run_touch
check "missing pages are skipped" "fast health
fast today" "$(cat "$T/fbink.log")"

# 5. landscape mount (ROTATE=90): taps are mapped into the image before the zones
reset pages 5
echo "WIDTH=1448" >> "$S/config"
echo "HEIGHT=1072" >> "$S/config"
echo "ROTATE=90" >> "$S/config"
# image right edge (x=1400) = panel y 1400; image y 500 = panel x 1071-500
taps "tap 571 1400" "tap 571 30" "tap 1060 700" stop
run_touch
check "ROTATE=90: panel bottom = image right edge, panel top = image left edge, panel right = header" \
    "fast week
fast today" "$(cat "$T/fbink.log")"
check "ROTATE=90 header tap (rate limited here)" 1 "$(grep -c 'refresh tap ignored' "$S/log.txt")"
sed -i '/^WIDTH=\|^HEIGHT=\|^ROTATE=/d' "$S/config"

# 6. a revoked token seen by a header refresh stops the dashboard (and no touch ever does)
reset pages 120
echo revoked > "$T/server"
taps "tap 500 40" "waitfor solar/log.txt stopped" stop
run_touch
check "revoked token on refresh runs stop_dashboard.sh" 1 "$(grep -c 'device token revoked' "$S/log.txt")"
check "the pid file is gone after the stop" 0 "$([ -f "$S/pids" ] && echo 1 || echo 0)"

# 7. the scheduled loop end to end: all pages in one go, Today in full, flips, and the stop script
reset calm 999
rm -f "$S/pids" "$S/pages/"*.png
echo pages > "$T/server"
taps "waitfor fbink.log full today" "tap $R $Y" "tap $R $Y" "sleep 60"
"$DASH" "$HERE/solar_dashboard.sh" loop > /dev/null 2>&1 &
wait_for fbink.log "fast savings"
wait_for requests.log offline
check "scheduled refresh: Today first, then the other pages, then the offline copy" "today
week
savings
health
offline" "$(cat "$T/requests.log")"
check "scheduled refresh shows Today in full; taps flip with fast refreshes" "full today
fast week
fast savings" "$(cat "$T/fbink.log")"
check "TOUCH_TO_EXIT is ignored and logged" 1 "$(grep -c 'TOUCH_TO_EXIT is no longer supported' "$S/log.txt")"
pids=$(cat "$S/pids")
check "pid file lists the loop, the touch loop and touchd" 3 "$(echo "$pids" | wc -w | tr -d ' ')"
"$DASH" "$HERE/stop_dashboard.sh"
i=0
while [ $i -lt 50 ]; do  # signals can take a moment under MSYS; on Linux this ends at once
    alive=""
    for p in $pids; do kill -0 "$p" 2> /dev/null && alive=1; done
    [ -z "$alive" ] && break
    sleep 0.1
    i=$((i + 1))
done
alive=""
for p in $pids; do kill -0 "$p" 2> /dev/null && alive="$alive $p:$(tr '\000' ' ' < /proc/$p/cmdline 2> /dev/null)"; done
check "stop_dashboard.sh ends the loop, the touch loop and touchd" "" "$alive"
check "stop removes the pid file" 0 "$([ -f "$S/pids" ] && echo 1 || echo 0)"

# 8. at night the loop downloads Today only, and taps are ignored
reset calm 999
rm -f "$S/pids"
echo calm > "$T/server"
taps "waitfor fbink.log full today" "tap $R $Y" "tap 500 40" "sleep 60"
"$DASH" "$HERE/solar_dashboard.sh" loop > /dev/null 2>&1 &
wait_for requests.log offline
wait_for solar/log.txt "touch pages on"
sleep 2
check "calm screen: only Today (and the offline copy) is downloaded" "today
offline" "$(cat "$T/requests.log")"
check "calm screen: taps draw nothing" "full today" "$(cat "$T/fbink.log")"
"$DASH" "$HERE/stop_dashboard.sh"

[ $fail = 0 ] && echo "all dashboard dry-run checks passed"
exit $fail
