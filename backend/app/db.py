
from datetime import datetime
from pathlib import Path
from sqlalchemy import Float

from sqlalchemy import (
    create_engine,
    Column,
    Integer,
    String,
    Boolean,
    DateTime,
    ForeignKey,
    Text,
)
from sqlalchemy.orm import declarative_base, sessionmaker, relationship


# Database file location
BASE_DIR = Path(__file__).resolve().parent.parent
DATABASE_URL = f"sqlite:///{BASE_DIR / 'vigil.db'}"


# Create database connection
engine = create_engine(
    DATABASE_URL,
    connect_args={"check_same_thread": False}
)

# Create database sessions
SessionLocal = sessionmaker(
    autocommit=False,
    autoflush=False,
    bind=engine
)

# Base class for database models
Base = declarative_base()


# DVR table
class DVR(Base):
    __tablename__ = "dvrs"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String, nullable=False)
    brand = Column(String, nullable=False)
    ip = Column(String, nullable=False)
    port = Column(Integer, default=554)
    username = Column(String, nullable=False)
    password_encrypted = Column(String, nullable=False)
    channel_count = Column(Integer, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)

    cameras = relationship(
        "Camera",
        back_populates="dvr",
        cascade="all, delete-orphan"
    )


# Camera table
class Camera(Base):
    __tablename__ = "cameras"

    id = Column(Integer, primary_key=True, index=True)

    dvr_id = Column(Integer, ForeignKey("dvrs.id"), nullable=True)

    channel = Column(Integer, nullable=False, default=1)
    name = Column(String, nullable=False)
    zone = Column(String, nullable=True)

    main_url = Column(String, nullable=True)
    sub_url = Column(String, nullable=True)

    rtsp_url_encrypted = Column(String, nullable=True)

    codec = Column(String, nullable=True)
    width = Column(Integer, nullable=True)
    height = Column(Integer, nullable=True)
    fps = Column(Integer, nullable=True)

    status = Column(String, default="unknown", server_default="unknown")
    last_seen = Column(DateTime, nullable=True)
    fail_count = Column(Integer, default=0, server_default="0")

    analysis_enabled = Column(Boolean, default=False, server_default="0")

    dvr = relationship("DVR", back_populates="cameras")

    storage_folder = Column(String, nullable=True)
    segment_seconds = Column(Integer, nullable=True)
    clip_pre_seconds = Column(Integer, nullable=True)
    clip_post_seconds = Column(Integer, nullable=True)

    group_members = relationship(
        "CameraGroupMember",
        back_populates="camera",
        cascade="all, delete-orphan"
    )

    safety_prompts = relationship(
        "SafetyPrompt",
        back_populates="camera",
        cascade="all, delete-orphan"
    )


# Camera groups table
class CameraGroup(Base):
    __tablename__ = "camera_groups"

    id = Column(Integer, primary_key=True, index=True)
    group_code = Column(String, unique=True, nullable=False, index=True)
    name = Column(String, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)

    members = relationship(
        "CameraGroupMember",
        back_populates="group",
        cascade="all, delete-orphan"
    )

    prompts = relationship(
        "SafetyPrompt",
        back_populates="group",
        cascade="all, delete-orphan"
    )


# Camera group membership table
class CameraGroupMember(Base):
    __tablename__ = "camera_group_members"

    id = Column(Integer, primary_key=True, index=True)

    group_id = Column(
        Integer,
        ForeignKey("camera_groups.id"),
        nullable=False
    )

    camera_id = Column(
        Integer,
        ForeignKey("cameras.id"),
        nullable=False
    )

    group = relationship("CameraGroup", back_populates="members")
    camera = relationship("Camera", back_populates="group_members")


