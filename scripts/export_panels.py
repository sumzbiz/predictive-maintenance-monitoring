#!/usr/bin/env python3
"""Export an incident as a static "Grafana-style" panel image (for RESULTS.md and the report).

Queries Prometheus for one host and a time window and draws, on a shared time axis:
  1. the resource utilisation (CPU, memory, disk) with the 95 % critical line
  2. the ML failure risk (P of any failure within 30 min) with the 0.5 alert threshold
  3. the time-to-exhaustion forecast (minutes, capped)
and shades when PREDICTIVE alerts (orange) and REACTIVE alerts (red) were firing, plus the
chaos start / failure moments from a labels file.

  python scripts/export_panels.py --host cliens-local --start 2026-12-02T02:05:00Z \
      --end 2026-12-02T02:30:00Z --labels data/labels/e2e_events.jsonl --out docs/img/e2e_copy.png
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
import urllib.parse
import urllib.request
from pathlib import Path

import matplotlib

matplotlib.use("Agg")  # no display needed
import matplotlib.dates as mdates  # noqa: E402
import matplotlib.pyplot as plt  # noqa: E402

UTC = dt.timezone.utc  # noqa: UP017 - keep the same idiom as the host-side scripts


def parse_time(value: str) -> float:
    return dt.datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def query_range(prom: str, expr: str, start: float, end: float, step: int = 15) -> list[dict]:
    params = urllib.parse.urlencode({"query": expr, "start": start, "end": end, "step": step})
    with urllib.request.urlopen(f"{prom}/api/v1/query_range?{params}", timeout=30) as r:  # noqa: S310
        return json.loads(r.read())["data"]["result"]


def series(result: list[dict]):
    for s in result:
        xs = [dt.datetime.fromtimestamp(float(t), UTC) for t, _ in s["values"]]
        ys = [float(v) for _, v in s["values"]]
        yield s["metric"], xs, ys


def spans(result: list[dict], step: int = 15):
    """Continuous intervals during which an ALERTS series existed."""
    for s in result:
        stamps = [float(t) for t, _ in s["values"]]
        begin = prev = stamps[0]
        for t in stamps[1:] + [None]:
            if t is None or t - prev > 2 * step:
                yield s["metric"], begin, prev
                if t is not None:
                    begin = t
            if t is not None:
                prev = t


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Export an incident as a panel image")
    p.add_argument("--prometheus", default="http://localhost:9090")
    p.add_argument("--host", required=True)
    p.add_argument("--start", required=True)
    p.add_argument("--end", required=True)
    p.add_argument("--labels", type=Path, help="JSON-lines chaos events (start / failure lines)")
    p.add_argument("--title", default="")
    p.add_argument("--out", type=Path, required=True)
    a = p.parse_args(argv)
    start, end, host = parse_time(a.start), parse_time(a.end), a.host
    q = lambda e: query_range(a.prometheus, e, start, end)  # noqa: E731

    fig, axes = plt.subplots(3, 1, figsize=(11, 8), sharex=True)
    ax_util, ax_risk, ax_tte = axes
    for name, color in (("cpu", "tab:blue"), ("memory", "tab:purple"), ("disk", "tab:green")):
        for _, xs, ys in series(q(f'pmims:{name}_utilisation:ratio{{host="{host}"}}')):
            ax_util.plot(xs, ys, label=name, color=color)
    ax_util.axhline(0.95, color="red", ls="--", lw=1, label="critical 95 %")
    ax_util.set_ylabel("utilisation")
    ax_util.set_ylim(0, 1.05)

    for _, xs, ys in series(q(f'pmims_failure_probability{{host="{host}", failure_type="any"}}')):
        ax_risk.plot(xs, ys, color="tab:orange", label="P(failure within 30 min)")
    ax_risk.axhline(0.5, color="black", ls="--", lw=1, label="alert threshold")
    ax_risk.set_ylabel("failure risk")
    ax_risk.set_ylim(0, 1.05)

    for metric, xs, ys in series(q(f'pmims_time_to_exhaustion_hours{{host="{host}"}}')):
        ax_tte.plot(xs, [min(y * 60, 120) for y in ys], label=f"{metric.get('resource')} (min)")
    ax_tte.axhline(60, color="black", ls="--", lw=1, label="alert: < 60 min")
    ax_tte.set_ylabel("time to 95 % (min, ≤120)")
    ax_tte.set_ylim(0, 125)

    seen = set()
    for metric, b, e in spans(q(f'ALERTS{{alertstate="firing", host="{host}"}}')):
        kind = metric.get("kind", "")
        color = {"predictive": "orange", "reactive": "red"}.get(kind)
        if not color:
            continue
        label = f"{kind} alert firing" if kind not in seen else None
        seen.add(kind)
        for ax in axes:
            ax.axvspan(
                dt.datetime.fromtimestamp(b, UTC),
                dt.datetime.fromtimestamp(e + 15, UTC),
                color=color,
                alpha=0.15,
                label=label if ax is ax_util else None,
            )

    if a.labels and a.labels.exists():
        for line in a.labels.read_text(encoding="utf-8").splitlines():
            ev = json.loads(line)
            if ev["host"] != host or not start <= ev["ts"] <= end:
                continue
            if ev["event"] in ("start", "failure"):
                style = {"start": ("grey", "fault start"), "failure": ("red", "FAILURE")}
                color, text = style[ev["event"]]
                for ax in axes:
                    ax.axvline(dt.datetime.fromtimestamp(ev["ts"], UTC), color=color, lw=1.5)
                ax_util.text(
                    dt.datetime.fromtimestamp(ev["ts"], UTC), 1.0, f" {text}", color=color, va="top"
                )

    for ax in axes:
        ax.legend(loc="upper left", fontsize=8)
        ax.grid(alpha=0.3)
    ax_tte.xaxis.set_major_formatter(mdates.DateFormatter("%H:%M", tz=UTC))
    ax_tte.set_xlabel("time (UTC)")
    fig.suptitle(a.title or f"PMIMS incident on {host}")
    fig.tight_layout()
    a.out.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(a.out, dpi=110)
    print(f"wrote {a.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
