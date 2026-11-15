#!/usr/bin/env bash
# Start a CoScene node on a Linux board (Jetson / Pi), used by the systemd service.
#
# Waits for the Wi-Fi interface to get an IPv4 address, then announces exactly that address.
# Auto-detection is not enough on a Jetson: its USB link (l4tbr0, 192.168.55.1) is also a
# 192.168.x address, and peers on the Wi-Fi can't reach it.
#
# Settings come from the environment (the service file sets them):
#   COSCENE_NAME (hostname)  COSCENE_MEDIA (~/media)  COSCENE_IFACE (wlan0)
#   COSCENE_ARGS (extra flags)  DEEPSEEK_API_KEY (photo captions; without it captions are off)
set -u
cd "$(dirname "$0")/.."
IFACE="${COSCENE_IFACE:-wlan0}"
NAME="${COSCENE_NAME:-$(hostname)}"
MEDIA="${COSCENE_MEDIA:-$HOME/media}"

cidr_of() { ip -4 -o addr show dev "$IFACE" 2>/dev/null | awk '{print $4}' | head -1; }
for _ in $(seq 1 90); do
  CIDR="$(cidr_of)"
  IP="${CIDR%/*}"
  [[ -n "$IP" ]] && break
  sleep 2
done
if [[ -z "${IP:-}" ]]; then
  echo "[run_node] no IPv4 on $IFACE after 180 s; exiting so systemd retries" >&2
  exit 1
fi

CAPTIONS=()
[[ -z "${DEEPSEEK_API_KEY:-}" ]] && CAPTIONS=(--captions off)
# Offline text search (OCR + BGE) when scripts/setup_jetson.sh prepared the pinned weights.
# Text compute only answers peers on the Wi-Fi subnet.
TEXT=()
if [[ -f data/models/text/bge-small-zh.onnx ]]; then
  SUBNET="$(.venv/bin/python -c 'import ipaddress,sys; print(ipaddress.ip_interface(sys.argv[1]).network)' "$CIDR")"
  TEXT=(--text-model-dir data/models/text --text-subnet "$SUBNET")
fi
mkdir -p "$MEDIA"
echo "[run_node] $NAME on $IFACE $IP, media $MEDIA"
# shellcheck disable=SC2086
exec .venv/bin/python -u -m coscene --name "$NAME" --media "$MEDIA" --ip "$IP" "${CAPTIONS[@]}" "${TEXT[@]}" ${COSCENE_ARGS:-}
