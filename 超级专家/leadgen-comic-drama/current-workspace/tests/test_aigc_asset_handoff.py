import importlib.util
from pathlib import Path
import unittest


MODULE = Path(__file__).parents[1] / "agent" / "aigc_asset_handoff.py"
spec = importlib.util.spec_from_file_location("aigc_asset_handoff_test", MODULE)
handoff = importlib.util.module_from_spec(spec)
spec.loader.exec_module(handoff)


def case():
    binding = {"material_task_id": "task-1", "canvas_id": "canvas-1"}
    snapshot = {
        "contract": "aigc.task.snapshot/1", "status": "found",
        "material_task_id": "task-1", "workflow_id": "workflow-1",
        "canvas_id": "canvas-1", "task_status": "in_progress",
        "task_version": 1, "submitted_asset_id": None,
        "node_jobs": [
            {"node_id": "video_SHOT_001", "job_id": "job-1", "job_status": "succeeded"},
            {"node_id": "video_SHOT_002", "job_id": "job-2", "job_status": "failed"},
            {"node_id": "video_SHOT_005", "job_id": "job-5", "job_status": "succeeded"},
        ],
        "generation_assets": [
            {"node_id": "video_SHOT_001", "job_id": "job-1", "asset_id": "asset-1", "asset_kind": "video"},
            {"node_id": "video_SHOT_005", "job_id": "job-5", "asset_id": "asset-5", "asset_kind": "video"},
        ],
    }
    manifest = {
        "contract": "aigc.task.assets.list/1", "status": "found",
        "material_task_id": "task-1", "assets": [
            {"asset_id": "asset-5", "node_id": "video_SHOT_005", "job_id": "job-5",
             "kind": "video", "name": "SHOT_005.mp4", "mime_type": "video/mp4",
             "size_bytes": 500, "sha256": "b" * 64},
            {"asset_id": "asset-1", "node_id": "video_SHOT_001", "job_id": "job-1",
             "kind": "video", "name": "SHOT_001.mp4", "mime_type": "video/mp4",
             "size_bytes": 100, "sha256": "a" * 64},
        ],
    }
    return binding, snapshot, manifest