# Safety prompts table
class SafetyPrompt(Base):
    __tablename__ = "safety_prompts"

    id = Column(Integer, primary_key=True, index=True)

    title = Column(String, nullable=False)
    text = Column(String, nullable=False)

    # universal, group, or individual
    prompt_type = Column(String, nullable=False)

    group_id = Column(
        Integer,
        ForeignKey("camera_groups.id"),
        nullable=True
    )

    camera_id = Column(
        Integer,
        ForeignKey("cameras.id"),
        nullable=True
    )

    enabled = Column(Boolean, default=True, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)
    # Compiled form of the rule text (JSON, see app/rule_compiler.py); only used once confirmed
    compiled = Column(Text, nullable=True)

    group = relationship("CameraGroup", back_populates="prompts")
    camera = relationship("Camera", back_populates="safety_prompts")


# Create all database tables
def _add_missing_columns():
    wanted = {
        "storage_folder": "VARCHAR",
        "segment_seconds": "INTEGER",
        "clip_pre_seconds": "INTEGER",
        "clip_post_seconds": "INTEGER",
    }
    with engine.begin() as conn:
        existing = {r[1] for r in conn.exec_driver_sql("PRAGMA table_info(cameras)")}
        for name, col_type in wanted.items():
            if name not in existing:
                conn.exec_driver_sql(f"ALTER TABLE cameras ADD COLUMN {name} {col_type}")


def _add_columns(table: str, wanted: dict):
    with engine.begin() as conn:
        existing = {r[1] for r in conn.exec_driver_sql(f"PRAGMA table_info({table})")}
        for name, col_type in wanted.items():
            if existing and name not in existing:
                conn.exec_driver_sql(f"ALTER TABLE {table} ADD COLUMN {name} {col_type}")


def _add_violation_columns():
    _add_columns("violations", {"review": "VARCHAR", "reviewed_at": "DATETIME",
                                "latency_ms": "INTEGER"})
    _add_columns("safety_prompts", {"compiled": "TEXT"})
    _add_columns("camera_zones", {"alert_on_entry": "BOOLEAN NOT NULL DEFAULT 1"})
    _add_columns("violations", {"zone_id": "INTEGER", "visit_id": "INTEGER"})
    _add_columns("violations", {"score": "FLOAT", "decided_by": "VARCHAR",
                                "sample_id": "VARCHAR"})
    _add_columns("zone_visits", {"person_no": "INTEGER"})
    _add_columns("alert_deliveries", {"message_ids": "TEXT", "receipts": "TEXT"})
    _add_columns("scan_stats", {"checked": "INTEGER NOT NULL DEFAULT 0",
                                "rejected": "INTEGER NOT NULL DEFAULT 0",
                                "verify_prompt_tokens": "INTEGER NOT NULL DEFAULT 0",
                                "verify_completion_tokens": "INTEGER NOT NULL DEFAULT 0"})


def init_db():
    # Register the authentication tables with Base
    import app.auth.models  # noqa: F401

    Base.metadata.create_all(bind=engine)
    _add_missing_columns()
    _add_violation_columns()


# Database dependency for FastAPI
def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

class Violation(Base):
    __tablename__ = "violations"
    id = Column(Integer, primary_key=True, index=True)
    camera_id = Column(Integer, nullable=False, index=True)
    violation_type = Column(String, nullable=False, index=True)
    prompt_id = Column(Integer, nullable=True)
    confidence = Column(Float, nullable=True)
    description = Column(String, nullable=True)
    occurred_at = Column(DateTime, nullable=False, index=True)
    clip_key = Column(String, nullable=False)
    metadata_key = Column(String, nullable=False)
    # Metrics: a person's verdict on the alert ("true" = real, "false" = false alert)
    review = Column(String, nullable=True, index=True)
    reviewed_at = Column(DateTime, nullable=True)
    # milliseconds from the frame the model judged to the alert being raised
    latency_ms = Column(Integer, nullable=True)
    # Scene alerts: the zone and the zone visit the clip belongs to
    zone_id = Column(Integer, nullable=True, index=True)
    visit_id = Column(Integer, nullable=True, index=True)
    # Learning: the alert's own score, who decided it ("code" | "model") and its sample frame
    score = Column(Float, nullable=True)
    decided_by = Column(String, nullable=True)
    sample_id = Column(String, nullable=True)


