#!/bin/bash
# Bootstraps the pilot host. It prepares Docker and the host settings only: no code is cloned or built here.
# Releases arrive through deploy/deploy.sh, run over SSM by the GitHub deploy workflow (see docs/deployment.md).
set -euo pipefail

dnf install -y docker jq
dnf upgrade -y --security

# Docker daemon: rotate local logs, keep containers up across daemon restarts, no privilege escalation.
mkdir -p /etc/docker
cat > /etc/docker/daemon.json <<'JSON'
{
  "live-restore": true,
  "no-new-privileges": true,
  "userland-proxy": false,
  "icc": false,
  "log-driver": "json-file",
  "log-opts": { "max-size": "20m", "max-file": "5" }
}
JSON
systemctl enable --now docker

# Docker Compose plugin, pinned and checksum-verified.
mkdir -p /usr/local/lib/docker/cli-plugins
base="https://github.com/docker/compose/releases/download/${compose_version}"
curl -fsSL "$base/docker-compose-linux-x86_64" -o /tmp/docker-compose
expected="${compose_sha256}"
if [ -z "$expected" ]; then
  expected=$(curl -fsSL "$base/docker-compose-linux-x86_64.sha256" | awk '{print $1}')
fi
echo "$expected  /tmp/docker-compose" | sha256sum -c -
install -m 755 /tmp/docker-compose /usr/local/lib/docker/cli-plugins/docker-compose

# 2 GB swap: ClamAV's signature reload briefly doubles its memory.
if [ ! -f /swapfile ]; then
  dd if=/dev/zero of=/swapfile bs=1M count=2048 status=none
  chmod 600 /swapfile && mkswap /swapfile && swapon /swapfile
  echo '/swapfile none swap sw 0 0' >> /etc/fstab
fi

# Settings the deploy and backup scripts read. Identifiers only; secrets stay in Secrets Manager.
mkdir -p /etc/intellitech /opt/intellitech/releases
cat > /etc/intellitech/host.env <<ENV
AWS_REGION=${region}
OPS_BUCKET=${ops_bucket}
ECR_REPOSITORY_URL=${ecr_url}
APP_ENV_SECRET_ARN=${secret_arn}
KMS_KEY_ARN=${kms_key_arn}
LOG_GROUP=${log_group}
ENV
chmod 600 /etc/intellitech/host.env
