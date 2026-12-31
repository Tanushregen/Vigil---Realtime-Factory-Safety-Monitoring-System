"""Detector settings, read from the environment / the project's .env file."""
import os
from pathlib import Path

from dotenv import load_dotenv

# .env sits in the project root (same place crypto.py reads it from).
load_dotenv(Path(__file__).resolve().parents[3] / ".env")


def _str(name: str, default: str = "") -> str:
    return (os.getenv(name) or default).strip()


def _int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, default))
    except (TypeError, ValueError):
        return default


def _float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, default))
    except (TypeError, ValueError):
        return default


# --- Claude (Anthropic API) ---------------------------------------------------
ANTHROPIC_API_KEY = _str("ANTHROPIC_API_KEY")
# One model per job: fast for live scans, stronger for the second look, the most
# capable for turning a rule into its structured form.
SCAN_MODEL = _str("LLM_SCAN_MODEL", "claude-haiku-5-5")
VERIFY_MODEL = _str("LLM_VERIFY_MODEL", "claude-sonnet-5-6")
COMPILER_MODEL = _str("LLM_COMPILER_MODEL", "claude-opus-5-6")
# Effort: low | medium | high. Higher is slower and costs more.
SCAN_EFFORT = _str("LLM_SCAN_EFFORT", "low")
VERIFY_EFFORT = _str("LLM_VERIFY_EFFORT", "medium")
COMPILER_EFFORT = _str("LLM_COMPILER_EFFORT", "medium")

LLM_TIMEOUT = _float("LLM_TIMEOUT_SECONDS", 60.0)
LLM_CONNECT_TIMEOUT = _float("LLM_CONNECT_TIMEOUT_SECONDS", 5.0)   # opening the connection only
LLM_RETRIES = _int("LLM_RETRIES", 2)
LLM_MAX_TOKENS = _int("LLM_MAX_TOKENS", 16000)
# Max Claude calls running at the same time across ALL cameras.
LLM_MAX_PARALLEL = _int("LLM_MAX_PARALLEL", 4)

# --- Local pose model + tracker ----------------------------------------------
# Weights live in backend/models/ and are downloaded there on first use.
_MODELS_DIR = Path(__file__).resolve().parents[2] / "models"
_MODELS_DIR.mkdir(exist_ok=True)
POSE_MODEL = _str("DETECTOR_POSE_MODEL", str(_MODELS_DIR / "yolo11n-pose.pt"))
POSE_DEVICE = _str("DETECTOR_DEVICE", "")                      # "" = auto (GPU if any)
POSE_IMGSZ = _int("DETECTOR_IMGSZ", 640)
POSE_CONF = _float("DETECTOR_CONF", 0.35)
DETECT_FPS = _float("DETECTOR_FPS", 4.0)    # max local detections/second per camera

# --- Local object detectors (ONNX Runtime) and the code rule engine -----------
CODE_RULES = _str("DETECTOR_CODE_RULES", "1") in ("1", "true", "yes")
OPEN_MODEL = _str("DETECTOR_OPEN_MODEL", "yoloe-26s-seg.pt")     # any object by name
COCO_MODEL = _str("DETECTOR_COCO_MODEL", "yolo26n.pt")           # everyday objects
OBJECT_IMGSZ = _int("DETECTOR_OBJECT_IMGSZ", 640)
OBJECT_CONF = _float("DETECTOR_OBJECT_CONF", 0.2)          # lowest score kept
OBJECT_FPS = _float("DETECTOR_OBJECT_FPS", 1.0)            # object detections/second per camera
CODE_MIN_SCORE = _float("DETECTOR_CODE_MIN_SCORE", 0.35)   # default score a code hit needs
# Code rules are also shown to the cloud model this often, to catch what the local
# detector cannot see (0 = never).
SWEEP_SECONDS = _float("DETECTOR_SWEEP_SECONDS", 120.0)

# Code hits on objects below this score are double-checked by the cloud model.
CODE_CLEAR_SCORE = _float("DETECTOR_CODE_CLEAR_SCORE", 0.6)

