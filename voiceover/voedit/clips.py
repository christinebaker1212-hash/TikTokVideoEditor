"""Catalog the clip folder: names, kinds, activity over time, colour, contact sheets."""

from __future__ import annotations

import json
from pathlib import Path

import cv2
import numpy as np

from . import media
from .script import keywords
from .action import profile_clip

IRL_WORDS = {"irl", "real", "reallife", "cam", "camera", "phone", "selfie", "broll", "vlog",
             "face", "facecam", "me", "outside", "street", "life"}
GAMEPLAY_FOLDERS = {"gameplay", "game", "games", "footage"}
IRL_FOLDERS = {"irl", "real", "reallife", "broll", "life", "camera"}
ACTIVITY_STEP = 0.25  # seconds between activity samples


def clip_kind(rel: Path, info: dict, tokens: list[str]) -> str:
    folders = {p.lower() for p in rel.parts[:-1]}
    if folders & IRL_FOLDERS:
        return "irl"
    if folders & GAMEPLAY_FOLDERS:
        return "gameplay"
    if set(tokens) & IRL_WORDS:
        return "irl"
    if info["height"] > info["width"]:
        return "irl"
    return "gameplay"


def needs_action(clip: dict) -> bool:
    """Landscape gameplay video gets an action profile to place the vertical crop."""
    return clip["kind"] == "gameplay" and not clip.get("image") and clip["width"] > clip["height"]


def analyse_clip(path: Path, info: dict) -> dict:
    """Motion energy every ACTIVITY_STEP seconds, plus colour statistics."""
    w, h = media.fit_size(info["width"], info["height"], 160, 160)
    fps = 1.0 / ACTIVITY_STEP
    prev = None
    motion, luma, sats, stds = [], [], [], []
    for f in media.read_frames(path, 0, info["duration"] + 1, fps, (w, h)):
        g = cv2.cvtColor(f, cv2.COLOR_BGR2GRAY).astype(np.float32)
        hsv = cv2.cvtColor(f, cv2.COLOR_BGR2HSV)
        luma.append(float(g.mean()))
        stds.append(float(g.std()))
        sats.append(float(hsv[..., 1].mean() / 255.0))
        motion.append(0.0 if prev is None else float(np.abs(g - prev).mean()))
        prev = g
    if len(motion) > 1:
        motion[0] = motion[1]
    return {
        "activity": [round(m, 2) for m in motion],
        "luma": [round(v, 1) for v in luma],
        "color": {
            "luma": round(float(np.median(luma)) / 255, 3) if luma else 0.5,
            "contrast": round(float(np.median(stds)) / 255, 3) if stds else 0.2,
            "saturation": round(float(np.median(sats)), 3) if sats else 0.3,
        },
    }


def analyse_image(path: Path) -> tuple[dict, dict]:
    img = cv2.imread(str(path))
    if img is None:
        raise ValueError(f"cannot read image {path}")
    h, w = img.shape[:2]
    g = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)
    info = {"duration": 0.0, "width": w, "height": h, "fps": 0.0, "has_audio": False,
            "has_video": True}
    stats = {"activity": [], "luma": [],
             "color": {"luma": round(float(g.mean()) / 255, 3),
                       "contrast": round(float(g.std()) / 255, 3),
                       "saturation": round(float(hsv[..., 1].mean()) / 255, 3)}}
    return info, stats


