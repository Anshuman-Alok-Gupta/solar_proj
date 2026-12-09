#!/bin/sh
# Dry run of solar_dashboard.sh's touch pages under a plain POSIX shell (dash, like BusyBox ash):
# stub fbink / curl / lipc / gasgauge, and a fake touchd that replays taps from a file.
# Checks the tap zones, wrap-around, the full refresh every 6th flip, the refresh-now rate limit,
# going back to Today, ignored taps on the calm (night) screen, the token-revoke stop, a
# scheduled refresh end to end (all four pages in one go, Today first), and Explore: entering it
# from Today / Week, taps sent with the X-Explore-State, ‹ › from the evening's saved days,
# compare cycling, "home", the timeout, offline, one request at a time and the evening prefetch.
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
case $url in
*/explore.png*)  # answers from $T/explore_queue ("CODE STATE" per line), after $T/explore_delay s
    echo "explore ${url#*rotate=*&}" >> "$T/requests.log"
    [ -s "$T/explore_delay" ] && sleep "$(cat "$T/explore_delay")"
    [ "$(cat "$T/server")" = down ] && { printf 000; exit 7; }
    line=$(head -n 1 "$T/explore_queue")
    sed -i 1d "$T/explore_queue"
    code=${line%% *}
    [ "$code" = 200 ] && echo "PNG explore" > "$out"
    [ "$code" = 200 ] || : > "$out"
    printf 'HTTP/1.1 %s X\r\nx-explore-state: %s\r\n\r\n' "$code" "${line#* }" > "$hdr"
    printf %s "$code"
    exit 0
    ;;
*layout=offline*) page=offline ;;
*) page=$(echo "$url" | sed -n 's/.*[?&]page=\([a-z]*\).*/\1/p') ;;
esac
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
# $T/FILE), "waitgone PATH" (until $T/PATH is gone), "stop" (remove the pid file and end, which ends
# the touch loop)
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
    waitgone)
        i=0
        while [ -e "$T/$b" ] && [ $i -lt 300 ]; do sleep 0.1; i=$((i + 1)); done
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
    echo "" > "$S/state/explore"
    : > "$T/explore_queue"
    : > "$T/explore_delay"
    rm -rf "$S/state/"*.lock "$S/explore" "$S/pages/explore.png"
}
queue() { printf '%s\n' "$@" > "$T/explore_queue"; }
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

# 3. night / calm screen: every tap is ignored (Explore too)
reset calm 300
taps "tap $R $Y" "tap $L $Y" "tap 500 40" "tap 536 400" "idle" stop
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
# image right edge (x=1400) = panel y 1400; image y 600 = panel x 1071-600 (below Week's bars)
taps "tap 471 1400" "tap 471 30" "tap 1060 700" stop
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
# (EXPLORE=0 so a run at 21:00 IST does not add the evening prefetch to the request log)
reset calm 999
echo "EXPLORE=0" >> "$S/config"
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
sed -i '/^EXPLORE=/d' "$S/config"

D10="view=day&date=2026-12-10&compare=none&zoom=day&cursor="
# 9. Explore from Today: the summary block opens it; chart tap, Compare, header = home
reset pages 5
queue "200 $D10" "200 view=day&date=2026-12-10&compare=none&zoom=day&cursor=11:30" \
    "200 view=day&date=2026-12-10&compare=yesterday&zoom=day&cursor=11:30" "204 home"
taps "tap 536 400" "waitfor solar/state/screen explore" "waitgone solar/state/explore.lock" \
    "tap 536 600" "waitfor solar/state/explore 11:30" "waitgone solar/state/explore.lock" \
    "tap 150 1050" "waitfor solar/state/explore yesterday" "waitgone solar/state/explore.lock" \
    "tap 536 60" "waitfor solar/state/screen pages" "waitgone solar/state/explore.lock" stop
run_touch
check "Explore: each tap is sent with the current state; the answer's state is kept" \
    "explore from=today&tap=536,400
explore $D10&tap=536,600
explore view=day&date=2026-12-10&compare=none&zoom=day&cursor=11:30&tap=150,1050
explore view=day&date=2026-12-10&compare=yesterday&zoom=day&cursor=11:30&tap=536,60" "$(cat "$T/requests.log")"
check "Explore pictures are fast refreshes; home shows Today" "fast explore
fast explore
fast explore
fast today" "$(grep -v "^say loading" "$T/fbink.log")"
check "after home: pages mode, no Explore state" "pages|" "$(cat "$S/state/screen")|$(cat "$S/state/explore")"

# 10. Explore from Week: bars and month rows (even under the edges), elsewhere the edges flip;
# a tap the server maps to nothing changes nothing; the 2-min timeout leaves Explore
reset pages 5
echo week > "$S/state/page"
queue "204 none" "200 view=month&month=2026-11"
taps "tap $L 760" "waitfor fbink.log today" "tap $R 760" "waitfor fbink.log week" \
    "tap 536 1340" "waitfor requests.log 1340" "waitgone solar/state/explore.lock" "tap $L 500" "waitfor solar/state/screen explore" "waitgone solar/state/explore.lock" "idle" stop
run_touch
check "Week: edge flips outside the bars; a BY MONTH row and a bar under the edge go to the server" \
    "explore from=week&tap=536,1340
