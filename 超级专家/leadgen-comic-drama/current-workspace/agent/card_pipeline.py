"""Private card candidates and direct Host creation for interaction contract v1."""

import copy
import hashlib
import json
from pathlib import Path
import re
import sys

_VENDOR = Path(__file__).with_name("_vendor")
sys.path.insert(0, str(_VENDOR))

from jsonschema import Draft202012Validator, FormatChecker
from jsonschema.exceptions import SchemaError, ValidationError

OPENING_OPTION_TEXTS = {
    "idea": "我有想法或主题",
    "copy": "我有文案或剧本",
    "example": "还没想好，先做虚构示例",
}

TEXT_ONLY_TASK_KEYS = frozenset({
    "brief-start-source", "brief-source-material",
    "script-revision-details", "storyboard-revision-details",
})


class CardPipelineError(ValueError):
    def __init__(self, category, detail="", fallback_text=""):
        super().__init__(category)
        self.category = category
        self.detail = detail
        self.fallback_text = fallback_text


async def stage_guide(host, stage):
    response = await host.call("capability.stage.enter/1", {"stage": stage})
    guide = response.get("guide") if isinstance(response, dict) else None
    if (not isinstance(response, dict)
            or response.get("contract") != "capability.stage.enter/1"
            or response.get("stage") != stage
            or not isinstance(guide, dict)
            or guide.get("stage") != stage
            or not isinstance(guide.get("instructions"), str)
            or not guide["instructions"].strip()):
        raise CardPipelineError("capability_guide_invalid")
    return guide


async def execute_with_guide(host, payload, stage, *, guide=None):
    guide = guide if guide is not None else await stage_guide(host, stage)
    request = dict(payload)
    request.setdefault("execution_mode", "candidate")
    guide_message = {"role": "system", "content": "Current capability guide: " + json.dumps(
        guide, ensure_ascii=False, separators=(",", ":"))}
    original = payload["messages"]
    request["messages"] = (
        [original[0], guide_message, *original[1:]]
        if original[0].get("role") == "system"
        else [guide_message, *original]
    )
    return await host.call("agent.execute", request)


