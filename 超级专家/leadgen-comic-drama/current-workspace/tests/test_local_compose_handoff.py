import asyncio
import importlib.util
from pathlib import Path
import unittest


MODULE = Path(__file__).parents[1] / "agent" / "local_compose_handoff.py"
spec = importlib.util.spec_from_file_location("local_compose_handoff_test", MODULE)
handoff = importlib.util.module_from_spec(spec)
spec.loader.exec_module(handoff)
EXPORT = {"width": 1280, "height": 720, "fps": 25}


def bound_file(slot, order, device="device-1"):
    return {"slot": slot, "order": order, "file": {
        "local_file_ref": "lfr_" + slot.replace("_", "a") + "a" * 40,
        "display_name": slot + ".mp4", "mime_type": "video/mp4",
        "size_bytes": 100, "device_id": device, "last_modified_ms": 1,
    }}


class Host:
    def __init__(self, response=None, prepared=None):
        self.calls = []
        self.response = response or {"contract": "local.task.outputs.bind/1", "status": "bound",
                                     "expires_at": 1_800_000_000,
                                     "files": [bound_file("clip_02", 1), bound_file("clip_01", 0)]}
        self.prepared = prepared or {
            "contract": "local.runtime.prepare/1", "status": "ready",
            "capability_id": handoff.CAPABILITY_ID, "package_id": handoff.CAPABILITY_ID,
            "package_version": handoff.PACKAGE_VERSION, "min_runner_version": "1.3.0",
            "device_id": "device-1", "runner_version": "1.4.10", "user_action": "none",
        }

    async def call(self, name, payload):
        self.calls.append((name, payload))
        if name == "local.runtime.prepare/1":
            return self.prepared
        if name == "local.task.outputs.bind/1":
            return self.response
        return {"contract": "local.task.receipt/1", "task_id": "compose-task",
                "capability_id": handoff.CAPABILITY_ID,
                "idempotency_key": payload["idempotency_key"],
                "status": "queued", "error_code": None,
                "artifact_ids": [], "result_sha256": None}


