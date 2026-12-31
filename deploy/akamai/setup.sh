#!/usr/bin/env bash
# Run as root on a new Akamai (Linode) GPU server with Ubuntu 24.04, from the unpacked folder:
#   bash deploy/akamai/setup.sh
# The first run installs the NVIDIA driver and asks for a reboot. Run it again afterwards.
# Safe to run again at any time, for example after copying a newer version of the app.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
cd "$ROOT"
export DEBIAN_FRONTEND=noninteractive
log() { echo "[vigil] $*"; }

[ "$(id -u)" -eq 0 ] || { echo "Run as root (sudo)" >&2; exit 1; }
. /etc/os-release
[ "$ID $VERSION_ID" = "ubuntu 24.04" ] || { echo "This script is written for Ubuntu 24.04" >&2; exit 1; }
[ -f .env ] || { echo "No .env here: unpack the bundle made by deploy/runpod/package.sh" >&2; exit 1; }

apt-get update -qq
apt-get install -y -qq ca-certificates curl gnupg pciutils >/dev/null
lspci | grep -qi nvidia || { echo "No NVIDIA GPU on this server" >&2; exit 1; }

# ------------------------------------------------------------------ 1. NVIDIA driver
if ! nvidia-smi >/dev/null 2>&1; then
  if dpkg -s nvidia-open >/dev/null 2>&1; then
    echo "The driver is installed but not working. Reboot; if it still fails, see deploy/akamai/README.md" >&2
    exit 1
  fi
  log "installing the NVIDIA driver (a few minutes)"
  apt-get install -y -qq "linux-headers-$(uname -r)" >/dev/null || {
    echo "No headers for kernel $(uname -r). In Akamai's Cloud Manager, edit the server's" >&2
    echo "configuration profile, set Kernel to GRUB 2, reboot and run this again." >&2
    exit 1
  }
  curl -fsSLo /tmp/cuda-keyring.deb \
    https://developer.download.nvidia.com/compute/cuda/repos/ubuntu2404/x86_64/cuda-keyring_1.1-1_all.deb
  dpkg -i /tmp/cuda-keyring.deb >/dev/null
  apt-get update -qq
  apt-get install -y -qq nvidia-open >/dev/null
  log "driver installed. Now run:  reboot   and then this script again."
  exit 0
fi

# ------------------------------------------------------------------ 2. Docker
if ! docker compose version >/dev/null 2>&1; then
  log "installing Docker"
  install -m 0755 -d /etc/apt/keyrings
  curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
  chmod a+r /etc/apt/keyrings/docker.asc
  cat > /etc/apt/sources.list.d/docker.sources <<REPO
Types: deb
URIs: https://download.docker.com/linux/ubuntu
Suites: $VERSION_CODENAME
Components: stable
Architectures: $(dpkg --print-architecture)
Signed-By: /etc/apt/keyrings/docker.asc
REPO
  apt-get update -qq
  apt-get install -y -qq docker-ce docker-ce-cli containerd.io docker-buildx-plugin \
    docker-compose-plugin >/dev/null
fi

# ------------------------------------------------------------------ 3. GPU inside containers
if ! command -v nvidia-ctk >/dev/null; then
  log "installing the NVIDIA Container Toolkit"
  curl -fsSL https://nvidia.github.io/libnvidia-container/gpgkey \
    | gpg --dearmor --yes -o /usr/share/keyrings/nvidia-container-toolkit-keyring.gpg
  curl -fsSL https://nvidia.github.io/libnvidia-container/stable/deb/nvidia-container-toolkit.list \
    | sed 's#deb https://#deb [signed-by=/usr/share/keyrings/nvidia-container-toolkit-keyring.gpg] https://#g' \
    > /etc/apt/sources.list.d/nvidia-container-toolkit.list
  apt-get update -qq
  apt-get install -y -qq nvidia-container-toolkit >/dev/null
fi
if ! grep -q nvidia /etc/docker/daemon.json 2>/dev/null; then
  nvidia-ctk runtime configure --runtime=docker >/dev/null
  systemctl restart docker
fi

# ------------------------------------------------------------------ 4. the app
sed -i 's/\r$//' .env
# so that plain "docker compose ..." uses the GPU files from now on
files="docker-compose.yml:deploy/akamai/docker-compose.gpu.yml"
if [ -f test.mp4 ]; then files="$files:deploy/akamai/docker-compose.testcam.yml"; fi
sed -i '/^COMPOSE_FILE=/d' .env
[ -z "$(tail -c1 .env)" ] || echo >> .env
echo "COMPOSE_FILE=$files" >> .env

log "building and starting (the first build downloads several GB)"
docker compose up -d --build

log "downloading the face and re-identification models"
docker compose exec -T -w /app/backend backend python -c "
import logging, sys
logging.basicConfig(level=logging.INFO, format='%(message)s')
from app.identity.models import models
models.load()
sys.exit(0 if models.ready() else 1)
" || log "WARNING: face models not ready; the app will retry"

docker compose exec -T backend python -c "
import torch, onnxruntime as ort
print('GPU:', torch.cuda.get_device_name(0) if torch.cuda.is_available() else 'NOT VISIBLE')
if hasattr(ort, 'preload_dlls'):
    ort.preload_dlls()
print('ONNX Runtime on GPU:', 'yes' if 'CUDAExecutionProvider' in ort.get_available_providers() else 'NO')
"
docker compose ps
log "done. See deploy/akamai/README.md to open the app."
