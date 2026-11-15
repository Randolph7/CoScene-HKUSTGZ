#!/usr/bin/env bash
# CoScene on a Jetson Nano 2GB (JetPack 4.6 / L4T R32, Ubuntu 18.04).
#
#   git clone https://github.com/Randolph7/CoScene-HKUSTGZ.git && cd CoScene-HKUSTGZ
#   bash scripts/setup_jetson.sh                    # CPU node (face models on the 4 ARM cores)
#   ORT_GPU_WHEEL=<url-or-path> bash scripts/setup_jetson.sh   # + GPU face models (optional)
#   bash scripts/setup_jetson.sh --service          # + start on boot
#   bash scripts/setup_jetson.sh --headless         # + turn off the desktop to free ~400MB RAM
#
# JetPack 4.6 ships Python 3.6, which current FastAPI no longer supports, so this installs
# Python 3.8 next to it. All packages are installed from prebuilt wheels only: compiling
# OpenCV/numpy on a Nano takes hours, so we fail fast instead.
#
# GPU: we run the Jetson on CPU on purpose. onnxruntime-gpu wheels for JetPack 4.6 exist only for
# Python 3.6 (we need 3.8), and building one on a 2GB Nano takes 10+ hours. It barely matters:
# the Jetson's indexing is offloaded to the RTX 4060 PC (--offload auto), and a peer search here is
# one dot product. Only a face search *started* on the Jetson embeds the query on its CPU (~2 s).
# If you do find a JetPack 4.6 / cp38 aarch64 wheel, pass it as ORT_GPU_WHEEL.
set -euo pipefail
cd "$(dirname "$0")/.."
REPO="$(pwd)"
NAME="${COSCENE_NAME:-jetson}"
MEDIA="${COSCENE_MEDIA:-$HOME/media}"

if [[ ! -f /etc/nv_tegra_release ]]; then echo "Not a Jetson (no /etc/nv_tegra_release)."; exit 1; fi
echo "== $(head -1 /etc/nv_tegra_release)"

echo "== swap (2GB RAM is shared with the GPU)"
if (( $(free -m | awk '/Swap/ {print $2}') < 3000 )); then
  if [[ ! -f /swapfile ]]; then
    sudo fallocate -l 4G /swapfile && sudo chmod 600 /swapfile && sudo mkswap /swapfile
    echo "/swapfile none swap sw 0 0" | sudo tee -a /etc/fstab >/dev/null
  fi
  sudo swapon /swapfile 2>/dev/null || true
fi
free -m | awk '/Mem|Swap/'

echo "== Wi-Fi driver (Nano 2GB kit dongle, Realtek RTL8821CU)"
# Phone hotspots often advertise VHT on 2.4 GHz; this driver then gets ASSOC-REJECT status_code=1
# ("Secrets were required" in nmcli). Turning VHT and power saving off fixes the association.
if lsmod | grep -q rtl8821cu && [[ ! -f /etc/modprobe.d/rtl8821cu-coscene.conf ]]; then
  echo "options rtl8821cu rtw_power_mgnt=0 rtw_ips_mode=0 rtw_vht_enable=0" | sudo tee /etc/modprobe.d/rtl8821cu-coscene.conf
  sudo modprobe -r rtl8821cu && sudo modprobe rtl8821cu || true
fi
#   then: sudo nmcli dev wifi connect <ssid> password '<pass>'

echo "== Python 3.8"
sudo apt-get update -qq
sudo apt-get install -y -qq python3.8 python3.8-venv python3.8-dev libjpeg-dev zlib1g-dev avahi-daemon
python3.8 -m venv .venv
.venv/bin/python -m pip install -q --upgrade pip   # new pip understands manylinux_2_27 wheels

echo "== packages (prebuilt wheels only)"
.venv/bin/pip install -q --only-binary=:all: \
  fastapi uvicorn python-multipart zeroconf httpx "numpy<2" pillow onnxruntime opencv-python-headless
# offline text search: bge tokenizer (0.20.x is the last with Python 3.8 wheels) + OCR deps
.venv/bin/pip install -q --only-binary=:all: "tokenizers<0.21" pyclipper shapely six PyYAML tqdm
.venv/bin/pip install -q --no-deps rapidocr_onnxruntime

if [[ -n "${ORT_GPU_WHEEL:-}" ]]; then
  echo "== onnxruntime-gpu from $ORT_GPU_WHEEL"
  .venv/bin/pip uninstall -y -q onnxruntime
  .venv/bin/pip install -q "$ORT_GPU_WHEEL"
fi
.venv/bin/python -c "import onnxruntime as o; print('onnxruntime', o.__version__, o.get_available_providers())"

echo "== text models (pinned bge-small-zh-v1.5, same files and hashes as every other node)"
OLD_BGE="$HOME/.coscene/models/bge-small-zh-v1.5"     # from an older checkout: reuse, then verify
mkdir -p data/models/text
[[ -f "$OLD_BGE/model.onnx" && ! -f data/models/text/bge-small-zh.onnx ]] && cp "$OLD_BGE/model.onnx" data/models/text/bge-small-zh.onnx
[[ -f "$OLD_BGE/tokenizer.json" && ! -f data/models/text/tokenizer.json ]] && cp "$OLD_BGE/tokenizer.json" data/models/text/
.venv/bin/python scripts/prepare_text_models.py --output data/models/text

echo "== face models (same buffalo_l as every other node)"
.venv/bin/python - <<'EOF'
from coscene.embed import FaceEmbedder
from coscene.config import detect_power
FaceEmbedder("buffalo_l")
print("face models ready; compute score =", detect_power())
EOF
mkdir -p "$MEDIA"

if [[ " $* " == *" --headless "* ]]; then
  sudo systemctl set-default multi-user.target
  echo "desktop disabled from next boot (undo: sudo systemctl set-default graphical.target)"
fi

if [[ " $* " == *" --service "* ]]; then
  sudo tee /etc/systemd/system/coscene.service >/dev/null <<EOF
[Unit]
Description=CoScene node (Jetson)
After=network-online.target
Wants=network-online.target

[Service]
User=$USER
WorkingDirectory=$REPO
Environment=COSCENE_NAME=$NAME
Environment=COSCENE_MEDIA=$MEDIA
Environment=COSCENE_IFACE=wlan0
Environment="COSCENE_ARGS=--batch-size 2 --llm off"
# DeepSeek API key for photo captions; empty = captions off (edit, then: sudo systemctl restart coscene)
Environment=DEEPSEEK_API_KEY=${DEEPSEEK_API_KEY:-}
ExecStart=/bin/bash $REPO/scripts/run_node.sh
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF
  sudo systemctl daemon-reload
  sudo systemctl enable --now coscene
fi

echo
echo "Done. Run by hand with:"
echo "  .venv/bin/python -m coscene --name $NAME --media $MEDIA --batch-size 2 --llm off"
