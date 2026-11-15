#!/usr/bin/env bash
# CoScene setup for a headless Raspberry Pi (Pi 4/5, 64-bit Raspberry Pi OS Bookworm).
#
#   git clone https://github.com/Randolph7/CoScene-HKUSTGZ.git && cd CoScene-HKUSTGZ
#   bash scripts/setup_pi.sh                 # install everything
#   bash scripts/setup_pi.sh --service       # + start on boot (systemd)
#   bash scripts/setup_pi.sh --hotspot       # + make the Pi a Wi-Fi hotspot for the event
#
# Media folder defaults to ~/media (put photos there, or mount a USB stick there).
set -euo pipefail
cd "$(dirname "$0")/.."
REPO="$(pwd)"
NAME="${COSCENE_NAME:-pi}"
MEDIA="${COSCENE_MEDIA:-$HOME/media}"
SSID="${COSCENE_SSID:-CoScene}"
PASS="${COSCENE_WIFI_PASS:-coscene2026}"

[[ "$(uname -m)" == "aarch64" ]] || { echo "Needs 64-bit Raspberry Pi OS (aarch64)."; exit 1; }

echo "== system packages"
sudo apt-get update -qq
sudo apt-get install -y -qq python3-venv python3-dev libopenblas0 libjpeg-dev libheif-dev avahi-daemon

echo "== python venv + packages (no torch needed in hybrid mode)"
python3 -m venv .venv
.venv/bin/pip install -q --upgrade pip
.venv/bin/pip install -q -r requirements-ml.txt

echo "== pre-download face models (~280MB); photo captions use the DeepSeek API (set DEEPSEEK_API_KEY)"
.venv/bin/python - <<'EOF'
from coscene.embed import FaceEmbedder
FaceEmbedder("buffalo_l")
print("face models ready")
EOF

mkdir -p "$MEDIA"

if [[ " $* " == *" --service "* ]]; then
  echo "== systemd service coscene.service"
  sudo tee /etc/systemd/system/coscene.service >/dev/null <<EOF
[Unit]
Description=CoScene node
After=network-online.target
Wants=network-online.target

[Service]
User=$USER
WorkingDirectory=$REPO
# DeepSeek API key for photo captions + questions (edit, then: sudo systemctl restart coscene)
Environment=DEEPSEEK_API_KEY=${DEEPSEEK_API_KEY:-}
ExecStart=$REPO/.venv/bin/python -m coscene --name $NAME --media $MEDIA --batch-size 4
Restart=on-failure

[Install]
WantedBy=multi-user.target
EOF
  sudo systemctl daemon-reload
  sudo systemctl enable --now coscene
fi

if [[ " $* " == *" --hotspot "* ]]; then
  echo "== Wi-Fi hotspot '$SSID' (other devices join this network; the Pi is 10.42.0.1)"
  echo "   NOTE: wlan0 leaves any Wi-Fi it was on - connect over Ethernet/USB if you SSH in."
  sudo nmcli device wifi hotspot ifname wlan0 con-name coscene-ap ssid "$SSID" password "$PASS"
  sudo nmcli connection modify coscene-ap connection.autoconnect yes
fi

echo
echo "Done. Run by hand with:"
echo "  .venv/bin/python -m coscene --name $NAME --media $MEDIA --batch-size 4"
