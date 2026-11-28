# Kindle e-ink solar dashboard

Turns a jailbroken Kindle into a wall display for the plant: today's kWh in huge digits, power now,
today's 5-minute power curve, tomorrow's forecast with its range, this month's kWh and estimated
savings, up to two open alerts and the Kindle's battery. After sunset it switches to a calm night
screen: generated today and total generated so far as two big rows, then tomorrow's forecast,
this month and the next update time.

| Day | Night |
|---|---|
| ![day](../docs/screenshots/kindle-dashboard.png) | ![night](../docs/screenshots/kindle-dashboard-night.png) |

(Samples rendered from a local copy of the data with the clock pinned to 12 Nov 2026, see
`backend/scripts/render_kindle_sample.py`; the night sample shows the "STALE" warning because that
copy has no readings after 12:30. After sunset a normal sleeping inverter shows "Inverter asleep
· last reading HH:MM" instead.)

## How it works

* The backend draws the whole screen as one 8-bit grayscale PNG (`GET /api/kindle/dashboard.png`,
  Pillow, `backend/app/services/kindle_render.py`). It is cached per plant for 5 minutes.
* The Kindle only downloads that PNG with `curl` and shows it with FBInk. No rendering on the device.
* Authentication: a **device token** in the `X-Device-Token` header. It is read-only and opens
  nothing but the dashboard image of one plant. Only its SHA-256 is stored on the server; it can be
  revoked at any time.
* Schedule (IST, independent of the Kindle's own time zone): every 30 min from 06:00 to 19:30, once
  at 21:00, then nothing until 06:00. Each request retries 4 times with backoff (20/40/80/160 s) and
  a 120 s timeout, because Render's free tier needs about a minute to wake up.
* Every 6th update is a full flashing refresh to clear ghosting.
* While it runs, the Kindle UI is stopped (clean screen, less battery) and the screensaver is
  disabled. **Touch the screen to leave**: this runs `stop_dashboard.sh`, which brings the UI back.

Tested so far: both scripts pass `dash -n` (an ash-family shell like BusyBox), contain no bashisms, and
were run end to end under `dash` with stubbed `fbink`/`lipc-*`/`gasgauge-info` and real `curl` against
a local backend: fetch, atomic write, full refresh on the first draw, double-tap protection, bad token,
missing config and stop. **Not yet run on the Kindle itself**: the parts that only exist on the device
(stopping/starting `lab126_gui`, FBInk drawing, touch-to-exit via `/dev/input`) are checked on the
first install (see Troubleshooting).

## Install (Windows, Kindle as drive E:)

Prerequisites: Kindle jailbroken (WinterBreak), FBInk at `/mnt/us/libkh/bin/fbink`, Wi-Fi set up,
and a backend version that has `/api/kindle/dashboard.png` (deployed from `main`).

1. **Check the endpoint is deployed.** `401` means it exists (no token sent), `404` means not yet:

   ```powershell
   curl.exe -s -o NUL -w "%{http_code}`n" https://solar-backend-9mkn.onrender.com/api/kindle/dashboard.png
   ```

2. **Create a device token** (owner or editor of the plant). There is no UI for this yet; use the API:

   ```powershell
   $api  = "https://solar-backend-9mkn.onrender.com"
   $c    = Get-Credential -Message "Solar app login"          # your e-mail + password
   $body = @{ email = $c.UserName; password = $c.GetNetworkCredential().Password } | ConvertTo-Json
   $jwt  = (Invoke-RestMethod "$api/api/auth/login" -Method Post -ContentType application/json -Body $body).access_token
   $h    = @{ Authorization = "Bearer $jwt" }
   Invoke-RestMethod "$api/api/plants" -Headers $h | Select-Object id, name    # find your plant id
   $dev  = Invoke-RestMethod "$api/api/plants/1/kindle/devices" -Method Post -Headers $h `
             -ContentType application/json -Body '{"name": "Kindle PW3"}'
   $dev.token        # shown only once
   ```

3. **Connect the Kindle by USB** (it appears as `E:`) and write the config (LF line endings; a file
   saved with Notepad also works, the script strips `\r`):

   ```powershell
   New-Item -ItemType Directory -Force E:\solar | Out-Null
   [IO.File]::WriteAllText("E:\solar\config", "BACKEND_URL=$api`nDEVICE_TOKEN=$($dev.token)`n")
   ```

   Optional settings are listed in [`config.example`](config.example).

4. **Copy the two scriptlets** into the Kindle's `documents` folder:

   ```powershell
   Copy-Item kindle\solar_dashboard.sh, kindle\stop_dashboard.sh E:\documents\
   ```

   They must keep LF line endings (the repo's `.gitattributes` makes sure of that on checkout).

5. **Eject** the Kindle in Windows, unplug it, turn **Wi-Fi on**, and tap **Solar Dashboard** in the
   library. "Solar Dashboard starting..." appears, the UI goes away after a few seconds and the
   dashboard follows (up to ~2 minutes if Render was asleep).

## Stop it

* **Touch the screen**: the dashboard stops, the screensaver is enabled again and the normal UI
  comes back after ~30-60 s. (Any input device counts, so the power button may work too.)
* With `STOP_UI=0` the library stays underneath: tap the screen to see it and tap **Stop Dashboard**.
* Last resort: hold the power button ~40 s to restart the Kindle. The dashboard is never started
  at boot, so a restart always returns to the normal Kindle.

To retire a Kindle, revoke its token (it gets `403` from then on):

```powershell
Invoke-RestMethod "$api/api/plants/1/kindle/devices" -Headers $h            # list: id, name, last_seen_at
Invoke-RestMethod "$api/api/plants/1/kindle/devices/<id>" -Method Delete -Headers $h
```

## Troubleshooting

The log is `solar\log.txt` on the USB drive (`/mnt/us/solar/log.txt`, rotated at 64 KB to
`log.txt.1`). USB storage only mounts while the Kindle UI runs, so stop the dashboard first.

| Symptom | Cause / fix |
|---|---|
| Nothing happens when tapping "Solar Dashboard" | Check `log.txt`. "missing or incomplete config": create `solar\config` (step 3). |
| "Solar: device token rejected" at the bottom | The token is wrong or revoked: create a new one, update `DEVICE_TOKEN`. The script re-reads the config before every update. |
| "Solar: no update, next try HH:MM" | No Wi-Fi or the backend did not answer within 4 tries. The old image stays up; the header's "Updated HH:MM" shows its age. |
| "STALE: last reading ... ago" on the dashboard | The backend has no fresh inverter reading (SEMS polling stopped or Render asleep). Not a Kindle problem. |
| The UI does not stop / the clock bar draws over the dashboard | The UI job name differs on this firmware. Run `initctl list` (SSH/KUAL) and adapt `ui_stop` in `solar_dashboard.sh`, or set `STOP_UI=0`. |
| Touching the screen does not exit | The touch device could not be read. Hold power ~40 s to restart; then set `STOP_UI=0` and use the Stop Dashboard scriptlet. |
| `sh: ...\r: not found` in the log | A script has Windows line endings. Re-copy from a fresh checkout. |
| Ghosting | Lower `FULL_REFRESH_EVERY` (e.g. 3). |
| Picture rotated / wrong size | `ROTATE` (degrees clockwise) and `WIDTH`/`HEIGHT` are passed to the server, e.g. a landscape mount: `WIDTH=1448`, `HEIGHT=1072`, `ROTATE=90`. |

## Power

The Kindle is meant to stay plugged into a USB power supply: it is awake all day and night
(screensaver disabled, `sleep` between updates), so on battery alone it would last only a few days.
Suspending between updates is not planned. The footer still shows the battery level, and a black
"charge" label below 15 % shows when the charger has come loose.
