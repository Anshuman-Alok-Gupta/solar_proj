# HANDOFF

Everything needed to continue development without the original agent.

## 1. Prerequisites

| Tool | Version used | Notes |
|---|---|---|
| Python | 3.12 (managed by `uv`) | `uv` 0.10+; venv at `backend/.venv` |
| Node.js | 22.x, npm 11 | |
| PostgreSQL | 18 (MSYS2 build) or 16 (Docker) | `psql`, `initdb`, `pg_ctl` on PATH |
| Docker (optional) | compose v2 | for `docker compose up` |

On this Windows machine all tool caches were moved to `D:\dev\...` via user env vars
(`UV_CACHE_DIR`, `UV_PYTHON_INSTALL_DIR`, `PIP_CACHE_DIR`, npm `cache`). Keep installs on D:.

## 2. Setup from scratch

```powershell
git clone <repo> solar_proj; cd solar_proj
copy .env.example .env            # then edit values (see section 3)

# Database (option A: local cluster)
initdb -D .local/pg -U postgres --auth=trust -E UTF8 --locale=C
pg_ctl -D .local/pg -l .local/pg.log start
psql -U postgres -h localhost -c "CREATE DATABASE solar"
# Database (option B): docker compose up db

# Backend
cd backend
uv sync                           # installs runtime + dev deps from uv.lock
uv run alembic upgrade head       # creates the 17 tables
uv run uvicorn app.main:app --reload --port 8000
#   -> http://localhost:8000/docs (OpenAPI), admin user auto-created from ADMIN_EMAIL/ADMIN_PASSWORD

# Frontend (second terminal)
cd frontend
npm install
npm run dev                       # http://localhost:3000
```

First login: `ADMIN_EMAIL` / `ADMIN_PASSWORD`. Then Settings → create/update the plant
(capacity, lat/lon, timezone, tilt, azimuth, tariff). Data Management → "Test connection",
"Full history" (SEMS), "Sync weather". Model Lab → "Train all models". Forecasting →
"Issue forecast". Anomaly Centre → "Run detection".

## 3. Environment variables (`.env`)

| Variable | Required | Purpose |
|---|---|---|
| `DATABASE_URL` | yes | `postgresql+psycopg://user:pass@host:5432/solar` |
| `SECRET_KEY` | yes | JWT signing secret (rotate for production) |
| `ADMIN_EMAIL`, `ADMIN_PASSWORD` | yes | bootstrap admin user |
| `CORS_ORIGINS` | yes | frontend origin(s), comma separated |
| `SEMS_ACCOUNT`, `SEMS_PASSWORD` | for live data | normal SEMS/SEMS+ app credentials (server-side only) |
| `SEMS_STATION_ID` | optional | only for multi-station accounts |
| `SEMS_SYNC_ENABLED`, `SEMS_SYNC_INTERVAL_SECONDS` | optional | scheduled polling; the interval is the step inside the sync window (default 900 s, floor 300 s) |
| `WEATHER_SYNC_ENABLED`, `WEATHER_SYNC_INTERVAL_SECONDS` | optional | scheduled Open-Meteo sync, step inside the weather day window (default 3600 s = hourly) |
| `WEATHER_DAY_START`, `WEATHER_DAY_END` | optional | daytime weather window (default 06:00–19:00); only times that are also SEMS times run, straight after SEMS in the same job; plus `SYNC_EVENING_TIME` |
| `SYNC_TIMEZONE`, `SYNC_DAY_START`, `SYNC_DAY_END`, `SYNC_EVENING_TIME` | optional | when the SEMS + weather syncs run (default Asia/Kolkata, 06:00–19:30 plus 20:45; empty evening time = none); see §8 "Neon usage" |
| `LLM_PROVIDER` | for AI | `openai_compatible` (default) \| `anthropic` \| `none` |
| `LLM_BASE_URL`, `LLM_API_KEY`, `LLM_MODEL` | for AI | any OpenAI-compatible endpoint. Examples: Groq `https://api.groq.com/openai/v1` + `llama-3.3-70b-versatile`; OpenRouter `https://openrouter.ai/api/v1` + a `:free` model; Gemini `https://generativelanguage.googleapis.com/v1beta/openai` + `gemini-2.0-flash`; Ollama `http://localhost:11434/v1` + `llama3.1` (no key) |
| `LLM_FALLBACK_MODELS` | optional | comma-separated models tried when the primary returns 5xx/429/times out (e.g. `gemini-3-flash-preview,gemini-flash-lite-latest`); `LLM_TIMEOUT_SECONDS` (45) / `LLM_MAX_RETRIES` (1) |
| `MALLOC_ARENA_MAX` | optional | set to `2` on small hosts (Render free) to limit memory fragmentation |
| `ML_NIGHTLY_ENABLED`, `ML_NIGHTLY_HOUR`, `ML_NIGHTLY_TIMEZONE` | optional | nightly retrain + forecasts + anomaly detection (default on, 21:00 Asia/Kolkata) |
| `LLM_TOOL_MODE` | optional | `auto` (native function calling, fallback to context injection), `native`, `context` |
| `ANTHROPIC_API_KEY`, `ANTHROPIC_MODEL` | only if `LLM_PROVIDER=anthropic` | |
| `MODEL_DIR`, `UPLOAD_DIR` | optional | default `./data/models`, `./data/uploads` |
| `NEXT_PUBLIC_API_BASE_URL` | frontend | backend URL (build-time for Docker) |

