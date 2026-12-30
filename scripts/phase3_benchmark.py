"""Safe synthetic SQLite ingestion/query/concurrency benchmark.

The benchmark writes only temporary synthetic data and never invokes SMTP,
scraping, or AI providers. It measures database throughput, not end-to-end API
or AI processing capacity.
"""

from __future__ import annotations

import json
import sqlite3
import tempfile
import time
import tracemalloc
from contextlib import closing
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path


def benchmark_case(root: Path, lead_count: int, workers: int) -> dict:
    path = root / f"synthetic-{lead_count}-{workers}.sqlite3"
    with closing(sqlite3.connect(path, timeout=30)) as connection:
        with connection:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("PRAGMA busy_timeout=30000")
            connection.execute("CREATE TABLE leads (id INTEGER PRIMARY KEY, email TEXT NOT NULL, status TEXT NOT NULL)")
            connection.execute("CREATE INDEX ix_leads_status_id ON leads(status, id)")

    tracemalloc.start()
    started = time.perf_counter()
    with closing(sqlite3.connect(path, timeout=30)) as connection:
        for offset in range(0, lead_count, 500):
            batch = [
                (index, f"synthetic-{index}@example.invalid", "pending")
                for index in range(offset + 1, min(offset + 501, lead_count + 1))
            ]
            connection.executemany("INSERT INTO leads VALUES (?, ?, ?)", batch)
        connection.commit()
    insert_seconds = time.perf_counter() - started
    _, peak_bytes = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    query_started = time.perf_counter()
    with closing(sqlite3.connect(path, timeout=30)) as connection:
        query_rows = connection.execute(
            "SELECT id, email FROM leads WHERE status = 'pending' ORDER BY id LIMIT 1000"
        ).fetchall()
    query_ms = (time.perf_counter() - query_started) * 1000

    errors: list[str] = []

    def worker(worker_id: int) -> int:
        start_id = (lead_count * worker_id) // workers + 1
        end_id = (lead_count * (worker_id + 1)) // workers
        updated = 0
        connection = sqlite3.connect(path, timeout=30)
        try:
            connection.execute("PRAGMA busy_timeout=30000")
            for first in range(start_id, end_id + 1, 100):
                last = min(first + 99, end_id)
                with connection:
                    cursor = connection.execute(
                        "UPDATE leads SET status='processed' WHERE id BETWEEN ? AND ? AND status='pending'",
                        (first, last),
                    )
                    updated += cursor.rowcount
            return updated
        except Exception as exc:  # surfaced as benchmark evidence
            errors.append(f"worker {worker_id}: {type(exc).__name__}: {exc}")
            return 0
        finally:
            connection.close()

    process_started = time.perf_counter()
    with ThreadPoolExecutor(max_workers=workers) as pool:
        processed = sum(pool.map(worker, range(workers)))
    process_seconds = time.perf_counter() - process_started

    with closing(sqlite3.connect(path, timeout=30)) as connection:
        final_count = connection.execute("SELECT COUNT(*) FROM leads WHERE status='processed'").fetchone()[0]
        total_count = connection.execute("SELECT COUNT(*) FROM leads").fetchone()[0]

    return {
        "leads": lead_count,
        "workers": workers,
        "insert_seconds": round(insert_seconds, 4),
        "insert_leads_per_second": round(lead_count / max(insert_seconds, 1e-9), 2),
        "indexed_query_1000_rows_ms": round(query_ms, 3),
        "process_seconds": round(process_seconds, 4),
        "process_leads_per_second": round(processed / max(process_seconds, 1e-9), 2),
        "peak_python_memory_mib": round(peak_bytes / (1024 * 1024), 3),
        "query_rows": len(query_rows),
        "total_rows": total_count,
        "processed_rows": processed,
        "duplicate_or_missed_rows": lead_count - final_count,
        "errors": errors,
    }


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="leadpilot-phase3-benchmark-") as directory:
        root = Path(directory)
        results = [
            benchmark_case(root, lead_count, workers)
            for lead_count in (1000, 5000, 10000)
            for workers in (10, 20)
        ]
    print(json.dumps({"scope": "synthetic SQLite database workload only", "results": results}, indent=2))


if __name__ == "__main__":
    main()
