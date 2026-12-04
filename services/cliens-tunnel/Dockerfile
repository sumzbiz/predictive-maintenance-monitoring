# SSM tunnel to the live CLIENS site's metrics gateway (docker-compose.yml: cliens-tunnel).
#
# Keeps one AWS Systems Manager port-forwarding session open from this container to
# 127.0.0.1:9180 on the CLIENS EC2 instance, and re-exposes it on the compose network so
# Prometheus can scrape it. No port is opened on the instance or in its security group:
# the session is IAM-authenticated and outbound-only from the instance's point of view.
FROM python:3.12-slim-bookworm

# Changes daily in CI/deploy so the security-upgrade layer is never replayed from cache.
ARG SECURITY_REFRESH=manual
# Pinned plugin release (published by AWS in the official session-manager-downloads bucket).
ARG SSM_PLUGIN_VERSION=1.2.764.0

# Debian stable packages (socat, curl only to download the plugin): pinning their exact
# revisions would break the build on every Debian security update, which the upgrade wants.
# hadolint ignore=DL3008
RUN echo "security refresh: $SECURITY_REFRESH" \
    && apt-get update \
    && apt-get upgrade -y --no-install-recommends \
    && apt-get install -y --no-install-recommends socat curl ca-certificates \
    && curl -fsSL -o /tmp/ssm.deb \
       "https://s3.amazonaws.com/session-manager-downloads/plugin/${SSM_PLUGIN_VERSION}/ubuntu_64bit/session-manager-plugin.deb" \
    && dpkg -i /tmp/ssm.deb \
    && rm /tmp/ssm.deb \
    && apt-get purge -y curl \
    && apt-get autoremove -y \
    && rm -rf /var/lib/apt/lists/*

# AWS CLI v1 from PyPI (pinned): it starts the session and hands it to the plugin.
RUN pip install --no-cache-dir awscli==1.45.0 \
    && pip uninstall -y pip

COPY tunnel.sh /usr/local/bin/tunnel.sh
RUN chmod 0755 /usr/local/bin/tunnel.sh \
    && useradd --create-home --uid 10001 tunnel
USER tunnel

EXPOSE 9180
ENTRYPOINT ["/usr/local/bin/tunnel.sh"]
