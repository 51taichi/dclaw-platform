"""Versioned first-phase work products, independent of DClaw transport."""

import copy
import importlib.util
import json
from pathlib import Path


STAGES = ("brief", "story", "script", "design", "storyboard", "shot_requirements")
CONFIRMABLE = frozenset({"script", "storyboard"})
DOWNSTREAM = {
    "brief": ("story", "script", "design", "storyboard", "shot_requirements"),
    "story": ("script", "design", "storyboard", "shot_requirements"),
    "script": ("design", "storyboard", "shot_requirements"),
    "design": ("storyboard", "shot_requirements"),
    "storyboard": ("shot_requirements",),
    "shot_requirements": (),
}
BASED_ON = {
    "brief": (), "story": (), "script": (),
    "design": ("script",),
    "storyboard": ("script", "design"),
    "shot_requirements": ("script", "design", "storyboard"),
}


class WorkflowError(ValueError):
    pass


def new_state(identity):
    if not isinstance(identity, dict) or not all(
        isinstance(identity.get(key), str) and identity[key]
        for key in ("installation_id", "user_id", "session_id")
    ):
        raise WorkflowError("trusted work identity is incomplete")
    return {
        "schema_version": 1,
        "identity": {key: identity[key] for key in ("installation_id", "user_id", "session_id")},
        "revisions": {stage: [] for stage in STAGES},
        "confirmed": {},
        "pending_cards": {},
        "processed_interactions": [],
    }


def check_state(state, identity):
    if not isinstance(state, dict) or state.get("schema_version") != 1:
        raise WorkflowError("unsupported work state version")
    if state.get("identity") != new_state(identity)["identity"]:
        raise WorkflowError("work identity mismatch")
    awaiting_source = state.get("awaiting_source_material")
    if awaiting_source is not None and awaiting_source not in {"idea", "copy", "material"}:
        raise WorkflowError("invalid source material wait state")
    limits = state.get("shot_limits")
    if limits is not None and (not isinstance(limits, dict)
            or (limits.get("count") is not None
                and (type(limits["count"]) is not int or limits["count"] < 1))
            or (limits.get("duration_seconds") is not None
                and (type(limits["duration_seconds"]) not in (int, float)
                     or limits["duration_seconds"] <= 0))):
        raise WorkflowError("invalid shot limits")
    if not isinstance(state.get("revisions"), dict) or not isinstance(state.get("confirmed"), dict):
        raise WorkflowError("work state is incomplete")
    for stage in STAGES:
        if not isinstance(state["revisions"].get(stage), list):
            raise WorkflowError("work revisions are incomplete")
    closed = state.get("production_closed")
    if closed is not None and (not isinstance(closed, dict)
            or not isinstance(state.get("aigc_workflow"), dict)
            or not isinstance(closed.get("material_task_id"), str)
            or not closed["material_task_id"]
            or not isinstance(closed.get("event_id"), str)
            or not closed["event_id"]
            or closed.get("material_task_id") != state.get("aigc_workflow", {}).get("material_task_id")):
        raise WorkflowError("production exit is not bound to the current task")


def latest(state, stage):
    if stage not in STAGES:
        raise WorkflowError("unknown work stage")
    revisions = state["revisions"][stage]
    if not revisions:
        return None
    revision = revisions[-1]
    for upstream in BASED_ON[stage]:
        expected = revision.get("based_on", {}).get(upstream)
        current = latest(state, upstream)
        if expected != (current["version"] if current is not None else None):
            return None
    return revision


def propose(state, stage, content, shots=None):
    if stage not in STAGES or not isinstance(content, str) or not content.strip():
        raise WorkflowError("invalid candidate")
    if stage in {"storyboard", "shot_requirements"} and not isinstance(shots, dict):
        raise WorkflowError("shot candidate needs structured shots")
    if stage == "shot_requirements":
        for shot in shots.get("shots", []):
            if not isinstance(shot, dict) or not isinstance(shot.get("generation_brief"), str) or not shot["generation_brief"].strip():
                raise WorkflowError("each shot needs a generation brief")
    updated = copy.deepcopy(state)
    for downstream in DOWNSTREAM[stage]:
        updated["confirmed"].pop(downstream, None)
        updated["pending_cards"].pop(downstream, None)
    updated["confirmed"].pop(stage, None)
    updated["pending_cards"].pop(stage, None)
    updated["pending_cards"].pop("interaction", None)
    version = f"v{len(updated['revisions'][stage]) + 1}"
    based_on = {
        upstream: latest(updated, upstream)["version"]
        for upstream in BASED_ON[stage]
        if latest(updated, upstream) is not None
    }
    revision = {
        "version": version,
        "status": "candidate",
        "content": content,
        "based_on": based_on,
    }
    if shots is not None:
        revision["shots"] = copy.deepcopy(shots)
    updated["revisions"][stage].append(revision)
    return updated, version


