"""
FinFlow API Gateway
===================
FastAPI server that acts as the bridge between the SvelteKit frontend and the
Ray distributed compute cluster.

Architecture
------------
The frontend never talks to Ray directly.  All data requests go through this
server, which:
  1. Translates HTTP query parameters into Ray job environment variables.
  2. Submits a query.py job to the Ray cluster via JobSubmissionClient.
  3. Returns the job_id immediately (non-blocking submit).
  4. Exposes /status and /result polling endpoints so the browser can stream
     results without holding a long-lived HTTP connection open.

Data transfer
-------------
query.py writes its result as a base64-encoded Apache Arrow IPC stream to
stdout, prefixed with the marker "ARROW_DATA:".  get_result() scans the job
logs for this line, base64-decodes it, and returns the raw bytes.  Embedding
binary in log lines is a workaround for the Ray Job Submission API not
supporting arbitrary return values from entrypoint scripts.
"""

import asyncio
import base64
import json
import logging
import os

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import Response
from ray.job_submission import JobSubmissionClient

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("finflow")

app = FastAPI(title="FinFlow Production Gateway")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# ── Configuration ─────────────────────────────────────────────────────────────

RAY_ADDRESS  = os.getenv("RAY_ADDRESS")
if not RAY_ADDRESS:
    raise RuntimeError("RAY_ADDRESS environment variable must be set (e.g. http://<ray-head>:8265)")
RAY_JOBS_DIR = os.path.join(os.path.dirname(__file__), "ray_jobs")

# Dependencies installed into each Ray job's virtual environment at runtime.
# pyarrow must match the version used by the frontend's apache-arrow JS library
# to ensure IPC binary compatibility.
RAY_JOB_DEPS = ["duckdb", "pyarrow"]

JOB_TIMEOUT  = int(os.getenv("JOB_TIMEOUT_S", "300"))  # seconds before a job is declared hung

# Set DATA_VERSION=v2 in the environment after running scripts/optimize_parquets.py
# to switch both datasets to the partitioned, sorted layout without redeploying.
DATA_VERSION = os.getenv("DATA_VERSION", "v1")

# Bumping this string busts Ray's working-directory cache so updated query.py
# code is picked up without restarting the cluster.
_CACHE_BUST = "v11"

# ── Ray client (lazy singleton) ───────────────────────────────────────────────

_client: JobSubmissionClient | None = None


def get_client() -> JobSubmissionClient:
    """Returns a shared Ray job submission client, initialising it on first call."""
    global _client
    if _client is None:
        _client = JobSubmissionClient(address=RAY_ADDRESS)
    return _client


# ── Metadata endpoint ─────────────────────────────────────────────────────────

@app.get("/api/anomalies")
async def get_anomalies(top_n: int = 20):
    """
    Returns the top-N fishing anomaly events per year_month as a JSON array.

    Each element has: h3_index, year_month, actual_hours, predicted_hours,
    residual.  The frontend decodes h3_index to lat/lon using h3-js and renders
    pins filtered by the current timeline selection.

    Result is computed once on first call; the anomaly dataset is static.
    """
    job_id = await asyncio.to_thread(
        get_client().submit_job,
        entrypoint="python anomalies_query.py",
        runtime_env={
            "working_dir": RAY_JOBS_DIR,
            "pip": RAY_JOB_DEPS,
            "env_vars": {"TOP_N": str(top_n), "_CACHE_BUST": _CACHE_BUST},
        },
    )
    try:
        logs = await _wait_for_job(job_id)
        json_start = logs.find('[')
        if json_start == -1:
            raise ValueError(f"No JSON array in logs:\n{logs[-500:]}")
        return json.loads(logs[json_start:])
    except Exception as e:
        log.error("anomalies job %s failed: %s", job_id, e)
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/explore")
async def explore():
    """
    Runs explore.py on the Ray cluster and returns the JSON metadata summary.

    Used at startup to discover available layers and dataset schemas.
    Uses the legacy blocking _wait_for_job path because this is called once
    and its latency is not user-facing.
    """
    job_id = await asyncio.to_thread(
        get_client().submit_job,
        entrypoint="python explore.py",
        runtime_env={"working_dir": RAY_JOBS_DIR, "pip": RAY_JOB_DEPS},
    )
    try:
        logs = await _wait_for_job(job_id)
        json_start = logs.find('{')
        if json_start == -1:
            raise ValueError(f"No JSON in logs:\n{logs[-500:]}")
        return json.loads(logs[json_start:])
    except Exception as e:
        log.error("explore job %s failed: %s", job_id, e)
        raise HTTPException(status_code=500, detail=str(e))


