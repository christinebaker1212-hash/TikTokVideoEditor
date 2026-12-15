"""Transcribe the narration, align it to the script, and tighten long pauses."""

from __future__ import annotations

import difflib
import json
from pathlib import Path

import numpy as np

from . import media
from .script import norm_word, parse_script

_MODELS: dict = {}


def whisper_words(audio_path: Path, prompt: str = "", model_size: str = "small.en") -> list[dict]:
    """Word-level timestamps with faster-whisper (downloads the model on first use)."""
    from faster_whisper import WhisperModel

    if model_size not in _MODELS:
        _MODELS[model_size] = WhisperModel(model_size, device="cpu", compute_type="int8")
    model = _MODELS[model_size]
    audio16 = media.decode_audio(audio_path, sr=16000)
    segments, _ = model.transcribe(audio16, language="en", word_timestamps=True,
                                   initial_prompt=prompt[:600] or None,
                                   condition_on_previous_text=True, beam_size=5)
    words = []
    for seg in segments:
        for w in seg.words or []:
            n = norm_word(w.word)
            if n:
                words.append({"text": w.word.strip(), "norm": n, "start": float(w.start),
                              "end": float(w.end), "prob": float(w.probability)})
    return words


def align(beats: list[dict], heard: list[dict]) -> tuple[list[dict], float]:
    """Give every script word a start/end from the recognised words."""
    script = [(bi, wi, w) for bi, b in enumerate(beats) for wi, w in enumerate(b["words"])]
    s_norm = [w["norm"] for _, _, w in script]
    h_norm = [w["norm"] for w in heard]
    times: list[tuple[float, float] | None] = [None] * len(script)
    sm = difflib.SequenceMatcher(None, s_norm, h_norm, autojunk=False)
    matched = 0
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            for k in range(i2 - i1):
                times[i1 + k] = (heard[j1 + k]["start"], heard[j1 + k]["end"])
                matched += 1
        elif tag == "replace":
            # spread the heard span over the script words by character length
            t0, t1 = heard[j1]["start"], heard[j2 - 1]["end"]
            lens = np.array([max(1, len(s_norm[i])) for i in range(i1, i2)], float)
            edges = t0 + (t1 - t0) * np.concatenate([[0], np.cumsum(lens) / lens.sum()])
            for k in range(i2 - i1):
                times[i1 + k] = (float(edges[k]), float(edges[k + 1]))
    # words the recogniser never heard: interpolate between neighbours
    n = len(script)
    i = 0
    while i < n:
        if times[i] is not None:
            i += 1
            continue
        j = i
        while j < n and times[j] is None:
            j += 1
        t0 = times[i - 1][1] if i > 0 else (times[j][0] if j < n else 0.0)
        t1 = times[j][0] if j < n else t0 + 0.3 * (j - i)
        lens = np.array([max(1, len(s_norm[k])) for k in range(i, j)], float)
        edges = t0 + (t1 - t0) * np.concatenate([[0], np.cumsum(lens) / lens.sum()])
        for k in range(i, j):
            times[k] = (float(edges[k - i]), float(edges[k - i + 1]))
        i = j
    out = []
    for (bi, wi, w), (s, e) in zip(script, times):
        out.append({"text": w["text"], "norm": w["norm"], "start": s, "end": max(e, s + 0.02),
                    "beat": bi, "emph": wi in beats[bi]["emphasis"]})
    ratio = matched / max(1, len(script))
    return out, ratio


def keep_intervals(heard: list[dict], total: float, max_pause: float | None) -> list[tuple[float, float]]:
    """Intervals of the original narration to keep when long pauses are shortened."""
    if not heard:
        return [(0.0, total)]
    lead, tail = 0.15, 0.35
    start = max(0.0, heard[0]["start"] - lead)
    end = min(total, heard[-1]["end"] + tail)
    if not max_pause:
        return [(start, end)]
    keep, cur = [], start
    for a, b in zip(heard, heard[1:]):
        gap = b["start"] - a["end"]
        if gap > max_pause:
            keep.append((cur, a["end"] + max_pause * 0.6))
            cur = b["start"] - max_pause * 0.4
    keep.append((cur, end))
    return [(s, e) for s, e in keep if e - s > 0.01]


def remap(t: float, keep: list[tuple[float, float]]) -> float:
    acc = 0.0
    for s, e in keep:
        if t < s:
            return acc
        if t <= e:
            return acc + (t - s)
        acc += e - s
    return acc


