# PMIMS sample app image.
#   default target "app": the production image (no chaos tools)
#   target "lab":         + stress-ng, used only by docker-compose.local.yml, where the app
#                         container IS the simulated host and chaos runs inside it.
FROM python:3.12-slim-bookworm AS base

# Pull Debian security fixes newer than the base image (Trivy CI gate: e.g. linux-pam
# CVE-2025-6020 was fixed in 1.5.2-6+deb12u3 before the python base image was rebuilt).
# SECURITY_REFRESH changes every day in CI and deploy (--build-arg SECURITY_REFRESH=<date>):
# otherwise the build cache replays an old layer and freezes yesterday's packages.
ARG SECURITY_REFRESH=manual
RUN echo "security refresh: $SECURITY_REFRESH" \
    && apt-get update \
    && apt-get upgrade -y --no-install-recommends \
    && rm -rf /var/lib/apt/lists/*

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# Install dependencies first so this layer is cached when only the code changes.
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY sample_app/ sample_app/

# Never run as root inside the container.
RUN useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin app
USER 10001

EXPOSE 8000
HEALTHCHECK --interval=15s --timeout=3s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=2)"]

CMD ["uvicorn", "sample_app.main:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]

# ---------------------------------------------------------------------------
# Local chaos lab: the same image plus stress-ng (CPU-spike scenario).
# ---------------------------------------------------------------------------
FROM base AS lab
USER root
# The Debian stable package is fine for a lab tool; pinning its exact revision would break
# the build on every Debian security update.
# hadolint ignore=DL3008
RUN apt-get update \
    && apt-get install -y --no-install-recommends stress-ng \
    && rm -rf /var/lib/apt/lists/*
USER 10001

# ---------------------------------------------------------------------------
# Production image = base (last stage, so it is what a plain `docker build` produces).
# ---------------------------------------------------------------------------
FROM base AS app