def register_pending_card(state, stage, version, interaction):
    if stage not in CONFIRMABLE or latest(state, stage) is None or latest(state, stage)["version"] != version:
        raise WorkflowError("card does not match current candidate")
    if not isinstance(interaction, dict) or interaction.get("state") != "PENDING":
        raise WorkflowError("card creation lacks a pending receipt")
    interaction_id = interaction.get("interaction_id")
    revision = interaction.get("interaction_revision")
    if not isinstance(interaction_id, str) or not interaction_id or not isinstance(revision, int) or revision < 1:
        raise WorkflowError("card receipt is incomplete")
    updated = copy.deepcopy(state)
    updated["pending_cards"][stage] = {
        "version": version,
        "interaction_id": interaction_id,
        "interaction_revision": revision,
    }
    return updated


def apply_verified_submission(state, event):
    """Call only after the platform adapter authenticates the card event."""
    if not isinstance(event, dict) or event.get("state") != "SUBMITTED":
        raise WorkflowError("no submitted card event")
    stage = event.get("stage")
    if stage not in CONFIRMABLE:
        raise WorkflowError("invalid confirmation stage")
    if event.get("identity") != state["identity"]:
        raise WorkflowError("card event belongs to another work identity")
    interaction_id = event.get("interaction_id")
    event_id = event.get("event_id")
    if not isinstance(event_id, str) or not event_id:
        raise WorkflowError("card event lacks an event id")
    event_marker = f"event:{event_id}"
    if interaction_id in state["processed_interactions"] or event_marker in state["processed_interactions"]:
        return copy.deepcopy(state)
    pending = state["pending_cards"].get(stage)
    if pending is None or any(event.get(key) != pending[key] for key in pending):
        raise WorkflowError("card event does not match current candidate")
    if latest(state, stage)["version"] != pending["version"]:
        raise WorkflowError("card event is for an old candidate")
    if event.get("task_key") != f"{stage}-approval" or event.get("choice") not in {"confirm", "revise"}:
        raise WorkflowError("invalid card action")
    updated = copy.deepcopy(state)
    updated["pending_cards"].pop(stage)
    updated["processed_interactions"].append(event_marker)
    if event["choice"] == "confirm":
        updated["confirmed"][stage] = pending["version"]
        latest(updated, stage)["status"] = "confirmed"
    return updated


def export_handoff(state, work_dir):
    script = latest(state, "script")
    design = latest(state, "design")
    storyboard = latest(state, "storyboard")
    requirements = latest(state, "shot_requirements")
    if not all((script, design, storyboard, requirements)):
        raise WorkflowError("handoff needs script, design, storyboard and shot requirements")
    if state["confirmed"].get("script") != script["version"]:
        raise WorkflowError("current script is not confirmed")
    if state["confirmed"].get("storyboard") != storyboard["version"]:
        raise WorkflowError("current storyboard is not confirmed")
    if storyboard["based_on"].get("script") != script["version"]:
        raise WorkflowError("storyboard uses a different script version")
    if design["based_on"].get("script") != script["version"]:
        raise WorkflowError("design uses a different script version")
    if requirements["based_on"].get("storyboard") != storyboard["version"]:
        raise WorkflowError("shot requirements use a different storyboard version")
    if requirements["based_on"].get("script") != script["version"]:
        raise WorkflowError("shot requirements use a different script version")
    if requirements["based_on"].get("design") != design["version"]:
        raise WorkflowError("shot requirements use a different design version")
    shot_data = copy.deepcopy(requirements["shots"])
    storyboard_ids = [shot.get("shot_id") for shot in storyboard["shots"].get("shots", [])]
    requirement_ids = [shot.get("shot_id") for shot in shot_data.get("shots", [])]
    if storyboard_ids != requirement_ids:
        raise WorkflowError("shot requirements do not match the confirmed storyboard")
    if any(shot.get("script_version", script["version"]) != script["version"] for shot in storyboard["shots"].get("shots", [])):
        raise WorkflowError("storyboard uses inconsistent shot script versions")
    if any(shot.get("script_version", script["version"]) != script["version"] for shot in shot_data["shots"]):
        raise WorkflowError("shot uses a different script version")
    spec = importlib.util.spec_from_file_location(
        "handoff_shot_validation", Path(__file__).with_name("shot_validation.py")
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    if module.validate(shot_data, Path(work_dir)):
        raise WorkflowError("shot requirements failed structural validation")
    shot_data["script_version"] = script["version"]
    shot_data["shot_plan_version"] = storyboard["version"]
    shot_data["status"] = "candidate_handoff"
    handoff = (
        f"# 逐镜头交接\n\n"
        f"剧本 {script['version']}：已确认；分镜 {storyboard['version']}：已确认；"
        f"逐镜要求 {requirements['version']}：候选试做。\n\n"
        f"## 剧本\n\n{script['content']}\n\n"
        f"## 人物与场景\n\n{design['content']}\n\n"
        f"## 分镜\n\n{storyboard['content']}\n\n"
        "镜头 ID、对白、声音、时长、生成要求和实际存在的素材引用见 `shots.json`。"
        "未提供的参考素材不写成现有资产；后续工具应按镜头 ID 回传尝试编号、真实文件和偏差。\n"
    )
    return {"shots.json": json.dumps(shot_data, ensure_ascii=False, indent=2) + "\n", "handoff.md": handoff}
