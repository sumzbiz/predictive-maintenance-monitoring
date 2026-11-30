# PMIMS remediation service image.
FROM python:3.12-slim-bookworm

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

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY remediation_service/ remediation_service/

RUN useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin app
USER 10001

EXPOSE 8000
HEALTHCHECK --interval=15s --timeout=3s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=2)"]

CMD ["uvicorn", "remediation_service.main:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]
