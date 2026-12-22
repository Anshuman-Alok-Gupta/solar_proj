# PROJECT_STATUS

Last updated: 2026-12-22 (see git log for later changes)

## Completed

- [x] Greenfield monorepo: `backend/` (FastAPI, Python 3.12 via uv), `frontend/` (Next.js 16, TS, Tailwind 4, shadcn/ui, Recharts), local PostgreSQL 18 cluster, Alembic migration `0001`.
- [x] Verified the real installation: GoodWe GW6000-SDT-20, SEMS+ account, one station, daily history since 2026-09-12 (details in `docs/experiments.md`; identifiers only in `.env` / DB).
- [x] SEMS integration (`backend/app/integrations/sems`): web + legacy login, station/device discovery, daily statistics (full + incremental), live telemetry snapshot, rate-limit cool-down, sync logs, status endpoint, scheduled polling (opt-in).
- [x] Weather integration (Open-Meteo): ERA5 history, recent-day bridge, 7-day forecast with issue history, hourly + daily tables, scheduled sync hourly 06:00–19:00 straight after the :00 SEMS sync (same job, same database wake-up) + 20:45 IST.
- [x] CSV/XLSX/XLS ingestion with header detection, SEMS wide-report unpivot, column-role suggestions, unit normalisation, timezone handling, quality report, preview, idempotent commit, import history.
- [x] Unified storage with source precedence (API > import > synthetic) and provenance on every row.
- [x] Analytics API: summary, daily/weekly/monthly, distribution, weather correlation, period comparison, intraday, savings (range when unmetered), monthly savings.
- [x] ML: feature pipeline with leakage test, 3 baselines + RF/XGBoost/LightGBM/CatBoost, expanding-window CV + chronological test, model registry with artifacts, selection policy, SHAP (tree models) + rule explanations (baselines), forecasts with empirical intervals, backtest endpoint, live-forecast scoring.
- [x] Anomaly detection: residual, coverage, intraday swings, data-quality, Isolation Forest; evidence + recommended checks; status workflow.
- [x] Reports: daily/weekly/monthly preview, generate, list, CSV export.
- [x] AI Energy Analyst: provider-agnostic (OpenAI-compatible default, Anthropic optional), 12 backend tools, native tool-calling loop + context-injection fallback, conversation history with tool trace.
- [x] Frontend pages: Overview, Energy Analytics, Forecasting, Anomaly Centre, AI Energy Analyst, Model Lab, Data Management (SEMS/weather status, import wizard, logs), Settings, Login. Loading/empty/error states on every data block.
- [x] Tests: backend pytest suite (energy store precedence, ingestion, SEMS client with mocked HTTP, ML leakage/splits/end-to-end, API incl. access control, imports, reports, AI loop with fake providers).
- [x] Dockerfiles, docker-compose, GitHub Actions CI, `.env.example`, docs.