# --- Learning from reviews ----------------------------------------------------
BANDIT = _str("LEARNING_THRESHOLDS", "1") in ("1", "true", "yes")
BANDIT_MIN_REVIEWS = _int("LEARNING_MIN_REVIEWS", 10)      # verdicts before tuning starts
COLLECT_SAMPLES = _str("LEARNING_SAMPLES", "1") in ("1", "true", "yes")
MAX_SAMPLES = _int("LEARNING_MAX_SAMPLES", 2000)
SAMPLE_SECONDS = _float("LEARNING_SAMPLE_SECONDS", 3600.0)  # a frame without an alert (0 = none)
MIN_TRAIN = _int("LEARNING_MIN_TRAIN", 30)                 # labelled examples to train on
MIN_TEST = _int("LEARNING_MIN_TEST", 8)                    # ... and to test on
# industrial sites: keep a frame when someone new appears, at most this often (0 = off)
SAFETY_SAMPLE_SECONDS = _float("LEARNING_SAFETY_SECONDS", 20.0)
AUTO_LABEL = _str("LEARNING_AUTO_LABEL", "1") in ("1", "true", "yes")  # label without being asked
AUTO_TRAIN = _str("LEARNING_AUTO_TRAIN", "1") in ("1", "true", "yes")  # needs a GPU
RETRAIN_EVERY = _int("LEARNING_RETRAIN_EVERY", 20)         # new labelled frames before retraining
LABELS_PER_DAY = _int("LEARNING_LABELS_PER_DAY", 100)      # frames Claude may label in a day
MIN_AUDITS = _int("LEARNING_MIN_AUDITS", 10)               # blind checks before its labels train
MIN_AGREEMENT = _float("LEARNING_MIN_AGREEMENT", 0.9)      # ... and this share must agree
SHADOW_SECONDS = _float("LEARNING_SHADOW_SECONDS", 5.0)    # a new model is tried this often
SHADOW_FRAMES = _int("LEARNING_SHADOW_FRAMES", 100)        # ... on this many before approval

# --- Optional: SAM 2.1 cuts each person out before the cloud model sees the crop ---
# Off by default. Weights download to backend/models/ on first use.
SEGMENT = _str("DETECTOR_SEGMENT", "0") in ("1", "true", "yes")
SAM_MODEL = _str("DETECTOR_SAM_MODEL", str(_MODELS_DIR / "sam2.1_t.pt"))
SEGMENT_DIM = _float("DETECTOR_SEGMENT_DIM", 0.2)   # brightness kept outside the person

# --- What the cameras watch: "industrial" or "office" (app/site.py) -----------
SITE_TYPE = _str("SITE_TYPE", "industrial").strip().lower()
# industrial sites: follow each person as "Person #n" across cameras (app/identity/tags.py)
PERSON_TAGS = _str("PERSON_TAGS", "1") in ("1", "true", "yes")
# read faces from the main stream of DVR cameras (app/identity/hires.py)
FACE_MAIN_STREAM = _str("FACE_MAIN_STREAM", "1") in ("1", "true", "yes")
TAG_KEEP_HOURS = int(_str("TAG_KEEP_HOURS", "24"))

# --- Scene log: zones, dwell time, PPE and gate state, saved to the database ---
SCENE_LOG = _str("SCENE_LOG", "1") in ("1", "true", "yes")
SCENE_PPE = [item.strip().lower() for item in _str("SCENE_PPE", "helmet,vest").split(",")
             if item.strip()]

# --- When the cloud model is called -------------------------------------------
SCAN_INTERVAL = _float("DETECTOR_SCAN_INTERVAL", 3.0)   # people in view: every N s
IDLE_INTERVAL = _float("DETECTOR_IDLE_INTERVAL", 10.0)  # nobody in view: every N s
EVENT_MIN_GAP = _float("DETECTOR_EVENT_MIN_GAP", 1.0)   # new person / posture change
CONFIRM_RESCAN = _float("DETECTOR_CONFIRM_RESCAN", 1.0) # re-check soon after a hit
MAX_TARGETS = _int("DETECTOR_MAX_TARGETS", 6)           # people sent per scan
IDLE_MOTION_THRESHOLD = _float("DETECTOR_IDLE_MOTION", 4.0)  # mean pixel diff

