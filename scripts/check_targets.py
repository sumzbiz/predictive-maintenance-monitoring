#!/usr/bin/env python3
"""Verify the PMIMS stack is healthy (used by `make status`).

Checks, in order:
  1. Every Prometheus scrape target is UP.
  2. Every normalised pmims:* recording rule has data for every expected host.
  3. Grafana is healthy, both data sources work, and every provisioned dashboard loads and
     every Prometheus query in it returns data.

Exit code 0 = all good, 1 = something failed. Standard library only.
Grafana credentials are read from .env (never printed).
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import io
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

RECORDING_RULES = [
    "pmims:cpu_utilisation:ratio",
    "pmims:memory_utilisation:ratio",
    "pmims:disk_utilisation:ratio",
    "pmims:app_up",
    "pmims:http_requests:rate1m",
    "pmims:http_error_ratio:rate1m",
    "pmims:http_latency_p95:seconds",
]
OK, FAIL, WAIT = "\033[32mOK  \033[0m", "\033[31mFAIL\033[0m", "\033[33m--  \033[0m"
# Series that may legitimately be empty, and why.
EVENT_METRICS = {
    "ALERTS": "empty until an alert fires",
    "pmims_remediation_actions_total": "empty until an alert fires",
    "pmims_ml_drift": "empty until a model trained with the drift guard is loaded",
    "cliens:upstream_failure_ratio": "empty until the site calls another service",
    "cls_upstream_request_duration_seconds_bucket": "empty until the site calls another service",
}


def load_env(path: Path) -> dict[str, str]:
    env: dict[str, str] = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, _, value = line.partition("=")
                env[key.strip()] = value.strip()
    return env


def get_json(url: str, auth: tuple[str, str] | None = None, timeout: float = 10) -> dict:
    request = urllib.request.Request(url)  # noqa: S310 - local http URLs given by the operator
    if auth:
        token = base64.b64encode(f"{auth[0]}:{auth[1]}".encode()).decode()
        request.add_header("Authorization", f"Basic {token}")
    with urllib.request.urlopen(request, timeout=timeout) as resp:  # noqa: S310
        return json.loads(resp.read())


def wait_for(url: str, seconds: int) -> bool:
    deadline = time.time() + seconds
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=3):  # noqa: S310
                return True
        except (urllib.error.URLError, ConnectionError, TimeoutError):
            time.sleep(3)
    return False


def prom_query(prom: str, expr: str) -> list[dict]:
    url = f"{prom}/api/v1/query?" + urllib.parse.urlencode({"query": expr})
    return get_json(url)["data"]["result"]


def check_targets(prom: str) -> bool:
    print("\n== Prometheus scrape targets ==")
    targets = get_json(f"{prom}/api/v1/targets?state=active")["data"]["activeTargets"]
    all_up = True
    for t in sorted(targets, key=lambda t: (t["labels"]["job"], t["labels"]["instance"])):
        up = t["health"] == "up"
        all_up &= up
        error = "" if up else f"  ({t.get('lastError', '')})"
        print(f"  {OK if up else FAIL} {t['labels']['job']:<20} {t['labels']['instance']}{error}")
    if not targets:
        print(f"  {FAIL} no active targets")
    return all_up and bool(targets)


def check_recording_rules(prom: str, hosts: list[str]) -> bool:
    print("\n== Normalised per-host series (recording rules) ==")
    good = True
    for rule in RECORDING_RULES:
        result = prom_query(prom, rule)
        values = {r["metric"].get("host"): float(r["value"][1]) for r in result}
        missing = [h for h in hosts if h not in values]
        good &= not missing
        shown = ", ".join(f"{h}={values[h]:.3f}" for h in hosts if h in values)
        extra = f"  missing: {missing}" if missing else ""
        print(f"  {OK if not missing else FAIL} {rule:<34} {shown}{extra}")
    return good


def check_grafana(grafana: str, prom: str, auth: tuple[str, str]) -> bool:
    print("\n== Grafana ==")
    good = True
    health = get_json(f"{grafana}/api/health")
    db_ok = health.get("database") == "ok"
    good &= db_ok
    print(f"  {OK if db_ok else FAIL} server health (version {health.get('version')})")

    for uid in ("prometheus", "loki"):
        try:
            res = get_json(f"{grafana}/api/datasources/uid/{uid}/health", auth)
            ds_ok = res.get("status") == "OK"
        except urllib.error.HTTPError as exc:
            ds_ok, res = False, {"message": f"HTTP {exc.code}"}
        good &= ds_ok
        print(f"  {OK if ds_ok else FAIL} datasource {uid}: {res.get('message', '')[:70]}")

    boards = get_json(f"{grafana}/api/search?type=dash-db", auth)
    if not boards:
        print(f"  {FAIL} no dashboards provisioned")
        return False
    for board in boards:
        dash = get_json(f"{grafana}/api/dashboards/uid/{board['uid']}", auth)["dashboard"]
        panels = dash.get("panels", [])
        print(f"  {OK} dashboard '{dash['title']}' loads ({len(panels)} panels)")
        # Every Prometheus query in the dashboard must return data ($host -> all hosts).
        for panel in panels:
            for tgt in panel.get("targets", []):
                if tgt.get("datasource", {}).get("type") != "prometheus":
                    continue
                expr = tgt["expr"].replace('=~"$host"', '=~".+"')
                has_data = bool(prom_query(prom, expr))
                why = next((w for m, w in EVENT_METRICS.items() if m in expr), None)
                if not has_data and why:
                    print(f"      {WAIT} panel '{panel['title']}' ({why})")
                    continue
                good &= has_data
                print(f"      {OK if has_data else FAIL} panel '{panel['title']}'")
    return good


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--prometheus", default="http://localhost:9090")
    parser.add_argument("--grafana", default="http://localhost:3000")
    parser.add_argument("--hosts", default="cliens,cliens-local")
    parser.add_argument("--env-file", default=".env")
    parser.add_argument("--wait", type=int, default=120, help="seconds to wait for services")
    parser.add_argument(
        "--retry",
        type=int,
        default=0,
        help="keep re-running the checks for up to N seconds until they pass "
        "(useful right after start-up, when rate() series need ~1 min of data)",
    )
    args = parser.parse_args()

    env = load_env(Path(args.env_file))
    auth = (env.get("GRAFANA_ADMIN_USER", "admin"), env.get("GRAFANA_ADMIN_PASSWORD", ""))
    hosts = [h for h in args.hosts.split(",") if h]

    for name, url in (
        ("Prometheus", f"{args.prometheus}/-/ready"),
        ("Grafana", f"{args.grafana}/api/health"),
    ):
        if not wait_for(url, args.wait):
            print(f"{FAIL} {name} not reachable at {url}")
            return 1

    def run_all() -> bool:
        try:
            results = [
                check_targets(args.prometheus),
                check_recording_rules(args.prometheus, hosts),
                check_grafana(args.grafana, args.prometheus, auth),
            ]
        except (urllib.error.URLError, ConnectionError, TimeoutError, KeyError, ValueError) as exc:
            # A service restarting mid-check counts as a failed attempt, not a crash.
            print(f"  {FAIL} check aborted: {exc!r}")
            return False
        return all(results)

    # Retry loop: each attempt's report is buffered, and only the last one is printed,
    # so the output stays readable.
    deadline = time.time() + args.retry
    attempt = 1
    while True:
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            passed = run_all()
        if passed or time.time() >= deadline:
            break
        print(f"attempt {attempt}: not all checks pass yet, retrying in 10 s ...", flush=True)
        attempt += 1
        time.sleep(10)
    print(buffer.getvalue(), end="")
    print("\nRESULT:", "ALL CHECKS PASSED" if passed else "SOME CHECKS FAILED")
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
