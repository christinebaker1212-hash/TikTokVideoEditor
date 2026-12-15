"""Render plan.json into a vertical video: framing, camera moves, callouts, transitions, grade."""

from __future__ import annotations

import json
import math
import time
from functools import lru_cache
from pathlib import Path

import cv2
import numpy as np

from . import media
from .audio import build_mix
from .track import Follow

SRC_CAP = 2560  # longest source side kept when decoding (zoom headroom)
FONTS_DIR = Path(__file__).resolve().parent.parent / "fonts"


def hex_bgr(color: str) -> tuple[int, int, int]:
    c = color.lstrip("#")
    r, g, b = int(c[0:2], 16), int(c[2:4], 16), int(c[4:6], 16)
    return (b, g, r)


def smoothstep(x: float) -> float:
    x = min(1.0, max(0.0, x))
    return x * x * (3 - 2 * x)


def interp_keys(keys: list, t: float) -> list[float]:
    """keys: [[t, v...], ...]; short segments ease, long ones are linear."""
    if not keys:
        return []
    if t <= keys[0][0]:
        return list(keys[0][1:])
    for a, b in zip(keys, keys[1:]):
        if t <= b[0]:
            span = b[0] - a[0]
            x = (t - a[0]) / span if span > 0 else 1.0
            if span < 0.35:
                x = 1 - (1 - x) ** 3  # ease-out for punches
            return [va + (vb - va) * x for va, vb in zip(a[1:], b[1:])]
    return list(keys[-1][1:])


def focus_keys(focus) -> list:
    if not focus:
        return [[0.0, 0.5, 0.5]]
    if isinstance(focus[0], (int, float)):
        return [[0.0, float(focus[0]), float(focus[1])]]
    return focus


# --------------------------------------------------------------------- geometry

def region_for(shot: dict, style: dict, W: int, H: int) -> tuple[int, int, int, int]:
    if shot.get("layout", "full") != "band":
        return 0, 0, W, H
    lay = style["layout"].get(shot.get("kind", "gameplay"), {}) or {}
    if lay.get("mode") != "band":
        lay = style["layout"].get("gameplay", {})
    bh = int(round(lay.get("band_height", 0.42) * H / 2)) * 2
    cy = lay.get("band_y", 0.45) * H
    y = int(round(cy - bh / 2))
    y = max(0, min(H - bh, y))
    return 0, y, W, bh


def cover_size(sw: float, sh: float, rw: int, rh: int) -> tuple[float, float]:
    """Source rectangle shown at zoom 1: the largest one of the region's aspect."""
    a = rw / rh
    return (sh * a, sh) if sw / sh > a else (sw, sw / a)


def min_zoom(sw: float, sh: float, rw: int, rh: int) -> float:
    """Zoom at which the whole source fits inside the region (zoom < 1 shrinks it)."""
    bw, bh = cover_size(sw, sh, rw, rh)
    return min(1.0, bw / sw, bh / sh)


def view_matrix(sw: int, sh: int, rw: int, rh: int, zoom: float, fx: float, fy: float) -> np.ndarray:
    """Affine mapping source pixels to region pixels (cover fit, zoom, focus point).

    Below zoom 1 the picture is shrunk (never past fitting the whole source) and
    centred on the axis where it no longer fills the region.
    """
    bw, bh = cover_size(sw, sh, rw, rh)
    zoom = max(min_zoom(sw, sh, rw, rh), zoom)
    vw, vh = bw / zoom, bh / zoom
    x0 = (sw - vw) / 2 if vw >= sw else min(max(fx * sw - vw / 2, 0.0), sw - vw)
    y0 = (sh - vh) / 2 if vh >= sh else min(max(fy * sh - vh / 2, 0.0), sh - vh)
    s = rw / vw
    return np.array([[s, 0, -x0 * s], [0, s, -y0 * s]], np.float64)


