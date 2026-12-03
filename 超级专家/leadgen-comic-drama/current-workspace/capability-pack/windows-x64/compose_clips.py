"""Compose ordered local video clips into one silent MP4 for workflow testing."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def compose_clips(
    clips: list[Path], output: Path, *, ffmpeg: str, ffprobe: str,
    width: int = 720, height: int = 1280, fps: int = 24,
) -> dict:
    if not isinstance(clips, list) or not 2 <= len(clips) <= 20:
        raise ValueError("expected 2 to 20 ordered clips")
    if (not isinstance(width, int) or isinstance(width, bool)
            or not isinstance(height, int) or isinstance(height, bool)
            or width % 2 or height % 2 or not 320 <= width <= 1920
            or not 320 <= height <= 1920 or fps not in {24, 25, 30}):
        raise ValueError("invalid output dimensions or frame rate")
    if not ffmpeg or not ffprobe:
        raise ValueError("FFmpeg or FFprobe is unavailable")

    sources = []
    for clip in clips:
        path = Path(clip)
        if path.is_symlink() or not path.is_file() or path.suffix.lower() != ".mp4":
            raise ValueError("clip is missing or is not an MP4 file")
        sources.append(path.resolve(strict=True))
    destination = Path(output)
    if destination.suffix.lower() != ".mp4" or destination.exists() or destination.is_symlink():
        raise ValueError("output must be a new MP4 path")
    destination.parent.mkdir(parents=True, exist_ok=True)

    filters = []
    for index in range(len(sources)):
        filters.append(
            f"[{index}:v:0]scale={width}:{height}:force_original_aspect_ratio=decrease,"
            f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps={fps},"
            f"format=yuv420p[v{index}]"
        )
    filters.append(
        "".join(f"[v{index}]" for index in range(len(sources)))
        + f"concat=n={len(sources)}:v=1:a=0[out]"
    )
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=destination.parent, prefix=".compose-",
                                         suffix=".mp4", delete=False) as stream:
            temporary = Path(stream.name)
        command = [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y"]
        for source in sources:
            command.extend(["-i", str(source)])
        command.extend([
            "-filter_complex", ";".join(filters), "-map", "[out]", "-an",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-movflags", "+faststart",
            str(temporary),
        ])
        subprocess.run(command, check=True, capture_output=True, timeout=600)
        if not 0 < temporary.stat().st_size <= 1073741824:
            raise ValueError("FFmpeg returned an empty or oversized video")
        probe = subprocess.run([
            ffprobe, "-v", "error", "-select_streams", "v:0", "-show_entries",
            "format=duration:stream=width,height", "-of", "json", str(temporary),
        ], check=True, capture_output=True, text=True, timeout=30)
        facts = json.loads(probe.stdout)
        video = facts.get("streams", [{}])[0]
        duration = float(facts.get("format", {}).get("duration", 0))
        if (duration <= 0 or type(video.get("width")) is not int
                or type(video.get("height")) is not int):
            raise ValueError("FFprobe returned invalid video facts")
        os.replace(temporary, destination)
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        raise ValueError("video composition failed") from exc
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)

    return {
        "output": str(destination),
        "clip_count": len(sources),
        "size_bytes": destination.stat().st_size,
        "sha256": _sha256(destination),
        "duration_seconds": round(duration, 3),
        "width": video["width"],
        "height": video["height"],
    }
