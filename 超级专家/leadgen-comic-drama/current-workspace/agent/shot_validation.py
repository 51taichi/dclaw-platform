#!/usr/bin/env python3
"""Validate a model-neutral shot plan without changing the work directory."""

import argparse
import json
import math
from pathlib import Path


def positive_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value > 0


def validate(data, work_dir):
    errors = []
    if not isinstance(data, dict):
        return ["shots.json must contain an object"]

    shots = data.get("shots")
    if not isinstance(shots, list) or not shots:
        return ["shots must be a nonempty list"]

    characters = data.get("characters", {})
    scenes = data.get("scenes", {})
    props = data.get("props", {})
    for label, value in (("characters", characters), ("scenes", scenes), ("props", props)):
        if not isinstance(value, dict):
            errors.append(f"{label} must be an object")
    if errors:
        return errors

    seen = set()
    elapsed = 0
    with_starts = any(isinstance(shot, dict) and "start_seconds" in shot for shot in shots)
    root = work_dir.resolve()

    for index, shot in enumerate(shots, 1):
        if not isinstance(shot, dict):
            errors.append(f"shot {index} must be an object")
            continue
        if "character_ids" in shot or "prop_ids" in shot:
            errors.append(f"shot {index}: use characters and props for references")
        shot_id = shot.get("shot_id")
        label = shot_id if isinstance(shot_id, str) and shot_id else f"shot {index}"
        if not isinstance(shot_id, str) or not shot_id:
            errors.append(f"shot {index} needs a shot_id")
        else:
            if shot_id in seen:
                errors.append(f"duplicate shot_id: {shot_id}")
            seen.add(shot_id)

        duration = shot.get("duration_seconds")
        if not positive_number(duration):
            errors.append(f"{label}: duration_seconds must be positive")
        if with_starts:
            start = shot.get("start_seconds")
            if not isinstance(start, (int, float)) or isinstance(start, bool) or not math.isfinite(start):
                errors.append(f"{label}: start_seconds is missing or invalid")
            elif not math.isclose(start, elapsed, abs_tol=1e-6):
                errors.append(f"{label}: start_seconds {start} does not follow {elapsed}")
        if positive_number(duration):
            elapsed += duration

        scene_id = shot.get("scene_id")
        if scene_id is not None and (not isinstance(scene_id, str) or scene_id not in scenes):
            errors.append(f"{label}: unknown scene_id {scene_id}")
        for field, lookup in (("characters", characters), ("props", props)):
            refs = shot.get(field, [])
            if not isinstance(refs, list):
                errors.append(f"{label}: {field} must be a list")
                continue
            for ref in refs:
                if not isinstance(ref, str) or ref not in lookup:
                    errors.append(f"{label}: unknown {field} ID {ref}")
        dialogue = shot.get("dialogue", [])
        if not isinstance(dialogue, list):
            errors.append(f"{label}: dialogue must be a list")
        else:
            for line in dialogue:
                if not isinstance(line, dict) or not isinstance(line.get("speaker"), str) or line["speaker"] not in characters:
                    errors.append(f"{label}: dialogue speaker is not a defined character")

        assets = shot.get("asset_refs", [])
        if not isinstance(assets, list):
            errors.append(f"{label}: asset_refs must be a list")
            continue
        for ref in assets:
            if not isinstance(ref, str) or not ref:
                errors.append(f"{label}: asset reference must be a path string")
                continue
            path = Path(ref)
            if path.is_absolute() or not (root / path).resolve().is_relative_to(root):
                errors.append(f"{label}: asset path escapes work directory: {ref}")
            elif not (root / path).is_file():
                errors.append(f"{label}: asset file does not exist: {ref}")

    planned = data.get("format", {}).get("planned_duration_seconds") if isinstance(data.get("format", {}), dict) else None
    if planned is not None:
        if not positive_number(planned) or not math.isclose(planned, elapsed, abs_tol=1e-6):
            errors.append(f"planned_duration_seconds {planned} does not match shot total {elapsed}")
    return errors


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("work_dir", type=Path)
    args = parser.parse_args()
    source = args.work_dir / "shots.json"
    try:
        data = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        parser.exit(1, f"Cannot read {source}: {exc}\n")
    errors = validate(data, args.work_dir)
    if errors:
        parser.exit(1, "FAIL\n" + "\n".join(errors) + "\n")
    print(f"PASS shots={len(data['shots'])} duration={sum(shot['duration_seconds'] for shot in data['shots'])}")


if __name__ == "__main__":
    main()