# --- Confirmation / duplicate suppression -------------------------------------
CONFIRM_HITS = _int("DETECTOR_CONFIRM_HITS", 2)         # K positive results ...
CONFIRM_WINDOW = _int("DETECTOR_CONFIRM_WINDOW", 3)     # ... out of the last N
MIN_CONFIDENCE = _int("DETECTOR_MIN_CONFIDENCE", 60)    # 0-100, VLM confidence floor
COOLDOWN_SECONDS = _float("DETECTOR_COOLDOWN", 60.0)

# --- Borderline check: a doubtful alert is re-judged on a short clip first -----
VERIFY = _str("DETECTOR_VERIFY", "1") in ("1", "true", "yes")
VERIFY_BELOW = _int("DETECTOR_VERIFY_BELOW", 85)         # confidence under this is "borderline"
VERIFY_FRAMES = _int("DETECTOR_VERIFY_FRAMES", 6)        # frames sent from the clip
VERIFY_PRE = _int("DETECTOR_VERIFY_PRE", 2)              # seconds of clip before the moment
VERIFY_POST = _int("DETECTOR_VERIFY_POST", 2)            # ... and after it
VERIFY_FAIL_OPEN = _str("DETECTOR_VERIFY_FAIL_OPEN", "1") in ("1", "true", "yes")

# --- Scene alerts (raised from the scene log: PPE in a zone, blocked gates, overstay)
SCENE_ALERTS = _str("SCENE_ALERTS", "1") in ("1", "true", "yes")
SCENE_ALERT_CONFIRM = _int("SCENE_ALERT_CONFIRM", 2)       # readings in a row before an alert
SCENE_ALERT_GAP = _float("SCENE_ALERT_GAP", 120.0)         # seconds between alerts for one gate
SCENE_STAY_ALERT_MIN = _float("SCENE_STAY_ALERT_MIN", 0.0) # minutes in a zone before an alert (0 = off)

# A person standing in a marked work area raises a "zone entry" scene alert with a clip
SCENE_ZONE_ALERTS = _str("SCENE_ZONE_ALERTS", "1") in ("1", "true", "yes")
SCENE_ENTRY_SECONDS = _float("SCENE_ENTRY_SECONDS", 3.0)    # seconds in the zone before the alert
SCENE_ENTRY_GAP = _float("SCENE_ENTRY_GAP", 60.0)           # seconds between entry alerts for one zone

# --- Storage: keep to events and short clips. 0 days = keep forever (nothing is deleted).
CLIP_RETENTION_DAYS = _int("CLIP_RETENTION_DAYS", 0)
RECORDING_RETENTION_DAYS = _int("RECORDING_RETENTION_DAYS", 0)
RECORDING_ENABLED = _str("RECORDING_ENABLED", "1") in ("1", "true", "yes")

# --- Factory local time (rule schedules such as "10pm to 5am" use it) ---------
LOCAL_TZ = _str("VIGIL_LOCAL_TZ", "Asia/Kolkata")

# --- Cost of the cloud model (USD per million tokens; 0 = not set, no cost shown)
LLM_PRICE_IN = _float("LLM_PRICE_IN_PER_M", 0.0)
LLM_PRICE_OUT = _float("LLM_PRICE_OUT_PER_M", 0.0)
LLM_VERIFY_PRICE_IN = _float("LLM_VERIFY_PRICE_IN_PER_M", 0.0)    # the clip check's model
LLM_VERIFY_PRICE_OUT = _float("LLM_VERIFY_PRICE_OUT_PER_M", 0.0)

# --- Local fall alert (no cloud call). Off by default: only user rules fire. --
FALL_DETECTION = _str("DETECTOR_FALL_DETECTION", "0") in ("1", "true", "yes")
FALL_SECONDS = _float("DETECTOR_FALL_SECONDS", 1.5)

# --- Image sizes sent to the cloud model --------------------------------------
FRAME_MAX_SIDE = _int("DETECTOR_FRAME_MAX_SIDE", 1280)
CROP_MAX_SIDE = _int("DETECTOR_CROP_MAX_SIDE", 512)
JPEG_QUALITY = _int("DETECTOR_JPEG_QUALITY", 85)