Tariff: the plant is on MSEB net metering with a monthly slab tariff (`tariff_slabs`), an assumed household
consumption (`monthly_consumption_kwh`) and the year-end surplus settlement rate (`tariff_export_per_kwh`).
Still unknown: true panel tilt (18° assumed) and installation cost (for payback).

## 4. Data formats

* **SEMS "Inverter Operation Report" (xlsx)** – one day, indicators as rows, 5-minute slots as columns; detected and unpivoted automatically (`app/ingestion/wide_reports.py`). Maps to `power_w` (kW→W) and `temperature_c`; interval energy = power × 5 min; aggregated to a daily row (`derived_from=interval_aggregate`, lower precedence than SEMS API daily values).
* **SEMS "Inverter Statistical Report" (xlsx)** – date columns, `Energy Generation(kWh)` row → daily rows.
* **Generic CSV/XLSX** – any table with a date/timestamp column plus generation / power / cumulative energy columns; roles are suggested and confirmed in the UI. Supported roles: `backend/app/ingestion/inspect.py::ROLES`.
* Interval readings are unique per (plant, inverter, ts). An uploaded SEMS report has no inverter while the automatic SEMS power curve does, so both copies of a slot are stored; readers (`analytics.intraday`, the intraday swing detector) apply `energy_store.one_reading_per_slot` and keep the SEMS reading (same precedence as daily rows). Nothing is deleted.
* Timestamps without a zone are interpreted in the plant timezone (override per import with `mapping.timezone`); stored in UTC; daily rows use local civil dates.

## 5. Database

* Migrations: `cd backend && uv run alembic revision --autogenerate -m "msg" && uv run alembic upgrade head`.
* Tests use a separate `solar_test` database created automatically (`tests/conftest.py`); set `TEST_DATABASE_URL` to override.
* Reset synthetic/demo rows for a plant: `POST /api/plants/{id}/clear-synthetic`.

## 6. Machine learning

```powershell
# via API (recommended – records versions + metrics)
curl -X POST http://localhost:8000/api/plants/1/ml/train -H "Authorization: Bearer <token>" -H "Content-Type: application/json" -d "{}"
curl -X POST "http://localhost:8000/api/plants/1/forecasts/issue?days=3" -H "Authorization: Bearer <token>"
curl -X POST http://localhost:8000/api/plants/1/anomalies/detect -H "Authorization: Bearer <token>"
```

Artifacts: `data/models/plant_<id>/<timestamp>_<algorithm>.joblib` (gitignored) plus a copy in Postgres `model_artifacts`. Code: `backend/app/ml/`.

Nightly upkeep: `app/ml/nightly.py` runs at `ML_NIGHTLY_HOUR` (scheduler cron job `ml_nightly`); trigger manually with
`POST /api/plants/{id}/ml/nightly-run` (`?force_train=true` retrains even without new data); status at `GET .../ml/nightly-status`.

