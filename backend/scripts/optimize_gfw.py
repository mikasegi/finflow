"""
One-time GFW optimisation job.

Converts gfw_clean/*.parquet to the v2 hive-partitioned layout:
  gfw_clean_v2/year=YYYY/*.parquet

Changes vs v1:
  - year and month extracted as INT columns (v1 stores them as YYYYMM string)
  - Hive-partitioned by year so DuckDB prunes files on year-range queries
  - Rows sorted by (decimalLatitude, decimalLongitude) so bbox row-group
    statistics skip irrelevant row groups without scanning every row
  - Zstd compression, 500k-row groups

Expected runtime: a few minutes on the cluster head node.
"""

import duckdb, os, sys, time

DATA_BASE = "/mnt/shared_data/finflow"
GFW_SRC   = f"{DATA_BASE}/gfw_clean"
GFW_DST   = f"{DATA_BASE}/gfw_clean_v2"

ROW_GROUP_SIZE = 500_000

con = duckdb.connect()

src_glob = f"{GFW_SRC}/*.parquet"

print("Counting source rows...", flush=True)
row_count = con.execute(f"SELECT COUNT(*) FROM read_parquet('{src_glob}')").fetchone()[0]
print(f"Source rows: {row_count:,}", flush=True)

t0 = time.time()
print(f"Writing to {GFW_DST} ...", flush=True)

con.execute(f"""
COPY (
    SELECT
        decimalLatitude,
        decimalLongitude,
        CAST(LEFT(best_time_marker, 4) AS INTEGER)  AS year,
        CAST(RIGHT(best_time_marker, 2) AS INTEGER) AS month,
        fishing_hours
    FROM read_parquet('{src_glob}')
    ORDER BY year, decimalLatitude, decimalLongitude
)
TO '{GFW_DST}'
(
    FORMAT        PARQUET,
    PARTITION_BY  (year),
    COMPRESSION   ZSTD,
    ROW_GROUP_SIZE {ROW_GROUP_SIZE}
)
""")

elapsed = int(time.time() - t0)
print(f"Write complete in {elapsed // 60}m {elapsed % 60}s", flush=True)

out_rows = con.execute(
    f"SELECT COUNT(*) FROM read_parquet('{GFW_DST}/year=*/*.parquet', hive_partitioning=true)"
).fetchone()[0]
print(f"Output rows: {out_rows:,}", flush=True)

if out_rows != row_count:
    print(f"ERROR: row count mismatch ({out_rows} != {row_count})", file=sys.stderr)
    sys.exit(1)

print("GFW v2 optimisation complete.", flush=True)
