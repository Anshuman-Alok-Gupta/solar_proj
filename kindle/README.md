# Kindle e-ink solar dashboard

Turns a jailbroken Kindle into a wall display for the plant. The day screen answers "is today a good
day?" at a glance: today's kWh against today's forecast (an **On track / Ahead / Behind** pill and a
progress bar), power now, today's power curve over yesterday's, the sky hour by hour, the last 7 days,
tomorrow's forecast, this month and savings, and the Kindle's battery (alerts stay in the web app's
Anomaly Centre). After sunset it switches to a calm night screen: generated today and total generated
so far as two big rows, tomorrow's forecast, the last 7 days, this month and the next update time.

| Day (12:20) | Morning (07:45) | Cloudy (13:10) | Night |
|---|---|---|---|
| ![day](../docs/screenshots/kindle-v2-day.png) | ![morning](../docs/screenshots/kindle-v2-morning.png) | ![cloudy](../docs/screenshots/kindle-v2-cloudy.png) | ![night](../docs/screenshots/kindle-v2-night.png) |

(Samples drawn from made-up values without a database: `cd backend; uv run python
scripts/render_kindle_mock.py ../docs/screenshots`. The pace, chart scale and sky icons are computed by
the renderer from those values. `scripts/render_kindle_sample.py` renders from a local copy of the real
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
* Every 6th update is a full flashing refresh to clear ghosting.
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
  disabled. It is meant as a dedicated wall display: **touches are ignored** (so placing or brushing
  the Kindle never closes it). It is stopped from the laptop instead, see [Stop it](#stop-it).

Tested so far: both scripts pass `dash -n` (an ash-family shell like BusyBox), contain no bashisms, and
were run end to end under `dash` with stubbed `fbink`/`lipc-*`/`gasgauge-info` and real `curl` against
a local backend: fetch, atomic write, full refresh on the first draw, double-tap protection, bad token,
missing config, stop, and leaving by itself once its token is revoked. **Not yet run on the Kindle itself**: the parts that only exist on the device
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

3. **Copy the two scriptlets** into the Kindle's `documents` folder:

   ```powershell
   Copy-Item kindle\solar_dashboard.sh, kindle\stop_dashboard.sh E:\documents\
   ```

   They must keep LF line endings (the repo's `.gitattributes` makes sure of that on checkout).

4. **Eject** the Kindle in Windows, unplug it, turn **Wi-Fi on**, and tap **Solar Dashboard** in the
   library. "Solar Dashboard starting..." appears, the UI goes away after a few seconds and the
   dashboard follows (up to ~2 minutes if Render was asleep).

## Stop it

Touches are ignored, and the Kindle asks the server for nothing beyond its normal refreshes.

* **From the laptop (the off switch):**

  ```powershell
  powershell -NoProfile -ExecutionPolicy Bypass -File kindle\remote_stop.ps1
  ```

  It signs in, revokes the Kindle's device token and tells you when the Kindle will notice: at its
  next scheduled refresh (within 30 min during the day; after 21:02 not before 06:02) the server
  answers `403`, and the Kindle leaves the dashboard by itself. The screensaver comes back and the
  normal Kindle screen returns after a loading screen of ~30-60 s.
* **Right now, at the Kindle:** hold the power button ~40 s to restart it. The dashboard is never
  started at boot, so a restart always returns to the normal Kindle.
* **Start again:** connect it by USB, run `new_token.ps1` (the old token stays revoked), eject and
  tap **Solar Dashboard**.
* Prefer touch-to-exit (e.g. on a desk)? Put `TOUCH_TO_EXIT=1` in the config: the first touch then
  runs `stop_dashboard.sh`. With `STOP_UI=0` the library stays underneath and the **Stop Dashboard**
  scriptlet can be tapped.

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
| Ghosting | Lower `FULL_REFRESH_EVERY` (e.g. 3). |
| Picture rotated / wrong size | `ROTATE` (degrees clockwise) and `WIDTH`/`HEIGHT` are passed to the server, e.g. a landscape mount: `WIDTH=1448`, `HEIGHT=1072`, `ROTATE=90`. |

## Power

The Kindle is meant to stay plugged into a USB power supply: it is awake all day and night
(screensaver disabled, `sleep` between updates), so on battery alone it would last only a few days.
Suspending between updates is not planned. The footer still shows the battery level, and a black
"charge" label below 15 % shows when the charger has come loose.
