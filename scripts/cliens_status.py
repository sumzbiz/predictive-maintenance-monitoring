#!/usr/bin/env python3
"""`make cliens-status`: is PMIMS seeing CLIENS, and what does it predict for it?

Standard library only. Reads the local Prometheus (127.0.0.1:9090) and ML service (:8010).
"""

from __future__ import annotations

import json
import urllib.parse
import urllib.request

PROMETHEUS = "http://127.0.0.1:9090"
ML_SERVICE = "http://127.0.0.1:8010"


def get_json(url: str) -> object:
    with urllib.request.urlopen(url, timeout=10) as resp:  # noqa: S310 - fixed local URLs
        return json.load(resp)


def query(expr: str) -> list[dict]:
    url = f"{PROMETHEUS}/api/v1/query?" + urllib.parse.urlencode({"query": expr})
    return get_json(url)["data"]["result"]


def main() -> int:
    try:
        urllib.request.urlopen(f"{PROMETHEUS}/-/ready", timeout=5).close()  # noqa: S310
    except OSError:
        # Seen after Docker Desktop restarted (PC sleep): containers that bind-mount single
        # files from WSL failed to start, so nothing was watching the site (docs/CLIENS.md).
        print("Prometheus is not running, so nothing is watching CLIENS right now.")
        print("Restore it with:  make local-up && make cliens-up")
        return 1
    print("Scrape health (1 = up):")
    for r in sorted(query('up{job=~"cliens.*"}'), key=lambda r: r["metric"]["job"]):
        print(f"  {r['metric']['job']:24} {r['metric'].get('host', ''):13} {r['value'][1]}")

    print("Normalised signals:")
    for name in ("cpu_utilisation:ratio", "memory_utilisation:ratio", "disk_utilisation:ratio",
                 "app_up", "http_requests:rate1m", "http_latency_p95:seconds"):  # fmt: skip
        for r in query(f'pmims:{name}{{host=~"cliens.*"}}'):
            print(f"  {r['metric']['host']:13} {name:26} {float(r['value'][1]):.3f}")

    try:
        predictions = get_json(f"{ML_SERVICE}/predictions")
    except OSError as exc:
        print(f"ML service not reachable: {exc}")
        return 0
    print("Predictions:")
    for host, p in sorted(predictions.items()):
        if not host.startswith("cliens"):
            continue
        risk = p.get("failure_probability", {}).get("any")
        print(
            f"  {host:13} risk={risk if risk is None else round(risk, 3)} "
            f"likely={p.get('most_likely_failure')} anomaly={round(p.get('anomaly_score', 0), 3)} "
            f"drift={p.get('drift')}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
