"""Where the action is in a gameplay clip, as coarse column/row profiles over time.

Characters, hit sparks and effects are both more colourful and more animated
than stages, so each sampled frame is scored by saturation plus change since
the previous sample. The score is summed into a column profile (and a row
profile) that the renderer uses to place a fixed crop on the action.
"""

from __future__ import annotations

import cv2
import numpy as np

from . import media

SAMPLE_FPS = 5.0
COLS = 64
ROWS = 36


def profile_clip(path, info: dict) -> dict:
    w, h = 256, max(2, int(round(info["height"] * 256 / max(1, info["width"]) / 2)) * 2)
    prev = None
    cols, rows = [], []
    for f in media.read_frames(path, 0, info["duration"] + 1, SAMPLE_FPS, (w, h)):
        hsv = cv2.cvtColor(f, cv2.COLOR_BGR2HSV)
        sat = hsv[..., 1].astype(np.float32) / 255
        sat[hsv[..., 2] < 40] = 0
        score = np.clip((sat - 0.15) / 0.4, 0, 1)
        g = cv2.GaussianBlur(cv2.cvtColor(f, cv2.COLOR_BGR2GRAY), (5, 5), 0).astype(np.float32)
        if prev is not None:
            diff = np.abs(g - prev)
            # a panning game camera moves everything a little; keep only strong change
            diff = np.clip((diff - np.percentile(diff, 70) - 8) / 30, 0, 1)
            score = score + diff
        prev = g
        c = cv2.resize(score.sum(axis=0)[None, :], (COLS, 1), interpolation=cv2.INTER_AREA).ravel()
        r = cv2.resize(score.sum(axis=1)[:, None], (1, ROWS), interpolation=cv2.INTER_AREA).ravel()
        cols.append(c)
        rows.append(r)
    if not cols:
        return {}
    c, r = np.array(cols), np.array(rows)
    c = np.round(255 * c / max(1e-6, c.max())).astype(int)
    r = np.round(255 * r / max(1e-6, r.max())).astype(int)
    return {"fps": SAMPLE_FPS, "cols": c.tolist(), "rows": r.tolist()}


def place(profile: dict, t0: float, t1: float, view_w: float) -> tuple[float, float]:
    """Centre (x, y in 0-1) of a crop `view_w` wide (0-1) that holds the most action
    between source times t0 and t1. Fixed for the whole shot."""
    fps = profile["fps"]
    cols = np.array(profile["cols"], float)
    rows = np.array(profile["rows"], float)
    i0 = min(len(cols) - 1, max(0, int(t0 * fps)))
    i1 = min(len(cols), max(i0 + 1, int(np.ceil(t1 * fps)) + 1))
    col = cols[i0:i1].sum(axis=0)
    row = rows[i0:i1].sum(axis=0)
    cy = float((row * (np.arange(ROWS) + 0.5)).sum() / row.sum()) / ROWS if row.sum() > 0 else 0.5
    if col.sum() <= 0 or view_w >= 1:
        return 0.5, cy
    k = max(1, int(round(view_w * COLS)))
    sums = np.convolve(col, np.ones(k), mode="valid")
    best = sums.max()
    # among near-best windows, prefer the one centred on the action's middle
    mass = float((col * (np.arange(COLS) + 0.5)).sum() / col.sum())
    cands = np.nonzero(sums >= best * 0.97)[0]
    start = min(cands, key=lambda s: abs(s + k / 2 - mass))
    return (start + k / 2) / COLS, cy
