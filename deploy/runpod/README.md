# Running VIGIL on a RunPod GPU pod

The pod runs the app without Docker, using `start.sh`. Nothing is exposed to the
internet: you reach it through an SSH tunnel.

## 1. Rent the pod
- GPU: RTX 4090, Secure Cloud (an RTX A5000 is enough for one or two cameras).
- Template: a RunPod **PyTorch** template.
- Disk: 40 GB volume mounted at `/workspace`.
- Turn on **SSH over exposed TCP** and add your public key in RunPod's settings
  (`ssh-keygen -t ed25519` makes one). Do not expose ports 8000, 5173 or 1984.

## 2. On your PC (Git Bash, in the project folder)
```bash
bash deploy/runpod/package.sh "$LOCALAPPDATA/vigil-test/test.mp4"   # video optional
scp -P PORT ~/vigil-runpod/vigil-pod.tar.gz root@IP:/workspace/
```

## 3. On the pod
```bash
ssh -p PORT root@IP
mkdir -p /workspace/vigil && cd /workspace/vigil
tar -xzf ../vigil-pod.tar.gz
bash deploy/runpod/setup.sh
```

## 4. Open it
Stop the copy on your PC first (`docker compose down`): the ports would clash,
and both would upload to the same storage bucket.
```bash
ssh -p PORT -L 5173:localhost:5173 -L 8555:localhost:8555 root@IP
```
Then open http://localhost:5173 and sign in as usual.

`setup.sh` installs the system packages, Node.js, the Python libraries (with the
GPU build of ONNX Runtime) and the face models, then starts the app. Later,
`./start.sh status`, `stop` or `restart` manage it.

The `Dockerfile`s and `docker-compose.yml` are for your own machine or a normal
server: a RunPod pod is itself a container and cannot run Docker.

## Real cameras
The pod cannot reach cameras on your local network. Use a VPN on a machine there
(for example Tailscale), or a relay that pushes the streams to the pod.

## Costs
A running pod is billed by the hour; **stop** it when idle. A stopped pod still
bills for its volume, and **terminate** deletes it. After a restart, run
`setup.sh` again.
