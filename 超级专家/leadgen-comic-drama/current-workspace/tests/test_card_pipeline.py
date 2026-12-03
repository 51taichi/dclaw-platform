import asyncio
import importlib.util
import json
from pathlib import Path
import unittest
from jsonschema import Draft202012Validator

SOURCE = Path(__file__).parents[1] / "agent" / "card_pipeline.py"
LIVE_CATALOG = json.loads(
    (Path(__file__).parent / "fixtures" / "single-select-live-catalog.json").read_text(
        encoding="utf-8"
    )
)
AGENT_EXECUTE_VALIDATOR = Draft202012Validator(json.loads(
    (Path(__file__).parent / "fixtures" / "agent-execute-v2-request.schema.json").read_text(
        encoding="utf-8"
    )
))
SPEC = importlib.util.spec_from_file_location("card_pipeline", SOURCE)
pipeline = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(pipeline)

class FakeHost:
    def __init__(self, results):
        self.results = iter(results)
        self.calls = []
        self.stage_calls = []

    async def call(self, name, payload):
        if name == "capability.stage.enter/1":
            self.stage_calls.append(payload["stage"])
            return {"contract": name, "stage": payload["stage"], "guide": {
                "owner": "test-platform", "stage": payload["stage"],
                "instructions": "Use the current stage contract.",
                "host_apis": ["agent.execute"],
                "answer_kind_map": {"one_choice": ["single_select"]},
            }}
        if name == "agent.execute":
            AGENT_EXECUTE_VALIDATOR.validate(payload)
        self.calls.append((name, payload))
        return next(self.results)


