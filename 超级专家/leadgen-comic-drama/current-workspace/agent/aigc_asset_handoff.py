"""Build a task-scoped download plan from verified AIGC video assets."""

import hashlib
import json
from pathlib import Path
import re
import sys


sys.path.insert(0, str(Path(__file__).with_name("_vendor")))
from jsonschema import Draft202012Validator


class AssetHandoffError(ValueError):
    pass


def _validate(value, filename):
    schema = json.loads(Path(__file__).with_name(filename).read_text(encoding="utf-8"))
    Draft202012Validator.check_schema(schema)
    if not Draft202012Validator(schema).is_valid(value):
        raise AssetHandoffError("contract_invalid")


def _shot_number(value):
    match = re.search(r"(?:SHOT[-_]?|(?<![A-Za-z])S)0*(\d+)(?!\d)", value, re.I)
    return int(match.group(1)) if match else None


def available_videos(binding, snapshot, manifest, shot_ids):
    _validate(snapshot, "aigc-task-snapshot-response.schema.json")
    _validate(manifest, "aigc-assets-list-response.schema.json")
    task_id = binding.get("material_task_id") if isinstance(binding, dict) else None
    if (not task_id or snapshot.get("status") != "found"
            or manifest.get("status") != "found"
            or snapshot["material_task_id"] != task_id
            or snapshot["canvas_id"] != binding.get("canvas_id")
            or manifest["material_task_id"] != task_id):
        raise AssetHandoffError("task_binding_invalid")

    order = [_shot_number(shot_id) for shot_id in shot_ids]
    if (not order or None in order or len(set(order)) != len(order)):
        raise AssetHandoffError("shot_order_invalid")
    succeeded = {(job["node_id"], job["job_id"]) for job in snapshot["node_jobs"]
                 if job["job_status"] == "succeeded"}
    generated = {(asset["asset_id"], asset["node_id"], asset["job_id"])
                 for asset in snapshot["generation_assets"]
                 if asset["asset_kind"] == "video"}
    by_shot = {}
    video_assets = []
    unmapped = False
    for asset in manifest["assets"]:
        if asset["kind"] != "video":
            continue
        identity = (asset["asset_id"], asset["node_id"], asset["job_id"])
        if identity not in generated or identity[1:] not in succeeded:
            raise AssetHandoffError("asset_job_invalid")
        if asset["mime_type"] not in (None, "video/mp4"):
            raise AssetHandoffError("asset_format_invalid")
        video_assets.append(asset)
        number = _shot_number(asset["node_id"]) or _shot_number(asset["name"])
        if number in order:
            if number in by_shot:
                raise AssetHandoffError("asset_selection_ambiguous")
            by_shot[number] = asset["asset_id"]
        else:
            unmapped = True

    if unmapped:
        if len({asset["node_id"] for asset in video_assets}) != len(video_assets):
            raise AssetHandoffError("asset_selection_ambiguous")
        selected = [asset["asset_id"] for asset in sorted(
            video_assets, key=lambda item: (item["node_id"], item["job_id"], item["asset_id"]))]
        missing = []
        order_verified = False
    else:
        selected = [by_shot[number] for number in order if number in by_shot]
        missing = [shot_id for shot_id, number in zip(shot_ids, order)
                   if number not in by_shot]
        order_verified = True
    if len(set(selected)) != len(selected):
        raise AssetHandoffError("asset_selection_ambiguous")
    return {"asset_ids": selected, "missing_shot_ids": missing,
            "order_verified": order_verified,
            "manifest_video_count": len(video_assets),
            "snapshot_video_count": sum(asset["asset_kind"] == "video"
                                        for asset in snapshot["generation_assets"]),
            "manifest_asset_count": len(manifest["assets"])}


def build_video_plan(binding, snapshot, manifest, shot_ids):
    available = available_videos(binding, snapshot, manifest, shot_ids)
    selected = available["asset_ids"]
    if not 1 <= len(selected) <= 100:
        raise AssetHandoffError("insufficient_video_assets")
    task_id = binding["material_task_id"]
    material = json.dumps([task_id, selected], ensure_ascii=False,
                          separators=(",", ":")).encode("utf-8")
    request = {
        "material_task_id": task_id,
        "idempotency_key": "localize-" + hashlib.sha256(material).hexdigest(),
        "assets": [
            {"asset_id": asset_id, "usage": "timeline_clip",
             "slot": f"clip_{index:02d}", "order": index - 1, "destination": "res"}
            for index, asset_id in enumerate(selected, 1)
        ],
    }
    _validate(request, "aigc-assets-localize-request.schema.json")
    return request


def verified_receipt(receipt, task_id, key, *, allow_rejected=False):
    _validate(receipt, "local-task-receipt.schema.json")
    if allow_rejected and receipt.get("status") == "rejected":
        return receipt
    if (receipt.get("status") in {"not_found", "unavailable", "rejected"}
            or receipt.get("capability_id") != "aigc.task.assets.localize/1"
            or receipt.get("idempotency_key") not in (None, key)
            or not receipt.get("task_id")
            or (task_id is not None and receipt["task_id"] != task_id)):
        raise AssetHandoffError("localize_receipt_invalid")
    return receipt
