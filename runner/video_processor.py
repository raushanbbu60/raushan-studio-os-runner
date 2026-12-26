from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any


def inspect_video_stream(video_path: Path) -> dict[str, Any]:
    """Policy & Format Pre-Check via ffprobe: verifies non-corrupt video, duration, and audio presence."""
    cmd = [
        "ffprobe",
        "-v",
        "quiet",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        str(video_path),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    if proc.returncode != 0 or not proc.stdout.strip():
        return {"valid": False, "reason": "ffprobe failed to inspect file"}

    data = json.loads(proc.stdout)
    streams = data.get("streams") or []
    v_streams = [s for s in streams if s.get("codec_type") == "video"]
    a_streams = [s for s in streams if s.get("codec_type") == "audio"]
    if not v_streams:
        return {"valid": False, "reason": "no video stream found"}

    dur = float((data.get("format") or {}).get("duration") or 0)
    width = int(v_streams[0].get("width") or 0)
    height = int(v_streams[0].get("height") or 0)
    if dur <= 1.0 or width < 320 or height < 320:
        return {"valid": False, "reason": f"invalid duration/resolution ({dur:.1f}s, {width}x{height})"}

    return {
        "valid": True,
        "duration_sec": dur,
        "width": width,
        "height": height,
        "has_audio": bool(a_streams),
    }


def process_video_clean(input_path: Path, output_path: Path) -> dict[str, Any]:
    """Strip all source/AI metadata and normalize loudness to -14 LUFS using H.264 + AAC."""
    info = inspect_video_stream(input_path)
    if not info.get("valid"):
        raise RuntimeError(f"Policy/Format Pre-Check failed: {info.get('reason')}")

    if info["has_audio"]:
        cmd = [
            "ffmpeg",
            "-y",
            "-i",
            str(input_path),
            "-map_metadata",
            "-1",
            "-map_chapters",
            "-1",
            "-fflags",
            "+bitexact",
            "-af",
            "loudnorm=I=-14:TP=-1.5:LRA=11",
            "-c:v",
            "libx264",
            "-preset",
            "fast",
            "-crf",
            "19",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "160k",
            "-movflags",
            "+faststart",
            str(output_path),
        ]
    else:
        # Generate clean silent AAC track if source render has no audio stream
        cmd = [
            "ffmpeg",
            "-y",
            "-i",
            str(input_path),
            "-f",
            "lavfi",
            "-i",
            "anullsrc=channel_layout=stereo:sample_rate=44100",
            "-shortest",
            "-map_metadata",
            "-1",
            "-map_chapters",
            "-1",
            "-fflags",
            "+bitexact",
            "-c:v",
            "libx264",
            "-preset",
            "fast",
            "-crf",
            "19",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "128k",
            "-movflags",
            "+faststart",
            str(output_path),
        ]

    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
    if proc.returncode != 0 or not output_path.exists():
        raise RuntimeError(f"FFmpeg processing failed: {proc.stderr[-300:]}")

    out_check = inspect_video_stream(output_path)
    if not out_check.get("valid"):
        raise RuntimeError(f"Output verification failed: {out_check.get('reason')}")
    return out_check
