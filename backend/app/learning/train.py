"""Train a detector for one object from the labelled frames, and gate it.

    python -m app.learning.train --object safety_helmet            (from backend/)
    python -m app.learning.train --object safety_helmet --rollback

The test frames are picked by their id, so a frame never moves between training
and testing. The new model and the one in use are both scored on them (AP at
IoU 0.5), and the new one replaces it only when it scores higher.
"""
import argparse
import hashlib
import shutil
import sys
from datetime import datetime
from pathlib import Path

from app.detector import config
from app.learning import dataset, registry, safety

MARGIN = 0.01                       # the new model must be better by at least this
WORK = dataset.SAMPLES.parent / "training"


def is_test(sample_id: str) -> bool:
    return int(hashlib.sha1(sample_id.encode()).hexdigest(), 16) % 5 == 0


def examples(rows: list[dict], name: str) -> list[tuple[str, list]]:
    """[(sample id, boxes of this object)]. A frame with no box is an example of
    the object not being there. People's labels come first; Claude's are used for
    training only, and only for items its blind checks have earned that for."""
    name = safety.canonical(name)
    trusted = name in dataset.trusted()
    out = []
    for r in rows:
        if r.get("labels") is not None:
            labels, objects = r["labels"], r.get("objects") or []
        elif trusted and r.get("auto") and not is_test(r["id"]):
            labels, objects = r["auto"]["labels"], r["auto"]["objects"]
        else:
            continue
        if name in {safety.canonical(o) for o in objects}:
            out.append((r["id"], [b["box"] for b in labels
                                  if safety.canonical(b["object"]) == name]))
    return out


def iou(a, b) -> float:
    w = max(0.0, min(a[2], b[2]) - max(a[0], b[0]))
    h = max(0.0, min(a[3], b[3]) - max(a[1], b[1]))
    inter = w * h
    union = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter
    return inter / union if union > 0 else 0.0


def ap50(predictions: list[list[tuple[float, list]]], truths: list[list]) -> float:
    """Average precision at IoU 0.5. Per image: [(score, box)] and [box]."""
    total = sum(len(t) for t in truths)
    if not total:
        return 0.0
    ranked = sorted(((s, i, b) for i, preds in enumerate(predictions) for s, b in preds),
                    key=lambda x: -x[0])
    used = [set() for _ in truths]
    hits = []
    for _, i, box in ranked:
        best, index = 0.5, None
        for j, truth in enumerate(truths[i]):
            overlap = iou(box, truth)
            if j not in used[i] and overlap >= best:
                best, index = overlap, j
        if index is not None:
            used[i].add(index)
        hits.append(index is not None)
    precision, recall, tp = [], [], 0
    for n, hit in enumerate(hits, 1):
        tp += hit
        precision.append(tp / n)
        recall.append(tp / total)
    for k in range(len(precision) - 2, -1, -1):         # precision envelope
        precision[k] = max(precision[k], precision[k + 1])
    area, last = 0.0, 0.0
    for p, r in zip(precision, recall):
        area += (r - last) * p
        last = r
    return area


def predict(model_path: Path, class_name: str, test: list) -> tuple[list, list]:
    """-> (predictions, truths) per test frame, boxes as fractions."""
    from ultralytics import YOLO
    task = "segment" if "seg" in model_path.name else "detect"
    model = YOLO(str(model_path), task=task)
    predictions, truths = [], []
    for sample_id, boxes in test:
        result = model.predict(str(dataset.image_path(sample_id)), imgsz=config.OBJECT_IMGSZ,
                               conf=0.001, verbose=False)[0]
        preds = []
        if result.boxes is not None:
            for box, conf, cls in zip(result.boxes.xyxyn.cpu().numpy(),
                                      result.boxes.conf.cpu().numpy(),
                                      result.boxes.cls.cpu().numpy()):
                if result.names[int(cls)] == class_name:
                    preds.append((float(conf), [float(v) for v in box]))
        predictions.append(preds)
        truths.append(boxes)
    return predictions, truths


def at_alert_score(predictions: list, truths: list) -> tuple[float, int]:
    """(share of real items found, boxes where there is nothing) at the score an alert uses."""
    found = false = 0
    for preds, boxes in zip(predictions, truths):
        left = list(boxes)
        for _, box in sorted((p for p in preds if p[0] >= config.CODE_MIN_SCORE),
                             key=lambda p: -p[0]):
            match = next((t for t in left if iou(box, t) >= 0.5), None)
            if match is None:
                false += 1
            else:
                left.remove(match)
                found += 1
    total = sum(len(t) for t in truths)
    return (found / total if total else 0.0), false


