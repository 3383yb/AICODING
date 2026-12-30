#!/usr/bin/env python3
"""Preprocess video files for blind deconstruction and style specification.

Scans input/videos/*.mp4 and input/*.mp4, then for each video creates:
  workspace/<slug>/frames/hook_t0.0s.jpg .. hook_t3.0s.jpg
  workspace/<slug>/frames/frame_%04d.jpg
  workspace/<slug>/cuts/cut_%04d.jpg
  workspace/<slug>/contact_sheets/sheet_%02d.jpg
  workspace/<slug>/subtitles.srt
  workspace/<slug>/metrics.json
"""

from __future__ import annotations

import argparse
import array
import hashlib
import json
import math
import os
import re
import shutil
import statistics
import subprocess
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
VIDEO_EXTS = {".mp4", ".mov", ".mkv"}


def find_media_tool(name: str) -> str:
    """Locate ffmpeg or ffprobe across PATH, conda/miniforge, and winget."""
    found = shutil.which(name)
    if found:
        return found

    exe_name = f"{name}.exe" if os.name == "nt" else name
    candidates: list[Path] = [
        Path(sys.executable).resolve().parent / "Library" / "bin" / exe_name,
        Path(sys.executable).resolve().parent / "Scripts" / exe_name,
        Path(sys.executable).resolve().parent / exe_name,
    ]

    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        winget_pkgs = Path(local_app_data) / "Microsoft" / "WinGet" / "Packages"
        if winget_pkgs.exists():
            for pkg_dir in sorted(winget_pkgs.glob("Gyan.FFmpeg*")):
                candidates.extend(sorted(pkg_dir.rglob(exe_name)))

    for cand in candidates:
        if cand.is_file():
            return str(cand)

    raise FileNotFoundError(
        f"Could not find {name}. Install ffmpeg via mamba or winget and retry."
    )


def make_slug(video_path: Path) -> str:
    """Build a short, ASCII-safe slug from a possibly long Unicode filename."""
    stem = video_path.stem
    tail_match = re.search(r"([A-Za-z0-9]+_\d+x\d+)$", stem)
    if tail_match:
        return f"video_{tail_match.group(1)}"

    ascii_part = re.sub(r"[^A-Za-z0-9_-]+", "_", stem).strip("_-")
    digest = hashlib.md5(video_path.name.encode("utf-8")).hexdigest()[:6]
    if ascii_part:
        return f"{ascii_part[:32]}_{digest}"
    return f"video_{digest}"


def discover_videos_in_dir(directory: Path) -> list[Path]:
    """Find all supported video files under directory and its videos/ subdir (deduplicated)."""
    seen: set[Path] = set()
    found: list[Path] = []
    candidates = [directory / "videos", directory]
    for sub in candidates:
        if not sub.is_dir():
            continue
        for item in sorted(sub.iterdir()):
            if item.is_file() and item.suffix.lower() in VIDEO_EXTS:
                resolved = item.resolve()
                if resolved not in seen:
                    seen.add(resolved)
                    found.append(resolved)
    return found


def discover_videos(root: Path) -> list[Path]:
    """Prefer research/reference_videos/, falling back to legacy input/."""
    ref_dir = root / "research" / "reference_videos"
    if ref_dir.is_dir():
        return discover_videos_in_dir(ref_dir)
    return discover_videos_in_dir(root / "input")


def run_cmd(cmd: list[str], check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=check,
    )


def parse_fraction(value: str | None) -> float | None:
    if not value or value == "0/0":
        return None
    if "/" in value:
        num, den = value.split("/", 1)
        try:
            den_f = float(den)
            return round(float(num) / den_f, 3) if den_f != 0 else None
        except ValueError:
            return None
    try:
        return round(float(value), 3)
    except ValueError:
        return None


