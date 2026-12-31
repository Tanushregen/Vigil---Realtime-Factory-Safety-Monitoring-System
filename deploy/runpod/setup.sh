#!/usr/bin/env bash
# Run on the pod, from the unpacked folder. Safe to run again after a pod restart.
#   bash deploy/runpod/setup.sh
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
cd "$ROOT"
export DEBIAN_FRONTEND=noninteractive
NODE_VERSION=v22.12.0

command -v nvidia-smi >/dev/null || { echo "No GPU on this machine" >&2; exit 1; }
apt-get update -qq
apt-get install -y -qq ffmpeg tmux curl xz-utils libgl1 libglib2.0-0 tzdata iproute2 procps \
  python3-venv >/dev/null

# files that came from Windows
sed -i 's/\r$//' .env start.sh

if [ ! -x .node/bin/node ]; then
  mkdir -p .node
  curl -fsSL "https://nodejs.org/dist/$NODE_VERSION/node-$NODE_VERSION-linux-x64.tar.xz" \
    | tar -xJ -C .node --strip-components=1
fi
export PATH="$ROOT/.node/bin:$PATH"

# reuse the template's GPU build of PyTorch instead of downloading another
python3 -c "import torch; assert torch.cuda.is_available()" \
  || { echo "Use a RunPod PyTorch template: this image has no working GPU PyTorch" >&2; exit 1; }
[ -x .venv/bin/python ] || python3 -m venv --system-site-packages .venv
# some images (Vast.ai) keep PyTorch in their own virtualenv, which --system-site-packages
# does not see: point ours at it rather than downloading PyTorch again
TORCH_DIR="$(python3 -c 'import os, torch; print(os.path.dirname(os.path.dirname(torch.__file__)))')"
.venv/bin/python -c 'import torch' 2>/dev/null || echo "$TORCH_DIR" \
  > "$(.venv/bin/python -c 'import sysconfig; print(sysconfig.get_path("purelib"))')/_template_torch.pth"
CUDA_MAJOR="$(python3 -c 'import torch; print(torch.version.cuda.split(".")[0])')"
if [ "$CUDA_MAJOR" -ge 13 ]; then ORT='onnxruntime-gpu>=1.27'; else ORT='onnxruntime-gpu==1.26.0'; fi
grep -vxE 'onnxruntime\r?' backend/requirements.txt > /tmp/requirements.txt
.venv/bin/pip install -q -r /tmp/requirements.txt "$ORT"
# the CPU and GPU packages overwrite each other, so only the GPU one may remain
if .venv/bin/pip show -q onnxruntime 2>/dev/null; then
  .venv/bin/pip uninstall -y -q onnxruntime
  .venv/bin/pip install -q --force-reinstall --no-deps "$ORT"
fi

(cd frontend && npm install --no-audit --no-fund)

# face and re-identification models (downloaded once, checked against pinned hashes)
PYTHONPATH=backend .venv/bin/python - <<'PY' || echo "WARNING: face models not ready; the app will retry"
import logging, sys
logging.basicConfig(level=logging.INFO, format="%(message)s")
from app.identity.models import models
models.load()
sys.exit(0 if models.ready() else 1)
PY

# the test camera, if a video was packaged: the database knows it as "testcam"
if [ -f test.mp4 ]; then
  grep -qE '\stestcam$' /etc/hosts || echo "127.0.0.1 testcam" >> /etc/hosts
  [ -x go2rtc-testcam ] || curl -fsSL -o go2rtc-testcam \
    https://github.com/AlexxIT/go2rtc/releases/latest/download/go2rtc_linux_amd64
  chmod +x go2rtc-testcam
  cat > testcam.yaml <<YAML
api:
  listen: ""
rtsp:
  listen: "127.0.0.1:8556"
webrtc:
  listen: ""
streams:
  test: exec:ffmpeg -hide_banner -loglevel error -re -stream_loop -1 -i $ROOT/test.mp4 -an -c:v libx264 -preset veryfast -tune zerolatency -g 30 -pix_fmt yuv420p -rtsp_transport tcp -f rtsp {output}
YAML
  pkill -x go2rtc-testcam 2>/dev/null || true
  sleep 1
  nohup ./go2rtc-testcam -config testcam.yaml > testcam.log 2>&1 &
fi

bash start.sh restart

PYTHONPATH=backend .venv/bin/python - <<'PY'
import torch, onnxruntime as ort
print("GPU:", torch.cuda.get_device_name(0))
if hasattr(ort, "preload_dlls"):
    ort.preload_dlls()
ok = "CUDAExecutionProvider" in ort.get_available_providers()
print("ONNX Runtime on GPU:", "yes" if ok else "NO - object detectors would run on the CPU")
PY