class CardPipelineTests(unittest.TestCase):
    def test_official_agent_execute_request_modes(self):
        messages = [{"role": "user", "content": "继续"}]
        for request in (
            {"messages": messages},
            {"messages": messages, "execution_mode": "candidate"},
            {"messages": messages, "execution_mode": "candidate",
             "response_format": "json_object"},
            {"messages": messages, "execution_mode": "agent_loop", "instruction": "继续任务"},
        ):
            self.assertTrue(AGENT_EXECUTE_VALIDATOR.is_valid(request))
        for request in (
            {"messages": messages, "response_format": "json_object"},
            {"messages": messages, "execution_mode": "candidate", "instruction": "继续任务"},
            {"messages": messages, "response_format": "json_object",
             "execution_mode": "agent_loop", "instruction": "继续任务"},
        ):
            self.assertFalse(AGENT_EXECUTE_VALIDATOR.is_valid(request))

    def test_official_live_catalog_example_and_invalid_cards(self):
        component = pipeline.live_component(LIVE_CATALOG, "single_select")
        example = pipeline.component_card_example(component)
        pipeline.validate_live_schema(example, component["schema"])
        for invalid in (
            {"options": example["options"]},
            {**example, "unexpected": True},
            {**example, "options": [{"text": "only one"}]},
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                pipeline.validate_live_schema(invalid, component["schema"])

    def test_safe_schema_detail_never_returns_arbitrary_field(self):
        self.assertEqual(pipeline.safe_schema_failure("missing required field: title"),
                         ("card.title", "required"))
        self.assertEqual(pipeline.safe_schema_failure("unknown field: customer_secret"),
                         ("card", "schema_invalid"))

    def test_direct_host_create_checks_scope_and_receipt(self):
        identity = {"installation_id": "install-test", "session_id": "task-test"}
        expected = {"task_key": "script-approval", "interaction_revision": 2,
                    "component_type": "single_select", "answer_kind": "one_choice",
                    "required_option_ids": ["confirm", "revise"],
                    "exact_option_ids": ["confirm", "revise"]}
        card = {"title": "确认当前剧本？", "options": [
            {"id": "confirm", "text": "确认"}, {"id": "revise", "text": "修改"}]}
        card_id = "interaction-" + "a" * 32
        receipt = {"contract": "interaction.card.receipt/1", "action": "created",
                   "event_id": "create-test", "interaction_id": card_id,
                   "installation_id": "install-test", "conversation_id": "task-test",
                   "task_key": "script-approval", "interaction_revision": 2,
                   "version": 1, "status": "PENDING", "answer_sha256": None}
        result = {"interaction": {"interaction_id": card_id,
                 "binding": {"installation_id": "install-test", "conversation_id": "task-test",
                             "agent_task_id": "interaction-task-" + "b" * 32},
                 "task_key": "script-approval", "interaction_revision": 2,
                 "component_type": "single_select", "input_policy": "card_only",
                 "card": {**card, "supplement": {"enabled": True, "required": False,
                                                  "answer_mode": "note"}},
                 "status": "PENDING", "version": 1,
                 "transitions": [{"event_id": "create-test", "action": "create", "to_status": "PENDING"}]},
                 "receipt": receipt}
        draft = {"reply": "当前剧本待确认", "fallback_reply": "请确认当前剧本？",
                 "interaction": {"task_key": expected["task_key"],
                                 "component_type": expected["component_type"], "card": card}}
        host = FakeHost([{"text": json.dumps(draft, ensure_ascii=False)},
                         LIVE_CATALOG, result])

        async def record(category, attempt):
            self.fail(f"unexpected failure: {category}/{attempt}")

        created = asyncio.run(pipeline.create_card(host, [{"role": "user", "content": "确认"}],
                                                   {}, identity, expected, record))
        self.assertEqual(created, receipt)
        self.assertEqual([name for name, _ in host.calls], ["agent.execute",
                         "interaction.capabilities.list/1", "interaction.card.create/1"])
        self.assertEqual(host.calls[-1][1]["idempotency_key"],
                         pipeline.card_operation_key(identity, expected))
        self.assertEqual(host.calls[-1][1]["request"]["input_policy"], "card_only")
        self.assertTrue(host.calls[-1][1]["request"]["card"]["supplement"]["enabled"])
        self.assertFalse(host.calls[-1][1]["request"]["card"]["supplement"]["required"])
        self.assertEqual(host.calls[-1][1]["request"]["card"]["supplement"]["answer_mode"], "note")
        result["receipt"] = {**receipt, "event_id": "wrong-event"}
        bad_host = FakeHost([{"text": json.dumps(draft, ensure_ascii=False)},
                             LIVE_CATALOG, result])
        with self.assertRaises(pipeline.CardPipelineError) as caught:
            asyncio.run(pipeline.create_card(bad_host, [{"role": "user", "content": "确认"}],
                                             {}, identity, expected, record))
        self.assertEqual(caught.exception.category, "card_create_invalid")
        result["receipt"] = receipt
        result["interaction"]["card"]["supplement"]["answer_mode"] = "choice"
        mismatched_host = FakeHost([{"text": json.dumps(draft, ensure_ascii=False)},
                                    LIVE_CATALOG, result])
        with self.assertRaises(pipeline.CardPipelineError) as caught:
            asyncio.run(pipeline.create_card(mismatched_host,
                                             [{"role": "user", "content": "确认"}],
                                             {}, identity, expected, record))
        self.assertEqual(caught.exception.category, "card_create_invalid")

    def test_revision_card_allows_supplement_as_choice(self):
        identity = {"installation_id": "install-test", "session_id": "task-test"}
        expected = {"task_key": "script-revision-details", "interaction_revision": 2,
                    "component_type": "single_select", "answer_kind": "one_choice",
                    "required_option_ids": ["revise-1", "keep"]}
        card = {"title": "如何修改？", "options": [
            {"id": "revise-1", "text": "缩短剧情"}, {"id": "keep", "text": "保留当前稿"}]}
        card_id = "interaction-" + "a" * 32
        receipt = {"contract": "interaction.card.receipt/1", "action": "created",
                   "event_id": "create-test", "interaction_id": card_id,
                   "installation_id": "install-test", "conversation_id": "task-test",
                   "task_key": expected["task_key"], "interaction_revision": 2,
                   "version": 1, "status": "PENDING", "answer_sha256": None}
        result = {"interaction": {"interaction_id": card_id,
                  "binding": {"installation_id": "install-test", "conversation_id": "task-test",
                              "agent_task_id": "interaction-task-" + "b" * 32},
                  "task_key": expected["task_key"], "interaction_revision": 2,
                  "component_type": "single_select", "input_policy": "card_only",
                  "card": {**card, "supplement": {"enabled": True, "required": False,
                                                   "answer_mode": "choice"}},
                  "status": "PENDING", "version": 1,
                  "transitions": [{"event_id": "create-test", "action": "create",
                                   "to_status": "PENDING"}]},
                  "receipt": receipt}
        draft = {"reply": "当前稿待修改", "fallback_reply": "请提供一项修改意见。",
                 "interaction": {"task_key": expected["task_key"],
                                 "component_type": "single_select", "card": card}}
        host = FakeHost([{"text": json.dumps(draft, ensure_ascii=False)},
                         LIVE_CATALOG, result])

        async def record(category, attempt):
            self.fail(f"unexpected failure: {category}/{attempt}")

        self.assertEqual(asyncio.run(pipeline.create_card(
            host, [{"role": "user", "content": "修改"}], {}, identity, expected, record
        )), receipt)
        self.assertEqual(host.calls[-1][1]["request"]["card"]["supplement"]["answer_mode"],
                         "choice")

    def test_operation_key_is_stable_within_task_and_distinct_across_tasks(self):
        expected = {"task_key": "brief-service-type", "interaction_revision": 1}
        first = {"installation_id": "install-test", "session_id": "task-a"}
        second = {**first, "session_id": "task-b"}
        key = pipeline.card_operation_key(first, expected)
        self.assertEqual(key, pipeline.card_operation_key(first, dict(expected)))
        self.assertNotEqual(key, pipeline.card_operation_key(second, expected))
        self.assertNotEqual(key, pipeline.card_operation_key(
            first, {**expected, "interaction_revision": 2}))
        self.assertNotEqual(key, pipeline.card_operation_key(
            {**first, "installation_id": "other-install"}, expected))
        self.assertRegex(key, r"^card-[0-9a-f]{64}$")

    def test_invalid_live_schema_draft_never_creates_card(self):
        expected = {"task_key": "script-approval", "interaction_revision": 2,
                    "component_type": "single_select", "answer_kind": "one_choice",
                    "required_option_ids": ["confirm", "revise"]}
        invalid = {"reply": "当前剧本待确认", "fallback_reply": "请确认当前剧本？",
                   "interaction": {"task_key": "script-approval",
                                   "component_type": "single_select",
                                   "card": {"title": "缺少选项"}}}
        host = FakeHost([{"text": json.dumps(invalid)}, LIVE_CATALOG])
        failures = []

        async def record(category, attempt):
            failures.append((category, attempt))

        with self.assertRaises(pipeline.CardPipelineError) as caught:
            asyncio.run(pipeline.create_card(host, [{"role": "user", "content": "确认"}], {},
                                             {"installation_id": "i", "session_id": "s"},
                                             expected, record))
        self.assertEqual(failures, [("card_schema_invalid", 1)])
        self.assertEqual(caught.exception.fallback_text, "请确认当前剧本？")
        self.assertNotIn("interaction.card.create/1", [name for name, _ in host.calls])


if __name__ == "__main__":
    unittest.main()
