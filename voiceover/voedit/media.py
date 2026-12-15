"""Thin wrappers around ffmpeg/ffprobe: probing, frame reading, audio I/O."""

from __future__ import annotations

import json
import shutil
import subprocess
import wave
from pathlib import Path

import numpy as np

FFMPEG = shutil.which("ffmpeg") or "ffmpeg"
FFPROBE = shutil.which("ffprobe") or "ffprobe"

VIDEO_EXT = {".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v", ".mts", ".ts"}
IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}
AUDIO_EXT = {".wav", ".mp3", ".m4a", ".aac", ".flac", ".ogg", ".opus", ".wma"}

SAMPLE_RATE = 48000


class FFmpegError(RuntimeError):
    pass


def run(cmd: list[str], input: bytes | None = None) -> bytes:
    proc = subprocess.run(cmd, input=input, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if proc.returncode != 0:
        tail = proc.stderr.decode(errors="replace").strip().splitlines()[-15:]
        raise FFmpegError(f"{Path(cmd[0]).name} failed:\n  " + "\n  ".join(tail))
    return proc.stdout


def probe(path: str | Path) -> dict:
    """Duration, display size (after rotation), fps and stream presence."""
    out = run([FFPROBE, "-v", "error", "-print_format", "json",
               "-show_streams", "-show_format", str(path)])
    info = json.loads(out)
    v = next((s for s in info.get("streams", []) if s.get("codec_type") == "video"), None)
    a = next((s for s in info.get("streams", []) if s.get("codec_type") == "audio"), None)
    duration = float(info.get("format", {}).get("duration") or 0.0)
    res = {"duration": duration, "has_video": v is not None, "has_audio": a is not None,
           "width": 0, "height": 0, "fps": 0.0}
    if v is not None:
        w, h = int(v.get("width", 0)), int(v.get("height", 0))
        rot = 0
        for sd in v.get("side_data_list", []) or []:
            if "rotation" in sd:
                rot = int(float(sd["rotation"]))
        rot = int(float(v.get("tags", {}).get("rotate", rot)))
        if abs(rot) % 180 == 90:
            w, h = h, w
        res["width"], res["height"] = w, h
        fr = v.get("avg_frame_rate") or v.get("r_frame_rate") or "0/1"
        num, _, den = fr.partition("/")
        try:
            res["fps"] = float(num) / float(den or 1)
        except (ValueError, ZeroDivisionError):
            res["fps"] = 0.0
        if not duration:
            res["duration"] = float(v.get("duration") or 0.0)
    return res


def read_frames(path: str | Path, start: float, src_duration: float, fps: float,
                size: tuple[int, int], speed: float = 1.0, gray: bool = False):
    """Yield frames (BGR uint8, or gray) of `size` (w, h) at `fps` output rate.

    `src_duration` is measured in source time; with `speed` != 1 the output has
    src_duration / speed seconds of frames.
    """
    w, h = size
    vf = []
    if abs(speed - 1.0) > 1e-6:
        vf.append(f"setpts=(PTS-STARTPTS)/{speed:.6f}")
    vf.append(f"fps={fps:.6f}")
    vf.append(f"scale={w}:{h}:flags=area")
    pix = "gray" if gray else "bgr24"
    cmd = [FFMPEG, "-v", "error", "-nostdin", "-ss", f"{max(0.0, start):.4f}",
           "-t", f"{src_duration:.4f}", "-i", str(path), "-an", "-sn",
           "-vf", ",".join(vf), "-f", "rawvideo", "-pix_fmt", pix, "-"]
    chans = 1 if gray else 3
    frame_bytes = w * h * chans
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            bufsize=frame_bytes * 2)
    try:
        while True:
            buf = proc.stdout.read(frame_bytes)
            if len(buf) < frame_bytes:
                break
            arr = np.frombuffer(buf, np.uint8)
            yield arr.reshape(h, w) if gray else arr.reshape(h, w, 3)
    finally:
        proc.stdout.close()
        proc.kill()
        proc.wait()


