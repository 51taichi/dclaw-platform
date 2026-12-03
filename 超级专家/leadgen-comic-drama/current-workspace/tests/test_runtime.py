import asyncio
import hashlib
import importlib.util
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from jsonschema import Draft202012Validator
from unittest.mock import AsyncMock, patch

AGENT_EXECUTE_VALIDATOR = Draft202012Validator(json.loads(
    (Path(__file__).parent / "fixtures" / "agent-execute-v2-request.schema.json").read_text(
        encoding="utf-8"
    )
))


def stage_fixture(stage):
    return {"contract": "capability.stage.enter/1", "stage": stage, "guide": {
        "owner": "test-platform", "stage": stage,
        "instructions": "Use the current stage contract.",
        "host_apis": ["agent.execute"],
        "answer_kind_map": {
            "one_choice": ["single_select"],
            "many_choices": ["multi_select"],
            "open_text": ["question_form"],
            "local_file": ["file_selector"],
        } if stage == "interaction" else {},
    }}


class Request:
    invocation_id = "invocation-test"
    normalized_input = {"messages": [{"role": "user", "content": "hello"}]}
    installation_id = "installation-test"
    user_id = "user-test"
    session_id = "session-test"


def storyboard_fixture_result(payload, candidate):
    if payload.get("response_format") != "json_object":
        return None
    if not any(
        isinstance(item.get("content"), str)
        and ("内部 W06 规划步骤" in item["content"] or item["content"].startswith("仅生成本批："))
        for item in payload.get("messages", [])
    ):
        return None
    try:
        result = json.loads(candidate["text"])
    except (KeyError, TypeError, json.JSONDecodeError):
        return None
    if result.get("stage") != "storyboard" or not isinstance(result.get("shots"), dict):
        return None
    data = result["shots"]
    batch_message = next((item["content"] for item in payload["messages"]
                          if isinstance(item.get("content"), str) and item["content"].startswith("仅生成本批：")), None)
    if batch_message:
        expected = json.loads(batch_message.removeprefix("仅生成本批："))
        by_id = {shot["shot_id"]: shot for shot in data["shots"]}
        state_message = next((item["content"] for item in payload["messages"]
                              if isinstance(item.get("content"), str)
                              and item["content"].startswith("Current work state (trusted): ")), None)
        script_version = json.loads(state_message.removeprefix("Current work state (trusted): "))["current"]["script"]["version"]
        shots = []
        for row in expected:
            shot = dict(by_id[row["shot_id"]])
            shot["script_version"] = script_version
            shot["status"] = "candidate"
            shot["narrative_purpose"] = row["narrative_purpose"]
            shot["start_state"] = row.get("start_state", shot["visual"])
            shot["end_state"] = row.get("end_state", shot["action"])
            shots.append(shot)
        return {"text": json.dumps({"shots": shots}, ensure_ascii=False)}
    plan = {
        "reply": result["reply"],
        "characters": data["characters"], "scenes": data["scenes"], "props": data["props"],
        "shot_plan": [{
            **{key: shot[key] for key in ("shot_id", "scene_id", "duration_seconds")},
            "narrative_purpose": shot["visual"],
        } for shot in data["shots"]],
    }
    return {"text": json.dumps(plan, ensure_ascii=False)}


def intake_fixture_result(payload):
    messages = payload.get("messages", [])
    if not messages or not str(messages[0].get("content", "")).startswith("只判断新作品首次输入"):
        return None
    user_text = next((item["content"] for item in messages if item.get("role") == "user"), "")
    answer = ("你能做什么" in user_text or "流程是什么" in user_text) and not any(
        phrase in user_text for phrase in ("请写", "请做", "帮我写", "帮我做")
    )
    uncertain = "还没定" in user_text or "选具体服务类型" in user_text
    no_source = "还没有想法和文案" in user_text
    pending_without_content = ("客户此前选择提供素材" in messages[0]["content"]
                               and user_text in {"我有文案", "稍后发给你"})
    return {"text": json.dumps({
        "decision": "answer" if answer else "source_choice" if no_source or pending_without_content else
                    "service_choice" if uncertain else "draft",
        "evidence": ("你能做什么" if "你能做什么" in user_text else "流程是什么") if answer else
                    "还没有想法和文案" if no_source else
                    ("还没定" if "还没定" in user_text else "选具体服务类型") if uncertain else "",
    }, ensure_ascii=False)}


def card_candidate_fixture(payload):
    messages = payload.get("messages", [])
    current_message = next((item["content"] for item in messages
                            if isinstance(item.get("content"), str)
                            and item["content"].startswith("本轮只调用一次模型")), None)
    if current_message is not None:
        locked = json.loads(current_message.split("已确定业务要求：", 1)[1]
                            .split("。已核验状态摘要：", 1)[0])
        ids = (locked.get("exact_option_ids") or locked.get("allowed_option_ids")
               or locked.get("required_option_ids") or ["first", "second"])
        if len(ids) < 2:
            ids = ["revise-1", "revise-2", *ids]
        card = {"title": "请选择下一步", "options": [{"id": value, "text": value} for value in ids]}
        if locked["component_type"] == "file_selector":
            card = {"title": "选择本地图片", "selector": locked["selector"]}
        fixed = current_message.split("。固定业务选项与文案：", 1)
        if len(fixed) == 2:
            card = json.loads(fixed[1])
        return {"text": json.dumps({
            "reply": "当前选项已确定，等待客户选择。",
            "fallback_reply": "请选择下一步。",
            "interaction": {"task_key": locked["task_key"],
                            "component_type": locked["component_type"], "card": card},
        }, ensure_ascii=False)}
    return None


def catalog_fixture(component_type):
    if component_type == "file_selector":
        card = {"title": "选择本地图片", "selector": {"min_files": 1, "max_files": 1}}
        schema = {"type": "object", "required": ["title", "selector"],
                  "properties": {"title": {"type": "string", "minLength": 1},
                                 "selector": {"type": "object"}},
                  "additionalProperties": False}
    else:
        card = {"title": "请选择下一步", "options": [
            {"id": "first", "text": "第一项"}, {"id": "second", "text": "第二项"}]}
        schema = {"type": "object", "required": ["title", "options"],
                  "properties": {"title": {"type": "string", "minLength": 1},
                                 "options": {"type": "array", "minItems": 2,
                                             "items": {"type": "object", "required": ["id", "text"],
                                                       "properties": {"id": {"type": "string", "minLength": 1},
                                                                      "text": {"type": "string", "minLength": 1}},
                                                       "additionalProperties": False}}},
                  "additionalProperties": False}
    return {"catalog_version": "1", "components": [{
        "component_type": component_type, "contract_version": "1",
        "schema": schema, "create_example": {"request": {"card": card}},
    }]}


def create_fixture(request, receipt):
    return {"interaction": {
        "interaction_id": receipt["interaction_id"],
        "binding": {"installation_id": receipt["installation_id"],
                    "conversation_id": receipt["conversation_id"],
                    "agent_task_id": "interaction-task-" + "a" * 32},
        "task_key": request["task_key"], "interaction_revision": request["interaction_revision"],
        "component_type": request["component_type"], "input_policy": request["input_policy"],
        "card": request["card"], "status": "PENDING", "version": 1,
        "transitions": [{"event_id": receipt["event_id"], "action": "create", "to_status": "PENDING"}]},
        "receipt": {**receipt, "task_key": request["task_key"],
                    "interaction_revision": request["interaction_revision"], "answer_sha256": None}}


def content_model_calls(host):
    return [payload for name, payload in host.calls if name == "agent.execute"
            and card_candidate_fixture(payload) is None]


class Host:
    def __init__(self, model_result=None, failure_result=None):
        self.calls = []
        self.failure_result = failure_result or {"contract": "runtime.failure.read/1", "status": "no_record", "reason": "no_failure_in_retention_window"}
        self.model_result = model_result or {
            "text": json.dumps({"reply": "候选剧本已形成，待你确认。", "stage": "script", "status": "candidate"})
        }
        self.new_card_receipt = None
        self.new_card_type = None
        self.stage_calls = []

    async def call(self, name, payload):
        if name == "capability.stage.enter/1":
            self.stage_calls.append(payload["stage"])
            return stage_fixture(payload["stage"])
        if name == "agent.execute":
            AGENT_EXECUTE_VALIDATOR.validate(payload)
        self.calls.append((name, payload))
        if name == "session.context":
            return {"session_id": "session-test"}
        if name == "agent.execute":
            return (card_candidate_fixture(payload) or intake_fixture_result(payload)
                    or storyboard_fixture_result(payload, self.model_result)
                    or self.model_result)
        if name == "interaction.capabilities.list/1":
            return catalog_fixture(payload["component_types"][0])
        if name == "interaction.card.create/1":
            request = payload["request"]
            self.new_card_type = request["component_type"]
            digest = hashlib.sha256((request["task_key"] + str(request["interaction_revision"])).encode()).hexdigest()
            self.new_card_receipt = {
                "contract": "interaction.card.receipt/1", "action": "created",
                "event_id": "event-created-" + digest[:8], "interaction_id": "interaction-" + digest[:32],
                "installation_id": "installation-test", "conversation_id": "session-test",
                "task_key": request["task_key"], "interaction_revision": request["interaction_revision"],
                "version": 1, "status": "PENDING", "answer_sha256": None,
            }
            return create_fixture(request, self.new_card_receipt)
        if name == "interaction.card.read/1" and self.new_card_receipt is not None:
            return pending_card_fixture(self.new_card_receipt, self.new_card_type)
        if name == "runtime.failure.read/1":
            return self.failure_result
        return {"ok": True}


class SequenceHost(Host):
    def __init__(self, results):
        super().__init__(results[0])
        self.results = iter(results)
        self.last_result = results[-1]

    async def call(self, name, payload):
        if name == "agent.execute":
            self.calls.append((name, payload))
            card = card_candidate_fixture(payload)
            if card is not None:
                return card
            intake = intake_fixture_result(payload)
            if intake is not None:
                return intake
            if any(isinstance(item.get("content"), str) and item["content"].startswith("仅生成本批：")
                   for item in payload["messages"]):
                adapted = storyboard_fixture_result(payload, self.last_result)
                if adapted is not None:
                    return adapted
            self.last_result = next(self.results, self.last_result)
            return storyboard_fixture_result(payload, self.last_result) or self.last_result
        return await super().call(name, payload)


class CreatedCardHost(SequenceHost):
    def __init__(self, results, receipt, component_type="single_select"):
        super().__init__(results)
        self.receipt = receipt
        self.component_type = component_type
        self.context_reads = 0

    async def call(self, name, payload):
        if name == "interaction.capabilities.list/1":
            self.calls.append((name, payload))
            return catalog_fixture(payload["component_types"][0])
        if name == "interaction.card.create/1":
            self.calls.append((name, payload))
            request = payload["request"]
            receipt = self.receipt
            return {"interaction": {
                "interaction_id": receipt["interaction_id"],
                "binding": {"installation_id": receipt["installation_id"],
                            "conversation_id": receipt["conversation_id"],
                            "agent_task_id": "interaction-task-" + "a" * 32},
                "task_key": request["task_key"],
                "interaction_revision": request["interaction_revision"],
                "component_type": request["component_type"],
                "input_policy": request["input_policy"], "card": request["card"],
                "status": "PENDING", "version": 1,
                "transitions": [{"event_id": receipt["event_id"], "action": "create",
                                 "to_status": "PENDING"}]},
                "receipt": receipt}
        if name == "session.context":
            self.calls.append((name, payload))
            self.context_reads += 1
            return {"session_id": "session-test", "interaction_receipts": (
                [self.receipt] if self.context_reads > 1 else []
            )}
        if name == "interaction.card.read/1":
            self.calls.append((name, payload))
            return pending_card_fixture(self.receipt, self.component_type)
        return await super().call(name, payload)


class AutoChoiceHost(CreatedCardHost):
    def __init__(self, model_result, created_receipt):
        super().__init__([model_result], created_receipt)
        self.created_receipt = created_receipt
        self.context_reads = 0

    async def call(self, name, payload):
        if name == "interaction.card.create/1":
            original = self.receipt
            self.receipt = self.created_receipt
            try:
                return await CreatedCardHost.call(self, name, payload)
            finally:
                self.receipt = original
        if name == "session.context":
            self.calls.append((name, payload))
            self.context_reads += 1
            return {"session_id": "session-test", "interaction_receipts": (
                [self.created_receipt] if self.context_reads > 1 else []
            )}
        if name == "interaction.card.read/1":
            self.calls.append((name, payload))
            return pending_card_fixture(self.created_receipt, "single_select")
        return await super().call(name, payload)


class AutoChoiceAfterGeneralHost(AutoChoiceHost):
    async def call(self, name, payload):
        if name == "session.context":
            self.calls.append((name, payload))
            self.context_reads += 1
            return {"session_id": "session-test", "interaction_receipts": (
                [self.created_receipt] if self.context_reads > 2 else []
            )}
        return await super().call(name, payload)


class SubmittedCardHost(CreatedCardHost):
    def __init__(self, results, receipt, read_result=None, read_error=False):
        super().__init__(results, receipt)
        self.receipt = receipt
        self.read_result = read_result or {"contract": "interaction.card.read/1", "result": "not_found"}
        self.read_error = read_error
        self.new_card_receipt = None

    async def call(self, name, payload):
        if name == "session.context":
            self.calls.append((name, payload))
            return {"session_id": "session-test", "interaction_receipts": [self.receipt]}
        if name == "interaction.card.read/1":
            self.calls.append((name, payload))
            if self.read_error:
                raise OSError("test read failure")
            if self.new_card_receipt is not None and payload["interaction_id"] == self.new_card_receipt["interaction_id"]:
                return pending_card_fixture(self.new_card_receipt, "single_select")
            return self.read_result
        if name == "interaction.card.create/1":
            request = payload["request"]
            self.new_card_receipt = {
                "contract": "interaction.card.receipt/1", "action": "created",
                "event_id": "event-new-card", "interaction_id": "interaction-" + "e" * 32,
                "installation_id": "installation-test", "conversation_id": "session-test",
                "task_key": request["task_key"],
                "interaction_revision": request["interaction_revision"],
                "version": 1, "status": "PENDING", "answer_sha256": None,
            }
            original = self.receipt
            self.receipt = self.new_card_receipt
            try:
                return await super().call(name, payload)
            finally:
                self.receipt = original
        return await super().call(name, payload)


class SubmittedThenCreatedHost(SubmittedCardHost):
    def __init__(self, results, receipt, read_result, created_receipt, created_type="single_select"):
        super().__init__(results, receipt, read_result)
        self.created_receipt = created_receipt
        self.created_type = created_type
        self.context_reads = 0

    async def call(self, name, payload):
        if name == "interaction.card.create/1":
            original = self.receipt
            self.receipt = self.created_receipt
            try:
                return await CreatedCardHost.call(self, name, payload)
            finally:
                self.receipt = original
        if name == "session.context":
            self.calls.append((name, payload))
            self.context_reads += 1
            receipts = [self.receipt]
            if self.context_reads > 1:
                receipts.append(self.created_receipt)
            return {"session_id": "session-test", "interaction_receipts": receipts}
        if name == "interaction.card.read/1" and payload["interaction_id"] == self.created_receipt["interaction_id"]:
            self.calls.append((name, payload))
            return pending_card_fixture(self.created_receipt, self.created_type)
        return await super().call(name, payload)


def pending_card_fixture(receipt, component_type):
    return {
        "contract": "interaction.card.read/1", "result": "found",
        "interaction_id": receipt["interaction_id"], "task_key": receipt["task_key"],
        "interaction_revision": receipt["interaction_revision"],
        "component_type": component_type, "status": "PENDING",
        "version": receipt["version"], "answer": None, "submission_receipt": None,
    }


def submitted_card_fixture(request, *, card_id="interaction-" + "a" * 32,
                           task_key="script-approval", revision=1,
                           option_id="confirm", option_text="确认当前版", supplement=None):
    answer = {
        "interaction_id": card_id, "component_type": "single_select",
        "selected": [{"id": option_id, "text": option_text}], "supplement": supplement,
        "submitted_at": "2026-11-07T00:01:00Z", "schema_version": 1,
    }
    encoded = json.dumps(answer, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    receipt = {
        "contract": "interaction.card.receipt/1", "action": "submitted",
        "event_id": "event-current", "interaction_id": card_id,
        "installation_id": request.installation_id,
        "conversation_id": request.session_id, "task_key": task_key,
        "interaction_revision": revision, "version": 2, "status": "SUBMITTED",
        "answer_sha256": hashlib.sha256(encoded).hexdigest(),
        "occurred_at": "2026-11-07T00:01:00Z",
    }
    read = {
        "contract": "interaction.card.read/1", "result": "found",
        "interaction_id": card_id, "task_key": task_key,
        "interaction_revision": revision, "component_type": "single_select",
        "status": "SUBMITTED", "version": 2,
        "answer": answer, "submission_receipt": receipt.copy(),
    }
    return receipt, read


def submitted_file_card_fixture(request, *, mime_type="image/png"):
    card_id = "interaction-" + "f" * 32
    answer = {
        "interaction_id": card_id, "component_type": "file_selector",
        "files": [{
            "local_file_ref": "lfr_" + "x" * 32,
            "display_name": "generated-kitchen.png", "mime_type": mime_type,
            "size_bytes": 1024, "device_id": "device-test", "last_modified_ms": 1,
        }],
        "submitted_at": "2026-11-08T00:01:00Z", "schema_version": 1,
    }
    encoded = json.dumps(answer, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    receipt = {
        "contract": "interaction.card.receipt/1", "action": "submitted",
        "event_id": "event-file", "interaction_id": card_id,
        "installation_id": request.installation_id,
        "conversation_id": request.session_id, "task_key": "local-image-compose",
        "interaction_revision": 1, "version": 2, "status": "SUBMITTED",
        "answer_sha256": hashlib.sha256(encoded).hexdigest(),
        "occurred_at": "2026-11-08T00:01:00Z",
    }
    read = {
        "contract": "interaction.card.read/1", "result": "found",
        "interaction_id": card_id, "task_key": "local-image-compose",
        "interaction_revision": 1, "component_type": "file_selector",
        "status": "SUBMITTED", "version": 2,
        "answer": answer, "submission_receipt": receipt.copy(),
    }
    return receipt, read


class RuntimeTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path(__file__).parent)
        self.addCleanup(self.temp.cleanup)
        self.request = Request()
        self.request.state_root = Path(self.temp.name) / "state"
        self.request.transaction_root = Path(self.temp.name) / "transaction"
        self.request.state_root.mkdir()
        self.request.transaction_root.mkdir()
        path = Path(__file__).parents[1] / "agent" / "runtime.py"
        spec = importlib.util.spec_from_file_location("agent_runtime", path)
        self.module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.module)

    def test_reference_video_confirms_assets_then_uses_source_storyboard(self):
        shots = [{
            "shot_id": f"SHOT-{index:02d}", "start_seconds": index - 1,
            "duration_seconds": 1, "scene_id": "SCENE-S1",
            "characters": ["CHAR-A"], "props": ["PROP-01"],
            "narrative_purpose": "推进原片动作", "visual": "人物在门前移动",
            "action": "人物在门前移动", "framing_and_camera": "固定镜头",
            "dialogue": [], "sound": "原声待核", "generation_brief": "人物在门前移动",
            "negative_constraints": "不加新角色",
        } for index in (1, 2)]
        source = {
            "format": "dclaw.reference-video.v1",
            "source": {"video_sha256_reported": "a" * 64,
                       "duration_seconds": 2, "shot_count": 2},
            "assets": {
                "characters": {"CHAR-A": {"name": "女主", "look": "黑发", "role": "主角"}},
                "scenes": {"SCENE-S1": {"where": "门前", "when": "夜", "look": "雨夜"}},
                "props": {"PROP-01": {"name": "行李箱", "note": "红色"}},
                "style": "竖屏写实",
            },
            "storyboard": {"characters": {"CHAR-A": "女主，黑发"},
                           "scenes": {"SCENE-S1": "雨夜门前"},
                           "props": {"PROP-01": "红色行李箱"},
                           "format": {"planned_duration_seconds": 2}, "shots": shots},
        }
        self.request.normalized_input = {"messages": [{"role": "user", "content":
            "DCLAW_REFERENCE_VIDEO_V1\nBEGIN_REFERENCE_JSON\n"
            + json.dumps(source, ensure_ascii=False)
            + "\nEND_REFERENCE_JSON"}]}
        identity = {"installation_id": self.request.installation_id,
                    "user_id": self.request.user_id,
                    "session_id": self.request.session_id}
        opening = self.module._workflow_module().new_state(identity)
        opening["pending_cards"]["interaction"] = {
            "interaction_id": "interaction-" + "b" * 32,
            "interaction_revision": 1, "task_key": "brief-start-source",
        }
        self.module._state_location(self.request.state_root, identity).write_text(
            json.dumps(opening, ensure_ascii=False), encoding="utf-8",
        )
        first = Host()
        asyncio.run(self.module.create_runtime().handle(self.request, first))
        self.assertFalse(content_model_calls(first))
        staged_file = next(self.request.transaction_root.glob("work-*.json"))
        staged = json.loads(staged_file.read_text(encoding="utf-8"))
        self.assertEqual(len(staged["revisions"]["design"]), 1)
        self.assertFalse(staged["revisions"]["script"])
        self.assertFalse(staged["revisions"]["storyboard"])
        self.assertEqual(staged["pending_cards"]["interaction"]["task_key"],
                         "reference-assets-approval")
        self.assertIn(opening["pending_cards"]["interaction"]["interaction_id"],
                      staged["processed_interactions"])
        shutil.copyfile(staged_file, self.module._state_location(
            self.request.state_root, identity))
        staged_file.unlink()

        card_id = staged["pending_cards"]["interaction"]["interaction_id"]
        receipt, read = submitted_card_fixture(
            self.request, card_id=card_id, task_key="reference-assets-approval",
            option_id="hold", option_text="暂时保留，稍后核对",
        )
        self.request.normalized_input = {"messages": [{"role": "user", "content": "暂时保留"}]}
        second = SubmittedCardHost([{"text": "card created"}], receipt, read)
        asyncio.run(self.module.create_runtime().handle(self.request, second))
        self.assertFalse(content_model_calls(second))
        held_file = next(self.request.transaction_root.glob("work-*.json"))
        held = json.loads(held_file.read_text(encoding="utf-8"))
        self.assertFalse(held["revisions"]["storyboard"])
        shutil.copyfile(held_file, self.module._state_location(self.request.state_root, identity))
        held_file.unlink()

        self.request.normalized_input = {"messages": [{"role": "user", "content": "继续核对资产"}]}
        resumed_host = Host()
        asyncio.run(self.module.create_runtime().handle(self.request, resumed_host))
        resumed_file = next(self.request.transaction_root.glob("work-*.json"))
        resumed = json.loads(resumed_file.read_text(encoding="utf-8"))
        self.assertEqual(resumed["reference_source"]["card_revision"], 2)
        self.assertFalse(resumed["revisions"]["script"])
        shutil.copyfile(resumed_file, self.module._state_location(self.request.state_root, identity))
        resumed_file.unlink()

        card_id = resumed["pending_cards"]["interaction"]["interaction_id"]
        receipt, read = submitted_card_fixture(
            self.request, card_id=card_id, task_key="reference-assets-approval",
            revision=2, option_id="confirm", option_text="确认这些资产，进入来源分镜",
        )
        receipt["event_id"] = "event-current-2"
        read["submission_receipt"]["event_id"] = "event-current-2"
        self.request.normalized_input = {"messages": [{"role": "user", "content": "确认资产"}]}
        confirmed_host = SubmittedCardHost([{"text": "card created"}], receipt, read)
        asyncio.run(self.module.create_runtime().handle(self.request, confirmed_host))
        self.assertFalse(content_model_calls(confirmed_host))
        self.assertNotIn("agent.intake.route", [payload.get("event") for name, payload in confirmed_host.calls
                                                 if name == "runtime.trace"])
        self.assertNotIn("aigc.task.create", [name for name, _ in confirmed_host.calls])
        files = list(self.request.transaction_root.glob("work-*.json"))
        self.assertTrue(files, [(name, payload.get("error_code") or payload.get("event"))
                                for name, payload in confirmed_host.calls])
        final = json.loads(files[0].read_text(encoding="utf-8"))
        self.assertEqual([shot["shot_id"] for shot in final["revisions"]["storyboard"][0]["shots"]["shots"]],
                         ["SHOT-01", "SHOT-02"])
        self.assertEqual(final["confirmed"]["design"], "v1")

        shutil.copyfile(files[0], self.module._state_location(self.request.state_root, identity))
        files[0].unlink()
        storyboard_card_id = final["pending_cards"]["storyboard"]["interaction_id"]
        receipt, read = submitted_card_fixture(
            self.request, card_id=storyboard_card_id, task_key="storyboard-approval",
            option_id="confirm_continue", option_text="确认并准备完整制作工作流",
        )
        receipt["event_id"] = "event-storyboard-current"
        read["submission_receipt"]["event_id"] = "event-storyboard-current"
        created = {"event": {
            "event_type": "aigc.task.created", "material_task_id": "material-reference-test",
            "canvas_id": "canvas-reference-test", "installation_id": identity["installation_id"],
            "conversation_id": identity["session_id"], "content_revision": 1,
        }, "task": {"binding": {
            "material_task_id": "material-reference-test", "canvas_id": "canvas-reference-test",
            "installation_id": identity["installation_id"],
            "conversation_id": identity["session_id"],
        }}}

        class ReferenceAigcHost(SubmittedCardHost):
            async def call(self, name, payload):
                if name == "aigc.task.snapshot/1":
                    self.calls.append((name, payload))
                    return {"contract": "aigc.task.snapshot/1", "status": "found",
                            "material_task_id": "material-reference-test",
                            "workflow_id": "workflow-reference-test",
                            "canvas_id": "canvas-reference-test", "task_status": "PENDING",
                            "task_version": 1, "submitted_asset_id": None,
                            "node_jobs": [], "generation_assets": []}
                return await super().call(name, payload)

        self.request.normalized_input = {"messages": [{"role": "user", "content": "确认分镜并制作"}]}
        aigc_host = ReferenceAigcHost([{"text": json.dumps(created)}], receipt, read)
        asyncio.run(self.module.create_runtime().handle(self.request, aigc_host))
        staged_paths = list(self.request.transaction_root.glob("work-*.json"))
        self.assertTrue(staged_paths, [(name, payload.get("error_code") or payload.get("event"))
                                       for name, payload in aigc_host.calls])
        staged = json.loads(staged_paths[0].read_text(encoding="utf-8"))
        self.assertFalse(staged["revisions"]["script"])
        self.assertEqual(staged["confirmed"]["storyboard"], "v1")
        self.assertEqual(staged["aigc_workflow"]["material_task_id"], "material-reference-test")
        create_call = next(payload for name, payload in aigc_host.calls if name == "agent.execute")
        self.assertIn('["SHOT-01", "SHOT-02"]', create_call["instruction"])
        self.assertEqual([name for name, _ in aigc_host.calls].count("aigc.task.snapshot/1"), 1)

    def test_state_continuity_declaration_matches_existing_state(self):
        contract = json.loads((Path(__file__).parents[1] / "agent" / "state-contract.json").read_text(encoding="utf-8"))
        self.assertEqual(contract["contract"], "workspace.state.continuity/1")
        self.assertEqual(contract["format_id"], "leadgen_comic_drama.workflow.v1")
        self.assertEqual(contract["schema_version"], 1)
        identity = {"installation_id": self.request.installation_id,
                    "user_id": self.request.user_id, "session_id": self.request.session_id}
        filename = self.module._state_location(self.request.state_root, identity).name
        digest = filename.removeprefix("work-").removesuffix(".json")
        self.assertEqual(contract["filename_template"].replace("{identity_sha256_24}", digest), filename)
        workflow = self.module._workflow_module()
        source, _ = workflow.propose(workflow.new_state(identity), "story", "历史故事候选")
        restored = json.loads(json.dumps(source, ensure_ascii=False))
        restored["identity"]["installation_id"] = "new-installation-test"
        workflow.check_state(restored, {**identity, "installation_id": "new-installation-test"})
        self.assertEqual(restored["revisions"], source["revisions"])

    def test_model_cannot_supply_customer_correlation_id(self):
        with self.assertRaises(self.module.CandidateError):
            self.module._customer_reply({
                "reply": "分镜失败。\n关联 ID：made-up-id",
                "stage": "script", "status": "blocked",
            }, None)

    def _seed_local_image_card(self):
        identity = {"installation_id": self.request.installation_id,
                    "user_id": self.request.user_id, "session_id": self.request.session_id}
        state = self.module._workflow_module().new_state(identity)
        state["pending_cards"]["local_media"] = {
            "interaction_id": "interaction-" + "f" * 32,
            "interaction_revision": 1, "task_key": "local-image-compose",
        }
        source = self.module._state_location(self.request.state_root, identity)
        source.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        return source

    def test_image_to_video_creates_one_file_selector(self):
        self.request.normalized_input = {"messages": [
            {"role": "user", "content": "把这张本地图片做成四秒无声测试片段"}
        ]}
        receipt = {
            "contract": "interaction.card.receipt/1", "action": "created",
            "event_id": "event-file-created", "interaction_id": "interaction-" + "f" * 32,
            "installation_id": self.request.installation_id,
            "conversation_id": self.request.session_id, "task_key": "local-image-compose",
            "interaction_revision": 1, "version": 1, "status": "PENDING",
        }
        host = CreatedCardHost([{"text": "card created"}], receipt, "file_selector")
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertEqual([name for name, _ in host.calls].count("agent.execute"), 1)
        call = next(payload for name, payload in host.calls if name == "interaction.card.create/1")
        self.assertEqual(call["request"]["component_type"], "file_selector")
        self.assertEqual(call["request"]["card"]["selector"], self.module.LOCAL_IMAGE_SELECTOR)
        staged = json.loads(next(self.request.transaction_root.glob("work-*.json")).read_text(encoding="utf-8"))
        self.assertEqual(staged["pending_cards"]["local_media"]["interaction_id"], receipt["interaction_id"])

    def test_trusted_image_selection_waits_for_verifiable_task_receipt(self):
        source = self._seed_local_image_card()
        before = source.read_bytes()
        receipt, read = submitted_file_card_fixture(self.request)
        host = SubmittedCardHost([{"text": "local_task_start succeeded"}], receipt, read)
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertEqual([name for name, _ in host.calls].count("agent.execute"), 0)
        self.assertEqual(source.read_bytes(), before)
        self.assertFalse(list(self.request.transaction_root.glob("work-*.json")))
        reply = next(payload["message"]["content"] for name, payload in host.calls
                     if name == "runtime.complete")
        self.assertNotIn(read["answer"]["files"][0]["local_file_ref"], reply)
        self.assertIn("无法安全启动", reply)

    def test_untrusted_file_type_does_not_start_local_task(self):
        source = self._seed_local_image_card()
        before = source.read_bytes()
        receipt, read = submitted_file_card_fixture(self.request, mime_type="application/pdf")
        host = SubmittedCardHost([{"text": "must not run"}], receipt, read)
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertEqual([name for name, _ in host.calls].count("agent.execute"), 0)
        self.assertEqual(source.read_bytes(), before)

    def test_empty_model_candidate_keeps_image_selection(self):
        self._seed_local_image_card()
        receipt, read = submitted_file_card_fixture(self.request)
        host = SubmittedCardHost([{"text": ""}], receipt, read)
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertFalse(list(self.request.transaction_root.glob("work-*.json")))
        reply = next(payload["message"]["content"] for name, payload in host.calls
                     if name == "runtime.complete")
        self.assertIn("无法安全启动", reply)

    def test_upstream_revision_keeps_history_but_invalidates_downstream(self):
        workflow = self.module._workflow_module()
        identity = {"installation_id": self.request.installation_id,
                    "user_id": self.request.user_id, "session_id": self.request.session_id}
        state, _ = workflow.propose(workflow.new_state(identity), "script", "旧剧本")
        state, _ = workflow.propose(state, "design", "旧设定")
        state, _ = workflow.propose(state, "storyboard", "旧分镜", {"shots": []})
        state, _ = workflow.propose(state, "script", "新版剧本")
        self.assertEqual([item["version"] for item in state["revisions"]["script"]], ["v1", "v2"])
        self.assertEqual([item["version"] for item in state["revisions"]["storyboard"]], ["v1"])
        self.assertIsNone(workflow.latest(state, "design"))
        self.assertIsNone(workflow.latest(state, "storyboard"))
        with self.assertRaises(workflow.WorkflowError):
            workflow.register_pending_card(state, "storyboard", "v1", {
                "state": "PENDING", "interaction_id": "old-card", "interaction_revision": 1,
            })
        state, version = workflow.propose(state, "storyboard", "新版分镜", {"shots": []})
        self.assertEqual(version, "v2")
        self.assertEqual(workflow.latest(state, "storyboard")["based_on"], {"script": "v2"})

    def test_interaction_policy_is_packaged_as_agent_skill(self):
        root = Path(__file__).parents[1]
        skill = root / "agent" / "skills" / "leadgen-short-video" / "SKILL.md"
        rules = skill.parent / "references" / "interaction-cards.md"
        policy = (root / "agent" / "business_policy.md").read_text(encoding="utf-8")
        manifest = json.loads((root / "manifest.template.json").read_text(encoding="utf-8"))
        capabilities = {item["capability_id"] for item in manifest["capabilities"]}
        self.assertTrue(skill.is_file())
        self.assertTrue(rules.is_file())
        self.assertIn("read_agent_skill", policy)
        rule_text = rules.read_text(encoding="utf-8")
        self.assertIn("interaction.capabilities.list/1", rule_text)
        self.assertIn("interaction.card.create/1", rule_text)
        self.assertIn("才创建服务类型卡", rule_text)
        self.assertIn("创作起点 `single_select`", rule_text)
        self.assertIn("创作起点 `single_select`", policy)
        self.assertNotIn("创作起点 `multi_select`", rule_text + policy)
        self.assertIn("可信提交后立即生成剧本候选", policy)
        self.assertIn("interaction.capabilities.list/1", capabilities)
        self.assertIn("interaction.card.create/1", capabilities)

    def test_self_check_reads_saved_versions_without_model_or_state_change(self):
        source, before = self._seed_w06_state()
        self.request.normalized_input = {"messages": [
            {"role": "user", "content": "为什么不能发，你先自查上一次失败。"}
        ]}
        host = Host()
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertEqual([name for name, _ in host.calls].count("agent.execute"), 0)
        self.assertEqual([name for name, _ in host.calls].count("runtime.complete"), 1)
        self.assertEqual([name for name, _ in host.calls].count("runtime.fail"), 0)
        reply = next(payload for name, payload in host.calls
                     if name == "runtime.complete")["message"]["content"]
        self.assertIn("script v3", reply)
        self.assertIn("design v3", reply)
        self.assertIn("storyboard 尚无版本", reply)
        self.assertIn("没有可读取的本任务失败记录", reply)
        self.assertEqual([name for name, _ in host.calls].count("runtime.failure.read/1"), 1)
        self.assertNotIn("JSON 外", reply)
        self.assertEqual(source.read_bytes(), before)
        self.assertFalse(list(self.request.transaction_root.iterdir()))

    def test_self_check_with_no_saved_work_reports_only_known_state(self):
        self.request.normalized_input = {"messages": [
            {"role": "user", "content": "报错了，请排查为什么失败。"}
        ]}
        host = Host()
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        reply = next(payload for name, payload in host.calls
                     if name == "runtime.complete")["message"]["content"]
        self.assertIn("script 尚无版本", reply)
        self.assertIn("没有可读取的本任务失败记录", reply)
        self.assertEqual([name for name, _ in host.calls].count("agent.execute"), 0)
        self.assertFalse(list(self.request.transaction_root.iterdir()))

    def test_failure_followup_without_self_check_keyword_is_not_model_guessed(self):
        self.request.normalized_input = {"messages": [
            {"role": "user", "content": "为什么处理未能安全完成啊"}
        ]}
        host = Host()
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        reply = next(payload for name, payload in host.calls
                     if name == "runtime.complete")["message"]["content"]
        self.assertIn("没有可读取的本任务失败记录", reply)
        self.assertEqual([name for name, _ in host.calls].count("agent.execute"), 0)

    def test_self_check_reads_sanitized_failure_without_state_change(self):
        source, before = self._seed_w06_state()
        self.request.normalized_input = {"messages": [{"role": "user", "content": "为什么不能发，你先自查"}]}
        failure = {
            "contract": "runtime.failure.read/1", "status": "found",
            "invocation_id": "redacted-test", "installation_id": "old-installation",
            "release_id": "old-release", "started_at": None,
            "failed_at": "2026-11-05T15:39:00+08:00",
            "first_failure": {"phase": "model_validation", "category": "model_response_shape", "attempt": 1},
            "first_failure_source": "agent_trace", "error_code": "INVALID_TURN_RESULT",
            "transaction_status": "discarded",
        }
        host = Host(failure_result=failure)
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        reply = next(payload for name, payload in host.calls if name == "runtime.complete")["message"]["content"]
        self.assertIn("模型没有返回可用的可见正文", reply)
        self.assertIn("专家记录的首错分类", reply)
        self.assertNotIn("redacted-test", reply)
        self.assertEqual(source.read_bytes(), before)
        self.assertFalse(list(self.request.transaction_root.iterdir()))

    def test_self_check_not_recorded_does_not_guess_cause(self):
        self.request.normalized_input = {"messages": [{"role": "user", "content": "为什么报错，请自查"}]}
        failure = {
            "contract": "runtime.failure.read/1", "status": "found",
            "first_failure": {"phase": None, "category": None, "attempt": None},
            "first_failure_source": "not_recorded", "transaction_status": "discarded",
        }
        host = Host(failure_result=failure)
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        reply = next(payload for name, payload in host.calls if name == "runtime.complete")["message"]["content"]
        self.assertIn("没有首错阶段与类别", reply)
        self.assertNotIn("模型没有返回", reply)

    def test_story_question_about_failure_is_not_system_self_check(self):
        self.request.normalized_input = {"messages": [
            {"role": "user", "content": "为什么林岚早上找衣服失败？请修改剧情。"}
        ]}
        host = Host()
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertEqual(len(content_model_calls(host)), 2)

    def test_runtime_completes_once_with_business_policy(self):
        host = Host()
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertEqual([name for name, _ in host.calls].count("runtime.complete"), 1)
        self.assertEqual([name for name, _ in host.calls].count("runtime.fail"), 0)
        execute = next(payload for name, payload in host.calls if name == "agent.execute")
        self.assertEqual(execute["response_format"], "json_object")
        creative = content_model_calls(host)[-1]
        self.assertEqual(creative["execution_mode"], "candidate")
        self.assertIn("创作先产出候选稿", creative["messages"][0]["content"])
        complete = next(payload for name, payload in host.calls if name == "runtime.complete")
        self.assertIn("剧本 v1 · 候选", complete["message"]["content"])
        self.assertTrue(list(self.request.transaction_root.glob("work-*.json")))

    def test_explicit_service_drafts_without_service_card(self):
        self.request.normalized_input = {"messages": [{"role": "user", "content":
            "服务事实只有可预约上门整理衣柜。请直接做候选分镜指令词。"}]}
        host = Host({"text": json.dumps({"reply": "衣柜整理剧本候选", "stage": "script",
                                         "status": "candidate"}, ensure_ascii=False)})
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        calls = content_model_calls(host)
        self.assertEqual(len(calls), 2)
        self.assertTrue(all(call.get("response_format") == "json_object" for call in calls))
        self.assertTrue(all(call.get("execution_mode") == "candidate" for call in calls))
        self.assertEqual([name for name, _ in host.calls].count("interaction.card.read/1"), 1)
        self.assertIn({"event": "agent.intake.route", "route": "draft"},
                      [payload for name, payload in host.calls if name == "runtime.trace"])
        staged = json.loads(next(self.request.transaction_root.glob("work-*.json")).read_text(encoding="utf-8"))
        self.assertEqual(staged["revisions"]["script"][-1]["content"], "衣柜整理剧本候选")

    def test_natural_first_message_produces_script_and_choice_card(self):
        self.request.normalized_input = {"messages": [{"role": "user", "content":
            "我是做旧房翻新的，想发一条有故事的短视频，让附近有装修需求的人愿意看完。你帮我想一个怎么拍的内容。"}]}
        receipt = {
            "contract": "interaction.card.receipt/1", "action": "created",
            "event_id": "event-script-choice", "interaction_id": "interaction-" + "d" * 32,
            "installation_id": self.request.installation_id,
            "conversation_id": self.request.session_id,
            "task_key": "script-approval", "interaction_revision": 1,
            "version": 1, "status": "PENDING", "answer_sha256": None,
            "occurred_at": "2026-11-08T00:00:00Z",
        }
        candidate = {"text": json.dumps({
            "reply": "场一：业主发现旧房问题。场二：师傅检查并解释。",
            "stage": "script", "status": "candidate",
        }, ensure_ascii=False)}
        host = AutoChoiceHost(candidate, receipt)
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        staged = json.loads(next(self.request.transaction_root.glob("work-*.json")).read_text(encoding="utf-8"))
        self.assertEqual(staged["revisions"]["brief"], [])
        self.assertEqual(staged["revisions"]["script"][-1]["content"],
                         "场一：业主发现旧房问题。场二：师傅检查并解释。")
        self.assertEqual(staged["pending_cards"]["script"]["interaction_id"],
                         receipt["interaction_id"])
        self.assertEqual([name for name, _ in host.calls].count("runtime.fail"), 0)
        self.assertEqual([name for name, _ in host.calls].count("runtime.complete"), 1)
        self.assertIn("script-approval", [payload for name, payload in host.calls
                                          if name == "agent.execute"][-1]["messages"][-1]["content"])

    def test_first_turn_capability_question_answers_and_offers_start_card(self):
        self.request.normalized_input = {"messages": [{"role": "user", "content": "你能做什么？"}]}
        host = Host({"text": json.dumps({"reply": "我可以从想法写到候选分镜和逐镜生成要求。",
                                         "stage": "brief", "status": "awaiting_user"}, ensure_ascii=False)})
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        calls = [payload for name, payload in host.calls if name == "agent.execute"]
        self.assertEqual(len(calls), 3)
        self.assertEqual(sum(call.get("response_format") == "json_object" for call in calls), 3)
        self.assertTrue(all(call.get("execution_mode") == "candidate" for call in calls))
        self.assertEqual([name for name, _ in host.calls].count("interaction.card.create/1"), 1)
        self.assertEqual([name for name, _ in host.calls].count("interaction.card.read/1"), 1)
        staged = json.loads(next(self.request.transaction_root.glob("work-*.json")).read_text(encoding="utf-8"))
        self.assertEqual(staged["pending_cards"]["interaction"]["task_key"], "brief-start-source")
        self.assertTrue(all(not revisions for revisions in staged["revisions"].values()))
        self.assertIn({"event": "agent.intake.route", "route": "answer"},
                      [payload for name, payload in host.calls if name == "runtime.trace"])
        complete = next(payload for name, payload in host.calls if name == "runtime.complete")
        self.assertEqual(complete["message"]["content"], "我可以从想法写到候选分镜和逐镜生成要求。")

    def test_natural_video_request_starts_script_and_card(self):
        self.request.normalized_input = {"messages": [{"role": "user", "content":
            "我开一家咖啡店，想拍一条有情节的短视频，你帮我先做出来。"}]}
        host = Host({"text": json.dumps({"reply": "咖啡店的完整候选剧本。",
                                         "stage": "script", "status": "candidate"}, ensure_ascii=False)})
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertIn({"event": "agent.intake.route", "route": "draft"},
                      [payload for name, payload in host.calls if name == "runtime.trace"])
        self.assertEqual([name for name, _ in host.calls].count("interaction.card.create/1"), 1)
        card_business_prompt = next(
            item["content"] for name, payload in host.calls if name == "agent.execute"
            for item in payload.get("messages", [])
            if isinstance(item.get("content"), str)
            and "task_key=script-approval" in item["content"]
        )
        self.assertIn("continue（仅制作分镜候选，当前稿仍为候选）", card_business_prompt)
        staged = json.loads(next(self.request.transaction_root.glob("work-*.json")).read_text(encoding="utf-8"))
        self.assertEqual(staged["revisions"]["script"][-1]["status"], "candidate")
        self.assertTrue(staged["pending_cards"]["script"]["interaction_id"].startswith("interaction-"))

    def test_first_turn_question_with_creation_request_drafts_work(self):
        self.request.normalized_input = {"messages": [{"role": "user", "content":
            "你能做什么？请写一条虚构的上门衣柜整理短剧情。"}]}
        host = Host({"text": json.dumps({"reply": "候选剧本", "stage": "script",
                                         "status": "candidate"}, ensure_ascii=False)})
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertIn({"event": "agent.intake.route", "route": "draft"},
                      [payload for name, payload in host.calls if name == "runtime.trace"])
        staged = json.loads(next(self.request.transaction_root.glob("work-*.json")).read_text(encoding="utf-8"))
        self.assertEqual(staged["revisions"]["script"][-1]["content"], "候选剧本")

    def test_undecided_service_still_uses_one_service_card(self):
        self.request.normalized_input = {"messages": [{"role": "user", "content":
            "想做装修获客短剧，具体提供哪种装修服务还没定，请让我选。"}]}
        receipt = {
            "contract": "interaction.card.receipt/1", "action": "created",
            "event_id": "event-service", "interaction_id": "interaction-" + "e" * 32,
            "installation_id": self.request.installation_id,
            "conversation_id": self.request.session_id, "task_key": "brief-service-type",
            "interaction_revision": 1, "version": 1, "status": "PENDING",
            "answer_sha256": None, "occurred_at": "2026-11-08T00:00:00Z",
        }
        host = CreatedCardHost([{"text": "已建卡"}], receipt, component_type="single_select")
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        calls = [payload for name, payload in host.calls if name == "agent.execute"]
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[-1]["execution_mode"], "candidate")
        self.assertEqual([name for name, _ in host.calls].count("interaction.card.create/1"), 1)
        self.assertEqual(next(payload["request"]["component_type"] for name, payload in host.calls
                              if name == "interaction.card.create/1"), "single_select")
        self.assertIn({"event": "agent.intake.route", "route": "service_choice"},
                      [payload for name, payload in host.calls if name == "runtime.trace"])
        staged = json.loads(next(self.request.transaction_root.glob("work-*.json")).read_text(encoding="utf-8"))
        self.assertEqual(staged["pending_cards"]["interaction"]["task_key"], "brief-service-type")

    def test_empty_opening_messages_create_a_choice_card(self):
        for opening in ("你好", "开始创作"):
            with self.subTest(opening=opening):
                self.request.normalized_input = {"messages": [{"role": "user", "content": opening}]}
                receipt = {
                    "contract": "interaction.card.receipt/1", "action": "created",
                    "event_id": "event-opening", "interaction_id": "interaction-" + "e" * 32,
                    "installation_id": self.request.installation_id,
                    "conversation_id": self.request.session_id, "task_key": "brief-start-source",
                    "interaction_revision": 1, "version": 1, "status": "PENDING",
                    "answer_sha256": None,
                }
                host = CreatedCardHost([{"text": "请选择创作起点。"}], receipt,
                                       component_type="single_select")
                asyncio.run(self.module.create_runtime().handle(self.request, host))
                names = [name for name, _ in host.calls]
                self.assertEqual(names.count("interaction.card.create/1"), 1)
                self.assertEqual(next(payload["request"]["component_type"] for name, payload in host.calls
                                      if name == "interaction.card.create/1"), "single_select")
                self.assertEqual([option["id"] for option in next(
                    payload["request"]["card"]["options"] for name, payload in host.calls
                    if name == "interaction.card.create/1")],
                    ["idea", "copy", "example"])
                opening_request = next(payload["request"] for name, payload in host.calls
                                       if name == "interaction.card.create/1")
                self.assertEqual(opening_request["input_policy"], "card_or_text")
                self.assertEqual(opening_request["card"]["title"], "你想从哪里开始？")
                self.assertEqual([item["text"] for item in opening_request["card"]["options"]],
                                 ["我有想法或主题", "我有文案或剧本", "还没想好，先做虚构示例"])
                self.assertEqual(names.count("runtime.complete"), 1)
                self.assertEqual(names.count("runtime.fail"), 0)
                staged = json.loads(next(self.request.transaction_root.glob("work-*.json")).read_text(encoding="utf-8"))
                self.assertEqual(staged["pending_cards"]["interaction"]["task_key"],
                                 "brief-start-source")
                complete = next(payload for name, payload in host.calls if name == "runtime.complete")
                self.assertIn("可以直接说想拍什么", complete["message"]["content"])
                self.assertNotIn("作品已保存", complete["message"]["content"])
                for path in self.request.transaction_root.glob("work-*.json"):
                    path.unlink()

    def test_text_after_opening_card_creates_script_and_retires_shortcut(self):
        self.request.normalized_input = {"messages": [{"role": "user", "content": "你好"}]}
        first_host = Host()
        asyncio.run(self.module.create_runtime().handle(self.request, first_host))
        staged_path = next(self.request.transaction_root.glob("work-*.json"))
        initial = json.loads(staged_path.read_text(encoding="utf-8"))
        opening_id = initial["pending_cards"]["interaction"]["interaction_id"]
        identity = {"installation_id": self.request.installation_id,
                    "user_id": self.request.user_id, "session_id": self.request.session_id}
        shutil.copyfile(staged_path, self.module._state_location(self.request.state_root, identity))

        self.request.normalized_input = {"messages": [{"role": "user", "content":
            "我开一家咖啡店，想拍一条有情节的短视频。"}]}
        candidate = {"text": json.dumps({"reply": "咖啡店剧本候选", "stage": "script",
                                         "status": "candidate"}, ensure_ascii=False)}
        host = Host(candidate)
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        updated = json.loads(staged_path.read_text(encoding="utf-8"))
        self.assertEqual(updated["revisions"]["script"][-1]["content"], "咖啡店剧本候选")
        self.assertNotIn("interaction", updated["pending_cards"])
        self.assertIn(opening_id, updated["processed_interactions"])
        self.assertIn("script", updated["pending_cards"])
        self.assertEqual([name for name, _ in host.calls].count("runtime.fail"), 0)

    def test_repeated_greeting_uses_existing_opening_card(self):
        self.request.normalized_input = {"messages": [{"role": "user", "content": "你好"}]}
        first_host = Host()
        asyncio.run(self.module.create_runtime().handle(self.request, first_host))
        staged_path = next(self.request.transaction_root.glob("work-*.json"))
        identity = {"installation_id": self.request.installation_id,
                    "user_id": self.request.user_id, "session_id": self.request.session_id}
        shutil.copyfile(staged_path, self.module._state_location(self.request.state_root, identity))

        second_host = Host()
        asyncio.run(self.module.create_runtime().handle(self.request, second_host))
        self.assertEqual([name for name, _ in second_host.calls].count("interaction.card.create/1"), 0)
        self.assertEqual([name for name, _ in second_host.calls].count("runtime.fail"), 0)
        reply = next(payload["message"]["content"] for name, payload in second_host.calls
                     if name == "runtime.complete")
        self.assertIn("可以直接说想拍什么", reply)

    def test_natural_request_without_material_uses_source_card(self):
        self.request.normalized_input = {"messages": [{"role": "user", "content":
            "我想做一条漫剧，但还没有想法和文案，帮我开始。"}]}
        receipt = {
            "contract": "interaction.card.receipt/1", "action": "created",
            "event_id": "event-source", "interaction_id": "interaction-" + "e" * 32,
            "installation_id": self.request.installation_id,
            "conversation_id": self.request.session_id, "task_key": "brief-start-source",
            "interaction_revision": 1, "version": 1, "status": "PENDING",
            "answer_sha256": None,
        }
        host = CreatedCardHost([{"text": "请选择创作起点。"}], receipt,
                               component_type="single_select")
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertIn({"event": "agent.intake.route", "route": "source_choice"},
                      [payload for name, payload in host.calls if name == "runtime.trace"])
        created = next(payload["request"] for name, payload in host.calls
                       if name == "interaction.card.create/1")
        self.assertEqual(created["task_key"], "brief-start-source")
        self.assertEqual([option["id"] for option in created["card"]["options"]],
                         ["idea", "copy", "example"])
        self.assertEqual([name for name, _ in host.calls].count("runtime.complete"), 1)

    def test_greeting_card_survives_first_model_format_variants(self):
        receipt = {
            "contract": "interaction.card.receipt/1", "action": "created",
            "event_id": "event-opening", "interaction_id": "interaction-" + "e" * 32,
            "installation_id": self.request.installation_id,
            "conversation_id": self.request.session_id, "task_key": "brief-start-source",
            "interaction_revision": 1, "version": 1, "status": "PENDING",
            "answer_sha256": None,
        }
        self.request.normalized_input = {"messages": [{"role": "user", "content": "你好"}]}

        for first_result in (
            {"text": json.dumps({"reply": "请选择创作起点。", "stage": "brief",
                                 "status": "awaiting_user"}, ensure_ascii=False)},
            {"text": None},
        ):
            with self.subTest(first_result=first_result):
                class FormatVariantHost(CreatedCardHost):
                    async def call(self, name, payload):
                        if name == "agent.execute" and any(
                            str(item.get("content", "")).startswith(
                                "本轮只调用一次模型")
                            for item in payload.get("messages", [])
                        ):
                            self.calls.append((name, payload))
                            return first_result
                        return await super().call(name, payload)

                host = FormatVariantHost([{"text": "unused"}], receipt,
                                         component_type="single_select")
                asyncio.run(self.module.create_runtime().handle(self.request, host))
                names = [name for name, _ in host.calls]
                self.assertEqual(names.count("interaction.card.create/1"), 0)
                self.assertEqual(names.count("runtime.complete"), 1)
                self.assertEqual(names.count("runtime.fail"), 0)
                self.assertEqual(names.count("agent.execute"), 1)
                complete = next(payload for name, payload in host.calls
                                if name == "runtime.complete")
                self.assertEqual(complete["diagnostics"]["status"], "text_fallback")
                for path in self.request.transaction_root.glob("work-*.json"):
                    path.unlink()

    def test_greeting_entry_card_submission_creates_script_and_next_card(self):
        self.request.normalized_input = {"messages": [{"role": "user", "content": "你好"}]}
        card_id = "interaction-" + "6" * 32
        created = {
            "contract": "interaction.card.receipt/1", "action": "created",
            "event_id": "event-start", "interaction_id": card_id,
            "installation_id": self.request.installation_id,
            "conversation_id": self.request.session_id,
            "task_key": "brief-start-source", "interaction_revision": 1,
            "version": 1, "status": "PENDING", "answer_sha256": None,
        }
        first_host = CreatedCardHost([{"text": "请选择创作起点。"}], created,
                                     component_type="single_select")
        asyncio.run(self.module.create_runtime().handle(self.request, first_host))
        staged_path = next(self.request.transaction_root.glob("work-*.json"))
        identity = {"installation_id": self.request.installation_id,
                    "user_id": self.request.user_id, "session_id": self.request.session_id}
        shutil.copyfile(staged_path, self.module._state_location(self.request.state_root, identity))

        receipt, read = submitted_card_fixture(
            self.request, card_id=card_id, task_key="brief-start-source",
            option_id="example", option_text="暂无素材，先做虚构示例",
        )
        candidate = {"text": json.dumps({"reply": "虚构示例剧本候选",
                                         "stage": "script", "status": "candidate"}, ensure_ascii=False)}
        submit_host = SubmittedCardHost([candidate], receipt, read)
        asyncio.run(self.module.create_runtime().handle(self.request, submit_host))
        result = json.loads(staged_path.read_text(encoding="utf-8"))
        self.assertEqual(result["revisions"]["script"][-1]["content"], "虚构示例剧本候选")
        self.assertEqual(result["pending_cards"]["script"]["version"], "v1")
        self.assertEqual(result["processed_interactions"], ["event:event-current"])
        self.assertEqual([name for name, _ in submit_host.calls].count("runtime.fail"), 0)
        candidate_call = next(payload for name, payload in submit_host.calls
                              if name == "agent.execute")
        self.assertTrue(any("虚构的示例" in item["content"]
                            for item in candidate_call["messages"]))

    def test_entry_choice_without_claimed_material_waits_for_text(self):
        identity = {"installation_id": self.request.installation_id,
                    "user_id": self.request.user_id, "session_id": self.request.session_id}
        workflow = self.module._workflow_module()
        state = workflow.new_state(identity)
        card_id = "interaction-" + "b" * 32
        state["pending_cards"]["interaction"] = {
            "interaction_id": card_id, "interaction_revision": 1,
            "task_key": "brief-start-source",
        }
        source = self.module._state_location(self.request.state_root, identity)
        source.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        receipt, read = submitted_card_fixture(
            self.request, card_id=card_id, task_key="brief-start-source",
            option_id="copy", option_text="我有文案或剧本",
        )
        host = SubmittedCardHost([{"text": "no script generation"}], receipt, read)
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        staged = json.loads(next(self.request.transaction_root.glob("work-*.json")).read_text(encoding="utf-8"))
        self.assertEqual(staged["revisions"]["script"], [])
        self.assertNotIn("interaction", staged["pending_cards"])
        self.assertEqual(staged["awaiting_source_material"], "copy")
        self.assertEqual([name for name, _ in host.calls].count("interaction.card.create/1"), 0)
        reply = next(payload["message"]["content"] for name, payload in host.calls
                     if name == "runtime.complete")
        self.assertIn("直接在对话中发送", reply)

    def test_entry_card_text_only_answer_creates_script(self):
        identity = {"installation_id": self.request.installation_id,
                    "user_id": self.request.user_id, "session_id": self.request.session_id}
        state = self.module._workflow_module().new_state(identity)
        card_id = "interaction-" + "d" * 32
        state["pending_cards"]["interaction"] = {
            "interaction_id": card_id, "interaction_revision": 1,
            "task_key": "brief-start-source",
        }
        source = self.module._state_location(self.request.state_root, identity)
        source.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        receipt, read = submitted_card_fixture(
            self.request, card_id=card_id, task_key="brief-start-source",
            supplement="我经营一家社区烘焙店，想拍两镜头短剧情。",
        )
        read["answer"]["selected"] = []
        encoded = json.dumps(read["answer"], sort_keys=True, ensure_ascii=False,
                             separators=(",", ":")).encode("utf-8")
        receipt["answer_sha256"] = hashlib.sha256(encoded).hexdigest()
        read["submission_receipt"] = receipt.copy()
        candidate = {"text": json.dumps({"reply": "社区烘焙店剧本候选",
                                         "stage": "script", "status": "candidate"}, ensure_ascii=False)}
        host = SubmittedCardHost([candidate], receipt, read)
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        staged = json.loads(next(self.request.transaction_root.glob("work-*.json")).read_text(encoding="utf-8"))
        self.assertEqual(staged["revisions"]["script"][-1]["content"], "社区烘焙店剧本候选")
        self.assertNotIn("interaction", staged["pending_cards"])
        self.assertEqual([name for name, _ in host.calls].count("runtime.fail"), 0)
        self.assertNotIn("aigc.task.create", [name for name, _ in host.calls])
        self.assertNotIn("local.task.start/1", [name for name, _ in host.calls])

    def test_copy_choice_without_supplement_unblocks_text_and_accepts_script(self):
        identity = {"installation_id": self.request.installation_id,
                    "user_id": self.request.user_id, "session_id": self.request.session_id}
        self.request.normalized_input = {"messages": [{"role": "user", "content": "你好"}]}
        first_host = Host()
        asyncio.run(self.module.create_runtime().handle(self.request, first_host))
        staged_path = next(self.request.transaction_root.glob("work-*.json"))
        opening = json.loads(staged_path.read_text(encoding="utf-8"))
        opening_id = opening["pending_cards"]["interaction"]["interaction_id"]
        self.assertEqual(next(payload["request"]["input_policy"] for name, payload in first_host.calls
                              if name == "interaction.card.create/1"), "card_or_text")
        shutil.copyfile(staged_path, self.module._state_location(self.request.state_root, identity))

        receipt, read = submitted_card_fixture(
            self.request, card_id=opening_id, task_key="brief-start-source",
            option_id="copy", option_text="我有文案或剧本")
        second_host = SubmittedCardHost([{"text": "unused"}], receipt, read)
        asyncio.run(self.module.create_runtime().handle(self.request, second_host))
        waiting = json.loads(staged_path.read_text(encoding="utf-8"))
        self.assertNotIn("interaction", waiting["pending_cards"])
        self.assertEqual([name for name, _ in second_host.calls].count("interaction.card.create/1"), 0)
        self.assertEqual(waiting["awaiting_source_material"], "copy")
        self.assertEqual(waiting["revisions"]["script"], [])
        reply = next(payload["message"]["content"] for name, payload in second_host.calls
                     if name == "runtime.complete")
        self.assertIn("直接在对话中发送", reply)
        shutil.copyfile(staged_path, self.module._state_location(self.request.state_root, identity))

        self.request.normalized_input = {"messages": [{"role": "user", "content":
            "这是我的文案：小馆老板要翻新旧店，顾客担心施工影响营业。"}]}
        candidate = {"text": json.dumps({"reply": "小馆翻新剧本候选", "stage": "script",
                                         "status": "candidate"}, ensure_ascii=False)}
        third_host = Host(candidate)
        asyncio.run(self.module.create_runtime().handle(self.request, third_host))
        created = json.loads(staged_path.read_text(encoding="utf-8"))
        self.assertEqual(created["revisions"]["script"][-1]["content"], "小馆翻新剧本候选")
        self.assertNotIn("awaiting_source_material", created)
        self.assertIn("script", created["pending_cards"])
        self.assertEqual([name for name, _ in third_host.calls].count("runtime.fail"), 0)
        reply = next(payload["message"]["content"] for name, payload in third_host.calls
                     if name == "runtime.complete")
        self.assertIn("小馆翻新剧本候选", reply)

    def test_old_material_card_provide_without_text_stops_card_loop(self):
        identity = {"installation_id": self.request.installation_id,
                    "user_id": self.request.user_id, "session_id": self.request.session_id}
        state = self.module._workflow_module().new_state(identity)
        card_id = "interaction-" + "b" * 32
        state["pending_cards"]["interaction"] = {
            "interaction_id": card_id, "interaction_revision": 3,
            "task_key": "brief-source-material",
        }
        self.module._state_location(self.request.state_root, identity).write_text(
            json.dumps(state, ensure_ascii=False), encoding="utf-8")
        receipt, read = submitted_card_fixture(
            self.request, card_id=card_id, task_key="brief-source-material", revision=3,
            option_id="provide", option_text="我来补充素材")
        host = SubmittedCardHost([{"text": "unused"}], receipt, read)
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        staged = json.loads(next(self.request.transaction_root.glob("work-*.json")).read_text(encoding="utf-8"))
        self.assertNotIn("interaction", staged["pending_cards"])
        self.assertEqual(staged["awaiting_source_material"], "material")
        self.assertEqual([name for name, _ in host.calls].count("interaction.card.create/1"), 0)
        reply = next(payload["message"]["content"] for name, payload in host.calls
                     if name == "runtime.complete")
        self.assertIn("直接在对话中发送", reply)

        shutil.copyfile(next(self.request.transaction_root.glob("work-*.json")),
                        self.module._state_location(self.request.state_root, identity))
        self.request.normalized_input = {"messages": [{"role": "user", "content":
            "小馆老板翻新旧店，老顾客担心熟悉的味道消失。"}]}
        candidate = {"text": json.dumps({"reply": "小馆剧本候选", "stage": "script",
                                         "status": "candidate"}, ensure_ascii=False)}
        next_host = Host(candidate)
        asyncio.run(self.module.create_runtime().handle(self.request, next_host))
        created = json.loads(next(self.request.transaction_root.glob("work-*.json")).read_text(encoding="utf-8"))
        self.assertEqual(created["revisions"]["script"][-1]["content"], "小馆剧本候选")
        self.assertNotIn("awaiting_source_material", created)
        self.assertIn("script", created["pending_cards"])
        self.assertEqual([name for name, _ in next_host.calls].count("runtime.fail"), 0)

    def test_waiting_for_source_greeting_and_hold_do_not_create_cards(self):
        identity = {"installation_id": self.request.installation_id,
                    "user_id": self.request.user_id, "session_id": self.request.session_id}
        state = self.module._workflow_module().new_state(identity)
        state["awaiting_source_material"] = "idea"
        source = self.module._state_location(self.request.state_root, identity)
        source.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        for text in ("你好", "我有文案", "暂时保留"):
            with self.subTest(text=text):
                self.request.normalized_input = {"messages": [{"role": "user", "content": text}]}
                host = Host()
                asyncio.run(self.module.create_runtime().handle(self.request, host))
                self.assertEqual([name for name, _ in host.calls].count("interaction.card.create/1"), 0)
                self.assertEqual([name for name, _ in host.calls].count("runtime.fail"), 0)
                self.assertEqual([name for name, _ in host.calls].count("runtime.complete"), 1)
        self.assertEqual(json.loads(source.read_text(encoding="utf-8"))["awaiting_source_material"], "idea")

    def test_waiting_for_source_can_switch_to_fictional_example(self):
        identity = {"installation_id": self.request.installation_id,
                    "user_id": self.request.user_id, "session_id": self.request.session_id}
        state = self.module._workflow_module().new_state(identity)
        state["awaiting_source_material"] = "copy"
        self.module._state_location(self.request.state_root, identity).write_text(
            json.dumps(state, ensure_ascii=False), encoding="utf-8")
        self.request.normalized_input = {"messages": [{"role": "user", "content": "改用虚构示例"}]}
        candidate = {"text": json.dumps({"reply": "虚构小馆剧本候选", "stage": "script",
                                         "status": "candidate"}, ensure_ascii=False)}
        host = Host(candidate)
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        created = json.loads(next(self.request.transaction_root.glob("work-*.json")).read_text(encoding="utf-8"))
        self.assertEqual(created["revisions"]["script"][-1]["content"], "虚构小馆剧本候选")
        self.assertNotIn("awaiting_source_material", created)
        self.assertTrue(any("虚构示例" in item["content"] for payload in content_model_calls(host)
                            for item in payload["messages"]))

    def test_material_card_with_actual_copy_creates_script(self):
        identity = {"installation_id": self.request.installation_id,
                    "user_id": self.request.user_id, "session_id": self.request.session_id}
        workflow = self.module._workflow_module()
        state = workflow.new_state(identity)
        card_id = "interaction-" + "b" * 32
        state["pending_cards"]["interaction"] = {
            "interaction_id": card_id, "interaction_revision": 2,
            "task_key": "brief-source-material",
        }
        source = self.module._state_location(self.request.state_root, identity)
        source.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        receipt, read = submitted_card_fixture(
            self.request, card_id=card_id, task_key="brief-source-material", revision=2,
            option_id="provide", option_text="我来补充素材",
            supplement="一位客户找回旧照片。只做两个镜头，每段计划2秒。",
        )
        candidate = {"text": json.dumps({"reply": "旧照片的候选剧本",
                                         "stage": "script", "status": "candidate"}, ensure_ascii=False)}
        host = SubmittedCardHost([candidate], receipt, read)
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        staged = json.loads(next(self.request.transaction_root.glob("work-*.json")).read_text(encoding="utf-8"))
        self.assertEqual(staged["revisions"]["script"][-1]["content"], "旧照片的候选剧本")
        self.assertEqual(staged["shot_limits"], {"count": 2, "duration_seconds": 2.0})
        self.assertEqual(staged["pending_cards"]["script"]["version"], "v1")
        self.assertEqual([name for name, _ in host.calls].count("runtime.fail"), 0)

    def test_intent_model_call_exception_keeps_existing_choice_card(self):
        self._seed_pending_script_card("interaction-" + "c" * 32)
        self.request.normalized_input = {"messages": [{"role": "user", "content": "?"}]}

        class FailingIntentHost(Host):
            async def call(self, name, payload):
                if name == "agent.execute" and any(
                    str(item.get("content", "")).startswith("只判断本轮用户要执行的动作")
                    for item in payload.get("messages", [])
                ):
                    self.calls.append((name, payload))
                    raise OSError("temporary model call failure")
                return await super().call(name, payload)

        host = FailingIntentHost()
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertEqual([name for name, _ in host.calls].count("runtime.fail"), 0)
        reply = next(payload["message"]["content"] for name, payload in host.calls
                     if name == "runtime.complete")
        self.assertIn("剧本 v1 已保存", reply)
        self.assertIn({"event": "agent.turn.failure", "phase": "intent_model_call",
                       "category": "model_call_unavailable", "attempt": 1},
                      [payload for name, payload in host.calls if name == "runtime.trace"])

    def test_service_selection_is_not_misrouted_as_story_direction(self):
        self.request.normalized_input = {"messages": [{"role": "user", "content":
            "装修获客剧情，让我选具体服务类型。"}]}
        self.assertIsNone(self.module._requested_tool_action(self.request.normalized_input["messages"]))
        host = Host({"text": json.dumps({"reply": "等待服务选择", "stage": "brief",
                                         "status": "awaiting_user"}, ensure_ascii=False)})
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        calls = [payload for name, payload in host.calls if name == "agent.execute"]
        self.assertEqual(calls[-1]["execution_mode"], "candidate")
        self.assertEqual(next(payload["request"]["task_key"] for name, payload in host.calls
                              if name == "interaction.card.create/1"), "brief-service-type")

    def test_invalid_intake_decision_falls_back_to_draft_without_card(self):
        self.request.normalized_input = {"messages": [{"role": "user", "content":
            "服务是上门衣柜整理，请写剧本。"}]}
        class BadIntakeHost(Host):
            async def call(self, name, payload):
                if name == "agent.execute" and intake_fixture_result(payload) is not None:
                    self.calls.append((name, payload))
                    return {"text": json.dumps({"decision": "service_choice", "evidence": "不存在的原话"})}
                return await super().call(name, payload)
        host = BadIntakeHost()
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        calls = content_model_calls(host)
        self.assertEqual(len(calls), 3)
        self.assertEqual(calls[-1]["execution_mode"], "candidate")
        self.assertEqual([name for name, _ in host.calls].count("runtime.complete"), 1)
        failures = [payload for name, payload in host.calls if name == "runtime.trace"
                    and payload.get("event") == "agent.turn.failure"]
        self.assertEqual([(item["phase"], item["category"]) for item in failures],
                         [("intake_validation", "field_validation")] * 2)

    def test_catalog_request_uses_agent_loop_without_creating_work_revision(self):
        self.request.normalized_input = {"messages": [{"role": "user", "content": "查询 DClaw AIGC 工作流目录"}]}
        host = Host({"text": json.dumps({
            "reply": "本轮未取得平台目录，无法确认可用工作流。",
            "stage": "brief", "status": "awaiting_user",
        }, ensure_ascii=False)})
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        execute = next(payload for name, payload in host.calls if name == "agent.execute")
        self.assertEqual(execute["execution_mode"], "agent_loop")
        self.assertIn("不得创建交互卡", execute["instruction"])
        self.assertIn("aigc_workflow_catalog", execute["messages"][0]["content"])
        self.assertEqual([name for name, _ in host.calls].count("runtime.complete"), 1)
        self.assertFalse(list(self.request.transaction_root.glob("work-*.json")))

    def test_explicit_image_request_creates_at_most_one_workflow(self):
        self.request.normalized_input = {"messages": [{"role": "user", "content":
            "根据当前作品生成一张竖版参考图片"}]}
        host = Host({"text": ""})
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        execute = [payload for name, payload in host.calls if name == "agent.execute"]
        self.assertEqual(len(execute), 1)
        self.assertEqual(execute[0]["execution_mode"], "agent_loop")
        self.assertFalse(execute[0]["public_stream"])
        self.assertIn("aigc_workflow_catalog", execute[0]["messages"][-1]["content"])
        self.assertIn("aigc_workflow_create 一次", execute[0]["messages"][-1]["content"])
        self.assertEqual([name for name, _ in host.calls].count("runtime.complete"), 1)
        self.assertEqual([name for name, _ in host.calls].count("runtime.fail"), 0)
        self.assertFalse(list(self.request.transaction_root.glob("work-*.json")))
        reply = next(payload for name, payload in host.calls
                     if name == "runtime.complete")["message"]["content"]
        self.assertIn("若没有卡片", reply)
        self.assertNotIn("已生成图片", reply)

    def test_image_to_video_uses_aigc_video_workflow_not_local_still_clip(self):
        self.request.normalized_input = {"messages": [{"role": "user", "content":
            "把刚才生成的图片做成视频"}]}
        host = Host({"text": ""})
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        executes = [payload for name, payload in host.calls if name == "agent.execute"]
        self.assertEqual(len(executes), 1)
        self.assertEqual(executes[0]["execution_mode"], "agent_loop")
        self.assertTrue(executes[0]["instruction"])
        self.assertNotIn("response_format", executes[0])
        instruction = executes[0]["messages"][-1]["content"]
        self.assertEqual(executes[0]["instruction"], instruction)
        self.assertIn("aigc.video.generate-submit", instruction)
        self.assertIn("aigc_task_status", instruction)
        self.assertIn("不得创建图生视频工作流", instruction)
        self.assertFalse(any("local_file_select" in str(payload) for payload in executes))
        self.assertFalse(list(self.request.transaction_root.glob("work-*.json")))
        reply = next(payload["message"]["content"] for name, payload in host.calls
                     if name == "runtime.complete")
        self.assertIn("没有真实图片资产", reply)
        self.assertNotIn("视频已生成", reply)

    def test_negated_image_request_does_not_enter_aigc_creation(self):
        self.assertIsNone(self.module._requested_tool_action([
            {"role": "user", "content": "先不要生成图片，只写剧本"}
        ]))
        self.assertIsNone(self.module._requested_tool_action([
            {"role": "user", "content": "先别出图，生成视频画面以后再说"}
        ]))
        self.assertEqual(self.module._requested_tool_action([
            {"role": "user", "content": "根据剧本出图"}
        ]), "aigc_image_create")
        self.assertEqual(self.module._requested_tool_action([
            {"role": "user", "content": "请查询 AIGC 工作流目录，不要生成图片"}
        ]), "aigc_catalog")

    def test_catalog_request_cannot_bind_unrelated_service_card(self):
        self.request.normalized_input = {"messages": [{"role": "user", "content": "查询 AIGC 工作流目录"}]}
        receipt = {
            "contract": "interaction.card.receipt/1", "action": "created",
            "event_id": "event-unexpected", "interaction_id": "interaction-" + "b" * 32,
            "installation_id": self.request.installation_id,
            "conversation_id": self.request.session_id, "task_key": "brief-service-type",
            "interaction_revision": 1, "version": 1, "status": "PENDING",
            "answer_sha256": None, "occurred_at": "2026-11-08T00:00:00Z",
        }
        host = CreatedCardHost([{"text": "模型误建服务卡"}], receipt)
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertEqual([name for name, _ in host.calls].count("interaction.card.read/1"), 0)
        self.assertFalse(list(self.request.transaction_root.glob("work-*.json")))
        reply = next(payload["message"]["content"] for name, payload in host.calls
                     if name == "runtime.complete")
        self.assertIn("卡片与当前创作步骤不符", reply)

    def test_initial_turn_cannot_start_a_second_question_chain(self):
        self.request.normalized_input = {"messages": [{"role": "user", "content": "做一条装修获客漫剧，服务还没定"}]}
        receipt = {
            "contract": "interaction.card.receipt/1", "action": "created",
            "event_id": "event-audience", "interaction_id": "interaction-" + "c" * 32,
            "installation_id": self.request.installation_id,
            "conversation_id": self.request.session_id, "task_key": "brief-audience",
            "interaction_revision": 1, "version": 1, "status": "PENDING",
            "answer_sha256": None, "occurred_at": "2026-11-08T00:00:00Z",
        }
        host = CreatedCardHost([{"text": "模型误建客群卡"}], receipt)
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertFalse(list(self.request.transaction_root.glob("work-*.json")))
        execute = [payload for name, payload in host.calls if name == "agent.execute"][-1]
        self.assertIn("brief-service-type", str(execute))
        self.assertEqual([name for name, _ in host.calls].count("interaction.card.read/1"), 0)

    def test_image_release_declares_catalog_and_workflow_creation(self):
        manifest = json.loads((Path(__file__).parents[1] / "manifest.template.json").read_text(encoding="utf-8"))
        capabilities = {item["capability_id"] for item in manifest["capabilities"]}
        self.assertIn("aigc.workflow.capabilities.list/1", capabilities)
        self.assertEqual({item for item in capabilities if item.startswith("aigc.")}, {
            "aigc.workflow.capabilities.list/1", "aigc.workflow.create/1",
            "aigc.task.create",
            "aigc.task.snapshot/1", "aigc.task.binding.resolve/1",
            "aigc.task.assets.list/1",
            "aigc.task.assets.localize/1",
        })
        self.assertEqual(manifest["platform_contract_versions"]["aigc"], "1")

    def _seed_aigc_progress(self, *, binding=True):
        identity = {"installation_id": self.request.installation_id,
                    "user_id": self.request.user_id, "session_id": self.request.session_id}
        workflow = self.module._workflow_module()
        state, _ = workflow.propose(workflow.new_state(identity), "script", "当前剧本")
        shots = json.loads(self._valid_w06_candidate()["text"])["shots"]
        state, _ = workflow.propose(state, "storyboard", "当前分镜", shots)
        if binding:
            state["aigc_workflow"] = {"material_task_id": "material-test", "canvas_id": "canvas-test"}
        else:
            state["aigc_create_attempt"] = "v1"
        source = self.module._state_location(self.request.state_root, identity)
        source.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        self.request.normalized_input = {"messages": [{"role": "user", "content": "已经完成了，然后呢"}]}
        return source, shots

    def test_aigc_completion_without_explicit_next_step_question(self):
        state = {"aigc_workflow": {"material_task_id": "material-test"}}
        for message in ("完成了", "素材已经制作完成", "视频都做完了"):
            with self.subTest(message=message):
                messages = [{"role": "user", "content": message}]
                self.assertTrue(self.module._aigc_next_step_request(messages, state))
                self.assertFalse(self.module._aigc_next_step_request(messages, {}))

    def test_follow_up_reads_existing_download_before_offering_another_asset_card(self):
        source, _ = self._seed_aigc_progress()
        state = json.loads(source.read_text(encoding="utf-8"))
        state["aigc_localize_task"] = {"task_id": "localize-test", "key": "same-key"}
        source.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        self.request.normalized_input = {"messages": [{"role": "user", "content": "然后呢"}]}

        class DownloadHost(Host):
            async def call(self, name, payload):
                if name == "local.task.read/1":
                    self.calls.append((name, payload))
                    return {"contract": "local.task.receipt/1", "task_id": "localize-test",
                            "capability_id": "aigc.task.assets.localize/1",
                            "idempotency_key": None, "status": "succeeded",
                            "error_code": None, "artifact_ids": [],
                            "result_sha256": None}
                return await super().call(name, payload)

        host = DownloadHost()
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        calls = [name for name, _ in host.calls]
        self.assertEqual(calls.count("local.task.read/1"), 1)
        self.assertNotIn("aigc.task.assets.localize/1", calls)
        self.assertEqual(calls.count("interaction.card.create/1"), 1)
        created = next(payload["request"] for name, payload in host.calls
                       if name == "interaction.card.create/1")
        self.assertEqual(created["task_key"], "postproduction-next-step")
        self.assertEqual([item["id"] for item in created["card"]["options"]],
                         ["review_order", "continue_generation", "hold"])
        reply = next(payload["message"]["content"] for name, payload in host.calls
                     if name == "runtime.complete")
        self.assertIn("本地素材选择卡", reply)

        staged = next(self.request.transaction_root.glob("work-*.json"))
        saved = json.loads(staged.read_text(encoding="utf-8"))
        pending = saved["pending_cards"]["interaction"]
        self.assertEqual(pending["local_task_id"], "localize-test")
        shutil.copyfile(staged, source)
        staged.unlink()
        receipt, read = submitted_card_fixture(
            self.request, card_id=pending["interaction_id"],
            task_key="postproduction-next-step",
            revision=pending["interaction_revision"], option_id="hold",
            option_text="暂时保留素材",
        )

        class HoldHost(SubmittedCardHost):
            async def call(self, name, payload):
                if name == "local.task.read/1":
                    self.calls.append((name, payload))
                    return {"contract": "local.task.receipt/1", "status": "not_found"}
                return await super().call(name, payload)

        click = HoldHost([{"text": "unused"}], receipt, read)
        asyncio.run(self.module.create_runtime().handle(self.request, click))
        click_calls = [name for name, _ in click.calls]
        self.assertNotIn("local.task.read/1", click_calls)
        self.assertNotIn("aigc.task.assets.localize/1", click_calls)
        self.assertNotIn("interaction.card.create/1", click_calls)
        self.assertNotIn("local.task.start/1", click_calls)
        saved = json.loads(next(self.request.transaction_root.glob("work-*.json")).read_text(encoding="utf-8"))
        self.assertNotIn("interaction", saved["pending_cards"])

    def test_postproduction_return_to_canvas_skips_old_task_read(self):
        source, _ = self._seed_aigc_progress()
        state = json.loads(source.read_text(encoding="utf-8"))
        card_id = "interaction-" + "a" * 32
        state["aigc_localize_task"] = {"task_id": "localize-test", "key": "same-key"}
        state["pending_cards"]["interaction"] = {
            "interaction_id": card_id, "interaction_revision": 3_000_001,
            "task_key": "postproduction-next-step", "local_task_id": "localize-test",
            "plan_version": "2", "option_ids": ["continue_generation", "hold"],
        }
        source.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        receipt, read = submitted_card_fixture(
            self.request, card_id=card_id, task_key="postproduction-next-step",
            revision=3_000_001, option_id="continue_generation",
            option_text="回原画布继续制作",
        )

        class OldTaskHost(SubmittedCardHost):
            async def call(self, name, payload):
                if name == "local.task.read/1":
                    self.calls.append((name, payload))
                    return {"contract": "local.task.receipt/1", "status": "not_found"}
                return await super().call(name, payload)

        host = OldTaskHost([{"text": "unused"}], receipt, read)
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        names = [name for name, _ in host.calls]
        self.assertNotIn("local.task.read/1", names)
        self.assertNotIn("local.task.start/1", names)
        reply = next(payload["message"]["content"] for name, payload in host.calls
                     if name == "runtime.complete")
        self.assertIn("原制作画布", reply)
        self.assertNotIn("下载完成", reply)
        staged = json.loads(next(self.request.transaction_root.glob("work-*.json")).read_text(encoding="utf-8"))
        self.assertNotIn("interaction", staged["pending_cards"])

    def test_download_status_creates_guidance_card_without_starting_another_task(self):
        source, _ = self._seed_aigc_progress()
        original = json.loads(source.read_text(encoding="utf-8"))
        original["aigc_localize_task"] = {"task_id": "localize-test", "key": "same-key"}
        self.request.normalized_input = {"messages": [
            {"role": "user", "content": "查询当前视频素材下载结果"},
        ]}

        for task_status, expected_options, expected_reply in (
            ("running", ["check", "hold"], "正在下载"),
            ("failed", ["retry", "hold"], "未能下载完成"),
        ):
            with self.subTest(task_status=task_status):
                source.write_text(json.dumps(original, ensure_ascii=False), encoding="utf-8")

                class DownloadHost(Host):
                    async def call(self, name, payload):
                        if name == "local.task.read/1":
                            self.calls.append((name, payload))
                            return {"contract": "local.task.receipt/1", "task_id": "localize-test",
                                    "capability_id": "aigc.task.assets.localize/1",
                                    "idempotency_key": "same-key", "status": task_status,
                                    "error_code": "AIGC_ASSET_DOWNLOAD_FAILED" if task_status == "failed" else None,
                                    "artifact_ids": [], "result_sha256": None}
                        return await super().call(name, payload)

                host = DownloadHost()
                asyncio.run(self.module.create_runtime().handle(self.request, host))
                calls = [name for name, _ in host.calls]
                self.assertEqual(calls.count("local.task.read/1"), 1)
                self.assertNotIn("aigc.task.assets.localize/1", calls)
                created = next(payload["request"] for name, payload in host.calls
                               if name == "interaction.card.create/1")
                self.assertEqual(created["task_key"], "local-download-next-step")
                self.assertEqual([item["id"] for item in created["card"]["options"]],
                                 expected_options)
                reply = next(payload["message"]["content"] for name, payload in host.calls
                             if name == "runtime.complete")
                self.assertIn(expected_reply, reply)
                self.assertNotIn("下载已完成", reply)
                staged = next(self.request.transaction_root.glob("work-*.json"))
                saved = json.loads(staged.read_text(encoding="utf-8"))
                self.assertEqual(saved["pending_cards"]["interaction"]["local_task_id"],
                                 "localize-test")
                staged.unlink()

    def test_download_check_card_reads_same_task_and_shows_failure_choice(self):
        source, _ = self._seed_aigc_progress()
        state = json.loads(source.read_text(encoding="utf-8"))
        state["aigc_localize_task"] = {"task_id": "localize-test", "key": "same-key"}
        card_id = "interaction-" + "d" * 32
        state["pending_cards"]["interaction"] = {
            "interaction_id": card_id, "interaction_revision": 4_000_001,
            "task_key": "local-download-next-step", "local_task_id": "localize-test",
            "download_status": "pending",
        }
        source.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        receipt, read = submitted_card_fixture(
            self.request, card_id=card_id, task_key="local-download-next-step",
            revision=4_000_001, option_id="check", option_text="查看下载结果",
        )

        class FailedHost(SubmittedThenCreatedHost):
            async def call(self, name, payload):
                if name == "local.task.read/1":
                    self.calls.append((name, payload))
                    return {"contract": "local.task.receipt/1", "task_id": "localize-test",
                            "capability_id": "aigc.task.assets.localize/1",
                            "idempotency_key": "same-key", "status": "failed",
                            "error_code": "AIGC_ASSET_DOWNLOAD_FAILED",
                            "artifact_ids": [], "result_sha256": None}
                return await super().call(name, payload)

        created_receipt = {
            "contract": "interaction.card.receipt/1", "action": "created",
            "event_id": "event-created-next", "interaction_id": "interaction-" + "e" * 32,
            "installation_id": self.request.installation_id,
            "conversation_id": self.request.session_id,
            "task_key": "local-download-next-step", "interaction_revision": 4_000_002,
            "version": 1, "status": "PENDING", "answer_sha256": None,
        }
        host = FailedHost([{"text": "unused"}], receipt, read, created_receipt)
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        calls = [name for name, _ in host.calls]
        self.assertEqual(calls.count("local.task.read/1"), 1)
        self.assertNotIn("aigc.task.assets.localize/1", calls)
        created = next(payload["request"] for name, payload in host.calls
                       if name == "interaction.card.create/1")
        self.assertEqual([item["id"] for item in created["card"]["options"]],
                         ["retry", "hold"])
        reply = next(payload["message"]["content"] for name, payload in host.calls
                     if name == "runtime.complete")
        self.assertIn("未能下载完成", reply)
        self.assertNotIn("下载已完成", reply)

    def test_download_check_card_accepts_schema_valid_success(self):
        source, _ = self._seed_aigc_progress()
        state = json.loads(source.read_text(encoding="utf-8"))
        state["aigc_localize_task"] = {"task_id": "localize-test", "key": "same-key"}
        card_id = "interaction-" + "d" * 32
        state["pending_cards"]["interaction"] = {
            "interaction_id": card_id, "interaction_revision": 4_000_001,
            "task_key": "local-download-next-step", "local_task_id": "localize-test",
            "download_status": "pending",
        }
        source.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        receipt, read = submitted_card_fixture(
            self.request, card_id=card_id, task_key="local-download-next-step",
            revision=4_000_001, option_id="check", option_text="查看下载结果",
        )
        revision = 3_000_000 + int(hashlib.sha256(
            json.dumps(["localize-test", len(state["processed_interactions"]) + 1],
                       separators=(",", ":")).encode("utf-8")).hexdigest()[:8], 16)
        created_receipt = {
            "contract": "interaction.card.receipt/1", "action": "created",
            "event_id": "event-created-next", "interaction_id": "interaction-" + "e" * 32,
            "installation_id": self.request.installation_id,
            "conversation_id": self.request.session_id,
            "task_key": "postproduction-next-step", "interaction_revision": revision,
            "version": 1, "status": "PENDING", "answer_sha256": None,
        }

        class SucceededHost(SubmittedThenCreatedHost):
            async def call(self, name, payload):
                if name == "local.task.read/1":
                    self.calls.append((name, payload))
                    return {"contract": "local.task.receipt/1", "task_id": "localize-test",
                            "capability_id": "aigc.task.assets.localize/1",
                            "idempotency_key": None, "status": "succeeded",
                            "error_code": None, "artifact_ids": [], "result_sha256": None}
                return await super().call(name, payload)

        host = SucceededHost([{"text": "unused"}], receipt, read, created_receipt)
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        calls = [name for name, _ in host.calls]
        self.assertEqual(calls.count("local.task.read/1"), 1)
        self.assertNotIn("aigc.task.assets.localize/1", calls)
        created = next(payload["request"] for name, payload in host.calls
                       if name == "interaction.card.create/1")
        self.assertEqual(created["task_key"], "postproduction-next-step")
        reply = next(payload["message"]["content"] for name, payload in host.calls
                     if name == "runtime.complete")
        self.assertIn("本地素材选择卡", reply)

    def test_prior_installation_download_is_unreadable_and_requires_choice(self):
        source, _ = self._seed_aigc_progress()
        state = json.loads(source.read_text(encoding="utf-8"))
        state["aigc_localize_task"] = {"task_id": "old-local-task", "key": "old-key"}
        source.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        self.request.normalized_input = {"messages": [
            {"role": "user", "content": "然后呢"},
        ]}

        class MissingHost(Host):
            async def call(self, name, payload):
                if name == "local.task.read/1":
                    self.calls.append((name, payload))
                    return {"contract": "local.task.receipt/1", "status": "not_found"}
                return await super().call(name, payload)

        host = MissingHost()
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        calls = [name for name, _ in host.calls]
        self.assertEqual(calls.count("local.task.read/1"), 1)
        self.assertNotIn("aigc.task.assets.localize/1", calls)
        created = next(payload["request"] for name, payload in host.calls
                       if name == "interaction.card.create/1")
        self.assertEqual(created["task_key"], "local-download-next-step")
        self.assertEqual([item["id"] for item in created["card"]["options"]],
                         ["guide", "hold"])
        reply = next(payload["message"]["content"] for name, payload in host.calls
                     if name == "runtime.complete")
        self.assertIn("当前安装无法回读", reply)
        self.assertNotIn("下载已完成", reply)

    def test_independently_verified_failed_task_offers_new_retry_card(self):
        source, _ = self._seed_aigc_progress()
        state = json.loads(source.read_text(encoding="utf-8"))
        state["aigc_localize_task"] = {
            "task_id": "old-local-task", "key": "old-key", "retry_index": 0,
        }
        source.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        self.request.normalized_input = {"messages": [{
            "role": "user",
            "content": "查询当前视频素材下载结果",
        }]}

        class MissingHost(Host):
            async def call(self, name, payload):
                if name == "local.task.read/1":
                    self.calls.append((name, payload))
                    return {"contract": "local.task.receipt/1", "status": "not_found"}
                return await super().call(name, payload)

        with patch.object(self.module, "VERIFIED_FAILED_DOWNLOAD",
                          ("session-test", "old-local-task")):
            host = MissingHost()
            asyncio.run(self.module.create_runtime().handle(self.request, host))
        calls = [name for name, _ in host.calls]
        self.assertNotIn("aigc.task.assets.localize/1", calls)
        created = next(payload["request"] for name, payload in host.calls
                       if name == "interaction.card.create/1")
        self.assertEqual([item["id"] for item in created["card"]["options"]],
                         ["retry", "hold"])
        self.assertEqual(created["task_key"], "local-download-next-step")
        reply = next(payload["message"]["content"] for name, payload in host.calls
                     if name == "runtime.complete")
        self.assertIn("确认失败", reply)

    def test_verified_failed_card_click_starts_one_new_download(self):
        source, shots = self._seed_aigc_progress()
        state = json.loads(source.read_text(encoding="utf-8"))
        snapshot = {"contract": "aigc.task.snapshot/1", "status": "found",
                    "material_task_id": "material-test", "workflow_id": "workflow-test",
                    "canvas_id": "canvas-test", "task_status": "ACCEPTED",
                    "task_version": 3, "submitted_asset_id": None,
                    "node_jobs": [{"node_id": "video_SHOT_001", "job_id": "job-1",
                                   "job_status": "succeeded"}],
                    "generation_assets": [{"node_id": "video_SHOT_001", "job_id": "job-1",
                                           "asset_id": "asset-1", "asset_kind": "video"}]}
        manifest = {"contract": "aigc.task.assets.list/1", "status": "found",
                    "material_task_id": "material-test", "assets": [{
                        "asset_id": "asset-1", "node_id": "video_SHOT_001", "job_id": "job-1",
                        "kind": "video", "name": "SHOT_001.mp4", "mime_type": "video/mp4",
                        "size_bytes": 100, "sha256": "a" * 64,
                    }]}
        key = self.module._asset_handoff_module().build_video_plan(
            state["aigc_workflow"], snapshot, manifest,
            [shot["shot_id"] for shot in shots["shots"]])["idempotency_key"]
        card_id = "interaction-" + "d" * 32
        state["aigc_localize_task"] = {"task_id": "old-local-task", "key": key,
                                       "base_key": key, "retry_index": 0}
        state["pending_cards"]["interaction"] = {
            "interaction_id": card_id, "interaction_revision": 4_000_001,
            "task_key": "local-download-next-step", "local_task_id": "old-local-task",
            "download_status": "verified_failed",
        }
        source.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        receipt, read = submitted_card_fixture(
            self.request, card_id=card_id, task_key="local-download-next-step",
            revision=4_000_001, option_id="retry", option_text="重试下载",
        )

        class RetryHost(SubmittedCardHost):
            async def call(self, name, payload):
                if name in {"aigc.task.snapshot/1", "aigc.task.assets.list/1"}:
                    self.calls.append((name, payload))
                    return snapshot if name == "aigc.task.snapshot/1" else manifest
                if name == "local.task.read/1":
                    self.calls.append((name, payload))
                    if payload["task_id"] == "old-local-task":
                        return {"contract": "local.task.receipt/1", "status": "not_found"}
                    return {"contract": "local.task.receipt/1", "task_id": "new-local-task",
                            "capability_id": "aigc.task.assets.localize/1",
                            "idempotency_key": key + "-retry-1", "status": "running",
                            "error_code": None, "artifact_ids": [], "result_sha256": None}
                if name == "aigc.task.assets.localize/1":
                    self.calls.append((name, payload))
                    return {"contract": "local.task.receipt/1", "task_id": "new-local-task",
                            "capability_id": name, "idempotency_key": payload["idempotency_key"],
                            "status": "queued", "error_code": None,
                            "artifact_ids": [], "result_sha256": None}
                return await super().call(name, payload)

        with patch.object(self.module, "VERIFIED_FAILED_DOWNLOAD",
                          ("session-test", "old-local-task")):
            host = RetryHost([{"text": "unused"}], receipt, read)
            asyncio.run(self.module.create_runtime().handle(self.request, host))
        starts = [payload for name, payload in host.calls
                  if name == "aigc.task.assets.localize/1"]
        self.assertEqual(len(starts), 1)
        self.assertEqual(starts[0]["idempotency_key"], key + "-retry-1")
        self.assertEqual(starts[0]["material_task_id"], "material-test")
        saved = json.loads(next(self.request.transaction_root.glob("work-*.json")).read_text(encoding="utf-8"))
        self.assertEqual(saved["aigc_localize_task"]["task_id"], "new-local-task")
        self.assertEqual(saved["aigc_localize_task"]["retry_index"], 1)

    def test_old_retry_card_cannot_restart_unreadable_download(self):
        source, shots = self._seed_aigc_progress()
        state = json.loads(source.read_text(encoding="utf-8"))
        snapshot = {"contract": "aigc.task.snapshot/1", "status": "found",
                    "material_task_id": "material-test", "workflow_id": "workflow-test",
                    "canvas_id": "canvas-test", "task_status": "ACCEPTED",
                    "task_version": 3, "submitted_asset_id": None,
                    "node_jobs": [{"node_id": "video_SHOT_001", "job_id": "job-1",
                                   "job_status": "succeeded"}],
                    "generation_assets": [{"node_id": "video_SHOT_001", "job_id": "job-1",
                                           "asset_id": "asset-1", "asset_kind": "video"}]}
        manifest = {"contract": "aigc.task.assets.list/1", "status": "found",
                    "material_task_id": "material-test", "assets": [{
                        "asset_id": "asset-1", "node_id": "video_SHOT_001", "job_id": "job-1",
                        "kind": "video", "name": "SHOT_001.mp4", "mime_type": "video/mp4",
                        "size_bytes": 100, "sha256": "a" * 64,
                    }]}
        key = self.module._asset_handoff_module().build_video_plan(
            state["aigc_workflow"], snapshot, manifest,
            [shot["shot_id"] for shot in shots["shots"]])["idempotency_key"]
        card_id = "interaction-" + "d" * 32
        state["aigc_localize_task"] = {"task_id": "old-local-task", "key": key,
                                       "base_key": key, "retry_index": 0}
        state["pending_cards"]["interaction"] = {
            "interaction_id": card_id, "interaction_revision": 4_000_001,
            "task_key": "local-download-next-step", "local_task_id": "old-local-task",
            "download_status": "unavailable",
        }
        source.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        receipt, read = submitted_card_fixture(
            self.request, card_id=card_id, task_key="local-download-next-step",
            revision=4_000_001, option_id="retry",
            option_text="核对旧任务后重新下载",
        )

        class RetryHost(SubmittedCardHost):
            async def call(self, name, payload):
                if name in {"aigc.task.snapshot/1", "aigc.task.assets.list/1"}:
                    self.calls.append((name, payload))
                    return snapshot if name == "aigc.task.snapshot/1" else manifest
                if name == "local.task.read/1":
                    self.calls.append((name, payload))
                    if payload["task_id"] == "old-local-task":
                        return {"contract": "local.task.receipt/1", "status": "not_found"}
                    return {"contract": "local.task.receipt/1", "task_id": "new-local-task",
                            "capability_id": "aigc.task.assets.localize/1",
                            "idempotency_key": key + "-retry-1", "status": "running",
                            "error_code": None, "artifact_ids": [], "result_sha256": None}
                if name == "aigc.task.assets.localize/1":
                    self.calls.append((name, payload))
                    return {"contract": "local.task.receipt/1", "task_id": "new-local-task",
                            "capability_id": name, "idempotency_key": payload["idempotency_key"],
                            "status": "queued", "error_code": None,
                            "artifact_ids": [], "result_sha256": None}
                return await super().call(name, payload)

        host = RetryHost([{"text": "unused"}], receipt, read)
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        starts = [payload for name, payload in host.calls
                  if name == "aigc.task.assets.localize/1"]
        self.assertEqual(starts, [])
        self.assertNotIn("aigc.task.snapshot/1", [name for name, _ in host.calls])
        staged = next(self.request.transaction_root.glob("work-*.json"))
        saved = json.loads(staged.read_text(encoding="utf-8"))
        self.assertEqual(saved["aigc_localize_task"]["task_id"], "old-local-task")
        self.assertIn("event:" + receipt["event_id"], saved["processed_interactions"])
        created = next(payload["request"] for name, payload in host.calls
                       if name == "interaction.card.create/1")
        self.assertEqual([item["id"] for item in created["card"]["options"]],
                         ["guide", "hold"])

        shutil.copyfile(staged, source)
        staged.unlink()
        duplicate = RetryHost([{"text": "unused"}], receipt, read)
        asyncio.run(self.module.create_runtime().handle(self.request, duplicate))
        self.assertNotIn("aigc.task.assets.localize/1",
                         [name for name, _ in duplicate.calls])

    def test_unreadable_download_guide_click_is_read_only(self):
        source, _ = self._seed_aigc_progress()
        state = json.loads(source.read_text(encoding="utf-8"))
        state["aigc_localize_task"] = {"task_id": "old-local-task", "key": "old-key"}
        card_id = "interaction-" + "d" * 32
        state["pending_cards"]["interaction"] = {
            "interaction_id": card_id, "interaction_revision": 4_000_001,
            "task_key": "local-download-next-step", "local_task_id": "old-local-task",
            "download_status": "unavailable",
        }
        source.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        receipt, read = submitted_card_fixture(
            self.request, card_id=card_id, task_key="local-download-next-step",
            revision=4_000_001, option_id="guide",
            option_text="查看本地任务中心",
        )
        host = SubmittedCardHost([{"text": "unused"}], receipt, read)
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        calls = [name for name, _ in host.calls]
        self.assertNotIn("local.task.read/1", calls)
        self.assertNotIn("aigc.task.assets.localize/1", calls)
        reply = next(payload["message"]["content"] for name, payload in host.calls
                     if name == "runtime.complete")
        self.assertIn("任务中心", reply)
        self.assertIn("没有重新下载", reply)

    def test_unreadable_download_replaces_card_from_prior_installation(self):
        source, _ = self._seed_aigc_progress()
        state = json.loads(source.read_text(encoding="utf-8"))
        state["aigc_localize_task"] = {"task_id": "old-local-task", "key": "old-key"}
        stale_id = "interaction-" + "d" * 32
        state["pending_cards"]["interaction"] = {
            "interaction_id": stale_id, "interaction_revision": 4_000_001,
            "task_key": "local-download-next-step", "local_task_id": "old-local-task",
            "download_status": "unavailable",
        }
        source.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        self.request.normalized_input = {"messages": [
            {"role": "user", "content": "然后呢"},
        ]}

        class StaleHost(Host):
            async def call(self, name, payload):
                if name == "local.task.read/1":
                    self.calls.append((name, payload))
                    return {"contract": "local.task.receipt/1", "status": "not_found"}
                if name == "interaction.card.read/1" and payload["interaction_id"] == stale_id:
                    self.calls.append((name, payload))
                    return {"contract": "interaction.card.read/1", "result": "not_found"}
                return await super().call(name, payload)

        host = StaleHost()
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        calls = [name for name, _ in host.calls]
        self.assertEqual(calls.count("interaction.card.create/1"), 1)
        self.assertNotIn("aigc.task.assets.localize/1", calls)
        saved = json.loads(next(self.request.transaction_root.glob("work-*.json")).read_text(encoding="utf-8"))
        self.assertNotEqual(saved["pending_cards"]["interaction"]["interaction_id"], stale_id)

    def test_postproduction_card_reviews_original_download_order(self):
        source, shots = self._seed_aigc_progress()
        snapshot = {"contract": "aigc.task.snapshot/1", "status": "found",
                    "material_task_id": "material-test", "workflow_id": "workflow-test",
                    "canvas_id": "canvas-test", "task_status": "ACCEPTED",
                    "task_version": 3, "submitted_asset_id": None,
                    "node_jobs": [{"node_id": "video_SHOT_001", "job_id": "job-1",
                                   "job_status": "succeeded"}],
                    "generation_assets": [{"node_id": "video_SHOT_001", "job_id": "job-1",
                                           "asset_id": "asset-1", "asset_kind": "video"}]}
        manifest = {"contract": "aigc.task.assets.list/1", "status": "found",
                    "material_task_id": "material-test", "assets": [{
                        "asset_id": "asset-1", "node_id": "video_SHOT_001", "job_id": "job-1",
                        "kind": "video", "name": "SHOT_001.mp4", "mime_type": "video/mp4",
                        "size_bytes": 100, "sha256": "a" * 64,
                    }]}
        state = json.loads(source.read_text(encoding="utf-8"))
        shot_ids = [shot["shot_id"] for shot in shots["shots"]]
        key = self.module._asset_handoff_module().build_video_plan(
            state["aigc_workflow"], snapshot, manifest, shot_ids)["idempotency_key"]
        card_id = "interaction-" + "a" * 32
        state["aigc_localize_task"] = {"task_id": "localize-test",
                                       "key": key + "-retry-1", "base_key": key,
                                       "retry_index": 1}
        state["pending_cards"]["interaction"] = {
            "interaction_id": card_id, "interaction_revision": 3_000_001,
            "task_key": "postproduction-next-step", "local_task_id": "localize-test",
            "plan_version": "2", "option_ids": ["compose_all", "compose_custom",
                                               "review_order", "continue_generation", "hold"],
        }
        source.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        receipt, read = submitted_card_fixture(
            self.request, card_id=card_id, task_key="postproduction-next-step",
            revision=3_000_001, option_id="review_order", option_text="核对片段顺序",
        )

        class ReviewHost(SubmittedCardHost):
            async def call(self, name, payload):
                if name in {"aigc.task.snapshot/1", "aigc.task.assets.list/1"}:
                    self.calls.append((name, payload))
                    return snapshot if name == "aigc.task.snapshot/1" else manifest
                if name == "local.task.read/1":
                    self.calls.append((name, payload))
                    return {"contract": "local.task.receipt/1", "status": "not_found"}
                return await super().call(name, payload)

        host = ReviewHost([{"text": "unused"}], receipt, read)
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        reply = next(payload["message"]["content"] for name, payload in host.calls
                     if name == "runtime.complete")
        self.assertIn("1. SHOT_001.mp4", reply)
        self.assertIn("原下载计划的片段顺序", reply)
        self.assertIn("已按原分镜顺序排列", reply)
        self.assertIn("实际本地文件将在拼接前绑定核验", reply)
        self.assertNotIn("下载完成", reply)
        self.assertNotIn("local.task.read/1", [name for name, _ in host.calls])
        self.assertNotIn("aigc.task.assets.localize/1", [name for name, _ in host.calls])
        self.assertNotIn("local.task.start/1", [name for name, _ in host.calls])

    def test_failed_order_review_does_not_trap_submitted_card(self):
        source, _ = self._seed_aigc_progress()
        state = json.loads(source.read_text(encoding="utf-8"))
        card_id = "interaction-" + "a" * 32
        state["aigc_localize_task"] = {
            "task_id": "localize-test", "key": "same-key",
            "slots": ["clip_01", "clip_02"],
        }
        state["pending_cards"]["interaction"] = {
            "interaction_id": card_id, "interaction_revision": 3_000_001,
            "task_key": "postproduction-next-step", "local_task_id": "localize-test",
            "plan_version": "2", "option_ids": ["review_order", "hold"],
        }
        source.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        receipt, read = submitted_card_fixture(
            self.request, card_id=card_id, task_key="postproduction-next-step",
            revision=3_000_001, option_id="review_order", option_text="核对片段顺序",
        )
        host = SubmittedCardHost([{"text": "unused"}], receipt, read)

        asyncio.run(self.module.create_runtime().handle(self.request, host))

        staged_file = next(self.request.transaction_root.glob("work-*.json"))
        staged = json.loads(staged_file.read_text(encoding="utf-8"))
        self.assertNotIn("interaction", staged["pending_cards"])
        self.assertIn("event:event-current", staged["processed_interactions"])
        self.assertNotIn("local.task.start/1", [name for name, _ in host.calls])
        shutil.copyfile(staged_file, source)
        staged_file.unlink()
        self.request.normalized_input = {"messages": [{"role": "user", "content":
            "继续当前剧本的后期，重新核对现有视频顺序。"}]}

        retry = Host()
        asyncio.run(self.module.create_runtime().handle(self.request, retry))

        created = next(payload["request"] for name, payload in retry.calls
                       if name == "interaction.card.create/1")
        self.assertEqual(created["task_key"], "postproduction-next-step")
        self.assertNotIn("aigc.task.assets.localize/1", [name for name, _ in retry.calls])

    def test_postproduction_card_binds_then_starts_two_existing_clips(self):
        identity = {"installation_id": self.request.installation_id,
                    "user_id": self.request.user_id, "session_id": self.request.session_id}
        workflow = self.module._workflow_module()
        state = workflow.new_state(identity)
        card_id = "interaction-" + "a" * 32
        state["aigc_localize_task"] = {"task_id": "source-task", "key": "localize-key",
                                       "slots": ["clip_01", "clip_02", "clip_03"]}
        state["pending_cards"]["interaction"] = {
            "interaction_id": card_id, "interaction_revision": 3_000_001,
            "task_key": "postproduction-next-step", "local_task_id": "source-task",
            "plan_version": "2", "option_ids": ["compose_first_two", "compose_all",
                                               "compose_custom", "review_order",
                                               "continue_generation", "hold"],
        }
        source = self.module._state_location(self.request.state_root, identity)
        source.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        receipt, read = submitted_card_fixture(
            self.request, card_id=card_id, task_key="postproduction-next-step",
            revision=3_000_001, option_id="compose_first_two",
            option_text="先拼接前两段视频")

        class ComposeHost(SubmittedCardHost):
            async def call(self, name, payload):
                if name == "local.runtime.prepare/1":
                    self.calls.append((name, payload))
                    return {"contract": name, "status": "ready",
                            "capability_id": payload["capability_id"],
                            "package_id": payload["capability_id"],
                            "package_version": "0.1.0", "min_runner_version": "1.3.0",
                            "device_id": "device-1", "runner_version": "1.4.10",
                            "user_action": "none"}
                if name == "local.task.outputs.bind/1":
                    self.calls.append((name, payload))
                    return {"contract": name, "status": "bound", "expires_at": 1_800_000_000,
                            "files": [{"slot": slot, "order": order, "file": {
                                "local_file_ref": "lfr_" + str(order) * 32,
                                "display_name": slot + ".mp4", "mime_type": "video/mp4",
                                "size_bytes": 100, "device_id": "device-1",
                                "last_modified_ms": 1,
                            }} for order, slot in enumerate(payload["slots"])]}
                if name == "local.task.start/1":
                    self.calls.append((name, payload))
                    return {"contract": "local.task.receipt/1", "task_id": "compose-task",
                            "capability_id": payload["capability_id"],
                            "idempotency_key": payload["idempotency_key"],
                            "status": "queued", "error_code": None,
                            "artifact_ids": [], "result_sha256": None}
                return await super().call(name, payload)

        host = ComposeHost([{"text": "unused"}], receipt, read)
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        names = [name for name, _ in host.calls]
        self.assertIn("local", host.stage_calls)
        self.assertLess(names.index("local.task.outputs.bind/1"),
                        names.index("local.runtime.prepare/1"))
        self.assertLess(names.index("local.runtime.prepare/1"),
                        names.index("local.task.start/1"))
        self.assertNotIn("aigc.task.assets.localize/1", names)
        start = next(payload for name, payload in host.calls if name == "local.task.start/1")
        self.assertEqual(start["capability_id"], "dclaw.ffmpeg.task.plan")
        self.assertEqual(start["input"]["clips"], [
            {"slot": "clip_01"},
            {"slot": "clip_02"},
        ])
        staged = json.loads(next(self.request.transaction_root.glob("work-*.json")).read_text(encoding="utf-8"))
        self.assertEqual(staged["local_compose_task"]["task_id"], "compose-task")
        self.assertNotIn("local_file_ref", json.dumps(staged))

    def test_old_postproduction_card_does_not_change_its_trimmed_meaning(self):
        identity = {"installation_id": self.request.installation_id,
                    "user_id": self.request.user_id, "session_id": self.request.session_id}
        state = self.module._workflow_module().new_state(identity)
        card_id = "interaction-" + "a" * 32
        state["aigc_localize_task"] = {"task_id": "source-task", "key": "localize-key",
                                       "slots": ["clip_01", "clip_02"]}
        state["pending_cards"]["interaction"] = {
            "interaction_id": card_id, "interaction_revision": 3_000_001,
            "task_key": "postproduction-next-step", "local_task_id": "source-task",
        }
        source = self.module._state_location(self.request.state_root, identity)
        source.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        receipt, read = submitted_card_fixture(
            self.request, card_id=card_id, task_key="postproduction-next-step",
            revision=3_000_001, option_id="compose_first_two",
            option_text="前两段各取前0.8秒拼接测试")
        host = SubmittedCardHost([{"text": "unused"}], receipt, read)
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertNotIn("local.task.outputs.bind/1", [name for name, _ in host.calls])
        self.assertNotIn("local.task.start/1", [name for name, _ in host.calls])

    def test_postproduction_supplement_can_reorder_and_preserve_audio(self):
        class PlanHost:
            async def call(self, name, payload):
                if name == "capability.stage.enter/1":
                    return stage_fixture(payload["stage"])
                self.name = name
                self.payload = payload
                return {"text": json.dumps({
                    "clips": [{"slot": "clip_02"}, {"slot": "clip_01"}],
                    "audio_policy": "preserve",
                })}

        host = PlanHost()
        selected, clips, audio, output = asyncio.run(self.module._postproduction_plan(
            host, "compose_custom", "先第2段再第1段，保留原音",
            ["clip_01", "clip_02", "clip_03"]))
        self.assertEqual(host.name, "agent.execute")
        self.assertEqual(selected, ["clip_02", "clip_01"])
        self.assertEqual(clips, [{"slot": "clip_02"}, {"slot": "clip_01"}])
        self.assertEqual(audio, "preserve")
        self.assertEqual(output, {"width": 1280, "height": 720, "fps": 25})

    def test_postproduction_audio_follows_selected_choice(self):
        for choice, expected in (("compose_all_preserve", "preserve"),
                                 ("compose_all_mute", "mute"),
                                 ("compose_first_two_preserve", "preserve"),
                                 ("compose_first_two_mute", "mute")):
            with self.subTest(choice=choice):
                selected, clips, audio, output = asyncio.run(self.module._postproduction_plan(
                    Host(), choice, "", ["clip_01", "clip_02", "clip_03"]))
                self.assertEqual(selected, [item["slot"] for item in clips])
                self.assertEqual(audio, expected)
                self.assertEqual(output, {"width": 1280, "height": 720, "fps": 25})
                self.assertEqual(len(clips), 2 if "first_two" in choice else 3)

    def test_postproduction_export_settings_follow_supplement(self):
        class PlanHost:
            async def call(self, name, payload):
                if name == "capability.stage.enter/1":
                    return stage_fixture(payload["stage"])
                return {"text": json.dumps({
                    "clips": [{"slot": "clip_01"}, {"slot": "clip_02"}],
                    "audio_policy": "preserve",
                })}

        _, _, audio, output = asyncio.run(self.module._postproduction_plan(
            PlanHost(), "compose_all_preserve", "保留原音，导出 1080×1920，30fps",
            ["clip_01", "clip_02"]))
        self.assertEqual(audio, "preserve")
        self.assertEqual(output, {"width": 1080, "height": 1920, "fps": 30})

    def test_postproduction_does_not_guess_ambiguous_output(self):
        with self.assertRaises(self.module.CandidateError) as captured:
            asyncio.run(self.module._postproduction_plan(
                Host(), "compose_all_mute", "改成竖屏",
                ["clip_01", "clip_02"]))
        self.assertEqual(captured.exception.category, "postproduction_output_missing")

    def test_postproduction_custom_requires_customer_audio_choice(self):
        with self.assertRaises(self.module.CandidateError) as captured:
            asyncio.run(self.module._postproduction_plan(
                Host(), "compose_custom", "按顺序完整拼接",
                ["clip_01", "clip_02"]))
        self.assertEqual(captured.exception.category, "postproduction_audio_missing")

    def test_postproduction_audio_supplement_cannot_conflict_with_card(self):
        with self.assertRaises(self.module.CandidateError) as captured:
            asyncio.run(self.module._postproduction_plan(
                Host(), "compose_all_preserve", "改成静音",
                ["clip_01", "clip_02"]))
        self.assertEqual(captured.exception.category, "postproduction_audio_conflict")

    def test_workflow_instruction_does_not_force_silent_or_visual_defaults(self):
        class WorkflowHost:
            async def call(self, name, payload):
                if name == "capability.stage.enter/1":
                    return stage_fixture(payload["stage"])
                self.name = name
                self.payload = payload
                return {"text": ""}

        host = WorkflowHost()
        asyncio.run(self.module._prepare_image_workflow(
            host, "{}", "制作当前分镜", card_trigger=True,
            shot_ids=["shot-1"], identity={"user_id": "user-test",
                                               "session_id": "session-test",
                                               "installation_id": "installation-test"},
            content_revision=1))
        self.assertEqual(host.name, "agent.execute")
        instruction = host.payload["instruction"]
        self.assertNotIn("关闭生成音频", instruction)
        self.assertNotIn("画幅优先 9:16", instruction)
        self.assertIn("已确认分镜", instruction)

    def test_postproduction_supplement_does_not_silently_drop_voiceover(self):
        with self.assertRaises(self.module.CandidateError):
            asyncio.run(self.module._postproduction_plan(
                Host(), "compose_custom", "拼接后加旁白配音",
                ["clip_01", "clip_02"]))

    def test_postproduction_preparing_resumes_without_reselecting_or_redownloading(self):
        identity = {"installation_id": self.request.installation_id,
                    "user_id": self.request.user_id, "session_id": self.request.session_id}
        state = self.module._workflow_module().new_state(identity)
        card_id = "interaction-" + "a" * 32
        state["aigc_localize_task"] = {"task_id": "source-task", "key": "localize-key",
                                       "slots": ["clip_01", "clip_02"]}
        state["pending_cards"]["interaction"] = {
            "interaction_id": card_id, "interaction_revision": 3_000_001,
            "task_key": "postproduction-next-step", "local_task_id": "source-task",
            "plan_version": "2", "option_ids": ["compose_first_two", "compose_all",
                                               "compose_custom", "review_order",
                                               "continue_generation", "hold"],
        }
        source = self.module._state_location(self.request.state_root, identity)
        source.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        receipt, read = submitted_card_fixture(
            self.request, card_id=card_id, task_key="postproduction-next-step",
            revision=3_000_001, option_id="compose_first_two",
            option_text="先拼接前两段视频")

        class PreparingHost(SubmittedCardHost):
            async def call(self, name, payload):
                if name == "local.task.outputs.bind/1":
                    self.calls.append((name, payload))
                    return {"contract": name, "status": "bound", "expires_at": 1_800_000_000,
                            "files": [{"slot": slot, "order": order, "file": {
                                "local_file_ref": "lfr_" + str(order) * 32,
                                "display_name": slot + ".mp4", "mime_type": "video/mp4",
                                "size_bytes": 100, "device_id": "device-1",
                                "last_modified_ms": 1,
                            }} for order, slot in enumerate(payload["slots"])]}
                if name == "local.runtime.prepare/1":
                    self.calls.append((name, payload))
                    return {"contract": name, "status": "preparing",
                            "capability_id": payload["capability_id"],
                            "package_id": payload["capability_id"],
                            "package_version": "0.1.0", "min_runner_version": "1.3.0",
                            "device_id": "device-1", "runner_version": "1.4.10",
                            "user_action": "wait"}
                return await super().call(name, payload)

        first = PreparingHost([{"text": "unused"}], receipt, read)
        asyncio.run(self.module.create_runtime().handle(self.request, first))
        first_names = [name for name, _ in first.calls]
        self.assertIn("local.runtime.prepare/1", first_names)
        self.assertIn("local.task.outputs.bind/1", first_names)
        self.assertNotIn("local.task.start/1", first_names)
        staged_path = next(self.request.transaction_root.glob("work-*.json"))
        staged = json.loads(staged_path.read_text(encoding="utf-8"))
        self.assertEqual(staged["local_compose_pending"]["slots"], ["clip_01", "clip_02"])
        self.assertNotIn("interaction", staged["pending_cards"])
        shutil.copyfile(staged_path, source)
        self.request.normalized_input = {"messages": [
            {"role": "user", "content": "继续处理刚才选好的视频"}]}

        class ReadyHost(Host):
            async def call(self, name, payload):
                if name == "local.runtime.prepare/1":
                    self.calls.append((name, payload))
                    return {"contract": name, "status": "ready",
                            "capability_id": payload["capability_id"],
                            "package_id": payload["capability_id"],
                            "package_version": "0.1.0", "min_runner_version": "1.3.0",
                            "device_id": "device-1", "runner_version": "1.4.10",
                            "user_action": "none"}
                if name == "local.task.outputs.bind/1":
                    self.calls.append((name, payload))
                    return {"contract": name, "status": "bound", "expires_at": 1_800_000_000,
                            "files": [{"slot": slot, "order": order, "file": {
                                "local_file_ref": "lfr_" + str(order) * 32,
                                "display_name": slot + ".mp4", "mime_type": "video/mp4",
                                "size_bytes": 100, "device_id": "device-1",
                                "last_modified_ms": 1,
                            }} for order, slot in enumerate(payload["slots"])]}
                if name == "local.task.start/1":
                    self.calls.append((name, payload))
                    return {"contract": "local.task.receipt/1", "task_id": "compose-task",
                            "capability_id": payload["capability_id"],
                            "idempotency_key": payload["idempotency_key"],
                            "status": "queued", "error_code": None,
                            "artifact_ids": [], "result_sha256": None}
                return await super().call(name, payload)

        second = ReadyHost()
        asyncio.run(self.module.create_runtime().handle(self.request, second))
        names = [name for name, _ in second.calls]
        self.assertLess(names.index("local.task.outputs.bind/1"),
                        names.index("local.runtime.prepare/1"))
        self.assertLess(names.index("local.runtime.prepare/1"),
                        names.index("local.task.start/1"))
        self.assertNotIn("aigc.task.assets.localize/1", names)
        final = json.loads(next(self.request.transaction_root.glob("work-*.json")).read_text(encoding="utf-8"))
        self.assertNotIn("local_compose_pending", final)
        self.assertEqual(final["local_compose_task"]["task_id"], "compose-task")
        self.assertNotIn("local_file_ref", json.dumps(final))

    def test_explicit_existing_download_request_offers_compose_card(self):
        source, _ = self._seed_aigc_progress()
        state = json.loads(source.read_text(encoding="utf-8"))
        state["aigc_localize_task"] = {"task_id": "source-task", "key": "localize-key",
                                       "slots": ["clip_01", "clip_02"]}
        source.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        self.request.normalized_input = {"messages": [{"role": "user", "content":
            "继续处理当前作品已有的视频，先准备本地助手的视频合成能力；准备就绪后，"
            "用现有素材选择两段进行拼接。不要重新生成或下载素材。"}]}
        revision_material = json.dumps(
            ["source-task", len(state["processed_interactions"])],
            separators=(",", ":")).encode("utf-8")
        revision = 3_000_000 + int(hashlib.sha256(revision_material).hexdigest()[:8], 16)
        receipt = {"contract": "interaction.card.receipt/1", "action": "created",
                   "event_id": "event-compose-card", "interaction_id": "interaction-" + "e" * 32,
                   "installation_id": self.request.installation_id,
                   "conversation_id": self.request.session_id,
                   "task_key": "postproduction-next-step", "interaction_revision": revision,
                   "version": 1, "status": "PENDING", "answer_sha256": None}
        host = CreatedCardHost([{"text": "unused"}], receipt)
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        names = [name for name, _ in host.calls]
        created = next(payload["request"] for name, payload in host.calls
                       if name == "interaction.card.create/1")
        self.assertEqual([item["id"] for item in created["card"]["options"][:2]],
                         ["compose_first_two_preserve", "compose_first_two_mute"])
        self.assertNotIn("aigc.task.assets.localize/1", names)
        self.assertNotIn("local.task.read/1", names)
        self.assertNotIn("local.task.start/1", names)

    def test_active_production_needs_trusted_exit_before_new_script(self):
        source, _ = self._seed_aigc_progress()
        self.request.normalized_input = {"messages": [
            {"role": "user", "content": "再来一个新剧本"},
        ]}
        host = Host()
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertEqual([name for name, _ in host.calls].count("agent.execute"), 1)
        created = next(payload for name, payload in host.calls
                       if name == "interaction.card.create/1")
        self.assertEqual(created["request"]["task_key"], "production-exit")
        self.assertEqual(created["request"]["card"]["title"], "是否结束当前剧本制作")
        self.assertEqual([item["text"] for item in created["request"]["card"]["options"]],
                         ["继续当前剧本制作", "结束当前剧本，另开剧本"])
        staged_path = next(self.request.transaction_root.glob("work-*.json"))
        staged = json.loads(staged_path.read_text(encoding="utf-8"))
        self.assertEqual(len(staged["revisions"]["script"]), 1)
        self.assertNotIn("production_closed", staged)

        shutil.copyfile(staged_path, source)
        receipt, read = submitted_card_fixture(
            self.request, card_id=staged["pending_cards"]["interaction"]["interaction_id"],
            task_key="production-exit", revision=created["request"]["interaction_revision"],
            option_id="exit", option_text="结束并另开任务",
        )
        click = SubmittedCardHost([{"text": "unused"}], receipt, read)
        asyncio.run(self.module.create_runtime().handle(self.request, click))
        closed = json.loads(staged_path.read_text(encoding="utf-8"))
        self.assertEqual(closed["production_closed"]["material_task_id"], "material-test")
        self.assertEqual(len(closed["revisions"]["script"]), 1)
        self.assertNotIn("agent.execute", [name for name, _ in click.calls])

        shutil.copyfile(staged_path, source)
        self.request.normalized_input = {"messages": [
            {"role": "user", "content": "再写一份新剧本"},
        ]}
        later = Host()
        asyncio.run(self.module.create_runtime().handle(self.request, later))
        self.assertNotIn("agent.execute", [name for name, _ in later.calls])
        self.assertNotIn("interaction.card.create/1", [name for name, _ in later.calls])

    def test_negative_new_script_request_opens_postproduction_card(self):
        source, _ = self._seed_aigc_progress()
        state = json.loads(source.read_text(encoding="utf-8"))
        state["aigc_localize_task"] = {
            "task_id": "localize-test", "key": "same-key",
            "slots": ["clip_01", "clip_02"],
        }
        source.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        self.request.normalized_input = {"messages": [{"role": "user", "content":
            "继续当前作品的后期制作。使用本地助手已下载的原视频，先把前两段按原顺序完整拼接，"
            "不裁剪。请给我新的后期确认卡；不要新建剧本或画布，也不要重新生成、下载视频。"}]}
        host = Host()
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        created = next(payload["request"] for name, payload in host.calls
                       if name == "interaction.card.create/1")
        self.assertEqual(created["task_key"], "postproduction-next-step")
        self.assertEqual(created["card"]["options"][0]["id"], "compose_first_two_preserve")
        self.assertIn("结束本轮后期选择，保留当前剧本与素材",
                      [item["text"] for item in created["card"]["options"]])

    def test_postproduction_replaces_unreadable_old_installation_card(self):
        source, _ = self._seed_aigc_progress()
        state = json.loads(source.read_text(encoding="utf-8"))
        old_id = "interaction-" + "a" * 32
        state["aigc_localize_task"] = {
            "task_id": "localize-test", "key": "same-key",
            "slots": ["clip_01", "clip_02"],
        }
        state["pending_cards"]["interaction"] = {
            "interaction_id": old_id, "interaction_revision": 1_500_001,
            "task_key": "production-exit", "material_task_id": "material-test",
        }
        source.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        self.request.normalized_input = {"messages": [{"role": "user", "content":
            "使用已下载的前两段原视频，按原顺序完整拼接，静音。"}]}

        class OldInstallationHost(Host):
            async def call(self, name, payload):
                if name == "interaction.card.read/1" and payload["interaction_id"] == old_id:
                    self.calls.append((name, payload))
                    return {"contract": name, "result": "not_found"}
                return await super().call(name, payload)

        host = OldInstallationHost()
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        created = next(payload["request"] for name, payload in host.calls
                       if name == "interaction.card.create/1")
        self.assertEqual(created["task_key"], "postproduction-next-step")
        self.assertEqual(created["card"]["options"][0]["id"], "compose_first_two_preserve")
        self.assertNotIn("local.task.read/1", [name for name, _ in host.calls])

    def test_postproduction_resumes_after_submitted_card_from_previous_installation(self):
        source, _ = self._seed_aigc_progress()
        state = json.loads(source.read_text(encoding="utf-8"))
        old_id = "interaction-" + "a" * 32
        state["aigc_localize_task"] = {
            "task_id": "localize-test", "key": "same-key",
            "slots": ["clip_01", "clip_02"],
        }
        state["pending_cards"]["interaction"] = {
            "interaction_id": old_id, "interaction_revision": 3_000_001,
            "task_key": "postproduction-next-step", "local_task_id": "localize-test",
            "plan_version": "2", "option_ids": ["review_order", "hold"],
        }
        source.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        self.request.normalized_input = {"messages": [{"role": "user", "content":
            "继续当前剧本的后期，核对现有视频的顺序。"}]}
        receipt, _ = submitted_card_fixture(
            self.request, card_id=old_id, task_key="postproduction-next-step",
            revision=3_000_001, option_id="review_order", option_text="核对片段顺序",
        )
        receipt["installation_id"] = "previous-installation"
        host = SubmittedCardHost([{"text": "unused"}], receipt)

        asyncio.run(self.module.create_runtime().handle(self.request, host))

        created = next(payload["request"] for name, payload in host.calls
                       if name == "interaction.card.create/1")
        self.assertEqual(created["task_key"], "postproduction-next-step")
        names = [name for name, _ in host.calls]
        self.assertNotIn("local.task.read/1", names)
        self.assertNotIn("local.task.start/1", names)
        self.assertNotIn("aigc.task.assets.localize/1", names)
        staged = json.loads(next(self.request.transaction_root.glob("work-*.json"))
                            .read_text(encoding="utf-8"))
        self.assertEqual(staged["aigc_localize_task"]["task_id"], "localize-test")
        self.assertEqual(staged["pending_cards"]["interaction"]["interaction_id"],
                         "interaction-" + "e" * 32)

    def test_postproduction_continues_after_verified_submitted_stay_card(self):
        source, _ = self._seed_aigc_progress()
        state = json.loads(source.read_text(encoding="utf-8"))
        old_id = "interaction-" + "b" * 32
        state["aigc_localize_task"] = {
            "task_id": "localize-test", "key": "same-key",
            "slots": ["clip_01", "clip_02"],
        }
        state["pending_cards"]["interaction"] = {
            "interaction_id": old_id, "interaction_revision": 1_500_001,
            "task_key": "production-exit", "material_task_id": "material-test",
        }
        source.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        self.request.normalized_input = {"messages": [{"role": "user", "content":
            "使用已下载的前两段原视频，按原顺序完整拼接，静音。"}]}
        _, old_read = submitted_card_fixture(
            self.request, card_id=old_id, task_key="production-exit",
            revision=1_500_001, option_id="stay", option_text="继续当前作品",
        )

        class SubmittedStayHost(Host):
            async def call(self, name, payload):
                if name == "interaction.card.read/1" and payload["interaction_id"] == old_id:
                    self.calls.append((name, payload))
                    return old_read
                return await super().call(name, payload)

        host = SubmittedStayHost()
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        created = next(payload["request"] for name, payload in host.calls
                       if name == "interaction.card.create/1")
        self.assertEqual(created["task_key"], "postproduction-next-step")
        staged = json.loads(next(self.request.transaction_root.glob("work-*.json"))
                            .read_text(encoding="utf-8"))
        self.assertNotIn("production_closed", staged)
        self.assertIn("event:event-current", staged["processed_interactions"])

    def test_postproduction_does_not_skip_current_pending_exit_card(self):
        source, _ = self._seed_aigc_progress()
        state = json.loads(source.read_text(encoding="utf-8"))
        old_id = "interaction-" + "c" * 32
        state["aigc_localize_task"] = {
            "task_id": "localize-test", "key": "same-key",
            "slots": ["clip_01", "clip_02"],
        }
        state["pending_cards"]["interaction"] = {
            "interaction_id": old_id, "interaction_revision": 1_500_001,
            "task_key": "production-exit", "material_task_id": "material-test",
        }
        source.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        self.request.normalized_input = {"messages": [{"role": "user", "content":
            "使用已下载的前两段原视频，按原顺序完整拼接，静音。"}]}
        old_read = pending_card_fixture({
            "interaction_id": old_id, "task_key": "production-exit",
            "interaction_revision": 1_500_001, "version": 1,
        }, "single_select")

        class PendingExitHost(Host):
            async def call(self, name, payload):
                if name == "interaction.card.read/1" and payload["interaction_id"] == old_id:
                    self.calls.append((name, payload))
                    return old_read
                return await super().call(name, payload)

        host = PendingExitHost()
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertNotIn("interaction.card.create/1", [name for name, _ in host.calls])

    def test_postproduction_does_not_replace_pending_card_for_other_download(self):
        source, _ = self._seed_aigc_progress()
        state = json.loads(source.read_text(encoding="utf-8"))
        old_id = "interaction-" + "d" * 32
        state["aigc_localize_task"] = {
            "task_id": "localize-test", "key": "same-key",
            "slots": ["clip_01", "clip_02"],
        }
        state["pending_cards"]["interaction"] = {
            "interaction_id": old_id, "interaction_revision": 1_500_001,
            "task_key": "postproduction-next-step", "material_task_id": "material-test",
            "local_task_id": "another-download", "plan_version": "2",
        }
        source.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        self.request.normalized_input = {"messages": [{"role": "user", "content":
            "继续当前剧本的后期，使用已下载的前两段完整拼接。"}]}
        old_read = pending_card_fixture({
            "interaction_id": old_id, "task_key": "postproduction-next-step",
            "interaction_revision": 1_500_001, "version": 1,
        }, "single_select")

        class OtherDownloadHost(Host):
            async def call(self, name, payload):
                if name == "interaction.card.read/1" and payload["interaction_id"] == old_id:
                    self.calls.append((name, payload))
                    return old_read
                return await super().call(name, payload)

        host = OtherDownloadHost()
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertNotIn("interaction.card.create/1", [name for name, _ in host.calls])
        self.assertNotIn("local.task.start/1", [name for name, _ in host.calls])

    def test_unbound_old_receipt_does_not_block_explicit_postproduction(self):
        source, _ = self._seed_aigc_progress()
        state = json.loads(source.read_text(encoding="utf-8"))
        state["aigc_localize_task"] = {
            "task_id": "localize-test", "key": "same-key",
            "slots": ["clip_01", "clip_02"],
        }
        source.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        self.request.normalized_input = {"messages": [{"role": "user", "content":
            "然后，重新发起后期制作任务，使用已下载的前两段视频。"}]}
        receipt, _ = submitted_card_fixture(
            self.request, card_id="interaction-" + "a" * 32,
            task_key="production-exit", revision=1_500_001,
            option_id="stay", option_text="继续当前作品",
        )
        host = SubmittedCardHost([{"text": "unused"}], receipt)
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        created = next(payload["request"] for name, payload in host.calls
                       if name == "interaction.card.create/1")
        self.assertEqual(created["task_key"], "postproduction-next-step")
        self.assertEqual([name for name, _ in host.calls].count("interaction.card.read/1"), 1)
        self.assertNotIn("local.task.read/1", [name for name, _ in host.calls])

    def test_bound_old_creative_receipt_does_not_block_explicit_postproduction(self):
        source, _ = self._seed_aigc_progress()
        state = json.loads(source.read_text(encoding="utf-8"))
        old_id = "interaction-" + "b" * 32
        state["aigc_localize_task"] = {
            "task_id": "localize-test", "key": "same-key",
            "slots": ["clip_01", "clip_02"],
        }
        state["pending_cards"]["script"] = {
            "interaction_id": old_id, "interaction_revision": 1,
            "task_key": "script-approval", "version": "v1",
        }
        source.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        self.request.normalized_input = {"messages": [{"role": "user", "content":
            "继续当前剧本的后期制作，把已下载前两段完整拼接。"}]}
        receipt, _ = submitted_card_fixture(
            self.request, card_id=old_id, task_key="script-approval",
            revision=1, option_id="confirm", option_text="确认旧剧本",
        )
        host = SubmittedCardHost([{"text": "unused"}], receipt)
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        created = next(payload["request"] for name, payload in host.calls
                       if name == "interaction.card.create/1")
        self.assertEqual(created["task_key"], "postproduction-next-step")
        self.assertFalse(any(name == "interaction.card.read/1" and
                             payload["interaction_id"] == old_id
                             for name, payload in host.calls))
        staged = json.loads(next(self.request.transaction_root.glob("work-*.json"))
                            .read_text(encoding="utf-8"))
        self.assertIn("event:event-current", staged["processed_interactions"])

    def test_bound_old_exit_receipt_does_not_block_explicit_postproduction(self):
        source, _ = self._seed_aigc_progress()
        state = json.loads(source.read_text(encoding="utf-8"))
        old_id = "interaction-" + "c" * 32
        state["aigc_localize_task"] = {
            "task_id": "localize-test", "key": "same-key",
            "slots": ["clip_01", "clip_02"],
        }
        state["pending_cards"]["interaction"] = {
            "interaction_id": old_id, "interaction_revision": 1_500_001,
            "task_key": "production-exit", "material_task_id": "material-test",
        }
        source.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        self.request.normalized_input = {"messages": [{"role": "user", "content":
            "继续《焕新小馆》当前剧本的后期制作。使用本地助手已下载的前两段原视频，"
            "按现有顺序完整拼接，静音，不裁剪。请先给我本次后期选择卡；"
            "不要新建剧本或画布，也不要重新生成或下载素材。"}]}
        self.assertEqual(self.module._production_request_action(
            self.request.normalized_input["messages"][0]["content"]), "resume")
        receipt, _ = submitted_card_fixture(
            self.request, card_id=old_id, task_key="production-exit",
            revision=1_500_001, option_id="stay", option_text="继续当前作品",
        )
        host = SubmittedCardHost([{"text": "unused"}], receipt)
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        created = next(payload["request"] for name, payload in host.calls
                       if name == "interaction.card.create/1")
        self.assertEqual(created["task_key"], "postproduction-next-step")
        self.assertFalse(any(name == "interaction.card.read/1" and
                             payload["interaction_id"] == old_id
                             for name, payload in host.calls))

    def test_new_script_request_still_requires_production_exit(self):
        self.assertEqual(self.module._production_request_action("再来一个新剧本"), "exit")
        self.assertEqual(self.module._production_request_action("重新发起后期制作任务"), "resume")

    def test_unreadable_bound_old_receipt_allows_explicit_postproduction(self):
        source, _ = self._seed_aigc_progress()
        state = json.loads(source.read_text(encoding="utf-8"))
        old_id = "interaction-" + "b" * 32
        state["aigc_localize_task"] = {
            "task_id": "localize-test", "key": "same-key",
            "slots": ["clip_01", "clip_02"],
        }
        state["pending_cards"]["interaction"] = {
            "interaction_id": old_id, "interaction_revision": 1_500_001,
            "task_key": "production-exit", "material_task_id": "material-test",
        }
        source.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        self.request.normalized_input = {"messages": [{"role": "user", "content":
            "继续当前剧本的后期，把已下载前两段完整拼接。"}]}
        receipt, _ = submitted_card_fixture(
            self.request, card_id=old_id, task_key="production-exit",
            revision=1_500_001, option_id="stay", option_text="继续当前作品",
        )
        host = SubmittedCardHost([{"text": "unused"}], receipt)
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        created = next(payload["request"] for name, payload in host.calls
                       if name == "interaction.card.create/1")
        self.assertEqual(created["task_key"], "postproduction-next-step")
        self.assertEqual([name for name, _ in host.calls].count("interaction.card.read/1"), 1)

    def test_ending_postproduction_keeps_script_and_existing_local_task(self):
        source, _ = self._seed_aigc_progress()
        state = json.loads(source.read_text(encoding="utf-8"))
        state["local_compose_pending"] = {"source_task_id": "source-task"}
        state["local_compose_task"] = {"task_id": "compose-task"}
        source.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        self.request.normalized_input = {"messages": [{"role": "user", "content":
            "结束当前后期任务，剧本和素材保留，之后再做一版后期。"}]}
        host = Host()
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertNotIn("interaction.card.create/1", [name for name, _ in host.calls])
        staged = json.loads(next(self.request.transaction_root.glob("work-*.json"))
                            .read_text(encoding="utf-8"))
        self.assertNotIn("production_closed", staged)
        self.assertNotIn("local_compose_pending", staged)
        self.assertEqual(staged["local_compose_task"]["task_id"], "compose-task")

    def _create_existing_video_script_card(self, *, pending_task_key=None):
        source, _ = self._seed_aigc_progress()
        workflow = self.module._workflow_module()
        state = json.loads(source.read_text(encoding="utf-8"))
        state, _ = workflow.propose(state, "script", "另一份候选剧本")
        state["aigc_workflow"]["storyboard_version"] = "v1"
        if pending_task_key:
            state["pending_cards"]["interaction"] = {
                "task_key": pending_task_key, "interaction_revision": 1_500_000,
                "interaction_id": "interaction-" + "a" * 32,
                "material_task_id": "material-test",
            }
        source.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        self.request.normalized_input = {"messages": [{"role": "user", "content":
            self.module.EXISTING_VIDEO_RECOVERY_COMMAND}]}
        progress = ({"task_version": 3}, {}, {"asset_ids": [f"asset-{index}" for index in range(1, 9)]})
        class ExistingTaskHost(Host):
            async def call(self, name, payload):
                if name == "aigc.task.binding.resolve/1":
                    self.calls.append((name, payload))
                    return {"contract": name, "status": "found",
                            "material_task_id": "material-test",
                            "source_installation_id": "installation-test",
                            "content_revision": 1, "task_status": "ACCEPTED"}
                if name == "aigc.task.snapshot/1":
                    self.calls.append((name, payload))
                    return {"contract": name, "status": "found",
                            "material_task_id": "material-test", "workflow_id": "workflow-test",
                            "canvas_id": "canvas-test", "task_status": "ACCEPTED",
                            "task_version": 3, "submitted_asset_id": None,
                            "node_jobs": [], "generation_assets": []}
                return await super().call(name, payload)

        host = ExistingTaskHost()
        with patch.object(self.module, "_read_video_progress", return_value=progress):
            asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertIn(("aigc.task.binding.resolve/1", {}), host.calls)
        created = next(payload for name, payload in host.calls
                       if name == "interaction.card.create/1")
        self.assertEqual(created["request"]["task_key"], "existing-video-script-select")
        options = created["request"]["card"]["options"]
        self.assertEqual([item["id"] for item in options],
                         ["script_v1", "script_v2", "hold"])
        self.assertIn("已有 8 段视频", options[0]["text"])
        self.assertIn("没有绑定", options[1]["text"])
        self.assertNotIn("production-exit", str(created))
        staged_files = list(self.request.transaction_root.glob("work-*.json"))
        self.assertTrue(staged_files, [(name, payload) for name, payload in host.calls
                                       if name in {"runtime.fail", "runtime.complete", "runtime.trace"}])
        staged = staged_files[0]
        shutil.copyfile(staged, source)
        return source, created, options, progress

    def test_recovery_command_supersedes_pending_cards(self):
        for task_key in ("production-exit", "script-revision-details"):
            with self.subTest(task_key=task_key):
                _, created, _, _ = self._create_existing_video_script_card(
                    pending_task_key=task_key)
                self.assertEqual(created["request"]["task_key"],
                                 "existing-video-script-select")
                staged = json.loads(next(self.request.transaction_root.glob("work-*.json"))
                                    .read_text(encoding="utf-8"))
                self.assertEqual(staged["pending_cards"]["interaction"]["task_key"],
                                 "existing-video-script-select")

    def test_recovery_command_selects_bound_script_and_localizes_existing_video(self):
        _, created, options, progress = self._create_existing_video_script_card()
        pending = json.loads(next(self.request.transaction_root.glob("work-*.json"))
                             .read_text(encoding="utf-8"))["pending_cards"]["interaction"]
        receipt, read = submitted_card_fixture(
            self.request, card_id=pending["interaction_id"],
            task_key="existing-video-script-select",
            revision=created["request"]["interaction_revision"],
            option_id="script_v1", option_text=options[0]["text"],
        )
        host = SubmittedCardHost([{"text": "unused"}], receipt, read)
        localize = AsyncMock(return_value=(
            {"reply": "素材下载已完成；剪辑尚未启动。", "stage": "storyboard",
             "status": "awaiting_user"}, True))
        with patch.object(self.module, "_read_video_progress", return_value=progress), \
                patch.object(self.module, "_localize_video_progress", localize):
            asyncio.run(self.module.create_runtime().handle(self.request, host))
        localize.assert_awaited_once()
        self.assertNotIn("aigc.workflow.create/1", [name for name, _ in host.calls])
        reply = next(payload["message"]["content"] for name, payload in host.calls
                     if name == "runtime.complete")
        self.assertIn("素材下载已完成", reply)

    def test_recovery_command_other_script_cannot_use_original_videos(self):
        _, created, options, _ = self._create_existing_video_script_card()
        pending = json.loads(next(self.request.transaction_root.glob("work-*.json"))
                             .read_text(encoding="utf-8"))["pending_cards"]["interaction"]
        receipt, read = submitted_card_fixture(
            self.request, card_id=pending["interaction_id"],
            task_key="existing-video-script-select",
            revision=created["request"]["interaction_revision"],
            option_id="script_v2", option_text=options[1]["text"],
        )
        host = SubmittedCardHost([{"text": "unused"}], receipt, read)
        localize = AsyncMock()
        with patch.object(self.module, "_localize_video_progress", localize):
            asyncio.run(self.module.create_runtime().handle(self.request, host))
        localize.assert_not_awaited()
        self.assertNotIn("aigc.task.assets.localize/1", [name for name, _ in host.calls])
        reply = next(payload["message"]["content"] for name, payload in host.calls
                     if name == "runtime.complete")
        self.assertIn("没有绑定原画布", reply)

    def test_ambiguous_script_request_resumes_existing_media_task(self):
        self._seed_aigc_progress()
        self.request.normalized_input = {"messages": [
            {"role": "user", "content": "帮我写个剧本"},
        ]}
        snapshot = {"task_status": "in_progress", "task_version": 3}
        available = {"asset_ids": ["asset-1"], "missing_shot_ids": [],
                     "order_verified": True, "snapshot_video_count": 1,
                     "manifest_video_count": 1, "manifest_asset_count": 1}
        host = Host()
        with patch.object(self.module, "_read_video_progress", return_value=(snapshot, {}, available)):
            asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertEqual([name for name, _ in host.calls].count("agent.execute"), 1)
        created = next(payload for name, payload in host.calls
                       if name == "interaction.card.create/1")
        self.assertEqual(created["request"]["task_key"], "aigc-next-step")

    def test_legacy_work_without_saved_binding_recovers_before_new_work(self):
        source, _ = self._seed_aigc_progress(binding=False)
        state = json.loads(source.read_text(encoding="utf-8"))
        state.pop("aigc_create_attempt")
        source.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        self.request.normalized_input = {"messages": [
            {"role": "user", "content": "做一个新剧本"},
        ]}
        binding = {"material_task_id": "material-test", "canvas_id": "canvas-test",
                   "storyboard_version": "v1", "content_revision": 1}
        recover = AsyncMock(return_value=(binding, None))
        host = Host()
        with patch.object(self.module, "_recover_aigc_binding", recover):
            asyncio.run(self.module.create_runtime().handle(self.request, host))
        recover.assert_awaited_once()
        staged = json.loads(next(self.request.transaction_root.glob("work-*.json"))
                            .read_text(encoding="utf-8"))
        self.assertEqual(staged["aigc_workflow"], binding)
        self.assertEqual(len(staged["revisions"]["script"]), 1)
        created = next(payload for name, payload in host.calls
                       if name == "interaction.card.create/1")
        self.assertEqual(created["request"]["task_key"], "production-exit")

    def test_aigc_completion_question_creates_choice_and_click_localizes_partial_video(self):
        source, shots = self._seed_aigc_progress()
        self.assertGreater(len(shots["shots"]), 1)
        snapshot = {"contract": "aigc.task.snapshot/1", "status": "found",
                    "material_task_id": "material-test", "workflow_id": "workflow-test",
                    "canvas_id": "canvas-test", "task_status": "in_progress",
                    "task_version": 3, "submitted_asset_id": None,
                    "node_jobs": [{"node_id": "video_SHOT_001", "job_id": "job-1",
                                   "job_status": "succeeded"}],
                    "generation_assets": [{"node_id": "video_SHOT_001", "job_id": "job-1",
                                           "asset_id": "asset-1", "asset_kind": "video"}]}
        manifest = {"contract": "aigc.task.assets.list/1", "status": "found",
                    "material_task_id": "material-test", "assets": [{
                        "asset_id": "asset-1", "node_id": "video_SHOT_001", "job_id": "job-1",
                        "kind": "video", "name": "SHOT_001.mp4", "mime_type": "video/mp4",
                        "size_bytes": 100, "sha256": "a" * 64,
                    }]}

        class ProgressHost(Host):
            async def call(self, name, payload):
                if name in {"aigc.task.snapshot/1", "aigc.task.assets.list/1"}:
                    self.calls.append((name, payload))
                    return snapshot if name == "aigc.task.snapshot/1" else manifest
                return await super().call(name, payload)

        host = ProgressHost()
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertEqual([name for name, _ in host.calls].count("runtime.fail"), 0)
        self.assertEqual([name for name, _ in host.calls].count("interaction.card.create/1"), 1)
        self.assertEqual([name for name, _ in host.calls].count("aigc.task.assets.localize/1"), 0)
        self.assertEqual([name for name, _ in host.calls].count("agent.execute"), 1)
        first_create = next(payload for name, payload in host.calls
                            if name == "interaction.card.create/1")
        self.assertEqual(first_create["request"]["interaction_revision"], 1_000_007)
        self.request.normalized_input = {"messages": [{"role": "user", "content":
            "现有视频已经生成好了，接下来怎么做？"}]}
        repeat = ProgressHost()
        asyncio.run(self.module.create_runtime().handle(self.request, repeat))
        repeat_create = next(payload for name, payload in repeat.calls
                             if name == "interaction.card.create/1")
        self.assertEqual(repeat_create, first_create)
        staged_path = next(self.request.transaction_root.glob("work-*.json"))
        staged = json.loads(staged_path.read_text(encoding="utf-8"))
        pending = staged["pending_cards"]["interaction"]
        self.assertEqual(pending["task_key"], "aigc-next-step")
        self.assertEqual(pending["asset_ids"], ["asset-1"])
        shutil.copyfile(staged_path, source)

        receipt, read = submitted_card_fixture(
            self.request, card_id=pending["interaction_id"], task_key="aigc-next-step",
            revision=1_000_007, option_id="use_available", option_text="下载现有视频到本地助手",
        )

        class ClickHost(SubmittedCardHost):
            async def call(self, name, payload):
                if name in {"aigc.task.snapshot/1", "aigc.task.assets.list/1"}:
                    self.calls.append((name, payload))
                    return snapshot if name == "aigc.task.snapshot/1" else manifest
                if name == "aigc.task.assets.localize/1":
                    self.calls.append((name, payload))
                    self.key = payload["idempotency_key"]
                    return {"contract": "local.task.receipt/1", "task_id": "localize-test",
                            "capability_id": name, "idempotency_key": self.key,
                            "status": "queued", "error_code": None,
                            "artifact_ids": [], "result_sha256": None}
                if name == "local.task.read/1":
                    self.calls.append((name, payload))
                    return {"contract": "local.task.receipt/1", "task_id": "localize-test",
                            "capability_id": "aigc.task.assets.localize/1",
                            "idempotency_key": self.key, "status": "succeeded", "error_code": None,
                            "artifact_ids": ["artifact_" + "a" * 32], "result_sha256": "b" * 64}
                return await super().call(name, payload)

        self.request.transaction_root.joinpath(staged_path.name).unlink()
        click = ClickHost([{"text": "unused"}], receipt, read)
        asyncio.run(self.module.create_runtime().handle(self.request, click))
        self.assertEqual([name for name, _ in click.calls].count("aigc.task.assets.localize/1"), 1)
        self.assertEqual([name for name, _ in click.calls].count("agent.execute"), 1)
        reply = next(payload["message"]["content"] for name, payload in click.calls
                     if name == "runtime.complete")
        self.assertIn("剪辑尚未启动", reply)

    def test_aigc_completion_without_trusted_binding_does_not_guess_assets(self):
        self._seed_aigc_progress(binding=False)
        host = Host()
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertEqual([name for name, _ in host.calls].count("agent.execute"), 0)
        self.assertEqual([name for name, _ in host.calls].count("aigc.task.snapshot/1"), 0)
        self.assertEqual([name for name, _ in host.calls].count("runtime.fail"), 0)
        reply = next(payload["message"]["content"] for name, payload in host.calls
                     if name == "runtime.complete")
        self.assertIn("绑定查询回执未通过校验", reply)
        self.assertIn("关联 ID：invocation-test", reply)

    def test_localize_host_failures_identify_start_or_read_and_keep_accepted_task(self):
        binding = {"material_task_id": "material-test", "canvas_id": "canvas-test"}
        storyboard = {"shots": {"shots": [{"shot_id": "SHOT-01"}]}}
        snapshot = {"contract": "aigc.task.snapshot/1", "status": "found",
                    "material_task_id": "material-test", "workflow_id": "workflow-test",
                    "canvas_id": "canvas-test", "task_status": "ACCEPTED",
                    "task_version": 3, "submitted_asset_id": None,
                    "node_jobs": [{"node_id": "video_SHOT_001", "job_id": "job-1",
                                   "job_status": "succeeded"}],
                    "generation_assets": [{"node_id": "video_SHOT_001", "job_id": "job-1",
                                           "asset_id": "asset-1", "asset_kind": "video"}]}
        manifest = {"contract": "aigc.task.assets.list/1", "status": "found",
                    "material_task_id": "material-test", "assets": [{
                        "asset_id": "asset-1", "node_id": "video_SHOT_001", "job_id": "job-1",
                        "kind": "video", "name": "SHOT_001.mp4", "mime_type": "video/mp4",
                        "size_bytes": 100, "sha256": "a" * 64,
                    }]}
        progress = (snapshot, manifest, {"asset_ids": ["asset-1"]})

        class FailingHost:
            def __init__(self, fail_at):
                self.fail_at = fail_at
                self.calls = []

            async def call(self, name, payload):
                self.calls.append((name, payload))
                if name == "capability.stage.enter/1":
                    return stage_fixture(payload["stage"])
                if name == "aigc.task.assets.localize/1":
                    if self.fail_at == "start":
                        raise OSError("synthetic host failure")
                    return {"contract": "local.task.receipt/1", "task_id": "localize-test",
                            "capability_id": name, "idempotency_key": (
                                "wrong-key" if self.fail_at == "start_receipt" else payload["idempotency_key"]),
                            "status": "queued", "error_code": None,
                            "artifact_ids": [], "result_sha256": None}
                if name == "local.task.read/1":
                    if self.fail_at == "read":
                        raise OSError("synthetic host failure")
                    return {"contract": "local.task.receipt/1", "task_id": "localize-test",
                            "capability_id": "aigc.task.assets.localize/1", "idempotency_key": "wrong-key",
                            "status": "queued", "error_code": None,
                            "artifact_ids": [], "result_sha256": None}
                return {"accepted": True}

        for fail_at, phase, changed, reply_fragment, category in (
            ("start", "aigc_asset_localize_start", False, "是否已受理", "host_or_input"),
            ("start_receipt", "aigc_asset_localize_start", False, "是否已受理", "localize_receipt_invalid"),
            ("read", "aigc_asset_localize_read", True, "已受理", "host_or_input"),
            ("read_receipt", "aigc_asset_localize_read", True, "已受理", "localize_receipt_invalid"),
        ):
            with self.subTest(fail_at=fail_at):
                host, state = FailingHost(fail_at), {}
                result, saved = asyncio.run(self.module._localize_video_progress(
                    host, state, binding, storyboard, progress, 1))
                self.assertEqual(host.calls[0],
                                 ("capability.stage.enter/1", {"stage": "aigc"}))
                self.assertEqual(saved, changed)
                self.assertIn(reply_fragment, result["reply"])
                self.assertIn({"event": "agent.turn.failure", "phase": phase,
                               "category": category, "attempt": 1},
                              [payload for name, payload in host.calls if name == "runtime.trace"])
                self.assertEqual("aigc_localize_task" in state, changed)

    def test_aigc_existing_task_resolves_then_creates_next_step_card(self):
        source, _ = self._seed_aigc_progress(binding=False)

        class RecoveryHost(Host):
            async def call(self, name, payload):
                if name == "aigc.task.binding.resolve/1":
                    self.calls.append((name, payload))
                    return {"contract": name, "status": "found",
                            "material_task_id": "material-original",
                            "source_installation_id": "installation-old",
                            "content_revision": 1, "task_status": "ACCEPTED"}
                if name == "aigc.task.snapshot/1":
                    self.calls.append((name, payload))
                    return {"contract": name, "status": "found",
                            "material_task_id": "material-original", "workflow_id": "workflow-old",
                            "canvas_id": "canvas-original", "task_status": "ACCEPTED",
                            "task_version": 3, "submitted_asset_id": None,
                            "node_jobs": [{"node_id": "video_SHOT_001", "job_id": "job-1",
                                           "job_status": "succeeded"}],
                            "generation_assets": [{"node_id": "video_SHOT_001", "job_id": "job-1",
                                                   "asset_id": "asset-1", "asset_kind": "video"}]}
                if name == "aigc.task.assets.list/1":
                    self.calls.append((name, payload))
                    return {"contract": name, "status": "found",
                            "material_task_id": "material-original", "assets": [{
                                "asset_id": "asset-1", "node_id": "video_SHOT_001",
                                "job_id": "job-1", "kind": "video", "name": "SHOT_001.mp4",
                                "mime_type": "video/mp4", "size_bytes": 100,
                                "sha256": "a" * 64,
                            }]}
                return await super().call(name, payload)

        host = RecoveryHost()
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        calls = [name for name, _ in host.calls]
        self.assertEqual(calls.count("aigc.task.binding.resolve/1"), 1)
        self.assertEqual(calls.count("aigc.task.snapshot/1"), 2)
        self.assertEqual(calls.count("aigc.task.assets.list/1"), 1)
        self.assertEqual(calls.count("interaction.card.create/1"), 1)
        self.assertNotIn("aigc.workflow.create/1", calls)
        self.assertEqual(next(payload for name, payload in host.calls
                              if name == "aigc.task.binding.resolve/1"),
                         {})
        staged = json.loads(next(self.request.transaction_root.glob("work-*.json"))
                            .read_text(encoding="utf-8"))
        self.assertEqual(staged["aigc_workflow"]["material_task_id"], "material-original")
        self.assertEqual(staged["aigc_workflow"]["canvas_id"], "canvas-original")
        self.assertNotIn("task_key", staged["aigc_workflow"])
        self.assertEqual(staged["pending_cards"]["interaction"]["task_key"], "aigc-next-step")
        self.assertNotIn("aigc_workflow", json.loads(source.read_text(encoding="utf-8")))

    def test_aigc_old_task_still_resolves_after_script_revision(self):
        source, shots = self._seed_aigc_progress(binding=False)
        workflow = self.module._workflow_module()
        state = json.loads(source.read_text(encoding="utf-8"))
        state, _ = workflow.propose(state, "script", "新的候选剧本")
        self.assertIsNone(workflow.latest(state, "storyboard"))
        self.assertEqual(self.module._aigc_task_storyboard(state, workflow)["version"], "v1")
        state, _ = workflow.propose(state, "storyboard", "新剧本的分镜", shots)
        self.assertEqual(workflow.latest(state, "storyboard")["version"], "v2")
        self.assertEqual(self.module._aigc_task_storyboard(state, workflow)["version"], "v1")
        source.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")

        class RecoveryHost(Host):
            async def call(self, name, payload):
                if name == "aigc.task.binding.resolve/1":
                    self.calls.append((name, payload))
                    return {"contract": name, "status": "found",
                            "material_task_id": "material-original",
                            "source_installation_id": "installation-old",
                            "content_revision": 1, "task_status": "ACCEPTED"}
                if name == "aigc.task.snapshot/1":
                    self.calls.append((name, payload))
                    return {"contract": name, "status": "found",
                            "material_task_id": "material-original", "workflow_id": "workflow-old",
                            "canvas_id": "canvas-original", "task_status": "ACCEPTED",
                            "task_version": 3, "submitted_asset_id": None,
                            "node_jobs": [{"node_id": "video_SHOT_001", "job_id": "job-1",
                                           "job_status": "succeeded"}],
                            "generation_assets": [{"node_id": "video_SHOT_001", "job_id": "job-1",
                                                   "asset_id": "asset-1", "asset_kind": "video"}]}
                if name == "aigc.task.assets.list/1":
                    self.calls.append((name, payload))
                    return {"contract": name, "status": "found",
                            "material_task_id": "material-original", "assets": [{
                                "asset_id": "asset-1", "node_id": "video_SHOT_001",
                                "job_id": "job-1", "kind": "video", "name": "SHOT_001.mp4",
                                "mime_type": "video/mp4", "size_bytes": 100,
                                "sha256": "a" * 64,
                            }]}
                return await super().call(name, payload)

        host = RecoveryHost()
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        calls = [name for name, _ in host.calls]
        self.assertEqual(calls.count("aigc.task.binding.resolve/1"), 1)
        self.assertEqual(calls.count("aigc.task.assets.list/1"), 1)
        self.assertEqual(calls.count("interaction.card.create/1"), 1)
        self.assertNotIn("aigc.workflow.create/1", calls)
        staged = json.loads(next(self.request.transaction_root.glob("work-*.json"))
                            .read_text(encoding="utf-8"))
        self.assertEqual(staged["aigc_workflow"]["material_task_id"], "material-original")
        self.assertEqual(staged["aigc_workflow"]["storyboard_version"], "v1")
        self.assertEqual(staged["revisions"]["storyboard"][-1]["version"], "v2")

    def test_aigc_binding_recovery_rejects_nonunique_or_mismatched_results(self):
        storyboard = {"version": "v1"}
        for response in (
            {"contract": "aigc.task.binding.resolve/1", "status": "not_found"},
            {"contract": "aigc.task.binding.resolve/1", "status": "ambiguous"},
            {"contract": "aigc.task.binding.resolve/1", "status": "unavailable"},
            {"contract": "aigc.task.binding.resolve/1", "status": "invalid_request"},
            {"contract": "aigc.task.binding.resolve/1", "status": "found",
             "material_task_id": "material-old", "source_installation_id": "installation-old",
             "content_revision": 2, "task_status": "ACCEPTED"},
            {"contract": "aigc.task.binding.resolve/1", "status": "found",
             "material_task_id": "material-old", "source_installation_id": "installation-old",
             "content_revision": 1, "task_status": "ACCEPTED", "user_id": "untrusted"},
        ):
            with self.subTest(response=response):
                class RecoveryHost(Host):
                    async def call(self, name, payload):
                        if name == "aigc.task.binding.resolve/1":
                            self.calls.append((name, payload))
                            return response
                        return await super().call(name, payload)

                host = RecoveryHost()
                binding, reason = asyncio.run(self.module._recover_aigc_binding(host, storyboard))
                self.assertIsNone(binding)
                self.assertIsNotNone(reason)
                self.assertEqual([name for name, _ in host.calls].count("aigc.task.snapshot/1"), 0)

        class MismatchHost(Host):
            async def call(self, name, payload):
                if name == "aigc.task.binding.resolve/1":
                    self.calls.append((name, payload))
                    return {"contract": name, "status": "found",
                            "material_task_id": "material-old",
                            "source_installation_id": "installation-old",
                            "content_revision": 1, "task_status": "ACCEPTED"}
                if name == "aigc.task.snapshot/1":
                    self.calls.append((name, payload))
                    return {"contract": name, "status": "found",
                            "material_task_id": "material-other", "workflow_id": "workflow-old",
                            "canvas_id": "canvas-old", "task_status": "ACCEPTED",
                            "task_version": 3, "submitted_asset_id": None,
                            "node_jobs": [], "generation_assets": []}
                return await super().call(name, payload)

        host = MismatchHost()
        binding, reason = asyncio.run(self.module._recover_aigc_binding(host, storyboard))
        self.assertIsNone(binding)
        self.assertEqual(reason, "snapshot_mismatch")

    def test_partial_aigc_videos_localize_once_then_read_same_task(self):
        identity = {"installation_id": self.request.installation_id,
                    "user_id": self.request.user_id, "session_id": self.request.session_id}
        workflow = self.module._workflow_module()
        state, _ = workflow.propose(workflow.new_state(identity), "script", "当前剧本")
        shots = json.loads(self._valid_w06_candidate()["text"])["shots"]
        state, _ = workflow.propose(state, "storyboard", "当前分镜", shots)
        state["aigc_workflow"] = {"material_task_id": "material-test", "canvas_id": "canvas-test"}
        source = self.module._state_location(self.request.state_root, identity)
        source.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        self.request.normalized_input = {"messages": [{"role": "user", "content":
            "把画布里已生成的两个视频下载到本地助手，先准备合成"}]}

        class AssetHost(Host):
            def __init__(self):
                super().__init__()
                self.key = None

            async def call(self, name, payload):
                if name == "aigc.task.snapshot/1":
                    self.calls.append((name, payload))
                    return {"contract": name, "status": "found", "material_task_id": "material-test",
                            "workflow_id": "workflow-test", "canvas_id": "canvas-test",
                            "task_status": "in_progress", "task_version": 1,
                            "submitted_asset_id": None,
                            "node_jobs": [
                                {"node_id": "video_SHOT_001", "job_id": "job-1", "job_status": "succeeded"},
                                {"node_id": "video_SHOT_002", "job_id": "job-2", "job_status": "succeeded"},
                            ],
                            "generation_assets": [
                                {"node_id": "video_SHOT_001", "job_id": "job-1", "asset_id": "asset-1", "asset_kind": "video"},
                                {"node_id": "video_SHOT_002", "job_id": "job-2", "asset_id": "asset-2", "asset_kind": "video"},
                            ]}
                if name == "aigc.task.assets.list/1":
                    self.calls.append((name, payload))
                    return {"contract": name, "status": "found", "material_task_id": "material-test",
                            "assets": [
                                {"asset_id": asset_id, "node_id": node_id, "job_id": job_id,
                                 "kind": "video", "name": node_id + ".mp4", "mime_type": "video/mp4",
                                 "size_bytes": 100, "sha256": "a" * 64}
                                for asset_id, node_id, job_id in [
                                    ("asset-2", "video_SHOT_002", "job-2"),
                                    ("asset-1", "video_SHOT_001", "job-1")]
                            ]}
                if name == "aigc.task.assets.localize/1":
                    self.calls.append((name, payload))
                    self.key = payload["idempotency_key"]
                    return {"contract": "local.task.receipt/1", "task_id": "localize-test",
                            "capability_id": name, "idempotency_key": self.key,
                            "status": "queued", "error_code": None,
                            "artifact_ids": [], "result_sha256": None}
                if name == "local.task.read/1":
                    self.calls.append((name, payload))
                    return {"contract": "local.task.receipt/1", "task_id": "localize-test",
                            "capability_id": "aigc.task.assets.localize/1",
                            "idempotency_key": self.key, "status": "succeeded",
                            "error_code": None, "artifact_ids": ["artifact_" + "a" * 32],
                            "result_sha256": "b" * 64}
                return await super().call(name, payload)

        host = AssetHost()
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        localize_calls = [payload for name, payload in host.calls
                          if name == "aigc.task.assets.localize/1"]
        self.assertEqual(len(localize_calls), 1)
        self.assertEqual([item["asset_id"] for item in localize_calls[0]["assets"]],
                         ["asset-1", "asset-2"])
        reply = next(payload["message"]["content"] for name, payload in host.calls
                     if name == "runtime.complete")
        self.assertIn("素材下载已完成", reply)
        self.assertIn("剪辑尚未启动", reply)
        staged = next(self.request.transaction_root.glob("work-*.json"))
        saved = json.loads(staged.read_text(encoding="utf-8"))
        self.assertEqual(saved["aigc_localize_task"]["task_id"], "localize-test")
        self.assertEqual(saved["revisions"]["storyboard"], state["revisions"]["storyboard"])

        shutil.copyfile(staged, source)
        retry = AssetHost()
        retry.key = host.key
        asyncio.run(self.module.create_runtime().handle(self.request, retry))
        self.assertEqual([name for name, _ in retry.calls].count("aigc.task.assets.localize/1"), 0)
        self.assertEqual([name for name, _ in retry.calls].count("local.task.read/1"), 1)
        self.assertEqual([name for name, _ in retry.calls].count("runtime.complete"), 1)

    def test_invalid_model_output_fails_without_customer_reply(self):
        self.request.normalized_input = {"messages": [{"role": "user", "content": "请给完整剧本。"}]}
        host = Host({"text": "已完成"})
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertEqual([name for name, _ in host.calls].count("runtime.complete"), 0)
        self.assertEqual([name for name, _ in host.calls].count("runtime.fail"), 1)
        self.assertFalse(list(self.request.transaction_root.glob("work-*.json")))
        failures = [payload for name, payload in host.calls if name == "runtime.trace" and payload["event"] == "agent.turn.failure"]
        self.assertEqual([item["category"] for item in failures], ["json_parse", "json_parse"])
        self.assertEqual([item["attempt"] for item in failures], [1, 2])
        self.assertTrue(all(set(item) == {"event", "phase", "category", "attempt"} for item in failures))

    def test_truncated_output_retries_and_preserves_legacy_brief_story(self):
        identity = {"installation_id": self.request.installation_id,
                    "user_id": self.request.user_id, "session_id": self.request.session_id}
        state = {
            "schema_version": 1, "identity": identity,
            "revisions": {stage: [] for stage in self.module._workflow_module().STAGES},
            "confirmed": {}, "pending_cards": {}, "processed_interactions": [],
        }
        state["revisions"]["brief"] = [{"version": "v1", "status": "candidate", "content": "上门衣柜整理；忙碌上班族；私信咨询。", "based_on": {}}]
        state["revisions"]["story"] = [{"version": "v1", "status": "candidate", "content": "《五分钟》：早高峰找不到衣服；先问习惯再动手。", "based_on": {"brief": "v1"}}]
        source = self.module._state_location(self.request.state_root, identity)
        source.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        before = source.read_bytes()
        self.request.normalized_input = {"messages": [{"role": "user", "content": "请给完整剧本；结尾留在剧情内，不写分镜。"}]}
        valid = {"text": json.dumps({"reply": "场一：林岚找不到衣服。场二：苏禾先问习惯，移动常穿衣物。林岚发消息询问。", "stage": "script", "status": "candidate"}, ensure_ascii=False)}
        host = SequenceHost([{"text": '{"reply":"半截剧本', "finish_reason": "length"}, valid])
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertEqual(source.read_bytes(), before)
        self.assertEqual([name for name, _ in host.calls].count("runtime.complete"), 1)
        self.assertEqual([name for name, _ in host.calls].count("runtime.fail"), 0)
        execute = content_model_calls(host)
        self.assertEqual(len(execute), 2)
        self.assertTrue(any("早高峰找不到衣服" in str(item["content"])
                            for item in execute[1]["messages"]))
        self.assertTrue(any(
            "完整、可解析" in message["content"]
            for message in execute[1]["messages"] if message["role"] == "system"
        ))
        self.assertEqual([payload["category"] for name, payload in host.calls if name == "runtime.trace" and payload["event"] == "agent.turn.failure"], ["output_truncated"])
        staged = json.loads(next(self.request.transaction_root.glob("work-*.json")).read_text(encoding="utf-8"))
        self.assertEqual(staged["revisions"]["brief"], state["revisions"]["brief"])
        self.assertEqual(staged["revisions"]["story"], state["revisions"]["story"])
        self.assertEqual(staged["revisions"]["script"][-1]["version"], "v1")
        for key in state:
            if key not in {"revisions", "pending_cards"}:
                self.assertEqual(staged[key], state[key])
        self.assertEqual(staged["pending_cards"]["script"]["version"], "v1")

    def test_field_validation_failure_does_not_stage_half_candidate(self):
        self.request.normalized_input = {"messages": [{"role": "user", "content": "请给完整剧本。"}]}
        host = Host({"text": json.dumps({"reply": "只有半截", "stage": "script"}, ensure_ascii=False)})
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertEqual([name for name, _ in host.calls].count("runtime.fail"), 1)
        self.assertFalse(list(self.request.transaction_root.glob("work-*.json")))
        self.assertEqual([payload["category"] for name, payload in host.calls if name == "runtime.trace" and payload["event"] == "agent.turn.failure"], ["field_validation", "field_validation"])

    def test_wrong_field_type_is_classified_as_field_validation(self):
        self.request.normalized_input = {"messages": [{"role": "user", "content": "请给完整剧本。"}]}
        host = Host({"text": json.dumps({"reply": "剧本", "stage": ["script"], "status": "candidate"}, ensure_ascii=False)})
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        failures = [payload for name, payload in host.calls if name == "runtime.trace" and payload["event"] == "agent.turn.failure"]
        self.assertEqual([item["category"] for item in failures], ["field_validation", "field_validation"])
        self.assertFalse(list(self.request.transaction_root.iterdir()))

    def test_other_stage_invalid_output_retries_without_card(self):
        self.request.normalized_input = {"messages": [{"role": "user", "content": "请给客户简报。"}]}
        host = Host({"text": "非法 JSON"})
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        calls = [payload for name, payload in host.calls if name == "agent.execute"]
        self.assertEqual(len(calls), 3)
        self.assertTrue(all(payload.get("execution_mode") == "candidate" for payload in calls))
        self.assertEqual([name for name, _ in host.calls].count("runtime.fail"), 1)
        self.assertFalse(list(self.request.transaction_root.glob("work-*.json")))

    def test_created_card_survives_invalid_model_text_without_repeating_tools(self):
        self.request.normalized_input = {"messages": [{"role": "user", "content": "给我两个故事方向选择。"}]}
        receipt = {
            "contract": "interaction.card.receipt/1", "action": "created",
            "event_id": "event-1", "interaction_id": "interaction-" + "1" * 32,
            "installation_id": self.request.installation_id,
            "conversation_id": self.request.session_id, "task_key": "story-direction",
            "interaction_revision": 1, "version": 1, "status": "PENDING",
            "answer_sha256": None, "occurred_at": "2026-11-07T00:00:00Z",
        }
        host = CreatedCardHost([{"text": "卡片已经建好"}], receipt)
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertEqual([name for name, _ in host.calls].count("agent.execute"), 2)
        self.assertEqual([name for name, _ in host.calls].count("runtime.complete"), 0)
        self.assertEqual([name for name, _ in host.calls].count("runtime.fail"), 1)
        self.assertFalse(list(self.request.transaction_root.glob("work-*.json")))

    def test_w01_service_choice_card_binds_then_submits_script(self):
        self.request.normalized_input = {"messages": [{"role": "user", "content": "做装修短剧，具体服务还没定。"}]}
        card_id = "interaction-" + "6" * 32
        created = {
            "contract": "interaction.card.receipt/1", "action": "created",
            "event_id": "event-created", "interaction_id": card_id,
            "installation_id": self.request.installation_id,
            "conversation_id": self.request.session_id,
            "task_key": "brief-service-type", "interaction_revision": 1,
            "version": 1, "status": "PENDING", "answer_sha256": None,
            "occurred_at": "2026-11-08T00:00:00Z",
        }
        create_host = CreatedCardHost([{"text": "模型只建卡"}], created,
                                      component_type="single_select")
        asyncio.run(self.module.create_runtime().handle(self.request, create_host))
        staged_path = next(self.request.transaction_root.glob("work-*.json"))
        staged = json.loads(staged_path.read_text(encoding="utf-8"))
        self.assertEqual(staged["pending_cards"]["interaction"]["interaction_id"], card_id)
        identity = {"installation_id": self.request.installation_id,
                    "user_id": self.request.user_id, "session_id": self.request.session_id}
        shutil.copyfile(staged_path, self.module._state_location(self.request.state_root, identity))

        receipt, read = submitted_card_fixture(
            self.request, card_id=card_id, task_key="brief-service-type",
            option_id="whole-home", option_text="全屋整装",
        )
        encoded = json.dumps(read["answer"], sort_keys=True, ensure_ascii=False,
                             separators=(",", ":")).encode("utf-8")
        receipt["answer_sha256"] = hashlib.sha256(encoded).hexdigest()
        read["submission_receipt"] = receipt.copy()
        candidate = {"text": json.dumps({"reply": "装修剧本候选", "stage": "script",
                                         "status": "candidate"}, ensure_ascii=False)}
        submit_host = SubmittedCardHost([candidate], receipt, read)
        asyncio.run(self.module.create_runtime().handle(self.request, submit_host))
        result = json.loads(staged_path.read_text(encoding="utf-8"))
        self.assertEqual(result["revisions"]["script"][-1]["content"], "装修剧本候选")
        self.assertEqual(result["processed_interactions"], ["event:event-current"])
        self.assertEqual(result["pending_cards"]["script"]["version"], "v1")
        call = next(payload for name, payload in submit_host.calls if name == "agent.execute")
        self.assertEqual(call["response_format"], "json_object")
        self.assertEqual(call["execution_mode"], "candidate")

    def test_w01_existing_audience_card_stops_question_chain(self):
        identity = {"installation_id": self.request.installation_id,
                    "user_id": self.request.user_id, "session_id": self.request.session_id}
        workflow = self.module._workflow_module()
        state = workflow.new_state(identity)
        card_id = "interaction-" + "7" * 32
        state["pending_cards"]["interaction"] = {
            "interaction_id": card_id, "interaction_revision": 1,
            "task_key": "brief-audience",
        }
        source = self.module._state_location(self.request.state_root, identity)
        source.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        receipt, read = submitted_card_fixture(
            self.request, card_id=card_id, task_key="brief-audience",
            option_id="aud-first-home", option_text="首次购房的年轻业主",
        )
        candidate = {"text": json.dumps({"reply": "受众已作为假设写入简报。",
                                         "stage": "brief", "status": "candidate"}, ensure_ascii=False)}
        host = SubmittedCardHost([candidate], receipt, read)
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        staged = json.loads(next(self.request.transaction_root.glob("work-*.json")).read_text(encoding="utf-8"))
        self.assertEqual(len(staged["revisions"]["brief"]), 1)
        self.assertEqual(staged["pending_cards"]["interaction"]["task_key"], "brief-next")
        self.assertEqual(staged["processed_interactions"], ["event:event-current"])
        calls = [payload for name, payload in host.calls if name == "agent.execute"]
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]["response_format"], "json_object")
        self.assertEqual(next(payload["request"]["task_key"] for name, payload in host.calls
                              if name == "interaction.card.create/1"), "brief-next")

    def test_w01_card_answer_cannot_trigger_another_question(self):
        identity = {"installation_id": self.request.installation_id,
                    "user_id": self.request.user_id, "session_id": self.request.session_id}
        workflow = self.module._workflow_module()
        state = workflow.new_state(identity)
        card_id = "interaction-" + "8" * 32
        state["pending_cards"]["interaction"] = {
            "interaction_id": card_id, "interaction_revision": 1,
            "task_key": "brief-service-type",
        }
        source = self.module._state_location(self.request.state_root, identity)
        source.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        before = source.read_bytes()
        receipt, read = submitted_card_fixture(
            self.request, card_id=card_id, task_key="brief-service-type",
            option_id="whole-home", option_text="整装/全包",
        )
        awaiting = {"text": json.dumps({"reply": "还要再问客群。",
                                        "stage": "brief", "status": "awaiting_user"}, ensure_ascii=False)}
        host = SubmittedCardHost([awaiting, awaiting], receipt, read)
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertEqual(source.read_bytes(), before)
        self.assertFalse(list(self.request.transaction_root.glob("work-*.json")))
        self.assertEqual([name for name, _ in host.calls].count("agent.execute"), 2)
        reply = next(payload["message"]["content"] for name, payload in host.calls
                     if name == "runtime.complete")
        self.assertIn("剧本候选暂未生成", reply)
        self.assertNotIn("还要再问客群", reply)

    def test_w01_multiple_directions_retry_as_one_script(self):
        identity = {"installation_id": self.request.installation_id,
                    "user_id": self.request.user_id, "session_id": self.request.session_id}
        workflow = self.module._workflow_module()
        state = workflow.new_state(identity)
        card_id = "interaction-" + "9" * 32
        state["pending_cards"]["interaction"] = {
            "interaction_id": card_id, "interaction_revision": 1,
            "task_key": "brief-service-type",
        }
        source = self.module._state_location(self.request.state_root, identity)
        source.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        receipt, read = submitted_card_fixture(
            self.request, card_id=card_id, task_key="brief-service-type",
            option_id="whole-home", option_text="全屋整装",
        )
        bad = {"text": json.dumps({"reply": "方向A：轻喜剧。\n方向B：悬疑。\n方向C：反转。",
                                    "stage": "script", "status": "candidate"}, ensure_ascii=False)}
        good = {"text": json.dumps({"reply": "场一：业主发现问题。场二：师傅核查并处理。",
                                     "stage": "script", "status": "candidate"}, ensure_ascii=False)}
        host = SubmittedCardHost([bad, good], receipt, read)
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        staged = json.loads(next(self.request.transaction_root.glob("work-*.json")).read_text(encoding="utf-8"))
        self.assertEqual(staged["revisions"]["script"][-1]["content"], "场一：业主发现问题。场二：师傅核查并处理。")
        self.assertEqual([name for name, _ in host.calls].count("agent.execute"), 3)
        self.assertEqual(next(payload["request"]["task_key"] for name, payload in host.calls
                              if name == "interaction.card.create/1"), "script-approval")
        self.assertEqual([name for name, _ in host.calls].count("runtime.fail"), 0)

    def test_existing_direction_choice_routes_to_script_without_card(self):
        identity = {"installation_id": self.request.installation_id,
                    "user_id": self.request.user_id, "session_id": self.request.session_id}
        workflow = self.module._workflow_module()
        state, _ = workflow.propose(workflow.new_state(identity), "brief",
                                    "方向A：原创轻喜剧。\n方向B：悬疑路线。\n方向C：反转路线。")
        source = self.module._state_location(self.request.state_root, identity)
        source.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        self.request.normalized_input = {"messages": [{"role": "user", "content": "A确认"}]}
        candidate = {"text": json.dumps({"reply": "原创轻喜剧剧本。", "stage": "script",
                                         "status": "candidate"}, ensure_ascii=False)}
        host = Host(candidate)
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        staged = json.loads(next(self.request.transaction_root.glob("work-*.json")).read_text(encoding="utf-8"))
        self.assertEqual(staged["revisions"]["script"][-1]["content"], "原创轻喜剧剧本。")
        self.assertEqual(staged["confirmed"], {})
        self.assertEqual(staged["pending_cards"]["script"]["version"], "v1")
        call = next(payload for name, payload in host.calls if name == "agent.execute")
        self.assertEqual(call["response_format"], "json_object")
        self.assertEqual(call["execution_mode"], "candidate")
        self.assertIn("方向 A", " ".join(item["content"] for item in call["messages"]))

    def test_direction_choice_requires_label_in_saved_brief(self):
        parser = self.module._selected_direction
        brief = {"content": "只确定一个原创故事方向。"}
        self.assertIsNone(parser([{"role": "user", "content": "A确认"}], brief))
        brief["content"] = "方案A（推荐）：轻喜剧。\n方案B：反转。"
        self.assertEqual(parser([{"role": "user", "content": "按A走"}], brief), "A")
        self.assertIsNone(parser([{"role": "user", "content": "确认剧本A"}], brief))

    def test_confirmation_request_is_separate_from_direction_choice(self):
        parser = self.module._confirmation_request
        self.assertEqual(parser([{"role": "user", "content": "请确认当前剧本 v2"}]),
                         ("script", "v2"))
        self.assertEqual(parser([{"role": "user", "content": "确认分镜"}]),
                         ("storyboard", None))
        self.assertIsNone(parser([{"role": "user", "content": "A确认"}]))
        self.assertIsNone(parser([{"role": "user", "content": "不确认剧本"}]))
        self.assertEqual(parser([{"role": "user", "content": "确认"}], "script"),
                         ("script", None))
        self.assertEqual(parser([{"role": "user", "content": "就这版"}], "storyboard"),
                         ("storyboard", None))
        self.assertEqual(parser([{"role": "user", "content": "确认这版"}], "script"),
                         ("script", None))
        self.assertIsNone(parser([{"role": "user", "content": "确认"}]))

    def test_fast_request_reaches_script_then_shot_prompts_without_more_cards(self):
        identity = {"installation_id": self.request.installation_id,
                    "user_id": self.request.user_id, "session_id": self.request.session_id}
        workflow = self.module._workflow_module()
        state, _ = workflow.propose(workflow.new_state(identity), "brief", "整装服务；客群为待核实假设。")
        source = self.module._state_location(self.request.state_root, identity)
        source.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        self.request.normalized_input = {"messages": [{"role": "user", "content": "请继续生成分镜指令词。"}]}
        script = {"text": json.dumps({"reply": "场一冲突。场二行动。人物与场景锚点清楚。",
                                      "stage": "script", "status": "candidate"}, ensure_ascii=False)}
        script_host = Host(script)
        asyncio.run(self.module.create_runtime().handle(self.request, script_host))
        staged_path = next(self.request.transaction_root.glob("work-*.json"))
        staged = json.loads(staged_path.read_text(encoding="utf-8"))
        self.assertEqual(staged["revisions"]["script"][-1]["version"], "v1")
        self.assertEqual(staged["revisions"]["storyboard"], [])
        first_call = next(payload for name, payload in script_host.calls if name == "agent.execute")
        self.assertEqual(first_call["response_format"], "json_object")
        self.assertEqual(first_call["execution_mode"], "candidate")

        shutil.copyfile(staged_path, source)
        candidate = json.loads(self._valid_w06_candidate()["text"])
        for shot in candidate["shots"]["shots"]:
            shot["script_version"] = "v1"
        board_host = Host({"text": json.dumps(candidate, ensure_ascii=False)})
        asyncio.run(self.module.create_runtime().handle(self.request, board_host))
        board = json.loads(staged_path.read_text(encoding="utf-8"))
        self.assertEqual(board["revisions"]["storyboard"][-1]["based_on"], {"script": "v1"})
        reply = next(payload["message"]["content"] for name, payload in board_host.calls
                     if name == "runtime.complete")
        self.assertIn("生成要求", reply)
        self.assertEqual([name for name, _ in board_host.calls].count("runtime.fail"), 0)

    def test_short_continue_reaches_script_then_storyboard(self):
        identity = {"installation_id": self.request.installation_id,
                    "user_id": self.request.user_id, "session_id": self.request.session_id}
        workflow = self.module._workflow_module()
        state, _ = workflow.propose(workflow.new_state(identity), "brief", "玻璃龙原创剧情简报候选。")
        source = self.module._state_location(self.request.state_root, identity)
        source.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        self.request.normalized_input = {"messages": [{"role": "user", "content": "继续。"}]}
        script = {"text": json.dumps({"reply": "场一、场二及对白。", "stage": "script",
                                      "status": "candidate"}, ensure_ascii=False)}
        script_host = Host(script)
        asyncio.run(self.module.create_runtime().handle(self.request, script_host))
        staged_path = next(self.request.transaction_root.glob("work-*.json"))
        staged = json.loads(staged_path.read_text(encoding="utf-8"))
        self.assertEqual(staged["revisions"]["script"][-1]["version"], "v1")
        self.assertEqual([name for name, _ in script_host.calls].count("interaction.card.create/1"), 1)

        shutil.copyfile(staged_path, source)
        self.request.normalized_input = {"messages": [{"role": "user", "content": "下一步"}]}
        candidate = json.loads(self._valid_w06_candidate()["text"])
        for shot in candidate["shots"]["shots"]:
            shot["script_version"] = "v1"
        board_host = Host({"text": json.dumps(candidate, ensure_ascii=False)})
        asyncio.run(self.module.create_runtime().handle(self.request, board_host))
        board = json.loads(staged_path.read_text(encoding="utf-8"))
        self.assertEqual(board["revisions"]["storyboard"][-1]["based_on"], {"script": "v1"})
        first_shot = board["revisions"]["storyboard"][-1]["shots"]["shots"][0]
        self.assertTrue(first_shot["generation_brief"])
        self.assertTrue(all(first_shot[field] for field in
                            ("narrative_purpose", "start_state", "end_state")))
        self.assertEqual([name for name, _ in board_host.calls].count("interaction.card.create/1"), 1)

    def test_legacy_a_confirmation_then_continue_reaches_storyboard_without_card(self):
        identity = {"installation_id": self.request.installation_id,
                    "user_id": self.request.user_id, "session_id": self.request.session_id}
        workflow = self.module._workflow_module()
        state, _ = workflow.propose(
            workflow.new_state(identity), "brief",
            "方案 A：追问差价。\n方案 B：核对合同。\n方案 C：师傅解释风险。",
        )
        source = self.module._state_location(self.request.state_root, identity)
        source.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        self.request.normalized_input = {"messages": [{"role": "user", "content": "A确认"}]}
        script_host = Host({"text": json.dumps({
            "reply": "原创剧本与对白。", "stage": "script", "status": "candidate",
        }, ensure_ascii=False)})
        asyncio.run(self.module.create_runtime().handle(self.request, script_host))
        staged_path = next(self.request.transaction_root.glob("work-*.json"))
        script_state = json.loads(staged_path.read_text(encoding="utf-8"))
        self.assertEqual(script_state["revisions"]["script"][-1]["version"], "v1")
        self.assertEqual(script_state["confirmed"], {})
        self.assertEqual(script_state["pending_cards"]["script"]["version"], "v1")
        self.assertEqual(next(payload for name, payload in script_host.calls
                              if name == "agent.execute")["response_format"], "json_object")

        shutil.copyfile(staged_path, source)
        self.request.normalized_input = {"messages": [{"role": "user", "content": "继续"}]}
        candidate = json.loads(self._valid_w06_candidate()["text"])
        for shot in candidate["shots"]["shots"]:
            shot["script_version"] = "v1"
        board_host = Host({"text": json.dumps(candidate, ensure_ascii=False)})
        asyncio.run(self.module.create_runtime().handle(self.request, board_host))
        board = json.loads(staged_path.read_text(encoding="utf-8"))
        self.assertEqual(board["revisions"]["storyboard"][-1]["based_on"], {"script": "v1"})
        self.assertTrue(all(shot["generation_brief"] for shot in
                            board["revisions"]["storyboard"][-1]["shots"]["shots"]))
        self.assertEqual(board["pending_cards"]["storyboard"]["version"], "v1")
        self.assertEqual([name for name, _ in board_host.calls].count("runtime.fail"), 0)
        self.assertTrue(all(payload.get("execution_mode") == "candidate" for name, payload in board_host.calls
                            if name == "agent.execute"))

    def test_short_continue_only_matches_plain_progress_request(self):
        parser = self.module._is_simple_continue_request
        self.assertTrue(parser([{"role": "user", "content": "继续！"}]))
        self.assertFalse(parser([{"role": "user", "content": "继续只做简报，不要剧本"}]))
        self.assertFalse(parser([{"role": "user", "content": "先修改上一场，再继续"}]))

    def test_plain_prohibition_never_generates_storyboard(self):
        identity = {"installation_id": self.request.installation_id,
                    "user_id": self.request.user_id, "session_id": self.request.session_id}
        workflow = self.module._workflow_module()
        state, _ = workflow.propose(workflow.new_state(identity), "script", "当前剧本")
        source = self.module._state_location(self.request.state_root, identity)
        source.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        before = source.read_bytes()
        self.request.normalized_input = {"messages": [{"role": "user", "content": "不要分镜"}]}
        host = Host()
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertEqual([name for name, _ in host.calls].count("agent.execute"), 0)
        self.assertEqual([name for name, _ in host.calls].count("runtime.complete"), 1)
        self.assertEqual(source.read_bytes(), before)
        self.assertFalse(list(self.request.transaction_root.glob("work-*.json")))

    def test_parallel_negation_only_blocks_the_named_stages(self):
        intent = self.module._intent_module()
        self.assertEqual(intent.prohibited_stages("不修改剧本或设定，只做分镜"),
                         frozenset({"script", "design"}))
        self.assertEqual(intent.prohibited_stages("不要改剧本，做分镜"),
                         frozenset({"script"}))
        self.assertEqual(intent.prohibited_stages("先不要做分镜"),
                         frozenset({"storyboard"}))

    def test_natural_continue_uses_validated_stage_without_card(self):
        identity = {"installation_id": self.request.installation_id,
                    "user_id": self.request.user_id, "session_id": self.request.session_id}
        workflow = self.module._workflow_module()
        state, _ = workflow.propose(workflow.new_state(identity), "brief", "玻璃龙原创故事简报")
        source = self.module._state_location(self.request.state_root, identity)
        source.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        self.request.normalized_input = {"messages": [{"role": "user", "content": "按这个来"}]}
        host = SequenceHost([
            {"text": json.dumps({"action": "continue", "stage": "script"})},
            {"text": json.dumps({"reply": "完整剧本候选", "stage": "script", "status": "candidate"})},
        ])
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        staged = json.loads(next(self.request.transaction_root.glob("work-*.json")).read_text(encoding="utf-8"))
        self.assertEqual(staged["revisions"]["script"][-1]["version"], "v1")
        self.assertEqual(staged["confirmed"], {})
        self.assertEqual(len(content_model_calls(host)), 2)
        self.assertEqual([name for name, _ in host.calls].count("interaction.card.create/1"), 1)

    def test_revise_script_then_generate_storyboard_uses_new_script(self):
        identity = {"installation_id": self.request.installation_id,
                    "user_id": self.request.user_id, "session_id": self.request.session_id}
        workflow = self.module._workflow_module()
        state, _ = workflow.propose(workflow.new_state(identity), "script", "场一；场二要删除；结尾。")
        source = self.module._state_location(self.request.state_root, identity)
        source.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        self.request.normalized_input = {"messages": [{"role": "user", "content": "把剧本第二场删掉后生成分镜"}]}
        candidate = json.loads(self._valid_w06_candidate()["text"])
        for shot in candidate["shots"]["shots"]:
            shot["script_version"] = "v2"
        host = SequenceHost([
            {"text": json.dumps({"action": "revise_then_continue", "stage": "script"})},
            {"text": json.dumps({"reply": "场一；结尾。", "stage": "script", "status": "candidate"}, ensure_ascii=False)},
            {"text": json.dumps(candidate, ensure_ascii=False)},
        ])
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        staged = json.loads(next(self.request.transaction_root.glob("work-*.json")).read_text(encoding="utf-8"))
        self.assertEqual([item["version"] for item in staged["revisions"]["script"]], ["v1", "v2"])
        self.assertEqual(staged["revisions"]["storyboard"][-1]["based_on"]["script"], "v2")
        self.assertEqual([name for name, _ in host.calls].count("runtime.complete"), 1)
        self.assertEqual([name for name, _ in host.calls].count("interaction.card.create/1"), 1)

    def test_revise_then_generate_failure_commits_neither_stage(self):
        identity = {"installation_id": self.request.installation_id,
                    "user_id": self.request.user_id, "session_id": self.request.session_id}
        workflow = self.module._workflow_module()
        state, _ = workflow.propose(workflow.new_state(identity), "script", "场一；场二；结尾。")
        source = self.module._state_location(self.request.state_root, identity)
        source.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        before = source.read_bytes()
        self.request.normalized_input = {"messages": [{"role": "user", "content": "删掉第二场，再出分镜"}]}
        host = SequenceHost([
            {"text": json.dumps({"action": "revise_then_continue", "stage": "script"})},
            {"text": json.dumps({"reply": "场一；结尾。", "stage": "script", "status": "candidate"}, ensure_ascii=False)},
            {"text": "broken plan"}, {"text": "broken plan"},
        ])
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertEqual([name for name, _ in host.calls].count("runtime.fail"), 1)
        self.assertEqual([name for name, _ in host.calls].count("runtime.complete"), 0)
        self.assertFalse(list(self.request.transaction_root.glob("work-*.json")))
        self.assertEqual(source.read_bytes(), before)

    def test_compound_routing_does_not_override_negative_constraint(self):
        intent = self.module._intent_module()
        text = "删掉第二场后继续写剧本，但不要分镜"
        self.assertTrue(intent.requires_plan(text))
        self.assertTrue(intent.requires_plan("修改剧本第二场，再拆成镜头"))
        self.assertEqual(intent.prohibited_stages(text), frozenset({"storyboard"}))
        latest = {stage: None for stage in self.module._workflow_module().STAGES}
        latest["script"] = {"version": "v1"}
        with self.assertRaises(ValueError):
            intent.validate_decision({"action": "revise_then_continue", "stage": "script"},
                                     latest, intent.prohibited_stages(text))

    def test_semantic_revision_preserves_confirmation_boundary(self):
        identity = {"installation_id": self.request.installation_id,
                    "user_id": self.request.user_id, "session_id": self.request.session_id}
        workflow = self.module._workflow_module()
        state, _ = workflow.propose(workflow.new_state(identity), "script", "旧版第二场")
        source = self.module._state_location(self.request.state_root, identity)
        source.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        self.request.normalized_input = {"messages": [{"role": "user", "content": "删掉第二场，保留结尾"}]}
        host = SequenceHost([
            {"text": json.dumps({"action": "revise", "stage": "script"})},
            {"text": json.dumps({"reply": "完整新版剧本", "stage": "script", "status": "candidate"})},
        ])
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        staged = json.loads(next(self.request.transaction_root.glob("work-*.json")).read_text(encoding="utf-8"))
        self.assertEqual([item["version"] for item in staged["revisions"]["script"]], ["v1", "v2"])
        self.assertEqual(staged["confirmed"], {})

    def test_classifier_cannot_override_negated_stage(self):
        source, before = self._seed_w06_state()
        self.request.normalized_input = {"messages": [{"role": "user", "content": "先不要做分镜，只核对现有设定"}]}
        wrong = {"text": json.dumps({"action": "continue", "stage": "storyboard"})}
        host = SequenceHost([wrong, wrong])
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertEqual([name for name, _ in host.calls].count("agent.execute"), 2)
        self.assertEqual([name for name, _ in host.calls].count("runtime.complete"), 1)
        self.assertEqual([name for name, _ in host.calls].count("runtime.fail"), 0)
        self.assertEqual(source.read_bytes(), before)
        self.assertFalse(list(self.request.transaction_root.glob("work-*.json")))

    def test_current_bound_card_takes_priority_over_old_unbound_receipt(self):
        identity = {"installation_id": self.request.installation_id,
                    "user_id": self.request.user_id, "session_id": self.request.session_id}
        state = self.module._workflow_module().new_state(identity)
        state["pending_cards"]["interaction"] = {
            "interaction_id": "card-current", "interaction_revision": 2,
            "task_key": "story-direction",
        }
        old = {"contract": "interaction.card.receipt/1", "action": "submitted",
               "status": "SUBMITTED", "installation_id": self.request.installation_id,
               "conversation_id": self.request.session_id, "interaction_id": "card-old",
               "interaction_revision": 1, "task_key": "story-direction"}
        current = {**old, "interaction_id": "card-current", "interaction_revision": 2}
        selected = self.module._unprocessed_submission(
            {"interaction_receipts": [old, current]}, identity, state,
        )
        self.assertEqual(selected["interaction_id"], "card-current")

    def test_confirmation_binding_rejects_other_task_key(self):
        identity = {"installation_id": self.request.installation_id,
                    "user_id": self.request.user_id, "session_id": self.request.session_id}
        state = self.module._workflow_module().new_state(identity)
        state["pending_cards"]["storyboard"] = {
            "version": "v1", "interaction_id": "card-storyboard",
            "interaction_revision": 1,
        }
        receipt = {"contract": "interaction.card.receipt/1", "action": "submitted",
                   "status": "SUBMITTED", "installation_id": self.request.installation_id,
                   "conversation_id": self.request.session_id, "interaction_id": "card-storyboard",
                   "interaction_revision": 1, "task_key": "script-confirm-7h30-war"}
        valid = {**receipt, "task_key": "storyboard-approval"}
        selected = self.module._unprocessed_submission(
            {"interaction_receipts": [receipt, valid]}, identity, state,
        )
        self.assertEqual(selected, valid)

    def _seed_pending_script_card(self, card_id):
        identity = {"installation_id": self.request.installation_id,
                    "user_id": self.request.user_id, "session_id": self.request.session_id}
        workflow = self.module._workflow_module()
        state, _ = workflow.propose(workflow.new_state(identity), "script", "当前剧本")
        state = workflow.register_pending_card(state, "script", "v1", {
            "state": "PENDING", "interaction_id": card_id, "interaction_revision": 1,
        })
        source = self.module._state_location(self.request.state_root, identity)
        source.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        return source

    def test_previous_release_script_card_confirms_using_trusted_receipt(self):
        old_id = "interaction-" + "a" * 32
        source = self._seed_pending_script_card(old_id)
        state = json.loads(source.read_text(encoding="utf-8"))
        workflow = self.module._workflow_module()
        state["pending_cards"].pop("script")
        state, version = workflow.propose(state, "script", "【场一】街角\n人物抬头。")
        state = workflow.register_pending_card(state, "script", version, {
            "state": "PENDING", "interaction_id": old_id, "interaction_revision": 2,
        })
        source.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        receipt, read = submitted_card_fixture(
            self.request, card_id=old_id, task_key="script-approval",
            revision=2, option_id="confirm_continue",
            option_text="确认当前版并查看分镜提纲",
        )
        receipt["installation_id"] = "previous-installation"
        read["submission_receipt"]["installation_id"] = "previous-installation"
        next_card = {**receipt, "action": "created", "status": "PENDING",
                     "answer_sha256": None, "event_id": "event-new-outline",
                     "interaction_id": "interaction-" + "c" * 32,
                     "installation_id": self.request.installation_id,
                     "version": 1,
                     "task_key": "storyboard-outline"}
        self.request.normalized_input = {"messages": [{"role": "user", "content":
            "确认当前版并查看分镜提纲"}]}
        host = SubmittedThenCreatedHost([{"text": ""}], receipt, read, next_card)
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        staged = json.loads(next(self.request.transaction_root.glob("work-*.json")).read_text(encoding="utf-8"))
        self.assertEqual(staged["confirmed"]["script"], "v2")
        self.assertEqual(staged["revisions"]["storyboard"], [])
        self.assertNotIn("script", staged["pending_cards"])
        self.assertIn("interaction", staged["pending_cards"],
                      [(name, payload) for name, payload in host.calls
                       if name in {"runtime.complete", "runtime.trace", "interaction.card.create/1"}])
        self.assertEqual(staged["pending_cards"]["interaction"]["task_key"], "storyboard-outline")
        self.assertEqual([name for name, _ in host.calls].count("interaction.card.create/1"), 1)
        self.assertFalse(any(name.startswith("aigc.") for name, _ in host.calls))
        reply = next(payload["message"]["content"] for name, payload in host.calls
                     if name == "runtime.complete")
        self.assertIn("剧本 v2 已确认", reply)
        self.assertEqual(json.loads(source.read_text(encoding="utf-8"))["confirmed"], {})

    def test_previous_release_outline_card_can_be_consumed(self):
        old_id = "interaction-" + "b" * 32
        source = self._seed_pending_script_card(old_id)
        state = json.loads(source.read_text(encoding="utf-8"))
        state["confirmed"]["script"] = "v1"
        state["revisions"]["script"][-1]["content"] = "【场一】街角\n人物抬头。"
        state["pending_cards"].pop("script")
        state["pending_cards"]["interaction"] = {
            "interaction_id": old_id, "interaction_revision": 1,
            "task_key": "storyboard-outline",
        }
        source.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        receipt, read = submitted_card_fixture(
            self.request, card_id=old_id, task_key="storyboard-outline",
            option_id="hold", option_text="暂时保留剧本",
        )
        receipt["installation_id"] = "previous-installation"
        read["submission_receipt"]["installation_id"] = "previous-installation"
        self.request.normalized_input = {"messages": [{"role": "user", "content":
            "暂时保留剧本"}]}
        host = SubmittedCardHost([{"text": "模型不应调用"}], receipt, read)
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        staged = json.loads(next(self.request.transaction_root.glob("work-*.json")).read_text(encoding="utf-8"))
        self.assertEqual(staged["confirmed"]["script"], "v1")
        self.assertEqual(staged["revisions"]["storyboard"], [])
        self.assertNotIn("interaction", staged["pending_cards"])
        self.assertEqual([name for name, _ in host.calls].count("interaction.card.create/1"), 0)
        self.assertFalse(any(name.startswith("aigc.") for name, _ in host.calls))

    def test_unbound_previous_release_receipt_is_not_actionable(self):
        identity = {"installation_id": self.request.installation_id,
                    "user_id": self.request.user_id, "session_id": self.request.session_id}
        state = self.module._workflow_module().new_state(identity)
        receipt = {"contract": "interaction.card.receipt/1", "action": "submitted",
                   "status": "SUBMITTED", "installation_id": "previous-installation",
                   "conversation_id": self.request.session_id,
                   "interaction_id": "interaction-" + "d" * 32,
                   "event_id": "old-event", "task_key": "script-approval",
                   "interaction_revision": 1}
        self.assertIsNone(self.module._unprocessed_submission(
            {"interaction_receipts": [receipt]}, identity, state,
        ))

    def test_previous_release_receipt_requires_matching_read_installation(self):
        identity = {"installation_id": self.request.installation_id,
                    "user_id": self.request.user_id, "session_id": self.request.session_id}
        receipt, read = submitted_card_fixture(self.request)
        receipt["installation_id"] = "previous-installation"
        with self.assertRaises(self.module.CandidateError):
            self.module._verified_card(read, receipt, identity)

    def test_verified_script_confirmation_updates_only_matching_version(self):
        card_id = "interaction-" + "b" * 32
        source = self._seed_pending_script_card(card_id)
        before = source.read_bytes()
        receipt, read = submitted_card_fixture(self.request, card_id=card_id)
        host = SubmittedCardHost([{"text": "模型不应调用"}], receipt, read)
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertEqual(source.read_bytes(), before)
        self.assertEqual([name for name, _ in host.calls].count("agent.execute"), 0)
        self.assertEqual([payload for name, payload in host.calls
                          if name == "interaction.card.read/1"], [{"interaction_id": card_id}])
        self.assertEqual([name for name, _ in host.calls].count("runtime.fail"), 0)
        staged = json.loads(next(self.request.transaction_root.glob("work-*.json")).read_text(encoding="utf-8"))
        self.assertEqual(staged["confirmed"]["script"], "v1")
        self.assertEqual(staged["revisions"]["script"][-1]["status"], "confirmed")
        self.assertEqual(staged["processed_interactions"], ["event:event-current"])
        self.assertNotIn("script", staged["pending_cards"])

        source.write_text(json.dumps(staged, ensure_ascii=False), encoding="utf-8")
        self.request.normalized_input = {"messages": [{"role": "user", "content": "你好"}]}
        host = SubmittedCardHost([{"text": json.dumps({"reply": "继续处理。", "stage": "brief",
                                                       "status": "awaiting_user"})}], receipt, read)
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertEqual([name for name, _ in host.calls].count("interaction.card.read/1"), 0)
        self.assertEqual([name for name, _ in host.calls].count("runtime.complete"), 1)

    def test_verified_revision_does_not_confirm_script(self):
        card_id = "interaction-" + "c" * 32
        self._seed_pending_script_card(card_id)
        receipt, read = submitted_card_fixture(self.request, card_id=card_id,
                                                option_id="revise", option_text="需要修改")
        detail_id = "interaction-" + "2" * 32
        created = {
            "contract": "interaction.card.receipt/1", "action": "created",
            "event_id": "event-details", "interaction_id": detail_id,
            "installation_id": self.request.installation_id,
            "conversation_id": self.request.session_id,
            "task_key": "script-revision-details", "interaction_revision": 1,
            "version": 1, "status": "PENDING", "answer_sha256": None,
            "occurred_at": "2026-11-07T00:02:00Z",
        }
        host = SubmittedThenCreatedHost([{"text": "模型只建补充卡"}], receipt, read, created)
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        staged = json.loads(next(self.request.transaction_root.glob("work-*.json")).read_text(encoding="utf-8"))
        self.assertEqual(staged["confirmed"], {})
        self.assertEqual(staged["revisions"]["script"][-1]["status"], "candidate")
        self.assertNotIn("script", staged["pending_cards"])
        self.assertEqual(staged["pending_cards"]["interaction"]["interaction_id"], detail_id)
        self.assertEqual(staged["processed_interactions"], ["event:event-current"])

    def test_revision_details_card_wrong_type_keeps_original_submission_pending(self):
        card_id = "interaction-" + "c" * 32
        source = self._seed_pending_script_card(card_id)
        before = source.read_bytes()
        receipt, read = submitted_card_fixture(
            self.request, card_id=card_id, option_id="revise", option_text="需要修改",
        )
        created = {
            "contract": "interaction.card.receipt/1", "action": "created",
            "event_id": "event-details", "interaction_id": "interaction-" + "2" * 32,
            "installation_id": self.request.installation_id,
            "conversation_id": self.request.session_id,
            "task_key": "script-revision-details", "interaction_revision": 1,
            "version": 1, "status": "PENDING", "answer_sha256": None,
            "occurred_at": "2026-11-07T00:02:00Z",
        }
        host = SubmittedThenCreatedHost([{"text": "模型只建补充卡"}], receipt, read,
                                        created, created_type="question_form")
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertEqual(source.read_bytes(), before)
        self.assertFalse(list(self.request.transaction_root.glob("work-*.json")))
        self.assertEqual([name for name, _ in host.calls].count("runtime.fail"), 1)

    def test_created_card_read_mismatch_does_not_bind_card(self):
        self.request.normalized_input = {"messages": [{"role": "user", "content": "给我两个故事方向选择。"}]}
        receipt = {
            "contract": "interaction.card.receipt/1", "action": "created",
            "event_id": "event-1", "interaction_id": "interaction-" + "3" * 32,
            "installation_id": self.request.installation_id,
            "conversation_id": self.request.session_id, "task_key": "story-direction",
            "interaction_revision": 1, "version": 1, "status": "PENDING",
            "answer_sha256": None, "occurred_at": "2026-11-07T00:00:00Z",
        }
        host = CreatedCardHost([{"text": "卡片已经建好"}], receipt)
        original_call = host.call

        async def mismatch(name, payload):
            result = await original_call(name, payload)
            if name == "interaction.card.read/1":
                result["status"] = "REPLACED"
            return result

        host.call = mismatch
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertFalse(list(self.request.transaction_root.glob("work-*.json")))
        self.assertEqual([name for name, _ in host.calls].count("runtime.fail"), 1)

    def test_revision_with_card_supplement_generates_new_script_candidate(self):
        card_id = "interaction-" + "3" * 32
        self._seed_pending_script_card(card_id)
        receipt, read = submitted_card_fixture(
            self.request, card_id=card_id, option_id="revise",
            option_text="需要修改", supplement="把结尾改成客户自己收好待定箱。",
        )
        candidate = {"text": json.dumps({"reply": "修订剧本候选", "stage": "script",
                                         "status": "candidate"}, ensure_ascii=False)}
        host = SubmittedCardHost([candidate], receipt, read)
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        staged = json.loads(next(self.request.transaction_root.glob("work-*.json")).read_text(encoding="utf-8"))
        self.assertEqual([name for name, _ in host.calls].count("agent.execute"), 2)
        self.assertEqual(staged["revisions"]["script"][-1]["version"], "v2")
        self.assertEqual(staged["revisions"]["script"][-1]["status"], "candidate")
        self.assertEqual(staged["confirmed"], {})

    def _seed_revision_details(self, card_id):
        identity = {"installation_id": self.request.installation_id,
                    "user_id": self.request.user_id, "session_id": self.request.session_id}
        workflow = self.module._workflow_module()
        state, _ = workflow.propose(workflow.new_state(identity), "script", "当前剧本")
        state["pending_cards"]["interaction"] = {
            "interaction_id": card_id, "interaction_revision": 1,
            "task_key": "script-revision-details",
        }
        source = self.module._state_location(self.request.state_root, identity)
        source.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        return source

    def _revision_details_submission(self, card_id, value):
        receipt, read = submitted_card_fixture(
            self.request, card_id=card_id, task_key="script-revision-details",
        )
        answer = {
            "interaction_id": card_id, "component_type": "question_form",
            "answers": [{"id": "revision", "question": "修改什么？", "value": value}],
            "submitted_at": "2026-11-07T00:01:00Z", "schema_version": 1,
        }
        receipt["answer_sha256"] = hashlib.sha256(json.dumps(
            answer, sort_keys=True, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")).hexdigest()
        read.update({"component_type": "question_form", "answer": answer,
                     "submission_receipt": receipt.copy()})
        return receipt, read

    def test_revision_choice_generates_new_script_candidate(self):
        card_id = "interaction-" + "e" * 32
        self._seed_revision_details(card_id)
        receipt, read = submitted_card_fixture(
            self.request, card_id=card_id, task_key="script-revision-details",
            option_id="revise-1", option_text="将结尾改为客户亲自收好待定箱",
        )
        candidate = {"text": json.dumps({"reply": "修订剧本", "stage": "script",
                                         "status": "candidate"}, ensure_ascii=False)}
        host = SubmittedCardHost([candidate], receipt, read)
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        staged = json.loads(next(self.request.transaction_root.glob("work-*.json")).read_text(encoding="utf-8"))
        self.assertEqual(staged["revisions"]["script"][-1]["version"], "v2")
        self.assertEqual(staged["processed_interactions"], ["event:event-current"])
        execute = next(payload for name, payload in host.calls if name == "agent.execute")
        self.assertTrue(any("客户亲自收好待定箱" in message["content"]
                            for message in execute["messages"]))

    def test_revision_details_supplement_only_generates_new_script_candidate(self):
        card_id = "interaction-" + "a" * 32
        self._seed_revision_details(card_id)
        receipt, read = submitted_card_fixture(
            self.request, card_id=card_id, task_key="script-revision-details",
            supplement="成片1秒，最多2个分镜，删去进店、点单和对话",
        )
        read["answer"]["selected"] = []
        encoded = json.dumps(read["answer"], sort_keys=True, ensure_ascii=False,
                             separators=(",", ":")).encode("utf-8")
        receipt["answer_sha256"] = hashlib.sha256(encoded).hexdigest()
        read["submission_receipt"] = receipt.copy()
        candidate = {"text": json.dumps({"reply": "修订剧本", "stage": "script",
                                         "status": "candidate"}, ensure_ascii=False)}
        host = SubmittedCardHost([candidate], receipt, read)
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        staged = json.loads(next(self.request.transaction_root.glob("work-*.json")).read_text(encoding="utf-8"))
        self.assertEqual(staged["revisions"]["script"][-1]["version"], "v2")
        self.assertEqual(staged["processed_interactions"], ["event:event-current"])
        execute = next(payload for name, payload in host.calls if name == "agent.execute")
        self.assertTrue(any("成片1秒，最多2个分镜" in message["content"]
                            for message in execute["messages"]))

    def test_confirmation_card_supplement_only_cannot_confirm_script(self):
        card_id = "interaction-" + "b" * 32
        source = self._seed_pending_script_card(card_id)
        before = source.read_bytes()
        receipt, read = submitted_card_fixture(
            self.request, card_id=card_id, task_key="script-approval",
            supplement="确认剧本",
        )
        read["answer"]["selected"] = []
        encoded = json.dumps(read["answer"], sort_keys=True, ensure_ascii=False,
                             separators=(",", ":")).encode("utf-8")
        receipt["answer_sha256"] = hashlib.sha256(encoded).hexdigest()
        read["submission_receipt"] = receipt.copy()
        host = SubmittedCardHost([{"text": "模型不应调用"}], receipt, read)
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertEqual(source.read_bytes(), before)
        self.assertFalse(list(self.request.transaction_root.glob("work-*.json")))
        self.assertEqual([name for name, _ in host.calls].count("agent.execute"), 0)

    def test_revision_choice_keep_preserves_candidate_without_model(self):
        card_id = "interaction-" + "d" * 32
        source = self._seed_revision_details(card_id)
        before = json.loads(source.read_text(encoding="utf-8"))
        receipt, read = submitted_card_fixture(
            self.request, card_id=card_id, task_key="script-revision-details",
            option_id="keep", option_text="暂时保留当前稿",
        )
        host = SubmittedCardHost([{"text": "模型不应调用"}], receipt, read)
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        staged = json.loads(next(self.request.transaction_root.glob("work-*.json")).read_text(encoding="utf-8"))
        self.assertEqual(staged["revisions"], before["revisions"])
        self.assertNotIn("interaction", staged["pending_cards"])
        self.assertEqual([name for name, _ in host.calls].count("agent.execute"), 0)

    def test_revision_choice_unknown_id_keeps_card_pending(self):
        card_id = "interaction-" + "f" * 32
        source = self._seed_revision_details(card_id)
        before = source.read_bytes()
        receipt, read = submitted_card_fixture(
            self.request, card_id=card_id, task_key="script-revision-details",
            option_id="unexpected", option_text="未知选项",
        )
        host = SubmittedCardHost([{"text": "模型不应调用"}], receipt, read)
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertEqual(source.read_bytes(), before)
        self.assertFalse(list(self.request.transaction_root.glob("work-*.json")))
        self.assertEqual([name for name, _ in host.calls].count("agent.execute"), 0)

    def test_script_candidate_auto_creates_choice_and_continue_makes_storyboard(self):
        identity = {"installation_id": self.request.installation_id,
                    "user_id": self.request.user_id, "session_id": self.request.session_id}
        workflow = self.module._workflow_module()
        state, _ = workflow.propose(workflow.new_state(identity), "brief", "厨房改造候选简报")
        source = self.module._state_location(self.request.state_root, identity)
        source.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        self.request.normalized_input = {"messages": [{"role": "user", "content": "写完整剧本"}]}
        card_id = "interaction-" + "1" * 32
        created = {
            "contract": "interaction.card.receipt/1", "action": "created",
            "event_id": "event-next", "interaction_id": card_id,
            "installation_id": self.request.installation_id,
            "conversation_id": self.request.session_id,
            "task_key": "script-approval", "interaction_revision": 1,
            "version": 1, "status": "PENDING", "answer_sha256": None,
            "occurred_at": "2026-11-08T00:00:00Z",
        }
        candidate = {"text": json.dumps({"reply": "厨房改造剧本候选", "stage": "script",
                                         "status": "candidate"}, ensure_ascii=False)}
        host = AutoChoiceHost(candidate, created)
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        staged_path = next(self.request.transaction_root.glob("work-*.json"))
        staged = json.loads(staged_path.read_text(encoding="utf-8"))
        self.assertEqual(staged["pending_cards"]["script"]["interaction_id"], card_id)
        self.assertEqual(staged["confirmed"], {})
        self.assertTrue(any("# 剧本规则" in item["content"] for name, payload in host.calls
                            if name == "agent.execute" for item in payload["messages"]))
        card_call = [payload for name, payload in host.calls if name == "agent.execute"][-1]
        self.assertEqual(card_call["execution_mode"], "candidate")
        self.assertEqual(next(payload["request"]["task_key"] for name, payload in host.calls
                              if name == "interaction.card.create/1"), "script-approval")

        shutil.copyfile(staged_path, source)
        receipt, read = submitted_card_fixture(
            self.request, card_id=card_id, task_key="script-approval",
            option_id="continue", option_text="制作分镜候选",
        )
        submit_host = SubmittedCardHost([self._valid_w06_candidate()], receipt, read)
        asyncio.run(self.module.create_runtime().handle(self.request, submit_host))
        continued = json.loads(staged_path.read_text(encoding="utf-8"))
        self.assertEqual(continued["revisions"]["storyboard"][-1]["version"], "v1")
        self.assertEqual(continued["revisions"]["storyboard"][-1]["based_on"]["script"], "v1")
        self.assertTrue(any("# 分镜规则" in item["content"] for name, payload in submit_host.calls
                            if name == "agent.execute" for item in payload["messages"]))
        self.assertNotIn("script", continued["confirmed"])
        self.assertNotIn("script", continued["pending_cards"])

    def test_confirm_continue_script_confirms_and_offers_storyboard_outline(self):
        card_id = "interaction-" + "3" * 32
        source = self._seed_pending_script_card(card_id)
        state = json.loads(source.read_text(encoding="utf-8"))
        state["revisions"]["script"][-1]["content"] = (
            "【场一】卧室-早晨\n阿宁发现旧照片。\n"
            "【场二】客厅-傍晚\n阿宁询问母亲。\n"
            "【场三】门口-夜晚\n母亲交还相册。\n"
            "【场四】卧室-夜晚\n阿宁把照片放回相册。"
        )
        source.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        receipt, read = submitted_card_fixture(
            self.request, card_id=card_id, task_key="script-approval",
            option_id="confirm_continue", option_text="确认并制作分镜候选",
        )
        host = SubmittedCardHost([self._valid_w06_candidate()], receipt, read)
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        staged = json.loads(next(self.request.transaction_root.glob("work-*.json")).read_text(encoding="utf-8"))
        self.assertEqual(staged["confirmed"]["script"], "v1")
        self.assertEqual(staged["revisions"]["storyboard"], [])
        self.assertEqual(staged["pending_cards"]["interaction"]["task_key"], "storyboard-outline")
        self.assertEqual(staged["processed_interactions"], ["event:event-current"])
        self.assertEqual([name for name, _ in host.calls].count("runtime.fail"), 0)
        self.assertFalse(any("内部 W06 规划步骤" in str(payload)
                             for name, payload in host.calls if name == "agent.execute"))
        reply = next(payload["message"]["content"] for name, payload in host.calls
                     if name == "runtime.complete")
        self.assertIn("卧室-早晨", reply)
        self.assertIn("卧室-夜晚", reply)
        card_draft = next(payload for name, payload in host.calls if name == "agent.execute"
                          and any(str(item.get("content", "")).startswith("本轮只调用一次模型")
                                  for item in payload["messages"]))
        self.assertNotIn("阿宁发现旧照片", str(card_draft))

    def test_basic_storyboard_follows_beats_across_scene_heading_styles(self):
        identity = {"installation_id": self.request.installation_id,
                    "user_id": self.request.user_id, "session_id": self.request.session_id}
        workflow = self.module._workflow_module()
        script = ("人物：阿宁和母亲。\n第一场 客厅-早晨\n"
                  "阿宁翻找盒子。她发现一张旧照片。她把照片递给母亲。\n"
                  "场景 2：门口-傍晚\n母亲停下，接过照片。")
        state, _ = workflow.propose(workflow.new_state(identity), "script", script)
        state["confirmed"]["script"] = "v1"
        result = self.module._basic_storyboard(state, workflow, self.request.state_root)
        board = result["shots"]
        shots = board["shots"]
        self.assertEqual(len(shots), 6)
        self.assertEqual([shot["scene_id"] for shot in shots],
                         ["SCENE-01"] * 4 + ["SCENE-02"] * 2)
        self.assertIn("阿宁翻找盒子", shots[1]["action"])
        self.assertIn("接过照片", shots[-1]["action"])
        self.assertEqual([shot["start_seconds"] for shot in shots],
                         [sum(item["duration_seconds"] for item in shots[:index])
                          for index in range(len(shots))])
        self.assertEqual(board["format"]["planned_duration_seconds"],
                         sum(shot["duration_seconds"] for shot in shots))
        self.assertGreater(len({shot["duration_seconds"] for shot in shots}), 1)

    def test_basic_storyboard_keeps_unheaded_script_and_merges_long_plan(self):
        identity = {"installation_id": self.request.installation_id,
                    "user_id": self.request.user_id, "session_id": self.request.session_id}
        workflow = self.module._workflow_module()
        script = "。".join(f"动作{index}" for index in range(1, 61)) + "。"
        state, _ = workflow.propose(workflow.new_state(identity), "script", script)
        state["confirmed"]["script"] = "v1"
        result = self.module._basic_storyboard(state, workflow, self.request.state_root)
        shots = result["shots"]["shots"]
        self.assertEqual(len(shots), self.module.MAX_STORYBOARD_SHOTS)
        self.assertEqual(len(result["shots"]["scenes"]), 1)
        self.assertIn("动作1", shots[0]["action"])
        self.assertIn("动作60", shots[-1]["action"])
        self.assertEqual("".join(shot["action"] for shot in shots), script)

    def test_confirm_continue_ignores_unrelated_model_candidate(self):
        card_id = "interaction-" + "3" * 32
        source = self._seed_pending_script_card(card_id)
        before = source.read_bytes()
        receipt, read = submitted_card_fixture(
            self.request, card_id=card_id, task_key="script-approval",
            option_id="confirm_continue", option_text="确认并制作分镜候选",
        )
        host = SubmittedCardHost([{"text": ""}], receipt, read)
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertEqual(source.read_bytes(), before)
        staged = json.loads(next(self.request.transaction_root.glob("work-*.json")).read_text(encoding="utf-8"))
        self.assertEqual(staged["confirmed"]["script"], "v1")
        self.assertEqual(staged["revisions"]["storyboard"], [])
        self.assertEqual(staged["pending_cards"]["interaction"]["task_key"],
                         "storyboard-outline")
        self.assertEqual([name for name, _ in host.calls].count("runtime.fail"), 0)
        self.assertEqual([name for name, _ in host.calls].count("interaction.card.create/1"), 1)

    def test_storyboard_outline_continue_creates_full_candidate(self):
        identity = {"installation_id": self.request.installation_id,
                    "user_id": self.request.user_id, "session_id": self.request.session_id}
        workflow = self.module._workflow_module()
        state, _ = workflow.propose(workflow.new_state(identity), "script",
                                    "【场一】客厅\n阿宁发现照片。")
        state["confirmed"]["script"] = "v1"
        card_id = "interaction-" + "4" * 32
        state["pending_cards"]["interaction"] = {
            "interaction_id": card_id, "interaction_revision": 1,
            "task_key": "storyboard-outline",
        }
        source = self.module._state_location(self.request.state_root, identity)
        source.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        receipt, read = submitted_card_fixture(
            self.request, card_id=card_id, task_key="storyboard-outline",
            option_id="continue", option_text="继续制作完整逐镜分镜",
        )
        host = SubmittedCardHost([self._valid_w06_candidate()], receipt, read)
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        staged = json.loads(next(self.request.transaction_root.glob("work-*.json")).read_text(encoding="utf-8"))
        board = staged["revisions"]["storyboard"][-1]
        self.assertEqual(board["based_on"]["script"], "v1")
        self.assertEqual(board["status"], "candidate")
        self.assertGreater(len(board["shots"]["shots"]), 1)
        self.assertNotIn("interaction", staged["pending_cards"])
        self.assertEqual([name for name, _ in host.calls].count("runtime.fail"), 0)

    def test_storyboard_outline_hold_keeps_confirmed_script(self):
        identity = {"installation_id": self.request.installation_id,
                    "user_id": self.request.user_id, "session_id": self.request.session_id}
        workflow = self.module._workflow_module()
        state, _ = workflow.propose(workflow.new_state(identity), "script", "【场一】客厅\n阿宁发现照片。")
        state["confirmed"]["script"] = "v1"
        card_id = "interaction-" + "4" * 32
        state["pending_cards"]["interaction"] = {
            "interaction_id": card_id, "interaction_revision": 1,
            "task_key": "storyboard-outline",
        }
        source = self.module._state_location(self.request.state_root, identity)
        source.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        receipt, read = submitted_card_fixture(
            self.request, card_id=card_id, task_key="storyboard-outline",
            option_id="hold", option_text="暂时保留剧本",
        )
        host = SubmittedCardHost([{"text": "model should not run"}], receipt, read)
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        staged = json.loads(next(self.request.transaction_root.glob("work-*.json")).read_text(encoding="utf-8"))
        self.assertEqual(staged["confirmed"]["script"], "v1")
        self.assertEqual(staged["revisions"]["storyboard"], [])
        self.assertNotIn("interaction", staged["pending_cards"])
        self.assertEqual(len(content_model_calls(host)), 0)

    def test_confirm_continue_outline_then_failure_offers_retry_card_then_resumes(self):
        card_id = "interaction-" + "3" * 32
        source = self._seed_pending_script_card(card_id)
        state = json.loads(source.read_text(encoding="utf-8"))
        state["revisions"]["script"][-1]["content"] = "\n".join(
            f"【场{index}】测试场景\n动作。" for index in range(1, 5)
        )
        source.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        receipt, read = submitted_card_fixture(
            self.request, card_id=card_id, task_key="script-approval",
            option_id="confirm_continue", option_text="确认并制作分镜候选",
        )
        outline_card = {
            "contract": "interaction.card.receipt/1", "action": "created",
            "event_id": "event-outline-created", "interaction_id": "interaction-" + "4" * 32,
            "installation_id": self.request.installation_id,
            "conversation_id": self.request.session_id,
            "task_key": "storyboard-outline", "interaction_revision": 1,
            "version": 1, "status": "PENDING", "answer_sha256": None,
            "occurred_at": "2026-11-08T00:00:00Z",
        }
        first_host = SubmittedThenCreatedHost([{"text": ""}], receipt, read, outline_card)
        asyncio.run(self.module.create_runtime().handle(self.request, first_host))
        staged_path = next(self.request.transaction_root.glob("work-*.json"))
        staged = json.loads(staged_path.read_text(encoding="utf-8"))
        self.assertEqual(staged["confirmed"]["script"], "v1")
        self.assertEqual(staged["pending_cards"]["interaction"]["task_key"], "storyboard-outline")
        self.assertEqual(staged["revisions"]["storyboard"], [])
        outline_options = next(payload["request"]["card"]["options"] for name, payload in first_host.calls
                             if name == "interaction.card.create/1")
        self.assertEqual([option["id"] for option in outline_options], ["continue", "hold"])

        shutil.copyfile(staged_path, source)
        outline_receipt, outline_read = submitted_card_fixture(
            self.request, card_id=outline_card["interaction_id"],
            task_key="storyboard-outline", option_id="continue",
            option_text="继续制作完整逐镜分镜",
        )
        outline_receipt["event_id"] = "event-outline"
        outline_read["submission_receipt"]["event_id"] = "event-outline"
        retry_card = {**outline_card, "interaction_id": "interaction-" + "5" * 32,
                      "event_id": "event-retry-created", "task_key": "storyboard-retry",
                      "interaction_revision": 2}
        failed_host = SubmittedThenCreatedHost([{"text": ""}], outline_receipt, outline_read, retry_card)
        asyncio.run(self.module.create_runtime().handle(self.request, failed_host))
        staged = json.loads(staged_path.read_text(encoding="utf-8"))
        self.assertEqual(staged["pending_cards"]["interaction"]["task_key"], "storyboard-retry")
        retry_options = next(payload["request"]["card"]["options"] for name, payload in failed_host.calls
                             if name == "interaction.card.create/1")
        self.assertEqual([option["id"] for option in retry_options], ["retry", "simplify", "hold"])

        shutil.copyfile(staged_path, source)
        retry_receipt, retry_read = submitted_card_fixture(
            self.request, card_id=retry_card["interaction_id"],
            task_key="storyboard-retry", revision=2, option_id="retry",
            option_text="重试制作分镜候选",
        )
        retry_receipt["event_id"] = "event-retry"
        retry_read["submission_receipt"]["event_id"] = "event-retry"
        retry_host = SubmittedCardHost([self._valid_w06_candidate()], retry_receipt, retry_read)
        asyncio.run(self.module.create_runtime().handle(self.request, retry_host))
        resumed = json.loads(staged_path.read_text(encoding="utf-8"))
        self.assertEqual([name for name, _ in retry_host.calls].count("runtime.fail"), 0,
                         [name for name, _ in retry_host.calls])
        self.assertTrue(resumed["revisions"]["storyboard"],
                        [payload["message"]["content"] for name, payload in retry_host.calls
                         if name == "runtime.complete"])
        self.assertEqual(resumed["revisions"]["storyboard"][-1]["version"], "v1")
        self.assertNotIn("interaction", resumed["pending_cards"])
        self.assertEqual(resumed["processed_interactions"],
                         ["event:event-current", "event:event-outline", "event:event-retry"])

    def test_storyboard_recovery_card_can_make_scene_level_candidate(self):
        identity = {"installation_id": self.request.installation_id,
                    "user_id": self.request.user_id, "session_id": self.request.session_id}
        workflow = self.module._workflow_module()
        script = "【场一】客厅-早晨\n阿宁翻找盒子。她发现照片。\n【场二】门口-傍晚\n阿宁把照片交给母亲。母亲收好。"
        state, _ = workflow.propose(workflow.new_state(identity), "script", script)
        state["confirmed"]["script"] = "v1"
        card_id = "interaction-" + "b" * 32
        state["pending_cards"]["interaction"] = {
            "interaction_id": card_id, "interaction_revision": 1,
            "task_key": "storyboard-retry",
        }
        source = self.module._state_location(self.request.state_root, identity)
        source.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        receipt, read = submitted_card_fixture(
            self.request, card_id=card_id, task_key="storyboard-retry",
            option_id="simplify", option_text="按剧本场次先做简版分镜候选",
        )
        host = SubmittedCardHost([{"text": "model should only draft next card"}], receipt, read)
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        staged = json.loads(next(self.request.transaction_root.glob("work-*.json")).read_text(encoding="utf-8"))
        board = staged["revisions"]["storyboard"][-1]
        self.assertEqual(board["based_on"]["script"], "v1")
        self.assertEqual([shot["scene_id"] for shot in board["shots"]["shots"]],
                         ["SCENE-01", "SCENE-02"])
        self.assertEqual(staged["pending_cards"]["storyboard"]["version"], "v1")
        self.assertEqual([name for name, _ in host.calls].count("runtime.fail"), 0)
        self.assertEqual(len(content_model_calls(host)), 0)

    def test_failed_storyboard_retry_issues_new_card_and_correlation_id(self):
        identity = {"installation_id": self.request.installation_id,
                    "user_id": self.request.user_id, "session_id": self.request.session_id}
        workflow = self.module._workflow_module()
        state, _ = workflow.propose(workflow.new_state(identity), "script",
                                    "【场一】客厅\n阿宁发现照片。")
        state["confirmed"]["script"] = "v1"
        old_id = "interaction-" + "b" * 32
        state["pending_cards"]["interaction"] = {
            "interaction_id": old_id, "interaction_revision": 1,
            "task_key": "storyboard-retry",
        }
        source = self.module._state_location(self.request.state_root, identity)
        source.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        receipt, read = submitted_card_fixture(
            self.request, card_id=old_id, task_key="storyboard-retry",
            option_id="retry", option_text="重试制作完整分镜候选",
        )
        next_card = {
            "contract": "interaction.card.receipt/1", "action": "created",
            "event_id": "event-next-retry", "interaction_id": "interaction-" + "c" * 32,
            "installation_id": self.request.installation_id,
            "conversation_id": self.request.session_id,
            "task_key": "storyboard-retry", "interaction_revision": 2,
            "version": 1, "status": "PENDING", "answer_sha256": None,
        }
        host = SubmittedThenCreatedHost([{"text": ""}], receipt, read, next_card)
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        staged_path = next(self.request.transaction_root.glob("work-*.json"))
        staged = json.loads(staged_path.read_text(encoding="utf-8"))
        self.assertEqual(staged["pending_cards"]["interaction"]["interaction_id"],
                         next_card["interaction_id"])
        self.assertEqual(staged["pending_cards"]["interaction"]["interaction_revision"], 2)
        self.assertEqual(staged["processed_interactions"], ["event:event-current"])
        self.assertEqual([name for name, _ in host.calls].count("interaction.card.create/1"), 1)
        reply = next(payload["message"]["content"] for name, payload in host.calls
                     if name == "runtime.complete")
        self.assertIn("新的分镜选择卡已就绪", reply)
        self.assertIn("关联 ID：invocation-test", reply)

        shutil.copyfile(staged_path, source)
        next_receipt, next_read = submitted_card_fixture(
            self.request, card_id=next_card["interaction_id"],
            task_key="storyboard-retry", revision=2, option_id="simplify",
            option_text="按剧本场次先做简版分镜候选",
        )
        next_receipt["event_id"] = "event-next-submission"
        next_read["submission_receipt"]["event_id"] = "event-next-submission"
        next_host = SubmittedCardHost([{"text": "model drafts next card"}],
                                      next_receipt, next_read)
        asyncio.run(self.module.create_runtime().handle(self.request, next_host))
        resumed = json.loads(staged_path.read_text(encoding="utf-8"))
        self.assertEqual(resumed["revisions"]["storyboard"][-1]["version"], "v1")
        self.assertEqual(resumed["processed_interactions"],
                         ["event:event-current", "event:event-next-submission"])

    def test_text_storyboard_retry_recovers_after_json_and_field_failures(self):
        identity = {"installation_id": self.request.installation_id,
                    "user_id": self.request.user_id, "session_id": self.request.session_id}
        workflow = self.module._workflow_module()
        state, _ = workflow.propose(workflow.new_state(identity), "script",
                                    "【场一】客厅\n阿宁发现照片。")
        state["confirmed"]["script"] = "v1"
        old_id = "interaction-" + "b" * 32
        state["pending_cards"]["interaction"] = {
            "interaction_id": old_id, "interaction_revision": 1,
            "task_key": "storyboard-retry",
        }
        source = self.module._state_location(self.request.state_root, identity)
        source.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        before = source.read_bytes()
        self.request.normalized_input = {"messages": [
            {"role": "user", "content": "重试制作分镜"},
        ]}
        _, old_read = submitted_card_fixture(
            self.request, card_id=old_id, task_key="storyboard-retry",
            option_id="retry", option_text="重试制作完整分镜候选",
        )
        plan = {
            "reply": "分镜规划", "characters": {"C01": "阿宁"},
            "scenes": {"L01": "客厅"}, "props": {},
            "shot_plan": [{
                "shot_id": "S01", "scene_id": "L01", "duration_seconds": 3,
                "narrative_purpose": "发现照片", "start_state": "阿宁站在客厅",
                "end_state": "阿宁拿起照片",
            }],
        }
        invalid_batch = {"shots": [{
            "shot_id": "S01", "scene_id": "L01", "duration_seconds": 3,
            "script_version": "v1", "status": "candidate", "characters": ["C01"],
            "props": [], "dialogue": [], "action": "拿起照片",
            "framing_and_camera": "近景", "sound": "脚步声",
            "generation_brief": "客厅近景，阿宁拿起照片",
            "negative_constraints": "无品牌标识",
        }]}

        class FailedBatchHost(Host):
            def __init__(self):
                super().__init__()
                self.batch_attempts = 0

            async def call(self, name, payload):
                if name == "agent.execute" and any(
                    "内部 W06 规划步骤" in str(item.get("content", ""))
                    for item in payload["messages"]
                ) and not any(str(item.get("content", "")).startswith("仅生成本批：")
                              for item in payload["messages"]):
                    self.calls.append((name, payload))
                    return {"text": json.dumps(plan, ensure_ascii=False)}
                if name == "agent.execute" and any(
                    str(item.get("content", "")).startswith("仅生成本批：")
                    for item in payload["messages"]
                ):
                    self.calls.append((name, payload))
                    self.batch_attempts += 1
                    return ({"text": '{"shots":['} if self.batch_attempts == 1 else
                            {"text": json.dumps(invalid_batch, ensure_ascii=False)})
                if name == "interaction.card.read/1" and payload["interaction_id"] == old_id:
                    self.calls.append((name, payload))
                    return old_read
                return await super().call(name, payload)

        host = FailedBatchHost()
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertEqual(source.read_bytes(), before)
        self.assertEqual(host.batch_attempts, 2)
        self.assertEqual([payload["category"] for name, payload in host.calls
                          if name == "runtime.trace" and payload.get("event") == "agent.turn.failure"],
                         ["json_parse", "field_validation"])
        self.assertEqual([name for name, _ in host.calls].count("runtime.fail"), 0)
        reply = next(payload["message"]["content"] for name, payload in host.calls
                     if name == "runtime.complete")
        self.assertIn("新的分镜选择卡已就绪", reply)
        self.assertIn("关联 ID：invocation-test", reply)
        staged = json.loads(next(self.request.transaction_root.glob("work-*.json")).read_text(encoding="utf-8"))
        self.assertEqual(staged["revisions"]["storyboard"], [])
        self.assertEqual(staged["confirmed"]["script"], "v1")
        self.assertEqual(staged["processed_interactions"], ["event:event-current"])
        self.assertEqual(staged["pending_cards"]["interaction"]["interaction_revision"], 2)

    def test_confirm_continue_storyboard_prepares_full_media_workflow(self):
        identity = {"installation_id": self.request.installation_id,
                    "user_id": self.request.user_id, "session_id": self.request.session_id}
        workflow = self.module._workflow_module()
        state, _ = workflow.propose(workflow.new_state(identity), "script", "当前剧本")
        board = self._valid_w06_candidate()
        shots = json.loads(board["text"])["shots"]
        state, _ = workflow.propose(state, "storyboard", "当前分镜", shots)
        card_id = "interaction-" + "4" * 32
        state = workflow.register_pending_card(state, "storyboard", "v1", {
            "state": "PENDING", "interaction_id": card_id, "interaction_revision": 1,
        })
        source = self.module._state_location(self.request.state_root, identity)
        source.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        receipt, read = submitted_card_fixture(
            self.request, card_id=card_id, task_key="storyboard-approval",
            option_id="confirm_continue", option_text="确认并准备完整制作工作流",
        )
        host = SubmittedCardHost([{"text": ""}], receipt, read)
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        staged = json.loads(next(self.request.transaction_root.glob("work-*.json")).read_text(encoding="utf-8"))
        self.assertEqual(staged["confirmed"]["storyboard"], "v1")
        self.assertEqual([name for name, _ in host.calls].count("agent.execute"), 1)
        call = next(payload for name, payload in host.calls if name == "agent.execute")
        instruction = call["messages"][-1]["content"]
        self.assertIn("aigc_workflow_catalog", instruction)
        self.assertIn("aigc.image.generate-submit", instruction)
        self.assertIn("aigc.video.generate-submit", instruction)
        self.assertIn("每个镜头", instruction)
        expected_ids = [shot["shot_id"] for shot in shots["shots"]]
        self.assertIn(json.dumps(expected_ids, ensure_ascii=False), instruction)
        self.assertIn(f"共 {2 * len(expected_ids)} 个生成节点", instruction)
        self.assertIn("图片输出为首帧输入", instruction)
        self.assertIn("aigc_workflow_create 一次", instruction)
        self.assertIn("不要求客户在画布手工新增节点", instruction)
        self.assertIn("不创建只有图片的半条工作流", instruction)
        self.assertEqual(call["execution_mode"], "agent_loop")
        self.assertTrue(call["recover_empty_reply"])
        self.assertNotIn("response_format", call)
        self.assertTrue(any(item["role"] == "system" and "可信选择卡已提交" in item["content"]
                            for item in call["messages"]))
        reply = next(payload["message"]["content"] for name, payload in host.calls
                     if name == "runtime.complete")
        self.assertIn("没有取得可核验的创建回执", reply)
        self.assertIn("不能确认“开始制作”卡已创建", reply)
        self.assertEqual(staged["aigc_create_attempt"], "v1")
        self.assertNotIn("aigc_workflow", staged)
        self.assertNotIn("视频已生成", reply)

        shutil.copyfile(next(self.request.transaction_root.glob("work-*.json")), source)
        self.request.normalized_input = {"messages": [{"role": "user", "content":
            "为什么没有出现开始制作卡？"}]}
        followup = Host({"text": "unused"})
        asyncio.run(self.module.create_runtime().handle(self.request, followup))
        self.assertEqual([name for name, _ in followup.calls].count("agent.execute"), 0)
        followup_reply = next(payload["message"]["content"] for name, payload in followup.calls
                              if name == "runtime.complete")
        self.assertIn("没有重复创建", followup_reply)

        changed = json.loads(source.read_text(encoding="utf-8"))
        changed, _ = workflow.propose(changed, "script", "另一版剧本")
        changed, _ = workflow.propose(changed, "storyboard", "另一版分镜", shots)
        changed["confirmed"]["storyboard"] = "v2"
        source.write_text(json.dumps(changed, ensure_ascii=False), encoding="utf-8")
        second_followup = Host({"text": "unused"})
        asyncio.run(self.module.create_runtime().handle(self.request, second_followup))
        self.assertEqual([name for name, _ in second_followup.calls].count("aigc.task.binding.resolve/1"), 1)
        self.assertNotIn("agent.execute", [name for name, _ in second_followup.calls])
        self.assertNotIn("aigc.workflow.create/1", [name for name, _ in second_followup.calls])

    def test_aigc_creation_requires_bound_result_and_snapshot(self):
        identity = {"installation_id": self.request.installation_id,
                    "user_id": self.request.user_id, "session_id": self.request.session_id}
        workflow = self.module._workflow_module()
        state, _ = workflow.propose(workflow.new_state(identity), "script", "当前剧本")
        board = self._valid_w06_candidate()
        shots = json.loads(board["text"])["shots"]
        state, _ = workflow.propose(state, "storyboard", "当前分镜", shots)
        card_id = "interaction-" + "4" * 32
        state = workflow.register_pending_card(state, "storyboard", "v1", {
            "state": "PENDING", "interaction_id": card_id, "interaction_revision": 1,
        })
        self.module._state_location(self.request.state_root, identity).write_text(
            json.dumps(state, ensure_ascii=False), encoding="utf-8")
        receipt, read = submitted_card_fixture(
            self.request, card_id=card_id, task_key="storyboard-approval",
            option_id="confirm_continue", option_text="确认并准备完整制作工作流",
        )
        created = {"event": {
            "event_type": "aigc.task.created", "material_task_id": "material-test",
            "canvas_id": "canvas-test", "installation_id": identity["installation_id"],
            "conversation_id": identity["session_id"], "content_revision": 1,
        }, "task": {"binding": {
            "material_task_id": "material-test", "canvas_id": "canvas-test",
            "installation_id": identity["installation_id"],
            "conversation_id": identity["session_id"],
        }}}

        class AigcHost(SubmittedCardHost):
            async def call(self, name, payload):
                if name == "aigc.task.snapshot/1":
                    self.calls.append((name, payload))
                    return {"contract": "aigc.task.snapshot/1", "status": "found",
                            "material_task_id": "material-test", "workflow_id": "workflow-test",
                            "canvas_id": "canvas-test", "task_status": "PENDING",
                            "task_version": 1, "submitted_asset_id": None,
                            "node_jobs": [], "generation_assets": []}
                return await super().call(name, payload)

        host = AigcHost([{"text": json.dumps(created)}], receipt, read)
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        staged = json.loads(next(self.request.transaction_root.glob("work-*.json")).read_text(encoding="utf-8"))
        self.assertEqual(staged["aigc_workflow"]["material_task_id"], "material-test")
        self.assertEqual(staged["confirmed"]["storyboard"], "v1")
        self.assertEqual([name for name, _ in host.calls].count("aigc.task.snapshot/1"), 1)
        reply = next(payload["message"]["content"] for name, payload in host.calls
                     if name == "runtime.complete")
        self.assertIn("工作流任务已创建", reply)

        shutil.copyfile(next(self.request.transaction_root.glob("work-*.json")),
                        self.module._state_location(self.request.state_root, identity))
        self.request.normalized_input = {"messages": [{"role": "user", "content":
            "没有出现‘开始制作’卡"}]}
        followup = AigcHost([{"text": "unused"}], receipt, read)
        asyncio.run(self.module.create_runtime().handle(self.request, followup))
        self.assertEqual([name for name, _ in followup.calls].count("agent.execute"), 0)
        self.assertEqual([name for name, _ in followup.calls].count("aigc.task.snapshot/1"), 1)
        followup_reply = next(payload["message"]["content"] for name, payload in followup.calls
                              if name == "runtime.complete")
        self.assertIn("客户端未显示", followup_reply)
        self.assertIn("关联 ID：invocation-test", followup_reply)

    def test_aigc_creation_extracts_one_wrapped_receipt_and_rejects_ambiguity(self):
        identity = {"installation_id": self.request.installation_id,
                    "user_id": self.request.user_id, "session_id": self.request.session_id}
        created = {"event": {
            "event_type": "aigc.task.created", "material_task_id": "material-test",
            "canvas_id": "canvas-test", "installation_id": identity["installation_id"],
            "conversation_id": identity["session_id"], "content_revision": 1,
        }, "task": {"binding": {
            "material_task_id": "material-test", "canvas_id": "canvas-test",
            "installation_id": identity["installation_id"],
            "conversation_id": identity["session_id"],
        }}}
        receipt = json.dumps(created, ensure_ascii=False)
        wrapped = {"text": "创建回执如下：\n```json\n" + receipt + "\n```"}
        self.assertEqual(self.module._created_aigc_binding(wrapped, identity, 1), {
            "material_task_id": "material-test", "canvas_id": "canvas-test",
        })
        self.assertIsNone(self.module._created_aigc_binding(
            {"text": receipt + "\n" + receipt}, identity, 1))
        self.assertIsNone(self.module._created_aigc_binding(
            {"text": receipt}, {**identity, "session_id": "another-session"}, 1))
        self.assertIsNone(self.module._created_aigc_binding({"text": ""}, identity, 1))

    def test_brief_choice_continues_to_script_and_creates_next_choice(self):
        identity = {"installation_id": self.request.installation_id,
                    "user_id": self.request.user_id, "session_id": self.request.session_id}
        source = self.module._state_location(self.request.state_root, identity)
        brief_card_id = "interaction-" + "3" * 32
        brief_card = {
            "contract": "interaction.card.receipt/1", "action": "created",
            "event_id": "event-brief-created", "interaction_id": brief_card_id,
            "installation_id": self.request.installation_id,
            "conversation_id": self.request.session_id,
            "task_key": "brief-next", "interaction_revision": 1,
            "version": 1, "status": "PENDING", "answer_sha256": None,
            "occurred_at": "2026-11-08T00:00:00Z",
        }
        brief = {"text": json.dumps({"reply": "玻璃龙原创故事方向", "stage": "brief",
                                     "status": "candidate"}, ensure_ascii=False)}
        self.request.normalized_input = {"messages": [
            {"role": "user", "content": "写一个玻璃龙短剧情，先给我方案。"}
        ]}
        creation_host = AutoChoiceAfterGeneralHost(brief, brief_card)
        asyncio.run(self.module.create_runtime().handle(self.request, creation_host))
        staged_path = next(self.request.transaction_root.glob("work-*.json"))
        staged = json.loads(staged_path.read_text(encoding="utf-8"))
        self.assertEqual(staged["pending_cards"]["interaction"]["task_key"], "brief-next")
        self.assertEqual(staged["revisions"]["brief"][-1]["content"], "玻璃龙原创故事方向")
        self.assertEqual(next(payload["request"]["task_key"] for name, payload in creation_host.calls
                              if name == "interaction.card.create/1"), "brief-next")

        shutil.copyfile(staged_path, source)
        receipt, read = submitted_card_fixture(
            self.request, card_id=brief_card_id, task_key="brief-next",
            option_id="continue", option_text="按当前方向制作剧本",
        )
        script_card = {**brief_card, "event_id": "event-script-created",
                       "interaction_id": "interaction-" + "4" * 32,
                       "task_key": "script-approval"}
        script = {"text": json.dumps({"reply": "玻璃龙剧本候选", "stage": "script",
                                      "status": "candidate"}, ensure_ascii=False)}
        submit_host = SubmittedThenCreatedHost([script], receipt, read, script_card)
        asyncio.run(self.module.create_runtime().handle(self.request, submit_host))
        continued = json.loads(staged_path.read_text(encoding="utf-8"))
        self.assertEqual(continued["revisions"]["script"][-1]["content"], "玻璃龙剧本候选")
        self.assertEqual(continued["pending_cards"]["script"]["interaction_id"],
                         script_card["interaction_id"])
        self.assertNotIn("interaction", continued["pending_cards"])
        self.assertEqual(continued["processed_interactions"], ["event:event-current"])

    def test_brief_choice_unknown_option_keeps_work_and_card(self):
        identity = {"installation_id": self.request.installation_id,
                    "user_id": self.request.user_id, "session_id": self.request.session_id}
        workflow = self.module._workflow_module()
        state, _ = workflow.propose(workflow.new_state(identity), "brief", "当前方向")
        card_id = "interaction-" + "3" * 32
        state["pending_cards"]["interaction"] = {
            "interaction_id": card_id, "interaction_revision": 1, "task_key": "brief-next",
        }
        source = self.module._state_location(self.request.state_root, identity)
        source.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        before = source.read_bytes()
        receipt, read = submitted_card_fixture(
            self.request, card_id=card_id, task_key="brief-next",
            option_id="unexpected", option_text="未知选项",
        )
        host = SubmittedCardHost([{"text": "must not run"}], receipt, read)
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertEqual(source.read_bytes(), before)
        self.assertFalse(list(self.request.transaction_root.glob("work-*.json")))
        self.assertEqual([name for name, _ in host.calls].count("agent.execute"), 0)

    def test_storyboard_candidate_auto_creates_current_version_choice(self):
        self._seed_w06_state()
        self.request.normalized_input = {"messages": [{"role": "user", "content": "制作候选分镜"}]}
        created = {
            "contract": "interaction.card.receipt/1", "action": "created",
            "event_id": "event-board-next", "interaction_id": "interaction-" + "2" * 32,
            "installation_id": self.request.installation_id,
            "conversation_id": self.request.session_id,
            "task_key": "storyboard-approval", "interaction_revision": 1,
            "version": 1, "status": "PENDING", "answer_sha256": None,
            "occurred_at": "2026-11-08T00:00:00Z",
        }
        host = AutoChoiceHost(self._valid_w06_candidate(), created)
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        staged = json.loads(next(self.request.transaction_root.glob("work-*.json")).read_text(encoding="utf-8"))
        self.assertEqual(staged["pending_cards"]["storyboard"]["interaction_id"],
                         created["interaction_id"])
        self.assertEqual(staged["confirmed"], {})
        card_call = [payload for name, payload in host.calls if name == "agent.execute"][-1]
        self.assertIn("storyboard-approval", card_call["messages"][-1]["content"])

    def test_revision_details_form_generates_only_script_candidate(self):
        card_id = "interaction-" + "6" * 32
        self._seed_revision_details(card_id)
        receipt, read = self._revision_details_submission(card_id, "结尾让客户自己收好待定箱")
        candidate = {"text": json.dumps({"reply": "修订剧本", "stage": "script",
                                         "status": "candidate"}, ensure_ascii=False)}
        host = SubmittedCardHost([candidate], receipt, read)
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        staged = json.loads(next(self.request.transaction_root.glob("work-*.json")).read_text(encoding="utf-8"))
        self.assertEqual(staged["revisions"]["script"][-1]["version"], "v2")
        self.assertEqual(staged["processed_interactions"], ["event:event-current"])
        self.assertNotIn("interaction", staged["pending_cards"])
        execute = next(payload for name, payload in host.calls if name == "agent.execute")
        self.assertEqual(execute["response_format"], "json_object")
        self.assertEqual(execute["execution_mode"], "candidate")

    def test_empty_revision_details_does_not_call_model_or_consume_event(self):
        card_id = "interaction-" + "7" * 32
        source = self._seed_revision_details(card_id)
        before = source.read_bytes()
        receipt, read = self._revision_details_submission(card_id, "  ")
        host = SubmittedCardHost([{"text": "模型不应调用"}], receipt, read)
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertEqual(source.read_bytes(), before)
        self.assertFalse(list(self.request.transaction_root.glob("work-*.json")))
        self.assertEqual([name for name, _ in host.calls].count("agent.execute"), 0)

    def test_revision_details_wrong_stage_twice_keeps_event_pending(self):
        card_id = "interaction-" + "8" * 32
        source = self._seed_revision_details(card_id)
        before = source.read_bytes()
        receipt, read = self._revision_details_submission(card_id, "修改结尾")
        wrong = {"text": json.dumps({"reply": "故事候选", "stage": "story",
                                     "status": "candidate"}, ensure_ascii=False)}
        host = SubmittedCardHost([wrong, wrong], receipt, read)
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertEqual([name for name, _ in host.calls].count("agent.execute"), 2)
        self.assertEqual(source.read_bytes(), before)
        self.assertFalse(list(self.request.transaction_root.glob("work-*.json")))

    def test_verified_direction_retries_invalid_json_once(self):
        identity = {"installation_id": self.request.installation_id,
                    "user_id": self.request.user_id, "session_id": self.request.session_id}
        card_id = "interaction-" + "4" * 32
        state = self.module._workflow_module().new_state(identity)
        state["pending_cards"]["interaction"] = {
            "interaction_id": card_id, "interaction_revision": 1,
            "task_key": "story-direction",
        }
        source = self.module._state_location(self.request.state_root, identity)
        source.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        receipt, read = submitted_card_fixture(self.request, card_id=card_id,
                                                task_key="story-direction",
                                                option_id="direction-a", option_text="早高峰")
        valid = {"text": json.dumps({"reply": "故事候选", "stage": "story",
                                     "status": "candidate"}, ensure_ascii=False)}
        host = SubmittedCardHost([{"text": "无效 JSON"}, valid], receipt, read)
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertEqual([name for name, _ in host.calls].count("agent.execute"), 2)
        self.assertEqual([name for name, _ in host.calls].count("runtime.fail"), 0)
        staged = json.loads(next(self.request.transaction_root.glob("work-*.json")).read_text(encoding="utf-8"))
        self.assertEqual(staged["revisions"]["story"][-1]["content"], "故事候选")

    def test_verified_direction_two_invalid_json_results_leave_event_pending(self):
        identity = {"installation_id": self.request.installation_id,
                    "user_id": self.request.user_id, "session_id": self.request.session_id}
        card_id = "interaction-" + "5" * 32
        state = self.module._workflow_module().new_state(identity)
        state["pending_cards"]["interaction"] = {
            "interaction_id": card_id, "interaction_revision": 1,
            "task_key": "story-direction",
        }
        source = self.module._state_location(self.request.state_root, identity)
        source.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        before = source.read_bytes()
        receipt, read = submitted_card_fixture(self.request, card_id=card_id,
                                                task_key="story-direction")
        host = SubmittedCardHost([{"text": "无效 JSON"}, {"text": "仍然无效"}], receipt, read)
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertEqual([name for name, _ in host.calls].count("agent.execute"), 2)
        self.assertEqual([name for name, _ in host.calls].count("runtime.complete"), 1)
        self.assertEqual([name for name, _ in host.calls].count("runtime.fail"), 0)
        self.assertEqual(source.read_bytes(), before)
        self.assertFalse(list(self.request.transaction_root.glob("work-*.json")))

    def test_verified_direction_selection_can_generate_one_story_candidate(self):
        identity = {"installation_id": self.request.installation_id,
                    "user_id": self.request.user_id, "session_id": self.request.session_id}
        card_id = "interaction-" + "d" * 32
        state = self.module._workflow_module().new_state(identity)
        state["pending_cards"]["interaction"] = {
            "interaction_id": card_id, "interaction_revision": 1,
            "task_key": "story-direction",
        }
        source = self.module._state_location(self.request.state_root, identity)
        source.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        receipt, read = submitted_card_fixture(self.request, card_id=card_id,
                                                task_key="story-direction",
                                                option_id="direction-a", option_text="早高峰找不到衣服")
        candidate = {"text": json.dumps({"reply": "故事候选", "stage": "story",
                                         "status": "candidate"}, ensure_ascii=False)}
        host = SubmittedCardHost([candidate], receipt, read)
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertEqual([name for name, _ in host.calls].count("interaction.card.read/1"), 1)
        self.assertEqual([name for name, _ in host.calls].count("agent.execute"), 1)
        staged = json.loads(next(self.request.transaction_root.glob("work-*.json")).read_text(encoding="utf-8"))
        self.assertEqual(staged["revisions"]["story"][-1]["content"], "故事候选")
        self.assertEqual(staged["processed_interactions"], ["event:event-current"])
        self.assertEqual(staged["pending_cards"], {})
        execute = next(payload for name, payload in host.calls if name == "agent.execute")
        self.assertEqual(execute["response_format"], "json_object")
        self.assertEqual(execute["execution_mode"], "candidate")

    def test_direction_card_after_brief_generates_script_without_another_card(self):
        identity = {"installation_id": self.request.installation_id,
                    "user_id": self.request.user_id, "session_id": self.request.session_id}
        workflow = self.module._workflow_module()
        state, _ = workflow.propose(workflow.new_state(identity), "brief", "方案 A：客户核对差价去向")
        card_id = "interaction-" + "a" * 32
        state["pending_cards"]["interaction"] = {
            "interaction_id": card_id, "interaction_revision": 1,
            "task_key": "story-direction",
        }
        source = self.module._state_location(self.request.state_root, identity)
        source.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        receipt, read = submitted_card_fixture(
            self.request, card_id=card_id, task_key="story-direction",
            option_id="direction-a", option_text="客户核对差价去向",
        )
        host = SubmittedCardHost([{"text": json.dumps({
            "reply": "原创剧本候选", "stage": "script", "status": "candidate",
        }, ensure_ascii=False)}], receipt, read)
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        execute = next(payload for name, payload in host.calls if name == "agent.execute")
        self.assertEqual(execute["response_format"], "json_object")
        self.assertEqual(execute["execution_mode"], "candidate")
        self.assertEqual([name for name, _ in host.calls].count("session.context"), 1)
        staged = json.loads(next(self.request.transaction_root.glob("work-*.json")).read_text(encoding="utf-8"))
        self.assertEqual(staged["revisions"]["script"][-1]["based_on"], {})
        self.assertEqual(staged["revisions"]["script"][-1]["content"], "原创剧本候选")
        self.assertEqual(staged["processed_interactions"], ["event:event-current"])
        self.assertEqual(staged["pending_cards"]["script"]["version"], "v1")

    def test_card_answer_hash_mismatch_fails_closed(self):
        card_id = "interaction-" + "e" * 32
        source = self._seed_pending_script_card(card_id)
        before = source.read_bytes()
        receipt, read = submitted_card_fixture(self.request, card_id=card_id)
        read["answer"]["selected"][0]["id"] = "revise"
        host = SubmittedCardHost([{"text": "模型不应调用"}], receipt, read)
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertEqual(source.read_bytes(), before)
        self.assertFalse(list(self.request.transaction_root.glob("work-*.json")))
        self.assertEqual([name for name, _ in host.calls].count("agent.execute"), 0)
        self.assertEqual([name for name, _ in host.calls].count("runtime.complete"), 1)
        self.assertEqual([payload["category"] for name, payload in host.calls
                          if name == "runtime.trace" and payload.get("event") == "agent.turn.failure"],
                         ["card_answer_mismatch"])

    def test_card_event_or_task_mismatch_fails_closed(self):
        card_id = "interaction-" + "f" * 32
        source = self._seed_pending_script_card(card_id)
        before = source.read_bytes()
        receipt, read = submitted_card_fixture(self.request, card_id=card_id)
        read["submission_receipt"]["event_id"] = "other-event"
        host = SubmittedCardHost([{"text": "模型不应调用"}], receipt, read)
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertEqual(source.read_bytes(), before)
        self.assertFalse(list(self.request.transaction_root.glob("work-*.json")))
        self.assertEqual([name for name, _ in host.calls].count("runtime.fail"), 0)

    def test_unbound_initial_card_recovers_from_missing_creation_binding(self):
        receipt, read = submitted_card_fixture(
            self.request, task_key="brief-service-type",
            option_id="full-renovation", option_text="全屋整装",
        )
        read["component_type"] = "multi_select"
        read["answer"]["component_type"] = "multi_select"
        encoded = json.dumps(read["answer"], sort_keys=True, ensure_ascii=False,
                             separators=(",", ":")).encode("utf-8")
        receipt["answer_sha256"] = hashlib.sha256(encoded).hexdigest()
        read["submission_receipt"] = receipt.copy()
        candidate = {"text": json.dumps({"reply": "装修服务类型剧本候选", "stage": "script",
                                         "status": "candidate"}, ensure_ascii=False)}
        host = SubmittedCardHost([candidate], receipt, read)
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        staged = json.loads(next(self.request.transaction_root.glob("work-*.json")).read_text(encoding="utf-8"))
        self.assertEqual(staged["revisions"]["script"][-1]["content"], "装修服务类型剧本候选")
        self.assertEqual(staged["processed_interactions"], ["event:event-current"])
        self.assertEqual([name for name, _ in host.calls].count("interaction.card.read/1"), 2)
        self.assertEqual([name for name, _ in host.calls].count("agent.execute"), 2)
        self.assertEqual(next(payload["request"]["task_key"] for name, payload in host.calls
                              if name == "interaction.card.create/1"), "script-approval")
        self.assertEqual([name for name, _ in host.calls].count("runtime.fail"), 0)

    def test_old_unbound_card_is_consumed_without_changing_work(self):
        identity = {"installation_id": self.request.installation_id,
                    "user_id": self.request.user_id, "session_id": self.request.session_id}
        state = self.module._workflow_module().new_state(identity)
        state["revisions"]["story"] = [{"version": "v1", "status": "candidate",
                                         "content": "当前故事", "based_on": {}}]
        source = self.module._state_location(self.request.state_root, identity)
        source.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        receipt, read = submitted_card_fixture(self.request, task_key="old-story-direction")
        host = SubmittedCardHost([{"text": "模型不应调用"}], receipt, read)
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        staged = json.loads(next(self.request.transaction_root.glob("work-*.json")).read_text(encoding="utf-8"))
        self.assertEqual(staged["processed_interactions"], ["event:event-current"])
        self.assertEqual(staged["revisions"]["story"], state["revisions"]["story"])
        self.assertEqual([name for name, _ in host.calls].count("agent.execute"), 0)
        reply = next(payload["message"]["content"] for name, payload in host.calls
                     if name == "runtime.complete")
        self.assertIn("这张卡已失效，当前作品未改动", reply)

    def test_unbound_approval_card_cannot_confirm_empty_work(self):
        receipt, read = submitted_card_fixture(self.request, task_key="script-approval")
        host = SubmittedCardHost([{"text": "模型不应调用"}], receipt, read)
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        staged = json.loads(next(self.request.transaction_root.glob("work-*.json")).read_text(encoding="utf-8"))
        self.assertEqual(staged["confirmed"], {})
        self.assertTrue(all(not versions for versions in staged["revisions"].values()))
        self.assertEqual([name for name, _ in host.calls].count("agent.execute"), 0)

    def test_card_read_failure_keeps_pending_candidate(self):
        card_id = "interaction-" + "1" * 32
        source = self._seed_pending_script_card(card_id)
        before = source.read_bytes()
        receipt, _ = submitted_card_fixture(self.request, card_id=card_id)
        host = SubmittedCardHost([{"text": "模型不应调用"}], receipt, read_error=True)
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertEqual(source.read_bytes(), before)
        self.assertFalse(list(self.request.transaction_root.glob("work-*.json")))
        self.assertEqual([name for name, _ in host.calls].count("runtime.complete"), 1)
        self.assertEqual([name for name, _ in host.calls].count("runtime.fail"), 0)

    def test_card_click_invalid_json_does_not_retry_without_trusted_answer(self):
        self.request.normalized_input = {"messages": [{"role": "user", "content": "已选择第一个方向。"}]}
        receipt = {
            "contract": "interaction.card.receipt/1", "action": "submitted",
            "event_id": "event-2", "interaction_id": "card-1",
            "installation_id": self.request.installation_id,
            "conversation_id": self.request.session_id, "task_key": "story-direction",
            "interaction_revision": 1, "version": 2, "status": "SUBMITTED",
            "answer_sha256": "a" * 64, "occurred_at": "2026-11-07T00:01:00Z",
        }
        host = SubmittedCardHost([{"text": "不完整的 JSON"}], receipt)
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertEqual([name for name, _ in host.calls].count("agent.execute"), 0)
        self.assertEqual([payload for name, payload in host.calls
                          if name == "interaction.card.read/1"], [{"interaction_id": "card-1"}])
        self.assertEqual([name for name, _ in host.calls].count("runtime.fail"), 0)
        self.assertEqual([name for name, _ in host.calls].count("runtime.complete"), 1)
        self.assertFalse(list(self.request.transaction_root.glob("work-*.json")))

    def test_submitted_direction_cannot_create_candidate_from_valid_model_json(self):
        self.request.normalized_input = {"messages": [{"role": "user", "content": "已选择第一个方向。"}]}
        receipt = {
            "contract": "interaction.card.receipt/1", "action": "submitted",
            "event_id": "event-direction", "interaction_id": "card-direction",
            "installation_id": self.request.installation_id,
            "conversation_id": self.request.session_id, "task_key": "story-direction",
            "interaction_revision": 1, "version": 2, "status": "SUBMITTED",
            "answer_sha256": "a" * 64, "occurred_at": "2026-11-07T00:01:00Z",
        }
        candidate = {"text": json.dumps({"reply": "第一个方向已选，生成故事。",
                                         "stage": "story", "status": "candidate"}, ensure_ascii=False)}
        host = SubmittedCardHost([candidate], receipt)
        for _ in range(2):
            host.calls.clear()
            asyncio.run(self.module.create_runtime().handle(self.request, host))
            self.assertEqual([name for name, _ in host.calls].count("agent.execute"), 0)
            self.assertEqual([name for name, _ in host.calls].count("interaction.card.read/1"), 1)
            self.assertEqual([name for name, _ in host.calls].count("runtime.complete"), 1)
            self.assertFalse(list(self.request.transaction_root.glob("work-*.json")))
            reply = next(payload["message"]["content"] for name, payload in host.calls
                         if name == "runtime.complete")
            self.assertIn("暂时无法核验", reply)

    def test_stale_confirmation_receipt_does_not_change_current_version(self):
        workflow = self.module._workflow_module()
        identity = {"installation_id": self.request.installation_id,
                    "user_id": self.request.user_id, "session_id": self.request.session_id}
        state, _ = workflow.propose(workflow.new_state(identity), "script", "旧稿")
        state, _ = workflow.propose(state, "script", "当前稿")
        source = self.module._state_location(self.request.state_root, identity)
        source.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        before = source.read_bytes()
        receipt = {
            "contract": "interaction.card.receipt/1", "action": "submitted",
            "event_id": "event-stale", "interaction_id": "card-old",
            "installation_id": self.request.installation_id,
            "conversation_id": self.request.session_id, "task_key": "script-approval",
            "interaction_revision": 1, "version": 2, "status": "SUBMITTED",
            "answer_sha256": "a" * 64, "occurred_at": "2026-11-07T00:01:00Z",
        }
        candidate = {"text": json.dumps({"reply": "旧稿已确认。",
                                         "stage": "script", "status": "candidate"}, ensure_ascii=False)}
        host = SubmittedCardHost([candidate], receipt)
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertEqual([name for name, _ in host.calls].count("runtime.complete"), 1)
        self.assertFalse(list(self.request.transaction_root.glob("work-*.json")))
        self.assertEqual(source.read_bytes(), before)

    def test_submitted_card_preempts_storyboard_generation_route(self):
        self.request.normalized_input = {"messages": [{"role": "user", "content": "已选分镜确认卡。"}]}
        receipt = {
            "contract": "interaction.card.receipt/1", "action": "submitted",
            "event_id": "event-storyboard", "interaction_id": "card-storyboard",
            "installation_id": self.request.installation_id,
            "conversation_id": self.request.session_id, "task_key": "storyboard-approval",
            "interaction_revision": 1, "version": 2, "status": "SUBMITTED",
            "answer_sha256": "a" * 64, "occurred_at": "2026-11-07T00:01:00Z",
        }
        host = SubmittedCardHost([{"text": "{}"}], receipt)
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertEqual([name for name, _ in host.calls].count("agent.execute"), 0)
        self.assertEqual([name for name, _ in host.calls].count("interaction.card.read/1"), 1)
        self.assertEqual([name for name, _ in host.calls].count("runtime.complete"), 1)
        self.assertFalse(list(self.request.transaction_root.glob("work-*.json")))

    def test_created_script_card_binds_current_version_without_new_revision(self):
        workflow = self.module._workflow_module()
        identity = {"installation_id": self.request.installation_id,
                    "user_id": self.request.user_id, "session_id": self.request.session_id}
        state, _ = workflow.propose(workflow.new_state(identity), "script", "当前剧本")
        source = self.module._state_location(self.request.state_root, identity)
        source.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        self.request.normalized_input = {"messages": [{"role": "user", "content": "确认"}]}
        receipt = {
            "contract": "interaction.card.receipt/1", "action": "created",
            "event_id": "event-script", "interaction_id": "interaction-" + "b" * 32,
            "installation_id": self.request.installation_id,
            "conversation_id": self.request.session_id, "task_key": "script-approval",
            "interaction_revision": 1, "version": 1, "status": "PENDING",
            "answer_sha256": None, "occurred_at": "2026-11-07T00:00:00Z",
        }
        host = CreatedCardHost([{"text": "not JSON"}], receipt)
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        staged = json.loads(next(self.request.transaction_root.glob("work-*.json")).read_text(encoding="utf-8"))
        self.assertEqual(staged["pending_cards"]["script"], {
            "version": "v1", "interaction_id": "interaction-" + "b" * 32, "interaction_revision": 1,
        })
        self.assertEqual(len(staged["revisions"]["script"]), 1)
        self.assertEqual(staged["confirmed"], {})
        self.assertEqual([name for name, _ in host.calls].count("runtime.complete"), 1)
        execute = next(payload for name, payload in host.calls if name == "agent.execute")
        self.assertEqual(execute["execution_mode"], "candidate")
        self.assertEqual(execute["response_format"], "json_object")
        self.assertEqual(next(payload["request"]["task_key"] for name, payload in host.calls
                              if name == "interaction.card.create/1"), "script-approval")

    def test_choice_card_tool_request_keeps_candidate_excerpt_bounded(self):
        identity = {"installation_id": self.request.installation_id,
                    "user_id": self.request.user_id, "session_id": self.request.session_id}
        state = self.module._workflow_module().new_state(identity)
        host = Host({"text": ""})
        asyncio.run(self.module._create_choice_card(
            host, "只创建一张选择卡，task_key=brief-next，interaction_revision=1。",
            identity=identity, state=state, task_key="brief-next", revision=1,
            required_option_ids=("continue", "hold"),
            candidate_excerpt="甲" * 5000,
        ))
        execute = next(payload for name, payload in host.calls if name == "agent.execute")
        user_message = next(item for item in execute["messages"] if item["role"] == "user")
        self.assertEqual(user_message["content"].count("甲"), 1200)
        self.assertNotIn("只输出一个 JSON 对象", execute["messages"][0]["content"])
        self.assertNotIn("漫剧获客超级专家：业务规则", execute["messages"][0]["content"])
        self.assertIn("只提出一个业务问题", execute["messages"][0]["content"])
        self.assertNotIn("public_stream", execute)
        self.assertEqual(execute["response_format"], "json_object")

    def test_empty_card_candidate_falls_back_to_text_without_creating_card(self):
        self.request.normalized_input = {"messages": [{"role": "user", "content":
            "帮我写一个装修短剧剧本"}]}

        class EmptyCardBusinessHost(Host):
            async def call(self, name, payload):
                if name == "agent.execute" and any(
                    str(item.get("content", "")).startswith("本轮只调用一次模型")
                    for item in payload.get("messages", [])
                ):
                    self.calls.append((name, payload))
                    return {"text": ""}
                return await super().call(name, payload)

        host = EmptyCardBusinessHost()
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        failures = [payload for name, payload in host.calls if name == "runtime.trace"
                    and payload.get("event") == "agent.turn.failure"]
        self.assertEqual([(row["phase"], row["category"], row["attempt"])
                          for row in failures], [
            ("card_validation", "card_json_parse", 1),
        ])
        self.assertEqual([name for name, _ in host.calls].count("interaction.card.create/1"), 0)
        self.assertEqual([name for name, _ in host.calls].count("runtime.complete"), 1)
        self.assertEqual([name for name, _ in host.calls].count("runtime.fail"), 0)
        complete = next(payload for name, payload in host.calls if name == "runtime.complete")
        self.assertEqual(complete["diagnostics"]["status"], "text_fallback")

    def test_confirmation_card_create_then_click_updates_only_current_script(self):
        identity = {"installation_id": self.request.installation_id,
                    "user_id": self.request.user_id, "session_id": self.request.session_id}
        workflow = self.module._workflow_module()
        state, _ = workflow.propose(workflow.new_state(identity), "script", "旧剧本")
        state, _ = workflow.propose(state, "script", "当前剧本")
        source = self.module._state_location(self.request.state_root, identity)
        source.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        self.request.normalized_input = {"messages": [{"role": "user", "content": "确认剧本 v2"}]}
        card_id = "interaction-" + "5" * 32
        created = {
            "contract": "interaction.card.receipt/1", "action": "created",
            "event_id": "event-created", "interaction_id": card_id,
            "installation_id": self.request.installation_id,
            "conversation_id": self.request.session_id, "task_key": "script-approval",
            "interaction_revision": 2, "version": 1, "status": "PENDING",
            "answer_sha256": None, "occurred_at": "2026-11-08T00:00:00Z",
        }
        create_host = CreatedCardHost([{"text": "模型只建卡"}], created)
        asyncio.run(self.module.create_runtime().handle(self.request, create_host))
        staged_path = next(self.request.transaction_root.glob("work-*.json"))
        staged = json.loads(staged_path.read_text(encoding="utf-8"))
        self.assertEqual(staged["pending_cards"]["script"]["version"], "v2")
        self.assertEqual(staged["confirmed"], {})
        shutil.copyfile(staged_path, source)

        receipt, read = submitted_card_fixture(self.request, card_id=card_id, revision=2)
        submit_host = SubmittedCardHost([{"text": "模型不应调用"}], receipt, read)
        asyncio.run(self.module.create_runtime().handle(self.request, submit_host))
        committed = json.loads(staged_path.read_text(encoding="utf-8"))
        self.assertEqual(committed["confirmed"]["script"], "v2")
        self.assertEqual(committed["revisions"]["script"][0]["status"], "candidate")
        self.assertEqual(committed["revisions"]["script"][1]["status"], "confirmed")
        self.assertNotIn("script", committed["pending_cards"])
        self.assertEqual([name for name, _ in submit_host.calls].count("agent.execute"), 0)

    def test_card_confirmation_stage_write_failure_leaves_source_unchanged(self):
        card_id = "interaction-" + "6" * 32
        source = self._seed_pending_script_card(card_id)
        before = source.read_bytes()
        receipt, read = submitted_card_fixture(self.request, card_id=card_id)
        host = SubmittedCardHost([{"text": "模型不应调用"}], receipt, read)
        with patch.object(self.module, "_stage_state", side_effect=OSError("injected stage failure")):
            asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertEqual(source.read_bytes(), before)
        self.assertFalse(list(self.request.transaction_root.glob("work-*.json")))
        self.assertEqual([name for name, _ in host.calls].count("runtime.fail"), 1)
        self.assertEqual([name for name, _ in host.calls].count("runtime.complete"), 0)

    def test_confirmation_card_is_not_recreated_when_pending(self):
        card_id = "interaction-" + "b" * 32
        self._seed_pending_script_card(card_id)
        self.request.normalized_input = {"messages": [{"role": "user", "content": "确认剧本"}]}
        host = Host({"text": "模型不应调用"})
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertEqual([name for name, _ in host.calls].count("agent.execute"), 0)
        self.assertEqual([name for name, _ in host.calls].count("runtime.complete"), 1)

    def test_old_version_confirmation_does_not_create_card(self):
        identity = {"installation_id": self.request.installation_id,
                    "user_id": self.request.user_id, "session_id": self.request.session_id}
        workflow = self.module._workflow_module()
        state, _ = workflow.propose(workflow.new_state(identity), "script", "旧剧本")
        state, _ = workflow.propose(state, "script", "当前剧本")
        source = self.module._state_location(self.request.state_root, identity)
        source.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        self.request.normalized_input = {"messages": [{"role": "user", "content": "确认剧本 v1"}]}
        host = Host({"text": "模型不应调用"})
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertEqual([name for name, _ in host.calls].count("agent.execute"), 0)
        self.assertFalse(list(self.request.transaction_root.glob("work-*.json")))
        reply = next(payload["message"]["content"] for name, payload in host.calls
                     if name == "runtime.complete")
        self.assertIn("当前剧本为 v2", reply)

    def test_confirmation_wrong_task_key_cannot_bind(self):
        identity = {"installation_id": self.request.installation_id,
                    "user_id": self.request.user_id, "session_id": self.request.session_id}
        workflow = self.module._workflow_module()
        state, _ = workflow.propose(workflow.new_state(identity), "script", "当前剧本")
        source = self.module._state_location(self.request.state_root, identity)
        source.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        before = source.read_bytes()
        self.request.normalized_input = {"messages": [{"role": "user", "content": "确认剧本"}]}
        receipt = {
            "contract": "interaction.card.receipt/1", "action": "created",
            "event_id": "event-wrong", "interaction_id": "interaction-" + "d" * 32,
            "installation_id": self.request.installation_id,
            "conversation_id": self.request.session_id, "task_key": "script-next-step",
            "interaction_revision": 1, "version": 1, "status": "PENDING",
            "answer_sha256": None, "occurred_at": "2026-11-08T00:00:00Z",
        }
        host = CreatedCardHost([{"text": "模型只建卡"}], receipt)
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertEqual(source.read_bytes(), before)
        self.assertFalse(list(self.request.transaction_root.glob("work-*.json")))
        self.assertEqual([name for name, _ in host.calls].count("interaction.card.read/1"), 0)
        self.assertEqual([name for name, _ in host.calls].count("runtime.fail"), 1)

    def test_existing_script_revision_uses_structured_candidate_without_card_tools(self):
        identity = {"installation_id": self.request.installation_id,
                    "user_id": self.request.user_id, "session_id": self.request.session_id}
        workflow = self.module._workflow_module()
        state, _ = workflow.propose(workflow.new_state(identity), "brief", "一个方向的简报")
        state, _ = workflow.propose(state, "script", "当前剧本")
        source = self.module._state_location(self.request.state_root, identity)
        source.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        self.request.normalized_input = {"messages": [{"role": "user", "content": "请修改剧本结尾"}]}
        result = {"text": json.dumps({"reply": "新版剧本结尾", "stage": "script",
                                       "status": "candidate"}, ensure_ascii=False)}
        host = Host(result)
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        execute = next(payload for name, payload in host.calls if name == "agent.execute")
        self.assertEqual(execute["response_format"], "json_object")
        self.assertEqual(execute["execution_mode"], "candidate")
        staged = json.loads(next(self.request.transaction_root.glob("work-*.json")).read_text(encoding="utf-8"))
        self.assertEqual(staged["revisions"]["script"][-1]["version"], "v2")
        self.assertEqual(staged["pending_cards"]["script"]["version"], "v2")

    def test_existing_work_freeform_revision_uses_structured_candidate(self):
        identity = {"installation_id": self.request.installation_id,
                    "user_id": self.request.user_id, "session_id": self.request.session_id}
        workflow = self.module._workflow_module()
        state, _ = workflow.propose(workflow.new_state(identity), "script", "当前剧本")
        source = self.module._state_location(self.request.state_root, identity)
        source.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        self.request.normalized_input = {"messages": [{"role": "user", "content": "把最后一句对白改短一点"}]}
        host = Host({"text": json.dumps({"reply": "已缩短对白的剧本", "stage": "script",
                                         "status": "candidate"}, ensure_ascii=False)})
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        execute = next(payload for name, payload in host.calls if name == "agent.execute")
        self.assertEqual(execute["response_format"], "json_object")
        self.assertEqual(execute["execution_mode"], "candidate")
        self.assertEqual([name for name, _ in host.calls].count("interaction.card.read/1"), 0)

    def test_explicit_choice_request_keeps_card_tool_route(self):
        identity = {"installation_id": self.request.installation_id,
                    "user_id": self.request.user_id, "session_id": self.request.session_id}
        workflow = self.module._workflow_module()
        state, _ = workflow.propose(workflow.new_state(identity), "brief", "客户简报")
        source = self.module._state_location(self.request.state_root, identity)
        source.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        self.request.normalized_input = {"messages": [{"role": "user", "content": "给我选两个故事方向"}]}
        host = Host({"text": json.dumps({"reply": "正在整理方向选择。", "stage": "brief",
                                         "status": "awaiting_user"}, ensure_ascii=False)})
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        execute = next(payload for name, payload in host.calls if name == "agent.execute")
        self.assertEqual(execute["execution_mode"], "candidate")
        self.assertEqual(next(payload["request"]["task_key"] for name, payload in host.calls
                              if name == "interaction.card.create/1"), "story-direction")

    def test_multiple_created_cards_do_not_commit_work_state(self):
        self.request.normalized_input = {"messages": [{"role": "user", "content": "想做装修短剧，服务还没定。"}]}
        receipt = {
            "contract": "interaction.card.receipt/1", "action": "created",
            "event_id": "event-one", "interaction_id": "interaction-" + "1" * 32,
            "installation_id": self.request.installation_id,
            "conversation_id": self.request.session_id, "task_key": "brief-service-type",
            "interaction_revision": 1, "version": 1, "status": "PENDING",
            "answer_sha256": None, "occurred_at": "2026-11-08T00:00:00Z",
        }
        host = CreatedCardHost([{"text": "模型建了两张卡"}], receipt, component_type="single_select")
        original_call = host.call

        async def two_cards(name, payload):
            result = await original_call(name, payload)
            if name == "session.context" and host.context_reads > 1:
                result["interaction_receipts"].append({
                    **receipt, "event_id": "event-two",
                    "interaction_id": "interaction-" + "2" * 32,
                })
            return result

        host.call = two_cards
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertEqual([name for name, _ in host.calls].count("runtime.complete"), 1)
        self.assertEqual([name for name, _ in host.calls].count("interaction.card.create/1"), 1)
        self.assertEqual([name for name, _ in host.calls].count("runtime.fail"), 0)

    def test_unbound_next_step_card_cannot_recover_as_initial_input(self):
        receipt, read = submitted_card_fixture(
            self.request, task_key="script-next-step",
            option_id="continue", option_text="进入分镜",
        )
        host = SubmittedCardHost([{"text": "模型不应调用"}], receipt, read)
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertEqual([name for name, _ in host.calls].count("agent.execute"), 0)
        staged = json.loads(next(self.request.transaction_root.glob("work-*.json")).read_text(encoding="utf-8"))
        self.assertTrue(all(not versions for versions in staged["revisions"].values()))
        self.assertEqual(staged["confirmed"], {})

    def test_generic_tool_loop_rejects_undefined_next_step_card(self):
        identity = {"installation_id": self.request.installation_id,
                    "user_id": self.request.user_id, "session_id": self.request.session_id}
        workflow = self.module._workflow_module()
        state, _ = workflow.propose(workflow.new_state(identity), "script", "当前剧本")
        source = self.module._state_location(self.request.state_root, identity)
        source.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        before = source.read_bytes()
        self.request.normalized_input = {"messages": [{"role": "user", "content": "给我选几个故事方向"}]}
        receipt = {
            "contract": "interaction.card.receipt/1", "action": "created",
            "event_id": "event-next", "interaction_id": "interaction-" + "3" * 32,
            "installation_id": self.request.installation_id,
            "conversation_id": self.request.session_id, "task_key": "script-next-step",
            "interaction_revision": 1, "version": 1, "status": "PENDING",
            "answer_sha256": None, "occurred_at": "2026-11-08T00:00:00Z",
        }
        host = CreatedCardHost([{"text": "模型建卡"}], receipt)
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertEqual(source.read_bytes(), before)
        self.assertFalse(list(self.request.transaction_root.glob("work-*.json")))
        self.assertEqual([name for name, _ in host.calls].count("interaction.card.read/1"), 0)
        self.assertEqual([name for name, _ in host.calls].count("runtime.fail"), 1)

    def test_bound_confirmation_card_unknown_choice_never_confirms(self):
        card_id = "interaction-" + "4" * 32
        self._seed_pending_script_card(card_id)
        receipt, read = submitted_card_fixture(
            self.request, card_id=card_id, option_id="unexpected",
            option_text="未知选项",
        )
        host = SubmittedCardHost([{"text": "模型不应调用"}], receipt, read)
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        staged = json.loads(next(self.request.transaction_root.glob("work-*.json")).read_text(encoding="utf-8"))
        self.assertEqual(staged["confirmed"], {})
        self.assertEqual(staged["revisions"]["script"][-1]["status"], "candidate")
        self.assertEqual([name for name, _ in host.calls].count("agent.execute"), 0)

    def test_created_script_card_wrong_revision_fails_without_state_change(self):
        workflow = self.module._workflow_module()
        identity = {"installation_id": self.request.installation_id,
                    "user_id": self.request.user_id, "session_id": self.request.session_id}
        state, _ = workflow.propose(workflow.new_state(identity), "script", "当前剧本")
        source = self.module._state_location(self.request.state_root, identity)
        source.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        self.request.normalized_input = {"messages": [{"role": "user", "content": "确认剧本"}]}
        before = source.read_bytes()
        receipt = {
            "contract": "interaction.card.receipt/1", "action": "created",
            "event_id": "event-script", "interaction_id": "card-old",
            "installation_id": self.request.installation_id,
            "conversation_id": self.request.session_id, "task_key": "script-approval",
            "interaction_revision": 2, "version": 1, "status": "PENDING",
            "answer_sha256": None, "occurred_at": "2026-11-07T00:00:00Z",
        }
        host = CreatedCardHost([{"text": "not JSON"}], receipt)
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertEqual([name for name, _ in host.calls].count("runtime.fail"), 1)
        self.assertFalse(list(self.request.transaction_root.glob("work-*.json")))
        self.assertEqual(source.read_bytes(), before)

    def test_submitted_confirmation_cannot_turn_model_text_into_confirmation(self):
        workflow = self.module._workflow_module()
        identity = {"installation_id": self.request.installation_id,
                    "user_id": self.request.user_id, "session_id": self.request.session_id}
        state, _ = workflow.propose(workflow.new_state(identity), "script", "当前剧本")
        state = workflow.register_pending_card(state, "script", "v1", {
            "state": "PENDING", "interaction_id": "card-script", "interaction_revision": 1,
        })
        source = self.module._state_location(self.request.state_root, identity)
        source.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        before = source.read_bytes()
        receipt = {
            "contract": "interaction.card.receipt/1", "action": "submitted",
            "event_id": "event-confirm", "interaction_id": "card-script",
            "installation_id": self.request.installation_id,
            "conversation_id": self.request.session_id, "task_key": "script-approval",
            "interaction_revision": 1, "version": 2, "status": "SUBMITTED",
            "answer_sha256": "a" * 64, "occurred_at": "2026-11-07T00:01:00Z",
        }
        candidate = {"text": json.dumps({"reply": "客户已确认，可以进入下一步。",
                                         "stage": "script", "status": "candidate"}, ensure_ascii=False)}
        host = SubmittedCardHost([candidate], receipt)
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertEqual([name for name, _ in host.calls].count("agent.execute"), 0)
        self.assertEqual([payload for name, payload in host.calls
                          if name == "interaction.card.read/1"], [{"interaction_id": "card-script"}])
        self.assertEqual([name for name, _ in host.calls].count("runtime.complete"), 1)
        self.assertFalse(list(self.request.transaction_root.glob("work-*.json")))
        self.assertEqual(source.read_bytes(), before)
        reply = next(payload["message"]["content"] for name, payload in host.calls
                     if name == "runtime.complete")
        self.assertIn("暂时无法核验", reply)

    def _seed_w06_state(self):
        identity = {"installation_id": self.request.installation_id,
                    "user_id": self.request.user_id, "session_id": self.request.session_id}
        workflow = self.module._workflow_module()
        state = workflow.new_state(identity)
        state, _ = workflow.propose(state, "story", "历史故事候选")
        for number in range(1, 4):
            state, _ = workflow.propose(state, "script", f"剧本候选 {number}")
            state, _ = workflow.propose(state, "design", f"设定候选 {number}")
        source = self.module._state_location(self.request.state_root, identity)
        source.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        self.request.normalized_input = {"messages": [{"role": "user", "content": (
            "请基于当前保存的 script v3 和 design v3，为《五分钟》制作 W06 分镜候选。"
            "只做分镜，不进入 W07，不调用 AIGC。"
        )}]}
        return source, source.read_bytes()

    def _valid_w06_candidate(self):
        shots = json.loads((Path(__file__).parent / "fixtures" / "quote-gap" / "shots.json").read_text(encoding="utf-8"))
        return {"text": json.dumps({
            "reply": "完整分镜候选", "stage": "storyboard", "status": "candidate", "shots": shots,
        }, ensure_ascii=False)}

    def test_w06_request_with_negated_design_change_accepts_storyboard(self):
        source, before = self._seed_w06_state()
        self.request.normalized_input = {"messages": [{"role": "user", "content": (
            "请制作《五分钟》的 W06 候选分镜。读取本任务已保存的 script v3 和 design v3，"
            "不修改剧本或设定。保持四场结构，只交候选分镜，不调用 AIGC，不进入 W07。"
        )}]}
        host = Host(self._valid_w06_candidate())
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertEqual(source.read_bytes(), before)
        self.assertEqual(len(content_model_calls(host)), 5)
        self.assertTrue(all(payload.get("response_format") == "json_object" and payload.get("execution_mode") == "candidate"
                            for payload in content_model_calls(host)))
        self.assertEqual([name for name, _ in host.calls].count("runtime.complete"), 1)
        self.assertEqual([name for name, _ in host.calls].count("runtime.fail"), 0)
        staged = json.loads(next(self.request.transaction_root.glob("work-*.json")).read_text(encoding="utf-8"))
        self.assertEqual(staged["revisions"]["storyboard"][-1]["based_on"],
                         {"script": "v3", "design": "v3"})

    def test_w06_request_with_negated_design_change_retries_empty_text(self):
        self._seed_w06_state()
        self.request.normalized_input = {"messages": [{"role": "user", "content": (
            "请制作《五分钟》的 W06 候选分镜。读取 script v3 和 design v3，不修改剧本或设定。"
            "只交候选分镜，不调用 AIGC，不进入 W07。"
        )}]}
        host = SequenceHost([{"thinking": "synthetic internal content"}, self._valid_w06_candidate()])
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertEqual(len(content_model_calls(host)), 6)
        self.assertEqual([name for name, _ in host.calls].count("runtime.complete"), 1)
        self.assertEqual([name for name, _ in host.calls].count("runtime.fail"), 0)
        retry = [payload for name, payload in host.calls if name == "agent.execute"][1]
        self.assertIn("上一份内部 JSON 无效", retry["messages"][0]["content"])

    def test_w06_text_blocks_with_real_empty_reply_retry(self):
        source, before = self._seed_w06_state()
        self.request.normalized_input = {"messages": [{"role": "user", "content": [
            {"type": "text", "text": "请制作《五分钟》的 W06 候选分镜。读取 script v3 和 design v3，"},
            {"type": "text", "text": "不修改剧本或设定；只交候选分镜，不调用 AIGC。"},
        ]}]}
        host = SequenceHost([{"text": "", "thinking": "synthetic internal content"}, self._valid_w06_candidate()])
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertEqual(source.read_bytes(), before)
        self.assertEqual(len(content_model_calls(host)), 6)
        retry = [payload for name, payload in host.calls if name == "agent.execute"][1]
        self.assertIn("上一份内部 JSON 无效", retry["messages"][0]["content"])
        self.assertEqual([name for name, _ in host.calls].count("runtime.complete"), 1)

    def test_w06_continuation_routes_directly_and_retries_empty_reply(self):
        source, before = self._seed_w06_state()
        self.request.normalized_input = {"messages": [{"role": "user", "content": "按现有设定继续下一步。"}]}
        host = SequenceHost([{"text": "", "thinking": "synthetic internal content"}, self._valid_w06_candidate()])
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertEqual(source.read_bytes(), before)
        self.assertEqual(len(content_model_calls(host)), 6)
        self.assertEqual([name for name, _ in host.calls].count("runtime.complete"), 1)
        retry = [payload for name, payload in host.calls if name == "agent.execute"][1]
        self.assertIn("上一份内部 JSON 无效", retry["messages"][0]["content"])

    def test_w06_continuation_retry_rejects_wrong_stage(self):
        source, before = self._seed_w06_state()
        self.request.normalized_input = {"messages": [{"role": "user", "content": "按现有设定继续下一步。"}]}
        wrong = {"text": json.dumps({"reply": "误写剧本", "stage": "script", "status": "candidate"})}
        host = SequenceHost([{"text": "", "thinking": "synthetic internal content"}, wrong])
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertEqual(source.read_bytes(), before)
        self.assertEqual([name for name, _ in host.calls].count("runtime.fail"), 1)
        self.assertFalse(list(self.request.transaction_root.iterdir()))

    def test_negated_w06_continuation_does_not_retry(self):
        source, before = self._seed_w06_state()
        self.request.normalized_input = {"messages": [{"role": "user", "content": "下一步先不要制作 W06 分镜，只核对设定。"}]}
        host = Host({"text": "", "thinking": "synthetic internal content"})
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertEqual(source.read_bytes(), before)
        self.assertEqual([name for name, _ in host.calls].count("agent.execute"), 2)
        self.assertEqual([name for name, _ in host.calls].count("runtime.fail"), 0)
        self.assertEqual([name for name, _ in host.calls].count("runtime.complete"), 1)
        self.assertFalse(list(self.request.transaction_root.glob("work-*.json")))

    def test_w06_request_does_not_commit_wrong_stage(self):
        source, before = self._seed_w06_state()
        self.request.normalized_input = {"messages": [{"role": "user", "content": (
            "请制作《五分钟》的 W06 候选分镜，基于 script v3 和 design v3，不修改剧本或设定。"
        )}]}
        wrong = {"text": json.dumps({"reply": "误写成设定", "stage": "design", "status": "candidate"})}
        host = SequenceHost([wrong, self._valid_w06_candidate()])
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertEqual(source.read_bytes(), before)
        self.assertEqual([name for name, _ in host.calls].count("runtime.complete"), 1)
        staged = json.loads(next(self.request.transaction_root.glob("work-*.json")).read_text(encoding="utf-8"))
        self.assertEqual(len(staged["revisions"]["design"]), 3)
        self.assertEqual(staged["revisions"]["storyboard"][-1]["based_on"],
                         {"script": "v3", "design": "v3"})

    def test_w06_thinking_only_retries_once_and_stages_one_storyboard(self):
        source, before = self._seed_w06_state()
        host = SequenceHost([{"thinking": "synthetic internal content"}, self._valid_w06_candidate()])
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertEqual(source.read_bytes(), before)
        self.assertEqual(len(content_model_calls(host)), 6)
        self.assertEqual([name for name, _ in host.calls].count("runtime.complete"), 1)
        self.assertEqual([name for name, _ in host.calls].count("runtime.fail"), 0)
        execute = content_model_calls(host)
        without_guide = lambda items: [item for item in items
            if not str(item["content"]).startswith("Current capability guide: ")]
        self.assertEqual(without_guide(execute[0]["messages"]),
                         without_guide(execute[1]["messages"])[1:])
        self.assertIn("上一份内部 JSON 无效", execute[1]["messages"][0]["content"])
        self.assertEqual([payload["category"] for name, payload in host.calls
                          if name == "runtime.trace" and payload.get("event") == "agent.turn.failure"],
                         ["model_response_shape"])
        staged = json.loads(next(self.request.transaction_root.glob("work-*.json")).read_text(encoding="utf-8"))
        self.assertEqual([item["version"] for item in staged["revisions"]["storyboard"]], ["v1"])
        self.assertEqual(staged["revisions"]["storyboard"][-1]["based_on"], {"script": "v3", "design": "v3"})
        self.assertEqual(len(staged["revisions"]["story"]), 1)
        self.assertEqual(len(staged["revisions"]["script"]), 3)
        self.assertEqual(len(staged["revisions"]["design"]), 3)

    def test_w06_transient_model_call_error_retries_without_partial_state(self):
        source, before = self._seed_w06_state()

        class TransientModelHost(SequenceHost):
            def __init__(self, result):
                super().__init__([result])
                self.failed_once = False

            async def call(self, name, payload):
                if name == "agent.execute" and not self.failed_once and any(
                    "内部 W06 规划步骤" in str(item.get("content", ""))
                    for item in payload.get("messages", [])
                ):
                    self.calls.append((name, payload))
                    self.failed_once = True
                    raise OSError("temporary model transport failure")
                return await super().call(name, payload)

        host = TransientModelHost(self._valid_w06_candidate())
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertEqual(source.read_bytes(), before)
        self.assertEqual([name for name, _ in host.calls].count("runtime.fail"), 0)
        self.assertEqual([name for name, _ in host.calls].count("runtime.complete"), 1)
        self.assertIn({"event": "agent.turn.failure", "phase": "model_call",
                       "category": "model_call_unavailable", "attempt": 1},
                      [payload for name, payload in host.calls if name == "runtime.trace"])
        staged = json.loads(next(self.request.transaction_root.glob("work-*.json")).read_text(encoding="utf-8"))
        self.assertEqual(staged["revisions"]["storyboard"][-1]["version"], "v1")

    def test_w06_empty_text_uses_same_recovery_path(self):
        self._seed_w06_state()
        host = SequenceHost([{"thinking": "synthetic internal content", "text": "  "}, self._valid_w06_candidate()])
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertEqual(len(content_model_calls(host)), 6)
        self.assertEqual([name for name, _ in host.calls].count("runtime.complete"), 1)
        failures = [payload for name, payload in host.calls
                    if name == "runtime.trace" and payload.get("event") == "agent.turn.failure"]
        self.assertEqual([(item["category"], item["attempt"]) for item in failures],
                         [("model_response_shape", 1)])

    def test_w06_two_thinking_only_outputs_fail_without_staging(self):
        source, before = self._seed_w06_state()
        host = SequenceHost([{"thinking": "first"}, {"thinking": "second"}])
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertEqual(source.read_bytes(), before)
        self.assertEqual([name for name, _ in host.calls].count("agent.execute"), 2)
        self.assertEqual([name for name, _ in host.calls].count("runtime.fail"), 1)
        self.assertEqual([name for name, _ in host.calls].count("runtime.complete"), 0)
        self.assertFalse(list(self.request.transaction_root.iterdir()))
        failures = [payload for name, payload in host.calls
                    if name == "runtime.trace" and payload.get("event") == "agent.turn.failure"]
        self.assertEqual([(item["phase"], item["category"], item["attempt"]) for item in failures],
                         [("model_validation", "model_response_shape", 1),
                          ("model_validation", "model_response_shape", 2)])
        self.assertTrue(all(set(item) == {"event", "phase", "category", "attempt"} for item in failures))

    def test_w06_invalid_json_retries_once_then_fails_without_staging(self):
        self._seed_w06_state()
        host = Host({"text": '{"reply":"unfinished'})
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertEqual([name for name, _ in host.calls].count("agent.execute"), 2)
        self.assertEqual([name for name, _ in host.calls].count("runtime.fail"), 1)
        self.assertFalse(list(self.request.transaction_root.iterdir()))

    def test_w06_json_retry_uses_current_work_without_old_chat(self):
        source, before = self._seed_w06_state()
        self.request.normalized_input = {"messages": [
            {"role": "assistant", "content": "历史长回复，不应再次进入分镜模型输入"},
            {"role": "user", "content": "按当前剧本继续做候选分镜和逐镜生成要求，先不要正式确认或生成图片视频。"},
        ]}
        host = SequenceHost([
            {"text": '{"reply":"unfinished'},
            self._valid_w06_candidate(),
        ])
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertEqual(source.read_bytes(), before)
        self.assertEqual([name for name, _ in host.calls].count("runtime.complete"), 1)
        self.assertEqual([name for name, _ in host.calls].count("runtime.fail"), 0)
        calls = content_model_calls(host)
        self.assertEqual(len(calls), 6)
        for payload in calls:
            contents = [item["content"] for item in payload["messages"]]
            self.assertNotIn("历史长回复，不应再次进入分镜模型输入", contents)
            self.assertTrue(any("剧本候选 3" in content for content in contents))
            self.assertTrue(any("按当前剧本继续做候选分镜和逐镜生成要求，先不要正式确认或生成图片视频" in content
                                for content in contents))
        self.assertEqual([item["attempt"] for name, item in host.calls
                          if name == "runtime.trace" and item.get("category") == "json_parse"], [1])

    def test_w06_production_empty_then_malformed_plan_is_atomic(self):
        source, before = self._seed_w06_state()
        host = SequenceHost([{"text": "", "thinking": "internal"}, {"text": '{"reply":"unfinished'}])
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertEqual(source.read_bytes(), before)
        self.assertEqual([name for name, _ in host.calls].count("agent.execute"), 2)
        self.assertEqual([name for name, _ in host.calls].count("runtime.complete"), 0)
        self.assertEqual([name for name, _ in host.calls].count("runtime.fail"), 1)
        self.assertFalse(list(self.request.transaction_root.iterdir()))
        failures = [payload["category"] for name, payload in host.calls
                    if name == "runtime.trace" and payload.get("event") == "agent.turn.failure"]
        self.assertEqual(failures, ["model_response_shape", "json_parse"])

    def test_w06_malformed_batch_recovers_without_partial_revision(self):
        source, before = self._seed_w06_state()

        class MalformedFirstBatchHost(Host):
            def __init__(self, candidate):
                super().__init__(candidate)
                self.batch_failed = False

            async def call(self, name, payload):
                if name == "agent.execute" and not self.batch_failed and any(
                    isinstance(item.get("content"), str) and item["content"].startswith("仅生成本批：")
                    for item in payload["messages"]
                ):
                    self.batch_failed = True
                    self.calls.append((name, payload))
                    return {"text": '{"shots":['}
                return await super().call(name, payload)

        host = MalformedFirstBatchHost(self._valid_w06_candidate())
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertEqual(source.read_bytes(), before)
        self.assertEqual(len(content_model_calls(host)), 6)
        self.assertEqual([name for name, _ in host.calls].count("runtime.complete"), 1)
        staged = json.loads(next(self.request.transaction_root.glob("work-*.json")).read_text(encoding="utf-8"))
        self.assertEqual(len(staged["revisions"]["storyboard"]), 1)

    def test_w06_null_dialogue_and_reference_aliases_are_normalized(self):
        source, before = self._seed_w06_state()
        result = json.loads(self._valid_w06_candidate()["text"])
        first = result["shots"]["shots"][0]
        first["dialogue"] = None
        first["character_ids"] = first.pop("characters")
        first["prop_ids"] = first.pop("props")
        host = Host({"text": json.dumps(result, ensure_ascii=False)})
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertEqual(source.read_bytes(), before)
        staged = json.loads(next(self.request.transaction_root.glob("work-*.json")).read_text(encoding="utf-8"))
        shot = staged["revisions"]["storyboard"][-1]["shots"]["shots"][0]
        self.assertEqual(shot["dialogue"], [])
        self.assertEqual(shot["characters"], ["C01", "C02"])
        self.assertEqual(shot["narrative_purpose"], shot["visual"])
        self.assertEqual(shot["start_state"], shot["visual"])
        self.assertEqual(shot["end_state"], shot["action"])
        self.assertNotIn("character_ids", shot)
        self.assertNotIn("prop_ids", shot)

    def test_w06_unknown_aliased_reference_fails_without_staging(self):
        source, before = self._seed_w06_state()
        result = json.loads(self._valid_w06_candidate()["text"])
        first = result["shots"]["shots"][0]
        first["character_ids"] = ["UNKNOWN"]
        first.pop("characters")
        host = Host({"text": json.dumps(result, ensure_ascii=False)})
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertEqual(source.read_bytes(), before)
        self.assertEqual([name for name, _ in host.calls].count("runtime.fail"), 1)
        self.assertFalse(list(self.request.transaction_root.iterdir()))

    def test_w06_plan_shot_limit_rejects_unbounded_cost(self):
        self._seed_w06_state()
        plan = {
            "reply": "候选", "characters": {"C01": "人物"}, "scenes": {"L01": "场景"}, "props": {},
            "shot_plan": [{"shot_id": f"S{i:02d}", "scene_id": "L01", "duration_seconds": 3}
                          for i in range(self.module.MAX_STORYBOARD_SHOTS + 1)],
        }
        host = Host({"text": json.dumps(plan, ensure_ascii=False)})
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertEqual([name for name, _ in host.calls].count("agent.execute"), 2)
        self.assertEqual([name for name, _ in host.calls].count("runtime.fail"), 1)
        self.assertFalse(list(self.request.transaction_root.iterdir()))

    def test_w06_plan_requires_shot_purpose_and_batch_visible_states(self):
        workflow = self.module._workflow_module()
        state = workflow.new_state({
            "installation_id": self.request.installation_id,
            "user_id": self.request.user_id,
            "session_id": self.request.session_id,
        })
        plan = {
            "reply": "分镜候选", "characters": {"C01": "人物"},
            "scenes": {"L01": "房间"}, "props": {},
            "shot_plan": [{
                "shot_id": "S01", "scene_id": "L01", "duration_seconds": 3,
                "narrative_purpose": "让观众发现问题",
                "start_state": "柜门半开，人物站在柜前",
                "end_state": "人物拿出压在衣服下的衬衫",
            }],
        }
        checked = self.module._validate_storyboard_plan(plan, state, workflow)
        self.assertEqual(set(checked["shot_plan"][0]), {
            "shot_id", "scene_id", "duration_seconds", "narrative_purpose",
        })
        invalid = json.loads(json.dumps(plan, ensure_ascii=False))
        invalid["shot_plan"][0]["narrative_purpose"] = " "
        with self.assertRaises(self.module.CandidateError):
            self.module._validate_storyboard_plan(invalid, state, workflow)
        for field in ("start_state", "end_state"):
            batch = {"shots": [{
                "shot_id": "S01", "scene_id": "L01", "duration_seconds": 3,
                "script_version": "v1", "status": "candidate", "characters": [],
                "props": [], "dialogue": [], "narrative_purpose": "让观众发现问题",
                "start_state": "柜门半开", "end_state": "人物拿出衬衫",
                "visual": "人物在柜前", "action": "拿出衬衫", "framing_and_camera": "近景",
                "sound": "环境声", "generation_brief": "柜前近景，拿出衬衫",
                "negative_constraints": "无品牌标识",
            }]}
            batch["shots"][0][field] = " "
            with self.subTest(field=field), self.assertRaises(self.module.CandidateError):
                self.module._validate_storyboard_batch(batch, plan["shot_plan"], "v1")

    def test_explicit_two_shot_scope_rejects_four_shot_candidate(self):
        limits = self.module._explicit_shot_limits("只做两个镜头，每段计划2秒，总长4秒")
        self.assertEqual(limits, {"count": 2, "duration_seconds": 2.0})
        self.assertEqual(self.module._explicit_shot_limits("制作 W06 分镜"),
                         {"count": None, "duration_seconds": None})
        workflow = self.module._workflow_module()
        state = workflow.new_state({
            "installation_id": self.request.installation_id,
            "user_id": self.request.user_id,
            "session_id": self.request.session_id,
        })
        plan = {
            "reply": "两镜候选", "characters": {"C01": "人物"},
            "scenes": {"L01": "房间"}, "props": {},
            "shot_plan": [
                {"shot_id": f"S{i:02d}", "scene_id": "L01",
                 "duration_seconds": 2, "narrative_purpose": f"动作 {i}"}
                for i in range(1, 5)
            ],
        }
        with self.assertRaises(self.module.CandidateError):
            self.module._validate_storyboard_plan(plan, state, workflow, limits)
        plan["shot_plan"] = plan["shot_plan"][:2]
        self.assertEqual(len(self.module._validate_storyboard_plan(
            plan, state, workflow, limits)["shot_plan"]), 2)
        plan["shot_plan"][0]["duration_seconds"] = 3
        with self.assertRaises(self.module.CandidateError):
            self.module._validate_storyboard_plan(plan, state, workflow, limits)

    def test_confirmed_storyboard_accepts_complete_candidate_from_plan_call(self):
        workflow = self.module._workflow_module()
        state, _ = workflow.propose(workflow.new_state({
            "installation_id": self.request.installation_id,
            "user_id": self.request.user_id, "session_id": self.request.session_id,
        }), "script", "【场一】客厅\n阿宁发现照片。")
        state["confirmed"]["script"] = "v1"
        host = type("ModelHost", (), {})()
        async def model_call(name, payload):
            return (stage_fixture(payload["stage"])
                    if name == "capability.stage.enter/1"
                    else self._valid_w06_candidate())
        host.call = AsyncMock(side_effect=model_call)

        result = asyncio.run(self.module._generate_storyboard(
            host, [{"role": "user", "content": "继续制作完整逐镜分镜"}],
            state, workflow, self.request.state_root,
        ))

        self.assertEqual(result["stage"], "storyboard")
        self.assertEqual(result["reply"], "完整分镜候选")
        self.assertEqual(host.call.await_count, 2)

    def test_storyboard_batch_recovers_shot_by_shot_after_invalid_json(self):
        workflow = self.module._workflow_module()
        state, _ = workflow.propose(workflow.new_state({
            "installation_id": self.request.installation_id,
            "user_id": self.request.user_id, "session_id": self.request.session_id,
        }), "script", "【场一】客厅\n阿宁依次取出三件物品。")
        state["confirmed"]["script"] = "v1"
        rows = [{"shot_id": f"S{i:02d}", "scene_id": "L01",
                 "duration_seconds": 2, "narrative_purpose": f"展示物品 {i}"}
                for i in range(1, 4)]
        plan = {"reply": "三镜候选", "characters": {"C01": "阿宁"},
                "scenes": {"L01": "客厅"}, "props": {}, "shot_plan": rows}
        calls = []

        async def model_call(name, payload):
            calls.append((name, payload))
            if name == "capability.stage.enter/1":
                return stage_fixture(payload["stage"])
            if name == "runtime.trace":
                return {}
            batch = next((item["content"] for item in payload["messages"]
                          if str(item.get("content", "")).startswith("仅生成本批：")), None)
            if batch is None:
                return {"text": json.dumps(plan, ensure_ascii=False)}
            expected = json.loads(batch.removeprefix("仅生成本批："))
            if len(expected) > 1:
                return {"text": '{"shots":['}
            row = expected[0]
            shot = {**row, "script_version": "v1", "status": "candidate",
                    "characters": ["C01"], "props": [], "dialogue": [],
                    "start_state": "阿宁在客厅", "end_state": "阿宁拿起物品",
                    "visual": "阿宁与物品", "action": "拿起物品", "framing_and_camera": "近景",
                    "sound": "环境声", "generation_brief": "客厅近景，阿宁拿起物品",
                    "negative_constraints": "无品牌标识"}
            return {"text": json.dumps({"shots": [shot]}, ensure_ascii=False)}

        host = type("ModelHost", (), {})()
        host.call = model_call
        result = asyncio.run(self.module._generate_storyboard(
            host, [{"role": "user", "content": "继续制作完整逐镜分镜"}],
            state, workflow, self.request.state_root))
        self.assertEqual([shot["shot_id"] for shot in result["shots"]["shots"]],
                         ["S01", "S02", "S03"])
        self.assertEqual(len([payload for name, payload in calls
                              if name == "agent.execute"]), 6)
        self.assertEqual(state["revisions"]["storyboard"], [])

    def test_storyboard_batch_retries_unknown_character_before_assembly(self):
        workflow = self.module._workflow_module()
        state, _ = workflow.propose(workflow.new_state({
            "installation_id": self.request.installation_id,
            "user_id": self.request.user_id, "session_id": self.request.session_id,
        }), "script", "【场一】客厅\n阿宁发现照片。")
        state["confirmed"]["script"] = "v1"
        row = {"shot_id": "S01", "scene_id": "L01", "duration_seconds": 3,
               "narrative_purpose": "发现照片"}
        plan = {"reply": "一镜候选", "characters": {"C01": "阿宁"},
                "scenes": {"L01": "客厅"}, "props": {}, "shot_plan": [row]}
        shot = {**row, "script_version": "v1", "status": "candidate",
                "characters": ["C01"], "props": [], "dialogue": [],
                "start_state": "阿宁站在客厅", "end_state": "阿宁拿起照片",
                "visual": "客厅里的阿宁", "action": "拿起照片",
                "framing_and_camera": "中景", "sound": "环境声",
                "generation_brief": "客厅中景，阿宁发现照片",
                "negative_constraints": "无品牌标识"}
        calls = []

        async def model_call(name, payload):
            if name == "capability.stage.enter/1":
                return stage_fixture(payload["stage"])
            if name == "runtime.trace":
                return {}
            calls.append(payload)
            if len(calls) == 1:
                return {"text": json.dumps(plan, ensure_ascii=False)}
            candidate = {**shot, "characters": ["UNKNOWN"]} if len(calls) == 2 else shot
            return {"text": json.dumps({"shots": [candidate]}, ensure_ascii=False)}

        host = type("ModelHost", (), {})()
        host.call = model_call
        result = asyncio.run(self.module._generate_storyboard(
            host, [{"role": "user", "content": "继续制作完整逐镜分镜"}],
            state, workflow, self.request.state_root))

        self.assertEqual(len(calls), 3)
        self.assertEqual(result["shots"]["shots"][0]["characters"], ["C01"])
        self.assertIn("只能引用本轮定义中的 ID", calls[2]["messages"][0]["content"])

    def test_storyboard_single_shot_failure_keeps_existing_state(self):
        workflow = self.module._workflow_module()
        state, _ = workflow.propose(workflow.new_state({
            "installation_id": self.request.installation_id,
            "user_id": self.request.user_id, "session_id": self.request.session_id,
        }), "script", "【场一】客厅\n阿宁取出两件物品。")
        state["confirmed"]["script"] = "v1"
        before = json.dumps(state, ensure_ascii=False, sort_keys=True)
        plan = {"reply": "两镜候选", "characters": {"C01": "阿宁"},
                "scenes": {"L01": "客厅"}, "props": {}, "shot_plan": [
                    {"shot_id": f"S{i:02d}", "scene_id": "L01",
                     "duration_seconds": 2, "narrative_purpose": f"展示物品 {i}"}
                    for i in range(1, 3)]}

        async def model_call(name, payload):
            if name == "runtime.trace":
                return {}
            if any(str(item.get("content", "")).startswith("仅生成本批：")
                   for item in payload["messages"]):
                return {"text": '{"shots":['}
            return {"text": json.dumps(plan, ensure_ascii=False)}

        host = type("ModelHost", (), {})()
        host.call = model_call
        with self.assertRaises(self.module.CandidateError):
            asyncio.run(self.module._generate_storyboard(
                host, [{"role": "user", "content": "继续制作完整逐镜分镜"}],
                state, workflow, self.request.state_root))
        self.assertEqual(json.dumps(state, ensure_ascii=False, sort_keys=True), before)

    def test_single_complete_json_fence_is_accepted(self):
        value = self.module._decode_model_object({"text": '```json\n{"reply":"候选"}\n```'})
        self.assertEqual(value, {"reply": "候选"})
        with self.assertRaises(self.module.CandidateError):
            self.module._decode_model_object({"text": 'prefix\n```json\n{}\n```'})

    def test_complete_storyboard_candidate_keeps_design_scene_coverage(self):
        workflow = self.module._workflow_module()
        state, _ = workflow.propose(workflow.new_state({
            "installation_id": self.request.installation_id,
            "user_id": self.request.user_id, "session_id": self.request.session_id,
        }), "script", "【场一】客厅\n阿宁发现照片。")
        state, _ = workflow.propose(state, "design", "场景 SCENE-01：客厅")
        with self.assertRaises(self.module.CandidateError):
            self.module._validate_storyboard_plan_result(
                json.loads(self._valid_w06_candidate()["text"]),
                state, workflow, self.request.state_root,
            )

    def test_confirmed_storyboard_plan_field_failures_still_need_recovery(self):
        workflow = self.module._workflow_module()
        state, _ = workflow.propose(workflow.new_state({
            "installation_id": self.request.installation_id,
            "user_id": self.request.user_id, "session_id": self.request.session_id,
        }), "script", "【场一】客厅\n阿宁发现照片。\n【场二】门口\n她把照片交给母亲。")
        state["confirmed"]["script"] = "v1"
        invalid_plan = {"text": json.dumps({"reply": "尚无规划", "shot_plan": []})}
        host = type("ModelHost", (), {})()
        async def model_call(name, payload):
            return (stage_fixture(payload["stage"])
                    if name == "capability.stage.enter/1" else invalid_plan)
        host.call = AsyncMock(side_effect=model_call)

        with self.assertRaises(self.module.CandidateError):
            asyncio.run(self.module._generate_storyboard(
                host, [{"role": "user", "content": "继续制作完整逐镜分镜"}],
                state, workflow, self.request.state_root,
            ))
        model_calls = [call for call in host.call.await_args_list
                       if call.args[0] == "agent.execute"]
        self.assertEqual(len(model_calls), 2)
        self.assertIn("规划字段未通过校验", model_calls[1].args[1]["messages"][0]["content"])

    def test_w06_invalid_fields_retries_once_then_fails_without_staging(self):
        source, before = self._seed_w06_state()
        host = Host({"text": json.dumps({
            "reply": "缺少镜头表", "stage": "storyboard", "status": "candidate",
        }, ensure_ascii=False)})
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertEqual(source.read_bytes(), before)
        self.assertEqual([name for name, _ in host.calls].count("agent.execute"), 2)
        self.assertEqual([name for name, _ in host.calls].count("runtime.complete"), 0)
        self.assertEqual([name for name, _ in host.calls].count("runtime.fail"), 1)
        self.assertFalse(list(self.request.transaction_root.iterdir()))

    def test_w06_truncated_json_recovers_once(self):
        self._seed_w06_state()
        host = SequenceHost([{"text": '{"reply":"unfinished', "finish_reason": "length"},
                             self._valid_w06_candidate()])
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertEqual(len(content_model_calls(host)), 6)
        self.assertEqual([name for name, _ in host.calls].count("runtime.complete"), 1)
        self.assertEqual([name for name, _ in host.calls].count("runtime.fail"), 0)
        self.assertEqual(len(list(self.request.transaction_root.glob("work-*.json"))), 1)

    def test_w06_retry_wrong_stage_fails_without_staging(self):
        self._seed_w06_state()
        wrong = {"text": json.dumps({"reply": "wrong stage", "stage": "script", "status": "candidate"})}
        host = SequenceHost([{"thinking": "first"}, wrong])
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertEqual([name for name, _ in host.calls].count("agent.execute"), 2)
        self.assertEqual([name for name, _ in host.calls].count("runtime.fail"), 1)
        self.assertFalse(list(self.request.transaction_root.iterdir()))

    def test_negated_w06_request_does_not_retry(self):
        self.request.normalized_input = {"messages": [{"role": "user", "content": "不要做 W06 分镜，只谈剧本问题。"}]}
        host = Host({"thinking": "synthetic internal content"})
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertEqual([name for name, _ in host.calls].count("agent.execute"), 3)
        self.assertEqual([name for name, _ in host.calls].count("runtime.fail"), 1)

    def test_negated_script_request_does_not_create_card(self):
        self.request.normalized_input = {"messages": [{"role": "user", "content": "不要写剧本，只做客户简报。"}]}
        host = Host({"text": "非法 JSON"})
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        calls = [payload for name, payload in host.calls if name == "agent.execute"]
        self.assertEqual(len(calls), 3)
        self.assertTrue(all(payload.get("execution_mode") == "candidate" for payload in calls))
        self.assertEqual([name for name, _ in host.calls].count("runtime.fail"), 1)

    def test_positive_script_request_retries_without_other_stage_change(self):
        self.request.normalized_input = {"messages": [{"role": "user", "content": "不要分镜，请出完整剧本。"}]}
        host = Host({"text": "非法 JSON"})
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertEqual([name for name, _ in host.calls].count("agent.execute"), 3)
        self.assertEqual([name for name, _ in host.calls].count("runtime.fail"), 1)

    def test_w05_revision_with_negated_storyboard_remains_design(self):
        self.request.normalized_input = {"messages": [{"role": "user", "content": (
            "请修改 W05 人物设定，不要出 W06 分镜。"
        )}]}
        host = SequenceHost([{"thinking": "synthetic internal content"}, {"text": json.dumps({
            "reply": "人物设定候选", "stage": "design", "status": "candidate",
        }, ensure_ascii=False)}])
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertEqual([name for name, _ in host.calls].count("runtime.complete"), 1)
        retry = [payload for name, payload in host.calls if name == "agent.execute"][-1]
        self.assertIn("stage 必须为 design", retry["messages"][0]["content"])

    def test_w05_revision_recovers_from_truncated_output(self):
        identity = {"installation_id": self.request.installation_id,
                    "user_id": self.request.user_id, "session_id": self.request.session_id}
        workflow = self.module._workflow_module()
        state = workflow.new_state(identity)
        state, _ = workflow.propose(state, "story", "历史故事候选")
        for number in range(1, 4):
            state, _ = workflow.propose(state, "script", f"剧本候选 {number}")
        state, _ = workflow.propose(state, "design", "人物设定初稿")
        source = self.module._state_location(self.request.state_root, identity)
        source.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        before = source.read_bytes()
        self.request.normalized_input = {"messages": [{"role": "user", "content": (
            "请基于已保存的 script v3 和 design v1，只修订《五分钟》的 W05 人物场景与画风设定；"
            "不要修改剧本、进入分镜或调用 AIGC。"
        )}]}
        good = {"text": json.dumps({
            "reply": "修订后的完整人物、场景与画风设定候选。",
            "stage": "design", "status": "candidate",
        }, ensure_ascii=False)}
        host = SequenceHost([{"text": '{"reply":"未完', "finish_reason": "length"}, good])
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertEqual([name for name, _ in host.calls].count("agent.execute"), 2)
        self.assertEqual([name for name, _ in host.calls].count("runtime.complete"), 1)
        self.assertEqual([name for name, _ in host.calls].count("runtime.fail"), 0)
        self.assertEqual(source.read_bytes(), before)
        execute = [payload for name, payload in host.calls if name == "agent.execute"]
        self.assertIn("stage 必须为 design", execute[1]["messages"][0]["content"])
        staged = json.loads(next(self.request.transaction_root.glob("work-*.json")).read_text(encoding="utf-8"))
        self.assertEqual([item["version"] for item in staged["revisions"]["design"]], ["v1", "v2"])
        self.assertEqual(staged["revisions"]["design"][-1]["based_on"]["script"], "v3")
        self.assertEqual(staged["revisions"]["story"], state["revisions"]["story"])

    def test_w05_twice_invalid_keeps_existing_state(self):
        self.request.normalized_input = {"messages": [{"role": "user", "content": "请修改 W05 人物设定。"}]}
        host = Host({"text": "非法 JSON"})
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertEqual([name for name, _ in host.calls].count("agent.execute"), 3)
        self.assertEqual([name for name, _ in host.calls].count("runtime.fail"), 1)
        self.assertFalse(list(self.request.transaction_root.glob("work-*.json")))
        failures = [payload for name, payload in host.calls
                    if name == "runtime.trace" and payload.get("event") == "agent.turn.failure"]
        self.assertEqual([item["category"] for item in failures], ["json_parse", "json_parse"])

    def test_w05_wrong_stage_is_retried(self):
        self.request.normalized_input = {"messages": [{"role": "user", "content": "请修订 W05 画风设定。"}]}
        wrong = {"text": json.dumps({"reply": "误写成剧本", "stage": "script", "status": "candidate"})}
        good = {"text": json.dumps({"reply": "画风设定", "stage": "design", "status": "candidate"})}
        host = SequenceHost([wrong, good])
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertEqual([name for name, _ in host.calls].count("runtime.complete"), 1)
        staged = json.loads(next(self.request.transaction_root.glob("work-*.json")).read_text(encoding="utf-8"))
        self.assertEqual(len(staged["revisions"]["script"]), 0)
        self.assertEqual(len(staged["revisions"]["design"]), 1)
        failures = [payload for name, payload in host.calls
                    if name == "runtime.trace" and payload.get("event") == "agent.turn.failure"]
        self.assertEqual([item["category"] for item in failures], ["field_validation"])

    def test_w05_state_stage_error_cleans_temporary_file(self):
        self.request.normalized_input = {"messages": [{"role": "user", "content": "请修改 W05 人物设定。"}]}
        host = Host({"text": json.dumps({"reply": "人物设定", "stage": "design", "status": "candidate"})})
        with patch.object(self.module.os, "replace", side_effect=OSError("disk error")):
            asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertEqual([name for name, _ in host.calls].count("runtime.fail"), 1)
        self.assertFalse(list(self.request.transaction_root.iterdir()))

    def test_catalog_request_does_not_repeat_model_call(self):
        self.request.normalized_input = {"messages": [{"role": "user", "content": "查询剧本可用的 AIGC 工作流目录。"}]}
        host = Host({"text": "非法 JSON"})
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertEqual([name for name, _ in host.calls].count("agent.execute"), 1)
        self.assertEqual([name for name, _ in host.calls].count("runtime.fail"), 1)

    def test_state_stage_error_cleans_temporary_file_and_fails(self):
        host = Host()
        with patch.object(self.module.os, "replace", side_effect=OSError("disk error")):
            asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertEqual([name for name, _ in host.calls].count("runtime.complete"), 0)
        self.assertEqual([name for name, _ in host.calls].count("runtime.fail"), 1)
        self.assertFalse(list(self.request.transaction_root.iterdir()))
        failure = [payload for name, payload in host.calls if name == "runtime.trace" and payload["event"] == "agent.turn.failure"]
        self.assertEqual((failure[0]["phase"], failure[0]["category"]), ("state_stage", "state_processing"))

    def test_invalid_saved_state_is_classified_before_model_call(self):
        identity = {"installation_id": self.request.installation_id,
                    "user_id": self.request.user_id, "session_id": self.request.session_id}
        self.module._state_location(self.request.state_root, identity).write_text("{", encoding="utf-8")
        host = Host()
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertEqual([name for name, _ in host.calls].count("agent.execute"), 0)
        self.assertEqual([name for name, _ in host.calls].count("runtime.fail"), 1)
        failure = next(payload for name, payload in host.calls if name == "runtime.trace")
        self.assertEqual((failure["phase"], failure["category"]), ("state_read", "state_processing"))

    def test_story_only_legacy_state_advances_to_script_v1(self):
        identity = {"installation_id": self.request.installation_id,
                    "user_id": self.request.user_id, "session_id": self.request.session_id}
        state = {
            "schema_version": 1, "identity": identity,
            "revisions": {stage: [] for stage in self.module._workflow_module().STAGES},
            "confirmed": {}, "pending_cards": {}, "processed_interactions": [],
        }
        state["revisions"]["story"] = [{"version": "v1", "status": "candidate", "content": "早高峰找不到衣服；服务者先问习惯再动手。", "based_on": {}}]
        source = self.module._state_location(self.request.state_root, identity)
        source.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        self.request.normalized_input = {"messages": [{"role": "user", "content": "请出完整剧本，结尾留在剧情内，不写分镜。"}]}
        host = Host({"text": json.dumps({"reply": "场一：早高峰。场二：下班后上门整理。", "stage": "script", "status": "candidate"}, ensure_ascii=False)})
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertEqual([name for name, _ in host.calls].count("runtime.complete"), 1)
        staged = json.loads(next(self.request.transaction_root.glob("work-*.json")).read_text(encoding="utf-8"))
        self.assertEqual(staged["revisions"]["brief"], [])
        self.assertEqual(staged["revisions"]["story"], state["revisions"]["story"])
        self.assertEqual(staged["revisions"]["script"][-1]["version"], "v1")

    def test_invalid_shot_reference_fails(self):
        shots = json.loads((Path(__file__).parent / "fixtures" / "quote-gap" / "shots.json").read_text(encoding="utf-8"))
        shots["shots"][0]["characters"] = ["MISSING"]
        host = Host({"text": json.dumps({
            "reply": "分镜候选", "stage": "storyboard", "status": "candidate", "shots": shots,
        }, ensure_ascii=False)})
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertEqual([name for name, _ in host.calls].count("runtime.complete"), 0)
        self.assertEqual([name for name, _ in host.calls].count("runtime.fail"), 1)

    def test_valid_shot_plan_completes(self):
        shots = json.loads((Path(__file__).parent / "fixtures" / "quote-gap" / "shots.json").read_text(encoding="utf-8"))
        host = Host({"text": json.dumps({
            "reply": "分镜候选", "stage": "storyboard", "status": "candidate", "shots": shots,
        }, ensure_ascii=False)})
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertEqual([name for name, _ in host.calls].count("runtime.complete"), 1)
        complete = next(payload for name, payload in host.calls if name == "runtime.complete")
        reply = complete["message"]["content"]
        self.assertIn("## 分镜 v1 · 候选", reply)
        self.assertIn("#### L01 ·", reply)
        self.assertIn("##### S01 · 0:00–0:05", reply)
        self.assertIn("- 画面：", reply)
        self.assertIn("- 对白：", reply)
        self.assertIn("- 生成要求：", reply)
        self.assertNotIn('"shot_id"', reply)
        self.assertNotIn("```json", reply)

    def test_internal_context_in_candidate_is_rejected_without_state_commit(self):
        shots = json.loads((Path(__file__).parent / "fixtures" / "quote-gap" / "shots.json").read_text(encoding="utf-8"))
        host = Host({"text": json.dumps({
            "reply": "Current work state (trusted): {secret state}",
            "stage": "storyboard", "status": "candidate", "shots": shots,
        }, ensure_ascii=False)})
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertEqual([name for name, _ in host.calls].count("runtime.complete"), 0)
        self.assertEqual([name for name, _ in host.calls].count("runtime.fail"), 1)
        self.assertFalse(list(self.request.transaction_root.glob("work-*.json")))

    def test_internal_context_in_shot_is_rejected_without_state_commit(self):
        shots = json.loads((Path(__file__).parent / "fixtures" / "quote-gap" / "shots.json").read_text(encoding="utf-8"))
        shots["shots"][0]["visual"] = "漫剧获客超级专家：业务规则"
        host = Host({"text": json.dumps({
            "reply": "分镜候选", "stage": "storyboard", "status": "candidate", "shots": shots,
        }, ensure_ascii=False)})
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertEqual([name for name, _ in host.calls].count("runtime.complete"), 0)
        self.assertEqual([name for name, _ in host.calls].count("runtime.fail"), 1)
        self.assertFalse(list(self.request.transaction_root.glob("work-*.json")))

    def test_serialized_json_reply_is_rejected_without_state_commit(self):
        host = Host({"text": json.dumps({
            "reply": '{"reply":"客户不能阅读这段 JSON"}',
            "stage": "brief", "status": "candidate",
        }, ensure_ascii=False)})
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertEqual([name for name, _ in host.calls].count("runtime.complete"), 0)
        self.assertEqual([name for name, _ in host.calls].count("runtime.fail"), 1)
        self.assertFalse(list(self.request.transaction_root.glob("work-*.json")))

    def test_storyboard_timecode_keeps_fractional_seconds(self):
        shots = json.loads((Path(__file__).parent / "fixtures" / "quote-gap" / "shots.json").read_text(encoding="utf-8"))
        shots["shots"][0]["duration_seconds"] = 4.5
        shots["shots"][1]["start_seconds"] = 4.5
        text = self.module._render_shots({"shots": shots["shots"][:1], "scenes": shots["scenes"]})
        self.assertIn("0:00–0:04.5", text)

    def test_storyboard_candidate_requires_shots(self):
        host = Host({"text": json.dumps({
            "reply": "分镜候选", "stage": "storyboard", "status": "candidate",
        }, ensure_ascii=False)})
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertEqual([name for name, _ in host.calls].count("runtime.fail"), 1)

    def test_each_shot_requirement_needs_generation_brief(self):
        shots = json.loads((Path(__file__).parent / "fixtures" / "quote-gap" / "shots.json").read_text(encoding="utf-8"))
        shots["shots"][0].pop("generation_brief")
        host = Host({"text": json.dumps({
            "reply": "逐镜要求", "stage": "shot_requirements", "status": "candidate", "shots": shots,
        }, ensure_ascii=False)})
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertEqual([name for name, _ in host.calls].count("runtime.fail"), 1)

    def test_complete_shot_requirements_are_returned(self):
        shots = json.loads((Path(__file__).parent / "fixtures" / "quote-gap" / "shots.json").read_text(encoding="utf-8"))
        host = Host({"text": json.dumps({
            "reply": "逐镜要求候选", "stage": "shot_requirements", "status": "candidate", "shots": shots,
        }, ensure_ascii=False)})
        asyncio.run(self.module.create_runtime().handle(self.request, host))
        self.assertEqual([name for name, _ in host.calls].count("runtime.complete"), 1)

    def test_second_turn_reads_previous_candidate_and_increments_version(self):
        first = Host()
        asyncio.run(self.module.create_runtime().handle(self.request, first))
        staged = next(self.request.transaction_root.glob("work-*.json"))
        shutil.copyfile(staged, self.request.state_root / staged.name)
        self.request.normalized_input = {"messages": [{"role": "user", "content": "请修改当前剧本结尾。"}]}
        second = Host({"text": json.dumps({
            "reply": "剧本局部修改候选。", "stage": "script", "status": "candidate",
        }, ensure_ascii=False)})
        asyncio.run(self.module.create_runtime().handle(self.request, second))
        execute = next(payload for name, payload in second.calls if name == "agent.execute")
        self.assertTrue(any("候选剧本已形成" in str(item["content"])
                            for item in execute["messages"]))
        complete = next(payload for name, payload in second.calls if name == "runtime.complete")
        self.assertIn("剧本 v2 · 候选", complete["message"]["content"])
        state = json.loads(staged.read_text(encoding="utf-8"))
        self.assertEqual(len(state["revisions"]["script"]), 2)

    def test_brief_and_story_state_can_advance_to_script(self):
        for stage, reply in (("brief", "简报候选"), ("story", "故事方向候选")):
            candidate = {"text": json.dumps({
                "reply": reply, "stage": stage, "status": "candidate",
            }, ensure_ascii=False)}
            if stage == "story":
                self.request.normalized_input = {"messages": [{"role": "user", "content": "先写一个故事方向。"}]}
                host = SequenceHost([
                    {"text": json.dumps({"action": "create", "stage": "story"})}, candidate,
                ])
            else:
                host = Host(candidate)
            asyncio.run(self.module.create_runtime().handle(self.request, host))
            self.assertEqual([name for name, _ in host.calls].count("runtime.complete"), 1)
            staged = next(self.request.transaction_root.glob("work-*.json"))
            shutil.copyfile(staged, self.request.state_root / staged.name)

        self.request.normalized_input = {"messages": [{"role": "user", "content": "请写完整剧本。"}]}
        script = Host({"text": json.dumps({
            "reply": "修订后的完整剧本候选", "stage": "script", "status": "candidate",
        }, ensure_ascii=False)})
        asyncio.run(self.module.create_runtime().handle(self.request, script))
        self.assertEqual([name for name, _ in script.calls].count("runtime.fail"), 0)
        execute = next(payload for name, payload in script.calls if name == "agent.execute")
        self.assertTrue(any("故事方向候选" in str(item["content"])
                            for item in execute["messages"]))
        complete = next(payload for name, payload in script.calls if name == "runtime.complete")
        self.assertIn("剧本 v1 · 候选", complete["message"]["content"])

    def test_shot_requirement_turn_sees_existing_storyboard(self):
        shots = json.loads((Path(__file__).parent / "fixtures" / "quote-gap" / "shots.json").read_text(encoding="utf-8"))
        first = Host({"text": json.dumps({
            "reply": "分镜候选。", "stage": "storyboard", "status": "candidate", "shots": shots,
        }, ensure_ascii=False)})
        asyncio.run(self.module.create_runtime().handle(self.request, first))
        staged = next(self.request.transaction_root.glob("work-*.json"))
        shutil.copyfile(staged, self.request.state_root / staged.name)
        self.request.normalized_input = {"messages": [{"role": "user", "content": "继续"}]}
        second = Host({"text": json.dumps({
            "reply": "逐镜要求候选。", "stage": "shot_requirements", "status": "candidate", "shots": shots,
        }, ensure_ascii=False)})
        asyncio.run(self.module.create_runtime().handle(self.request, second))
        execute = next(payload for name, payload in second.calls if name == "agent.execute")
        self.assertTrue(any('"shot_id": "S01"' in str(item["content"])
                            for item in execute["messages"]))
        self.assertEqual([name for name, _ in second.calls].count("runtime.complete"), 1)


if __name__ == "__main__":
    unittest.main()
