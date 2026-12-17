#!/bin/bash
# Bootstraps the pilot host: Docker, the app checkout, .env from Secrets Manager, and the compose stack.
set -euo pipefail

dnf install -y docker git
systemctl enable --now docker
mkdir -p /usr/local/lib/docker/cli-plugins
curl -fsSL "https://github.com/docker/compose/releases/latest/download/docker-compose-linux-x86_64" \
  -o /usr/local/lib/docker/cli-plugins/docker-compose
chmod +x /usr/local/lib/docker/cli-plugins/docker-compose

git clone ${repo_url} /opt/intellitech
cd /opt/intellitech/ai-accountant-workflow
aws secretsmanager get-secret-value --region ${region} --secret-id ${secret_arn} \
  --query SecretString --output text > .env
chmod 600 .env

docker compose up -d --build