- [x] Live LLM: Google Gemini via its OpenAI-compatible endpoint (`gemini-3.5-flash` + fallbacks); native tool calling verified end to end on the deployed stack (thought signatures echoed back).
- [x] Deployed (2026-11-12): Vercel frontend, Render backend (Blueprint), Neon Postgres with the real data; model artifacts persisted in Postgres. See `HANDOFF.md` §8.
- [x] Keep-awake: cron-job.org pings `/api/health` every 10 min (first external ping verified in Render logs 2026-11-12 11:40 IST, 200 OK). `/api/health` does not touch the database (`/api/health/db` does).
- [x] Scheduled SEMS polling enabled on Render (`SEMS_SYNC_ENABLED=true`): every 15 min 06:00–19:30 IST + 20:45 (cron, `SYNC_*` settings), to build live readings and score live forecasts; after a restart only if a scheduled run was missed.
- [x] Reports page (`/reports`): live preview, save, PDF export (fpdf2, `GET /reports/{id}/pdf`) and CSV export.
- [x] Sharing: one-time invite links (viewer / editor roles, 7-day expiry, token stored as SHA-256), member management in Settings, `/invite/<token>` sign-up page; viewers are read-only server-side (AI analyst still allowed). Change-password in Settings. Migration `0003`.
- [x] Slab tariffs under net metering (MSEB/MSEDCL): `tariff_slabs` + `monthly_consumption_kwh` (migration `0004`, `app/services/tariff.py`). Generation cancels the top slabs of the household's monthly use; surplus is valued at the year-end settlement rate (₹2.82 for FY 2026–27). Savings card on Overview, slab editor in Settings.
- [x] SEMS placeholder meter values (export 0 / import 0 / consumption = production) are no longer stored as measurements.
- [x] Intraday history from SEMS power curves (no manual report downloads).
- [x] Nightly ML upkeep (21:00 IST, `app/ml/nightly.py`): retrain all 7 models when the data changed, keep the active algorithm unless another is >5 % better on validation, issue 3-day forecasts, run anomaly detection, prune model files older than the last 2 runs (metrics kept). Logged as `sync_logs` source `ml`; `POST /ml/nightly-run`, `GET /ml/nightly-status`.
- [x] Electricity bills (`/bills`, migration `0005`): upload an MSEDCL e-bill PDF, read locally with `pypdf` (no AI; `app/integrations/msedcl/bill_pdf.py`), review/correct, save; or enter by hand. Only an allow-list of numbers is extracted (units, solar bank, charges, tariff table, dates); name, address, consumer/meter/bill numbers and payment history are never read, the PDF is not stored, the browser uploads it as `bill.pdf` (real filenames contain the consumer number), and bills are not exposed to the AI analyst. Per bill (`app/services/bills.py`): consumption = import + generation − export, the bill without solar from the bill's own tariff (energy + FAC per slab with limits scaled by the bill period, wheeling, duty on those, same fixed charge), savings = that − the bill's current charges, solar-bank additions valued at the settlement rate. First bill (Oct 2026, 25 days): ₹4,992 without solar vs ₹445 charged.
- [x] Kindle e-ink dashboard (branch `kindle-dashboard`, migration `0006`): `GET /api/kindle/dashboard.png` renders an 8-bit grayscale PNG (default 1072x1448, `w`/`h`/`rotate`) with Pillow + bundled DejaVu Sans (`app/services/kindle_render.py`) from the existing analytics/forecast/savings/anomaly data; day screen (today kWh, now kW, 5-min curve, tomorrow's forecast + range, month kWh, savings so far from the uploaded bills (tariff estimate without bills), battery; no alerts; calm screen shows a bill-uploaded tick or an upload reminder) and a night screen after sunset (generated today + total generated since the first data day, tomorrow's forecast); the inverter going offline after dark shows as "asleep", not stale; no live data in daylight (>45 min) or no connection (Kindle-side offline copy, `layout=offline`) show the calm screen instead of an error; synthetic data and forecasts from synthetic-trained models never shown. Auth by read-only per-plant device token in `X-Device-Token` (SHA-256 stored; owner/editor create/list/revoke under `/api/plants/{id}/kindle/devices`). PNG cached 5 min in memory. Kindle side in `kindle/` (BusyBox scriptlets: background loop, IST schedule at :02/:32 06:02–19:32 + 21:02, retries for Render cold starts, atomic writes, full refresh every 6th update; touches ignored, stopped from the laptop by revoking the token: `kindle/remote_stop.ps1`, restarted with `kindle/new_token.ps1`). Scripts verified under `dash` with stubs against a local backend; **not yet run on the Kindle**.
- [x] Frontend automated tests (Vitest + Testing Library: API client, formatters, components) in CI.
- [x] Measured training memory: train all 7 models + SHAP + forecast + detect peaks at ~360 MB RSS, inside Render free's 512 MB (`MALLOC_ARENA_MAX=2` set to limit fragmentation).

