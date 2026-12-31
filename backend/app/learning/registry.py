"""Which trained model is in use for each object, with the one before it kept for rollback.

backend/models/registry.json:
    {"safety_helmet": {"active": "trained/safety_helmet-....onnx", "previous": null,
                       "score": 0.81, "history": [...]}}
Paths are relative to backend/models/.
"""
import json
import os
from datetime import datetime, timezone
from pathlib import Path

MODELS_DIR = Path(__file__).resolve().parents[2] / "models"
PATH = MODELS_DIR / "registry.json"


def load() -> dict:
    try:
        return json.loads(PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save(data: dict) -> None:
    PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    os.replace(tmp, PATH)       # readers see the old file or the new one, never half


def active(name: str) -> Path | None:
    """The trained model in use for this object, if there is one."""
    entry = load().get(name)
    if not entry or not entry.get("active"):
        return None
    path = MODELS_DIR / entry["active"]
    return path if path.exists() else None


def promote(name: str, model: Path, score: float, beaten: float) -> None:
    data = load()
    entry = data.get(name) or {"active": None, "history": []}
    entry["previous"] = entry.get("active")
    entry["active"] = model.relative_to(MODELS_DIR).as_posix()
    entry["score"] = round(score, 4)
    entry["history"] = (entry.get("history") or []) + [{
        "model": entry["active"], "score": round(score, 4), "beat": round(beaten, 4),
        "at": datetime.now(timezone.utc).isoformat()}]
    data[name] = entry
    _save(data)


def set_candidate(name: str, model: Path, score: float, beaten: float) -> None:
    """A model that passed the test but that nobody has approved yet."""
    data = load()
    entry = data.get(name) or {"active": None, "history": []}
    entry["candidate"] = {"model": model.relative_to(MODELS_DIR).as_posix(),
                          "score": round(score, 4), "beat": round(beaten, 4)}
    data[name] = entry
    _save(data)


def candidates() -> dict[str, dict]:
    return {name: e["candidate"] for name, e in load().items()
            if e.get("candidate") and (MODELS_DIR / e["candidate"]["model"]).exists()}


def approve(name: str) -> str:
    found = candidates().get(name)
    if not found:
        raise KeyError(name)
    promote(name, MODELS_DIR / found["model"], found["score"], found["beat"])
    reject(name, keep_file=True)
    return found["model"]


def reject(name: str, keep_file: bool = False) -> None:
    data = load()
    found = (data.get(name) or {}).pop("candidate", None)
    if not found:
        raise KeyError(name)
    if not keep_file:
        (MODELS_DIR / found["model"]).unlink(missing_ok=True)
    _save(data)


def rollback(name: str) -> str | None:
    """Go back to the model before this one. With none before it, the object is
    detected by the general models again. Returns what is now in use."""
    data = load()
    entry = data.get(name)
    if not entry:
        raise KeyError(name)
    entry["active"], entry["previous"] = entry.get("previous"), None
    entry.pop("score", None)
    _save(data)
    return entry["active"]