# Metrics: hourly counters of the model scans of one camera (UTC hour start)
class ScanStat(Base):
    __tablename__ = "scan_stats"

    id = Column(Integer, primary_key=True, index=True)
    camera_id = Column(Integer, nullable=False, index=True)
    hour = Column(DateTime, nullable=False, index=True)
    scans = Column(Integer, nullable=False, default=0)
    failures = Column(Integer, nullable=False, default=0)
    skipped = Column(Integer, nullable=False, default=0)       # idle scans motion gating avoided
    latency_ms_sum = Column(Integer, nullable=False, default=0)
    latency_ms_max = Column(Integer, nullable=False, default=0)
    prompt_tokens = Column(Integer, nullable=False, default=0)
    completion_tokens = Column(Integer, nullable=False, default=0)
    checked = Column(Integer, nullable=False, default=0)       # borderline alerts re-judged on a clip
    rejected = Column(Integer, nullable=False, default=0)      # ... that the clip check threw out
    # tokens of the clip checks, kept apart because that model has its own price
    verify_prompt_tokens = Column(Integer, nullable=False, default=0)
    verify_completion_tokens = Column(Integer, nullable=False, default=0)


# Settings changed on the Settings page (only values that differ from the default)
class AppSetting(Base):
    __tablename__ = "app_settings"

    key = Column(String, primary_key=True)
    value = Column(Text, nullable=False)                          # JSON
    updated_at = Column(DateTime, default=datetime.utcnow)


# WhatsApp: what happened when an alert was sent (one row per alert)
class AlertDelivery(Base):
    __tablename__ = "alert_deliveries"

    id = Column(Integer, primary_key=True, index=True)
    violation_id = Column(Integer, nullable=False, unique=True, index=True)
    status = Column(String, nullable=False, default="pending")   # pending | sent | partial | failed
    attempts = Column(Integer, nullable=False, default=0)
    last_error = Column(String, nullable=True)
    sent_to = Column(Text, nullable=True)                         # JSON list of masked numbers
    message_ids = Column(Text, nullable=True)                     # JSON {WhatsApp message id: masked number}
    receipts = Column(Text, nullable=True)                        # JSON {masked number: sent|delivered|read|failed}
    updated_at = Column(DateTime, default=datetime.utcnow)


# WhatsApp: one row per day the daily report was sent (day = local date, YYYY-MM-DD)
class ReportLog(Base):
    __tablename__ = "report_log"

    id = Column(Integer, primary_key=True, index=True)
    day = Column(String, nullable=False, unique=True, index=True)
    status = Column(String, nullable=False)                       # sent | partial | failed
    detail = Column(String, nullable=True)
    sent_at = Column(DateTime, default=datetime.utcnow)


# Metrics: a violation a person saw that VIGIL did not raise (for recall)
class MissedEvent(Base):
    __tablename__ = "missed_events"

    id = Column(Integer, primary_key=True, index=True)
    camera_id = Column(Integer, nullable=False, index=True)
    violation_type = Column(String, nullable=True)
    note = Column(String, nullable=True)
    occurred_at = Column(DateTime, nullable=False, index=True)   # server local time
    created_at = Column(DateTime, default=datetime.utcnow)


# Camera health history table
class CameraHealthHistory(Base):
    __tablename__ = "camera_health_history"

    id = Column(Integer, primary_key=True, index=True)

    camera_id = Column(
        Integer,
        ForeignKey("cameras.id", ondelete="CASCADE"),
        nullable=False
    )

    status = Column(String, nullable=False)

    recorded_at = Column(
        DateTime,
        default=datetime.utcnow,
        nullable=False
    )

    camera = relationship("Camera")