class AssetHandoffTests(unittest.TestCase):
    def test_partial_task_uses_storyboard_order_not_manifest_order(self):
        binding, snapshot, manifest = case()
        plan = handoff.build_video_plan(binding, snapshot, manifest,
                                        ["SHOT-01", "SHOT-02", "SHOT-05"])
        self.assertEqual([(item["asset_id"], item["slot"], item["order"])
                          for item in plan["assets"]],
                         [("asset-1", "clip_01", 0), ("asset-5", "clip_02", 1)])
        self.assertTrue(all(item["destination"] == "res" for item in plan["assets"]))
        self.assertEqual(plan["idempotency_key"], handoff.build_video_plan(
            binding, snapshot, manifest, ["SHOT-01", "SHOT-02", "SHOT-05"]
        )["idempotency_key"])

    def test_task_mismatch_is_rejected(self):
        binding, snapshot, manifest = case()
        manifest["material_task_id"] = "other-task"
        with self.assertRaises(handoff.AssetHandoffError):
            handoff.build_video_plan(binding, snapshot, manifest, ["SHOT-01", "SHOT-05"])

    def test_failed_job_asset_is_rejected(self):
        binding, snapshot, manifest = case()
        manifest["assets"][0]["job_id"] = "job-2"
        with self.assertRaises(handoff.AssetHandoffError):
            handoff.build_video_plan(binding, snapshot, manifest, ["SHOT-01", "SHOT-05"])

    def test_duplicate_successful_shot_needs_explicit_selection(self):
        binding, snapshot, manifest = case()
        duplicate = dict(manifest["assets"][0], asset_id="asset-6")
        manifest["assets"].append(duplicate)
        snapshot["generation_assets"].append({"node_id": "video_SHOT_005",
                                              "job_id": "job-5", "asset_id": "asset-6",
                                              "asset_kind": "video"})
        with self.assertRaises(handoff.AssetHandoffError):
            handoff.build_video_plan(binding, snapshot, manifest, ["SHOT-01", "SHOT-05"])

    def test_one_successful_video_can_be_localized(self):
        binding, snapshot, manifest = case()
        manifest["assets"] = manifest["assets"][:1]
        plan = handoff.build_video_plan(binding, snapshot, manifest, ["SHOT-01", "SHOT-05"])
        self.assertEqual([item["asset_id"] for item in plan["assets"]], ["asset-5"])

    def test_opaque_video_nodes_are_kept_in_stable_order(self):
        binding, snapshot, manifest = case()
        for job in snapshot["node_jobs"]:
            job["node_id"] = job["node_id"].replace("video_SHOT_001", "video-a").replace(
                "video_SHOT_005", "video-b")
        for asset in snapshot["generation_assets"]:
            asset["node_id"] = asset["node_id"].replace("video_SHOT_001", "video-a").replace(
                "video_SHOT_005", "video-b")
        for asset in manifest["assets"]:
            asset["node_id"] = asset["node_id"].replace("video_SHOT_001", "video-a").replace(
                "video_SHOT_005", "video-b")
            asset["name"] = "output.mp4"
        available = handoff.available_videos(binding, snapshot, manifest,
                                             ["SHOT-01", "SHOT-05"])
        self.assertEqual(available["asset_ids"], ["asset-1", "asset-5"])
        self.assertFalse(available["order_verified"])
        self.assertEqual(available["manifest_video_count"], 2)
        self.assertEqual([item["asset_id"] for item in handoff.build_video_plan(
            binding, snapshot, manifest, ["SHOT-01", "SHOT-05"])["assets"]],
                         ["asset-1", "asset-5"])

    def test_image_only_manifest_reports_no_video(self):
        binding, snapshot, manifest = case()
        for asset in snapshot["generation_assets"]:
            asset["asset_kind"] = "image"
        for asset in manifest["assets"]:
            asset["kind"] = "image"
            asset["mime_type"] = "image/png"
        available = handoff.available_videos(binding, snapshot, manifest,
                                             ["SHOT-01", "SHOT-05"])
        self.assertEqual(available["asset_ids"], [])
        self.assertEqual(available["snapshot_video_count"], 0)
        self.assertEqual(available["manifest_asset_count"], 2)

    def test_receipt_matches_localize_task_and_key(self):
        receipt = {"contract": "local.task.receipt/1", "task_id": "local-1",
                   "capability_id": "aigc.task.assets.localize/1", "idempotency_key": "key-1",
                   "status": "succeeded", "error_code": None,
                   "artifact_ids": ["artifact_" + "a" * 32], "result_sha256": "b" * 64}
        self.assertEqual(handoff.verified_receipt(receipt, "local-1", "key-1"), receipt)
        with self.assertRaises(handoff.AssetHandoffError):
            handoff.verified_receipt(receipt, "other-task", "key-1")
        with self.assertRaises(handoff.AssetHandoffError):
            handoff.verified_receipt(receipt, "local-1", "other-key")

    def test_localize_success_accepts_schema_valid_empty_result(self):
        receipt = {"contract": "local.task.receipt/1", "task_id": "local-1",
                   "capability_id": "aigc.task.assets.localize/1",
                   "idempotency_key": None, "status": "succeeded",
                   "error_code": None, "artifact_ids": [], "result_sha256": None}
        self.assertEqual(handoff.verified_receipt(receipt, "local-1", "key-1"), receipt)
        with self.assertRaises(handoff.AssetHandoffError):
            handoff.verified_receipt(receipt, "other-task", "key-1")

    def test_rejected_receipt_is_valid_only_at_start(self):
        receipt = {"contract": "local.task.receipt/1", "status": "rejected",
                   "error_code": "LOCAL_GATEWAY.DEVICE_NOT_READY"}
        self.assertEqual(handoff.verified_receipt(
            receipt, None, "key-1", allow_rejected=True), receipt)
        with self.assertRaises(handoff.AssetHandoffError):
            handoff.verified_receipt(receipt, "local-1", "key-1")


if __name__ == "__main__":
    unittest.main()