def contact_sheet(frames: list[tuple[str, np.ndarray]], out: Path, cols: int = 4,
                  title: str | None = None, cell_w: int = 320) -> None:
    """Grid of labelled thumbnails."""
    if not frames:
        return
    cells = []
    for label, f in frames:
        h, w = f.shape[:2]
        s = cell_w / w
        cell = cv2.resize(f, (cell_w, max(2, int(h * s))), interpolation=cv2.INTER_AREA)
        cells.append((label, cell))
    cell_h = max(c.shape[0] for _, c in cells) + 28
    rows = (len(cells) + cols - 1) // cols
    top = 40 if title else 0
    sheet = np.full((top + rows * cell_h, cols * cell_w, 3), 24, np.uint8)
    if title:
        cv2.putText(sheet, title[:90], (8, 28), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (255, 255, 255), 2,
                    cv2.LINE_AA)
    for i, (label, cell) in enumerate(cells):
        r, c = divmod(i, cols)
        y, x = top + r * cell_h, c * cell_w
        sheet[y:y + cell.shape[0], x:x + cell_w] = cell
        for line_no, text in enumerate(wrap(label, cell_w // 9)[:2]):
            cv2.putText(sheet, text, (x + 4, y + cell.shape[0] + 12 + line_no * 13),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.4, (230, 230, 230), 1, cv2.LINE_AA)
    cv2.imwrite(str(out), sheet, [cv2.IMWRITE_JPEG_QUALITY, 85])


def wrap(text: str, width: int) -> list[str]:
    lines, cur = [], ""
    for word in text.split():
        if len(cur) + len(word) + 1 > width and cur:
            lines.append(cur)
            cur = word
        else:
            cur = f"{cur} {word}".strip()
    if cur:
        lines.append(cur)
    return lines


def catalog_project(project: Path, force: bool = False, log=print) -> dict:
    clips_dir = project / "clips"
    if not clips_dir.is_dir():
        raise FileNotFoundError(f"{clips_dir} not found: put your clips in a 'clips' folder")
    work = project / "work"
    sheets = work / "sheets"
    sheets.mkdir(parents=True, exist_ok=True)
    cat_path = work / "catalog.json"
    old = {}
    if cat_path.exists() and not force:
        old = {c["path"]: c for c in json.loads(cat_path.read_text()).get("clips", [])}

    files = sorted(p for p in clips_dir.rglob("*") if p.is_file() and
                   p.suffix.lower() in media.VIDEO_EXT | media.IMAGE_EXT)
    clips, used_ids = [], set()
    for p in files:
        rel = p.relative_to(project)
        stat = p.stat()
        key = {"size": stat.st_size, "mtime": stat.st_mtime}
        prev = old.get(str(rel))
        if prev and prev.get("key") == key:
            prev.pop("track", None)
            if needs_action(prev) and "action" not in prev:
                prev["action"] = profile_clip(p, {"width": prev["width"], "height": prev["height"],
                                                  "duration": prev["duration"]})
            clips.append(prev)
            used_ids.add(prev["id"])
            continue
        is_image = p.suffix.lower() in media.IMAGE_EXT
        try:
            if is_image:
                info, stats = analyse_image(p)
            else:
                info = media.probe(p)
                if not info["has_video"] or info["duration"] <= 0.05:
                    log(f"  skipping {rel}: no video stream")
                    continue
                stats = analyse_clip(p, info)
        except Exception as exc:  # unreadable file: report and carry on
            log(f"  skipping {rel}: {exc}")
            continue
        cid = base = p.stem
        n = 2
        while cid in used_ids:
            cid, n = f"{base}-{n}", n + 1
        used_ids.add(cid)
        tokens = keywords(" ".join(rel.with_suffix("").parts[1:]))
        entry = {
            "id": cid, "path": str(rel), "key": key, "image": is_image,
            "kind": clip_kind(rel.relative_to("clips"), info, tokens), "tokens": tokens,
            "duration": round(info["duration"], 3), "width": info["width"],
            "height": info["height"], "fps": round(info["fps"], 3),
            "has_audio": info.get("has_audio", False),
            "activity_step": ACTIVITY_STEP, **stats,
        }
        if needs_action(entry):
            entry["action"] = profile_clip(p, info)
        clips.append(entry)
        make_clip_sheet(project, entry, sheets / f"{cid}.jpg")
        log(f"  clip {cid}: {entry['kind']}, {entry['width']}x{entry['height']}, "
            f"{entry['duration']:.1f}s")
    catalog = {"clips": clips}
    cat_path.write_text(json.dumps(catalog, indent=1))
    overview = []
    for c in clips:
        f = first_frame(project, c)
        if f is not None:
            overview.append((f"{c['id']} ({c['kind']}, {c['duration']:.0f}s)", f))
    contact_sheet(overview, work / "clips_overview.jpg", cols=5, cell_w=240,
                  title=f"{len(clips)} clips")
    return catalog


def first_frame(project: Path, clip: dict) -> np.ndarray | None:
    path = project / clip["path"]
    if clip["image"]:
        return cv2.imread(str(path))
    size = media.fit_size(clip["width"], clip["height"], 480, 480)
    return media.grab_frame(path, min(1.0, clip["duration"] / 3), size)


def make_clip_sheet(project: Path, clip: dict, out: Path, n: int = 8) -> None:
    path = project / clip["path"]
    if clip["image"]:
        img = cv2.imread(str(path))
        contact_sheet([(clip["id"], img)], out, cols=1, cell_w=480)
        return
    size = media.fit_size(clip["width"], clip["height"], 480, 480)
    frames = []
    for i in range(n):
        t = clip["duration"] * (i + 0.5) / n
        f = media.grab_frame(path, t, size)
        if f is not None:
            frames.append((f"{t:.1f}s", f))
    contact_sheet(frames, out, cols=4, title=f"{clip['id']}  [{clip['kind']}]  {clip['duration']:.1f}s")