- [x] Kindle day screen v2 (branch `kindle-v2`, 2026-12-04): today's kWh against today's forecast with an On track / Ahead / Behind pill (±10 % of "expected by now" = forecast × yesterday's share of energy by this time, or a clear-sky sine day when yesterday's curve is unusable; no pill before 08:30 or under 0.5 kWh expected) and a progress bar with an expected-by-now tick; chart y-axis scaled to max(today's, yesterday's peak) × 1.25 in 0.5 kW steps instead of the 5 kW capacity, yesterday as a dashed line with a legend; hourly sky strip from `weather_hourly` cloud cover (observed, else latest forecast); LAST 7 DAYS bar strip (also on the night screen); tomorrow + month/savings on one line. Same request and 5-min cache, no new jobs (one extra intraday read, one hourly-weather query, one daily-series read). Samples in `docs/screenshots/kindle-v2-*.png` from `backend/scripts/render_kindle_mock.py` (made-up values, no DB).
- [x] Kindle touch pages + hourly weather (branch `kindle-touch`, 2026-12-04): `page=today|week|savings|health` on the dashboard PNG (cache key includes the page; `X-Screen: pages|calm`), shared footer with page dots and edge arrows. **Week:** last 30 days, best/lowest/trend, this week vs the same time last week (intraday share of last week's same weekday), kWh by month with the install month marked. **Savings:** bills overview numbers only (measured + labelled estimate, last bill card with bought/sold bar, next-bill reminder). **Health:** performance index (kWh per kWh/m² tilted irradiance, clear-ish days only, baseline reset by the latest panel cleaning; > 15 % drop → "Check: output falling faster than the season" with the actual vs season-only chart) and status rows (inverter, SEMS, weather, model MAE, open alerts, panels cleaned). Panel-cleaning log: migration `0007`, `GET/POST/DELETE /api/plants/{id}/panel-cleanings` (viewers read-only), Settings card. Kindle: `kindle/touchd/touchd.c` (static ARMv7 via `zig cc`, binary committed) prints taps; `solar_dashboard.sh` fetches all four pages per scheduled refresh in the same wake-up, flips from the saved copies (left/right 22 %, wrap, full refresh every 6th flip), header tap = refresh now (≤ 1/60 s), back to Today after 2 min, taps ignored on the calm screen; `TOUCH_TO_EXIT` removed (no touch can exit). Weather hourly 06:00–19:00 chained to SEMS (`WEATHER_DAY_START/END`). Neon estimate ≈ 55 CU-hours/month. Samples `docs/screenshots/kindle-page-*.png`. **touchd and the new scripts not yet run on the Kindle.**
- [x] Kindle Explore (branch `kindle-explore`, 2026-12-10): `GET /api/kindle/explore.png` draws a day view (kWh, forecast-was ±%, peak, morning / afternoon, compare day dashed: yesterday / before cleaning / best day of the month / last week, morning / afternoon zoom, cursor readout, shadow band from the last 14 clear-ish days when consistent, events of the week with the measured effect of cleanings and system changes, bill due date) and a month calendar (grey by kWh, 5/6-row grid, notes; causes only when the Health check agrees). The server maps taps (state in `X-Explore-State`; `204 home|none`), caches 10 min per state. Kindle: tapping Today's top block or a Week bar / month row opens it; taps go to the server one at a time ("loading...", "offline"); back to Today after 2 min; the 21:02 update saves the last 7 day views for instant ‹ ›. New `plant_events` table (migration `0008`) + API + Settings "System changes" card. **Not yet run on the Kindle.**
- [x] Neon compute usage (branch `neon-usage`, 2026-11-30): November used 99.6 of 100 CU-hours (database awake ~94 % of the time). `/api/health` no longer queries the database, syncs run only in daylight + 20:45 IST, NullPool closes connections after every request/job, the Kindle refreshes right after the syncs. Estimate ≈ 6.8 h awake/day ≈ 53 CU-hours/month; details in `HANDOFF.md` §8 "Neon usage".

- [x] Audit (2026-12-10, `docs/audit/AUDIT-2026-12-10.md`, 112 findings: 1 Critical, 9 High, 45 Medium, 57 Low). Batch 1 (branch `audit-fixes-1`, PR #15) fixed C-01 (report period comparison), H-08 (today marked complete after sunset so the 21:00 forecast gets `gen_lag1`), H-02 (one failing power-curve request no longer stops SEMS ingestion) and M-01 (one provenance helper hides synthetic-model forecasts everywhere).
- [x] On the Kindle (Dec 2026): touch pages and Explore installed and in daily use; Shadow MPPT (7 Dec) and the 5 Dec panel cleaning are logged; household consumption in Settings set to 320 units/month from the bills; three MSEDCL bills uploaded (Oct, Nov, Dec 2026).
- [x] Neon after `neon-usage`: December used ~34.5 CU-hours by the 22nd (projected ~49 for the month, under half the allowance); database ~29 MB.

## Incomplete / next priorities

1. SEMS zero guard: on 2026-12-10 08:00 one SEMS response with all-zero daily totals overwrote 3–10 Dec in `daily_energy` with 0.0; the 08:15 sync restored them. Reject an all-zero history response (or a day dropping to 0 when 5-minute readings show output) and keep a change history.
2. Panel tilt is unknown (owner confirmed 2026-11-12); 18° stays as the assumption. It only affects the weather feature (tilted irradiance), and the models learn the scale from data.
3. ~~Import 5-minute operation reports by hand~~ no longer needed: the SEMS+ one-minute power curve (`/sems-plant/api/v1/hems/power/statisticsAndPreV2`) is fetched automatically, downsampled to 5-minute readings; scheduled runs refresh today and backfill 4 missing past days per run (mode `curves` backfills up to 62 days on demand).
4. After a few days of SEMS polling: verify live readings accumulate and live forecast scoring works on the deployed stack.
5. Optional: e-mail delivery of invite links (currently copy/paste; no SMTP configured).
6. Bills: add each new MSEDCL bill. Assumption to verify on the first bill with billed units: electricity duty applies to energy + FAC + wheeling but not the fixed charge (the per-bill "model check" compares this with the bill). Single bills differ from the inverter because of meter-reading dates (Oct: meter 456 vs inverter ~393), but over Oct–Dec the generation meter (1,210 units) and SEMS (1,222.6 kWh) agree within 1 %.
7. Audit batch 2: remaining High items (H-01, H-03 to H-06, H-09 weather pruning), then the Medium items in small batches.
8. Shadow MPPT (on since 7 Dec): compare clear days before and after; check whether the Explore shadow band ever appears on real days (November's morning dip was ~25 %, below the 40 % the rule needs).
9. Kindle: optional Settings card for device tokens (API only for now). The Kindle runs on mains power, so there is no battery-saving work.
10. Optional: connect the Vercel GitHub app so frontend changes deploy on merge (today: manual `npx vercel@latest deploy --prod`).

## Known issues / caveats

- ~100 days of history (since 2026-09-12): model metrics are still noisy. The nightly retrain picks the active model automatically; on 2026-12-21 the weather-scaled baseline (`baseline_irradiance`) was active with a test MAE of ~0.5 kWh.
- SEMS `telecounting` (device energy counters) answers `A0400` for this account since at least 2026-11-22, day and night (telemetry still works). Until then every scheduled sync was marked failed and its live reading rolled back (daily rows and power curves were still saved via the curve commits). The snapshot now falls back to the station totals (`productionTotal` / `productionToday`, equal to the inverter for a single-inverter plant) and records `snapshot_note` on the sync log.
- SEMS legacy endpoints (`GetMonitorDetailByPowerstationId`, power chart) return empty for this account; not used.
- "new" SEMS login mode fails with code 100004 for this account; the client falls back to web/legacy automatically.
- Open-Meteo archive lags ~6 days; recent days use archived forecasts (labelled by `source`).
- Docker Compose has never been run on the dev machine (Docker not installed) and is out of scope; the backend image is built on Render and CI runs tests on PostgreSQL.
- Neon free: 100 CU-hours a month and a 1 GB storage limit on this project (database ~29 MB; `weather_hourly` is the largest table, see audit H-09). See `HANDOFF.md` §8 "Neon usage". Render free: 512 MB RAM (training measured at ~360 MB peak with ~60 days; re-check as history grows; fallback is training locally with `DATABASE_URL` pointed at Neon).
- Rooftop shading: a geyser/water tank shades part of the bottom row of panels in the morning (step in the power curve around 09:00).
- The ESLint rule `@next/next/no-location-assign-relative-destination` warns on the 401 redirect in `frontend/src/lib/api.ts` (intentional hard redirect to clear state).

## How to run (local, no Docker)

```powershell
# PostgreSQL (cluster lives in .local/pg, created with initdb)
pg_ctl -D .local/pg -l .local/pg.log start

# Backend
cd backend
uv sync
uv run alembic upgrade head
uv run uvicorn app.main:app --reload --port 8000

# Frontend
cd frontend
npm install
npm run dev   # http://localhost:3000  (login: ADMIN_EMAIL / ADMIN_PASSWORD from .env)
```

## Test status (2026-12-10)

- Backend: `ruff check` clean, `pytest` **175 passed** (Kindle Explore: tap → state, compare modes and missing days, zoom, cursor and readout placement, shadow band, sky labels, morning/afternoon split, cleaning effect, 5/6-row months, endpoint auth/204/cache/scaling, plant-events API; Kindle touch pages: week maths, savings from bills, performance check, health rows, panel-cleaning API, page param + cache key, missing-data renders; hourly weather schedule chained to SEMS; Kindle v2 pace/scale/sky/week, scheduler window/startup rule, health endpoints, Kindle device tokens/PNG/renderer/cache, energy store, ingestion, SEMS client mocked, ML, API, AI loop, provider compat, sharing/roles, PDF, slab tariff, nightly ML, bill reader on a synthetic bill + any real bills in `data/samples/private/bills/`).
- Frontend: `tsc` clean, `eslint` 0 errors, `vitest` **26 passed**, `next build` success (12 routes).
- Kindle: `python kindle/touchd/test_touchd.py` (touchd on recorded input events) and `sh kindle/test_dashboard.sh` (dash dry run of the tap logic with a fake touchd); both in CI (`kindle` job).
- Live smoke test against the running stack: all pages and their API calls return 200 with the real 61-day dataset.
- Details and commands: `HANDOFF.md` §7 and §10.

```
cd backend && uv run pytest -q
cd frontend && npx tsc --noEmit && npm run lint && npm test && npm run build
```
