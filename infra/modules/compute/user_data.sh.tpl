#!/bin/bash
# =============================================================================
# PMIMS host bootstrap (cloud-init user_data). Role: ${role}, host: ${host_name}
# Runs once at first boot. The application containers are started later by the deploy
# (scripts/deploy.sh -> SSM Run Command), so this only prepares the machine.
# Log: /var/log/pmims-bootstrap.log
# =============================================================================
set -euxo pipefail
exec > >(tee -a /var/log/pmims-bootstrap.log) 2>&1

hostnamectl set-hostname "pmims-${host_name}"

# ---- Docker (Amazon Linux 2023 package) --------------------------------------
dnf -y install docker
systemctl enable --now docker

%{ if role == "monitoring" ~}
# ---- Docker Compose plugin (not packaged for AL2023): pinned release + checksum check ----
COMPOSE_VERSION="v2.40.3"
BASE="https://github.com/docker/compose/releases/download/$${COMPOSE_VERSION}"
mkdir -p /usr/local/lib/docker/cli-plugins
cd /usr/local/lib/docker/cli-plugins
curl -fsSL -o docker-compose "$${BASE}/docker-compose-linux-x86_64"
curl -fsSL -o docker-compose.sha256 "$${BASE}/docker-compose-linux-x86_64.sha256"
echo "$(cut -d' ' -f1 docker-compose.sha256)  docker-compose" | sha256sum -c -
chmod +x docker-compose
cd /
%{ endif ~}
%{ if role == "target" ~}
# ---- stress-ng for the CPU chaos scenario (the agent falls back to Python if missing) ----
dnf -y install stress-ng || echo "stress-ng not available; chaos agent will use its Python burner"
%{ endif ~}

%{ if swap_mb > 0 ~}
# ---- Swap: a safety margin for the 2 GB monitoring server (see docs/PLAN.md sizing note) ----
if [ ! -f /swapfile ]; then
  fallocate -l ${swap_mb}M /swapfile
  chmod 600 /swapfile
  mkswap /swapfile
  swapon /swapfile
  echo "/swapfile none swap sw 0 0" >> /etc/fstab
fi
%{ endif ~}

%{ if data_disk_mb > 0 ~}
# ---- /data: a small, separate filesystem (loop-mounted file) ----------------------------
# The app writes its logs here and the disk-fill experiment fills it. Filling a dedicated
# 1 GB filesystem is realistic (an app's data volume) and can never fill the OS disk.
IMG=/var/lib/pmims-data.img
if [ ! -f "$IMG" ]; then
  fallocate -l ${data_disk_mb}M "$IMG"
  mkfs.ext4 -q -F "$IMG"
fi
mkdir -p /data
grep -q "pmims-data.img" /etc/fstab || echo "$IMG /data ext4 loop,defaults,nofail 0 2" >> /etc/fstab
mount -a
mkdir -p /data/logs /data/chaos
chown -R 10001:10001 /data   # the app's non-root user
%{ endif ~}

mkdir -p /opt/pmims
echo "${host_name}" > /opt/pmims/host
echo "${region}" > /opt/pmims/region
date -Is > /opt/pmims/bootstrap-complete
