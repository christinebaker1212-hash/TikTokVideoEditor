"""Measure reference TikToks and turn the measurements into a style preset."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import cv2
import numpy as np

from . import media
from .clips import contact_sheet

STYLES_DIR = Path(__file__).resolve().parent.parent / "styles"


def load_style(name_or_path: str | None) -> dict:
    default = json.loads((STYLES_DIR / "default.json").read_text())
    if not name_or_path or name_or_path == "default":
        return default
    p = Path(name_or_path)
    if not p.exists():
        p = STYLES_DIR / f"{name_or_path}.json"
    if not p.exists():
        raise FileNotFoundError(f"style '{name_or_path}' not found (looked in {STYLES_DIR})")
    return merge(default, json.loads(p.read_text()))


def merge(base: dict, over: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = merge(out[k], v)
        else:
            out[k] = v
    return out


# --------------------------------------------------------------------- analysis

def _hist(hsv: np.ndarray) -> np.ndarray:
    h = cv2.calcHist([hsv], [0, 1, 2], None, [16, 6, 6], [0, 180, 0, 256, 0, 256])
    return cv2.normalize(h, h).flatten()


def _scale_between(a: np.ndarray, b: np.ndarray) -> tuple[float, float, float] | None:
    """Similarity transform a->b from tracked corners: (scale, dx, dy)."""
    pts = cv2.goodFeaturesToTrack(a, 150, 0.01, 6)
    if pts is None or len(pts) < 12:
        return None
    nxt, st, _ = cv2.calcOpticalFlowPyrLK(a, b, pts, None, winSize=(15, 15), maxLevel=2)
    good = st.ravel() == 1
    if good.sum() < 10:
        return None
    M, inl = cv2.estimateAffinePartial2D(pts[good], nxt[good], method=cv2.RANSAC,
                                         ransacReprojThreshold=2.0)
    if M is None or inl is None or inl.sum() < 8:
        return None
    s = float(np.hypot(M[0, 0], M[1, 0]))
    return s, float(M[0, 2]), float(M[1, 2])


def _band_profile(frames: list[np.ndarray]) -> dict:
    """Find a sharp horizontal band (gameplay strip) over a blurred/black background."""
    tops, bots, bg_dark, found = [], [], [], 0
    for f in frames:
        g = cv2.cvtColor(f, cv2.COLOR_BGR2GRAY)
        lap = np.abs(cv2.Laplacian(g, cv2.CV_32F))
        prof = cv2.blur(lap.mean(axis=1)[:, None], (1, 9)).ravel()
        thr = max(2.0, 0.3 * np.percentile(prof, 90))
        sharp = prof > thr
        h = len(sharp)
        # longest sharp run
        best, cur, start, best_s = 0, 0, 0, 0
        for i, v in enumerate(sharp):
            if v:
                if cur == 0:
                    start = i
                cur += 1
                if cur > best:
                    best, best_s = cur, start
            else:
                cur = 0
        if 0.2 * h < best < 0.85 * h:
            found += 1
            tops.append(best_s / h)
            bots.append((best_s + best) / h)
            outside = np.concatenate([g[: best_s], g[best_s + best:]])
            bg_dark.append(float(outside.mean()) < 22 if outside.size else False)
    if not frames or found < 0.5 * len(frames):
        return {"band": False}
    if np.std(tops) > 0.04 or np.std(bots) > 0.04:  # a real band layout does not move
        return {"band": False}
    top, bot = float(np.median(tops)), float(np.median(bots))
    return {"band": True, "band_height": round(bot - top, 3), "band_y": round((top + bot) / 2, 3),
            "background": "black" if np.mean(bg_dark) > 0.5 else "blur"}


def analyse_reference(path: Path, sheet_dir: Path, log=print) -> dict:
    info = media.probe(path)
    fps = min(30.0, info["fps"] or 30.0)
    w, h = media.fit_size(info["width"], info["height"], 270, 480)
    prev_hist = prev_gray = None
    lumas, cut_frames, flash_frames = [], [], []
    frames_small = []
    for i, f in enumerate(media.read_frames(path, 0, info["duration"] + 1, fps, (w, h))):
        hsv = cv2.cvtColor(f, cv2.COLOR_BGR2HSV)
        g = cv2.cvtColor(f, cv2.COLOR_BGR2GRAY)
        hist = _hist(hsv)
        lumas.append(float(g.mean()))
        if prev_hist is not None:
            d = cv2.compareHist(prev_hist, hist, cv2.HISTCMP_BHATTACHARYYA)
            mad = float(np.abs(g.astype(np.int16) - prev_gray).mean())
            if (d > 0.35 and mad > 10) or d > 0.55:
                cut_frames.append(i)
        prev_hist, prev_gray = hist, g.astype(np.int16)
        frames_small.append(f)
    n = len(frames_small)
    if n < 2:
        raise ValueError(f"could not read frames from {path}")
    lum = np.array(lumas)
    # flashes: short bright spikes
    for i in range(1, n - 1):
        if lum[i] > 200 and lum[i] - min(lum[max(0, i - 4)], lum[min(n - 1, i + 4)]) > 60:
            if not flash_frames or i - flash_frames[-1] > 6:
                flash_frames.append(i)
    # merge cut detections closer than 4 frames (transitions span several frames)
    cuts = []
    for c in cut_frames:
        if not cuts or c - cuts[-1] > 4:
            cuts.append(c)
    bounds = [0] + cuts + [n]
    shot_lens = np.diff(bounds) / fps
    shots = list(zip(bounds[:-1], bounds[1:]))

    # camera motion inside shots
    push_shots, punches, zoom_rates = 0, 0, []
    for a, b in shots:
        if b - a < 6:
            continue
        grays = [cv2.cvtColor(frames_small[k], cv2.COLOR_BGR2GRAY) for k in range(a + 1, b - 1)]
        total_log = 0.0
        step = 2
        for k in range(0, len(grays) - step, step):
            r = _scale_between(grays[k], grays[k + step])
            if r is None:
                continue
            s = r[0]
            if abs(s - 1) > 0.035:
                punches += 1
            elif abs(s - 1) < 0.03:
                total_log += np.log(s)
        dur = (b - a) / fps
        rate = total_log / max(dur, 1e-3)
        zoom_rates.append(rate)
        if abs(total_log) > 0.03:
            push_shots += 1

    # framing, colour, vignette on sampled frames
    idx = np.linspace(0, n - 1, min(16, n)).astype(int)
    samples = [frames_small[i] for i in idx]
    band = _band_profile(samples) if info["height"] > info["width"] else {"band": False}
    sats, cons, lums, vig = [], [], [], []
    for f in samples:
        hsv = cv2.cvtColor(f, cv2.COLOR_BGR2HSV)
        g = cv2.cvtColor(f, cv2.COLOR_BGR2GRAY).astype(np.float32)
        sats.append(hsv[..., 1].mean() / 255)
        cons.append(g.std() / 255)
        lums.append(g.mean() / 255)
        hh, ww = g.shape
        ch, cw = hh // 6, ww // 6
        corners = np.mean([g[:ch, :cw].mean(), g[:ch, -cw:].mean(), g[-ch:, :cw].mean(), g[-ch:, -cw:].mean()])
        centre = g[hh // 3: 2 * hh // 3, ww // 3: 2 * ww // 3].mean()
        vig.append(corners / max(1.0, centre))

    # contact sheet: one frame per shot
    sheet_dir.mkdir(parents=True, exist_ok=True)
    picks = []
    for (a, b), L in list(zip(shots, shot_lens))[:30]:
        picks.append((f"{a / fps:.1f}s  ({L:.1f}s)", frames_small[(a + b) // 2]))
    sheet = sheet_dir / f"{path.stem}.jpg"
    contact_sheet(picks, sheet, cols=6, cell_w=200, title=f"{path.name}: {len(shots)} shots")

    res = {
        "file": path.name, "duration": round(info["duration"], 2),
        "width": info["width"], "height": info["height"], "fps": round(info["fps"], 2),
        "shots": len(shots), "cuts_per_min": round(60 * len(cuts) / max(info["duration"], 1e-3), 1),
        "shot_median": round(float(np.median(shot_lens)), 2),
        "shot_p10": round(float(np.percentile(shot_lens, 10)), 2),
        "shot_p90": round(float(np.percentile(shot_lens, 90)), 2),
        "push_share": round(push_shots / max(1, len(zoom_rates)), 2),
        "zoom_rate": round(float(np.median(np.abs(zoom_rates))) if zoom_rates else 0.0, 3),
        "punches_per_min": round(60 * punches / max(info["duration"], 1e-3), 1),
        "flashes": len(flash_frames), "flash_share": round(len(flash_frames) / max(1, len(cuts)), 2),
        "layout": band,
        "color": {"saturation": round(float(np.median(sats)), 3),
                  "contrast": round(float(np.median(cons)), 3),
                  "luma": round(float(np.median(lums)), 3),
                  "corner_ratio": round(float(np.median(vig)), 3)},
        "sheet": str(sheet),
    }
    if info["has_audio"]:
        res["speech"] = speech_pacing(path, log)
    return res


def speech_pacing(path: Path, log=print) -> dict:
    try:
        from .transcribe import whisper_words
        words = whisper_words(path, model_size="base.en")
    except Exception as exc:  # no speech model available: skip, not fatal
        log(f"    (speech pacing skipped: {exc})")
        return {}
    if len(words) < 5:
        return {"words": len(words)}
    gaps = np.array([b["start"] - a["end"] for a, b in zip(words, words[1:])])
    span = words[-1]["end"] - words[0]["start"]
    return {"words": len(words), "wpm": round(60 * len(words) / max(span, 1e-3)),
            "pause_p75": round(float(np.percentile(gaps, 75)), 3),
            "pause_p95": round(float(np.percentile(gaps, 95)), 3)}


def build_style(name: str, analyses: list[dict]) -> dict:
    base = json.loads((STYLES_DIR / "default.json").read_text())
    st = copy.deepcopy(base)
    st["name"] = name
    st["description"] = f"Built from {len(analyses)} reference video(s): " + \
        ", ".join(a["file"] for a in analyses)

    def med(key, sub=None):
        vals = [(a[sub][key] if sub else a[key]) for a in analyses if (a.get(sub) if sub else True)]
        vals = [v for v in vals if v is not None]
        return float(np.median(vals)) if vals else None

    m = med("shot_median")
    st["pacing"]["median_shot"] = round(min(5.0, max(0.6, m)), 2)
    st["pacing"]["min_shot"] = round(min(st["pacing"]["median_shot"] * 0.8,
                                         max(0.4, med("shot_p10") * 0.9)), 2)
    st["pacing"]["max_shot"] = round(max(st["pacing"]["median_shot"] * 1.5,
                                         min(8.0, med("shot_p90") * 1.2)), 2)

    st["motion"]["push_prob"] = round(min(0.95, max(0.1, med("push_share"))), 2)
    st["motion"]["push_amount"] = round(min(0.2, max(0.03, med("zoom_rate") * st["pacing"]["median_shot"])), 3)
    ppm = med("punches_per_min")
    st["motion"]["punch_zoom"] = 1.18 if ppm and ppm > 3 else 1.12

    fl = med("flash_share") or 0
    st["transitions"] = {"cut": round(max(0.4, 1 - fl - 0.1), 2), "flash": round(min(0.4, fl), 2),
                         "whip": 0.05, "pop": 0.05, "fade": 0.0}

    bands = [a["layout"] for a in analyses if a["layout"].get("band")]
    if bands and len(bands) >= len(analyses) / 2:
        g = st["layout"]["gameplay"]
        g["mode"] = "band"
        g["band_height"] = round(float(np.median([b["band_height"] for b in bands])), 3)
        g["band_y"] = round(float(np.median([b["band_y"] for b in bands])), 3)
        g["background"] = "black" if sum(b["background"] == "black" for b in bands) > len(bands) / 2 else "blur"
    else:
        st["layout"]["gameplay"]["mode"] = "full"

    gr = st["grade"]
    gr["target_saturation"] = round(med("saturation", "color"), 3)
    gr["target_contrast"] = round(med("contrast", "color"), 3)
    gr["target_luma"] = round(med("luma", "color"), 3)
    full_frame = [a for a in analyses if not a["layout"].get("band")]
    if full_frame:  # corners of a band layout are background, not vignette
        cr = float(np.median([a["color"]["corner_ratio"] for a in full_frame]))
        gr["vignette"] = round(min(0.5, max(0.0, (0.85 - cr) * 1.5)), 2)

    p95 = [a["speech"]["pause_p95"] for a in analyses if a.get("speech", {}).get("pause_p95") is not None]
    if p95:  # the longest pauses the references allow, roughly
        st["narration"]["max_pause"] = round(min(0.45, max(0.15, float(np.median(p95)) * 0.8)), 2)

    st["measured"] = analyses
    st["notes"] = ("Measured automatically. Look at the contact sheets and adjust layout, transitions "
                   "and marks by hand where the measurement missed something.")
    return st
