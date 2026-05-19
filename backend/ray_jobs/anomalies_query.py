"""
Top-N fishing anomaly events per year_month.

Reads the multivariate baseline parquet, picks the TOP_N rows per month by
residual (actual - predicted), and prints a JSON array to stdout.

The caller (main.py /api/anomalies) loads this once at startup and caches the
result — the anomaly dataset is static and does not change between queries.
"""

import json, os, duckdb

TOP_N = int(os.getenv("TOP_N", "20"))
DATA_BASE = "/mnt/shared_data/finflow"
PARQUET = f"{DATA_BASE}/anomalies/multivariate_baseline_anomalies.parquet"

con = duckdb.connect()
rows = con.execute(f"""
    SELECT h3_index, year_month, actual_hours, predicted_hours, residual
    FROM (
        SELECT *,
               ROW_NUMBER() OVER (PARTITION BY year_month ORDER BY residual DESC) AS rn
        FROM   read_parquet('{PARQUET}')
    )
    WHERE rn <= {TOP_N}
    ORDER BY year_month, residual DESC
""").fetchdf().to_dict(orient="records")

for row in rows:
    for k, v in row.items():
        if not isinstance(v, (str, int, float, bool, type(None))):
            row[k] = str(v)

print(json.dumps(rows))
