"""Learning that runs by itself, up to the points where a person decides.

    new frames      are labelled by Claude, within the daily limit
    enough labels   train a new model (only on a server with a GPU)
    a better model  is tried silently beside the current one

A person still labels what Claude is unsure of and the test frames, checks some of
its work blind, and approves every new model. Nothing here changes what raises alerts.
"""
import json
import logging
import subprocess
import sys
import threading
import time
from pathlib import Path

from app.detector import config, llm_client
from app.learning import autolabel, dataset, registry, safety, train

logger = logging.getLogger(__name__)

TICK = 60.0
TRAIN_CHECK = 3600.0
BACK_OFF = 3600.0                       # after repeated failures to label
TRAIN_TIMEOUT = 6 * 3600

_thread = None
_stop = threading.Event()
_training: subprocess.Popen | None = None
_training_started = 0.0


def _state_path() -> Path:
    return dataset.SAMPLES.parent / "training.json"


def _trained_at() -> dict:
    try:
        return json.loads(_state_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def has_gpu() -> bool:
    import torch
    return torch.cuda.is_available()


def due() -> tuple[str, int] | None:
    """(item, frames to train on) for one item with enough new labels, or None."""
    rows, done, waiting = dataset.all_samples(), _trained_at(), registry.candidates()
    for name in safety.ITEMS:
        if name in waiting:             # someone still has to decide about the last one
            continue
        with_it = [i for i, boxes in train.examples(rows, name) if boxes]
        test = sum(1 for i in with_it if train.is_test(i))
        count = len(with_it) - test
        if (count >= config.MIN_TRAIN and test >= config.MIN_TEST
                and count - done.get(name, 0) >= (config.RETRAIN_EVERY if name in done else 0)):
            return name, count
    return None


def _train_if_due() -> None:
    global _training, _training_started
    if _training is not None:
        if _training.poll() is None:
            if time.time() - _training_started > TRAIN_TIMEOUT:
                _training.kill()
            return
        logger.info("[learning] training finished (exit %s)", _training.returncode)
        _training = None
    if not config.AUTO_TRAIN or not has_gpu():
        return
    found = due()
    if not found:
        return
    name, count = found
    # noted before starting: a run that fails is not repeated until there is more data
    _state_path().parent.mkdir(parents=True, exist_ok=True)
    _state_path().write_text(json.dumps(dict(_trained_at(), **{name: count})), encoding="utf-8")
    logger.info("[learning] training a new %s detector on %d frames", name, count)
    _training_started = time.time()
    _training = subprocess.Popen([sys.executable, "-m", "app.learning.train", "--object", name],
                                 cwd=Path(__file__).resolve().parents[2])


def _run() -> None:
    next_train, failed_until = 0.0, 0.0
    while not _stop.wait(TICK):
        try:
            state = autolabel.progress()
            if state["error"] and not state["running"] and failed_until == 0.0:
                failed_until = time.time() + BACK_OFF
            if (config.AUTO_LABEL and llm_client.is_configured() and not state["running"] and state["waiting"]
                    and state["today"] < state["limit"] and time.time() >= failed_until):
                failed_until = 0.0
                autolabel.start()
            if time.time() >= next_train or _training is not None:
                next_train = time.time() + TRAIN_CHECK
                _train_if_due()
        except Exception:
            logger.exception("[learning] background step failed")


def start() -> None:
    global _thread
    if _thread is None or not _thread.is_alive():
        _stop.clear()
        _thread = threading.Thread(target=_run, daemon=True, name="vigil-learning")
        _thread.start()


def stop() -> None:
    _stop.set()
    if _training is not None and _training.poll() is None:
        _training.kill()