# ── Polling API ───────────────────────────────────────────────────────────────
# The browser submits a job, receives a job_id immediately, then polls /status
# until the job is terminal, then fetches /result.  This three-step pattern
# avoids long-lived HTTP connections that would cause CancelledError on
# client navigation or timeout.

@app.get("/api/jobs/submit")
async def submit_job(
    dataset: str = "obis_structured",
    layer: str = "Cephalopoda",
    year_start: int = 2012,
    year_end: int = 2024,
    month_start: int = 1,
    month_end: int = 12,
    min_lon: float = -180,
    max_lon: float = 180,
    min_lat: float = -90,
    max_lat: float = 90,
    limit: int = 100000,
    zoom: float = 2.0,
):
    """
    Submits a single-year data query job to the Ray cluster.

    Returns the job_id immediately; the caller polls /status and /result.
    Each year is submitted as a separate job by the frontend so results
    stream in as individual years complete rather than waiting for the
    slowest year in a range.

    The zoom parameter is forwarded for cluster-side diagnostic logging only;
    query.py does not use it to alter the query.
    """
    log.info("submit: dataset=%s layer=%s years=%s-%s zoom=%.1f limit=%s",
             dataset, layer, year_start, year_end, zoom, limit)
    try:
        job_id = await asyncio.to_thread(
            get_client().submit_job,
            entrypoint="python query.py",
            runtime_env={
                "working_dir": RAY_JOBS_DIR,
                "pip": RAY_JOB_DEPS,
                "env_vars": {
                    "_CACHE_BUST":  _CACHE_BUST,
                    "DATA_VERSION": DATA_VERSION,
                    "DATASET":      dataset,
                    "LAYER":        layer,
                    "YEAR_START":   str(year_start),
                    "YEAR_END":     str(year_end),
                    "MONTH_START":  str(month_start),
                    "MONTH_END":    str(month_end),
                    "MIN_LON":      str(min_lon),
                    "MAX_LON":      str(max_lon),
                    "MIN_LAT":      str(min_lat),
                    "MAX_LAT":      str(max_lat),
                    "LIMIT":        str(limit),
                    "ZOOM":         str(zoom),
                },
            },
        )
    except Exception as e:
        log.error("job submit failed: %s", e)
        raise HTTPException(status_code=500, detail=str(e))

    log.info("submitted ray job %s", job_id)
    return {"job_id": job_id}


@app.get("/api/jobs/{job_id}/status")
async def get_status(job_id: str):
    """
    Returns the current status of a Ray job and whether it has reached a
    terminal state (SUCCEEDED, FAILED, or STOPPED).
    """
    try:
        status = await asyncio.to_thread(get_client().get_job_status, job_id)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    return {"status": str(status), "done": status.is_terminal()}


@app.get("/api/jobs/{job_id}/result")
async def get_result(job_id: str):
    """
    Fetches the Arrow IPC binary payload for a completed job.

    Scans the job's stdout logs for the "ARROW_DATA:" marker written by
    query.py, base64-decodes the payload, and returns the raw bytes as an
    Arrow stream response.  Returns 202 if the job has not yet finished.
    """
    try:
        status = await asyncio.to_thread(get_client().get_job_status, job_id)
        if not status.is_terminal():
            raise HTTPException(status_code=202, detail=f"Job not finished: {status}")

        logs = await asyncio.to_thread(get_client().get_job_logs, job_id)

        if str(status) != "SUCCEEDED":
            tail = logs[-2000:] if len(logs) > 2000 else logs
            raise HTTPException(status_code=500, detail=f"Job failed ({status}):\n{tail}")

        # Extract the single ARROW_DATA: line from potentially verbose job output.
        arrow_line = next(
            (line for line in logs.splitlines() if line.startswith("ARROW_DATA:")),
            None,
        )
        if arrow_line is None:
            tail = logs[-1000:] if len(logs) > 1000 else logs
            raise HTTPException(status_code=500, detail=f"No data marker in job logs:\n{tail}")

        arrow_bytes = base64.b64decode(arrow_line[len("ARROW_DATA:"):])
        log.info("job %s: returning %d bytes", job_id, len(arrow_bytes))
        return Response(content=arrow_bytes, media_type="application/vnd.apache.arrow.stream")

    except HTTPException:
        raise
    except Exception as e:
        log.error("result fetch failed for %s: %s", job_id, e)
        raise HTTPException(status_code=500, detail=str(e))


