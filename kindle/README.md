# Kindle e-ink solar dashboard

Turns a jailbroken Kindle into a wall display for the plant. The day screen answers "is today a good
day?" at a glance: today's kWh against today's forecast (an **On track / Ahead / Behind** pill and a
progress bar), power now, today's power curve over yesterday's, the sky hour by hour, the last 7 days,
tomorrow's forecast, this month and savings, and the Kindle's battery (alerts stay in the web app's
Anomaly Centre). After sunset it switches to a calm night screen: generated today and total generated
so far as two big rows, tomorrow's forecast, the last 7 days, this month and the next update time.

By day the screen has **four touch pages**: tap the right edge for the next page, the left edge for the
previous one (Today → Week → Savings → Health → Today), tap the header to refresh now. See
[Touch pages](#touch-pages). Tapping Today's numbers or a bar on the Week page opens **Explore**: any
past day with a compare line and a cursor, and a month calendar. See [Explore](#explore).

| Today | Week | Savings | Health |
|---|---|---|---|
| ![today](../docs/screenshots/kindle-page-today.png) | ![week](../docs/screenshots/kindle-page-week.png) | ![savings](../docs/screenshots/kindle-page-savings.png) | ![health](../docs/screenshots/kindle-page-health.png) |

(More samples: `kindle-page-health-normal.png` (output normal for the weather) and
`kindle-page-savings-nobills.png` (before the first bill) in `docs/screenshots/`.)

| Day (12:20) | Morning (07:45) | Cloudy (13:10) | Night |
|---|---|---|---|
| ![day](../docs/screenshots/kindle-v2-day.png) | ![morning](../docs/screenshots/kindle-v2-morning.png) | ![cloudy](../docs/screenshots/kindle-v2-cloudy.png) | ![night](../docs/screenshots/kindle-v2-night.png) |

(Samples drawn from made-up values without a database: `cd backend; uv run python
scripts/render_kindle_mock.py ../docs/screenshots`. The pace, chart scale, sky icons, week maths, bill
reminder and performance check are computed by the renderer from those values. `scripts/render_kindle_sample.py` renders from a local copy of the real
data instead.)

### What the day screen shows

* **Today so far + pace.** Today's kWh, and on the right "Forecast today ~X kWh" (the latest stored
  forecast for today; hidden like every forecast when its model was trained on demo data). The bar runs
  from 0 to that forecast, filled to today's kWh, with a tick at "expected by now" = today's forecast ×
  the share of yesterday's energy made by the same time of day (if yesterday's curve is unusable:
  incomplete, holes over an hour or under 0.5 kWh, the share of a clear-sky sine day between today's
  sunrise and sunset). Within ±10 % of that is **On track**, above **Ahead**, below **Behind**. Before
  08:30, or while less than 0.5 kWh is expected, there is no pill. No forecast for today: no bar, no pill.
* **Now + peak**, then the **chart**: today as a grey area with a thick line, yesterday as a dashed line.
  The power axis fits the day (the higher of today's and yesterday's peak + 25 %, in 0.5 kW steps, at
  least 1 kW), not the plant's 5 kW capacity. Gaps over 15 min in either curve stay gaps.
* **Sky**: one icon per daylight hour from the hourly cloud cover (observed where stored, else the latest
  forecast): filled sun < 10 %, outline sun < 30 %, sun and cloud < 70 %, grey cloud from 70 %. Left out
  when there is no weather data.
* **Last 7 days**: the 7 previous days as black bars (real data only; a missing day keeps its slot with
  "—") and today as a grey bar inside a dashed outline that reaches today's forecast; "avg" is the mean
  of the full days.
* **Tomorrow** (forecast) and **Month** kWh with savings ("saved so far" from the bills, "saved ~" the
  tariff estimate without bills) on one line.

## How it works

* The backend draws the whole screen as one 8-bit grayscale PNG (`GET /api/kindle/dashboard.png`,
  Pillow, `backend/app/services/kindle_render.py`). It is cached per plant for 5 minutes.
* The Kindle only downloads that PNG with `curl` and shows it with FBInk. No rendering on the device.
* Authentication: a **device token** in the `X-Device-Token` header. It is read-only and opens
  nothing but the dashboard image of one plant. Only its SHA-256 is stored on the server; it can be
  revoked at any time.
