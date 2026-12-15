"""Turn transcript + clip catalog + style into an editable shot list (plan.json)."""

from __future__ import annotations

import math
import random
from collections import Counter

import numpy as np

from .script import keywords

MIN_SPEED = 0.6


def q(t: float, fps: float) -> float:
    return round(t * fps) / fps


class Matcher:
    def __init__(self, clips: list[dict]):
        self.clips = clips
        df = Counter(t for c in clips for t in set(c["tokens"]))
        n = max(1, len(clips))
        self.idf = {t: math.log(1 + n / d) for t, d in df.items()}

    def score(self, clip: dict, words: set, hints: set, context: set, raw_hints: list[str]) -> tuple[float, list[str]]:
        s, why = 0.0, []
        for t in set(clip["tokens"]):
            w = self.idf.get(t, 1.0)
            if t in hints:
                s += 4 * w
                why.append(f"hint:{t}")
            elif t in words:
                s += 1.5 * w
                why.append(t)
            elif t in context:
                s += 0.4 * w
        for h in raw_hints:
            if h.strip().lower() == clip["id"].lower():
                s += 100
                why.append("named")
        if "irl" in hints and clip["kind"] == "irl":
            s += 2
            why.append("hint:irl")
        if "gameplay" in hints and clip["kind"] == "gameplay":
            s += 2
            why.append("hint:gameplay")
        return s, why


def best_window(clip: dict, need: float, used: list[tuple[float, float]]) -> float:
    """Start time of the most active stretch of `need` seconds not used yet."""
    dur = clip["duration"]
    if clip.get("image") or need >= dur:
        return 0.0
    step = clip.get("activity_step", 0.25)
    act = np.asarray(clip.get("activity") or [1.0], float)
    luma = np.asarray(clip.get("luma") or [128.0] * len(act), float)
    # dark frames (loading screens, fades) are poor picks
    act = act - np.where(luma < 14, 50.0, 0.0)
    k = max(1, int(math.ceil(need / step)))
    starts = np.arange(0, max(step, dur - need + 1e-6), step)
    best, best_s = 0.0, -1e18
    for s in starts:
        i = int(s / step)
        val = act[i:i + k].mean() if i < len(act) else -1e9
        overlap = sum(max(0.0, min(s + need, b) - max(s, a)) for a, b in used)
        val -= overlap * 1000
        # a slight preference for not starting on the first frames (fade-ins)
        if s < 0.3:
            val -= 0.5
        if val > best_s:
            best, best_s = float(s), val
    return round(min(best, max(0.0, dur - need)), 3)


def zoom_keys(dur: float, z0: float, push: float, emph: list[float], style: dict) -> list[list[float]]:
    m = style["motion"]
    z1 = z0 * (1 + push)

    def base(t):
        return z0 + (z1 - z0) * (t / dur if dur > 0 else 0)

    keys = [[0.0, round(z0, 4)]]
    mult = 1.0
    for t in sorted(emph):
        if t < 0.05 or t > dur - 0.2:
            continue
        keys.append([round(t, 3), round(base(t) * mult, 4)])
        mult *= m.get("punch_zoom", 1.18)
        t2 = min(dur, t + m.get("punch_time", 0.1))
        keys.append([round(t2, 3), round(base(t2) * mult, 4)])
    keys.append([round(dur, 3), round(base(dur) * mult, 4)])
    zmax = m.get("max_zoom", 2.5)
    return [[t, min(zmax, z)] for t, z in keys]


