"""
FinFlow Metadata Discovery Job
===============================
Runs inside a Ray worker on startup.  Walks the shared data filesystem,
describes the parquet schemas for both datasets, and prints a JSON summary
to stdout which main.py captures and returns from the /api/explore endpoint.

This job is run once when the frontend first loads, not per user query.
Its output helps the UI know which layers and year ranges are available
without hard-coding that information in the frontend.
"""

import os
import json
import duckdb

DATA_BASE = "/mnt/shared_data/finflow"
con = duckdb.connect()


def list_dir(path: str, depth: int = 2, max_per_dir: int = 15) -> dict:
    """
    Recursively lists a directory up to `depth` levels deep.

    Returns a nested dict where keys are file/directory names and values are
    either "file" (leaf) or a nested dict (subdirectory).  Limits entries
    per directory to `max_per_dir` to keep output manageable on large trees.
    """
    result = {}
    try:
        entries = sorted(os.listdir(path))
        for e in entries[:max_per_dir]:
            full = os.path.join(path, e)
            if os.path.isdir(full) and depth > 0:
                result[e] = list_dir(full, depth - 1, max_per_dir)
            else:
                result[e] = "file"
        if len(entries) > max_per_dir:
            result[f"... +{len(entries) - max_per_dir} more"] = None
    except Exception as ex:
        result["_error"] = str(ex)
    return result


def describe_parquet(glob_path: str, sample_file: str | None = None) -> dict:
    """
    Returns the schema and a small sample of rows from a parquet dataset.

    Locates the first parquet file under `glob_path` unless `sample_file` is
    provided explicitly.  Uses DuckDB DESCRIBE to extract column names and
    types, and fetches up to 3 sample rows for quick sanity-checking.

    Non-serialisable column values (e.g. timestamps, decimals) are cast to
    str so the result is always JSON-safe.
    """
    try:
        if sample_file is None:
            # Walk the directory tree to find any parquet file for the schema read.
            for root, dirs, files in os.walk(os.path.dirname(glob_path.split("*")[0])):
                for f in files:
                    if f.endswith(".parquet"):
                        sample_file = os.path.join(root, f)
                        break
                if sample_file:
                    break
        if not sample_file:
            return {"error": "no parquet file found"}

        schema = con.execute(
            f"DESCRIBE SELECT * FROM read_parquet('{sample_file}') LIMIT 1"
        ).fetchall()

        try:
            rows = con.execute(
                f"SELECT * FROM read_parquet('{sample_file}') LIMIT 3"
            ).fetchdf().to_dict(orient="records")
            for row in rows:
                for k, v in row.items():
                    if not isinstance(v, (str, int, float, bool, type(None))):
                        row[k] = str(v)
        except Exception as e:
            rows = str(e)

        return {
            "sample_file": sample_file,
            "schema": [{"col": r[0], "type": r[1]} for r in schema],
            "sample_rows": rows,
        }
    except Exception as e:
        return {"error": str(e)}


# ── Discovery ─────────────────────────────────────────────────────────────────

# Top-level directory listing (1 level deep) for a filesystem overview.
finflow_contents = list_dir(DATA_BASE, depth=1, max_per_dir=30)

result = {
    "finflow_contents": finflow_contents,
}

# Describe the OBIS structured dataset if the directory exists.
obis_structured = os.path.join(DATA_BASE, "obis_structured")
if os.path.isdir(obis_structured):
    layers = sorted(os.listdir(obis_structured))[:5]
    result["obis_structured_layers_sample"] = layers
    result["obis_structured_tree"] = list_dir(obis_structured, depth=2, max_per_dir=5)

    # Describe schema from the first available layer.
    for layer in layers:
        layer_path = os.path.join(obis_structured, layer)
        if os.path.isdir(layer_path):
            result["obis_structured_schema"] = describe_parquet(layer_path + "/**/*.parquet")
            break
else:
    result["obis_structured"] = "NOT FOUND"

# Describe the GFW fishing effort dataset.
gfw_clean = os.path.join(DATA_BASE, "gfw_clean")
if os.path.isdir(gfw_clean):
    files = [f for f in os.listdir(gfw_clean) if f.endswith(".parquet")]
    if files:
        sample = os.path.join(gfw_clean, files[0])
        result["gfw_clean_schema"] = describe_parquet(gfw_clean + "/*.parquet", sample_file=sample)
else:
    result["gfw_clean"] = "NOT FOUND"

print(json.dumps(result, indent=2))