def splice(audio: np.ndarray, keep: list[tuple[float, float]], sr: int) -> np.ndarray:
    fade = int(0.008 * sr)
    pieces = []
    for s, e in keep:
        seg = audio[int(s * sr): int(e * sr)].astype(np.float32).copy()
        if len(seg) > 2 * fade:
            ramp = np.linspace(0, 1, fade, dtype=np.float32)
            seg[:fade] *= ramp
            seg[-fade:] *= ramp[::-1]
        pieces.append(seg)
    return np.concatenate(pieces) if pieces else audio


def find_narration(project: Path) -> Path:
    cands = []
    for p in sorted(project.iterdir()):
        if p.is_file() and p.suffix.lower() in media.AUDIO_EXT | media.VIDEO_EXT:
            score = 2 if p.stem.lower() in ("narration", "voice", "voiceover", "vo", "reading") else 1
            cands.append((score, p))
    if not cands:
        raise FileNotFoundError(f"No narration recording found in {project} "
                                "(name it narration.m4a / narration.wav / narration.mp4 ...)")
    cands.sort(key=lambda x: -x[0])
    return cands[0][1]


def find_script(project: Path) -> Path:
    for name in ("script.txt", "script.md"):
        if (project / name).exists():
            return project / name
    txts = sorted(project.glob("*.txt"))
    if txts:
        return txts[0]
    raise FileNotFoundError(f"No script.txt found in {project}")


def transcribe_project(project: Path, style: dict, force: bool = False, model_size: str = "small.en",
                       log=print) -> dict:
    work = project / "work"
    work.mkdir(exist_ok=True)
    out_json = work / "transcript.json"
    narr = find_narration(project)
    script_path = find_script(project)
    max_pause = style.get("narration", {}).get("max_pause", 0.25)

    deps = max(narr.stat().st_mtime, script_path.stat().st_mtime)
    if out_json.exists() and not force and out_json.stat().st_mtime > deps:
        cached = json.loads(out_json.read_text())
        if cached.get("max_pause") == max_pause and (work / "narration.wav").exists():
            log(f"  transcript: cached ({len(cached['words'])} words)")
            return cached

    beats = parse_script(script_path.read_text(encoding="utf-8"))
    if not beats:
        raise ValueError("script is empty")
    log(f"  transcribing {narr.name} ({model_size}) ...")
    prompt = " ".join(b["text"] for b in beats)
    heard_path = work / "heard.json"
    heard_key = {"file": narr.name, "mtime": narr.stat().st_mtime, "model": model_size}
    heard = None
    if heard_path.exists() and not force:
        cached = json.loads(heard_path.read_text())
        if cached.get("key") == heard_key:
            heard = cached["words"]
    if heard is None:
        heard = whisper_words(narr, prompt, model_size)
        heard_path.write_text(json.dumps({"key": heard_key, "words": heard}, indent=1))

    words, ratio = align(beats, heard)
    if ratio < 0.6:
        log(f"  WARNING: only {ratio:.0%} of the script matched the recording; "
            "check that script.txt is the text you read.")

    sr = media.SAMPLE_RATE
    audio = media.decode_audio(narr, sr=sr)
    total = len(audio) / sr
    keep = keep_intervals(heard, total, max_pause)
    tight = splice(audio, keep, sr)
    media.write_wav(work / "narration.wav", tight, sr)
    duration = len(tight) / sr

    for w in words:
        w["start"] = round(remap(w["start"], keep), 4)
        w["end"] = round(remap(w["end"], keep), 4)
    out_beats = []
    for b in beats:
        bw = [w for w in words if w["beat"] == b["index"]]
        out_beats.append({"index": b["index"], "text": b["text"], "hints": b["hints"],
                          "titles": b.get("titles", []),
                          "start": bw[0]["start"], "end": bw[-1]["end"],
                          "emphasis": [w["start"] for w in bw if w["emph"]]})
    result = {
        "narration": narr.name, "duration": round(duration, 4),
        "original_duration": round(total, 4), "max_pause": max_pause,
        "match_ratio": round(ratio, 3), "heard_text": " ".join(w["text"] for w in heard),
        "beats": out_beats, "words": words,
    }
    out_json.write_text(json.dumps(result, indent=1))
    log(f"  transcript: {len(words)} words, {len(beats)} beats, script match {ratio:.0%}, "
        f"{total:.1f}s -> {duration:.1f}s after pause trimming")
    return result
