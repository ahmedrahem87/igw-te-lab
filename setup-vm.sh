#!/usr/bin/env bash
# One-shot setup of the monitoring VM (Ubuntu/Debian): installs Docker if missing, starts the stack.
# Usage:  bash setup-vm.sh
set -e
cd "$(dirname "$0")/monitoring"

if ! command -v docker >/dev/null 2>&1; then
  echo "== Installing Docker (official convenience script) =="
  curl -fsSL https://get.docker.com | sudo sh
fi

# Virtual NICs leave TCP checksums to be filled in by hardware that does not exist in EVE-NG.
# The vSIM drops those packets (ping works, every TCP port times out), so compute them in software.
FIRST_IP=$(grep -o '[0-9.]*:57400' gnmic.yml | head -1 | cut -d: -f1)
MGMT_IF=$(ip -o route get "$FIRST_IP" | sed -n 's/.* dev \([^ ]*\).*/\1/p')
echo "== Disabling TX checksum offload on $MGMT_IF (management NIC) =="
command -v ethtool >/dev/null 2>&1 || sudo apt-get install -y ethtool
sudo ethtool -K "$MGMT_IF" tx off || true

echo "== Checking the routers' gRPC port (57400) =="
for ip in $(grep -o '[0-9.]*:57400' gnmic.yml | cut -d: -f1); do
  if timeout 2 bash -c "</dev/tcp/$ip/57400" 2>/dev/null; then echo "  $ip  ok"; else echo "  $ip  NOT REACHABLE"; fi
done

echo "== Starting gnmic, Prometheus, Alertmanager, Grafana, controller =="
sudo docker compose up -d --build
# A git pull replaces the config files, and a running container keeps the old copy until it restarts.
sudo docker compose restart prometheus grafana
sleep 15
sudo docker compose ps

echo "== Telemetry check (should print out_octets lines) =="
curl -s localhost:9804/metrics | grep out_octets | head -5 || true
echo
echo "If nothing is printed above, run:  sudo docker compose logs --tail 30 gnmic"
echo "Grafana: http://<this VM>:3000   Prometheus: :9090   Alertmanager: :9093   Controller: :8080/state"
