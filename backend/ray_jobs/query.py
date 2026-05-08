"""
Data query job: reads parquet files on the cluster and outputs base64-encoded Arrow IPC.

Environment variables:
  DATASET      obis_structured | gfw_clean
  LAYER        e.g. Cephalopoda  (only for obis_structured)
  YEAR_START / YEAR_END
  MONTH_START / MONTH_END
  MIN_LON / MAX_LON / MIN_LAT / MAX_LAT
  ZOOM         informational – logged for diagnostics
"""
import os, base64
import duckdb
import pyarrow as pa
import pyarrow.ipc as ipc

DATA_BASE   = "/mnt/shared_data/finflow"
DATASET     = os.getenv("DATASET", "obis_structured")
LAYER       = os.getenv("LAYER", "Cephalopoda")
YEAR_START  = int(os.getenv("YEAR_START",  "2012"))
YEAR_END    = int(os.getenv("YEAR_END",    "2024"))
MONTH_START = int(os.getenv("MONTH_START", "1"))
MONTH_END   = int(os.getenv("MONTH_END",   "12"))
MIN_LON     = float(os.getenv("MIN_LON", "-180"))
MAX_LON     = float(os.getenv("MAX_LON",  "180"))
MIN_LAT     = float(os.getenv("MIN_LAT",  "-90"))
MAX_LAT     = float(os.getenv("MAX_LAT",   "90"))
ZOOM        = float(os.getenv("ZOOM", "2"))

con = duckdb.connect()

bbox_where = f"""
    decimalLongitude IS NOT NULL AND decimalLatitude IS NOT NULL
    AND decimalLongitude BETWEEN {MIN_LON} AND {MAX_LON}
    AND decimalLatitude  BETWEEN {MIN_LAT} AND {MAX_LAT}
"""

if DATASET == "obis_structured":
    path  = f"{DATA_BASE}/obis_structured/layer={LAYER}/**/*.parquet"
    # Return year per row so the frontend can do in-memory year filtering
    query = f"""
        SELECT decimalLongitude, decimalLatitude, species,
               CAST(year AS INTEGER) AS year
        FROM   read_parquet('{path}', hive_partitioning=true)
        WHERE  year BETWEEN {YEAR_START} AND {YEAR_END}
          AND  CAST(month AS INTEGER) BETWEEN {MONTH_START} AND {MONTH_END}
          AND  {bbox_where}
    """

elif DATASET == "gfw_clean":
    path  = f"{DATA_BASE}/gfw_clean/*.parquet"
    # Pre-aggregate to one row per 0.1° cell with total fishing hours.
    # This gives a stable, accurate value per cell regardless of bbox overlap,
    # preventing double-counting when the same area is queried again.
    query = f"""
        SELECT
            ROUND(decimalLongitude / 0.1) * 0.1  AS decimalLongitude,
            ROUND(decimalLatitude  / 0.1) * 0.1  AS decimalLatitude,
            {YEAR_START}                          AS year,
            SUM(fishing_hours)                    AS fishing_hours
        FROM   read_parquet('{path}')
        WHERE  CAST(LEFT(best_time_marker,  4) AS INTEGER) BETWEEN {YEAR_START}  AND {YEAR_END}
          AND  CAST(RIGHT(best_time_marker, 2) AS INTEGER) BETWEEN {MONTH_START} AND {MONTH_END}
          AND  {bbox_where}
        GROUP BY 1, 2
    """

else:
    raise ValueError(f"Unknown dataset: {DATASET}")

print(f"[query.py] dataset={DATASET} layer={LAYER} zoom={ZOOM} "
      f"bbox=[{MIN_LON},{MAX_LON},{MIN_LAT},{MAX_LAT}] "
      f"years={YEAR_START}-{YEAR_END} months={MONTH_START}-{MONTH_END}", flush=True)

table = con.execute(query).fetch_arrow_table()
print(f"[query.py] rows={len(table)}", flush=True)

sink = pa.BufferOutputStream()
with ipc.new_stream(sink, table.schema) as writer:
    writer.write_table(table)

encoded = base64.b64encode(sink.getvalue().to_pybytes()).decode("ascii")
print(f"ARROW_DATA:{encoded}", flush=True)
