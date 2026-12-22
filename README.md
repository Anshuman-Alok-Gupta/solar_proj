# AI Solar Intelligence Platform

[![CI](https://github.com/Anshuman-Alok-Gupta/solar_proj/actions/workflows/ci.yml/badge.svg)](https://github.com/Anshuman-Alok-Gupta/solar_proj/actions/workflows/ci.yml)

Turns a household rooftop PV installation's raw data into analytics, next-day forecasts,
weather-adjusted anomaly alerts, bill-based savings, reports, a grounded AI energy analyst
and an e-ink wall display on a jailbroken Kindle.

Built for and running on a real system: a 5 kW rooftop array in Pune with a GoodWe
GW6000-SDT-20 inverter monitored through GoodWe SEMS+, net-metered by MSEDCL. The data
model is multi-plant.

> **Status (Dec 2026):** live since 2026-11-12 on free tiers (Vercel + Render + Neon), with
> 100+ days of real generation data since 2026-09-12, scheduled SEMS/weather syncs, nightly
> retraining, three real electricity bills, and the Kindle dashboard on the wall.
> Details: [`PROJECT_STATUS.md`](PROJECT_STATUS.md) · operator guide: [`HANDOFF.md`](HANDOFF.md).

**Live:** web app <https://solar-proj-nine.vercel.app> (sign-in required) ·
API <https://solar-backend-9mkn.onrender.com/docs> (OpenAPI; the free instance may take ~1 min to wake up).

## Features

| Area | What it does |
|---|---|
| **Data sources** | GoodWe SEMS+ API (daily totals, 1-minute power curves stored as 5-minute readings, live snapshot; polite polling), CSV/XLSX/XLS imports with column mapping and a quality report (SEMS exports auto-detected), Open-Meteo weather (ERA5 observed, historical forecast, 16-day forecast, tilted-plane irradiance) |
| **Provenance** | Every row is labelled `sems_api` / `csv_import` / `synthetic`; weather is `observed` vs `forecast`; partial days are flagged; synthetic data and forecasts from models trained on it are never shown as real |
| **Analytics** | Daily / weekly / monthly series, distribution, weather vs generation, period comparison, 5-minute power curves |
| **Forecasting** | Next-day (and +2/+3) kWh from forecast weather + recent production; empirical 10–90 % interval; live forecasts scored against actuals; backtest view |
| **Model Lab** | 3 baselines vs Random Forest / XGBoost / LightGBM / CatBoost, expanding-window CV + chronological hold-out, feature importance, SHAP, training history; nightly retrain at 21:00 IST keeps the best model |
| **Anomaly Centre** | Unexpected drops, zero days, missing data, intraday swings, underperformance streaks, data-quality flags, Isolation Forest; each with evidence and recommended checks (never a hardware verdict) |
| **Bills & savings** | Upload an MSEDCL e-bill PDF (read locally with `pypdf`, allow-listed numbers only, PDF never stored) or enter it by hand; per-bill consumption, the bill without solar from the bill's own slab tariff, savings and solar-bank value; slab-tariff estimate between bills |
| **Plant log** | Panel cleanings and system changes (e.g. "Shadow MPPT on") with their measured effect on output |
| **AI Energy Analyst** | Chat grounded by 12 backend tools; any OpenAI-compatible LLM (runs on Google Gemini's free tier with fallback models) or Anthropic; native tool calling with a context-injection fallback; tool trace shown per answer |
| **Reports** | Daily / weekly / monthly reports with weather context, anomalies, forecast accuracy and savings; PDF and CSV export |
| **Sharing** | One-time invite links with viewer / editor roles; viewers are read-only server-side |
| **Kindle display** | A jailbroken Kindle Paperwhite as a locked e-ink wall display. The backend renders grayscale PNGs; the Kindle fetches them with a read-only device token. Four touch pages (Today, Week, Savings, Health) and **Explore** (any past day with a compare line and cursor, month calendar). See [`kindle/README.md`](kindle/README.md) |
| **Security** | JWT auth, plant-level access control, secrets server-side only, hashed invite/device tokens, input validation, masked identifiers |

## Kindle dashboard

| Today | Week | Health | Explore: day | Explore: month |
|---|---|---|---|---|
| ![today](docs/screenshots/kindle-page-today.png) | ![week](docs/screenshots/kindle-page-week.png) | ![health](docs/screenshots/kindle-page-health.png) | ![explore day](docs/screenshots/kindle-explore-day.png) | ![explore month](docs/screenshots/kindle-explore-month-dec.png) |

Samples rendered by `backend/scripts/render_kindle_mock.py` / `render_kindle_explore.py` (made-up values, no database).
Night screen and other variants: `docs/screenshots/kindle-*.png`.

## Architecture

```
Next.js 16 (TS, Tailwind 4, shadcn/ui, Recharts) ──JWT──▶ FastAPI + SQLAlchemy 2 + Alembic ──▶ PostgreSQL
   Vercel                                                     Render (Docker, Singapore)          Neon (ap-southeast-1)
                                                                │ services · ingestion · ml · ai · APScheduler
Kindle (BusyBox + curl + FBInk) ──X-Device-Token──▶ PNG ───────┤
                                                                ├─ GoodWe SEMS+ (unofficial web API)
cron-job.org ──▶ /api/health (keep-awake, no DB)                ├─ Open-Meteo (forecast / ERA5 / historical forecast)
                                                                └─ any OpenAI-compatible LLM (or Anthropic)
```

Scheduled jobs (in the API process, IST): SEMS every 15 min 06:00–19:30 plus 20:45; weather hourly in
daylight right after the :00 SEMS sync, plus 20:45; nightly ML at 21:00 (retrain, forecasts, anomalies).
The database sleeps the rest of the time, which keeps Neon's free compute allowance comfortable.

Full description and decision log: [`docs/architecture.md`](docs/architecture.md). ML methodology and
results: [`docs/experiments.md`](docs/experiments.md). Latest code audit:
[`docs/audit/AUDIT-2026-12-10.md`](docs/audit/AUDIT-2026-12-10.md).

## Quick start (local)

```powershell
copy .env.example .env   # edit DATABASE_URL, ADMIN_*, SEMS_*, LLM_*
# PostgreSQL: docker compose up db   (or a local cluster, see HANDOFF.md)
cd backend  && uv sync && uv run alembic upgrade head && uv run uvicorn app.main:app --reload
cd frontend && npm install && npm run dev
```

Open http://localhost:3000, sign in with `ADMIN_EMAIL` / `ADMIN_PASSWORD`, configure the plant in
Settings, then use Data Management to sync SEMS / weather or import exports.

### Docker

```bash
docker compose up --build    # db + backend (auto-migrate) + frontend
```

### Deploy

* **Backend:** Render Blueprint [`render.yaml`](render.yaml); auto-deploys on push to `main`
  (runs `alembic upgrade head` on start, health check `/api/health`). Secrets live only in the Render env.
* **Frontend:** Vercel, `cd frontend && npx vercel@latest deploy --prod` (pushes deploy automatically
  only if the Vercel GitHub app has repo access).
* **Database:** Neon free (0.25 CU, scale to zero after 5 min).
* Step-by-step and usage numbers: [`HANDOFF.md`](HANDOFF.md) §8.

## Repository layout

```
backend/   FastAPI app (app/api, app/services, app/ingestion, app/integrations, app/ml, app/ai), alembic, tests, scripts
frontend/  Next.js app (src/app pages, src/components, src/lib)
kindle/    Kindle scriptlets, touchd (tap reader, C), config example, install and stop guide
docs/      architecture.md, experiments.md, audit/, screenshots/, mockups/
data/      models/ (artifacts, gitignored), uploads/ (gitignored), samples/ (private/ gitignored)
```

## Tests

```powershell
cd backend  && uv run ruff check . && uv run pytest -q
cd frontend && npx tsc --noEmit && npm run lint && npm test && npm run build
sh kindle/test_dashboard.sh && python kindle/touchd/test_touchd.py
```

CI (`.github/workflows/ci.yml`) runs the backend, frontend and Kindle jobs on pushes to `main` and on every pull request.

## Honesty notes

* Backtest metrics use observed weather and therefore overstate real forecasting skill; the
  app tracks live forecast error separately.
* With ~100 days of history the simple weather-scaled baseline is often as good as or better than
  the boosted models; the nightly retrain and the Model Lab show this openly.
* There is no smart meter: household consumption comes from the MSEDCL bills (import + generation −
  export), and between bills savings are an estimate from the slab tariff.
* Panel tilt is assumed (18°); it only affects the irradiance feature, and the models learn the scale from data.
* The SEMS web API is undocumented by GoodWe and may change; the client fails safely and
  CSV imports remain a full fallback.

## License

Personal project, public to read. No license granted.