def build_plan(transcript: dict, catalog: dict, style: dict, seed: int = 7) -> dict:
    rng = random.Random(seed)
    fps = style["fps"]
    pace = style["pacing"]
    motion = style["motion"]
    clips = catalog["clips"]
    if not clips:
        raise ValueError("no usable clips in clips/")
    matcher = Matcher(clips)
    beats = transcript["beats"]
    words = transcript["words"]
    duration = q(transcript["duration"] + style.get("tail", 0.4), fps)
    lead = pace.get("cut_lead", 0.04)
    min_shot, max_shot, med = pace["min_shot"], pace["max_shot"], pace["median_shot"]

    starts = [0.0]
    for b in beats[1:]:
        starts.append(max(starts[-1] + 1 / fps, q(b["start"] - lead, fps)))
    ends = starts[1:] + [duration]
    word_cuts = sorted({q(w["start"] - lead, fps) for w in words})

    kw = [set(keywords(b["text"])) for b in beats]
    hint_kw = [set(keywords(" ".join(b["hints"]))) for b in beats]
    used: dict[str, list[tuple[float, float]]] = {c["id"]: [] for c in clips}
    uses: Counter = Counter()
    by_id = {c["id"]: c for c in clips}
    trans = style.get("transitions", {"cut": 1.0})
    t_names, t_weights = list(trans), [max(0.0, trans[k]) for k in trans]

    shots: list[dict] = []
    for bi, b in enumerate(beats):
        pos, end = starts[bi], ends[bi]
        ctx = (kw[bi - 1] if bi > 0 else set()) | (kw[bi + 1] if bi + 1 < len(beats) else set())
        ranked = []
        for c in clips:
            s, why = matcher.score(c, kw[bi], hint_kw[bi], ctx, b["hints"])
            ranked.append((s, why, c))
        first_in_beat = True
        while end - pos > 0.5 / fps:
            remaining = end - pos
            prev = shots[-1] if shots else None
            prev_clip = by_id[prev["clip"]] if prev else None

            # --- how long should this shot be?
            target = med * rng.uniform(0.8, 1.2)
            if remaining <= max_shot and remaining - target < max(min_shot, 0.6 * med):
                length = remaining
            else:
                cands = [t for t in word_cuts if pos + min_shot <= t <= end - min_shot]
                if cands:
                    cut = min(cands, key=lambda t: abs(t - (pos + target)))
                else:
                    cut = q(pos + min(target, remaining - min_shot), fps)
                length = cut - pos
            length = max(1 / fps, q(length, fps))

            # --- which clip?
            continuing = False
            scored = []
            for s, why, c in ranked:
                pen = 0.35 * uses[c["id"]]
                if prev_clip is not None and c["id"] == prev_clip["id"]:
                    pen += 1.0
                scored.append((s - pen, s, why, c))
            scored.sort(key=lambda x: -x[0])
            top_adj, top_raw, why, clip = scored[0]
            if top_raw <= 0:
                # no clip names match this sentence: stay on the previous gameplay clip or
                # rotate to the least-used one
                left = 0.0
                if prev_clip is not None and not prev_clip.get("image"):
                    left = prev_clip["duration"] - (prev["src_in"] + prev["src_len"])
                if prev_clip is not None and (prev_clip.get("image") or left >= min(length, min_shot)) \
                        and rng.random() < pace.get("stay_on_clip", 0.5) + (0 if first_in_beat else 0.3):
                    clip, why, continuing = prev_clip, ["continues previous clip"], True
                else:
                    pool = [c for c in clips if c["kind"] == "gameplay"] or clips
                    pool = sorted(pool, key=lambda c: (uses[c["id"]], rng.random()))
                    pool = [c for c in pool if not prev_clip or c["id"] != prev_clip["id"]] or pool
                    clip, why = pool[0], ["filler (no name match)"]
            elif not first_in_beat and prev_clip is not None and \
                    rng.random() < pace.get("stay_on_clip", 0.5) and \
                    (prev_clip.get("image") or prev_clip["duration"] - (prev["src_in"] + prev["src_len"]) >= min_shot):
                clip, why, continuing = prev_clip, ["continues previous clip"], True

            # --- where in the clip, and how fast?
            speed = 1.0
            if clip.get("image"):
                src_in = 0.0
            else:
                if continuing:
                    src_in = prev["src_in"] + prev["src_len"]
                    avail = clip["duration"] - src_in
                else:
                    avail = clip["duration"]
                    src_in = None
                if length > avail:
                    if length * MIN_SPEED <= avail:
                        speed = round(avail / length, 3)
                    else:
                        length = max(min(remaining, min_shot), q(avail / MIN_SPEED, fps))
                        speed = MIN_SPEED if length * 1.0 > avail else 1.0
                        if length > remaining:
                            length = remaining
                if src_in is None:
                    src_in = best_window(clip, length * speed, used[clip["id"]])
            src_len = round(min(length * speed, max(0.0, clip["duration"] - src_in))
                            if not clip.get("image") else length, 3)

            # --- framing and motion
            layout = style["layout"].get(clip["kind"], {"mode": "full"})
            mode = layout.get("mode", "full")
            if clip["height"] > clip["width"]:
                mode = "full"
            focus = [0.5, 0.5]
            if clip.get("action") and layout.get("auto_place", True):
                focus = "auto"
            # zoom stays at the style's level unless a setting asks for a change
            z0 = 1.0
            split = motion.get("split_zoom", 1.0)
            if continuing and prev is not None and abs(split - 1) > 1e-3:
                z0 = 1.0 if prev["zoom"][0][1] > 1.0 + 1e-3 else split
            push = 0.0
            if rng.random() < motion.get("push_prob", 0.0):
                push = motion.get("push_amount", 0.05) * (length / max(med, 0.1)) ** 0.5
                if rng.random() < motion.get("pull_out_share", 0.0) and not continuing:
                    z0, push = z0 * (1 + push), -push / (1 + push)
            emph = [w["start"] - pos - 0.02 for w in words
                    if w["emph"] and pos <= w["start"] < pos + length]
            transition = "cut"
            if first_in_beat and shots and not continuing and sum(t_weights) > 0:
                transition = rng.choices(t_names, t_weights)[0]

            shot = {
                "id": len(shots) + 1,
                "start": round(pos, 4), "end": round(pos + length, 4),
                "beat": bi, "text": " ".join(w["text"] for w in words
                                             if pos - 1e-6 <= max(0.0, q(w["start"] - lead, fps))
                                             < pos + length - 1e-6),
                "clip": clip["id"], "kind": clip["kind"],
                "src_in": round(src_in, 3), "src_len": src_len, "speed": speed,
                "layout": mode, "focus": focus,
                "zoom": zoom_keys(length, z0, push, emph, style),
                "transition": transition,
                "clip_volume_db": style["audio"]["clip_volume_db"].get(clip["kind"], -22),
                "marks": [],
                "why": ", ".join(why) if why else "",
            }
            shots.append(shot)
            used[clip["id"]].append((src_in, src_in + src_len))
            uses[clip["id"]] += 1
            pos = round(pos + length, 6)
            first_in_beat = False

    tcfg = style.get("titles", {})
    texts = []
    for bi, b in enumerate(beats):
        for k, title in enumerate(b.get("titles", [])):
            t0 = starts[bi]
            t1 = min(ends[bi], t0 + tcfg.get("max_duration", 3.0))
            texts.append({"text": title, "start": round(t0, 4), "end": round(max(t1, t0 + 1.0), 4),
                          "kind": "hook" if bi == 0 and k == 0 else "title"})

    return {
        "version": 1,
        "texts": texts,
        "style": style.get("name", "default"),
        "fps": fps,
        "resolution": style["resolution"],
        "duration": duration,
        "narration": "work/narration.wav",
        "shots": shots,
    }


def plan_text(plan: dict) -> str:
    lines = [f"{'#':>3}  {'start':>6}  {'len':>5}  {'clip':<28} {'in':>6}  {'fx':<14} text"]
    for s in plan["shots"]:
        fx = s["transition"] if s["transition"] != "cut" else ""
        if s["speed"] != 1:
            fx += f" x{s['speed']}"
        z = s["zoom"]
        if abs(z[-1][1] - z[0][1]) > 0.01 or len(z) > 2:
            fx += " zoom"
        if s["marks"]:
            fx += " marks"
        lines.append(f"{s['id']:>3}  {s['start']:6.2f}  {s['end'] - s['start']:5.2f}  "
                     f"{s['clip'][:28]:<28} {s['src_in']:6.1f}  {fx.strip():<14} {s['text']}")
    return "\n".join(lines)
