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

RAY_ADDRESS  = os.getenv("RAY_ADDRESS", "http://10.10.1.98:8265")
RAY_JOBS_DIR = os.path.join(os.path.dirname(__file__), "ray_jobs")
RAY_JOB_DEPS = ["duckdb", "pyarrow"]
JOB_TIMEOUT  = int(os.getenv("JOB_TIMEOUT_S", "300"))  # 5 min max

# Increment this when query.py changes to bust the Ray package cache.
_CACHE_BUST = "v8"

_client: JobSubmissionClient | None = None

def get_client() -> JobSubmissionClient:
    global _client
    if _client is None:
        _client = JobSubmissionClient(address=RAY_ADDRESS)
    return _client


@app.get("/api/explore")
async def explore():
    """Submit explore job and wait for result."""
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


# ── Polling API ────────────────────────────────────────────────────────────────
# The browser submits a job, gets a job_id immediately, then polls /status until
# done, then fetches /result.  No long-lived connections → no CancelledError.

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
                    "_CACHE_BUST": _CACHE_BUST,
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
    try:
        status = await asyncio.to_thread(get_client().get_job_status, job_id)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    return {"status": str(status), "done": status.is_terminal()}


@app.get("/api/jobs/{job_id}/result")
async def get_result(job_id: str):
    try:
        status = await asyncio.to_thread(get_client().get_job_status, job_id)
        if not status.is_terminal():
            raise HTTPException(status_code=202, detail=f"Job not finished: {status}")

        logs = await asyncio.to_thread(get_client().get_job_logs, job_id)

        if str(status) != "SUCCEEDED":
            tail = logs[-2000:] if len(logs) > 2000 else logs
            raise HTTPException(status_code=500, detail=f"Job failed ({status}):\n{tail}")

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


# ── Legacy single-request endpoint (kept for compatibility) ────────────────────

async def _wait_for_job(job_id: str, poll_interval: float = 1.0) -> str:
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
                    "_CACHE_BUST": _CACHE_BUST,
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