Reports: `GET /api/plants/{id}/reports/{rid}/pdf` (fpdf2, `app/services/report_pdf.py`) and `/csv`; UI at `/reports`.
Add an algorithm: extend `make_model()` and `ALGORITHMS` in `train.py`; SHAP works for any sklearn-compatible tree model.

## 7. Tests

```powershell
cd backend;  uv run ruff check . ; uv run pytest -q
cd frontend; npx tsc --noEmit ; npm run lint ; npm test ; npm run build
```

Latest local run (2026-11-12): see the bottom of this file.

## 8. Deployment

### Live (free tiers) – deployed 2026-11-12

| Piece | Host | Where |
|---|---|---|
| Frontend (Next.js) | Vercel Hobby, project `solar-proj` | https://solar-proj-nine.vercel.app – `frontend/vercel.json` pins the Next.js preset |
| Backend (FastAPI, Docker) | Render free, Blueprint `render.yaml`, service `solar-backend-9mkn` (Singapore) | https://solar-backend-9mkn.onrender.com (`/api/health`, `/docs`) |
| Database | Neon free, project `solar-proj` (aws-ap-southeast-1, Postgres 18) | connection string only in Render env `DATABASE_URL` |
| Repo | GitHub private `Anshuman-Alok-Gupta/solar_proj` | Render auto-deploys on push to `main` (changes under `backend/` only) |

* **Secrets** live only in the Render service env (DATABASE_URL, ADMIN_*, SEMS_*, LLM_API_KEY, CORS_ORIGINS)
  and Vercel env (`NEXT_PUBLIC_API_BASE_URL`, build-time). Non-secret settings are in `render.yaml`.
* **Frontend redeploy:** `cd frontend && npx vercel@latest deploy --prod` (unless the Vercel GitHub app was
  given repo access, in which case pushes deploy automatically). Changing the backend URL requires a rebuild.
* **CORS:** backend `CORS_ORIGINS` must equal the Vercel origin exactly.
* **Ephemeral disk:** Render free has no persistent disk. Model artifacts are stored in Postgres
  (`model_artifacts`, migration 0002) and re-cached on first use; uploads under `/tmp` are temporary.
* **Sleep:** Render free sleeps after ~15 min idle (cold start ~1 min). A free cron-job.org job hitting
  `/api/health` every 10 min keeps it awake (one service fits in the free monthly instance hours);
  the in-process weather/SEMS scheduler only runs while awake.
* **Gemini free tier** occasionally returns 503 "high demand"; `LLM_FALLBACK_MODELS` lists models tried in
  order (sticky per answer so tool-call thought signatures stay valid).
* Data was migrated with `pg_dump -Fc --no-owner --no-privileges` → `pg_restore` into Neon.
* **Keep-awake** is live: cron-job.org → `GET /api/health` every 10 min (verified in Render logs).
  `/api/health` never touches the database; `/api/health/db` runs `SELECT 1` (for people only).
* **SEMS polling** runs on Render (`SEMS_SYNC_ENABLED=true`): every 15 min 06:00–19:30 IST plus 20:45,
  weather hourly 06:00–19:00 straight after the :00 SEMS sync, plus 20:45 (see "Neon usage" below). After a restart a sync runs ~90 s later only if
  a scheduled run was missed (the last successful one is older than the most recent scheduled time).
* **Memory:** full training + SHAP peaks at ~360 MB of the 512 MB; `MALLOC_ARENA_MAX=2` limits glibc fragmentation.

### Sharing and accounts

* Owners create invite links in Settings → Sharing (`POST /api/plants/{id}/invitations`). The raw token is
  returned once; only its SHA-256 is stored. Links expire after 7 days and are one-time.
