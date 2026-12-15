"""Audio mix: tightened narration + quiet clip sound + ducked music, loudness-normalised."""

from __future__ import annotations

import json
import re
from pathlib import Path

import numpy as np

from . import media

SR = media.SAMPLE_RATE


def db(x: float) -> float:
    return 10 ** (x / 20)


def find_music(project: Path) -> Path | None:
    d = project / "music"
    if not d.is_dir():
        return None
    files = sorted(p for p in d.iterdir() if p.suffix.lower() in media.AUDIO_EXT | media.VIDEO_EXT)
    return files[0] if files else None


def envelope(x: np.ndarray, attack: float = 0.02, release: float = 0.35) -> np.ndarray:
    """Speech presence 0..1 from narration, smoothed for ducking."""
    hop = int(0.01 * SR)
    n = len(x) // hop
    if n == 0:
        return np.zeros(len(x), np.float32)
    rms = np.sqrt((x[: n * hop].reshape(n, hop) ** 2).mean(axis=1) + 1e-12)
    level = 20 * np.log10(rms + 1e-9)
    thresh = np.percentile(level, 90) - 25
    gate = (level > thresh).astype(np.float32)
    a, r = np.exp(-0.01 / attack), np.exp(-0.01 / release)
    env = np.zeros(n, np.float32)
    v = 0.0
    for i, g in enumerate(gate):
        v = (a if g > v else r) * v + (1 - (a if g > v else r)) * g
        env[i] = v
    return np.interp(np.arange(len(x)) / hop, np.arange(n), env).astype(np.float32)


def fade(seg: np.ndarray, fin: float, fout: float) -> np.ndarray:
    n = len(seg)
    a, b = min(n, int(fin * SR)), min(n, int(fout * SR))
    if a > 0:
        seg[:a] *= np.linspace(0, 1, a, dtype=np.float32)[:, None]
    if b > 0:
        seg[n - b:] *= np.linspace(1, 0, b, dtype=np.float32)[:, None]
    return seg


def loudnorm(src: Path, dst: Path, target: float) -> None:
    """Two-pass EBU R128 normalisation."""
    flt = f"loudnorm=I={target}:TP=-1.5:LRA=11"
    proc = media.subprocess.run([media.FFMPEG, "-hide_banner", "-nostdin", "-i", str(src), "-af",
                                 flt + ":print_format=json", "-f", "null", "-"],
                                stdout=media.subprocess.PIPE, stderr=media.subprocess.PIPE)
    m = re.search(r"\{[^{}]*\"input_i\"[^{}]*\}", proc.stderr.decode(errors="replace"))
    if m:
        st = json.loads(m.group(0))
        if st["input_i"] not in ("-inf", "inf"):
            flt += (f":measured_I={st['input_i']}:measured_TP={st['input_tp']}"
                    f":measured_LRA={st['input_lra']}:measured_thresh={st['input_thresh']}"
                    f":offset={st['target_offset']}:linear=true")
    media.run([media.FFMPEG, "-v", "error", "-y", "-nostdin", "-i", str(src), "-af", flt,
               "-ar", str(SR), "-c:a", "pcm_s16le", str(dst)])


def build_mix(project: Path, plan: dict, shots: list[dict], clips: dict, style: dict, out: Path) -> Path:
    a = style.get("audio", {})
    duration = plan["duration"]
    n = int(round(duration * SR))
    mix = np.zeros((n, 2), np.float32)

    narr = media.decode_audio(project / plan.get("narration", "work/narration.wav"), sr=SR)[:n]
    mix[: len(narr)] += narr[:, None]
    narr_full = np.zeros(n, np.float32)
    narr_full[: len(narr)] = narr

    # clip sound under each shot
    for s in shots:
        clip = clips[s["clip"]]
        vol = s.get("clip_volume_db", -22)
        speed = float(s.get("speed", 1.0))
        if clip.get("image") or not clip.get("has_audio") or vol is None or vol <= -60 or speed <= 0:
            continue
        length = s["end"] - s["start"]
        try:
            seg = media.decode_audio(project / clip["path"], start=s["src_in"],
                                     duration=length * speed + 0.05, sr=SR, channels=2,
                                     tempo=speed)
        except media.FFmpegError:
            continue
        i0 = int(round(s["start"] * SR))
        seg = seg[: max(0, min(len(seg), n - i0, int(length * SR)))]
        if len(seg) == 0:
            continue
        seg = fade(seg * db(vol), 0.01, 0.015)
        mix[i0:i0 + len(seg)] += seg

    # music, ducked under the voice
    music = find_music(project)
    if music is not None:
        start = float(plan.get("music_start", 0.0))
        m = media.decode_audio(music, start=start, sr=SR, channels=2)
        if len(m):
            reps = int(np.ceil(n / len(m)))
            m = np.tile(m, (reps, 1))[:n]
            m = fade(m * db(a.get("music_db", -17)), a.get("music_fade_in", 0.5),
                     a.get("music_fade_out", 1.5))
            duck = db(a.get("duck_db", -9))
            env = envelope(narr_full)
            gain = 1 - (1 - duck) * env
            mix += m * gain[:, None]

    raw = out.with_name("mix_raw.wav")
    peak = float(np.abs(mix).max()) if len(mix) else 0.0
    if peak > 0.98:  # scale rather than clip; loudnorm sets the final level
        mix *= 0.98 / peak
    media.write_wav(raw, mix)
    loudnorm(raw, out, a.get("loudness", -14))
    return out
