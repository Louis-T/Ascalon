"""Fills a table, builds an index and searches it. Prints the measurements as JSON.

uv run python tests/load/load.py --rows 1000000 [--container ascalon-ascalon-1]
"""

import argparse
import json
import subprocess
import threading
import time

import httpx
import numpy as np

UNITS = {"B": 1, "KiB": 2**10, "MiB": 2**20, "GiB": 2**30, "TiB": 2**40}


class MemoryWatch(threading.Thread):
    """Remembers the highest memory use Docker reports for a container."""

    def __init__(self, container: str | None) -> None:
        super().__init__(daemon=True)
        self.container = container
        self.peak = 0.0

    def run(self) -> None:
        command = ["docker", "stats", "--no-stream", "--format", "{{.MemUsage}}"]
        while self.container:
            done = subprocess.run([*command, self.container], capture_output=True, text=True)
            used = done.stdout.split("/")[0].strip()
            unit = next((u for u in sorted(UNITS, key=len, reverse=True) if used.endswith(u)), None)
            if unit:
                self.peak = max(self.peak, float(used.removesuffix(unit)) * UNITS[unit])

    def take(self) -> float:
        peak, self.peak = self.peak, 0.0
        return round(peak / 2**30, 2)


def found(client: httpx.Client, table: str, query: list[float], **options: object) -> set[int]:
    body = {"query": query, "limit": 10, "select": ["id"]} | options
    response = client.post(f"{table}/search", json=body)
    response.raise_for_status()
    return {row["id"] for row in response.json()["rows"]}


def active(client: httpx.Client) -> bool:
    return any(j["status"] in ("queued", "running") for j in client.get("/jobs").json()["jobs"])


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rows", type=int, default=1_000_000)
    parser.add_argument("--dim", type=int, default=512)
    parser.add_argument("--batch", type=int, default=10_000)
    parser.add_argument("--url", default="http://127.0.0.1:8000")
    parser.add_argument("--container", help="Docker container whose memory is measured")
    parser.add_argument("--index", nargs="+", default=["ivf_pq"], help="types to build in turn")
    parser.add_argument("--keep", action="store_true", help="do not drop the table at the end")
    args = parser.parse_args()

    memory = MemoryWatch(args.container)
    memory.start()
    client = httpx.Client(base_url=args.url, timeout=600)
    table = "/tables/load_test"
    client.delete(table)
    spec = {"name": "load_test", "key": "id", "columns": {"id": "int64", "category": "int32"}}
    vectors = {"image": {"dim": args.dim, "metric": "cosine"}}
    client.post("/tables", json=spec | {"vectors": vectors}).raise_for_status()
    client.delete(f"{table}/indexes/image").raise_for_status()  # built below, to be timed

    # Like embeddings: groups of points that vary along few directions, not pure noise.
    random = np.random.default_rng(0)
    directions = random.normal(size=(24, args.dim)).astype(np.float32)
    centers = random.normal(size=(1000, 24)).astype(np.float32)

    def sample(count: int) -> list[list[float]]:
        points = centers[random.integers(0, len(centers), count)]
        points = points + 0.5 * random.normal(size=points.shape)
        noise = 0.05 * random.normal(size=(count, args.dim))
        return (points @ directions + noise).round(3).tolist()

    result: dict[str, object] = {"rows": args.rows, "dim": args.dim}
    sending = 0.0
    as_json = {"content-type": "application/json"}
    for first in range(0, args.rows, args.batch):
        count = min(args.batch, args.rows - first)
        rows = [
            {"id": first + i, "category": i % 100, "image": v} for i, v in enumerate(sample(count))
        ]
        body = json.dumps({"rows": rows})
        start = time.perf_counter()
        while True:
            response = client.post(f"{table}/rows", content=body, headers=as_json)
            if response.status_code != 429:
                break
            time.sleep(1)
        response.raise_for_status()
        sending += time.perf_counter() - start
    start = time.perf_counter()
    while client.get(table).json()["rows"] < args.rows:
        time.sleep(0.2)
    sending += time.perf_counter() - start
    result["rows_per_second"] = round(args.rows / sending)
    result["write_peak_gib"] = memory.take()

    queries = sample(100)
    exact = [found(client, table, query, exact=True) for query in queries[:10]]
    memory.take()
    for kind in args.index:
        start = time.perf_counter()
        job = client.put(f"{table}/indexes/image", json={"type": kind}).json()
        while job["status"] in ("queued", "running"):
            time.sleep(0.5)
            job = client.get(f"/jobs/{job['id']}").json()
        seconds = round(time.perf_counter() - start, 1)
        measured = {"build": job["error"] or job["status"], "build_seconds": seconds}
        measured["build_peak_gib"] = memory.take()
        while active(client):  # compaction or refresh would disturb the searches
            time.sleep(1)
        for refine in (1, 10, 50):
            times, recalls = [], []
            for position, query in enumerate(queries):
                start = time.perf_counter()
                near = found(client, table, query, refine_factor=refine)
                times.append((time.perf_counter() - start) * 1000)
                if position < len(exact):
                    recalls.append(len(near & exact[position]) / 10)
            p50, p95 = (round(float(np.percentile(times, p)), 1) for p in (50, 95))
            recall = round(float(np.mean(recalls)), 2)
            measured[f"refine_{refine}"] = {"p50_ms": p50, "p95_ms": p95, "recall": recall}
        result[kind] = measured
    print(json.dumps(result, indent=2))
    if not args.keep:
        client.delete(table)


if __name__ == "__main__":
    main()