* The invitee opens `/invite/<token>` and sets a password (or enters the existing account's password).
* Roles: **viewer** = read-only (enforced in `get_plant_for_user` for every non-GET request except `/ai/`),
  **editor** = everything except sharing and deleting the plant (`PlantOwnerDep`). Superusers act as owners.
* `POST /api/auth/change-password` backs the "Your account" card in Settings.

### Electricity bills

`/bills` (API `/api/plants/{id}/bills`): `POST /parse` reads an MSEDCL e-bill PDF in memory with `pypdf` and returns the numbers for review (nothing saved); `POST` saves (replaces the bill for the same month), `PUT /{id}`, `DELETE /{id}`, `GET` lists bills with per-bill analysis and a summary. The reader locates fields from the English labels and table positions (the Marathi labels use a legacy font that does not extract). Privacy: allow-listed numbers only; the `utility_bills` table has no columns for personal details; the PDF is never written to disk or stored; the browser renames the upload to `bill.pdf`; the AI analyst has no bill tool. Real sample bills belong in `data/samples/private/bills/` (git-ignored); `tests/test_bills.py` uses a synthetic bill with fake details and additionally checks any real bills present on the machine.

### Kindle e-ink dashboard

A jailbroken Kindle (Paperwhite 3, FW 5.9.7, WinterBreak + FBInk) shows the plant as a wall display.
Full install, stop and troubleshooting steps: [`kindle/README.md`](kindle/README.md).

* **API.** `GET /api/kindle/dashboard.png` with header `X-Device-Token` (never a query param); optional
  `w`, `h` (200–2400, default 1072×1448), `rotate` (0/90/180/270, clockwise), `plant_id` (must match the
  token's plant), `page` = `today` (default) | `week` | `savings` | `health`, `layout=offline` (calm copy,
  always Today), headers `X-Battery` (footer) and `X-Next-Refresh` (HH:MM). Returns an 8-bit grayscale PNG
  snapped to the 16 e-ink grey levels, `Cache-Control: no-store`, `X-Cache: hit|miss`, `X-Page` and
  `X-Screen: pages|calm` (calm = night / no live data / offline copy / no data: one screen, every `page`
  returns it and the Kindle ignores taps). Missing/unknown token → 401, revoked → 403. Updates
  `kindle_devices.last_seen_at`.
* **Tokens.** Owner/editor only (`PlantEditorDep`): `POST /api/plants/{id}/kindle/devices` `{"name": ...}`
  returns the raw `kd_...` token once (SHA-256 stored, migration `0006`), `GET` lists, `DELETE /{device_id}`
  revokes. A token opens nothing else: it is not a JWT, so every other route returns 401.
* **Renderer** `app/services/kindle_render.py`: `collect()` reads `analytics.summary` / `intraday` / `savings`
  (this month), `intraday` for yesterday (dashed curve, "expected by now"), `daily_series` (LAST 7 DAYS), the
  hourly cloud cover for today (sky strip; observed, else the latest forecast per hour), `bills.bills_overview` ("Saved so far" = `summary.to_date`: bills measured + estimate for unbilled
  days; `bill_status()` reminds when the bill due a month after the latest bill date is missing) and the latest
  stored forecast (anomalies are not shown on the Kindle); `draw()` lays out the day screen,
  the night screen (after sunset or before sunrise, NOAA sunrise/sunset from the plant's lat/lon: generated
  today/yesterday and `summary.lifetime_kwh` "since" the first data day as two rows) or
  "No data yet". Readings older than 45 min switch to the calm screen with "No live data since HH:MM" (no alarm styling),
  except when they stopped around sunset and it is
  still dark (`inverter_asleep`: the inverter is offline at night and SEMS keeps its last timestamp) and not shown as "now"; synthetic rows are
  excluded by the analytics services and forecasts whose model was trained on synthetic data are hidden.
  Fonts: DejaVu Sans (bundled under `app/assets/fonts`, licence file alongside).
* **Touch pages** `app/services/kindle_pages.py` (collected only for the page asked for; all share the header
  and a footer with battery, 4 page dots, "Next HH:MM" and faint ‹ › edge arrows):
  * **Week:** last 30 full days (`analytics.daily_frame`, real rows only), best / lowest, trend = % change of
    the last 7 vs the first 7 days' mean; THIS WEEK (Mon → now, today so far) vs SAME TIME LAST WEEK (the same
    weekdays + last week's same weekday × the share of its `intraday` energy made by the time of the latest
    reading); BY MONTH from `analytics.monthly_series` (current month grey "so far"; a month that starts
    part-way at `installation_date`, else the first data day, is marked * with a footnote).
  * **Savings:** only `bills.bills_overview` numbers (no new money maths): `summary.to_date` measured + the
    labelled estimate for unbilled days, the latest bill's analysis (without solar / paid / saved; units used
    in the bill period = `consumption_kwh` as a bar split into from the grid (import) and straight from
    the panels (`self_consumed_kwh` = generation − export); solar made, sold, banked units), NEXT BILL from `bill_status()` with the expected reading date
    (`next_bill()`), this month's kWh. Without bills: this month's tariff estimate, labelled "(ESTIMATE)".
  * **Health:** performance check = kWh per kWh/m² of `weather_daily.gti_sum_wh_m2` over the last 30 days on
    clear-ish days (irradiance ≥ 80 % of the best within ±3 days and ≥ 60 % of the window's best; cloudy days
    are left out). Baseline = the clear days among the first 14 days of the window, or the 14 days after the
    latest panel cleaning when it falls inside the window (a cleaning resets the baseline); recent = the last
    7 clear days after the baseline; > 15 % lower index → "Check: output falling faster than the season" with
    a 3-line explanation and the actual vs "season only" chart (baseline kWh × clear-sky irradiance envelope).
    Fewer than 3 clear days on either side → no verdict, said in words. Status rows: inverter (live / asleep /
    no data), SEMS and weather sync (latest `sync_logs` row), forecast model (active `model_versions` row:
    retrained time, test MAE; trained on demo data → "Demo data"), open anomalies, panels cleaned.
