"""Microbenchmark for SQLite WAL snapshot capture and restore latency."""

from __future__ import annotations

import argparse
import json
import math
import sqlite3
import statistics
import sys
import tempfile
import time
from dataclasses import asdict, dataclass
from pathlib import Path

from veritwin.core.snapshot import SQLiteSnapshotStore


@dataclass(frozen=True, slots=True)
class LatencySummary:
    """Measured latency statistics in milliseconds for snapshot restore runs."""

    rows: int
    iterations: int
    warmup: int
    blob_size_bytes: int
    capture_ms: float
    min_ms: float
    p50_ms: float
    p95_ms: float
    p99_ms: float
    max_ms: float
    mean_ms: float


def _percentile(sorted_values: list[float], pct: float) -> float:
    if not sorted_values:
        raise ValueError("Cannot compute percentile of an empty sample.")
    rank = (pct / 100.0) * (len(sorted_values) - 1)
    lower = math.floor(rank)
    upper = math.ceil(rank)
    if lower == upper:
        return sorted_values[lower]
    fraction = rank - lower
    return sorted_values[lower] + (sorted_values[upper] - sorted_values[lower]) * fraction


def _seed_fixture(conn: sqlite3.Connection, total_rows: int) -> tuple[int, int]:
    """Seed a realistic relational fixture totaling `total_rows` rows across two tables."""
    if total_rows < 2:
        raise ValueError("total_rows must be at least 2.")

    customer_count = max(1, total_rows // 5)
    charge_count = total_rows - customer_count

    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS bench_customers (
            id TEXT PRIMARY KEY,
            email TEXT NOT NULL UNIQUE,
            name TEXT NOT NULL,
            currency TEXT NOT NULL,
            balance_cents INTEGER NOT NULL,
            created_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS bench_charges (
            id TEXT PRIMARY KEY,
            customer_id TEXT NOT NULL REFERENCES bench_customers(id),
            amount_cents INTEGER NOT NULL,
            amount_refunded_cents INTEGER NOT NULL,
            status TEXT NOT NULL,
            metadata_json TEXT NOT NULL,
            created_at INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_bench_charges_customer
            ON bench_charges(customer_id);
        """
    )

    base_ts = 1_760_000_000
    customers = [
        (
            f"cus_{i:06d}",
            f"customer{i}@example.com",
            f"Customer {i}",
            "usd",
            10_000 + (i * 17) % 50_000,
            base_ts + i,
        )
        for i in range(customer_count)
    ]
    charges = [
        (
            f"ch_{i:06d}",
            f"cus_{i % customer_count:06d}",
            2_500 + (i * 31) % 25_000,
            0,
            "succeeded",
            f'{{"order_id":"ord_{i:06d}","tier":"pro","region":"us-east"}}',
            base_ts + customer_count + i,
        )
        for i in range(charge_count)
    ]

    conn.executemany(
        """
        INSERT INTO bench_customers (id, email, name, currency, balance_cents, created_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        customers,
    )
    conn.executemany(
        """
        INSERT INTO bench_charges (
            id, customer_id, amount_cents, amount_refunded_cents,
            status, metadata_json, created_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        charges,
    )
    conn.commit()
    return customer_count, charge_count


def _mutate_live_state(conn: sqlite3.Connection, step: int) -> None:
    """Apply realistic WAL mutations before measuring restore latency."""
    conn.execute(
        "UPDATE bench_charges SET amount_refunded_cents = 500, status = 'refunded' "
        "WHERE id IN ('ch_000000', 'ch_000001', 'ch_000002', 'ch_000003', 'ch_000004')"
    )
    conn.execute(
        "INSERT INTO bench_charges "
        "(id, customer_id, amount_cents, amount_refunded_cents, status, metadata_json, created_at) "
        "VALUES (?, 'cus_000000', 4200, 0, 'succeeded', '{\"mutated\":true}', ?)",
        (f"ch_mut_{step:06d}", 1_770_000_000 + step),
    )
    conn.commit()


def run_benchmark(
    *,
    rows: int = 1000,
    iterations: int = 100,
    warmup: int = 5,
) -> LatencySummary:
    """Run the snapshot restore latency microbenchmark and return summary statistics."""
    if iterations < 1:
        raise ValueError("iterations must be >= 1.")
    if warmup < 0:
        raise ValueError("warmup must be >= 0.")

    with tempfile.TemporaryDirectory(prefix="veritwin-bench-") as tmp_dir:
        root = Path(tmp_dir)
        db_path = root / "world.sqlite3"
        store_dir = root / "snapshots"

        with SQLiteSnapshotStore(db_path, store_dir) as store:
            _, charge_count = _seed_fixture(store.connection, rows)

            t0 = time.perf_counter_ns()
            base_handle = store.snapshot("bench-base")
            capture_ms = (time.perf_counter_ns() - t0) / 1_000_000.0

            for idx in range(warmup):
                _mutate_live_state(store.connection, idx)
                store.restore(base_handle.snapshot_id)

            samples: list[float] = []
            for idx in range(iterations):
                _mutate_live_state(store.connection, warmup + idx)
                elapsed_ms = store.restore(base_handle.snapshot_id)
                samples.append(elapsed_ms)

            # Confirm final restored database matches original seeded row count.
            restored_charges = int(
                store.connection.execute("SELECT COUNT(*) FROM bench_charges").fetchone()[0]
            )
            if restored_charges != charge_count:
                raise RuntimeError(
                    f"Restore verification failed: expected {charge_count} charges, "
                    f"found {restored_charges}."
                )

    sorted_samples = sorted(samples)
    return LatencySummary(
        rows=rows,
        iterations=iterations,
        warmup=warmup,
        blob_size_bytes=base_handle.size_bytes,
        capture_ms=capture_ms,
        min_ms=sorted_samples[0],
        p50_ms=_percentile(sorted_samples, 50.0),
        p95_ms=_percentile(sorted_samples, 95.0),
        p99_ms=_percentile(sorted_samples, 99.0),
        max_ms=sorted_samples[-1],
        mean_ms=statistics.fmean(sorted_samples),
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Measure SQLite WAL snapshot restore latency on a multi-table fixture."
    )
    parser.add_argument("--rows", type=int, default=1000, help="Total fixture rows (default: 1000)")
    parser.add_argument(
        "--iterations",
        type=int,
        default=100,
        help="Measured restore iterations (default: 100)",
    )
    parser.add_argument(
        "--warmup",
        type=int,
        default=5,
        help="Warmup restore iterations (default: 5)",
    )
    parser.add_argument(
        "--assert-p95-ms",
        type=float,
        default=None,
        help="Fail with non-zero exit code if measured P95 restore latency exceeds this ms budget.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit benchmark metrics as JSON.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    summary = run_benchmark(rows=args.rows, iterations=args.iterations, warmup=args.warmup)

    if args.json:
        print(json.dumps(asdict(summary), indent=2))
    else:
        print(
            f"VeriTwin Snapshot Benchmark ({summary.rows} rows, "
            f"{summary.blob_size_bytes / 1024:.1f} KiB blob, {summary.iterations} restores)"
        )
        print(f"  Capture : {summary.capture_ms:.3f} ms")
        print(
            f"  Restore : P50={summary.p50_ms:.3f} ms | P95={summary.p95_ms:.3f} ms | "
            f"P99={summary.p99_ms:.3f} ms"
        )
        print(
            f"  Range   : min={summary.min_ms:.3f} ms | mean={summary.mean_ms:.3f} ms | "
            f"max={summary.max_ms:.3f} ms"
        )

    if args.assert_p95_ms is not None and summary.p95_ms > args.assert_p95_ms:
        print(
            f"FAIL: P95 restore latency {summary.p95_ms:.3f} ms exceeded "
            f"budget {args.assert_p95_ms:.3f} ms.",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