* Schedule (IST, independent of the Kindle's own time zone): at :02 and :32 from 06:02 to 19:32, once
  at 21:02, then nothing until 06:02. That is two minutes after the backend's SEMS syncs (and nightly
  ML at 21:00), so each request shares the database wake-up the sync caused (Neon free scales to zero). Each request retries 4 times with backoff (20/40/80/160 s) and
  a 120 s timeout, because Render's free tier needs about a minute to wake up.
* Every scheduled update is a full flashing refresh (clears ghosting); page flips are fast, with a full
  one every 6th flip.
* **Savings** use your electricity bills: "Saved so far" is the web Overview's figure, measured from the
  uploaded bills plus the tariff estimate for days no bill covers yet (since the last meter reading).
  Without any bill it falls back to this month's tariff estimate ("SAVED (ESTIMATE)").
* **Bill reminder** (calm screen): "✓ October bill uploaded" while the latest bill is in; once the next
  bill is due (one month after the latest bill date) and missing, a black "Reminder: November bill not
  uploaded yet" until you upload it in the web app (Bills).
* **No error screens.** When something is wrong the calm screen is shown instead (generated
  today + total generated, forecast, this month):
  * the inverter or SEMS stops reporting in daylight: the server draws it, with "No live data
    since HH:MM" in the header;
  * the Kindle cannot reach the server (Wi-Fi down, Render down): after every good update it also
    saves an offline copy (`solar/offline.png`, marked "Not connected · showing the last data" and
    "Data from HH:MM"), and shows that copy when an update fails, until a later update works.