def grab_frame(path: str | Path, t: float, size: tuple[int, int]) -> np.ndarray | None:
    for f in read_frames(path, t, 0.5, 30, size):
        return f.copy()
    return None


def fit_size(w: int, h: int, max_w: int, max_h: int | None = None) -> tuple[int, int]:
    """Scale (w, h) down to fit, keeping even dimensions."""
    max_h = max_h or 10 ** 9
    s = min(1.0, max_w / w, max_h / h)
    return max(2, int(w * s) // 2 * 2), max(2, int(h * s) // 2 * 2)


def decode_audio(path: str | Path, start: float = 0.0, duration: float | None = None,
                 sr: int = SAMPLE_RATE, channels: int = 1, tempo: float = 1.0) -> np.ndarray:
    """Decode to float32, shape (n,) for mono or (n, channels)."""
    cmd = [FFMPEG, "-v", "error", "-nostdin"]
    if start > 0:
        cmd += ["-ss", f"{start:.4f}"]
    if duration is not None:
        cmd += ["-t", f"{duration:.4f}"]
    cmd += ["-i", str(path), "-vn", "-sn"]
    if abs(tempo - 1.0) > 1e-6:
        cmd += ["-af", _atempo_chain(tempo)]
    cmd += ["-ac", str(channels), "-ar", str(sr), "-f", "f32le", "-"]
    data = np.frombuffer(run(cmd), np.float32)
    if channels > 1:
        data = data[: len(data) // channels * channels].reshape(-1, channels)
    return data.copy()


def _atempo_chain(tempo: float) -> str:
    parts = []
    while tempo < 0.5:
        parts.append("atempo=0.5")
        tempo /= 0.5
    while tempo > 2.0:
        parts.append("atempo=2.0")
        tempo /= 2.0
    parts.append(f"atempo={tempo:.6f}")
    return ",".join(parts)


def write_wav(path: str | Path, samples: np.ndarray, sr: int = SAMPLE_RATE) -> None:
    samples = np.asarray(samples, np.float32)
    channels = 1 if samples.ndim == 1 else samples.shape[1]
    pcm = (np.clip(samples, -1.0, 1.0) * 32767.0).astype("<i2")
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm.tobytes())


class VideoWriter:
    """Pipe BGR frames into ffmpeg, mux with an audio file, apply final filters."""

    def __init__(self, out: str | Path, size: tuple[int, int], fps: float, audio: str | Path | None,
                 vf: str | None = None, crf: int = 18, preset: str = "medium",
                 duration: float | None = None):
        w, h = size
        cmd = [FFMPEG, "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "bgr24",
               "-s", f"{w}x{h}", "-r", f"{fps}", "-i", "-"]
        if audio:
            cmd += ["-i", str(audio)]
        cmd += ["-map", "0:v"]
        if audio:
            cmd += ["-map", "1:a", "-c:a", "aac", "-b:a", "192k", "-ar", "48000"]
        filters = [vf] if vf else []
        filters.append("format=yuv420p")
        cmd += ["-vf", ",".join(filters), "-c:v", "libx264", "-preset", preset,
                "-crf", str(crf), "-profile:v", "high", "-r", f"{fps}",
                "-movflags", "+faststart"]
        if duration:
            cmd += ["-t", f"{duration:.4f}"]
        cmd.append(str(out))
        self.proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE)
        self.frames = 0

    def write(self, frame: np.ndarray) -> None:
        self.proc.stdin.write(np.ascontiguousarray(frame).tobytes())
        self.frames += 1

    def close(self) -> None:
        self.proc.stdin.close()
        err = self.proc.stderr.read().decode(errors="replace")
        if self.proc.wait() != 0:
            raise FFmpegError("encoding failed:\n" + err[-2000:])