def passes(old: tuple[float, float, int], new: tuple[float, float, int]) -> bool:
    """(AP50, recall, false boxes). Better overall, and worse in neither way: a missed
    helmet is a false alarm, an imagined one is a missed violation."""
    return new[0] >= old[0] + MARGIN and new[1] >= old[1] and new[2] <= old[2]


def current_model(name: str) -> tuple[Path, str]:
    """(model, its class name) that detects this object today."""
    from app.detector.engine import phrase
    from app.detector.objects import coco_name, detectors

    trained = registry.active(name)
    if trained is not None:
        return trained, name
    key = ("coco", (name,)) if coco_name(name) else ("open", (name,))
    loaded = detectors._build(key)              # builds and exports it if needed
    return Path(loaded.model.ckpt_path or loaded.model.model), (coco_name(name) or phrase(name))


def write_dataset(name: str, train: list, test: list) -> Path:
    root = WORK / name
    shutil.rmtree(root, ignore_errors=True)
    for split, rows in (("train", train), ("val", test)):
        images, labels = root / "images" / split, root / "labels" / split
        images.mkdir(parents=True)
        labels.mkdir(parents=True)
        for sample_id, boxes in rows:
            shutil.copy(dataset.image_path(sample_id), images / f"{sample_id}.jpg")
            (labels / f"{sample_id}.txt").write_text("".join(
                f"0 {(b[0] + b[2]) / 2:.6f} {(b[1] + b[3]) / 2:.6f} "
                f"{b[2] - b[0]:.6f} {b[3] - b[1]:.6f}\n" for b in boxes), encoding="utf-8")
    spec = root / "data.yaml"
    spec.write_text(f"path: {root.as_posix()}\ntrain: images/train\nval: images/val\n"
                    f"names:\n  0: {name}\n", encoding="utf-8")
    return spec


def run(name: str, epochs: int) -> bool:
    name = safety.canonical(name)
    rows = examples(dataset.all_samples(), name)
    train = [r for r in rows if not is_test(r[0])]
    test = [r for r in rows if is_test(r[0])]
    positives = sum(1 for _, b in train if b), sum(1 for _, b in test if b)
    if positives[0] < config.MIN_TRAIN or positives[1] < config.MIN_TEST:
        print(f"Not enough labelled frames showing '{name}': {positives[0]} to train on "
              f"(need {config.MIN_TRAIN}) and {positives[1]} to test on (need "
              f"{config.MIN_TEST}). Label more on the Training page.")
        return False

    old_path, old_class = current_model(name)
    spec = write_dataset(name, train, test)

    from ultralytics import YOLO
    model = YOLO(str(registry.MODELS_DIR / config.COCO_MODEL))
    result = model.train(data=str(spec), epochs=epochs, imgsz=config.OBJECT_IMGSZ,
                         project=str(WORK / "runs"), name=name, exist_ok=True,
                         workers=0, plots=False)
    best = Path(result.save_dir) / "weights" / "best.pt"
    exported = Path(YOLO(str(best)).export(format="onnx", imgsz=config.OBJECT_IMGSZ))
    out = registry.MODELS_DIR / "trained" / f"{name}-{datetime.now():%Y%m%d-%H%M%S}.onnx"
    out.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(exported, out)

    results = []
    for path, class_name in ((old_path, old_class), (out, name)):
        predictions, truths = predict(path, class_name, test)
        results.append((ap50(predictions, truths), *at_alert_score(predictions, truths)))
    for title, (ap, recall, false) in zip(("In use", "New"), results):
        print(f"{title}: AP50 {ap:.3f}, found {recall:.0%}, {false} false boxes "
              f"on {len(test)} test frames.")
    if not passes(*results):
        out.unlink()
        print("The new model is not better. Nothing changed.")
        return False
    registry.set_candidate(name, out, results[1][0], results[0][0])
    print(f"{out.name} passed. It now runs silently beside the current one; approve it "
          "on the Training page.")
    return True


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--object", help="object name, e.g. safety_helmet")
    parser.add_argument("--all", action="store_true", help="every safety item with enough labels")
    parser.add_argument("--epochs", type=int, default=50)
    parser.add_argument("--rollback", action="store_true", help="go back to the previous model")
    args = parser.parse_args(argv)
    if args.all:
        done = [run(name, args.epochs) for name in safety.ITEMS]
        return 0 if any(done) else 1
    if not args.object or not args.object.replace("_", "").isalnum():
        parser.error("object names are letters, digits and underscores")
    if args.rollback:
        now = registry.rollback(args.object)
        print(f"Now using {now or 'the general detector'}. Restart the backend.")
        return 0
    return 0 if run(args.object, args.epochs) else 1


if __name__ == "__main__":
    sys.exit(main())
