"""PMIMS load generator.

Sends a realistic, *varying* stream of requests to every target so the metrics are not flat:
    rate(t) = BASE_RPS * (1 + AMPLITUDE * sin(2*pi*t / PERIOD)) * random noise
A slowly varying sine wave imitates the daily traffic cycle (compressed to PERIOD seconds), and
the noise imitates real users. Only the Python standard library is used.
"""

from __future__ import annotations

import math
import os
import random
import threading
import time
import urllib.error
import urllib.request

TARGETS = [t.strip() for t in os.getenv("TARGETS", "http://localhost:8000").split(",") if t.strip()]
BASE_RPS = float(os.getenv("BASE_RPS", "5"))
AMPLITUDE = float(os.getenv("AMPLITUDE", "0.5"))  # +/- 50 % around the base rate
PERIOD_SECONDS = float(os.getenv("PERIOD_SECONDS", "1800"))  # one "day" = 30 minutes
PATHS = ["/api/items", "/api/items", "/api/items", "/"]  # weighted: mostly API calls


def current_rate(elapsed: float, rng: random.Random) -> float:
    """Requests per second at a given moment (never below 0.2 rps)."""
    wave = 1 + AMPLITUDE * math.sin(2 * math.pi * elapsed / PERIOD_SECONDS)
    noise = rng.uniform(0.8, 1.2)
    return max(0.2, BASE_RPS * wave * noise)


def hit(url: str) -> None:
    try:
        with urllib.request.urlopen(url, timeout=5):  # noqa: S310 - fixed http targets
            pass
    except (urllib.error.URLError, TimeoutError, ConnectionError):
        pass  # errors are expected during chaos experiments; the app metrics record them


def drive(target: str, seed: int) -> None:
    """One thread per target: sleep for an exponential gap (Poisson arrivals), then request."""
    rng = random.Random(seed)  # noqa: S311 - simulation, not crypto
    start = time.monotonic()
    while True:
        rate = current_rate(time.monotonic() - start, rng)
        time.sleep(rng.expovariate(rate))
        hit(target + rng.choice(PATHS))


def main() -> None:
    print(f"loadgen: targets={TARGETS} base_rps={BASE_RPS} period={PERIOD_SECONDS}s", flush=True)
    threads = [
        threading.Thread(target=drive, args=(t, i), daemon=True) for i, t in enumerate(TARGETS)
    ]
    for th in threads:
        th.start()
    for th in threads:
        th.join()


if __name__ == "__main__":
    main()
