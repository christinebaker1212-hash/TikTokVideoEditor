"""Find where the action is in gameplay clips, so a vertical crop can follow the fighters.

Same approach as the Combo Editor's tracker (src/tracking.rs): every frame is
scored with two foreground cues, then the column/row profile gives the extent
of the action.

* motion: difference to the previous frame after compensating the camera
  shift (phase correlation);
* colour: saturation, because stages (training mode especially) are far less
  saturated than the characters and their effects.
"""

from __future__ import annotations

import cv2
import numpy as np

from . import media

ANALYSIS_W = 320
TRACK_FPS = 10.0
PERCENTILE = 4.0


def _extent(profile: np.ndarray, pct: float = PERCENTILE) -> tuple[float, float, float]:
    total = float(profile.sum())
    if total <= 1e-6:
        return float("nan"), float("nan"), 0.0
    c = np.cumsum(profile) / total
    lo = int(np.searchsorted(c, pct / 100))
    hi = int(np.searchsorted(c, 1 - pct / 100))
    n = len(profile) - 1
    return min(lo, n) / n, min(hi, n) / n, total


def _fill(v: np.ndarray, fallback: float) -> np.ndarray:
    v = v.copy()
    ok = ~np.isnan(v)
    if not ok.any():
        return np.full_like(v, fallback)
    idx = np.arange(len(v))
    v[~ok] = np.interp(idx[~ok], idx[ok], v[ok])
    return v


def track_clip(path, info: dict) -> dict:
    w = ANALYSIS_W
    h = max(2, int(round(info["height"] * w / max(1, info["width"]) / 2)) * 2)
    win = cv2.createHanningWindow((w, h), cv2.CV_32F)
    kernel = np.ones((5, 5), np.uint8)
    prev_g = prev_thumb = None
    rows = []
    cuts = []
    for i, f in enumerate(media.read_frames(path, 0, info["duration"] + 1, TRACK_FPS, (w, h))):
        g = cv2.cvtColor(f, cv2.COLOR_BGR2GRAY).astype(np.float32)
        hsv = cv2.cvtColor(f, cv2.COLOR_BGR2HSV)
        sat = hsv[..., 1].astype(np.float32) / 255
        sat[hsv[..., 2] < 40] = 0
        score = np.clip((sat - 0.18) / 0.35, 0, 1)
        thumb = cv2.resize(g, (16, 9), interpolation=cv2.INTER_AREA)
        cut = prev_thumb is not None and float(np.abs(thumb - prev_thumb).mean()) > 40
        if cut:
            cuts.append(i)
        if prev_g is not None and not cut:
            (dx, dy), _ = cv2.phaseCorrelate(prev_g, g, win)
            M = np.float32([[1, 0, dx], [0, 1, dy]])
            warped = cv2.warpAffine(prev_g, M, (w, h), borderMode=cv2.BORDER_REPLICATE)
            diff = cv2.GaussianBlur(np.abs(g - warped), (5, 5), 0)
            mask = np.clip((diff - 10) / 25, 0, 1)
            bx, by = min(w // 2, int(abs(dx)) + 2), min(h // 2, int(abs(dy)) + 2)
            mask[:by] = 0
            mask[h - by:] = 0
            mask[:, :bx] = 0
            mask[:, w - bx:] = 0
            score = score + cv2.morphologyEx(mask, cv2.MORPH_OPEN, kernel)
        x0, x1, total = _extent(score.sum(axis=0))
        y0, y1, _ = _extent(score.sum(axis=1))
        rows.append((x0, x1, y0, y1, total / (w * h)))
        prev_g, prev_thumb = g, thumb
    if not rows:
        return {}
    a = np.array(rows, float)
    r3 = lambda v: [round(float(x), 3) for x in v]  # noqa: E731
    return {"fps": TRACK_FPS, "left": r3(_fill(a[:, 0], 0.5)), "right": r3(_fill(a[:, 1], 0.5)),
            "top": r3(_fill(a[:, 2], 0.5)), "bottom": r3(_fill(a[:, 3], 0.5)),
            "strength": r3(a[:, 4]), "cuts": cuts}


# --------------------------------------------------------------------- smoothing

def _smooth(v: np.ndarray, sigma: float, median: int = 7) -> np.ndarray:
    n = len(v)
    if n == 0:
        return v
    if median > 1 and n >= median:
        pad = median // 2
        p = np.pad(v, pad, mode="edge")
        v = np.median(np.lib.stride_tricks.sliding_window_view(p, median), axis=1)
    if sigma > 0.3:
        r = int(3 * sigma)
        k = np.exp(-0.5 * (np.arange(-r, r + 1) / sigma) ** 2)
        k /= k.sum()
        v = np.convolve(np.pad(v, r, mode="edge"), k, mode="valid")
    return v


def _running(v: np.ndarray, r: int, fn) -> np.ndarray:
    if r <= 0 or len(v) == 0:
        return v
    p = np.pad(v, r, mode="edge")
    return fn(np.lib.stride_tricks.sliding_window_view(p, 2 * r + 1), axis=1)


def _per_shot(v: np.ndarray, cuts: list[int], f) -> np.ndarray:
    bounds = [0] + [c for c in cuts if 0 < c < len(v)] + [len(v)]
    return np.concatenate([f(v[a:b]) for a, b in zip(bounds, bounds[1:]) if b > a])


class Follow:
    """Smoothed camera path (normalised source coords) for one clip's track."""

    def __init__(self, track: dict, smoothing: float = 0.35):
        fps = track["fps"]
        cuts = track.get("cuts", [])
        left, right = np.array(track["left"]), np.array(track["right"])
        top, bottom = np.array(track["top"]), np.array(track["bottom"])
        self.t = np.arange(len(left)) / fps
        sig = smoothing * fps
        self.cx = _per_shot((left + right) / 2, cuts, lambda s: _smooth(s, sig))
        self.cy = _per_shot((top + bottom) / 2, cuts, lambda s: _smooth(s, sig))
        r = int(0.4 * fps)
        self.left = _per_shot(left, cuts, lambda s: _smooth(_running(s, r, np.min), 0.25 * fps, 1))
        self.right = _per_shot(right, cuts, lambda s: _smooth(_running(s, r, np.max), 0.25 * fps, 1))

    def at(self, t: float) -> tuple[float, float, float, float]:
        f = lambda v: float(np.interp(t, self.t, v))  # noqa: E731
        return f(self.cx), f(self.cy), f(self.left), f(self.right)
