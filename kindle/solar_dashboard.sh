#!/bin/sh
# Name: Solar Dashboard
# Author: solar_proj
# DontUseFBInk
#
# Shows the solar dashboard full-screen and refreshes it (IST) at :02 and :32 from 06:02 to
# 19:32, once at 21:02, then nothing until 06:02: two minutes after the backend's SEMS syncs
# (and nightly ML at 21:00), so each request shares the database wake-up the sync caused
# instead of waking it again (Neon free scales to zero). Tapping this starts a background loop
# and returns at once.
#
# Touch pages (TOUCH_PAGES=1, the default): each scheduled refresh downloads all four pages
# (Today, Week, Savings, Health) in the same wake-up; tapping the left / right edge flips between
# the saved copies without any network, tapping the header refreshes now (at most once a
# minute), and the screen goes back to Today 2 minutes after the last tap. No touch ever leaves
# the dashboard or brings back the Kindle UI: to stop it, revoke the device token from the
# laptop (it stops at the next refresh) or hold the power button ~40 s.
#
# Explore (EXPLORE=1, the default): tapping Today's summary block or a Week bar opens a day view /
# month calendar drawn by the server. Every tap in it is sent to the server with the current
# state; the server says what was tapped and returns the next picture and state
# (X-Explore-State), or "home" (back to Today). The evening update saves the last 7 days, so
# ‹ › between those days needs no network.
# Config: /mnt/us/solar/config   Log: /mnt/us/solar/log.txt   See kindle/README.md.
# Written for BusyBox 1.17 ash: plain POSIX sh only.

SOLAR_DIR=${SOLAR_DIR:-/mnt/us/solar}
FBINK=${FBINK:-/mnt/us/libkh/bin/fbink}
TOUCHD=${TOUCHD:-$SOLAR_DIR/touchd}
CONFIG=$SOLAR_DIR/config
LOG=$SOLAR_DIR/log.txt
PIDFILE=$SOLAR_DIR/pids
PAGES_DIR=$SOLAR_DIR/pages
EXPLORE_DIR=$SOLAR_DIR/explore  # the evening's day views, for instant ‹ ›
STATE=$SOLAR_DIR/state
OFFLINE=$SOLAR_DIR/offline.png
PAGES="today week savings health"  # tap order; the right edge goes forward and wraps around
NPAGES=4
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
    tr -d '\r' < "$CONFIG" > /tmp/solar_config.$$  # tolerate Windows line endings
    . /tmp/solar_config.$$
    rm -f /tmp/solar_config.$$
    BACKEND_URL=${BACKEND_URL%/}
    WIDTH=${WIDTH:-1072}
    HEIGHT=${HEIGHT:-1448}
    ROTATE=${ROTATE:-0}
    STOP_UI=${STOP_UI:-1}
    TOUCH_PAGES=${TOUCH_PAGES:-1}
    FULL_REFRESH_EVERY=${FULL_REFRESH_EVERY:-6}
    PAGE_TIMEOUT=${PAGE_TIMEOUT:-120}
    REFRESH_MIN_GAP=${REFRESH_MIN_GAP:-60}
    SCREEN_W=${SCREEN_W:-1072}
    SCREEN_H=${SCREEN_H:-1448}
    TOUCH_ROTATE=${TOUCH_ROTATE:-0}
    EXPLORE=${EXPLORE:-1}
    [ -n "$BACKEND_URL" ] && [ -n "$DEVICE_TOKEN" ]
}

ours() {  # a live process of this dashboard (after a reboot old numbers may be reused)
    tr '\000' ' ' < "/proc/$1/cmdline" 2> /dev/null | grep -q -e solar_dashboard -e touchd
}

running() {
    # The pid file survives a crash or a dead battery, and after a reboot another process may
    # have the same number: only a live process that is this script counts as "running".
    [ -f "$PIDFILE" ] || return 1
    p=$(head -n 1 "$PIDFILE")
    [ -n "$p" ] && kill -0 "$p" 2> /dev/null &&
        tr '\000' ' ' < "/proc/$p/cmdline" 2> /dev/null | grep -q solar_dashboard
}