* While it runs, the Kindle UI is stopped (clean screen, less battery) and the screensaver is
  disabled. It is a locked wall display: **no touch ever leaves the dashboard** or brings back the
  Kindle UI (taps only flip pages or refresh). It is stopped from the laptop instead, see
  [Stop it](#stop-it).

## Touch pages

| Where | What it does |
|---|---|
| Header (top 13 %, full width) | refresh now: downloads all pages again, at most once per 60 s (more taps are ignored) |
| Today: the TODAY SO FAR block (13–38 % of the height, full width) | opens [Explore](#explore) for today |
| Week: the 30-day bars (19–48 %) and the BY MONTH rows (79–93 %), full width | opens that day / that month in Explore |
| Left 22 % of the width (elsewhere below the header, above the bottom row) | previous page |
| Right 22 % | next page (after Health comes Today again) |
| Anywhere else, swipes, long presses (> 0.8 s), two fingers | nothing |

On Today and Week the Explore areas win over the edges (the bars run edge to edge, and the newest
days are on the right), so flip those two pages with the edges in the middle of the screen, where the
faint ‹ › are.

* **Pages.** Today (the day screen above), **Week** (last 30 days, best / lowest / trend, this week vs
  the same time last week, kWh by month), **Savings** (saved so far from your bills plus the labelled
  estimate for days not billed yet, the last bill with the units the house used split into "from grid"
  and "solar", the next-bill reminder, this month's kWh) and
  **Health** (performance check and the status of inverter, syncs, forecast model, alerts and the last
  panel cleaning). The dots in the footer show which page is up; faint ‹ › mark the tap edges.
* **No extra requests.** At each scheduled update the Kindle downloads Today and then, in the same
  wake-up of the server and the database, the other three pages into `solar/pages/`. A flip only shows
  the saved picture (instant, no Wi-Fi). Only a header tap downloads outside the schedule.
* **Back to Today** 2 minutes after the last tap, and after every scheduled update.
* **Night, no live data or offline:** one calm screen without page dots; all taps are ignored.
* **Health → "Check: output falling faster than the season"** compares kWh per unit of sunshine on the
  clear days of the last 30 days with the start of that window. Log panel cleanings in the web app
  (Settings → Panel cleaning): the check then compares with the days after the latest cleaning.
* Taps are read by `touchd` (a 50 KB static ARM program, source `touchd/touchd.c`, rebuilt with
  `sh kindle/touchd/build.sh` and Zig). It only prints taps; the shell loop decides what they do.

## Explore

A day view and a month calendar, outside the four-page loop, drawn by the server
(`GET /api/kindle/explore.png`, same device token, read-only).

| Day view (7 Dec, compare = before cleaning, cursor 11:30) | Morning zoom | Month |
|---|---|---|
| ![day](../docs/screenshots/kindle-explore-day.png) | ![morning](../docs/screenshots/kindle-explore-day-morning.png) | ![month](../docs/screenshots/kindle-explore-month-dec.png) |

(More: `kindle-explore-day-nodata.png`, `kindle-explore-month-nov.png` in `docs/screenshots/`.)

**Day view.** Header: ‹ date ›, the sky from the daytime mean cloud cover (< 20 % clear, < 60 % partly
cloudy, < 85 % cloudy, else overcast; rain from the day's weather), "N days after cleaning" within 14 days
of a logged cleaning, and that day's system changes. Then the day's kWh, "Forecast was X kWh · ±%" (the
latest forecast issued before the day; hidden when there is none or its model was trained on demo
data), the peak, morning (before 12:00) and afternoon kWh, and with a compare day "vs 3 Dec: +0.8 / +1.3
kWh" (morning / afternoon). The chart: the day solid with grey fill, the compare day dashed, a light
**shadow** band over hours where clear days are consistently low (see below), and the cursor with its
readout (time, kW, kWh so far, the compare day's kW then and the % difference). **Events this week**:
cleanings and system changes from the 7 days before the day to the Sunday of its week, each with its
measured effect (mean kWh of up to 4 clear-ish days after against up to 4 before, "~+1.7 kWh/day
since", or "checking…" until there are 2 on each side), and the bill due date of the latest bill.

* **Compare** cycles none → yesterday → before cleaning (the clearest of the 7 days before the latest
  cleaning) → best day (the highest other day of the same month) → last week (same weekday). A compare
  day without data says "no data for 3 Dec" and draws no dashed line.
* **Morning / Whole day / Afternoon**: 06:00–12:00, 06:00–19:00, 12:00–19:00, the power axis rescaled.
* **Shadow band**: from the last 14 clear-ish days, power per hour divided by an estimate of the
  clear-sky sun on the panels (tilt and azimuth from Settings); an hour gets the band when it is under
  60 % of that day's midday level on at least 70 % of the days (at least 5 days). Otherwise there is no
  band. (Nov 2026 had none: the 08:00–08:40 dip is about 25 %.)

**Month calendar.** Total, average per day, best and lowest; a Monday-first grid (5 or 6 rows) with each
day's kWh, darker = more, in 4 steps from the month's lowest to its best day (legend); days without data
keep an empty cell, future days none. Under it up to two notes from the data: the lowest day with its
cloud cover and rain, and the first-week vs last-week average. A cause (dust, shade) is only named when
the Health performance check agrees.

| Where (Explore) | What it does |
|---|---|
| Header, middle | back to Today |
| Header, the ‹ › corners, or the left / right 15 % below it | day before / after (month in the calendar); never before the first data day or after today |
| Day view: the button row | Compare (next mode) / Morning / Whole day / Afternoon (they win over the edges) |
| Day view: the chart | cursor at the nearest reading |
| Month: a day | opens that day (the cells win over the edges) |
| No tap for 2 minutes, or a scheduled update | back to Today |

* **How it talks to the server.** The Kindle keeps the last `X-Explore-State`
  (`view=day&date=2026-12-07&compare=cleaning&zoom=day&cursor=11:30` or `view=month&month=2026-11`) in
  `solar/state/explore` and sends every tap as `explore.png?<state>&tap=X,Y` (`&from=today|week` from
  the pages). The server decides what was hit and answers with the next picture and state, or `204` with
  `X-Explore-State: home` (back to Today) or `none` (nothing hit). One request at a time: taps while it
  runs are ignored, "loading..." appears after a second, and without a connection the last picture
  stays with "offline". Renders are cached on the server for 10 minutes per state.
* **Saved days.** The 21:02 update (inside the nightly-ML wake-up, after the 20:45 sync) also saves the
  default day view of today and the 6 days before in `solar/explore/` (7 requests). ‹ › from a default
  view (no compare, whole day, no cursor) to one of those days is instant and needs no network. No other
  new scheduled requests: Explore otherwise only asks when you tap (each tap can wake the database).
* `EXPLORE=0` in the config turns it off (those areas flip pages again).

### Calibration

touchd scales the panel's raw coordinates with the ranges the touch driver reports, so on a Paperwhite 3
in portrait nothing needs setting. If taps land on the wrong side (another Kindle model, a landscape
mount, a mirrored panel):

1. Put `TOUCH_DEBUG=1` in `solar\config`, start the dashboard, and tap the **top-left** and then the
   **bottom-right** corner once each.
2. Stop it, connect USB and look at `solar\log.txt`: the lines `tap X Y` should read about `tap 0 0`
   and `tap 1071 1447` (screen pixels, portrait). The device it picked is on the `touchd: reading ...` line.
3. Fix with `TOUCH_ROTATE=90|180|270` (panel turned clockwise against the screen) and/or
   `TOUCH_MIRROR_X=1` / `TOUCH_MIRROR_Y=1`, and remove `TOUCH_DEBUG`. `ROTATE` (how the picture is
   mounted) is applied after this automatically, so the zones follow the picture. A different
   input device can be forced with `TOUCH_DEVICE=/dev/input/eventN`.

`TOUCH_PAGES=0` turns the pages off (Today only, touches ignored, touchd not started).

Tested so far: both scripts pass `dash -n` (an ash-family shell like BusyBox) and contain no bashisms.
`sh kindle/test_dashboard.sh` runs them under `dash` with stubbed `fbink`/`curl`/`lipc-*`/`gasgauge-info`
and a fake touchd that replays taps: zones, wrap-around, missing pages, the full refresh every 6th flip,
the 60 s refresh limit, back to Today, ignored taps on the calm screen, a landscape `ROTATE=90`, all four
pages fetched in one go, the revoked-token stop and `stop_dashboard.sh` ending touchd; and Explore with
a mock server answering `X-Explore-State`: entering from Today and Week, the state sent back with each
tap, ‹ › from the saved days, compare cycling, home, the timeout, offline, taps ignored during a request
with "loading...", and the evening prefetch. touchd needed no change (it already prints every tap).
`python kindle/touchd/test_touchd.py` feeds touchd recorded input events (protocols A and B,
single-touch, scaling, rotation, swipe, long press, two fingers, device discovery, the idle timer). Both
run in CI. Earlier versions were also run end to end against a local backend with real `curl`. **Not yet run on the Kindle itself**: the parts that only exist on the device
(stopping/starting `lab126_gui`, FBInk drawing) are checked on the
first install (see Troubleshooting).

## Install (Windows, Kindle as drive E:)

Prerequisites: Kindle jailbroken (WinterBreak), FBInk at `/mnt/us/libkh/bin/fbink`, Wi-Fi set up,
and a backend version that has `/api/kindle/dashboard.png` (deployed from `main`).

1. **Check the endpoint is deployed.** `401` means it exists (no token sent), `404` means not yet:

   ```powershell
   curl.exe -s -o NUL -w "%{http_code}`n" https://solar-backend-9mkn.onrender.com/api/kindle/dashboard.png
   ```

2. **Connect the Kindle by USB** (it appears as `E:`) and run, from the repo folder:

   ```powershell
   powershell -NoProfile -ExecutionPolicy Bypass -File kindle\new_token.ps1
   ```

   A Windows sign-in dialog asks for your app login (owner or editor; the password is not saved).
   The script creates a device token, writes `E:\solar\config` (LF line endings) without printing
   the token, and checks it with one real dashboard fetch. Use `-Drive F:` if the Kindle has another
   letter. (By hand: `POST /api/plants/{id}/kindle/devices` returns the token once; the config is
   `BACKEND_URL=...` and `DEVICE_TOKEN=...` lines.)

   Optional settings are listed in [`config.example`](config.example).

3. **Copy the two scriptlets** into the Kindle's `documents` folder, and the touch reader into `solar`:

   ```powershell
   Copy-Item kindle\solar_dashboard.sh, kindle\stop_dashboard.sh E:\documents\
   Copy-Item kindle\touchd\touchd E:\solar\touchd
   ```

   The scripts must keep LF line endings (the repo's `.gitattributes` makes sure of that on checkout).
   Without `solar\touchd` the dashboard still runs, Today only (the log says "touch pages off").

4. **Eject** the Kindle in Windows, unplug it, turn **Wi-Fi on**, and tap **Solar Dashboard** in the
   library. "Solar Dashboard starting..." appears, the UI goes away after a few seconds and the
   dashboard follows (up to ~2 minutes if Render was asleep).

## Stop it

No touch stops it (taps only flip pages or refresh), and the Kindle asks the server for nothing beyond
its normal refreshes and header taps.

* **From the laptop (the off switch):**

  ```powershell
  powershell -NoProfile -ExecutionPolicy Bypass -File kindle\remote_stop.ps1
  ```

  It signs in, revokes the Kindle's device token and tells you when the Kindle will notice: at its
  next scheduled refresh (or the next header tap) (within 30 min during the day; after 21:02 not before 06:02) the server
  answers `403`, and the Kindle leaves the dashboard by itself. The screensaver comes back and the
  normal Kindle screen returns after a loading screen of ~30-60 s.
* **Right now, at the Kindle:** hold the power button ~40 s to restart it. The dashboard is never
  started at boot, so a restart always returns to the normal Kindle.
* **Start again:** connect it by USB, run `new_token.ps1` (the old token stays revoked), eject and
  tap **Solar Dashboard**.
* There is no touch-to-exit setting (an old `TOUCH_TO_EXIT` line is ignored and logged). While touch
  pages run, touchd holds the touchscreen for itself, so even with `STOP_UI=0` taps never reach the
  library underneath. `stop_dashboard.sh` (run by the revoke, or the **Stop Dashboard** scriptlet when
  the UI is back) also ends touchd.

## Troubleshooting

The log is `solar\log.txt` on the USB drive (`/mnt/us/solar/log.txt`, rotated at 64 KB to
`log.txt.1`). USB storage only mounts while the Kindle UI runs, so stop the dashboard first.

| Symptom | Cause / fix |
|---|---|
| Nothing happens when tapping "Solar Dashboard" | Check `log.txt`. "missing or incomplete config": create `solar\config` (step 3). |
| "Solar: device token rejected" at the bottom | The token in the config is wrong (`401`): run `new_token.ps1`. A *revoked* token (`403`) does not show this: the Kindle leaves the dashboard instead. |
| "Not connected · showing the last data" | No Wi-Fi or the backend did not answer within 4 tries: this is the offline copy, "Data from HH:MM" shows its age. It is replaced by the live screen at the first update that works. |
| "No live data since HH:MM" | The backend has no fresh inverter reading in daylight (inverter off, SEMS polling stopped). Not a Kindle problem. |
| The UI does not stop / the clock bar draws over the dashboard | The UI job name differs on this firmware. Run `initctl list` (SSH/KUAL) and adapt `ui_stop` in `solar_dashboard.sh`, or set `STOP_UI=0`. |
| `sh: ...\r: not found` in the log | A script has Windows line endings. Re-copy from a fresh checkout. |
| Ghosting | Lower `FULL_REFRESH_EVERY` (e.g. 3: a full refresh every 3rd page flip). |
| Taps do nothing | At night / without live data there is one screen and taps are ignored. By day: check `log.txt` for "touch pages on" (else copy `solar\touchd`) and calibrate (see [Calibration](#calibration)). |
| Taps flip the wrong way / refresh instead of flipping | Calibrate: `TOUCH_DEBUG=1`, tap the corners, read the `tap X Y` lines (see [Calibration](#calibration)). |
| "touchd keeps stopping" in the log | touchd cannot open the touchscreen: the log line before it says why; set `TOUCH_DEVICE`. |
| Picture rotated / wrong size | `ROTATE` (degrees clockwise) and `WIDTH`/`HEIGHT` are passed to the server, e.g. a landscape mount: `WIDTH=1448`, `HEIGHT=1072`, `ROTATE=90`. |

## Power

The Kindle is meant to stay plugged into a USB power supply: it is awake all day and night
(screensaver disabled, `sleep` between updates), so on battery alone it would last only a few days.
Suspending between updates is not planned. The footer still shows the battery level, and a black
"charge" label below 15 % shows when the charger has come loose.
