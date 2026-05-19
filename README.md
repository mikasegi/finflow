# FinFlow

Interactive web application for visualising global biodiversity observations (OBIS) and fishing effort (Global Fishing Watch) on a map. Built for the FinFlow research project.

## Architecture

```
Browser (SvelteKit)
    │  HTTP /api/*
    ▼
FastAPI gateway  (port 8000)
    │  Ray Job Submission API
    ▼
Ray cluster  ──▶  DuckDB over Parquet  (/mnt/shared_data/finflow)
```

The frontend never talks to Ray directly. Each data request submits a Ray job, which DuckDB executes as a SQL query over Parquet files on the shared cluster filesystem. Results are returned as Apache Arrow IPC binary (≈5× smaller than JSON for GFW numeric data) and accumulated in the browser.

## Running the App

### Prerequisites

- Docker and Docker Compose
- A running Ray cluster with the Parquet datasets mounted at `/mnt/shared_data/finflow`

### Configuration

Copy `.env.example` to `.env` and fill in your values:

```bash
cp .env.example .env
```

Required environment variables:

| Variable | Description | Example |
|---|---|---|
| `RAY_ADDRESS` | HTTP address of the Ray dashboard/job server | `http://10.0.0.1:8265` |
| `DATA_VERSION` | Parquet layout version (`v1` or `v2`) | `v2` |

> **Note:** `DATA_VERSION=v2` requires running `backend/scripts/optimize_parquets.py` first to convert the GFW dataset to Hive-partitioned layout. Use `v1` for the original flat layout.

### Start

```bash
docker compose up -d
```

The app is served at **http://localhost** (port 80). The API is available at **http://localhost:8000**.

### Dataset layout

```
/mnt/shared_data/finflow/
├── gfw_clean/                  # Global Fishing Watch (v1: flat parquet)
│   └── year=YYYY/              # (v2: Hive-partitioned)
├── obis_structured/
│   └── layer=<taxon>/**/*.parquet
└── anomalies/
    └── multivariate_baseline_anomalies.parquet
```

## Key Features

**Multi-layer biodiversity map** — 17 OBIS taxonomic layers and one GFW fishing-effort layer, each independently queryable by year and month range.

**Per-year parallel loading** — the frontend submits one Ray job per year simultaneously; results stream in as each year completes rather than waiting for the slowest query.

**Zoom-adaptive H3 aggregation** — points switch from scatter-dot mode to H3 hexagonal density tiles at configurable zoom thresholds (resolution 2–6), toggled automatically on touch devices.

**Client-side caching** — completed layers are persisted to IndexedDB as typed binary arrays (Float64/Int32) with a 24-hour TTL, so revisiting a previous filter costs zero network requests.

**Fishing anomaly detection** — precomputed anomaly pins (residuals from a multivariate baseline model) are overlaid on the map; clicking a pin navigates the timeline to the relevant period.

## Performance (measured)

| Scenario | Rows | Arrow | JSON equiv. | Latency |
|---|---|---|---|---|
| GFW global (2 M cap) | 2,000,000 | 22.7 MB | 131.5 MB | 7.1 s |
| GFW N. Atlantic (2 M cap) | 2,000,000 | 22.7 MB | 131.5 MB | 7.3 s |
| GFW global (300 k mobile) | 300,000 | 3.4 MB | 19.7 MB | 3.7 s |
| OBIS Cetacea global | 69,393 | 4.3 MB | 10.7 MB | 2.1 s |
| OBIS Elasmobranchii global | 500,000 | 26.8 MB | 66.8 MB | 2.2 s |

Five GFW years fetched in parallel complete in ~23 s wall-clock vs. ~35 s estimated serial time.

## Development

```bash
# Backend (hot-reload)
cd backend && pip install -r requirements.txt
RAY_ADDRESS=http://<ray-head>:8265 uvicorn main:app --reload

# Frontend (dev server)
cd frontend/finflow-frontend && npm install && npm run dev
```

The SvelteKit dev server proxies `/api/` to `http://localhost:8000` via `hooks.server.ts`.