def card_operation_key(identity, expected):
    scope = [identity["installation_id"], identity["session_id"],
             expected["task_key"], expected["interaction_revision"]]
    encoded = json.dumps(scope, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return "card-" + hashlib.sha256(encoded).hexdigest()


def validate_live_schema(value, schema):
    """Validate the complete live Draft 2020-12 card schema."""
    if not isinstance(schema, dict):
        raise ValueError("invalid live schema")
    try:
        Draft202012Validator.check_schema(schema)
        Draft202012Validator(schema, format_checker=FormatChecker()).validate(value)
    except SchemaError as exc:
        raise ValueError("invalid live schema") from exc
    except ValidationError as exc:
        if exc.validator == "required" and isinstance(exc.instance, dict):
            missing = [key for key in exc.validator_value if key not in exc.instance]
            if len(missing) == 1 and re.fullmatch(r"[a-z_]+", missing[0]):
                raise ValueError("missing required field: " + missing[0]) from exc
        if exc.validator == "additionalProperties" and isinstance(exc.instance, dict):
            allowed = set(exc.schema.get("properties", {}))
            unknown = set(exc.instance) - allowed
            if len(unknown) == 1 and re.fullmatch(r"[a-z_]+", next(iter(unknown))):
                raise ValueError("unknown field: " + next(iter(unknown))) from exc
        safe_fields = {"title", "question", "options", "id", "text", "label",
                       "description", "supplement", "layout", "selector"}
        first = next(iter(exc.absolute_path), None)
        field = "card." + first if isinstance(first, str) and first in safe_fields else "card"
        allowed_constraints = {"type", "enum", "const", "anyOf", "oneOf", "allOf",
                               "additionalProperties", "required", "items",
                               "minItems", "maxItems", "minLength", "maxLength",
                               "pattern", "minimum", "maximum", "format"}
        constraint = exc.validator if exc.validator in allowed_constraints else "schema_invalid"
        raise ValueError(f"live schema {constraint} mismatch at {field}") from exc


def live_component(catalog, component_type):
    if not isinstance(catalog, dict) or catalog.get("catalog_version") != "1":
        raise CardPipelineError("card_catalog_invalid")
    matches = [item for item in catalog.get("components", [])
               if isinstance(item, dict) and item.get("component_type") == component_type
               and item.get("contract_version") == "1" and isinstance(item.get("schema"), dict)]
    if len(matches) != 1:
        raise CardPipelineError("card_catalog_invalid")
    return matches[0]


def component_card_example(component):
    example = component.get("create_example")
    if not isinstance(example, dict):
        return None
    if isinstance(example.get("request"), dict):
        example = example["request"]
    if isinstance(example.get("card"), dict):
        example = example["card"]
    return example


def safe_schema_failure(detail):
    """Return only a fixed constraint code and a known card field path."""
    patterns = (
        (r"missing required field: ([a-z_]+)$", "required"),
        (r"unknown field: ([a-z_]+)$", "additional_properties"),
    )
    for pattern, constraint in patterns:
        match = re.fullmatch(pattern, detail)
        if match and match.group(1) in {
                "title", "question", "options", "id", "text", "label",
                "description", "supplement", "layout", "selector"}:
            return "card." + match.group(1), constraint
    match = re.fullmatch(r"live schema ([A-Za-z]+) mismatch at (card(?:\.[a-z_]+)?)", detail)
    if match:
        return match.group(2), match.group(1)
    return "card", "schema_invalid"


def option_semantics(card, expected):
    options = card.get("options")
    if not isinstance(options, list) or not 2 <= len(options) <= 8:
        raise ValueError("invalid card options")
    ids = [item.get("id") for item in options if isinstance(item, dict)]
    if len(ids) != len(options) or any(not isinstance(item, str) or not item for item in ids):
        raise ValueError("invalid option id")
    if len(set(ids)) != len(ids):
        raise ValueError("duplicate option id")
    if not all(isinstance(item.get("text"), str) and item["text"].strip()
               for item in options):
        raise ValueError("missing option text")
    required = expected.get("required_option_ids", [])
    if not set(required) <= set(ids):
        raise ValueError("missing required option")
    allowed = expected.get("allowed_option_ids")
    if allowed is not None and not set(ids) <= set(allowed):
        raise ValueError("unexpected option")
    if expected.get("exact_option_ids") is not None and ids != expected["exact_option_ids"]:
        raise ValueError("changed option order")


def verified_creation(result, expected, identity):
    if not isinstance(result, dict):
        raise CardPipelineError("card_create_invalid")
    interaction, receipt = result.get("interaction"), result.get("receipt")
    if not isinstance(interaction, dict) or not isinstance(receipt, dict):
        raise CardPipelineError("card_create_invalid")
    binding = interaction.get("binding")
    transitions = interaction.get("transitions")
    creates = [item for item in transitions if isinstance(item, dict) and item.get("action") == "create"] if isinstance(transitions, list) else []
    card_id = interaction.get("interaction_id")
    if (not isinstance(card_id, str) or not re.fullmatch(r"interaction-[a-f0-9]{32}", card_id)
            or not isinstance(interaction.get("card"), dict)
            or interaction.get("status") != "PENDING" or interaction.get("version") != 1
            or interaction.get("task_key") != expected["task_key"]
            or interaction.get("interaction_revision") != expected["interaction_revision"]
            or interaction.get("component_type") != expected["component_type"]
            or interaction.get("input_policy") != expected.get("input_policy", "card_only")
            or not isinstance(binding, dict)
            or binding.get("installation_id") != identity["installation_id"]
            or binding.get("conversation_id") != identity["session_id"]
            or not isinstance(binding.get("agent_task_id"), str)
            or not re.fullmatch(r"interaction-task-[a-f0-9]{32}", binding["agent_task_id"])
            or len(creates) != 1 or creates[0].get("to_status") != "PENDING"
            or any(receipt.get(key) != value for key, value in {
                "contract": "interaction.card.receipt/1", "action": "created",
                "interaction_id": card_id, "installation_id": identity["installation_id"],
                "conversation_id": identity["session_id"],
                "task_key": expected["task_key"],
                "interaction_revision": expected["interaction_revision"],
                "version": interaction["version"], "status": "PENDING",
                "answer_sha256": None, "event_id": creates[0].get("event_id"),
            }.items())):
        raise CardPipelineError("card_create_invalid")
    return receipt


async def create_card(host, business_messages, trusted_state, identity, expected, on_failure,
                      on_schema_failure=None, business_fallback=None, fixed_card=None):
    guide = await stage_guide(host, "interaction")
    answer_kind = expected.get("answer_kind")
    allowed = guide.get("answer_kind_map", {}).get(answer_kind)
    if not isinstance(allowed, list) or not allowed:
        raise CardPipelineError("card_catalog_invalid")
    proposal_instruction = (
        "本轮只调用一次模型，同时输出业务回复与最多一张交互卡建议。只输出 JSON 对象，"
        "字段为 reply、fallback_reply、interaction。reply 为不重复卡片问题的简短背景；"
        "fallback_reply 为卡片无法创建时仍可独立理解的单个文字问题。"
        "interaction 必须只含 task_key、component_type、card；不得包含修订、幂等键或输入策略。"
        "问题必须只有一个，卡片类型和字段按本轮实时说明书；业务答案类型为 "
        + str(answer_kind) + "。已确定业务要求："
        + json.dumps(expected, ensure_ascii=False, separators=(",", ":"))
        + "。已核验状态摘要："
        + json.dumps(trusted_state, ensure_ascii=False, separators=(",", ":"))
        + ("。固定业务选项与文案：" + json.dumps(fixed_card, ensure_ascii=False)
           if fixed_card is not None else "")
    )
    candidate = await execute_with_guide(host, {
        "messages": [*business_messages, {"role": "system", "content": proposal_instruction}],
        "execution_mode": "candidate", "response_format": "json_object",
    }, "interaction", guide=guide)
    try:
        presentation = json.loads(candidate["text"])
    except (KeyError, TypeError, ValueError) as exc:
        await on_failure("card_json_parse", 1)
        raise CardPipelineError("card_json_parse", fallback_text=business_fallback or "") from exc
    fallback = presentation.get("fallback_reply") if isinstance(presentation, dict) else None
    fallback = fallback.strip() if isinstance(fallback, str) else business_fallback or ""
    proposal = presentation.get("interaction") if isinstance(presentation, dict) else None
    if (not isinstance(presentation, dict)
            or not isinstance(presentation.get("reply"), str)
            or not presentation["reply"].strip()
            or not isinstance(proposal, dict)
            or set(proposal) != {"task_key", "component_type", "card"}
            or proposal["task_key"] != expected["task_key"]
            or proposal["component_type"] not in allowed
            or not isinstance(proposal["card"], dict)):
        await on_failure("card_draft_shape", 1)
        raise CardPipelineError("card_draft_shape", fallback_text=fallback)
    component_type = proposal["component_type"]
    try:
        catalog = await host.call("interaction.capabilities.list/1", {
            "component_types": [component_type],
        })
        component = live_component(catalog, component_type)
    except Exception as exc:
        raise CardPipelineError("card_catalog_invalid", fallback_text=fallback) from exc
    card_example = component_card_example(component)
    if card_example is None:
        raise CardPipelineError("card_catalog_invalid", fallback_text=fallback)
    try:
        validate_live_schema(card_example, component["schema"])
    except ValueError as exc:
        raise CardPipelineError("card_catalog_invalid", fallback_text=fallback) from exc

    def semantics(card, locked):
        if component_type in {"single_select", "multi_select"}:
            option_semantics(card, locked)
        elif component_type == "question_form":
            if not isinstance(card.get("items"), list) or len(card["items"]) != 1:
                raise ValueError("one question is required")
        elif component_type == "file_selector":
            if card.get("selector") != locked.get("selector"):
                raise ValueError("file selector limit changed")

    draft = {**proposal, "interaction_revision": expected["interaction_revision"]}
    try:
        validate_live_schema(draft["card"], component["schema"])
        semantics(draft["card"], expected)
        if fixed_card is not None and draft["card"] != fixed_card:
            raise ValueError("fixed business card changed")
    except ValueError as exc:
        await on_failure("card_schema_invalid", 1)
        if on_schema_failure is not None:
            await on_schema_failure(*safe_schema_failure(str(exc)), 1)
        raise CardPipelineError("card_schema_invalid", fallback_text=fallback) from exc
    if component_type in {"single_select", "multi_select"} and isinstance(
        card_example.get("supplement"), dict
    ):
        supplement = copy.deepcopy(card_example["supplement"])
        supplement["enabled"] = True
        supplement["required"] = False
        if component_type == "single_select":
            supplement["answer_mode"] = (
                "choice" if expected["task_key"] in TEXT_ONLY_TASK_KEYS else "note"
            )
        supplement["label"] = ("后期要求" if expected["task_key"] == "postproduction-next-step"
                               else "补充信息")
        supplement["placeholder"] = (
            "例如：先第2段再第1段，保留原音；需要裁剪时写明时间"
            if expected["task_key"] == "postproduction-next-step"
            else "可补充镜头数量、时长或其他具体要求")
        draft["card"]["supplement"] = supplement
        try:
            validate_live_schema(draft["card"], component["schema"])
        except ValueError as exc:
            raise CardPipelineError("card_schema_invalid", fallback_text=fallback) from exc
    if expected["task_key"] == "brief-start-source":
        draft["card"]["title"] = "你想从哪里开始？"
        for option in draft["card"]["options"]:
            option["text"] = OPENING_OPTION_TEXTS[option["id"]]
        try:
            validate_live_schema(draft["card"], component["schema"])
        except ValueError as exc:
            raise CardPipelineError("card_schema_invalid", fallback_text=fallback) from exc
    request = {key: draft[key] for key in ("task_key", "interaction_revision", "component_type", "card")}
    request["input_policy"] = expected.get("input_policy", "card_only")
    operation = card_operation_key(identity, expected)
    result = await host.call("interaction.card.create/1", {
        "idempotency_key": operation,
        "request": request,
    })
    receipt = verified_creation(result, expected, identity)
    normalized = result["interaction"]["card"]
    try:
        validate_live_schema(normalized, component["schema"])
        semantics(normalized, expected)
        requested_supplement = request["card"].get("supplement")
        if isinstance(requested_supplement, dict):
            normalized_supplement = normalized.get("supplement")
            if (not isinstance(normalized_supplement, dict)
                    or normalized_supplement.get("answer_mode", "note")
                    != requested_supplement.get("answer_mode", "note")):
                raise ValueError("supplement answer mode changed")
        if expected["task_key"] == "brief-start-source" and any(
            option["text"] != OPENING_OPTION_TEXTS[option["id"]]
            for option in normalized["options"]
        ):
            raise ValueError("opening option text changed")
    except ValueError as exc:
        raise CardPipelineError("card_create_invalid") from exc
    return receipt


