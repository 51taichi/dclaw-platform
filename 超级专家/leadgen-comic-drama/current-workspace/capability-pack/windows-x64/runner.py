"""Compose Runner-bound video clips in the order supplied by the Agent."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import sys

from compose_clips import compose_clips


def execute(request: dict, task_root: Path, *, ffmpeg: str | None = None,
            ffprobe: str | None = None) -> dict:
    if not isinstance(request, dict) or set(request) != {"clip_order"}:
        raise ValueError("input must contain only clip_order")
    order = request["clip_order"]
    if (not isinstance(order, list) or not 2 <= len(order) <= 20
            or any(not isinstance(item, str) or not re.fullmatch(r"clip_[0-9]{2}", item)
                   for item in order)
            or len(order) != len(set(order))):
        raise ValueError("clip_order must list 2 to 20 distinct clip bindings")

    root = Path(task_root).resolve(strict=True)
    clips = []
    for name in order:
        binding = root / "res" / "bindings" / name
        if binding.is_symlink() or not binding.is_dir():
            raise ValueError("clip binding is missing or invalid")
        bound_root = binding.resolve(strict=True)
        if root not in bound_root.parents:
            raise ValueError("clip binding is outside the task")
        entries = list(binding.iterdir())
        if len(entries) != 1 or entries[0].is_symlink() or not entries[0].is_file():
            raise ValueError("clip binding must contain exactly one file")
        clip = entries[0]
        if clip.resolve(strict=True).parent != bound_root:
            raise ValueError("clip binding is outside the task")
        clips.append(clip)

    executable = ffmpeg or os.environ.get("DCLAW_COMPONENT_FFMPEG")
    probe = ffprobe or os.environ.get("DCLAW_COMPONENT_FFPROBE")
    result = compose_clips(clips, root / "render.mp4", ffmpeg=executable, ffprobe=probe)
    return {"output": "render.mp4", "clip_count": result["clip_count"],
            "size_bytes": result["size_bytes"], "sha256": result["sha256"],
            "duration_seconds": result["duration_seconds"],
            "width": result["width"], "height": result["height"]}


if __name__ == "__main__":
    if len(sys.argv) != 3:
        raise SystemExit("usage: runner.py INPUT_JSON TASK_ROOT")
    data = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    print(json.dumps({"status": "succeeded", "result": execute(data, Path(sys.argv[2]))}))