* **Panel-cleaning log.** Table `panel_cleanings` (migration `0007`, one row per plant and day):
  `GET /api/plants/{id}/panel-cleanings` (any member), `POST` `{"cleaned_on"?: date, "note"?: str}` (owner /
  editor; default today, no future dates; the same day again updates the note), `DELETE /{cleaning_id}`.
  Web app: Settings → "Panel cleaning" card.
* **Explore** `app/services/kindle_explore.py`, `GET /api/kindle/explore.png` (same `X-Device-Token`,
  read-only; `w`/`h`/`rotate` as above): `view=day|month`, `date=YYYY-MM-DD` / `month=YYYY-MM`,
  `compare=none|yesterday|cleaning|best|lastweek`, `zoom=day|morning|afternoon` (06–19 / 06–12 / 12–19),
  `cursor=HH:MM`, `tap=X,Y` (image pixels before rotation), `from=today|week`. The server owns the layout:
  `resolve_tap()` (Explore screen) and `resolve_page_tap()` (Today's TODAY SO FAR block
  `kindle_render.TODAY_BLOCK_*`, Week's bars / BY MONTH rows `kindle_pages.WEEK_CHART_*` / `MONTH_ROW_*`)
  turn a tap into the next state; dates are clamped to [first real daily row, today]. Response: PNG +
  `X-Explore-State: view=day&date=..&compare=..&zoom=..&cursor=..` (or `view=month&month=..`; the cursor
  snapped to the nearest reading), or `204` with `X-Explore-State: home | none`. Day data: `intraday` of the
  day and the compare day, one `daily_frame` + `weather_daily_frame` read over ~45 days (compare candidates,
  effects, shadow), the hourly cloud cover (`kindle_render._sky`), the latest forecast issued before the day
  (hidden for synthetic-trained models), cleanings, `plant_events`, the latest bill's due date, and one
  readings query over the shadow window. Shadow band: per clear-ish day (Health's `clear_days`) and hour,
  W / clear-sky plane-of-array estimate (NOAA sun position, Meinel beam + 10 % diffuse, plant tilt /
  azimuth); flagged when < 60 % of the 11–14 h level on ≥ 70 % of ≥ 5 days. Month: complete days of the
  month, grey from the month's lowest to best day in 4 legend steps, notes (lowest day + daytime cloud +
  rain; first vs last week, with a cause only when `kindle_pages.performance_check` says degraded/normal).
  Own cache: 10 min, keyed by plant + size + rotation + plant date + state, 64 entries.
  Render from a local DB copy: `cd backend; $env:PYTHONPATH="."; uv run python scripts/render_kindle_explore.py OUT.png --at 2026-12-10T12:00 --date 2026-12-07 --compare cleaning --cursor 11:30`
  (set `DATABASE_URL` to another local database to render from it). To copy Neon locally: `pg_dump -Fc
  --no-owner --no-privileges` (connection string from `neonctl connection-string --project-id ...
  --org-id ...`), then create the schema with `alembic upgrade head` on a new local database and
  `pg_restore --data-only --disable-triggers` with `alembic_version` left out of the `-l` list: a plain
  restore fails on Neon's `pg_attver` table option. Delete the dump afterwards (it holds account data).
* **Plant events (system changes).** Table `plant_events` (migration `0008`; date + text ≤ 120 chars, several
  per day allowed): `GET /api/plants/{id}/plant-events` (any member), `POST` `{"text", "happened_on"?}`
  (owner / editor; default today, no future dates), `DELETE /{event_id}`. Web app: Settings → "System
  changes" card. Shown in Explore's header line and "Events this week" with the measured effect.
* **Cache.** In-process, 5 min, keyed by plant + size + rotation + battery + next-refresh + layout + page,
  max 32 entries (~40 KB each). Auth runs before the cache, so revoking is immediate.
* **Sample render without a database** (made-up values; these are the committed `kindle-v2-*.png` and
  `kindle-page-*.png`):
  `cd backend; uv run python scripts/render_kindle_mock.py ..\docs\screenshots`.
* **Sample render** from a local copy of the data (read-only, refuses non-local DBs):
  `cd backend; uv run python scripts/render_kindle_sample.py $env:TEMP\kindle.png --at 2026-11-12T12:45 --name "Home rooftop" --battery 87`
  (`--at` pins the clock so a past day of a local copy looks live; `--name` keeps personal names out of
  committed images).
* **Kindle side** (`kindle/`): `solar_dashboard.sh` (scriptlet; starts a `setsid`/`nohup` loop and exits),
  `stop_dashboard.sh`, `config.example`. Files must stay LF (`.gitattributes`). Loop: config from
  `/mnt/us/solar/config`, screensaver off, UI stopped (`STOP_UI=1`), refresh at :02 and :32 06:02–19:32 IST +
  21:02 (two minutes after the backend's syncs, so it shares their database wake-up), `curl -m 120` with 4 tries, atomic `mv`, FBInk full refresh every 6th update, after each good update an offline copy
  (`?layout=offline`, saved as `offline.png`) that is shown instead of an error when an update fails, log rotated at 64 KB,
  pid file against double starts. **Touch pages** (`TOUCH_PAGES=1`): each scheduled refresh downloads Today
  (4 tries) and, when `X-Screen: pages`, Week / Savings / Health once each into `/mnt/us/solar/pages/`
  (atomic) in the same wake-up; Today is shown with a full flash. `kindle/touchd/touchd.c` (static ARMv7,
  built with `zig cc -target arm-linux-musleabihf`, `kindle/touchd/build.sh`; source and binary committed)
  finds the touchscreen in `/proc/bus/input/devices`, grabs it (EVIOCGRAB, so a running UI never sees the
  taps), blocks in `read()` and prints `tap X Y` (screen px; swipes > 40 px, presses > 800 ms and
  multi-touch ignored) and `idle` 120 s after the last tap. The touch loop maps taps to zones: left / right
  22 % → previous / next page (wraps, fast refresh, full every 6th flip), header (top 13 %) → refresh now
  (≤ 1 per 60 s), `idle` → back to Today; calm screen → all taps ignored. **Explore** (`EXPLORE=1`): taps in
  Today's top block (13–38 %) or Week's bar / month bands (19–48 %, 79–93 %) go to `explore.png` with
  `from=`; screen state `explore` keeps the last `X-Explore-State` in `state/explore`, and every tap there is
  sent back as `<state>&tap=X,Y` in a background job under an `explore` lock (taps meanwhile ignored,
  "loading..." after 1 s, "offline" + the last picture on failure, 403 → stop). The 21:02 update also runs
  `prefetch_explore` (7 requests: today, then "tap the left edge" of each) into `solar/explore/` + a `days`
  list; ‹ › from a default day view to a saved day is drawn locally. Shared state in
  `/mnt/us/solar/state/` with `mkdir` locks. There is no touch-to-exit (the old `TOUCH_TO_EXIT` is ignored
  and logged); the off switch is revoking the token from the laptop (`kindle/remote_stop.ps1`): the next
  scheduled fetch (or a header refresh) gets 403 and the loop runs `stop_dashboard.sh`, which also kills
  touchd. Tests: `kindle/touchd/test_touchd.py` (recorded input events) and `kindle/test_dashboard.sh`
  (dash dry run with stubs and a fake touchd), both in CI. `kindle/new_token.ps1` creates a token and writes `E:\solar\config`. The Kindle runs on a USB power supply, so it is not suspended between updates.

### Neon usage (free plan: 100 CU-hours per project per month)

Neon bills compute while the database is awake and suspends it after **5 minutes without activity**
(fixed on the free plan). The compute is 0.25 CU, so 100 CU-hours = 400 awake hours a month (~13 h/day).

**What happened in November 2026.** From 12 Nov (project created) to 30 Nov the database was awake ~398 of
~423 hours (94 %) and used **99.6 CU-hours** (`compute_time_seconds` 358 447 at 0.25 CU), i.e. it almost
never slept. Causes:

* `GET /api/health` ran `SELECT 1`, and it was called by Render's health check, the Docker HEALTHCHECK
  (every 30 s) and cron-job.org (every 10 min, to keep the Render instance awake). Every call woke Neon.
* SEMS sync every 900 s and weather sync every hour, around the clock.
* SQLAlchemy's default pool kept idle connections open between requests and jobs. Neon's
  cost-optimisation guide lists long-lived connections as something that can keep a compute from
  scaling to zero (another Neon guide says idle connections are simply dropped on suspend, so this is
  handled defensively).
* The Kindle fetched at :00/:15/:30/:45, at the same moment as (or just before) the sync of that slot.

**What wakes it now** (all times Asia/Kolkata, `app/scheduler.py`, hours in `core/config.py`):

| What | When | Notes |
|---|---|---|
| SEMS sync (incremental + curve backfill) | every 15 min 06:00–19:30, and 20:45 | `SEMS_SYNC_INTERVAL_SECONDS`, `SYNC_DAY_START`/`SYNC_DAY_END`, `SYNC_EVENING_TIME` |
| Weather sync | hourly 06:00–19:00, and 20:45 | straight after the :00 SEMS sync in the same job (`WEATHER_DAY_START`/`WEATHER_DAY_END`, `WEATHER_SYNC_INTERVAL_SECONDS`); never on its own |
| Nightly ML | 21:00 | retrain, forecasts, anomalies |
| Kindle | :02 and :32 06:02–19:32, and 21:02 | inside the wake-up of the :00/:30 sync or of nightly ML; by day 4 page requests in a row (Today, Week, Savings, Health), at night only Today |
| Kindle header tap ("refresh now") | when someone taps it | ≤ 1 per 60 s; wakes the database if it was asleep |
| Kindle Explore taps | when someone taps it | one request per tap (one at a time); each can wake the database; renders cached 10 min |
| Kindle Explore prefetch | 21:02, with the evening update | 7 day views right after Today, inside the nightly-ML wake-up (~10 s more) |
| People using the website / API | whenever | each visit keeps it awake ≥ 5 min |
| Backend start (deploy) | on deploy | `alembic upgrade` + admin bootstrap; a missed sync runs ~90 s later |
| `/api/health/db` | only when someone opens it | never point a monitor at it |

`/api/health` (Render health check, Docker HEALTHCHECK, cron-job.org) no longer touches the database.
The engine uses `NullPool` (`app/db/session.py`): no connection stays open between requests or jobs.
Jobs due at the same time run one after the other in one job (SEMS first), and all database jobs share
a lock, so they share one wake-up.

**Expected usage after the change** (estimate; one wake-up ≈ run time + 5 idle minutes):

| Item | Per day |
|---|---|
| 28 day slots at :00/:30 (sync ~1 min, Kindle at :02, then 5 min idle) | 28 × 7 min = 196 min |
| Hourly weather: 9 more weather runs at :00 than the old 3-hourly plan, ~30 s each inside the SEMS wake-up | ~5 min |
| Kindle pages: Week / Savings / Health right after Today, ~20 s more activity per day slot | 28 × 0.3 min ≈ 9 min |
| 27 day slots at :15/:45 (sync only) | 27 × 6 min = 162 min |
| 20:45 SEMS + weather | ~7 min |
| 21:00 nightly ML (training on Render free is slow; Kindle at 21:02 inside it) | ~15 min |
| Website use (assumption) | ~30 min |
| **Total** | **~425 min ≈ 7.1 h** |

7.1 h × 31 days ≈ 220 h × 0.25 CU ≈ **55 CU-hours a month** (was ~53 before hourly weather and the touch
pages), about half the allowance. The forward weather forecast is still fetched at most every 2 h
(`WEATHER_FORECAST_MIN_INTERVAL_SECONDS=7200`, ~168 stored rows per issue), so hourly runs mostly refresh the
observed hours and do not grow storage much. The database
sleeps ~21:15–06:00 and ~9 of every 15 minutes during the day. If it is still tight, a 30-min SEMS step
(`SEMS_SYNC_INTERVAL_SECONDS=1800`) halves the day slots: ≈ 4.5 h/day ≈ 35 CU-hours.

**Checking usage.**

* Neon Console → project → **Dashboard** / **Usage**: compute (CU-hours) used in the current period
  (resets on the 1st, 00:00 UTC = 05:30 IST). Neon e-mails a warning at 80 %.
* Neon Console → project → **Monitoring** (branch `main`, its compute): the graphs have gaps while the
  compute is suspended. After this change expect nothing ~21:15–06:00 and short bursts during the day.
* CLI (read-only): `npx neonctl projects get <project-id> --org-id <org-id> -o json` →
  `compute_time_seconds / 3600` = CU-hours this period, `active_time_seconds / 3600` = awake hours,
  `consumption_period_start` / `consumption_period_end` = the period.

### Docker / self-hosted

* `docker compose up --build` starts `db`, `backend` (runs migrations, then uvicorn) and `frontend` (standalone Next build). Set secrets in `.env` first; change `NEXT_PUBLIC_API_BASE_URL` build arg to the public backend URL.
* Without Docker: run uvicorn behind a reverse proxy and, for the frontend, `npm run build` then `node .next/standalone/server.js` (copy `.next/static` and `public` next to it as the Dockerfile does; `npm start` also works locally but warns because `output: "standalone"` is set). Schedule nothing extra – the API process runs the SEMS/weather jobs.
* Never commit `.env`, `data/uploads`, `data/samples/private`, model artifacts.

## 9. Next development priorities

See `PROJECT_STATUS.md` → "Incomplete / next priorities".

## 10. Latest test summary (2026-11-13, local Windows machine; backend re-run 2026-11-28)

| Check | Result |
|---|---|
| `uv run ruff check .` (backend) | All checks passed |
| `uv run pytest -q` (backend, PostgreSQL 18, `solar_test` DB) | **126 passed** in ~130 s (2026-12-04, incl. Kindle v2 tests) |
| Kindle scripts (2026-11-28) | `dash -n` clean; end-to-end loop under `dash` with stubbed `fbink`/`lipc` against a local backend; not yet run on the device |
| `npx tsc --noEmit` (frontend) | clean |
| `npm run lint` (frontend) | 0 errors, 1 intentional warning (hard redirect on 401) |
| `npm test` (frontend, Vitest) | **22 passed** |
| `npm run build` (frontend, Next 16 / Turbopack) | success, 12 routes |
| Live stack smoke test | backend `/api/health` 200; all 9 frontend routes 200; CORS preflight 200; every page's API calls 200 with real data (61 days, 901.2 kWh) |
| Real integrations | SEMS web + legacy login OK, full + incremental sync OK; Open-Meteo observed (61 d) + forecast (7 d) sync OK; import of both SEMS export types OK |
| Not executed here | `docker compose up` (Docker not installed on this machine), live LLM provider call (no key configured yet) |
