#!/usr/bin/env bash
# One-shot setup of the monitoring VM (Ubuntu/Debian): installs Docker if missing, starts the stack.
# Usage:  bash setup-vm.sh
set -e
cd "$(dirname "$0")/monitoring"

if ! command -v docker >/dev/null 2>&1; then
  echo "== Installing Docker (official convenience script) =="
  curl -fsSL https://get.docker.com | sudo sh
fi

echo "== Checking the routers' gRPC port (57400) =="
for ip in $(grep -o '[0-9.]*:57400' gnmic.yml | cut -d: -f1); do
  if timeout 2 bash -c "</dev/tcp/$ip/57400" 2>/dev/null; then echo "  $ip  ok"; else echo "  $ip  NOT REACHABLE"; fi
done

echo "== Starting gnmic, Prometheus, Alertmanager, Grafana, controller =="
sudo docker compose up -d --build
sleep 15
sudo docker compose ps

echo "== Telemetry check (should print out_octets lines) =="
curl -s localhost:9804/metrics | grep out_octets | head -5 || true
echo
echo "If nothing is printed above, run:  sudo docker compose logs --tail 30 gnmic"
echo "Grafana: http://<this VM>:3000   Prometheus: :9090   Alertmanager: :9093   Controller: :8080/state"