prune_pids() {  # drop finished helpers (one per header tap) so the pid file stays short
    [ -f "$PIDFILE" ] || return
    keep=""
    for p in $(cat "$PIDFILE"); do
        kill -0 "$p" 2> /dev/null && ours "$p" && keep="$keep $p"
    done
    for p in $keep; do echo "$p"; done > "$PIDFILE.tmp" && mv -f "$PIDFILE.tmp" "$PIDFILE"
}

# --- small state files shared by the refresh loop and the touch loop ---

get() { cat "$STATE/$1" 2> /dev/null; }
put() { echo "$2" > "$STATE/$1.tmp" && mv -f "$STATE/$1.tmp" "$STATE/$1"; }

lock() {  # $1 = name, $2 = seconds to wait (0 = try once). mkdir is atomic; locks older than 5 min are stale.
    n=0
    while ! mkdir "$STATE/$1.lock" 2> /dev/null; do
        at=$(cat "$STATE/$1.lock/at" 2> /dev/null)
        if [ -n "$at" ] && [ $(($(date +%s) - at)) -gt 300 ]; then
            rm -rf "$STATE/$1.lock"
            continue
        fi
        [ $n -ge "$2" ] && return 1
        sleep 1
        n=$((n + 1))
    done
    date +%s > "$STATE/$1.lock/at"
}

unlock() { rm -rf "$STATE/$1.lock"; }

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

schedule() {  # sets NOW (epoch), IST (s since IST midnight), SLOT and NEXT (HH:MM)
    NOW=$(date +%s)
    IST=$(((NOW + 19800) % 86400))
    SLOT=$(next_slot $IST)
    NEXT=$(hhmm $SLOT)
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

# --- download ---

fetch_page() {  # $1 = page, $2 = next refresh HH:MM, $3 = timeout s -> 0 ok, 1 failed, 2 = 401, 3 = 403
    out=$PAGES_DIR/$1.png
    code=$(curl -sS -m "$3" -o "$out.tmp" -D "$STATE/headers.$1" -w '%{http_code}' \
        -H "X-Device-Token: $DEVICE_TOKEN" -H "X-Battery: $(battery)" -H "X-Next-Refresh: $2" \
        "$BACKEND_URL/api/kindle/dashboard.png?w=$WIDTH&h=$HEIGHT&rotate=$ROTATE&page=$1" 2>> "$LOG")
    if [ "$code" = "200" ] && [ -s "$out.tmp" ]; then
        mv -f "$out.tmp" "$out"  # atomic: a flip never shows a half-written file
        return 0
    fi
    rm -f "$out.tmp"
    log "fetch $1 failed (HTTP $code)"
    case "$code" in 401) return 2 ;; 403) return 3 ;; esac
    return 1
}

fetch_all() {  # $1 = next refresh HH:MM -> 0 ok, 1 failed, 2 = 401, 3 = 403 (from Today's fetch)
    delay=${RETRY_DELAY:-20}
    n=1
    while :; do  # Render free sleeps when idle: the first request can take ~1 min
        fetch_page today "$1" 120
        rc=$?
        case $rc in 0 | 2 | 3) break ;; esac
        [ $n -ge 4 ] && break
        sleep $delay
        delay=$((delay * 2))
        n=$((n + 1))
    done
    [ $rc = 0 ] || return $rc
    put last_fetch "$(date +%s)"
    # The other pages only when the server says they apply (not on the calm night screen) and
    # straight after Today, while the server and the database are awake: no extra wake-up.
    if [ "$TOUCH_PAGES" = 1 ] && grep -i -q '^x-screen: *pages' "$STATE/headers.today" 2> /dev/null; then
        for p in $PAGES; do
            [ "$p" = today ] || fetch_page "$p" "$1" 60 || log "keeping the previous $p page"
        done
        put screen pages
    else
        put screen calm
    fi
    return 0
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

explore_state_of() {  # $1 = headers file -> the X-Explore-State value (BusyBox 1.17: no grep -E)
    tr -d '\r' < "$1" 2> /dev/null | sed -n 's/^[Xx]-[Ee][Xx][Pp][Ll][Oo][Rr][Ee]-[Ss][Tt][Aa][Tt][Ee]: *//p' | tail -n 1
}

explore_url() {  # $1 = query (a state, or from=page) -> the explore.png URL
    echo "$BACKEND_URL/api/kindle/explore.png?w=$WIDTH&h=$HEIGHT&rotate=$ROTATE&$1"
}

