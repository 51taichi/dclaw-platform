"""Read a structured rea-video handoff without generating new story content."""

import json
import math
import re


MARKER = "DCLAW_REFERENCE_VIDEO_V1"
START = "BEGIN_REFERENCE_JSON\n"
END = "\nEND_REFERENCE_JSON"


class ReferenceSourceError(ValueError):
    pass


def parse(text):
    if not isinstance(text, str) or not text.startswith(MARKER):
        return None
    if text.count(START) != 1 or text.count(END) != 1:
        raise ReferenceSourceError("reference payload markers are incomplete")
    encoded = text.split(START, 1)[1].split(END, 1)[0]
    try:
        data = json.loads(encoded)
    except json.JSONDecodeError as exc:
        raise ReferenceSourceError("reference payload is invalid JSON") from exc
    if not isinstance(data, dict) or data.get("format") != "dclaw.reference-video.v1":
        raise ReferenceSourceError("unsupported reference payload")
    source = data.get("source")
    assets = data.get("assets")
    board = data.get("storyboard")
    if not all(isinstance(item, dict) for item in (source, assets, board)):
        raise ReferenceSourceError("reference payload is incomplete")
    if not re.fullmatch(r"[a-f0-9]{64}", str(source.get("video_sha256_reported", ""))):
        raise ReferenceSourceError("source fingerprint is missing")
    if any(not isinstance(assets.get(key), dict) or not assets[key]
           for key in ("characters", "scenes", "props")):
        raise ReferenceSourceError("asset definitions are incomplete")
    if not isinstance(assets.get("style"), str) or not assets["style"].strip():
        raise ReferenceSourceError("visual style is missing")
    shots = board.get("shots")
    if not isinstance(shots, list) or not 1 <= len(shots) <= 48:
        raise ReferenceSourceError("shot count is invalid")
    if source.get("shot_count") != len(shots):
        raise ReferenceSourceError("shot count differs from source")
    elapsed = 0.0
    for index, shot in enumerate(shots, 1):
        if not isinstance(shot, dict) or shot.get("shot_id") != f"SHOT-{index:02d}":
            raise ReferenceSourceError("shot IDs are missing or unordered")
        start = shot.get("start_seconds")
        duration = shot.get("duration_seconds")
        if (not isinstance(start, (int, float)) or isinstance(start, bool)
                or not math.isfinite(start) or abs(start - elapsed) > 0.005
                or not isinstance(duration, (int, float)) or isinstance(duration, bool)
                or not math.isfinite(duration) or duration <= 0):
            raise ReferenceSourceError("shot timeline is invalid")
        elapsed = round(elapsed + duration, 3)
    if (not isinstance(source.get("duration_seconds"), (int, float))
            or abs(elapsed - source["duration_seconds"]) > 0.005):
        raise ReferenceSourceError("source duration differs from shots")
    if any(not isinstance(board.get(key), dict) or not board[key]
           for key in ("characters", "scenes", "props")):
        raise ReferenceSourceError("storyboard references are incomplete")
    for shot in shots:
        if shot.get("scene_id") not in board["scenes"]:
            raise ReferenceSourceError("shot references an unknown scene")
        if any(ref not in board["characters"] for ref in shot.get("characters", [])):
            raise ReferenceSourceError("shot references an unknown character")
        if any(ref not in board["props"] for ref in shot.get("props", [])):
            raise ReferenceSourceError("shot references an unknown prop")
    return data


def render_assets(data):
    assets = data["assets"]
    lines = ["参考视频资产候选", "", f"画面风格：{assets['style']}", "", "人物："]
    for key, entry in assets["characters"].items():
        lines.append(f"- {key} {entry['name']}：{entry['look']}；作用：{entry['role']}")
    lines.extend(("", "场景："))
    for key, entry in assets["scenes"].items():
        lines.append(f"- {key} {entry['where']}（{entry['when']}）：{entry['look']}")
    lines.extend(("", "关键道具："))
    for key, entry in assets["props"].items():
        lines.append(f"- {key} {entry['name']}：{entry['note']}")
    lines.extend(("", "以上来自逆向资料，制作方式推断不作为资产事实。"))
    return "\n".join(lines)


def render_storyboard(data):
    source = data["source"]
    lines = [f"来源分镜：{source['shot_count']} 镜，{source['duration_seconds']:g} 秒。"]
    for shot in data["storyboard"]["shots"]:
        end = round(shot["start_seconds"] + shot["duration_seconds"], 3)
        lines.append(
            f"{shot['shot_id']} {shot['start_seconds']:g}-{end:g} 秒 | "
            f"{shot['narrative_purpose']} | {shot['visual']}"
        )
    lines.append("镜头编号、顺序和时间由逆向资料直接整理；未通过模型补写。")
    return "\n".join(lines)
