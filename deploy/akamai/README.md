# Running VIGIL on an Akamai (Linode) GPU server

The app runs with Docker Compose on the GPU. Nothing is exposed to the internet:
you reach it through an SSH tunnel.

## 1. Create the server
- Plan: a GPU plan (an RTX 4000 Ada is a reasonable start).
- Image: **Ubuntu 24.04 LTS**. Disk: at least 60 GB.
- Add your SSH public key (`ssh-keygen -t ed25519` makes one).
- Attach a Cloud Firewall that accepts only SSH (port 22).

## 2. On your PC (Git Bash, in the project folder)
```bash
bash deploy/runpod/package.sh "$LOCALAPPDATA/vigil-test/test.mp4"   # video optional
scp ~/vigil-runpod/vigil-pod.tar.gz root@IP:/root/
```
The bundle (the same one RunPod uses) holds your `.env`, database and keys: copy
it only to your own server.

## 3. On the server
```bash
ssh root@IP
mkdir -p vigil && cd vigil && tar -xzf ../vigil-pod.tar.gz
bash deploy/akamai/setup.sh      # installs the driver, then asks for: reboot
```
After the reboot, log in again and run the script a second time:
```bash
cd vigil && bash deploy/akamai/setup.sh
```

## 4. Open it
Stop the copy on your PC first (`docker compose down`): the ports would clash,
and both would upload to the same storage bucket.
```bash
ssh -L 5173:localhost:5173 -L 8555:localhost:8555 root@IP
```
Then open http://localhost:5173 and sign in as usual.

## Day to day (in the `vigil` folder)
```bash
docker compose ps
docker compose logs -f backend
docker compose down
docker compose up -d
```
The app starts again by itself after a reboot.

**Updating:** unpacking a new bundle over the folder replaces the database with
the one from your PC. To keep the server's data, first copy `backend/vigil.db`
aside and put it back before running `setup.sh`.

## If `nvidia-smi` fails after the reboot
The driver must be built for the running kernel. In Cloud Manager, edit the
server's configuration profile, set **Kernel** to **GRUB 2** and reboot.

## Real cameras
The server cannot reach cameras on your local network. Use a VPN on a machine
there (for example Tailscale), or a relay that pushes the streams to the server.

## Costs
Akamai bills a server while it exists, **even when powered off**. To stop paying,
delete it (copy off the database and recordings first).