def probe_video(ffprobe: str, video_path: Path) -> dict[str, Any]:
    proc = run_cmd(
        [
            ffprobe,
            "-v",
            "error",
            "-print_format",
            "json",
            "-show_format",
            "-show_streams",
            str(video_path),
        ]
    )
    data = json.loads(proc.stdout)
    fmt = data.get("format", {})
    streams = data.get("streams", [])

    v_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
    a_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)
    if v_stream is None:
        raise RuntimeError(f"No video stream found in {video_path}")

    width = int(v_stream.get("width", 0))
    height = int(v_stream.get("height", 0))
    gcd_val = math.gcd(width, height) if width and height else 1
    aspect_ratio = (
        f"{width // gcd_val}:{height // gcd_val}" if width and height else "unknown"
    )

    duration = float(fmt.get("duration") or v_stream.get("duration") or 0.0)
    bit_rate = fmt.get("bit_rate")
    bitrate_kbps = round(float(bit_rate) / 1000.0, 1) if bit_rate else None
    fps = parse_fraction(v_stream.get("r_frame_rate")) or parse_fraction(
        v_stream.get("avg_frame_rate")
    )

    return {
        "duration_sec": round(duration, 3),
        "width": width,
        "height": height,
        "aspect_ratio": aspect_ratio,
        "orientation": (
            "vertical"
            if height > width
            else ("horizontal" if width > height else "square")
        ),
        "fps": fps,
        "video_codec": v_stream.get("codec_name"),
        "pix_fmt": v_stream.get("pix_fmt"),
        "has_audio": a_stream is not None,
        "audio_codec": a_stream.get("codec_name") if a_stream else None,
        "audio_sample_rate": (
            int(a_stream["sample_rate"])
            if a_stream and a_stream.get("sample_rate")
            else None
        ),
        "audio_channels": (
            int(a_stream["channels"])
            if a_stream and a_stream.get("channels")
            else None
        ),
        "bitrate_kbps": bitrate_kbps,
        "file_size_bytes": video_path.stat().st_size,
    }


def clear_dir_images(directory: Path) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    for img in directory.glob("*.jpg"):
        img.unlink(missing_ok=True)


def compute_shot_stats(cut_timestamps: list[float], duration: float) -> dict[str, Any]:
    boundaries = [0.0] + [t for t in cut_timestamps if 0.0 < t < duration] + [duration]
    shot_durations = [
        round(boundaries[i + 1] - boundaries[i], 3)
        for i in range(len(boundaries) - 1)
        if boundaries[i + 1] - boundaries[i] > 0.0
    ]
    if not shot_durations:
        return {
            "shot_count": 0,
            "shot_durations_sec": [],
            "avg_shot_duration_sec": None,
            "median_shot_duration_sec": None,
            "min_shot_duration_sec": None,
            "max_shot_duration_sec": None,
            "cuts_per_minute": 0.0,
        }

    return {
        "shot_count": len(shot_durations),
        "shot_durations_sec": shot_durations,
        "avg_shot_duration_sec": round(statistics.mean(shot_durations), 3),
        "median_shot_duration_sec": round(statistics.median(shot_durations), 3),
        "min_shot_duration_sec": round(min(shot_durations), 3),
        "max_shot_duration_sec": round(max(shot_durations), 3),
        "cuts_per_minute": round((len(cut_timestamps) / duration) * 60.0, 2)
        if duration > 0
        else 0.0,
    }


def parse_showinfo_pts(stderr_text: str) -> list[float]:
    timestamps: list[float] = []
    for match in re.finditer(r"pts_time:\s*([0-9.]+)", stderr_text):
        val = round(float(match.group(1)), 3)
        timestamps.append(val)
    return timestamps


