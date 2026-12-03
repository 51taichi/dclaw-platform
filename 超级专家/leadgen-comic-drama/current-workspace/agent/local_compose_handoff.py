"""Bind existing clips and start the platform's structured FFmpeg task."""

import hashlib
import json
from pathlib import Path
import re
import sys


sys.path.insert(0, str(Path(__file__).with_name("_vendor")))
from jsonschema import Draft202012Validator


CAPABILITY_ID = "dclaw.ffmpeg.task.plan"
LEGACY_CAPABILITY_ID = "leadgen_comic_drama.video_compose"
PACKAGE_VERSION = "0.1.0"
MIN_V2_HELPER_VERSION = (1, 4, 10)


class ComposeHandoffError(ValueError):
    pass


def _validate(value, filename):
    schema = json.loads(Path(__file__).with_name(filename).read_text(encoding="utf-8"))
    if not Draft202012Validator(schema).is_valid(value):
        raise ComposeHandoffError("contract_invalid")


def task_key(source_task_id, timeline):
    material = json.dumps([source_task_id, timeline], sort_keys=True,
                          separators=(",", ":")).encode("utf-8")
    return "ffmpeg-plan-" + hashlib.sha256(material).hexdigest()


def helper_ready_for_v2(prepared):
    version = prepared.get("runner_version")
    if not isinstance(version, str) or not re.fullmatch(r"\d+\.\d+\.\d+", version):
        return False
    return tuple(map(int, version.split("."))) >= MIN_V2_HELPER_VERSION


def verified_task(receipt, task_id, key):
    _validate(receipt, "local-task-receipt.schema.json")
    if (receipt.get("status") in {"rejected", "unavailable", "not_found"}
            or receipt.get("capability_id") not in {CAPABILITY_ID, LEGACY_CAPABILITY_ID}
            or receipt.get("task_id") != task_id
            or receipt.get("idempotency_key") != key):
        raise ComposeHandoffError("compose_receipt_mismatch")
    return receipt


async def bind_prepare_and_start(host, source_task_id, slots, *, audio_policy, output,
                                 clips=None):
    if not 1 <= len(slots) <= 16 or len(set(slots)) != len(slots):
        raise ComposeHandoffError("clip_selection_invalid")

    clips = clips if clips is not None else [{"slot": slot} for slot in slots]
    timeline = {
        "plan_version": "2",
        "clips": clips,
        "output": {"filename": "complete-compose.mp4", **output,
                   "audio_policy": audio_policy},
    }
    _validate(timeline, "local-ffmpeg-task-plan-input.schema.json")
    if set(item["slot"] for item in clips) != set(slots):
        raise ComposeHandoffError("clip_selection_invalid")

    bind_request = {"source_task_id": source_task_id, "slots": slots}
    _validate(bind_request, "local-task-outputs-bind-request.schema.json")
    bound = await host.call("local.task.outputs.bind/1", bind_request)
    _validate(bound, "local-task-outputs-bind-response.schema.json")
    if bound["status"] != "bound":
        return None, bound, None

    files = bound["files"]
    devices = {item["file"]["device_id"] for item in files}
    if (len(files) != len(slots) or {item["slot"] for item in files} != set(slots)
            or len({item["order"] for item in files}) != len(files)
            or len(devices) != 1):
        raise ComposeHandoffError("bound_files_mismatch")
    device_id = next(iter(devices))

    prepare_request = {"capability_id": CAPABILITY_ID, "device_id": device_id}
    _validate(prepare_request, "local-runtime-prepare-request.schema.json")
    prepared = await host.call("local.runtime.prepare/1", prepare_request)
    _validate(prepared, "local-runtime-prepare-response.schema.json")
    if prepared.get("capability_id") not in (None, CAPABILITY_ID):
        raise ComposeHandoffError("prepare_capability_mismatch")
    if prepared["status"] in {"ready", "preparing", "device_not_ready", "runner_update_required"}:
        if prepared["package_version"] != PACKAGE_VERSION:
            raise ComposeHandoffError("prepare_package_mismatch")
    if prepared["status"] != "ready":
        return prepared, bound, None
    if prepared["device_id"] != device_id:
        raise ComposeHandoffError("prepare_device_mismatch")
    if not helper_ready_for_v2(prepared):
        return prepared, bound, None

    bound_by_slot = {item["slot"]: item for item in files}
    start = {
        "capability_id": CAPABILITY_ID,
        "input": timeline,
        "idempotency_key": task_key(source_task_id, timeline),
        "local_file_bindings": {
            slot: {"local_file_ref": bound_by_slot[slot]["file"]["local_file_ref"],
                   "access": "read"}
            for slot in slots
        },
    }
    _validate(start, "local-task-start-request.schema.json")
    receipt = await host.call("local.task.start/1", start)
    _validate(receipt, "local-task-receipt.schema.json")
    if receipt["status"] not in {"rejected", "unavailable", "not_found"} and (
            receipt["capability_id"] != CAPABILITY_ID
            or receipt["idempotency_key"] != start["idempotency_key"]
            or not receipt["task_id"]):
        raise ComposeHandoffError("start_receipt_mismatch")
    return prepared, bound, receipt