# Zones drawn on a camera's picture (polygon = JSON [[x, y], ...], 0-1 fractions of the frame)
class CameraZone(Base):
    __tablename__ = "camera_zones"

    id = Column(Integer, primary_key=True, index=True)
    camera_id = Column(Integer, nullable=False, index=True)
    name = Column(String, nullable=False)
    kind = Column(String, nullable=False, default="area")     # area | gate | exit | desk
    polygon = Column(Text, nullable=False)
    # A person staying in an "area" zone raises a scene alert with a clip
    alert_on_entry = Column(Boolean, nullable=False, default=True)
    created_at = Column(DateTime, default=datetime.utcnow)


# Office desk activity: seconds per area per local day (app/activity.py)
class DeskActivity(Base):
    __tablename__ = "desk_activity"

    id = Column(Integer, primary_key=True, index=True)
    camera_id = Column(Integer, nullable=False, index=True)
    zone_id = Column(Integer, nullable=False, index=True)
    day = Column(String, nullable=False)                      # YYYY-MM-DD
    desk_seconds = Column(Float, nullable=False, default=0.0)
    phone_seconds = Column(Float, nullable=False, default=0.0)
    away_seconds = Column(Float, nullable=False, default=0.0)


# Face recognition: people an administrator enrolled, with their consent (app/identity)
class StaffMember(Base):
    __tablename__ = "staff_members"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String, nullable=False)
    consent_by = Column(String, nullable=False)               # who recorded it
    consent_at = Column(DateTime, nullable=False)


class StaffFace(Base):
    __tablename__ = "staff_faces"

    id = Column(Integer, primary_key=True, index=True)
    staff_id = Column(Integer, nullable=False, index=True)
    vector = Column(Text, nullable=False)                     # encrypted face numbers
    thumbnail = Column(Text, nullable=False)                  # encrypted small face picture


# Scene log: one row per visit of a tracked person to a zone (UTC times)
class ZoneVisit(Base):
    __tablename__ = "zone_visits"

    id = Column(Integer, primary_key=True, index=True)
    camera_id = Column(Integer, nullable=False, index=True)
    zone_id = Column(Integer, nullable=False, index=True)
    track_id = Column(Integer, nullable=False)
    entered_at = Column(DateTime, nullable=False, index=True)
    last_seen = Column(DateTime, nullable=False)
    left_at = Column(DateTime, nullable=True)
    ppe = Column(Text, nullable=True)                          # JSON {"helmet": "yes", ...}
    ppe_at = Column(DateTime, nullable=True)
    person_no = Column(Integer, nullable=True)      # industrial sites: the same on every camera


# Scene log: the state of a gate or exit, written when it changes
class ZoneState(Base):
    __tablename__ = "zone_states"

    id = Column(Integer, primary_key=True, index=True)
    camera_id = Column(Integer, nullable=False, index=True)
    zone_id = Column(Integer, nullable=False, index=True)
    state = Column(String, nullable=False)                     # open | closed | blocked
    observed_at = Column(DateTime, nullable=False, index=True)


# Industrial sites: unnamed "Person #n" followed across cameras (app/identity/tags.py).
# Temporary: deleted once not seen for TAG_KEEP_HOURS.
class PersonTag(Base):
    __tablename__ = "person_tags"
    __table_args__ = {"sqlite_autoincrement": True}           # a number is never given out again

    id = Column(Integer, primary_key=True)                    # the person's number
    first_seen = Column(DateTime, nullable=False)
    last_seen = Column(DateTime, nullable=False, index=True)
    looks = Column(Text, nullable=True)                       # encrypted appearance numbers
    faces = Column(Text, nullable=True)                       # encrypted face numbers


class PersonSighting(Base):
    __tablename__ = "person_sightings"

    id = Column(Integer, primary_key=True, index=True)
    tag_id = Column(Integer, nullable=False, index=True)
    camera_id = Column(Integer, nullable=False, index=True)
    first_seen = Column(DateTime, nullable=False)
    last_seen = Column(DateTime, nullable=False)
    clip = Column(Text, nullable=True)                        # encrypted short MP4 of the person