prefetch_explore() {
    # The evening update: the default day view (no compare, whole day) of today and the 6 days
    # before, saved in $EXPLORE_DIR with the list of dates (newest first; consecutive lines are
    # consecutive days). The server works out each day before: "tap the left edge" of the last one.
    mkdir -p "$EXPLORE_DIR"
    : > "$EXPLORE_DIR/days.tmp"
    q="view=day"
    n=0
    while [ $n -lt 7 ]; do
        code=$(curl -sS -m 60 -o "$EXPLORE_DIR/new.tmp" -D "$STATE/headers.prefetch" -w '%{http_code}' \
            -H "X-Device-Token: $DEVICE_TOKEN" "$(explore_url "$q")" 2>> "$LOG")
        st=$(explore_state_of "$STATE/headers.prefetch")
        d=$(echo "$st" | sed -n 's/^view=day&date=\([0-9-]*\)&compare=none&zoom=day&cursor=$/\1/p')
        [ "$code" = 200 ] && [ -s "$EXPLORE_DIR/new.tmp" ] && [ -n "$d" ] || break
        mv -f "$EXPLORE_DIR/new.tmp" "$EXPLORE_DIR/$d.png"
        echo "$d" >> "$EXPLORE_DIR/days.tmp"
        q="$st&tap=$((WIDTH * 3 / 100)),$((HEIGHT / 2))"
        n=$((n + 1))
    done
    rm -f "$EXPLORE_DIR/new.tmp"
    for f in "$EXPLORE_DIR"/*.png; do  # drop older days
        [ -f "$f" ] || continue
        grep -q "^$(basename "$f" .png)\$" "$EXPLORE_DIR/days.tmp" || rm -f "$f"
    done
    mv -f "$EXPLORE_DIR/days.tmp" "$EXPLORE_DIR/days"
    log "explore: saved $n day views"
}

# --- display ---

show() {  # $1 = 1 for a full flashing refresh (clears e-ink ghosting), 0 for a fast one; $2 = image
    if [ "$1" = 1 ]; then
        "$FBINK" -q -f -g file="$2"
    elif [ -n "$FAST_WAVEFORM" ]; then
        "$FBINK" -q -W "$FAST_WAVEFORM" -g file="$2"
    else
        "$FBINK" -q -g file="$2"
    fi > /dev/null 2>&1
}

show_counted() {  # $1 = image; fast, but every FULL_REFRESH_EVERY-th flip is a full refresh
    f=$(get flips)
    flips=$((${f:-0} + 1))
    if [ $((flips % FULL_REFRESH_EVERY)) = 0 ]; then
        show 1 "$1"
    else
        show 0 "$1"
    fi
    put flips $flips
}

show_page() {  # $1 = page name; call with the screen lock held
    show_counted "$PAGES_DIR/$1.png"
    put page "$1"
}

show_explore() {  # $1 = image, $2 = its X-Explore-State; call with the screen lock held
    show_counted "$1"
    put explore "$2"
    put screen explore
}

go_today() {  # leave Explore; call with the screen lock held
    put screen pages
    put explore ""
    [ -s "$PAGES_DIR/today.png" ] && show_page today
}

page_at() {  # $1 = index -> page name
    i=0
    for p in $PAGES; do
        [ $i = "$1" ] && echo "$p" && return
        i=$((i + 1))
    done
    echo today
}

page_index() {  # $1 = page name -> index
    i=0
    for p in $PAGES; do
        [ "$p" = "$1" ] && echo $i && return
        i=$((i + 1))
    done
    echo 0
}

# --- touch (screen pixels from touchd -> image coordinates -> zones) ---

to_image() {  # $1 $2 = panel pixels (portrait) -> TX TY in the WIDTH x HEIGHT image before ROTATE
    case "$ROTATE" in
    90) TX=$2 TY=$((HEIGHT - 1 - $1)) ;;
    180) TX=$((WIDTH - 1 - $1)) TY=$((HEIGHT - 1 - $2)) ;;
    270) TX=$((WIDTH - 1 - $2)) TY=$1 ;;
    *) TX=$1 TY=$2 ;;
    esac
}

flip() {  # $1 = 1 (next) or -1 (previous), wrapping around; pages not downloaded yet are skipped
    lock screen 0 || return  # a scheduled update is drawing right now: ignore this tap
    cur=$(page_index "$(get page)")
    i=1
    target=""
    while [ $i -lt $NPAGES ]; do
        idx=$((((cur + $1 * i) % NPAGES + NPAGES) % NPAGES))
        name=$(page_at $idx)
        if [ -s "$PAGES_DIR/$name.png" ]; then
            target=$name
            break
        fi
        i=$((i + 1))
    done
    [ -n "$target" ] && show_page "$target"
    unlock screen
}

back_to_today() {  # touchd says nobody tapped for PAGE_TIMEOUT seconds
    if [ "$(get screen)" = explore ]; then
        in_flight && return
        lock screen 0 || return
        [ "$(get screen)" = explore ] && go_today
        unlock screen
        return
    fi
    [ "$(get screen)" = pages ] && [ "$(get page)" != today ] || return
    lock screen 0 || return
    [ -s "$PAGES_DIR/today.png" ] && show_page today
    unlock screen
}

refresh_now() {  # header tap: download all pages again now, at most once per REFRESH_MIN_GAP
    last=$(get last_fetch)
    now=$(date +%s)
    if [ $((now - ${last:-0})) -lt "$REFRESH_MIN_GAP" ]; then
        log "refresh tap ignored: updated $((now - ${last:-0})) s ago"
        return
    fi
    lock fetch 0 || return  # already updating
    put last_fetch "$now"   # the limit also holds when this attempt fails
    log "refresh tapped"
    (
        say "Updating..."
        schedule
        wifi_up || log "wifi not connected yet"
        fetch_all "$NEXT"
        rc=$?
        unlock fetch
        if [ $rc = 3 ]; then
            log "device token revoked: stopping the dashboard"
            sh "$HERE/stop_dashboard.sh"
            exit 0
        fi
        lock screen 30 || exit 0
        page=$(get page)
        [ "$(get screen)" = pages ] && [ -s "$PAGES_DIR/$page.png" ] || page=today
        [ $rc = 0 ] || log "refresh failed, keeping the saved pages"
        if [ -s "$PAGES_DIR/$page.png" ]; then
            show 1 "$PAGES_DIR/$page.png"
            put page "$page"
            put flips 0
        fi
        unlock screen
    ) &
    echo $! >> "$PIDFILE"
}

# --- explore ---

in_flight() {  # an explore request is running (taps meanwhile are ignored); stale after 5 min
    [ -d "$STATE/explore.lock" ] || return 1
    at=$(cat "$STATE/explore.lock/at" 2> /dev/null)
    [ -z "$at" ] || [ $(($(date +%s) - at)) -le 300 ]
}

explore_zone() {  # coarse zones of Today / Week whose taps go to the server (kindle/README.md)
    case "$(get page)" in
    today) [ $TY -lt $((HEIGHT * 38 / 100)) ] ;;  # TODAY SO FAR block (the header is checked first)
    week) [ $TY -ge $((HEIGHT * 19 / 100)) ] && [ $TY -lt $((HEIGHT * 48 / 100)) ] ||
        [ $TY -ge $((HEIGHT * 79 / 100)) ] ;;  # the 30-day bars, the BY MONTH rows
    *) return 1 ;;
    esac
}

redraw_current() {  # the picture under a "loading..." line again; call with the screen lock held
    if [ "$(get screen)" = explore ] && [ -s "$PAGES_DIR/explore.png" ]; then
        show 0 "$PAGES_DIR/explore.png"
    elif [ -s "$PAGES_DIR/$(get page).png" ]; then
        show 0 "$PAGES_DIR/$(get page).png"
    fi
}

explore_request() {  # $1 = query: the current state, or from=today|week. Runs in the background.
    lock explore 0 || return
    q="$1&tap=$TX,$TY"
    was=$(get screen)
    (
        id="$(date +%s)-$TX-$TY"
        put explore_busy "$id"
        (  # a small "loading..." line when the answer takes more than a second
            sleep 1
            lock screen 0 || exit 0
            [ "$(get explore_busy)" = "$id" ] && say "loading..."
            unlock screen
        ) &
        out=$PAGES_DIR/explore.png
        code=$(curl -sS -m 60 -o "$out.tmp" -D "$STATE/headers.explore" -w '%{http_code}' \
            -H "X-Device-Token: $DEVICE_TOKEN" "$(explore_url "$q")" 2>> "$LOG")
        new=$(explore_state_of "$STATE/headers.explore")
        lock screen 30 || { unlock screen; lock screen 0; }
        put explore_busy ""
        scr=$(get screen)
        if [ "$scr" != "$was" ]; then
            rm -f "$out.tmp"  # a scheduled update (or the timeout) went back to Today meanwhile
        elif [ "$code" = 200 ] && [ -s "$out.tmp" ] && [ -n "$new" ]; then
            mv -f "$out.tmp" "$out"
            show_explore "$out" "$new"
        elif [ "$code" = 204 ]; then
            rm -f "$out.tmp"
            [ "$new" = home ] && go_today  # "none": nothing was hit
        else
            rm -f "$out.tmp"
            log "explore request failed (HTTP $code)"
            redraw_current
            say "offline"
        fi
        unlock screen
        unlock explore
        if [ "$code" = 403 ]; then
            log "device token revoked: stopping the dashboard"
            sh "$HERE/stop_dashboard.sh"
        fi
    ) &
    echo $! >> "$PIDFILE"
}

neighbour() {  # $1 = date, $2 = -1 (day before) | 1 (day after) -> its saved day, if any
    [ -f "$EXPLORE_DIR/days" ] || return
    if [ "$2" = -1 ]; then  # the list is newest first: the day before is on the next line
        awk -v d="$1" 'f { print; exit } $0 == d { f = 1 }' "$EXPLORE_DIR/days"
    else
        awk -v d="$1" '$0 == d { print p; exit } { p = $0 }' "$EXPLORE_DIR/days"
    fi
}

explore_tap() {  # a tap in Explore: ask the server, except ‹ › from a default day view to a saved day
    st=$(get explore)
    dir=0
    if [ $TY -lt $((HEIGHT * 70 / 100)) ] || [ $TY -ge $((HEIGHT * 76 / 100)) ]; then  # not the buttons
        [ $TX -lt $((WIDTH * 15 / 100)) ] && dir=-1
        [ $TX -ge $((WIDTH - WIDTH * 15 / 100)) ] && dir=1
    fi
    d=$(echo "$st" | sed -n 's/^view=day&date=\([0-9-]*\)&compare=none&zoom=day&cursor=$/\1/p')
    if [ $dir != 0 ] && [ -n "$d" ]; then
        nd=$(neighbour "$d" $dir)  # (not $n: lock uses that)
        if [ -n "$nd" ] && [ -s "$EXPLORE_DIR/$nd.png" ]; then
            lock screen 0 || return
            cp -f "$EXPLORE_DIR/$nd.png" "$PAGES_DIR/explore.png"
            show_explore "$EXPLORE_DIR/$nd.png" "view=day&date=$nd&compare=none&zoom=day&cursor="
            unlock screen
            return
        fi
    fi
    explore_request "$st"
}

on_tap() {  # $1 $2 = panel pixels from touchd
    [ "$TOUCH_DEBUG" = 1 ] && log "tap $1 $2"
    scr=$(get screen)
    [ "$scr" = pages ] || [ "$scr" = explore ] || return  # night / offline / calm: taps ignored
    in_flight && return  # one explore request at a time
    to_image "$1" "$2"
    if [ "$scr" = explore ]; then
        explore_tap
    elif [ $TY -lt $((HEIGHT * 13 / 100)) ]; then
        refresh_now
    elif [ $TY -ge $((HEIGHT * 93 / 100)) ]; then
        :  # footer: ignored
    elif [ "$EXPLORE" = 1 ] && explore_zone; then
        explore_request "from=$(get page)"
    elif [ $TX -lt $((WIDTH * 22 / 100)) ]; then
        flip -1
    elif [ $TX -ge $((WIDTH - WIDTH * 22 / 100)) ]; then
        flip 1
    fi  # the middle of the screen does nothing
}

touch_loop() {  # $1 = touchd binary. Reads "tap X Y" / "idle" lines; never stops the dashboard.
    load_config
    args="-P $PIDFILE -w $SCREEN_W -h $SCREEN_H -r $TOUCH_ROTATE -i $PAGE_TIMEOUT"
    [ "$TOUCH_MIRROR_X" = 1 ] && args="$args -x"
    [ "$TOUCH_MIRROR_Y" = 1 ] && args="$args -y"
    [ "$TOUCH_DEBUG" = 1 ] && args="$args -d"
    [ -n "$TOUCH_DEVICE" ] && args="$args -e $TOUCH_DEVICE"
    fails=0
    while [ -f "$PIDFILE" ]; do
        started=$(date +%s)
        "$1" $args 2>> "$LOG" | while read -r kind x y; do
            case "$kind" in
            tap) on_tap "$x" "$y" ;;
            idle) back_to_today ;;
            esac
        done
        [ -f "$PIDFILE" ] || break
        if [ $(($(date +%s) - started)) -lt 60 ]; then fails=$((fails + 1)); else fails=0; fi
        if [ $fails -ge 5 ]; then
            log "touchd keeps stopping: touch pages off until the next start"
            break
        fi
        log "touchd stopped; restarting in 10 s"
        sleep 10
    done
}

start_touch() {
    bin=$TOUCHD
    if [ ! -f "$bin" ]; then
        log "touch pages off: $TOUCHD not found (copy kindle/touchd/touchd there)"
        return 1
    fi
    if [ ! -x "$bin" ]; then  # e.g. a mount without exec: run a copy from /tmp
        cp -f "$bin" /tmp/solar_touchd && chmod 755 /tmp/solar_touchd && bin=/tmp/solar_touchd || {
            log "touch pages off: cannot run $TOUCHD"
            return 1
        }
    fi
    sh "$SELF" touch "$bin" > /dev/null 2>&1 &
    echo $! >> "$PIDFILE"
    log "touch pages on ($bin)"
}

# --- main loop ---

main_loop() {
    echo $$ > "$PIDFILE"
    load_config
    mkdir -p "$PAGES_DIR" "$STATE"
    rm -rf "$STATE"/*.lock  # left over from a crash or a dead battery
    put screen calm
    put page today
    put flips 0
    put explore ""
    log "loop started (pid $$, stop UI: $STOP_UI, touch pages: $TOUCH_PAGES)"
    [ -n "$TOUCH_TO_EXIT" ] && log "TOUCH_TO_EXIT is no longer supported: touches never leave the dashboard"
    lipc-set-prop com.lab126.powerd preventScreenSaver 1
    if [ "$STOP_UI" = 1 ]; then
        ui_stop
        say "Solar Dashboard: loading..."
    fi
    count=0
    offline_shown=0
    touch_started=0
    while :; do
        load_config || log "config incomplete"
        schedule
        wifi_up || log "wifi not connected yet"
        lock fetch 180 || { unlock fetch; lock fetch 0; }  # wait for a tap-started update first
        fetch_all "$NEXT"
        rc=$?
        unlock fetch
        if [ $rc = 0 ]; then
            count=$((count + 1))
            # every scheduled update: Today, with a full flash to clear ghosting
            lock screen 30 || { unlock screen; lock screen 0; }
            show 1 "$PAGES_DIR/today.png"
            put page today
            put flips 0
            unlock screen
            offline_shown=0
            log "updated (#$count, $(get screen)), next $NEXT IST"
            fetch_offline_copy
            # the 21:02 update (inside the nightly-ML wake-up): save the last 7 day views
            if [ "$EXPLORE" = 1 ] && [ $((IST / 60)) -ge 1255 ] && [ $((IST / 60)) -lt 1300 ]; then
                prefetch_explore
            fi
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
            # "Not connected") instead of an error, and ignore taps until an update works.
            put screen calm
            if [ -s "$OFFLINE" ] && [ $offline_shown = 0 ]; then
                lock screen 30 || { unlock screen; lock screen 0; }
                show 1 "$OFFLINE"
                put page today
                unlock screen
                offline_shown=1
            fi
            log "update failed, showing the offline copy; next try $NEXT IST"
        fi
        prune_pids
        if [ $touch_started = 0 ] && [ "$TOUCH_PAGES" = 1 ]; then
            start_touch
            touch_started=1
        fi
        sleep_until $((NOW + SLOT - IST))
    done
}

mkdir -p "$SOLAR_DIR"
case "$1" in
loop)
    main_loop
    exit 0
    ;;
touch)
    touch_loop "$2"
    exit 0
    ;;
prefetch)  # the evening's explore download on its own (tests, or by hand over SSH)
    load_config && mkdir -p "$STATE" && prefetch_explore
    exit 0
    ;;
esac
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