# ── Legacy single-request endpoint ───────────────────────────────────────────
# Kept for backward compatibility with any direct API consumers.
# New code should use the three-step submit / status / result pattern above.

async def _wait_for_job(job_id: str, poll_interval: float = 1.0) -> str:
    """
    Blocks until a Ray job reaches a terminal state, then returns its logs.

    Raises RuntimeError on timeout or job failure.  Used only by the
    synchronous /api/explore and /api/data endpoints.
    """
    elapsed = 0
    while elapsed < JOB_TIMEOUT:
        status = await asyncio.to_thread(get_client().get_job_status, job_id)
        if status.is_terminal():
            break
        await asyncio.sleep(poll_interval)
        elapsed += poll_interval
    else:
        raise RuntimeError(f"Ray job {job_id} timed out after {JOB_TIMEOUT}s")

    logs = await asyncio.to_thread(get_client().get_job_logs, job_id)

    if str(status) != "SUCCEEDED":
        tail = logs[-2000:] if len(logs) > 2000 else logs
        raise RuntimeError(f"Ray job failed (status={status}):\n{tail}")

    return logs


@app.get("/api/data")
async def get_data(
    dataset: str = "obis_structured",
    layer: str = "Cephalopoda",
    year_start: int = 2012,
    year_end: int = 2024,
    month_start: int = 1,
    month_end: int = 12,
    min_lon: float = -180,
    max_lon: float = 180,
    min_lat: float = -90,
    max_lat: float = 90,
):
    """
    Legacy synchronous endpoint: submits a query job and waits for the result
    in a single HTTP request.  Superseded by the /api/jobs polling API.

    Kept because it is simpler to call from scripts and notebooks.
    """
    log.info("data request: dataset=%s layer=%s years=%s-%s months=%s-%s",
             dataset, layer, year_start, year_end, month_start, month_end)

    try:
        job_id = await asyncio.to_thread(
            get_client().submit_job,
            entrypoint="python query.py",
            runtime_env={
                "working_dir": RAY_JOBS_DIR,
                "pip": RAY_JOB_DEPS,
                "env_vars": {
                    "_CACHE_BUST":  _CACHE_BUST,
                    "DATA_VERSION": DATA_VERSION,
                    "DATASET":      dataset,
                    "LAYER":        layer,
                    "YEAR_START":   str(year_start),
                    "YEAR_END":     str(year_end),
                    "MONTH_START":  str(month_start),
                    "MONTH_END":    str(month_end),
                    "MIN_LON":      str(min_lon),
                    "MAX_LON":      str(max_lon),
                    "MIN_LAT":      str(min_lat),
                    "MAX_LAT":      str(max_lat),
                },
            },
        )
        log.info("submitted ray job %s", job_id)
        logs = await _wait_for_job(job_id)
    except asyncio.CancelledError:
        log.info("request cancelled by client (dataset=%s layer=%s)", dataset, layer)
        raise
    except Exception as e:
        log.error("data job failed: %s", e)
        raise HTTPException(status_code=500, detail=str(e))

    arrow_line = next(
        (line for line in logs.splitlines() if line.startswith("ARROW_DATA:")),
        None,
    )
    if arrow_line is None:
        tail = logs[-1000:] if len(logs) > 1000 else logs
        log.error("job %s: no ARROW_DATA marker. logs tail:\n%s", job_id, tail)
        raise HTTPException(
            status_code=500,
            detail=f"Job produced no data. Cluster log tail:\n{tail}",
        )

    arrow_bytes = base64.b64decode(arrow_line[len("ARROW_DATA:"):])
    log.info("job %s: returning %d bytes of Arrow data", job_id, len(arrow_bytes))
    return Response(content=arrow_bytes, media_type="application/vnd.apache.arrow.stream")