explore from=week&tap=$L,500" "$(cat "$T/requests.log")"
check "Week: 204 none draws nothing; the month opens; idle goes back to Today" "fast today
fast week
fast explore
fast today" "$(grep -v "^say loading" "$T/fbink.log")"
check "the timeout leaves Explore" "pages" "$(cat "$S/state/screen")"

# 11. ‹ › from a default day view use the evening's saved days; anything else asks the server
reset explore 5
echo "$D10" > "$S/state/explore"
echo "PNG explore" > "$S/pages/explore.png"
mkdir -p "$S/explore"
printf '2026-12-10\n2026-12-09\n2026-12-08\n' > "$S/explore/days"
for d in 2026-12-10 2026-12-09 2026-12-08; do echo "PNG $d" > "$S/explore/$d.png"; done
queue "200 view=day&date=2026-12-07&compare=none&zoom=day&cursor=" \
    "200 view=day&date=2026-12-08&compare=none&zoom=day&cursor=" \
    "200 view=day&date=2026-12-09&compare=yesterday&zoom=day&cursor=" \
    "200 view=day&date=2026-12-08&compare=yesterday&zoom=day&cursor="
taps "tap $L $Y" "tap $L $Y" "tap $L $Y" "waitfor solar/state/explore 12-07" "waitgone solar/state/explore.lock" \
    "tap 1050 $Y" "waitfor solar/state/explore 12-08" "waitgone solar/state/explore.lock" "tap 1050 $Y" \
    "tap $L 1050" "waitfor solar/state/explore yesterday" "waitgone solar/state/explore.lock" \
    "tap $L $Y" "waitfor solar/state/explore 12-08&compare=yesterday" "waitgone solar/state/explore.lock" stop
run_touch
check "saved days need no request; the oldest saved day, buttons and other modes ask the server" \
    "explore view=day&date=2026-12-08&compare=none&zoom=day&cursor=&tap=$L,$Y
explore view=day&date=2026-12-07&compare=none&zoom=day&cursor=&tap=1050,$Y
explore view=day&date=2026-12-09&compare=none&zoom=day&cursor=&tap=$L,1050
explore view=day&date=2026-12-09&compare=yesterday&zoom=day&cursor=&tap=$L,$Y" "$(cat "$T/requests.log")"
check "saved days are shown at once; every 6th picture is a full refresh" "fast 2026-12-09
fast 2026-12-08
fast explore
fast explore
fast 2026-12-09
full explore
fast explore" "$(grep -v "^say loading" "$T/fbink.log")"

# 12. offline in Explore: the last picture again + "offline", the state is kept, taps work again
reset explore 5
echo "$D10" > "$S/state/explore"
echo "PNG explore" > "$S/pages/explore.png"
echo down > "$T/server"
taps "tap 536 600" "waitfor fbink.log offline" "waitgone solar/state/explore.lock" "tap 536 600" "waitfor solar/log.txt failed.*failed" \
    "waitgone solar/state/explore.lock" stop
run_touch
check "offline: last picture + 'offline', twice (the first request does not block the next)" "fast explore
say offline
fast explore
say offline" "$(cat "$T/fbink.log")"
check "offline: still in Explore with the same state" "explore $D10" "$(cat "$S/state/screen") $(cat "$S/state/explore")"

# 13. one request at a time; "loading..." when it takes more than a second
reset pages 5
echo 2 > "$T/explore_delay"
queue "200 $D10" "200 $D10"
taps "tap 536 400" "sleep 0.3" "tap 536 400" "tap $R $Y" "waitfor solar/state/screen explore" "waitgone solar/state/explore.lock" stop
run_touch
check "taps during a request are ignored" "explore from=today&tap=536,400" "$(cat "$T/requests.log")"
check "a slow answer shows 'loading...' first" "say loading...
fast explore" "$(cat "$T/fbink.log")"

# 14. the evening prefetch: today and the 6 days before, each the server's "‹" of the last;
# older saved days are removed; a chain stops where the server has nothing before
reset calm 5
mkdir -p "$S/explore"
echo old > "$S/explore/2026-11-01.png"
q=""
for k in 10 09 08 07 06 05 04; do q="$q|200 view=day&date=2026-12-$k&compare=none&zoom=day&cursor="; done
echo "$q" | tr '|' '\n' | sed 1d > "$T/explore_queue"
"$DASH" "$HERE/solar_dashboard.sh" prefetch
check "prefetch asks for today, then taps the left edge of each day" "explore view=day
explore $D10&tap=32,724
explore view=day&date=2026-12-09&compare=none&zoom=day&cursor=&tap=32,724" "$(head -n 3 "$T/requests.log")"
check "prefetch saves 7 days, newest first, and drops older files" \
    "2026-12-10 2026-12-09 2026-12-08 2026-12-07 2026-12-06 2026-12-05 2026-12-04|7" \
    "$(tr '\n' ' ' < "$S/explore/days" | sed 's/ $//')|$(ls "$S/explore/"*.png | wc -l | tr -d ' ')"
reset calm 5
queue "200 view=day&date=2026-09-13&compare=none&zoom=day&cursor=" \
    "200 view=day&date=2026-09-12&compare=none&zoom=day&cursor=" "204 none"
"$DASH" "$HERE/solar_dashboard.sh" prefetch
check "prefetch stops at the first data day" "2026-09-13 2026-09-12" "$(tr '\n' ' ' < "$S/explore/days" | sed 's/ $//')"

[ $fail = 0 ] && echo "all dashboard dry-run checks passed"
exit $fail