def detect_active_crop(
    ffmpeg: str,
    video_path: Path,
    width: int,
    height: int,
    duration: float,
) -> dict[str, Any] | None:
    """Detect non-letterboxed active picture region using FFmpeg cropdetect on first 60s."""
    if width <= 0 or height <= 0 or duration <= 0:
        return None
    sample_dur = min(60.0, duration)
    proc = run_cmd(
        [
            ffmpeg,
            "-y",
            "-hide_banner",
            "-t",
            f"{sample_dur:.2f}",
            "-i",
            str(video_path),
            "-vf",
            "fps=0.5,cropdetect=limit=24:round=2:reset=0",
            "-an",
            "-f",
            "null",
            "-",
        ],
        check=False,
    )
    matches = re.findall(r"crop=(\d+):(\d+):(\d+):(\d+)", proc.stderr)
    if not matches:
        return None
    (w_s, h_s, x_s, y_s), _ = Counter(matches).most_common(1)[0]
    w, h, x, y = int(w_s), int(h_s), int(x_s), int(y_s)
    if w < 200 or h < 200 or w > width or h > height:
        return None
    if x < 0 or y < 0 or (x + w) > width or (y + h) > height:
        return None
    area_ratio = (w * h) / (width * height)
    if area_ratio >= 0.85:
        return None
    return {
        "width": w,
        "height": h,
        "x": x,
        "y": y,
        "area_ratio": round(area_ratio, 4),
        "filter": f"crop={w}:{h}:{x}:{y}",
    }


def detect_scenes(
    ffmpeg: str,
    video_path: Path,
    cuts_dir: Path,
    duration: float,
    threshold: float = 0.28,
    active_crop: dict[str, Any] | None = None,
) -> dict[str, Any]:
    clear_dir_images(cuts_dir)
    crop_prefix = f"{active_crop['filter']}," if active_crop else ""
    detect_proc = run_cmd(
        [
            ffmpeg,
            "-y",
            "-hide_banner",
            "-i",
            str(video_path),
            "-vf",
            f"{crop_prefix}select='gt(scene,{threshold})',showinfo",
            "-fps_mode",
            "vfr",
            "-f",
            "null",
            "-",
        ]
    )
    cut_times = parse_showinfo_pts(detect_proc.stderr)
    saved_files: list[str] = []
    if cut_times:
        output_pattern = str(cuts_dir / "cut_%04d.jpg")
        run_cmd(
            [
                ffmpeg,
                "-y",
                "-hide_banner",
                "-i",
                str(video_path),
                "-vf",
                f"{crop_prefix}select='gt(scene,{threshold})',scale=in_range=auto:out_range=full,format=yuvj420p",
                "-fps_mode",
                "vfr",
                "-q:v",
                "3",
                output_pattern,
            ]
        )
        saved_files = sorted(p.name for p in cuts_dir.glob("cut_*.jpg"))
    result: dict[str, Any] = {
        "detection_scope": "active_region" if active_crop else "full_frame",
        "active_region_crop": active_crop,
        "threshold": threshold,
        "cut_count": len(cut_times),
        "cut_timestamps_sec": cut_times,
        "saved_cut_images": saved_files,
        **compute_shot_stats(cut_times, duration),
    }

    if len(cut_times) < 2:
        low_threshold = 0.15
        low_proc = run_cmd(
            [
                ffmpeg,
                "-y",
                "-hide_banner",
                "-i",
                str(video_path),
                "-vf",
                f"{crop_prefix}select='gt(scene,{low_threshold})',showinfo",
                "-fps_mode",
                "vfr",
                "-f",
                "null",
                "-",
            ]
        )
        low_times = parse_showinfo_pts(low_proc.stderr)
        result["low_threshold_reference"] = {
            "threshold": low_threshold,
            "cut_count": len(low_times),
            "cut_timestamps_sec": low_times,
            **compute_shot_stats(low_times, duration),
        }

    return result


def choose_sample_interval(duration: float) -> float:
    if duration <= 120.0:
        return 2.0
    if duration <= 240.0:
        return 3.0
    return 4.0


