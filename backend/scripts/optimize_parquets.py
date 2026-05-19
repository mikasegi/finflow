"""
One-time parquet optimisation script.

Run this directly on any node (or inside the backend container) that has
read/write access to /mnt/shared_data/finflow.

What it does
------------
GFW  gfw_clean/*.parquet  →  gfw_clean_v2/year=YYYY/…
  • Extracts year INT and month INT from the "best_time_marker" string (YYYYMM).
  • Hive-partitions by year so DuckDB can prune files on year-range queries.
  • Sorts rows by (lat, lon) so row-group min/max statistics prune bbox scans.
  • Writes Zstd-compressed parquet with 500 000-row groups.

OBIS  obis_structured/layer=X/**/*.parquet  →  obis_structured_v2/layer=X/year=YYYY/…
  • Ensures year and month are stored as INT (currently month is a string).
  • Adds year as a second hive-partition level within each layer directory.
  • Same spatial sort and compression as above.

After validating the v2 datasets, swap the paths in query.py and remove the
old directories (or keep them as backup until confident).
"""

import duckdb
import os
import sys
import time

DATA_BASE = os.getenv("DATA_BASE", "/mnt/shared_data/finflow")

GFW_SRC  = f"{DATA_BASE}/gfw_clean"
GFW_DST  = f"{DATA_BASE}/gfw_clean_v2"
OBIS_SRC = f"{DATA_BASE}/obis_structured"
OBIS_DST = f"{DATA_BASE}/obis_structured_v2"

ROW_GROUP_SIZE = 500_000


def banner(msg: str) -> None:
    """Prints a visually distinct section header to stdout."""
    print(f"\n{'─' * 60}\n  {msg}\n{'─' * 60}", flush=True)


def elapsed(t0: float) -> str:
    """Returns a human-readable elapsed-time string since `t0` (time.time())."""
    s = int(time.time() - t0)
    return f"{s // 60}m {s % 60}s"


con = duckdb.connect()

# ── GFW ──────────────────────────────────────────────────────────────────────
banner("Rewriting GFW dataset")

gfw_src_glob = f"{GFW_SRC}/*.parquet"
t0 = time.time()

# Quick sanity check
try:
    row_count = con.execute(f"SELECT COUNT(*) FROM read_parquet('{gfw_src_glob}')").fetchone()[0]
    print(f"  Source rows : {row_count:,}", flush=True)
except Exception as e:
    print(f"  ERROR reading GFW source: {e}", file=sys.stderr)
    sys.exit(1)

con.execute(f"""
COPY (
    SELECT
        decimalLatitude,
        decimalLongitude,
        CAST(LEFT(best_time_marker, 4) AS INTEGER)  AS year,
        CAST(RIGHT(best_time_marker, 2) AS INTEGER) AS month,
        fishing_hours
    FROM read_parquet('{gfw_src_glob}')
    ORDER BY year, decimalLatitude, decimalLongitude
)
TO '{GFW_DST}'
(
    FORMAT       PARQUET,
    PARTITION_BY (year),
    COMPRESSION  ZSTD,
    ROW_GROUP_SIZE {ROW_GROUP_SIZE}
)
""")

out_rows = con.execute(f"SELECT COUNT(*) FROM read_parquet('{GFW_DST}/year=*/*.parquet', hive_partitioning=true)").fetchone()[0]
print(f"  Output rows : {out_rows:,}  ({elapsed(t0)})", flush=True)
assert out_rows == row_count, f"Row count mismatch: {out_rows} vs {row_count}"
print("  GFW ✓", flush=True)

# ── OBIS ─────────────────────────────────────────────────────────────────────
banner("Rewriting OBIS dataset")

obis_src_glob = f"{OBIS_SRC}/**/*.parquet"
t0 = time.time()

try:
    row_count = con.execute(
        f"SELECT COUNT(*) FROM read_parquet('{obis_src_glob}', hive_partitioning=true)"
    ).fetchone()[0]
    print(f"  Source rows : {row_count:,}", flush=True)
except Exception as e:
    print(f"  ERROR reading OBIS source: {e}", file=sys.stderr)
    sys.exit(1)

con.execute(f"""
COPY (
    SELECT
        layer,
        decimalLatitude,
        decimalLongitude,
        species,
        CAST(year  AS INTEGER) AS year,
        CAST(month AS INTEGER) AS month
    FROM read_parquet('{obis_src_glob}', hive_partitioning=true)
    ORDER BY layer, year, decimalLatitude, decimalLongitude
)
TO '{OBIS_DST}'
(
    FORMAT       PARQUET,
    PARTITION_BY (layer, year),
    COMPRESSION  ZSTD,
    ROW_GROUP_SIZE {ROW_GROUP_SIZE}
)
""")

out_rows = con.execute(
    f"SELECT COUNT(*) FROM read_parquet('{OBIS_DST}/**/*.parquet', hive_partitioning=true)"
).fetchone()[0]
print(f"  Output rows : {out_rows:,}  ({elapsed(t0)})", flush=True)
assert out_rows == row_count, f"Row count mismatch: {out_rows} vs {row_count}"
print("  OBIS ✓", flush=True)

# ── Summary ───────────────────────────────────────────────────────────────────
banner("Done")
print("""
Next steps:
  1. Spot-check the v2 data with a sample query (see README or docs).
  2. Update DATA_VERSION=v2 in the environment, or swap the paths in query.py.
  3. Once confident, remove the old directories to free disk space.
""")
