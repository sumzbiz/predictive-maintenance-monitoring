# PMIMS Control Room: a plain-English, visual page of the live system + test buttons.
# Built on the Docker CLI image like the chaos runner (chaos/Dockerfile), because the test
# buttons start the same chaos tool (chaos/run.py), which drives the CLIENS copy's
# containers through Docker (never the live site).
FROM docker:29-cli

# Pull Alpine security fixes newer than the base image. SECURITY_REFRESH changes every day in
# CI (--build-arg SECURITY_REFRESH=<date>) so the build cache cannot freeze old packages.
# Alpine's python3 tracks the distro release; pinning its revision breaks every Alpine update.
# The buildx/compose plugins are not needed here: removed to keep the image small.
ARG SECURITY_REFRESH=manual
# hadolint ignore=DL3018
RUN echo "security refresh: $SECURITY_REFRESH" \
    && apk upgrade --no-cache \
    && apk add --no-cache python3 \
    && rm -rf /usr/local/libexec/docker/cli-plugins

WORKDIR /app
COPY requirements.txt .
# pip is only needed to install: removed afterwards (its vendored urllib3 / msgpack copies
# would otherwise sit in the image unused and show up in the Trivy scan).
RUN python3 -m venv /venv \
    && /venv/bin/pip install --no-cache-dir -r requirements.txt \
    && /venv/bin/python -m pip uninstall -y pip
COPY control_room/ control_room/

ENV PATH=/venv/bin:$PATH \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    WORKDIR=/work

EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s \
  CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=4)"
# Root is required for the Docker socket (see docker-compose.yml). The page itself is
# read-only; the only write is starting/stopping the fixed test scenarios on the CLIENS copy.
CMD ["uvicorn", "control_room.main:app", "--host", "0.0.0.0", "--port", "8000"]