class ComposeHandoffTests(unittest.TestCase):
    def test_binds_then_starts_in_source_order(self):
        host = Host()
        prepared, bound, started = asyncio.run(handoff.bind_prepare_and_start(
            host, "source-task", ["clip_01", "clip_02"],
            audio_policy="mute", output=EXPORT))
        self.assertEqual([name for name, _ in host.calls],
                         ["local.task.outputs.bind/1", "local.runtime.prepare/1",
                          "local.task.start/1"])
        self.assertEqual(prepared["status"], "ready")
        self.assertEqual(host.calls[1][1], {"capability_id": handoff.CAPABILITY_ID,
                                            "device_id": "device-1"})
        request = host.calls[2][1]
        self.assertEqual(request["capability_id"], "dclaw.ffmpeg.task.plan")
        self.assertEqual(request["input"]["plan_version"], "2")
        self.assertEqual(request["input"]["clips"], [
            {"slot": "clip_01"},
            {"slot": "clip_02"},
        ])
        self.assertEqual(request["input"]["output"]["audio_policy"], "mute")
        self.assertEqual(request["local_file_bindings"]["clip_01"],
                         {"local_file_ref": bound["files"][1]["file"]["local_file_ref"],
                          "access": "read"})
        self.assertEqual(started["task_id"], "compose-task")
        self.assertEqual(request["idempotency_key"],
                         handoff.task_key("source-task", request["input"]))

    def test_unready_source_never_starts(self):
        host = Host({"contract": "local.task.outputs.bind/1", "status": "source_not_ready"})
        prepared, bound, started = asyncio.run(handoff.bind_prepare_and_start(
            host, "source-task", ["clip_01", "clip_02"],
            audio_policy="mute", output=EXPORT))
        self.assertIsNone(prepared)
        self.assertEqual(bound["status"], "source_not_ready")
        self.assertIsNone(started)
        self.assertEqual(len(host.calls), 1)

    def test_preparing_binds_but_never_starts(self):
        host = Host(prepared={"contract": "local.runtime.prepare/1", "status": "preparing",
                              "capability_id": handoff.CAPABILITY_ID,
                              "package_id": handoff.CAPABILITY_ID,
                              "package_version": handoff.PACKAGE_VERSION,
                              "min_runner_version": "1.3.0", "device_id": "device-1",
                              "runner_version": "1.4.9", "user_action": "wait"})
        prepared, bound, started = asyncio.run(handoff.bind_prepare_and_start(
            host, "source-task", ["clip_01", "clip_02"],
            audio_policy="mute", output=EXPORT))
        self.assertEqual(prepared["status"], "preparing")
        self.assertEqual(bound["status"], "bound")
        self.assertIsNone(started)
        self.assertEqual([name for name, _ in host.calls],
                         ["local.task.outputs.bind/1", "local.runtime.prepare/1"])

    def test_ready_capability_on_old_helper_never_starts_v2(self):
        host = Host()
        host.prepared["runner_version"] = "1.4.9"
        prepared, bound, started = asyncio.run(handoff.bind_prepare_and_start(
            host, "source-task", ["clip_01", "clip_02"],
            audio_policy="mute", output=EXPORT))
        self.assertEqual(prepared["status"], "ready")
        self.assertEqual(bound["status"], "bound")
        self.assertIsNone(started)
        self.assertEqual(len(host.calls), 2)

    def test_open_ended_trim_and_custom_order(self):
        host = Host()
        _, _, started = asyncio.run(handoff.bind_prepare_and_start(
            host, "source-task", ["clip_02", "clip_01"],
            clips=[{"slot": "clip_02", "trim_start_ms": 1000},
                   {"slot": "clip_01", "trim_end_ms": 2000}],
            audio_policy="preserve", output=EXPORT))
        self.assertEqual(started["status"], "queued")
        request = host.calls[-1][1]
        self.assertEqual(request["input"]["clips"], [
            {"slot": "clip_02", "trim_start_ms": 1000},
            {"slot": "clip_01", "trim_end_ms": 2000},
        ])
        self.assertEqual(request["input"]["output"]["audio_policy"], "preserve")

    def test_wrong_package_version_never_starts(self):
        host = Host()
        host.prepared["package_version"] = "0.2.0"
        with self.assertRaises(handoff.ComposeHandoffError):
            asyncio.run(handoff.bind_prepare_and_start(
                host, "source-task", ["clip_01", "clip_02"],
                audio_policy="mute", output=EXPORT))
        self.assertEqual(len(host.calls), 2)

    def test_wrong_slot_or_device_never_starts(self):
        for files in ([bound_file("clip_01", 0)],
                      [bound_file("clip_01", 0), bound_file("clip_02", 1, "device-2")]):
            with self.subTest(files=files):
                host = Host({"contract": "local.task.outputs.bind/1", "status": "bound",
                             "expires_at": 1_800_000_000, "files": files})
                with self.assertRaises(handoff.ComposeHandoffError):
                    asyncio.run(handoff.bind_prepare_and_start(
                        host, "source-task", ["clip_01", "clip_02"],
                        audio_policy="mute", output=EXPORT))
                self.assertEqual(len(host.calls), 1)

    def test_rejects_raw_ffmpeg_arguments(self):
        plan = {"plan_version": "2", "clips": [{"slot": "clip_01"}],
                "output": {"filename": "demo.mp4", "width": 1280,
                           "height": 720, "fps": 25, "audio_policy": "mute"},
                "arguments": ["-i", "input.mp4"]}
        with self.assertRaises(handoff.ComposeHandoffError):
            handoff._validate(plan, "local-ffmpeg-task-plan-input.schema.json")

    def test_succeeded_task_needs_output_receipt_for_business_completion(self):
        task = {"contract": "local.task.receipt/1", "task_id": "compose-task",
                "capability_id": handoff.CAPABILITY_ID, "idempotency_key": "key-1",
                "status": "succeeded", "error_code": None,
                "artifact_ids": [], "result_sha256": None}
        self.assertEqual(handoff.verified_task(task, "compose-task", "key-1"), task)
        runtime_path = MODULE.with_name("runtime.py")
        runtime_spec = importlib.util.spec_from_file_location("runtime_compose_result_test", runtime_path)
        runtime = importlib.util.module_from_spec(runtime_spec)
        runtime_spec.loader.exec_module(runtime)
        self.assertEqual(runtime._local_compose_result(task)["status"], "blocked")


if __name__ == "__main__":
    unittest.main()
