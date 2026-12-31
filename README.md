# VIGIL

**A virtual safety and security officer for factories and offices, running on the CCTV cameras they already have, with local detectors and Claude.**

![VIGIL architecture](docs/architecture.png)

## Industrial sites and offices

Set **Settings → Detection → Site type** to Industrial or Office (or `SITE_TYPE` in `.env`). It sets what the models are told about the cameras and the wording on screen. Office turns the PPE checks off.

### Following people on an industrial site

While analysis is on, each person gets an unnamed number (Person #1) that stays the same on every camera. The Scene Log, alerts, the camera page and the **People** page use it, and the People page shows a short clip of each person per camera.

- Matching is by face where one is at least about 40 pixels wide, otherwise by clothes and build. **People in the same uniform can be mixed up**, and someone seen from a very different angle may get a second number.
- Appearance data and clips are encrypted in the local database and deleted once a person has not been seen for 24 hours (Settings, **Forget a person after**). It is biometric data: tell the people on site.
- On cameras added through a DVR or NVR, faces are read from the sharper main stream while people are in view (**Read faces from the main stream**, or `FACE_MAIN_STREAM=0`). It costs extra processing and network use. A camera added by its own address uses that one stream, so give it the main stream address.
- Switch it off with **Follow people across cameras**, or `PERSON_TAGS=0`.

### Naming people in an office

On an office site, a zone of type **Office area** shows live desk activity (at desk, on a phone, area empty). People inside it are followed through the day:

- **Face recognition** (YuNet + SFace) names staff an administrator has enrolled on the **People** page, with their written consent recorded. Everyone else is "Unknown".
- **Re-identification** (OSNet) keeps the same name or number when someone is hidden, leaves and returns, or appears on another camera, going by clothes and build. It is weaker than a face: similar uniforms get mixed up.
- A face needs to be at least about 40 pixels wide. High ceiling cameras often cannot manage this; a camera near head height at the entrance works best (draw an Office area there too).

Face data is stored encrypted and deleted with the person. Appearance is held in memory only and forgotten at the end of the day. Saved totals are per area, never per person. The models download on first use; the published OSNet weights were trained on the MSMT17 research dataset, so check its terms before commercial use.

## Project details

| | |
| --- | --- |
| **What it does** | Turns existing CCTV into a structured scene log (who is in each zone, for how long, in what PPE, and whether gates and exits are open, closed or blocked), enforces safety rules written in plain English, and sends alerts with a video clip to WhatsApp. |
| **Models used** | **Claude** (Anthropic API) for judging, the scene log, rule compiling and clip checks. **YOLO11-pose**, **YOLO26** and **YOLOE** on this server for people and objects. **YuNet**, **SFace** and **OSNet**, also on this server, to tell people apart. |
| **Runs on** | FastAPI, React, go2rtc, YOLO11-pose + ByteTrack, Backblaze B2, deployed on a Vultr GPU server. |
| **No new hardware** | Connects to the existing DVR/NVR over RTSP. |
| **Privacy** | Names only on office sites, only for enrolled staff. Industrial sites follow people by an unnamed number with temporary records. All on this server. Alert clips and their details are what VIGIL needs to keep; full-footage recording is optional and can be switched off. |

## Live test

**https://45-76-18-199.sslip.io**

Demo credentials:

```text
Username: admin@regen.com
Password: Admin@123
```

This is a shared demo server running on recorded test footage, not a live factory. WhatsApp alerts raised here go to the team's own test phones, not to you.

What to try:

1. **Alerts**: open an alert and play its clip (the person is boxed, the zone is shaded). Scene alerts are violet; rule alerts are white with a confidence badge.
2. **Safety Rules**: write a rule in plain English and press **Compile rule** to see how Claude understood it (schedule, zone, minimum duration, and whether code or Claude decides it), then **Confirm and use**.
3. **Scene Log**: see who is in each zone and for how long, and press **Play** on a visit to see its clip.
4. **Metrics**: precision, recall, false alerts, alert latency and model cost per camera. Mark alerts real or false on the Alerts page to move these numbers.
5. **Settings**: the **System** tab shows the health of every dependency, and **Detection** changes thresholds with no restart.

## Problem statement

Vigil: a virtual safety and security officer for factories, running on the CCTV cameras they already have.

We have access to a manufacturing factory and our office, where CCTV covers the shop floor, gates and storage, but nobody actually watches it. Safety violations, like workers without helmets near machinery, blocked fire exits, or a gate left open overnight, are only found after an incident or during a manual footage review.

Vigil connects to the existing DVR/NVR over RTSP and turns video into a structured scene log: who is in each zone, for how long, whether they are wearing PPE, and whether gates and exits are open, closed or blocked. The safety officer writes rules in plain English ("alert if anyone is in the press area without a helmet"). Claude compiles each rule into a structured rule, and checks borderline events on a short clip before alerting, to keep false alarms low.

Alerts go to WhatsApp with a video clip, plus a daily safety report. We report precision, recall, false alerts per camera per day, latency and cost per camera. Motion gating keeps the cost down. Industrial sites name nobody; offices can opt in to naming enrolled staff.

## How it works

1. **Connect.** go2rtc registers every camera and restreams it. Nothing is installed on the cameras.
2. **Find and track people (local).** About 4 times a second per camera, YOLO11-pose finds every person and ByteTrack gives each a persistent ID. If nobody is in view and the picture is still, motion gating skips the model call.
3. **Keep people apart (local).** Faces and whole-body appearance link a person across tracks and cameras: an unnamed number on industrial sites, a name for enrolled staff in office areas.
4. **Scene log (local).** Zones are drawn on each camera's picture (work areas, gates, fire exits). The scene tracker records a visit when a person's feet enter a zone, and closes it when they leave.
5. **Decide.** Rules that geometry can answer (a person in a zone, lying down, a count, a distance, an object being there) are decided in code from the local detectors. For the rest, every few seconds Claude gets the full frame, a body crop and a head close-up of each tracked person, and all the rules for that camera. It answers one verdict per person per rule with a confidence and a reason. In the same answer it reports each person's PPE (worn, not worn, unclear) and each gate's state.
6. **Confirm.** A violation must show in K of the last N scans (default 2 of 3) with enough confidence (default 60), then stays quiet for a cooldown (default 60 s).
7. **Borderline check (Claude).** If the confidence is under 85, VIGIL cuts the seconds around the event from a rolling camera buffer, takes six frames with only the suspect boxed in red, and asks Claude again. A rejected alert is dropped and counted.
8. **Alert.** The clip is cut, the people are boxed and the zone is shaded, then it is stored in Backblaze B2, saved in the database, shown in the web app, and sent to WhatsApp.

### Architecture

```mermaid
flowchart LR
    CAM["CCTV / DVR / NVR over RTSP"] --> G["go2rtc"]
    G --> D["Local detectors<br/>pose, YOLO26, YOLOE"]
    D --> T["ByteTrack"]
    T --> I["Identity<br/>YuNet, SFace, OSNet"] --> A
    R["Plain-English rule"] --> C["Claude: rule compiler"] --> H["Person confirms"]
    T --> E{"Code rule engine"}
    H --> E
    E -- "clear" --> K["Confirmer: K of N, cooldown"]
    E -- "needs judgement" --> J["Claude: judge"] --> K
    K -- "borderline" --> V["Claude: clip check"] --> A["Alert: clip, boxes, zone"]
    K -- "confident" --> A
    A --> F["Review: real, false, missed"]
    F --> B["Threshold tuning"] --> K
    F --> L["Labelling, training, model gate"] --> D
```

| Part | Where it lives | Job |
| --- | --- | --- |
| Local tracker | `backend/app/detector/tracking.py` | YOLO11-pose + ByteTrack, posture, persistent IDs |
| Identity | `identity/`, `people_api.py`, `tags_api.py` | Face recognition, re-identification, person numbers, enrolment |
| Desk activity | `activity.py`, `activity_api.py` | Office areas: at desk, on a phone, area empty |
| Judge | `detector/judge.py`, `detector/llm_client.py` | Builds the Claude request, parses one verdict per person per rule |
| Object detectors | `detector/objects.py` | YOLO26 and YOLOE on ONNX Runtime, or a model trained on site |
| Code rule engine | `detector/engine.py` | Decides the rules geometry can answer |
| Learning loop | `learning/`, `learning_api.py` | Threshold tuning, labelled frames, training and the model gate |
| Confirmer | `detector/confirm.py` | K-of-N confirmation, cooldown, duplicate suppression |
| Clip check | `detector/verify.py` | Re-judges a borderline alert on six frames of a clip |
| Scene log | `detector/scene.py`, `zones.py`, `scene_api.py` | Zone visits, PPE, gate states, scene alerts |
| Rule compiler | `rule_compiler.py`, `rules_api.py` | Plain English to schedule, zone and duration, confirmed by a person |
| Clips | `clips.py`, `annotate.py`, `violations.py` | Rolling buffer, cutting, boxes and zone mask, upload |
| WhatsApp | `notify.py`, `alerts/`, `whatsapp_webhook.py` | Alerts with video, daily report, delivery receipts |
| Metrics | `metrics.py`, `metrics_api.py` | Precision, recall, false alerts, latency, tokens and cost |
| Storage | `storage.py`, `retention.py` | Backblaze B2, usage, automatic deletion of old files |
| Settings | `settings_store.py`, `settings_api.py`, `system_status.py`, `recorders_api.py` | Live-editable detection values, storage, system health, recorders |
| Web app | `frontend/src/` | React: Overview, Cameras, Alerts, Scene Log, People, Safety Rules, Metrics, Training, Settings |

## Who decides a rule

The compiler proposes it and a person confirms it. The Safety Rules page shows which applies.

| Rule | Decided by |
| --- | --- |
| Person in a restricted area, lying down, too many people | Code, no API call |
| Person near a forklift | Code; the distance is judged from the picture, without camera calibration |
| Fire, an object on the floor, a phone in hand | A local detector proposes, Claude checks the clip until a model trained on site has passed the gate |
| Missing helmet or vest, smoking, a blocked exit, "has it changed" | Claude |

A rule that names a zone not drawn on the camera, or whose detector is still loading, goes to Claude. Rules confirmed before this version stay with Claude: compile and confirm them again to move them. Code rules are also shown to Claude every 120 seconds (`DETECTOR_SWEEP_SECONDS`) to catch what the detectors cannot see.

WhatsApp alerts use the WhatsApp Cloud API, a Meta service but not an AI model.

## Learning from reviews

1. **Reviews.** Mark alerts real or false, and report missed events.
2. **Thresholds.** After 10 verdicts on a rule, the score an alert needs is chosen for that camera and rule by Thompson sampling. A verdict you change or clear is taken into account.
3. **Collecting.** Frames behind alerts are kept in `backend/data/`. On industrial sites a frame is also kept when someone new appears, to learn safety equipment from: helmet, vest, gloves, goggles, face mask, ear protection, boots and harness.
4. **Labelling by Claude, in the background.** A local detector proposes boxes and Claude answers yes, no or unsure for each cut-out, within a daily limit (`LEARNING_LABELS_PER_DAY`, 100). Switch it off under Settings (`LEARNING_AUTO_LABEL=0`).
5. **Your part**, on the **Training** page:
   - label what Claude was unsure of or missed;
   - label the test frames (one in five), which Claude never sees;
   - check one in five of Claude's frames blind. Its labels for an item train the model only after 10 such checks agree at least 90% of the time.
6. **Training.** With 30 frames to train on and 8 to test on, a server with a GPU trains by itself. It can also be run by hand:

   ```bash
   cd backend
   python -m app.learning.train --all                              # in Docker: docker compose exec -w /app/backend backend python -m app.learning.train --all
   python -m app.learning.train --object safety_helmet --rollback
   ```

7. **Gate, silent trial, approval.** A new model must score higher on the test frames, find no fewer items and draw no more false boxes. It then runs beside the current one without raising alerts. After 100 live frames you choose **Use it** or **Discard**.

This does not retrain Claude. A trained model helps rules that code decides; absence rules such as a missing helmet are still judged by Claude.

## Features

**Safety monitoring**
- Per-person verdicts for every rule, with persistent IDs and one alert per rule that boxes everyone who breaks it.
- Plain-English rules with schedule (also past midnight), zone and minimum-duration enforcement.
- Borderline events re-checked on a short clip before alerting.
- Scene alerts for a person in a marked work area, missing PPE in a zone, a blocked gate or fire exit, and optional overstay. Each has a clip with the zone shaded, shown in violet.

**People**
- One unnamed number per person across cameras on industrial sites, with temporary short clips.
- On office sites, desk activity and opt-in face recognition of enrolled staff.

**Alerts**
- Clips with boxes in the web app, filters by camera, group, type and source.
- WhatsApp alerts with video, a daily safety report, and delivery receipts.
- Yes / No review of each alert and a "report a missed event" form.

**Measurement**
- Metrics per camera: precision, recall, false alerts per day, alert latency (p50 and p95), scans, motion-gating savings, borderline checks, tokens and cost.
- Numbers come from the reviews people make. Where there is nothing to calculate them from, the page shows a dash, never an invented zero.

**Operations**
- Settings tabs: Cameras (analysis, clip length, recording length), Recorders (test, edit, delete), Notifications (WhatsApp, with the list of recipient numbers you can add to, remove from and test one by one), Detection (live thresholds), Storage (usage, retention, recording switch), System (health of every dependency, no secrets shown).
- Automatic deletion of old alert clips and recordings after N days (off until you set it), with a preview of what would be deleted.
- Administrator and standard-user accounts, Argon2 passwords, login lockout, optional email password recovery.

## Privacy and data

- **Names are opt-in and office only.** See [Naming people in an office](#naming-people-in-an-office).

- **Industrial sites name nobody**, but do keep temporary face and appearance data to number people across cameras. See [Following people on an industrial site](#following-people-on-an-industrial-site).
- **Only what is needed is kept.** Alert clips and their details are stored. Continuous recording of full footage is optional: switch it off under Settings, Storage, and only alert clips and their details are stored.
- **Training frames.** Pictures kept for labelling contain people. They stay on this server, and cut-outs of people and items from them are sent to Claude for labelling; turn them off with `LEARNING_SAMPLES=0`. Deleting a camera deletes its frames.
- **Retention.** Set how many days alert clips and recordings are kept; older ones are deleted for good.
- **Frames leave the server for the model.** VIGIL sends frames and crops of people to Anthropic's API when a rule needs judgement. Factories that need this on-premises should plan for that.
- **Secrets stay out of the app.** Keys are only reported as set or not set, WhatsApp numbers are masked, and no password is ever returned by the API.

## Requirements

- Python 3.10 or later
- Node.js `^20.19.0` or `>=22.12.0` and npm (required by Vite 8)
- Docker Desktop with Docker Compose (or a Linux host, see below)
- FFmpeg tools, including `ffprobe`, on your PATH
- An Anthropic API key for violation detection
- Network access from the machine running VIGIL to the cameras/DVRs
- Optional: an NVIDIA GPU (the person detector runs much faster on one), a Backblaze B2 bucket for clips, a WhatsApp Business number for alerts

### Install FFmpeg on Windows

```powershell
winget install --id Gyan.FFmpeg.Shared --exact
```

Open a new terminal and check with `ffprobe -version`. If it is not found, add the FFmpeg `bin` directory to your Windows `PATH`.

## Ports

| Service | Default port | Purpose |
| --- | ---: | --- |
| Frontend (Vite) | `5173` | Web application |
| Backend (FastAPI) | `8000` | API |
| go2rtc | `1984` | Stream management API and frames |
| go2rtc | `8554` | RTSP restreaming |
| Cameras/DVRs | Usually `554` | RTSP access; the configured recorder port may differ |

## Setup

Run these commands from the project root in PowerShell. On a Linux server, see [Run on a Linux server](#run-on-a-linux-server).

### 1. Configure `.env`

```powershell
Copy-Item .env.example .env
```

Required:

```text
FERNET_KEY=            # encrypts recorder and camera passwords
JWT_SECRET_KEY=        # signs logins, at least 32 characters
ANTHROPIC_API_KEY=     # your Anthropic API key
```

Generate the two secrets:

```powershell
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
python -c "import secrets; print(secrets.token_urlsafe(48))"
```

Keep `FERNET_KEY` private and backed up: saved credentials cannot be decrypted if it is lost or changed.

Optional groups, all documented in `.env.example`: Backblaze B2 (`B2_*`) for clips, WhatsApp (`WHATSAPP_TOKEN` and `WHATSAPP_PHONE_NUMBER_ID`; the people who receive messages are added on Settings, Notifications, so `VIGIL_WA_RECIPIENTS` is optional), detection tuning (`DETECTOR_*`), scene alerts (`SCENE_*`), the clip check (`DETECTOR_VERIFY*`), local detectors and learning (`DETECTOR_*`, `LEARNING_*`), storage retention, and email password recovery (`SMTP_*`).

Many detection and storage values can also be changed on the Settings page without restarting; values changed there win over `.env`.

### Run everything in Docker

```powershell
docker compose up -d --build
```

This starts go2rtc, the backend and the frontend, and replaces steps 2 to 5. The first object rule downloads its detector (about 300 MB for open-vocabulary objects). The face and re-identification models download the first time they are needed.

### 2. Install backend dependencies

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -r backend\requirements.txt
```

### 3. Start go2rtc

```powershell
docker compose up -d go2rtc
```

### 4. Start the backend

```powershell
.\.venv\Scripts\python -m uvicorn app.main:app --app-dir backend --reload --host 127.0.0.1 --port 8000
```

API: `http://127.0.0.1:8000`. Interactive docs: `http://127.0.0.1:8000/docs`. The SQLite database is `backend/vigil.db`, created on first start.

### 5. Start the frontend

```powershell
Set-Location frontend
npm install
npm run dev
```

Open the address Vite prints (by default `http://localhost:5173`). It proxies `/api` to the backend.

### Create the first administrator

Run once from the `backend` directory. You will be asked for the password:

```powershell
Set-Location backend
..\.venv\Scripts\python -m app.auth.create_admin --name "Your Name" --email you@company.com
```

The command refuses to run once an administrator exists.

### Run on a Linux server

`start.sh` starts go2rtc, the backend and the frontend (in tmux sessions) and reads `.env`:

```bash
./start.sh            # start everything
./start.sh status     # what is running
./start.sh logs       # last lines of each log
./start.sh restart
```

A bigger person detector finds small or distant people that the bundled `yolo11n-pose` misses. To use it:

```bash
curl -L -o backend/models/yolo11m-pose.pt https://github.com/ultralytics/assets/releases/download/v8.3.0/yolo11m-pose.pt
# then in .env:
#   DETECTOR_POSE_MODEL=/path/to/backend/models/yolo11m-pose.pt
#   DETECTOR_IMGSZ=960
```

To serve over HTTPS (needed for WhatsApp receipts), put a reverse proxy such as Caddy in front of port `5173`, and set `COOKIE_SECURE=true`.

### Run on a RunPod GPU pod

A RunPod pod cannot run Docker. Package the app on your PC and run one script on the pod, which installs everything and starts it: see [deploy/runpod/README.md](deploy/runpod/README.md).

### Run on an Akamai GPU server

An Akamai (Linode) GPU server runs the app with Docker Compose on the GPU: see [deploy/akamai/README.md](deploy/akamai/README.md).

## Authentication

Every API route requires a signed-in user, except `/`, `/health`, the sign-in endpoints under `/api/auth`, and `/api/whatsapp/webhook` (protected by Meta's verify token and request signature). There is no public registration: administrators create accounts under **Users**.

- Passwords are hashed with Argon2. Sessions are JWTs in an HttpOnly, SameSite=Lax cookie (8 hours, or 7 days with "Remember me").
- Logging out, changing a password or disabling a user ends that session immediately.
- After 5 failed sign-ins for an email (or 30 from an IP address), further attempts are blocked for 15 minutes.
- Changing detection settings, deleting old files and editing or deleting recorders need an administrator.

## Supported recorders

Automatic RTSP address generation covers Hikvision, Dahua and CP Plus recorders. Any camera with an RTSP address can be added individually.

## Project structure

```text
backend/
  app/
    detector/          tracking, judge, confirm, verify, scene tracker, worker
    identity/          face recognition, re-identification, person numbers
    learning/          thresholds, labelled frames, training
    alerts/            WhatsApp Cloud API client and message formatter
    auth/              sign-in, sessions, password recovery, users
    *.py               API routes, clips, storage, retention, metrics, settings
  models/              bundled yolo11n-pose weights
  tools/               detection test script
frontend/src/
  pages/               Overview, Cameras, Alerts, Scene Log, People, Safety Rules, Metrics, Training, Settings, Users
  components/          page header, zone editor, settings panels
go2rtc/go2rtc.yaml     go2rtc configuration
docker-compose.yml     go2rtc, backend and frontend
deploy/runpod/         package and set up on a RunPod GPU pod
start.sh               start / stop / status on a Linux host
docs/architecture.png  architecture diagram
```

## Development checks

From the `backend` directory: `python -m unittest discover -s tests`

From the `frontend` directory:

```powershell
npm run build
npm run lint
```

## Limits and next steps

We would rather say plainly what is not done:

- **Accuracy is not yet measured at scale.** The Metrics page collects precision and recall from real reviews, and we have not yet collected enough to publish figures.
- **Model latency.** Rules Claude judges wait for an API call, so alerts are not instant. VIGIL scans asynchronously and only calls the model when people are in view or the picture changes.
- **The person detector can miss small, distant or partly hidden people.** The larger `yolo11m-pose` model helps a lot; a person it never finds cannot be judged.
- **Open-vocabulary detectors miss small, distant or hidden objects.** Test each code rule on your own footage.
- **Licences.** Ultralytics (YOLO11, YOLO26, YOLOE) is AGPL-3.0. Check it, and the model weights' terms, before shipping. The OSNet weights were trained on the MSMT17 research dataset.
- **Telling people apart is not exact.** Small, turned or covered faces cannot be read, identical uniforms get mixed up, and a very different camera angle can give one person two numbers. It has not been measured on a real site.
- **SAM 2.1**, a Meta model, is an optional stage that is off by default.
- **WhatsApp** messages reach people outside the 24-hour window only through templates that Meta has approved.
- **Zones are drawn by hand** on each camera, and rules about absence or state (a missing helmet, a closed door) are judged by Claude from the rule's wording.

## Conclusion

Factories already own the cameras; what they lack is someone watching. VIGIL turns that unwatched video into a scene log, enforces safety rules a person can write in a sentence, and sends the supervisor a clip on WhatsApp, with local detectors and code handling what they can, and Claude doing the understanding, judging and double-checking. It adds no hardware, names nobody unless an office opts in, keeps only the clips that matter, and measures its own precision, recall, false alerts and cost per camera, so a safety team can trust it, tune it, and see what it costs.

## Notes

- Camera streams must be reachable from the VIGIL backend host.
- `ffprobe` validates RTSP streams when adding or configuring cameras.
- Do not commit `.env` or share its Fernet key.
