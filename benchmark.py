"""
FinFlow webapp benchmark — measures query latency and payload sizes.
Runs against the live backend at localhost:8000.
"""

import time, json, requests
import pyarrow as pa
import pyarrow.ipc as ipc

BASE = "http://localhost:8000"
POLL_INTERVAL = 2.0  # seconds between status checks

SCENARIOS = [
    # (label, dataset, layer, year, bbox, limit)
    ("GFW global – desktop limit",  "gfw_clean",       "Cephalopoda",    2020, (-180, 180, -90, 90), 2_000_000),
    ("GFW global – mobile limit",   "gfw_clean",       "Cephalopoda",    2020, (-180, 180, -90, 90),   300_000),
    ("GFW N.Atlantic – desktop",    "gfw_clean",       "Cephalopoda",    2020, (-80, 10, 30, 70),    2_000_000),
    ("OBIS Cetacea – global",       "obis_structured", "Cetacea",        2020, (-180, 180, -90, 90), 2_000_000),
    ("OBIS Elasmobranchii – global","obis_structured", "Elasmobranchii", 2020, (-180, 180, -90, 90), 2_000_000),
    ("OBIS Sphenisciformes – global","obis_structured","Sphenisciformes",2020, (-180, 180, -90, 90), 2_000_000),
]


def submit(dataset, layer, year, bbox, limit=2_000_000):
    min_lon, max_lon, min_lat, max_lat = bbox
    r = requests.get(f"{BASE}/api/jobs/submit", params=dict(
        dataset=dataset, layer=layer,
        year_start=year, year_end=year,
        month_start=1, month_end=12,
        min_lon=min_lon, max_lon=max_lon,
        min_lat=min_lat, max_lat=max_lat,
        limit=limit, zoom=2,
    ), timeout=30)
    r.raise_for_status()
    return r.json()["job_id"]


def poll(job_id):
    polls = 0
    while True:
        r = requests.get(f"{BASE}/api/jobs/{job_id}/status", timeout=10)
        r.raise_for_status()
        d = r.json()
        polls += 1
        if d["done"]:
            return d["status"], polls
        time.sleep(POLL_INTERVAL)


def fetch_result(job_id):
    r = requests.get(f"{BASE}/api/jobs/{job_id}/result", timeout=60)
    r.raise_for_status()
    arrow_bytes = r.content
    return arrow_bytes


def arrow_to_json_bytes(arrow_bytes):
    reader = ipc.open_stream(pa.BufferReader(arrow_bytes))
    table = reader.read_all()
    # Convert to list-of-dicts and JSON-encode
    rows = table.to_pylist()
    return len(json.dumps(rows).encode())


def run_scenario(label, dataset, layer, year, bbox, limit=2_000_000):
    print(f"\n{'─'*60}")
    print(f"  {label}")
    print(f"{'─'*60}")

    t0 = time.perf_counter()
    job_id = submit(dataset, layer, year, bbox, limit)
    t_submit = time.perf_counter() - t0
    print(f"  submit latency : {t_submit*1000:.0f} ms  →  job_id: {job_id[:24]}...")

    status, polls = poll(job_id)
    t_done = time.perf_counter() - t0
    print(f"  job status     : {status}  ({polls} polls, {t_done:.1f} s total so far)")

    if status != "SUCCEEDED":
        print("  !! job did not succeed, skipping result fetch")
        return None

    arrow_bytes = fetch_result(job_id)
    t_result = time.perf_counter() - t0
    arrow_kb = len(arrow_bytes) / 1024

    # Decode to get row count
    reader = ipc.open_stream(pa.BufferReader(arrow_bytes))
    table = reader.read_all()
    rows = len(table)

    # JSON size comparison
    json_bytes = arrow_to_json_bytes(arrow_bytes)
    ratio = json_bytes / len(arrow_bytes)

    print(f"  rows returned  : {rows:,}")
    print(f"  arrow size     : {arrow_kb:,.1f} KB")
    print(f"  json equiv.    : {json_bytes/1024:,.1f} KB  ({ratio:.1f}× larger than Arrow)")
    print(f"  total latency  : {t_result:.2f} s  (submit→result)")

    return {
        "label": label,
        "dataset": dataset,
        "layer": layer,
        "year": year,
        "submit_ms": round(t_submit * 1000),
        "total_s": round(t_result, 2),
        "polls": polls,
        "rows": rows,
        "arrow_kb": round(arrow_kb, 1),
        "json_kb": round(json_bytes / 1024, 1),
        "arrow_json_ratio": round(ratio, 1),
    }


def main():
    print("FinFlow Webapp Benchmark")
    print(f"Backend: {BASE}")
    print(f"Started: {time.strftime('%Y-%m-%d %H:%M:%S')}")

    results = []
    for label, dataset, layer, year, bbox, limit in SCENARIOS:
        r = run_scenario(label, dataset, layer, year, bbox, limit)
        if r:
            results.append(r)

    # --- Multi-year parallel test ---
    print(f"\n{'═'*60}")
    print("PARALLEL MULTI-YEAR TEST  (GFW global, 2018–2022 = 5 jobs)")
    print(f"{'═'*60}")
    import threading
    YEARS = [2018, 2019, 2020, 2021, 2022]
    BBOX  = (-180, 180, -90, 90)
    year_results = {}

    def fetch_year(y):
        t0 = time.perf_counter()
        jid = submit("gfw_clean", "Cephalopoda", y, BBOX, 2_000_000)
        status, polls = poll(jid)
        arrow = fetch_result(jid) if status == "SUCCEEDED" else b""
        year_results[y] = {
            "latency_s": round(time.perf_counter() - t0, 2),
            "rows": len(ipc.open_stream(pa.BufferReader(arrow)).read_all()) if arrow else 0,
            "arrow_kb": round(len(arrow) / 1024, 1),
        }

    t_parallel_start = time.perf_counter()
    threads = [threading.Thread(target=fetch_year, args=(y,)) for y in YEARS]
    for t in threads: t.start()
    for t in threads: t.join()
    t_parallel_total = time.perf_counter() - t_parallel_start

    for y in YEARS:
        r = year_results[y]
        print(f"  {y}: {r['rows']:>9,} rows  {r['arrow_kb']:>8,.1f} KB  {r['latency_s']:.2f} s")
    print(f"\n  Wall-clock total (all 5 years in parallel): {t_parallel_total:.2f} s")
    avg_serial = sum(year_results[y]["latency_s"] for y in YEARS) / len(YEARS)
    print(f"  Average per-year latency:                   {avg_serial:.2f} s")
    print(f"  Estimated serial total:                    ~{sum(year_results[y]['latency_s'] for y in YEARS):.2f} s")

    print(f"\n{'═'*60}")
    print("SUMMARY")
    print(f"{'═'*60}")
    print(f"{'Scenario':<30} {'Rows':>9} {'Arrow KB':>10} {'JSON KB':>10} {'Ratio':>7} {'Latency s':>10}")
    print(f"{'─'*30} {'─'*9} {'─'*10} {'─'*10} {'─'*7} {'─'*10}")
    for r in results:
        print(f"{r['label']:<30} {r['rows']:>9,} {r['arrow_kb']:>10,.1f} "
              f"{r['json_kb']:>10,.1f} {r['arrow_json_ratio']:>6.1f}× {r['total_s']:>9.2f}s")

    with open("/tmp/benchmark_results.json", "w") as f:
        json.dump(results, f, indent=2)
    print(f"\nFull results saved to /tmp/benchmark_results.json")


if __name__ == "__main__":
    main()