def extract_frames_and_sheets(
    ffmpeg: str,
    video_path: Path,
    frames_dir: Path,
    sheets_dir: Path,
    duration: float,
) -> dict[str, Any]:
    clear_dir_images(frames_dir)
    clear_dir_images(sheets_dir)

    # First 3 seconds fine-grained hook frames
    hook_targets = [0.0, 1.0, 2.0, 3.0]
    hook_frames: list[dict[str, Any]] = []
    for t in hook_targets:
        actual_t = min(t, max(0.0, duration - 0.1)) if duration > 0 else 0.0
        out_name = f"hook_t{t:.1f}s.jpg"
        out_path = frames_dir / out_name
        run_cmd(
            [
                ffmpeg,
                "-y",
                "-hide_banner",
                "-ss",
                f"{actual_t:.3f}",
                "-i",
                str(video_path),
                "-vf",
                "scale=in_range=auto:out_range=full,format=yuvj420p",
                "-frames:v",
                "1",
                "-q:v",
                "2",
                str(out_path),
            ]
        )
        hook_frames.append({"file": out_name, "timestamp_sec": round(actual_t, 3)})

    # Uniform interval frames
    interval = choose_sample_interval(duration)
    fps_expr = f"1/{interval:g}"
    proc = run_cmd(
        [
            ffmpeg,
            "-y",
            "-hide_banner",
            "-i",
            str(video_path),
            "-vf",
            f"fps={fps_expr},showinfo,scale=in_range=auto:out_range=full,format=yuvj420p",
            "-q:v",
            "2",
            str(frames_dir / "frame_%04d.jpg"),
        ]
    )
    frame_times = parse_showinfo_pts(proc.stderr)
    frame_files = sorted(p.name for p in frames_dir.glob("frame_*.jpg"))
    sampled_frames = [
        {
            "index": idx + 1,
            "file": fname,
            "timestamp_sec": frame_times[idx]
            if idx < len(frame_times)
            else round(idx * interval, 3),
        }
        for idx, fname in enumerate(frame_files)
    ]

    # Contact sheets (5x3 = 15 frames per sheet, row-major order)
    run_cmd(
        [
            ffmpeg,
            "-y",
            "-hide_banner",
            "-i",
            str(video_path),
            "-vf",
            f"fps={fps_expr},scale=270:-2:in_range=auto:out_range=full,format=yuvj420p,tile=5x3:padding=4:margin=4:color=black",
            "-q:v",
            "3",
            str(sheets_dir / "sheet_%02d.jpg"),
        ]
    )
    sheet_files = sorted(p.name for p in sheets_dir.glob("sheet_*.jpg"))
    sheets_meta: list[dict[str, Any]] = []
    for s_idx, s_name in enumerate(sheet_files):
        chunk = sampled_frames[s_idx * 15 : (s_idx + 1) * 15]
        sheets_meta.append(
            {
                "file": s_name,
                "grid": "5x3",
                "frame_count": len(chunk),
                "start_sec": chunk[0]["timestamp_sec"] if chunk else None,
                "end_sec": chunk[-1]["timestamp_sec"] if chunk else None,
                "cells_row_major": [
                    {
                        "row": (i // 5) + 1,
                        "col": (i % 5) + 1,
                        "frame": item["file"],
                        "timestamp_sec": item["timestamp_sec"],
                    }
                    for i, item in enumerate(chunk)
                ],
            }
        )

    return {
        "sample_interval_sec": interval,
        "hook_frames": hook_frames,
        "sampled_frame_count": len(sampled_frames),
        "sampled_frames": sampled_frames,
        "contact_sheets": sheets_meta,
    }


def analyze_audio(ffmpeg: str, video_path: Path, duration: float) -> dict[str, Any]:
    # Volume detect
    vol_proc = run_cmd(
        [
            ffmpeg,
            "-y",
            "-hide_banner",
            "-i",
            str(video_path),
            "-af",
            "volumedetect",
            "-vn",
            "-f",
            "null",
            "-",
        ]
    )
    mean_match = re.search(r"mean_volume:\s*([-\d.]+)\s*dB", vol_proc.stderr)
    max_match = re.search(r"max_volume:\s*([-\d.]+)\s*dB", vol_proc.stderr)
    mean_vol = float(mean_match.group(1)) if mean_match else None
    max_vol = float(max_match.group(1)) if max_match else None

    # Silence detect
    sil_proc = run_cmd(
        [
            ffmpeg,
            "-y",
            "-hide_banner",
            "-i",
            str(video_path),
            "-af",
            "silencedetect=noise=-35dB:d=0.6",
            "-vn",
            "-f",
            "null",
            "-",
        ]
    )
    silence_segments: list[dict[str, float]] = []
    current_start: float | None = None
    for line in sil_proc.stderr.splitlines():
        start_m = re.search(r"silence_start:\s*([0-9.]+)", line)
        if start_m:
            current_start = float(start_m.group(1))
            continue
        end_m = re.search(
            r"silence_end:\s*([0-9.]+)\s*\|\s*silence_duration:\s*([0-9.]+)", line
        )
        if end_m:
            s_end = float(end_m.group(1))
            s_dur = float(end_m.group(2))
            s_start = current_start if current_start is not None else max(0.0, s_end - s_dur)
            silence_segments.append(
                {
                    "start_sec": round(s_start, 3),
                    "end_sec": round(s_end, 3),
                    "duration_sec": round(s_dur, 3),
                }
            )
            current_start = None
    if current_start is not None and duration > current_start:
        silence_segments.append(
            {
                "start_sec": round(current_start, 3),
                "end_sec": round(duration, 3),
                "duration_sec": round(duration - current_start, 3),
            }
        )

    total_silence = round(sum(seg["duration_sec"] for seg in silence_segments), 3)
    silence_ratio = round(total_silence / duration, 4) if duration > 0 else 0.0

    # Lightweight 5-second RMS loudness profile (16kHz mono s16le)
    pcm_proc = subprocess.run(
        [
            ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(video_path),
            "-vn",
            "-ac",
            "1",
            "-ar",
            "16000",
            "-f",
            "s16le",
            "-",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=True,
    )
    samples = array.array("h")
    samples.frombytes(pcm_proc.stdout[: len(pcm_proc.stdout) - (len(pcm_proc.stdout) % 2)])
    sr = 16000

    def compute_rms_profile(window_sec: int) -> list[dict[str, Any]]:
        win = sr * window_sec
        profile: list[dict[str, Any]] = []
        for start_idx in range(0, len(samples), win):
            chunk = samples[start_idx : start_idx + win]
            if not chunk:
                continue
            sum_sq = sum(float(s) * float(s) for s in chunk)
            rms = math.sqrt(sum_sq / len(chunk)) / 32768.0
            dbfs = round(20.0 * math.log10(max(rms, 1e-6)), 1)
            t_start = round(start_idx / sr, 1)
            t_end = round(min((start_idx + len(chunk)) / sr, duration), 1)
            profile.append({"start_sec": t_start, "end_sec": t_end, "rms_dbfs": dbfs})
        return profile

    rms_profile_5s = compute_rms_profile(5)
    rms_profile_2s = compute_rms_profile(2)

    return {
        "mean_volume_db": mean_vol,
        "max_volume_db": max_vol,
        "silence_noise_threshold_db": -35.0,
        "silence_min_duration_sec": 0.6,
        "silence_segment_count": len(silence_segments),
        "total_silence_sec": total_silence,
        "silence_ratio": silence_ratio,
        "silence_segments": silence_segments,
        "rms_profile_5s": rms_profile_5s,
        "rms_profile_2s": rms_profile_2s,
    }


def format_srt_time(seconds: float) -> str:
    ms_total = max(0, int(round(seconds * 1000)))
    hours, rem = divmod(ms_total, 3600_000)
    minutes, rem = divmod(rem, 60_000)
    secs, ms = divmod(rem, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{ms:03d}"


def decode_audio_ffmpeg(ffmpeg: str, video_path: Path, sample_rate: int = 16000):
    """Decode audio to mono float32 numpy array via FFmpeg (avoids PyAV API drift)."""
    import numpy as np

    proc = subprocess.run(
        [
            ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(video_path),
            "-vn",
            "-ac",
            "1",
            "-ar",
            str(sample_rate),
            "-f",
            "f32le",
            "-",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=True,
    )
    return np.frombuffer(proc.stdout, dtype=np.float32).copy()


def _transcribe_with_faster_whisper(
    ffmpeg: str, video_path: Path, model_name: str, language: str | None
) -> dict[str, Any]:
    from faster_whisper import WhisperModel

    audio_np = decode_audio_ffmpeg(ffmpeg, video_path, sample_rate=16000)
    model = WhisperModel(model_name, device="cpu", compute_type="int8")
    segments_iter, info = model.transcribe(
        audio_np,
        language=language,
        vad_filter=True,
        beam_size=5,
    )
    segments = [
        {
            "index": i + 1,
            "start_sec": round(float(seg.start), 3),
            "end_sec": round(float(seg.end), 3),
            "text": seg.text.strip(),
        }
        for i, seg in enumerate(segments_iter)
        if seg.text and seg.text.strip()
    ]
    return {
        "model": model_name,
        "detected_language": getattr(info, "language", None),
        "language_probability": round(float(getattr(info, "language_probability", 0.0)), 4),
        "segments": segments,
    }


def transcribe_video(
    ffmpeg: str,
    video_path: Path,
    srt_path: Path,
    duration: float,
    model_name: str,
    language: str | None,
) -> dict[str, Any]:
    mirror_used = False
    try:
        result = _transcribe_with_faster_whisper(ffmpeg, video_path, model_name, language)
    except Exception as first_err:
        err_lower = str(first_err).lower()
        is_download_err = any(
            k in err_lower for k in ("http", "connection", "timeout", "huggingface", "download", "ssl", "network")
        )
        if not is_download_err:
            raise
        print(
            f"[warn] Direct whisper transcription failed ({first_err}); retrying with HF_ENDPOINT=https://hf-mirror.com",
            file=sys.stderr,
        )
        mirror_used = True
        env = os.environ.copy()
        env["HF_ENDPOINT"] = "https://hf-mirror.com"
        helper = (
            "import json, sys\n"
            "from pathlib import Path\n"
            "sys.path.insert(0, str(Path(sys.argv[1]).parent))\n"
            "import preprocess\n"
            "res = preprocess._transcribe_with_faster_whisper(sys.argv[2], Path(sys.argv[3]), sys.argv[4], None if sys.argv[5] == '' else sys.argv[5])\n"
            "print('__WHISPER_JSON__' + json.dumps(res, ensure_ascii=False))\n"
        )
        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                helper,
                str(Path(__file__).resolve()),
                ffmpeg,
                str(video_path),
                model_name,
                language or "",
            ],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if proc.returncode != 0:
            raise RuntimeError(
                f"Whisper failed both directly and via hf-mirror.\nDirect error: {first_err}\nMirror stderr:\n{proc.stderr}"
            )
        marker_line = next(
            (line for line in reversed(proc.stdout.splitlines()) if line.startswith("__WHISPER_JSON__")),
            None,
        )
        if not marker_line:
            raise RuntimeError(f"Could not parse mirror whisper output:\n{proc.stdout}\n{proc.stderr}")
        result = json.loads(marker_line[len("__WHISPER_JSON__") :])

    segments = result["segments"]
    srt_lines: list[str] = []
    for idx, seg in enumerate(segments, start=1):
        srt_lines.append(str(idx))
        srt_lines.append(f"{format_srt_time(seg['start_sec'])} --> {format_srt_time(seg['end_sec'])}")
        srt_lines.append(seg["text"])
        srt_lines.append("")
    srt_path.write_text("\n".join(srt_lines), encoding="utf-8")

    speech_duration = round(
        sum(max(0.0, seg["end_sec"] - seg["start_sec"]) for seg in segments), 3
    )
    full_text = "".join(seg["text"] for seg in segments)
    compact_text = re.sub(r"[\s，。！？、；：“”‘’（）()《》,.!?;:\"'`\-—…]+", "", full_text)
    total_chars = len(compact_text)

    return {
        "model": result["model"],
        "hf_mirror_used": mirror_used,
        "detected_language": result["detected_language"],
        "language_probability": result["language_probability"],
        "has_speech": len(segments) > 0,
        "speech_segment_count": len(segments),
        "speech_duration_sec": speech_duration,
        "speech_ratio": round(speech_duration / duration, 4) if duration > 0 else 0.0,
        "total_chars": total_chars,
        "chars_per_minute_overall": round((total_chars / duration) * 60.0, 1)
        if duration > 0 and total_chars > 0
        else 0.0,
        "chars_per_minute_speaking": round((total_chars / speech_duration) * 60.0, 1)
        if speech_duration > 0 and total_chars > 0
        else 0.0,
        "srt_file": srt_path.name,
        "segments": segments,
    }


def process_video(
    ffmpeg: str,
    ffprobe: str,
    video_path: Path,
    out_root: Path,
    whisper_model: str,
    language: str | None,
    scene_threshold: float,
    skip_whisper: bool,
    skip_existing: bool = False,
) -> Path:
    slug = make_slug(video_path)
    out_dir = out_root / slug
    frames_dir = out_dir / "frames"
    cuts_dir = out_dir / "cuts"
    sheets_dir = out_dir / "contact_sheets"
    srt_path = out_dir / "subtitles.srt"
    metrics_path = out_dir / "metrics.json"

    if skip_existing and metrics_path.is_file():
        print(f"[skip] Already preprocessed: {video_path.name} -> {out_dir}")
        return metrics_path

    out_dir.mkdir(parents=True, exist_ok=True)

    print(f"[preprocess] Processing: {video_path.name} -> {out_dir}")
    media = probe_video(ffprobe, video_path)
    duration = media["duration_sec"]

    print(f"  - Duration: {duration:.2f}s, {media['width']}x{media['height']} @ {media['fps']} fps")
    active_crop = detect_active_crop(ffmpeg, video_path, media["width"], media["height"], duration)
    if active_crop:
        print(
            f"  - Active picture region detected: {active_crop['filter']} "
            f"(area ratio {active_crop['area_ratio']:.1%})"
        )
    print(f"  - Detecting scene cuts (threshold={scene_threshold}, scope={'active_region' if active_crop else 'full_frame'})...")
    scenes = detect_scenes(
        ffmpeg,
        video_path,
        cuts_dir,
        duration,
        threshold=scene_threshold,
        active_crop=active_crop,
    )
    print(f"    Detected {scenes['cut_count']} cuts (avg shot {scenes['avg_shot_duration_sec']}s)")

    print("  - Extracting hook frames, interval frames, and contact sheets...")
    frames = extract_frames_and_sheets(ffmpeg, video_path, frames_dir, sheets_dir, duration)
    print(
        f"    Saved {len(frames['hook_frames'])} hook frames, "
        f"{frames['sampled_frame_count']} interval frames ({frames['sample_interval_sec']}s), "
        f"{len(frames['contact_sheets'])} contact sheets"
    )

    audio: dict[str, Any]
    if media["has_audio"]:
        print("  - Analyzing audio volume, silence, and 5s RMS profile...")
        audio = analyze_audio(ffmpeg, video_path, duration)
        print(
            f"    Mean {audio['mean_volume_db']} dB, Max {audio['max_volume_db']} dB, "
            f"Silence ratio {audio['silence_ratio']:.1%}"
        )
    else:
        audio = {"has_audio": False}

    if skip_whisper or not media["has_audio"]:
        srt_path.write_text("", encoding="utf-8")
        transcript: dict[str, Any] = {
            "skipped": skip_whisper,
            "has_speech": False,
            "speech_segment_count": 0,
            "srt_file": srt_path.name,
            "segments": [],
        }
    else:
        print(f"  - Transcribing speech with faster-whisper ({whisper_model}, cpu/int8, vad=True)...")
        transcript = transcribe_video(ffmpeg, video_path, srt_path, duration, whisper_model, language)
        print(
            f"    Speech segments: {transcript['speech_segment_count']}, "
            f"lang: {transcript['detected_language']} ({transcript['language_probability']:.2f}), "
            f"chars: {transcript['total_chars']}"
        )

    metrics = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "slug": slug,
        "source_file": video_path.name,
        "source_path": str(video_path),
        "tools": {"ffmpeg": ffmpeg, "ffprobe": ffprobe},
        "media": media,
        "scenes": scenes,
        "frames": frames,
        "audio": audio,
        "transcript": transcript,
    }
    metrics_path.write_text(json.dumps(metrics, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"  - Wrote {metrics_path}")
    return metrics_path


def main() -> int:
    parser = argparse.ArgumentParser(description="Preprocess videos for style deconstruction and directing.")
    parser.add_argument(
        "--root",
        type=Path,
        default=PROJECT_ROOT,
        help="Project root containing research/ and production/",
    )
    parser.add_argument(
        "--input",
        type=Path,
        nargs="+",
        default=None,
        help="One or more specific video files to preprocess (e.g., production/raw_footage/piece.mp4)",
    )
    parser.add_argument(
        "--input-dir",
        type=Path,
        default=None,
        help="Directory to scan for .mp4/.mov/.mkv videos (default: research/reference_videos/)",
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=None,
        help="Output cache root (default: research/cache/, or production/work/ when --input is used)",
    )
    parser.add_argument(
        "--skip-existing",
        action="store_true",
        help="Skip videos whose <out-dir>/<slug>/metrics.json already exists",
    )
    parser.add_argument(
        "--whisper-model",
        default="base",
        help="faster-whisper model name (default: base)",
    )
    parser.add_argument(
        "--language",
        default=None,
        help="Optional ISO language code (e.g., zh, en). Default: auto-detect.",
    )
    parser.add_argument(
        "--scene-threshold",
        type=float,
        default=0.28,
        help="FFmpeg scene change detection threshold (default: 0.28)",
    )
    parser.add_argument(
        "--skip-whisper",
        action="store_true",
        help="Skip speech transcription",
    )
    args = parser.parse_args()

    root = args.root.resolve()
    if args.input:
        videos = []
        for p in args.input:
            resolved = p if p.is_absolute() else (root / p).resolve()
            if not resolved.is_file():
                print(f"[error] Video file not found: {resolved}", file=sys.stderr)
                return 1
            videos.append(resolved)
        default_out = root / "production" / "work"
    elif args.input_dir:
        in_dir = args.input_dir if args.input_dir.is_absolute() else (root / args.input_dir).resolve()
        videos = discover_videos_in_dir(in_dir)
        default_out = root / "research" / "cache"
        if not videos:
            print(f"[error] No supported video files found in {in_dir}", file=sys.stderr)
            return 1
    else:
        videos = discover_videos(root)
        default_out = root / "research" / "cache"
        if not videos:
            print(
                f"[error] No supported video files found in {root / 'research' / 'reference_videos'} or {root / 'input'}",
                file=sys.stderr,
            )
            return 1

    if args.out_dir:
        out_root = args.out_dir if args.out_dir.is_absolute() else (root / args.out_dir).resolve()
    else:
        out_root = default_out

    ffmpeg = find_media_tool("ffmpeg")
    ffprobe = find_media_tool("ffprobe")
    print(f"[tools] ffmpeg={ffmpeg}")
    print(f"[tools] ffprobe={ffprobe}")

    for video_path in videos:
        process_video(
            ffmpeg=ffmpeg,
            ffprobe=ffprobe,
            video_path=video_path,
            out_root=out_root,
            whisper_model=args.whisper_model,
            language=args.language,
            scene_threshold=args.scene_threshold,
            skip_whisper=args.skip_whisper,
            skip_existing=args.skip_existing,
        )

    print("[done] All videos preprocessed successfully.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