def content_rect(M: np.ndarray, sw: int, sh: int, rw: int, rh: int) -> tuple[int, int, int, int]:
    """Part of the region covered by the source picture: x0, y0, x1, y1."""
    x0 = int(np.ceil(max(0.0, M[0, 2])))
    y0 = int(np.ceil(max(0.0, M[1, 2])))
    x1 = int(np.floor(min(rw, M[0, 0] * sw + M[0, 2])))
    y1 = int(np.floor(min(rh, M[1, 1] * sh + M[1, 2])))
    return x0, y0, max(x0, x1), max(y0, y1)


@lru_cache(maxsize=16)
def edge_pixels(rw: int, rh: int, radius: int, border: int):
    """Pixels of the region that need blending: rounded corners and border ring."""
    if radius <= 0 and border <= 0:
        return None
    ss = 4  # supersampled mask for smooth edges
    big = np.zeros((rh * ss, rw * ss), np.uint8)

    def rrect(img, inset, r, val):
        x0, y0, x1, y1 = inset, inset, rw * ss - 1 - inset, rh * ss - 1 - inset
        r = max(0, min(r, (x1 - x0) // 2, (y1 - y0) // 2))
        cv2.rectangle(img, (x0 + r, y0), (x1 - r, y1), val, -1)
        cv2.rectangle(img, (x0, y0 + r), (x1, y1 - r), val, -1)
        for cx, cy in ((x0 + r, y0 + r), (x1 - r, y0 + r), (x0 + r, y1 - r), (x1 - r, y1 - r)):
            cv2.circle(img, (cx, cy), r, val, -1)

    rrect(big, 0, radius * ss, 255)
    inside = cv2.resize(big, (rw, rh), interpolation=cv2.INTER_AREA).astype(np.float32) / 255
    ring = np.zeros_like(inside)
    if border > 0:
        inner = np.zeros_like(big)
        rrect(inner, border * ss, max(0, radius - border) * ss, 255)
        inner_f = cv2.resize(inner, (rw, rh), interpolation=cv2.INTER_AREA).astype(np.float32) / 255
        ring = np.clip(inside - inner_f, 0, 1)
    idx = np.nonzero((inside < 0.999) | (ring > 0.001))
    return idx, inside[idx][:, None], ring[idx][:, None]


# --------------------------------------------------------------------- grading

def clip_gains(clip: dict, style: dict) -> tuple[float, float, float, float]:
    g = style.get("grade", {})
    k = g.get("match_strength", 0.0)
    c = clip.get("color", {})
    if not k or not c:
        return 1.0, 1.0, 0.0, 128.0
    sat = min(1.5, max(0.75, (g.get("target_saturation", 0.4) / max(0.05, c["saturation"])) ** k))
    con = min(1.35, max(0.8, (g.get("target_contrast", 0.24) / max(0.04, c["contrast"])) ** k))
    shift = max(-25.0, min(25.0, (g.get("target_luma", 0.45) - c["luma"]) * 255 * k))
    return sat, con, shift, c["luma"] * 255


def apply_gains(img: np.ndarray, gains) -> np.ndarray:
    sat, con, shift, mean = gains
    if abs(con - 1) > 0.01 or abs(shift) > 0.5:
        img = cv2.convertScaleAbs(img, alpha=con, beta=(1 - con) * mean + shift)
    if abs(sat - 1) > 0.01:
        gray = cv2.cvtColor(cv2.cvtColor(img, cv2.COLOR_BGR2GRAY), cv2.COLOR_GRAY2BGR)
        img = cv2.addWeighted(img, sat, gray, 1 - sat, 0)
    return img


def final_filters(style: dict, preview: bool) -> str:
    g = style.get("grade", {})
    f = []
    if g.get("lut"):
        lut = Path(g["lut"])
        if not lut.is_absolute():
            lut = Path(__file__).resolve().parent.parent / "styles" / lut
        f.append(f"lut3d=file='{lut.as_posix()}'")
    eq = (f"eq=contrast={g.get('contrast', 1):.3f}:saturation={g.get('saturation', 1):.3f}"
          f":brightness={g.get('brightness', 0):.3f}:gamma={g.get('gamma', 1):.3f}")
    f.append(eq)
    v = g.get("vignette", 0)
    if v and v > 0:
        f.append(f"vignette=angle={0.1 + min(1.0, v) * 0.6:.3f}")
    sh = g.get("sharpen", 0)
    if sh and sh > 0 and not preview:
        f.append(f"unsharp=5:5:{min(1.5, sh):.2f}:5:5:0")
    return ",".join(f)


# --------------------------------------------------------------------- marks

def draw_marks(canvas: np.ndarray, marks: list, t: float, M: np.ndarray, off: tuple[int, int],
               sw: int, sh: int, style: dict, scale: float, shot_len: float) -> None:
    ms = style.get("marks", {})
    dt = ms.get("draw_time", 0.25)
    for m in marks:
        at = float(m.get("at", 0.0))
        until = m.get("until")
        until = shot_len if until is None else float(until)
        if t < at or t > until:
            continue
        p = smoothstep((t - at) / dt) if dt > 0 else 1.0
        color = hex_bgr(m.get("color", ms.get("color", "#FFD60A")))
        th = max(2, int(round(m.get("thickness", ms.get("thickness", 8)) * scale)))

        def pt(u, v):
            x = M[0, 0] * u * sw + M[0, 2] + off[0]
            y = M[1, 1] * v * sh + M[1, 2] + off[1]
            return x, y

        kind = m.get("type", "circle")
        if kind in ("circle", "spotlight"):
            cx, cy = pt(m["x"], m["y"])
            r = m.get("r", 0.06) * sw * M[0, 0]
            if kind == "spotlight":
                mask = np.zeros(canvas.shape[:2], np.uint8)
                cv2.circle(mask, (int(cx), int(cy)), int(r), 255, -1, cv2.LINE_AA)
                mask = cv2.GaussianBlur(mask, (0, 0), max(1.0, r * 0.08))
                dim = 1 - m.get("dim", 0.6) * p * (1 - mask.astype(np.float32) / 255)
                canvas[:] = (canvas.astype(np.float32) * dim[..., None]).astype(np.uint8)
            else:
                cv2.ellipse(canvas, (int(cx), int(cy)), (int(r), int(r)), -90, 0, 360 * p, color, th,
                            cv2.LINE_AA)
        elif kind == "arrow":
            x0, y0 = pt(*m["from"])
            x1, y1 = pt(*m["to"])
            xe, ye = x0 + (x1 - x0) * p, y0 + (y1 - y0) * p
            cv2.line(canvas, (int(x0), int(y0)), (int(xe), int(ye)), color, th, cv2.LINE_AA)
            if p > 0.6:
                ang = math.atan2(y1 - y0, x1 - x0)
                head = th * 4.5 * min(1.0, (p - 0.6) / 0.4)
                for da in (2.6, -2.6):
                    hx, hy = xe + head * math.cos(ang + da), ye + head * math.sin(ang + da)
                    cv2.line(canvas, (int(xe), int(ye)), (int(hx), int(hy)), color, th, cv2.LINE_AA)
        elif kind == "box":
            xa, ya = pt(m["x"], m["y"])
            xb, yb = pt(m["x"] + m["w"], m["y"] + m["h"])
            cx, cy = (xa + xb) / 2, (ya + yb) / 2
            s = 0.6 + 0.4 * p
            cv2.rectangle(canvas, (int(cx + (xa - cx) * s), int(cy + (ya - cy) * s)),
                          (int(cx + (xb - cx) * s), int(cy + (yb - cy) * s)), color, th, cv2.LINE_AA)


# --------------------------------------------------------------------- titles

@lru_cache(maxsize=64)
def text_sprite(text: str, kind: str, W: int, cfg_json: str) -> np.ndarray:
    """Title rendered once as a BGRA image: bold condensed type with an outline."""
    from PIL import Image, ImageDraw, ImageFont

    cfg = json.loads(cfg_json)
    font_file = Path(cfg.get("font", "Anton-Regular.ttf"))
    if not font_file.is_absolute():
        font_file = FONTS_DIR / font_file
    size = max(8, int(cfg.get("size", 0.095) * W))
    font = ImageFont.truetype(str(font_file), size)
    if cfg.get("uppercase", True):
        text = text.upper()
    max_w = cfg.get("max_width", 0.86) * W
    lines, cur = [], ""
    for word in text.split():
        test = f"{cur} {word}".strip()
        if cur and font.getlength(test) > max_w:
            lines.append(cur)
            cur = word
        else:
            cur = test
    lines.append(cur)
    body = "\n".join(lines)
    stroke = max(2, int(size * cfg.get("stroke", 0.09)))
    spacing = int(size * 0.06)
    probe = ImageDraw.Draw(Image.new("RGBA", (1, 1)))
    bx0, by0, bx1, by1 = probe.multiline_textbbox((0, 0), body, font=font, stroke_width=stroke,
                                                 align="center", spacing=spacing)
    bx0, by0, bx1, by1 = math.floor(bx0), math.floor(by0), math.ceil(bx1), math.ceil(by1)
    pad = stroke + 2
    img = Image.new("RGBA", (bx1 - bx0 + 2 * pad, by1 - by0 + 2 * pad), (0, 0, 0, 0))
    color = cfg.get("hook_color", "#FFE14D") if kind == "hook" else cfg.get("color", "#FFFFFF")
    ImageDraw.Draw(img).multiline_text((pad - bx0, pad - by0), body, font=font, fill=color,
                                       stroke_width=stroke, stroke_fill=cfg.get("stroke_color", "#000000"),
                                       align="center", spacing=spacing)
    return np.array(img)[..., [2, 1, 0, 3]].copy()


def blend_sprite(canvas: np.ndarray, sprite: np.ndarray, cx: float, cy: float, scale: float,
                 alpha: float) -> None:
    if alpha <= 0.01 or scale <= 0.05:
        return
    if abs(scale - 1) > 0.01:
        h, w = sprite.shape[:2]
        sprite = cv2.resize(sprite, (max(1, int(w * scale)), max(1, int(h * scale))),
                            interpolation=cv2.INTER_LINEAR)
    h, w = sprite.shape[:2]
    H, W = canvas.shape[:2]
    x0, y0 = int(round(cx - w / 2)), int(round(cy - h / 2))
    sx0, sy0 = max(0, -x0), max(0, -y0)
    x0c, y0c = max(0, x0), max(0, y0)
    x1c, y1c = min(W, x0 + w), min(H, y0 + h)
    if x1c <= x0c or y1c <= y0c:
        return
    part = sprite[sy0:sy0 + (y1c - y0c), sx0:sx0 + (x1c - x0c)]
    a = part[..., 3:4].astype(np.float32) / 255 * alpha
    dst = canvas[y0c:y1c, x0c:x1c]
    dst[:] = (dst.astype(np.float32) * (1 - a) + part[..., :3].astype(np.float32) * a).astype(np.uint8)


def draw_texts(canvas: np.ndarray, texts: list, t: float, style: dict) -> np.ndarray:
    cfg = style.get("titles", {})
    cfg_json = json.dumps(cfg, sort_keys=True)
    H, W = canvas.shape[:2]
    pop = cfg.get("pop_time", 0.15)
    for tx in texts:
        if not (tx["start"] <= t < tx["end"]):
            continue
        sprite = text_sprite(tx["text"], tx.get("kind", "title"), W, cfg_json)
        p = (t - tx["start"]) / pop if pop > 0 else 1.0
        if p < 1:  # pop in with a little overshoot
            c1, c3 = 1.70158, 2.70158
            e = 1 + c3 * (p - 1) ** 3 + c1 * (p - 1) ** 2
            scale, alpha = 0.6 + 0.4 * e, min(1.0, p * 2)
        else:
            scale, alpha = 1.0, 1.0
        alpha *= min(1.0, (tx["end"] - t) / 0.08)
        blend_sprite(canvas, sprite, W / 2, tx.get("y", cfg.get("y", 0.38)) * H, scale, alpha)
    return canvas


# --------------------------------------------------------------------- transitions

def whip(img: np.ndarray, frac: float, direction: int) -> np.ndarray:
    H, W = img.shape[:2]
    dx = direction * frac * W
    M = np.float32([[1, 0, dx], [0, 1, 0]])
    out = cv2.warpAffine(img, M, (W, H), borderMode=cv2.BORDER_REFLECT)
    k = max(3, int(W * 0.12 * (0.4 + frac)))
    return cv2.blur(out, (k, 1))


def blend_to(img: np.ndarray, color: int, a: float) -> np.ndarray:
    if a <= 0:
        return img
    solid = np.full_like(img, color)
    return cv2.addWeighted(img, 1 - a, solid, a, 0)


OUT_FX = {
    "flash": [("white", 0.35), ("white", 0.75)],
    "fade": [("black", 0.25), ("black", 0.5), ("black", 0.75), ("black", 1.0)],
    "whip": [("whip", 0.08), ("whip", 0.25), ("whip", 0.5)],
}
IN_FX = {
    "flash": [("white", 0.9), ("white", 0.6), ("white", 0.3), ("white", 0.1)],
    "fade": [("black", 0.75), ("black", 0.5), ("black", 0.25)],
    "whip": [("whip", 0.5), ("whip", 0.25), ("whip", 0.08)],
    "pop": [("zoom", 1.16), ("zoom", 1.09), ("zoom", 1.045), ("zoom", 1.015)],
}


def apply_fx(img: np.ndarray, fx: tuple[str, float], direction: int) -> np.ndarray:
    kind, v = fx
    if kind == "white":
        return blend_to(img, 255, v)
    if kind == "black":
        return blend_to(img, 0, v)
    if kind == "whip":
        return whip(img, v, direction)
    return img


# --------------------------------------------------------------------- sources

class ShotFrames:
    """Frames of a shot's source at the output frame rate; holds the last frame if short."""

    def __init__(self, project: Path, clip: dict, shot: dict, fps: float, cap: int):
        self.clip = clip
        path = project / clip["path"]
        if clip.get("image"):
            img = cv2.imread(str(path))
            h, w = img.shape[:2]
            s = min(1.0, cap / max(w, h))
            if s < 1:
                img = cv2.resize(img, (int(w * s), int(h * s)), interpolation=cv2.INTER_AREA)
            self.still, self.gen = img, None
        else:
            self.size = media.fit_size(clip["width"], clip["height"], cap, cap)
            speed = float(shot.get("speed", 1.0))
            if speed <= 0:  # freeze frame
                self.still = media.grab_frame(path, shot["src_in"], self.size)
                self.gen = None
            else:
                n = shot["end"] - shot["start"]
                self.still = None
                self.gen = media.read_frames(path, shot["src_in"], n * speed + 0.5, fps,
                                             self.size, speed=speed)
        self.last = self.still

    def next(self) -> np.ndarray:
        if self.gen is not None:
            f = next(self.gen, None)
            if f is not None:
                self.last = f
            else:
                self.gen = None
        if self.last is None:
            h = self.clip.get("height", 1080)
            w = self.clip.get("width", 1920)
            self.last = np.zeros((min(h, 1080), min(w, 1920), 3), np.uint8)
        return self.last

    def close(self):
        if self.gen is not None:
            self.gen.close()


# --------------------------------------------------------------------- compositor

class Compositor:
    def __init__(self, style: dict, W: int, H: int, clips: dict):
        self.style, self.W, self.H, self.clips = style, W, H, clips
        self.scale = W / 1080
        self._follow: dict = {}
        self._locks: dict = {}

    def follow(self, clip: dict):
        if clip["id"] not in self._follow:
            tr = clip.get("track")
            lay = self.style["layout"].get("gameplay", {})
            self._follow[clip["id"]] = Follow(tr, lay.get("follow_smoothing", 0.35)) if tr else None
        return self._follow[clip["id"]]

    def locked(self, shot: dict, clip: dict) -> tuple[float, float, float, float] | None:
        """One framing for the whole shot from the action track: centre x/y, left, right."""
        key = (shot["clip"], shot["start"], shot["src_in"])
        if key not in self._locks:
            tr = clip.get("track")
            res = None
            if tr and tr.get("left"):
                fps = tr["fps"]
                speed = float(shot.get("speed", 1.0))
                span = (shot["end"] - shot["start"]) * (speed if speed > 0 else 0.0)
                i0 = int(shot["src_in"] * fps)
                i1 = max(i0 + 1, int(np.ceil((shot["src_in"] + span) * fps)) + 1)
                sl = slice(min(i0, len(tr["left"]) - 1), min(i1, len(tr["left"])))
                left, right = np.array(tr["left"][sl]), np.array(tr["right"][sl])
                top, bottom = np.array(tr["top"][sl]), np.array(tr["bottom"][sl])
                res = (float(np.median((left + right) / 2)), float(np.median((top + bottom) / 2)),
                       float(np.percentile(left, 10)), float(np.percentile(right, 90)))
            self._locks[key] = res
        return self._locks[key]

    def camera(self, shot: dict, clip: dict, t: float, sw: int, sh: int, rw: int, rh: int,
               extra_zoom: float) -> tuple[float, float, float]:
        """zoom, focus x, focus y for this frame of the shot."""
        zoom = interp_keys(shot.get("zoom") or [[0, 1.0]], t)[0] * extra_zoom
        focus = shot.get("focus")
        lay = self.style["layout"].get("gameplay", {})
        if focus != "auto" or not clip.get("track"):
            fx, fy = interp_keys(focus_keys(None if focus == "auto" else focus), t)
            return zoom, fx, fy
        if lay.get("framing", "lock") == "follow":
            speed = float(shot.get("speed", 1.0))
            ts = shot["src_in"] + (t * speed if speed > 0 else 0.0)
            cx, cy, left, right = self.follow(clip).at(ts)
        else:
            cx, cy, left, right = self.locked(shot, clip)
        margin = lay.get("follow_margin", 0.04)
        bw, _ = cover_size(sw, sh, rw, rh)
        if lay.get("keep_both", True):
            fit = bw / max(1.0, (right - left + 2 * margin) * sw)
            zoom *= max(min_zoom(sw, sh, rw, rh), min(1.0, fit))
        half = min(bw / max(zoom, 1e-6), sw) / 2 / sw
        lo, hi = right + margin - half, left - margin + half
        cx = min(max(cx, lo), hi) if lo <= hi else (left + right) / 2
        return zoom, cx, cy

    def frame(self, src: np.ndarray, shot: dict, t: float, extra_zoom: float = 1.0) -> np.ndarray:
        W, H, style = self.W, self.H, self.style
        clip = self.clips[shot["clip"]]
        gains = clip_gains(clip, style)
        sh, sw = src.shape[:2]
        x, y, rw, rh = region_for(shot, style, W, H)
        zoom, fx, fy = self.camera(shot, clip, t, sw, sh, rw, rh, extra_zoom)
        M = view_matrix(sw, sh, rw, rh, zoom, fx, fy)

        img = src
        s = M[0, 0]
        if s < 0.75:  # pre-shrink for clean downsampling
            f = s * 1.3
            img = cv2.resize(src, (max(2, int(sw * f)), max(2, int(sh * f))), interpolation=cv2.INTER_AREA)
            M2 = M.copy()
            M2[:, :2] /= f
        else:
            M2 = M
        content = cv2.warpAffine(img, M2, (rw, rh), flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
        content = apply_gains(content, gains)
        cx0, cy0, cx1, cy1 = content_rect(M, sw, sh, rw, rh)
        partial = (cx0, cy0, cx1, cy1) != (0, 0, rw, rh)

        if (rw, rh) == (W, H):
            if partial:  # zoomed out: the picture no longer fills the frame
                canvas = self.background(src, shot, gains)
                canvas[cy0:cy1, cx0:cx1] = content[cy0:cy1, cx0:cx1]
            else:
                canvas = content
        else:
            canvas = self.background(src, shot, gains)
            lay = style["layout"].get(shot.get("kind"), {})
            if lay.get("mode") != "band":
                lay = style["layout"].get("gameplay", {})
            radius = int(lay.get("corner_radius", 0) * self.scale)
            border = int(lay.get("border", 0) * self.scale)
            region = canvas[y:y + rh, x:x + rw]
            edges = edge_pixels(rw, rh, radius, border)
            if edges is None:
                region[:] = content
            else:
                idx, inside, ring = edges
                bgpix = region[idx].astype(np.float32)
                region[:] = content
                pix = content[idx].astype(np.float32) * inside + bgpix * (1 - inside)
                if border > 0:
                    col = np.array(hex_bgr(lay.get("border_color", "#FFFFFF")), np.float32)
                    pix = pix * (1 - ring) + col * ring
                region[idx] = pix.astype(np.uint8)
        if shot.get("marks"):
            canvas = np.ascontiguousarray(canvas)
            draw_marks(canvas, shot["marks"], t, M, (x, y), sw, sh, style, self.scale,
                       shot["end"] - shot["start"])
        return canvas

    def background(self, src: np.ndarray, shot: dict, gains) -> np.ndarray:
        W, H = self.W, self.H
        lay = self.style["layout"].get(shot.get("kind"), {})
        if lay.get("mode") != "band":
            lay = self.style["layout"].get("gameplay", {})
        kind = lay.get("background", "blur")
        if kind == "black":
            return np.zeros((H, W, 3), np.uint8)
        if kind.startswith("#"):
            return np.full((H, W, 3), hex_bgr(kind), np.uint8)
        sh, sw = src.shape[:2]
        tiny = cv2.resize(src, (max(8, sw // 8), max(8, sh // 8)), interpolation=cv2.INTER_AREA)
        th, tw = tiny.shape[:2]
        small_w, small_h = max(8, W // 10), max(8, H // 10)
        Ms = view_matrix(tw, th, small_w, small_h, 1.0, 0.5, 0.5)
        small = cv2.warpAffine(tiny, Ms, (small_w, small_h), flags=cv2.INTER_LINEAR,
                               borderMode=cv2.BORDER_REPLICATE)
        small = cv2.GaussianBlur(small, (0, 0), 3.0)
        small = apply_gains(small, gains)
        dim = lay.get("bg_dim", 0.45)
        small = cv2.convertScaleAbs(small, alpha=1 - dim, beta=0)
        return cv2.resize(small, (W, H), interpolation=cv2.INTER_CUBIC)


# --------------------------------------------------------------------- render

def load_inputs(project: Path):
    plan = json.loads((project / "work" / "plan.json").read_text())
    catalog = json.loads((project / "work" / "catalog.json").read_text())
    clips = {c["id"]: c for c in catalog["clips"]}
    missing = sorted({s["clip"] for s in plan["shots"]} - set(clips))
    if missing:
        raise ValueError(f"plan.json uses clips that are not in clips/: {', '.join(missing)}")
    return plan, clips


def normalise_shots(plan: dict) -> list[dict]:
    """Sort shots and make them tile the timeline with no gaps or overlaps."""
    shots = sorted(plan["shots"], key=lambda s: s["start"])
    for a, b in zip(shots, shots[1:]):
        a["end"] = b["start"]
    if shots:
        shots[0]["start"] = 0.0
        shots[-1]["end"] = plan["duration"]
    return [s for s in shots if s["end"] - s["start"] > 1e-3]


def render(project: Path, style: dict, preview: bool = False, out: Path | None = None, log=print) -> Path:
    plan, clips = load_inputs(project)
    fps = plan.get("fps", style["fps"])
    W, H = plan.get("resolution", style["resolution"])
    if preview:
        W, H = W // 2 // 2 * 2, H // 2 // 2 * 2
    shots = normalise_shots(plan)
    texts = plan.get("texts", [])
    duration = plan["duration"]
    total = int(round(duration * fps))
    work = project / "work"
    outdir = project / "out"
    outdir.mkdir(exist_ok=True)
    if out is None:
        out = outdir / (f"{project.name}{'-preview' if preview else ''}.mp4")

    log("  mixing audio ...")
    audio = build_mix(project, plan, shots, clips, style, work / "mix.wav")

    comp = Compositor(style, W, H, clips)
    writer = media.VideoWriter(out, (W, H), fps, audio, vf=final_filters(style, preview),
                               crf=26 if preview else 17, preset="veryfast" if preview else "medium",
                               duration=duration)
    cap = 1280 if preview else SRC_CAP
    t0 = time.time()
    frame_no = 0
    img = np.zeros((H, W, 3), np.uint8)
    try:
        for i, shot in enumerate(shots):
            f0 = int(round(shot["start"] * fps))
            f1 = total if i == len(shots) - 1 else int(round(shot["end"] * fps))
            n = max(0, f1 - f0)
            nxt = shots[i + 1]["transition"] if i + 1 < len(shots) else "cut"
            out_fx = OUT_FX.get(nxt, [])
            in_fx = IN_FX.get(shot.get("transition", "cut"), [])
            d_in = 1 if i % 2 else -1          # whip direction of the cut into this shot
            d_out = 1 if (i + 1) % 2 else -1   # ... and of the cut out of it
            src = ShotFrames(project, clips[shot["clip"]], shot, fps, cap)
            for k in range(n):
                t = k / fps
                raw = src.next()
                zoom_mult = 1.0
                if k < len(in_fx) and in_fx[k][0] == "zoom":
                    zoom_mult = in_fx[k][1]
                img = comp.frame(raw, shot, t, zoom_mult)
                if k < len(in_fx):
                    img = apply_fx(img, in_fx[k], d_in)
                back = n - 1 - k
                if back < len(out_fx):
                    img = apply_fx(img, out_fx[len(out_fx) - 1 - back], -d_out)
                if texts:
                    img = draw_texts(np.ascontiguousarray(img), texts, shot["start"] + t, style)
                writer.write(img)
                frame_no += 1
            src.close()
            if (i + 1) % 5 == 0 or i == len(shots) - 1:
                el = time.time() - t0
                log(f"  rendered {frame_no}/{total} frames ({frame_no / max(el, 1e-6):.0f} fps)")
        while frame_no < total:  # never short
            writer.write(img)
            frame_no += 1
    finally:
        writer.close()
    log(f"  wrote {out}")
    return out


def storyboard(project: Path, style: dict, out: Path | None = None) -> Path:
    """One composited frame from the middle of every shot, labelled; for quick review."""
    from .clips import contact_sheet

    plan, clips = load_inputs(project)
    shots = normalise_shots(plan)
    W, H = 360, 640
    comp = Compositor(style, W, H, clips)
    frames = []
    for s in shots:
        clip = clips[s["clip"]]
        mid = (s["end"] - s["start"]) / 2
        if clip.get("image"):
            src = cv2.imread(str(project / clip["path"]))
        else:
            t = s["src_in"] + (mid * s.get("speed", 1.0) if s.get("speed", 1.0) > 0 else 0)
            size = media.fit_size(clip["width"], clip["height"], 1280, 1280)
            src = media.grab_frame(project / clip["path"], min(t, max(0.0, clip["duration"] - 0.1)), size)
        if src is None:
            continue
        img = draw_texts(np.ascontiguousarray(comp.frame(src, s, mid)), plan.get("texts", []),
                         s["start"] + mid, style)
        label = f"#{s['id']} {s['start']:.1f}s {s['clip']}: {s['text']}"
        frames.append((label, img))
    out = out or project / "work" / "storyboard.jpg"
    contact_sheet(frames, out, cols=6, cell_w=W, title=f"{project.name}: {len(shots)} shots")
    return out
