#!/usr/bin/env python3
"""Export the normalised per-host metrics from Prometheus into a CSV dataset.

One row per (timestamp, host) every --step seconds, one column per pmims:* series:

  timestamp, time, host, cpu, memory, disk, oom_events, app_up, req_rate, error_ratio, latency_p95

The labels are NOT mixed in here: they stay in data/labels/cliens_events.jsonl and the ML
pipeline joins them (so the label definition, e.g. the prediction horizon, can change without
re-exporting). By default the time range covers every labelled episode plus some margin, and
only the CLIENS hosts are exported (--hosts).

  python3 chaos/export_dataset.py                       # range from the labels file
  python3 chaos/export_dataset.py --since-days 7        # the last week (make retrain)
  python3 chaos/export_dataset.py --start 2026-11-24T10:00:00Z --end 2026-11-24T13:00:00Z

Standard library only.
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

UTC = dt.UTC

REPO = Path(__file__).resolve().parent.parent
FEATURES = {
    "cpu": "pmims:cpu_utilisation:ratio",
    "memory": "pmims:memory_utilisation:ratio",
    "disk": "pmims:disk_utilisation:ratio",
    "oom_events": "pmims:oom_events:increase1m",
    "app_up": "pmims:app_up",
    "req_rate": "pmims:http_requests:rate1m",
    "error_ratio": "pmims:http_error_ratio:rate1m",
    "latency_p95": "pmims:http_latency_p95:seconds",
}
CHUNK_S = 6 * 3600  # Prometheus allows at most 11 000 points per series per query


def parse_time(value: str) -> float:
    """Epoch seconds or ISO-8601 (a trailing Z is accepted)."""
    try:
        return float(value)
    except ValueError:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return parsed.timestamp()


def label_range(labels_path: Path, before_s: float = 1800, after_s: float = 600):
    """(start, end) covering all labelled events, or None if there are none."""
    if not labels_path.exists():
        return None
    stamps = [
        json.loads(line)["ts"]
        for line in labels_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    if not stamps:
        return None
    return min(stamps) - before_s, min(max(stamps) + after_s, time.time())


def query_range(prom: str, expr: str, start: float, end: float, step: int) -> list[dict]:
    params = urllib.parse.urlencode({"query": expr, "start": start, "end": end, "step": step})
    with urllib.request.urlopen(f"{prom}/api/v1/query_range?{params}", timeout=60) as resp:  # noqa: S310
        body = json.loads(resp.read())
    if body.get("status") != "success":
        raise RuntimeError(f"query failed: {body}")
    return body["data"]["result"]


def collect(
    prom: str, start: float, end: float, step: int, fetch=query_range, hosts: str = ".+"
) -> dict:
    """{(timestamp, host): {feature: value}} for every feature, fetched in chunks.

    `hosts` is a regex on the host label: older series of hosts that no longer exist (the
    former lab, still in Prometheus until its retention drops them) are not exported."""
    start = start - start % step  # align so every series shares the same timestamps
    rows: dict[tuple[int, str], dict[str, float]] = {}
    chunk_start = start
    while chunk_start <= end:
        chunk_end = min(chunk_start + CHUNK_S, end)
        for column, expr in FEATURES.items():
            selected = f'{expr}{{host=~"{hosts}"}}'
            for series in fetch(prom, selected, chunk_start, chunk_end, step):
                host = series["metric"].get("host", "unknown")
                for ts, value in series["values"]:
                    rows.setdefault((int(float(ts)), host), {})[column] = float(value)
        chunk_start = chunk_end + step
    return rows


def write_csv(rows: dict, path: Path) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(["timestamp", "time", "host", *FEATURES])
        for ts, host in sorted(rows):
            values = rows[(ts, host)]
            iso = dt.datetime.fromtimestamp(ts, UTC).isoformat(timespec="seconds")
            writer.writerow([ts, iso, host, *(_fmt(values.get(c)) for c in FEATURES)])
    return len(rows)


def _fmt(value: float | None) -> str:
    if value is None or value != value:  # missing or NaN -> empty cell
        return ""
    return f"{value:.6g}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Export pmims:* metrics to CSV.")
    parser.add_argument("--prometheus", default="http://localhost:9090")
    parser.add_argument("--start", help="epoch or ISO-8601; default: from the labels file")
    parser.add_argument("--end", help="epoch or ISO-8601; default: from the labels file")
    parser.add_argument("--step", type=int, default=15, help="seconds (= scrape interval)")
    parser.add_argument("--since-days", type=float, help="export the last N days (ignores labels)")
    parser.add_argument("--hosts", default="cliens|cliens-local", help="regex on the host label")
    parser.add_argument("--env", default="cliens")
    parser.add_argument("--labels", type=Path, default=REPO / "data/labels/cliens_events.jsonl")
    parser.add_argument(
        "--out", type=Path, help="default: data/cliens/raw/metrics_<env>_<start>.csv"
    )
    args = parser.parse_args(argv)

    if args.since_days:
        end = time.time()
        start = end - args.since_days * 86400
    elif args.start and args.end:
        start, end = parse_time(args.start), parse_time(args.end)
    else:
        found = label_range(args.labels)
        if not found:
            print("No labels found; pass --start and --end.", file=sys.stderr)
            return 1
        start, end = found
    stamp = dt.datetime.fromtimestamp(start, UTC).strftime("%Y%m%dT%H%M")
    out = args.out or REPO / "data" / "cliens" / "raw" / f"metrics_{args.env}_{stamp}.csv"

    rows = collect(args.prometheus.rstrip("/"), start, end, args.step, hosts=args.hosts)
    if not rows:
        # e.g. a fresh Prometheus, or retention already dropped the range: keep what we have.
        print("Prometheus returned no rows for this range - nothing written.", file=sys.stderr)
        return 1
    out = keep_larger_dataset(out, len(rows))
    count = write_csv(rows, out)
    hosts = sorted({host for _, host in rows})
    hours = (end - start) / 3600
    print(f"Wrote {count} rows ({hours:.2f} h, hosts: {', '.join(hosts)}) to {out}")
    return 0


def keep_larger_dataset(out: Path, new_rows: int) -> Path:
    """Never replace a dataset with a smaller re-export of the same range.

    A re-export (weekly retrain) reuses the file name of the first export. If Prometheus no
    longer holds part of the range (retention, rebuilt server), the new export is smaller - it
    then goes to a separate file; training merges all metrics_*.csv and drops duplicates.
    """
    if not out.exists():
        return out
    with out.open(encoding="utf-8") as fh:
        existing_rows = max(sum(1 for _ in fh) - 1, 0)  # minus the header
    if new_rows >= existing_rows:
        return out
    stamp = dt.datetime.now(UTC).strftime("%Y%m%dT%H%M%S")
    return out.with_name(f"{out.stem}_reexport{stamp}{out.suffix}")


if __name__ == "__main__":
    sys.exit(main())
