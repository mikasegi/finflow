"""
FinFlow Data Query Job
======================
Runs inside a Ray worker.  Reads parquet files from the shared cluster
filesystem, executes a DuckDB query, and prints the result as a
base64-encoded Apache Arrow IPC stream to stdout.

The gateway (main.py) picks up the result by scanning job logs for the
"ARROW_DATA:" prefix — a workaround for the Ray Job Submission API not
supporting structured return values from entrypoint scripts.

Environment variables
---------------------
DATASET      : "obis_structured" | "gfw_clean"
LAYER        : OBIS taxonomic group (e.g. "Cephalopoda"); ignored for GFW
YEAR_START   : inclusive start year for temporal filter
YEAR_END     : inclusive end year for temporal filter
MONTH_START  : inclusive start month (1–12)
MONTH_END    : inclusive end month (1–12)
MIN_LON/MAX_LON/MIN_LAT/MAX_LAT : bounding box for spatial filter
ZOOM         : current map zoom level; forwarded for diagnostic logging only
DATA_VERSION : "v1" | "v2" — controls GFW path only (OBIS always uses v1)

Data layout
-----------
GFW v1  — gfw_clean/*.parquet; time as "best_time_marker" string (YYYYMM).
GFW v2  — gfw_clean_v2/year=YYYY/…; year/month as INT, sorted by (lat,lon).
OBIS v1 — obis_structured/layer=X/**/*.parquet; month stored as string.
           (obis_structured_v2 does not exist; OBIS always uses v1.)

Resolution & row cap
--------------------
GFW is always grouped to 0.01° cells so resolution never changes across zoom
levels — the frontend cache stays valid after panning or zooming.  A hard cap
of 300 k rows (top-N by fishing hours) keeps transfer size at ~7 MB even for
a global bbox, preventing mobile browser OOM.

OBIS has a 500 k row safety cap; occurrence data is naturally sparse and rarely
approaches this limit outside a continental bbox.
"""

import os, base64
import duckdb
import pyarrow as pa
import pyarrow.ipc as ipc

DATA_BASE    = "/mnt/shared_data/finflow"
DATA_VERSION = os.getenv("DATA_VERSION", "v1")
DATASET      = os.getenv("DATASET", "obis_structured")
LAYER        = os.getenv("LAYER", "Cephalopoda")
YEAR_START   = int(os.getenv("YEAR_START",  "2012"))
YEAR_END     = int(os.getenv("YEAR_END",    "2024"))
MONTH_START  = int(os.getenv("MONTH_START", "1"))
MONTH_END    = int(os.getenv("MONTH_END",   "12"))
MIN_LON      = float(os.getenv("MIN_LON", "-180"))
MAX_LON      = float(os.getenv("MAX_LON",  "180"))
MIN_LAT      = float(os.getenv("MIN_LAT",  "-90"))
MAX_LAT      = float(os.getenv("MAX_LAT",   "90"))
ZOOM         = float(os.getenv("ZOOM", "2"))
GFW_LIMIT    = int(os.getenv("LIMIT", "2000000"))   # mobile sends 300000, desktop leaves default

con = duckdb.connect()

bbox_where = f"""
    decimalLongitude IS NOT NULL AND decimalLatitude IS NOT NULL
    AND decimalLongitude BETWEEN {MIN_LON} AND {MAX_LON}
    AND decimalLatitude  BETWEEN {MIN_LAT} AND {MAX_LAT}
"""

# ── Query construction ────────────────────────────────────────────────────────

if DATASET == "obis_structured":
    # obis_structured_v2 was never generated — always use the v1 path.
    path  = f"{DATA_BASE}/obis_structured/layer={LAYER}/**/*.parquet"
    query = f"""
        SELECT decimalLongitude, decimalLatitude, species,
               CAST(year AS INTEGER) AS year
        FROM   read_parquet('{path}', hive_partitioning=true)
        WHERE  year BETWEEN {YEAR_START} AND {YEAR_END}
          AND  CAST(month AS INTEGER) BETWEEN {MONTH_START} AND {MONTH_END}
          AND  {bbox_where}
        LIMIT  500000
    """

elif DATASET == "gfw_clean":
    # Fixed 0.01° resolution keeps the per-cell granularity constant so the
    # frontend accumulation cache never becomes stale after a zoom change.
    # ORDER BY + LIMIT takes the 300 k highest-traffic cells, capping transfer
    # size at ~7 MB regardless of how large the bbox is.
    if DATA_VERSION == "v2":
        path  = f"{DATA_BASE}/gfw_clean_v2/year=*/*.parquet"
        query = f"""
            SELECT
                ROUND(decimalLongitude / 0.01) * 0.01  AS decimalLongitude,
                ROUND(decimalLatitude  / 0.01) * 0.01  AS decimalLatitude,
                {YEAR_START}                            AS year,
                SUM(fishing_hours)                      AS fishing_hours
            FROM   read_parquet('{path}', hive_partitioning=true)
            WHERE  year  BETWEEN {YEAR_START}  AND {YEAR_END}
              AND  month BETWEEN {MONTH_START} AND {MONTH_END}
              AND  {bbox_where}
            GROUP BY 1, 2
            ORDER BY fishing_hours DESC
            LIMIT  {GFW_LIMIT}
        """
    else:
        path  = f"{DATA_BASE}/gfw_clean/*.parquet"
        query = f"""
            SELECT
                ROUND(decimalLongitude / 0.01) * 0.01  AS decimalLongitude,
                ROUND(decimalLatitude  / 0.01) * 0.01  AS decimalLatitude,
                {YEAR_START}                            AS year,
                SUM(fishing_hours)                      AS fishing_hours
            FROM   read_parquet('{path}')
            WHERE  CAST(LEFT(best_time_marker,  4) AS INTEGER) BETWEEN {YEAR_START}  AND {YEAR_END}
              AND  CAST(RIGHT(best_time_marker, 2) AS INTEGER) BETWEEN {MONTH_START} AND {MONTH_END}
              AND  {bbox_where}
            GROUP BY 1, 2
            ORDER BY fishing_hours DESC
            LIMIT  {GFW_LIMIT}
        """

else:
    raise ValueError(f"Unknown dataset: {DATASET}")

# ── Execute and serialise ─────────────────────────────────────────────────────

print(f"[query.py] dataset={DATASET} layer={LAYER} version={DATA_VERSION} zoom={ZOOM} "
      f"bbox=[{MIN_LON},{MAX_LON},{MIN_LAT},{MAX_LAT}] "
      f"years={YEAR_START}-{YEAR_END} months={MONTH_START}-{MONTH_END}", flush=True)

table = con.execute(query).fetch_arrow_table()
print(f"[query.py] rows={len(table)}", flush=True)

# Serialise to Arrow IPC stream format, base64-encode, and print with a
# sentinel prefix that the gateway can locate in potentially noisy job output.
sink = pa.BufferOutputStream()
with ipc.new_stream(sink, table.schema) as writer:
    writer.write_table(table)

encoded = base64.b64encode(sink.getvalue().to_pybytes()).decode("ascii")
print(f"ARROW_DATA:{encoded}", flush=True)
