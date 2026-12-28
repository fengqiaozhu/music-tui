#!/bin/sh
# Deploy music-api with Docker. Run from this api/ directory.
# Uses the default bridge network on purpose: custom bridges can break
# nftables forwarding rules on some hosts, and binding the published
# port to a specific host IP (e.g. a Tailscale address) makes the
# container fail to restart when Docker starts before that IP exists.
# Exposure is controlled by the API key + not port-forwarding it.
set -eu
cd "$(dirname "$0")"
mkdir -p data library
# container runs as uid 10001; bind-mounted dirs must be writable by it
sudo chown 10001:10001 data library 2>/dev/null || chmod 777 data library
if [ ! -f .env ]; then
  echo "缺少 .env：cp .env.example .env 并填 MUSIC_API_KEY" >&2
  exit 1
fi
if docker info >/dev/null 2>&1; then DOCKER=docker; else DOCKER="sudo docker"; fi
$DOCKER build -t music-api:latest .
$DOCKER rm -f music-api >/dev/null 2>&1 || true
$DOCKER run -d --name music-api --restart unless-stopped \
  --memory 512m -p 8331:8331 \
  -v "$PWD/data:/data" -v "$PWD/library:/library" \
  --env-file .env music-api:latest
echo "已启动。健康检查: curl http://127.0.0.1:8331/health"
echo "日志: docker logs -f music-api"
