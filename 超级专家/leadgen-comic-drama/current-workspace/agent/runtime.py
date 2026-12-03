import importlib.util
import copy
from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile


POLICY = Path(__file__).with_name("business_policy.md").read_text(encoding="utf-8")
SKILL_ROOT = Path(__file__).parent / "skills"
SCRIPT_SKILL = (SKILL_ROOT / "comic-script" / "SKILL.md").read_text(encoding="utf-8")
STORYBOARD_SKILL = (SKILL_ROOT / "comic-storyboard" / "SKILL.md").read_text(encoding="utf-8")
MEDIA_SKILL = (SKILL_ROOT / "comic-media-prompts" / "SKILL.md").read_text(encoding="utf-8")
STAGES = frozenset({
    "brief", "story", "script", "design", "storyboard",
    "shot_requirements",
})
STATUSES = frozenset({"candidate", "awaiting_user", "blocked"})
RETRY_INSTRUCTION = (
    "上一份内部候选未通过结构校验。请重新生成完整、可解析的单个 JSON 对象，"
    "仅含 reply、stage、status 和需要时的 shots。不要续写上次输出，不要代码围栏。"
    "剧本仍须有完整的场景动作、人物诉求、关键对白与因果；精简重复解释，"
    "将 reply 控制在约 1400 个汉字内，务必输出 JSON 结束符。"
)
DESIGN_RETRY_INSTRUCTION = (
    "上一份 W05 设定候选未通过结构校验。请重新生成完整、可解析的单个 JSON 对象，"
    "仅含 reply、stage、status；stage 必须为 design，status 为 candidate。不要续写上次输出，"
    "不要代码围栏。reply 用紧凑中文给出完整人物、场景、画风和道具设定，保留稳定 ID、"
    "四场动线及必要的待核实项；压缩重复说明，控制在约 1400 个汉字内，务必输出 JSON 结束符。"
    "不要修改剧本、写分镜或声称已经确认。"
)
STORYBOARD_RETRY_INSTRUCTION = (
    "上一份 W06 模型候选未通过校验。请基于同一作品状态重新输出单个完整 JSON 对象，"
    "仅含 reply、stage、status、shots；stage 必须为 storyboard，status 为 candidate。"
    "不要续写上一份输出，不要代码围栏。reply 简短，逐镜细节放在 shots 对象的 shots 数组中，"
    "并定义所引用的 characters、scenes、props。保留镜头 ID、正数时长、时间顺序、动作、"
    "对白与声音、构图运镜及逐镜生成要求；不填写不存在的素材路径。避免重复解释，"
    "务必输出 JSON 结束符。不得称已确认或调用 AIGC。"
)
STORYBOARD_PLAN_INSTRUCTION = (
    "内部 W06 规划步骤。依据已保存的剧本和设计及本轮用户要求，只输出一个 JSON 对象："
    "reply（给客户的简短候选说明，不超过 500 字）、characters、scenes、props（ID 到简短定义的对象）、"
    "shot_plan（按故事时间排序的数组，每项仅含 shot_id、scene_id、duration_seconds、"
    "narrative_purpose）。人物、场景、道具定义各用一句短语；每镜作用只写一句话。"
    "用户明确指定镜头数量或每镜时长时严格遵守；未指定时由故事决定。"
    "镜头预算不足以逐场展示时，压缩场次但保留主要因果、动作和对白。"
    "每镜只承担一个观众需要看清的主要叙事职责；可见起止状态留到逐镜步骤补齐。"
    "沿用已保存的 CHAR/SCENE/PROP ID；镜头 ID 唯一，时长为正数。"
    "本步骤不写逐镜细节，不声称确认、不调用 AIGC。"
)
STORYBOARD_BATCH_INSTRUCTION = (
    "内部 W06 逐镜步骤。只输出一个 JSON 对象，键为 shots，值为数组。"
    "严格按本批 shot_plan 的 ID、场景和时长给出每镜：shot_id、scene_id、duration_seconds、"
    "script_version、status=candidate、characters、props、narrative_purpose、start_state、end_state、"
    "visual、action、framing_and_camera、"
    "dialogue、sound、generation_brief、negative_constraints。dialogue 没有对白时用 []，"
    "有对白时用 speaker/text 对象数组；characters 和 props 都用 ID 数组。"
    "generation_brief 必须可独立用于该镜头的后续制作，写清主体与场景、可见动作、构图运镜、"
    "对白与声音、规划中的起止状态和禁忌；每镜只承载规划中的主要叙事职责，"
    "起止状态必须是可见的人物、道具或空间状态，同场相邻镜头保持连续。"
    "不猜测特定视频工具的私有参数。"
    "保留剧本对白和情节因果、人物与道具连续性，不出现价格、效果承诺、真实案例、"
    "前后对比或对镜头说话。不要输出本批之外的镜头，不调用 AIGC。"
)
STORYBOARD_PLAN_FIELD_RETRY = (
    "上一份对象可解析，但分镜规划字段未通过校验。请重新输出当前规划步骤："
    "顶层包含非空 reply、characters、scenes、props 和 shot_plan；"
    "characters、scenes、props 为 ID 到简短定义的对象，scenes 非空；"
    "shot_plan 为非空数组，每项有唯一 shot_id、引用 scenes 中 ID 的 scene_id、"
    "大于 0 且不超过 60 的 duration_seconds、非空 narrative_purpose。"
    "如直接输出完整分镜候选，则必须包含可通过完整逐镜校验的 shots 对象。"
)
STORYBOARD_BATCH_FIELD_RETRY = (
    "上一份对象可解析，但逐镜字段未通过校验。只输出 shots 数组，"
    "镜头数量与本批规划相同，按顺序逐镜保留 shot_id、scene_id、duration_seconds；"
    "script_version 为当前剧本版本，status 为 candidate，并补齐规划要求的逐镜字段。"
    "characters、props 只能引用本轮定义中的 ID；dialogue 每项必须有 speaker 和 text，"
    "speaker 必须引用已定义人物；没有对白用空数组，不输出不存在的 asset_refs。"
)
BRIEF_FROM_CARD_INSTRUCTION = (
    "本轮已得到可信的创作起点、服务或受众选择。直接生成一份 script 阶段的完整剧本候选，"
    "包含已知服务、原创剧情冲突、按时间顺序排列的场次、可拍动作和对白。"
    "起点为 idea 时沿用客户补充的想法；为 copy 时只把实际提供的文案或剧本当作参考；"
    "为 example 或没有提供具体素材时，使用明确标为虚构的示例推进，不能声称客户提供了素材。"
    "不得给出 A/B/C、多个方案或要求客户再选方向。"
    "未提供的客群可以标明为创作假设；不可编造真实优势、价格、保障或效果。"
    "不设置观众下一步行动，不在结尾加入咨询、预约或私信提示。"
    "status 必须为 candidate，不再调用工具或提出下一张卡，不写分镜。"
)
SCRIPT_FAST_PATH_INSTRUCTION = (
    "当前需要先形成剧本。只输出 script 阶段的完整剧本候选，"
    "将场次、动作节拍和对白写清，并保留可供后续分镜使用的人物与场景锚点。"
    "沿用已保存简报的事实与假设，不再补问客群、时长或画风。"
    "结尾按剧情收束，不加入面向观众的咨询、预约或私信提示。"
    "status 必须为 candidate；本轮不建下一步选择卡，不写分镜，不称剧本已确认。"
)
INTENT_INSTRUCTION = (
    "只判断本轮用户要执行的动作，不创作内容、不调用工具。返回单个 JSON 对象，"
    "字段严格为 action 和 stage。action 仅可为 create、continue、revise、revise_then_continue、"
    "confirm、answer、hold；"
    "stage 为目标阶段 brief、story、script、design、storyboard、shot_requirements，或 null。"
    "create 表示按用户要求新建一个尚不存在的指定阶段候选，continue 表示进入下一份候选，"
    "revise 表示只修改已存在的候选，revise_then_continue 表示先修改该阶段再按新版继续下一阶段，"
    "confirm 表示请求当前版本确认卡，"
    "answer 表示回答问题而不改作品，hold 表示用户明确暂停某阶段。"
    "优先理解完整语句中的否定、修改范围和当前作品；方向 A/B/C 的选择不是正式确认。"
    "用户说不要做某阶段时不得选择该阶段；不要凭一句模糊的继续覆盖明确限制。"
)
INTAKE_INSTRUCTION = (
    "只判断新作品首次输入的下一步动作，不创作内容、不调用工具。"
    "只输出一个 JSON 对象：decision 为 answer、draft、source_choice 或 service_choice，"
    "evidence 为用户原话中的连续短句。"
    "用户只询问专家能力、流程或现有状态，没有要求创作时选 answer。"
    "纯问候、只说想制作视频或漫剧，但没有可用的想法、题材、文案或剧本时选 source_choice，"
    "让客户选提供想法、提供现成素材或先看虚构示例。"
    "客户已说明具体服务或产品时选 draft；能以明确标注的创作假设起候选稿时也选 draft。"
    "客户已给行业或题材，但该行业的具体服务未确定且不同选择会改变故事事实时选 service_choice。"
    "不要把目标客群、风格、时长等普通创作缺口当成选服务的理由。"
    "evidence 必须是用户本轮输入中的原文片段；没有可引用的片段时用空字符串。"
)
MAX_STORYBOARD_SHOTS = 48
STORYBOARD_BATCH_SIZE = 3
CARD_ID_PATTERN = re.compile(r"interaction-[a-f0-9]{32}\Z")
REFERENCE_ASSETS_TASK_KEY = "reference-assets-approval"
LOCAL_IMAGE_TASK_KEY = "local-image-compose"
AIGC_STORYBOARD_TASK_KEY = "storyboard-production"
AIGC_NEXT_TASK_KEY = "aigc-next-step"
POSTPRODUCTION_TASK_KEY = "postproduction-next-step"
DOWNLOAD_STATUS_TASK_KEY = "local-download-next-step"
PRODUCTION_EXIT_TASK_KEY = "production-exit"
EXISTING_VIDEO_SCRIPT_TASK_KEY = "existing-video-script-select"
EXISTING_VIDEO_RECOVERY_COMMAND = "恢复《焕新小馆》原任务并选择剧本"
# The old task is terminal failed in the owner-scoped developer diagnostic.
VERIFIED_FAILED_DOWNLOAD = (
    "2be3fb41-c016-4f1e-ab40-a46033196d8d",
    "b408b3259d314459a30c872a538cebdc",
)
LOCAL_IMAGE_SELECTOR = {
    "accept_mime_types": ["image/png", "image/jpeg", "image/webp"],
    "accept_extensions": [".png", ".jpg", ".jpeg", ".webp"],
    "multiple": False,
    "min_files": 1,
    "max_files": 1,
    "max_file_size_bytes": 20971520,
    "max_total_size_bytes": 20971520,
}
STAGE_LABELS = {
    "brief": "客户简报", "story": "故事方向", "script": "剧本",
    "design": "人物、场景与画风设定", "storyboard": "分镜",
    "shot_requirements": "逐镜生成要求",
}
INTERNAL_OUTPUT_MARKERS = (
    "Current work state (trusted)",
    "漫剧获客超级专家：业务规则",
    "完整规划（可信，按本轮候选生成）",
    "仅生成本批：",
)


def _contains_internal_output(value):
    if isinstance(value, str):
        return any(marker in value for marker in INTERNAL_OUTPUT_MARKERS)
    if isinstance(value, dict):
        return any(_contains_internal_output(item) for item in value.values())
    if isinstance(value, list):
        return any(_contains_internal_output(item) for item in value)
    return False


def _is_raw_json_reply(value):
    if not value.lstrip().startswith(("{", "[")):
        return False
    try:
        return isinstance(json.loads(value), (dict, list))
    except json.JSONDecodeError:
        return False


class CandidateError(ValueError):
    def __init__(self, category, fallback_text=""):
        super().__init__(category)
        self.category = category
        self.fallback_text = fallback_text


def _workflow_module():
    spec = importlib.util.spec_from_file_location(
        "leadgen_workflow", Path(__file__).with_name("workflow.py")
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@lru_cache(maxsize=1)
def _reference_module():
    spec = importlib.util.spec_from_file_location(
        "leadgen_reference_source", Path(__file__).with_name("reference_source.py")
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@lru_cache(maxsize=1)
def _intent_module():
    spec = importlib.util.spec_from_file_location(
        "leadgen_intent_routing", Path(__file__).with_name("intent_routing.py")
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@lru_cache(maxsize=1)
def _card_pipeline_module():
    spec = importlib.util.spec_from_file_location(
        "leadgen_card_pipeline", Path(__file__).with_name("card_pipeline.py")
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def _execute_model(host, payload, stage="interaction"):
    return await _card_pipeline_module().execute_with_guide(host, payload, stage)


@lru_cache(maxsize=1)
def _asset_handoff_module():
    spec = importlib.util.spec_from_file_location(
        "leadgen_aigc_asset_handoff", Path(__file__).with_name("aigc_asset_handoff.py")
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@lru_cache(maxsize=1)
def _compose_handoff_module():
    spec = importlib.util.spec_from_file_location(
        "leadgen_local_compose_handoff", Path(__file__).with_name("local_compose_handoff.py")
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _state_location(root, identity):
    scope = "\x1f".join(identity[key] for key in ("installation_id", "user_id", "session_id"))
    digest = hashlib.sha256(scope.encode("utf-8")).hexdigest()[:24]
    return Path(root) / f"work-{digest}.json"


def _current_work_context(state, workflow):
    current = {
        stage: {
            "version": item["version"],
            "status": item["status"],
            "content": item["content"],
            **({"shots": item["shots"]} if stage in {"storyboard", "shot_requirements"} and "shots" in item else {}),
        }
        for stage in workflow.STAGES
        if (item := workflow.latest(state, stage)) is not None
    }
    context = json.dumps({"current": current, "confirmed": state["confirmed"],
                          "shot_limits": state.get("shot_limits")}, ensure_ascii=False)
    if len(context) > 100000:
        raise ValueError("current work context is too large")
    return context


def _created_card_after(before, after, identity):
    previous = before.get("interaction_receipts", [])
    current = after.get("interaction_receipts", [])
    if not isinstance(previous, list) or not isinstance(current, list):
        raise ValueError("invalid interaction receipts")
    seen = {item.get("event_id") for item in previous if isinstance(item, dict)}
    created = [item for item in current
        if (isinstance(item, dict) and item.get("contract") == "interaction.card.receipt/1"
                and item.get("action") == "created" and item.get("status") == "PENDING"
                and item.get("installation_id") == identity["installation_id"]
                and item.get("conversation_id") == identity["session_id"]
                and isinstance(item.get("interaction_id"), str) and item["interaction_id"]
                and isinstance(item.get("event_id"), str) and item["event_id"] not in seen)]
    if len(created) > 1:
        raise CandidateError("multiple_card_creations")
    return created[0] if created else None


def _unprocessed_submission(context, identity, state):
    receipts = context.get("interaction_receipts", [])
    if not isinstance(receipts, list):
        raise ValueError("invalid interaction receipts")
    processed = state.get("processed_interactions", [])
    if not isinstance(processed, list):
        raise ValueError("invalid processed interactions")
    pending = state.get("pending_cards", {})
    if not isinstance(pending, dict):
        raise ValueError("invalid pending cards")
    unbound = None
    for item in receipts:
        if (isinstance(item, dict) and item.get("contract") == "interaction.card.receipt/1"
                and item.get("action") == "submitted" and item.get("status") == "SUBMITTED"
                and item.get("installation_id") == identity["installation_id"]
                and item.get("conversation_id") == identity["session_id"]
                and isinstance(item.get("interaction_id"), str) and item["interaction_id"]
                and item["interaction_id"] not in processed
                and f"event:{item.get('event_id')}" not in processed):
            expected = next((card for stage, card in pending.items()
                             if isinstance(card, dict)
                             and card.get("interaction_id") == item["interaction_id"]
                             and card.get("interaction_revision") == item.get("interaction_revision")
                             and card.get("task_key", f"{stage}-approval") == item.get("task_key")), None)
            if expected is not None:
                return item
            if unbound is None:
                unbound = item
    return unbound


def _verified_card(read, receipt, identity, *, allow_text_only=False):
    if (not isinstance(read, dict) or read.get("contract") != "interaction.card.read/1"
            or read.get("result") != "found" or read.get("status") != "SUBMITTED"):
        raise CandidateError("card_read_invalid")
    card_id = receipt.get("interaction_id")
    if (not isinstance(card_id, str) or not CARD_ID_PATTERN.fullmatch(card_id)
            or read.get("interaction_id") != card_id
            or read.get("task_key") != receipt.get("task_key")
            or type(read.get("interaction_revision")) is not int
            or read["interaction_revision"] != receipt.get("interaction_revision")
            or type(read.get("version")) is not int
            or read["version"] != receipt.get("version")):
        raise CandidateError("card_read_invalid")
    answer = read.get("answer")
    submitted = read.get("submission_receipt")
    if (not isinstance(answer, dict) or not isinstance(submitted, dict)
            or answer.get("interaction_id") != card_id
            or answer.get("component_type") != read.get("component_type")
            or answer.get("schema_version") != 1
            or read.get("component_type") not in {"single_select", "multi_select", "question_form", "file_selector"}):
        raise CandidateError("card_read_invalid")
    fields = ("contract", "action", "event_id", "interaction_id", "installation_id",
              "conversation_id", "task_key", "interaction_revision", "version", "status",
              "answer_sha256", "occurred_at")
    if (any(submitted.get(key) != receipt.get(key) for key in fields)
            or submitted.get("installation_id") != identity["installation_id"]
            or submitted.get("conversation_id") != identity["session_id"]
            or not isinstance(submitted.get("event_id"), str) or not submitted["event_id"]):
        raise CandidateError("card_read_invalid")
    encoded = json.dumps(answer, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if hashlib.sha256(encoded).hexdigest() != receipt.get("answer_sha256"):
        raise CandidateError("card_answer_mismatch")
    if read["component_type"] in {"single_select", "multi_select"}:
        selected = answer.get("selected")
        if (not isinstance(selected, list) or not isinstance(answer.get("supplement"), (str, type(None)))
                or any(not isinstance(option, dict) or not isinstance(option.get("text"), str)
                       or not option["text"] or not isinstance(option.get("id"), (str, type(None)))
                       for option in selected)):
            raise CandidateError("card_read_invalid")
        text_only = (allow_text_only and not selected
                     and isinstance(answer.get("supplement"), str)
                     and bool(answer["supplement"].strip()))
        if read["component_type"] == "single_select" and len(selected) != 1 and not text_only:
            raise CandidateError("card_read_invalid")
    elif read["component_type"] == "file_selector":
        files = answer.get("files")
        if (not isinstance(files, list) or len(files) != 1
                or not isinstance(files[0], dict)
                or not re.fullmatch(r"lfr_[A-Za-z0-9_-]{32,156}", str(files[0].get("local_file_ref", "")))
                or files[0].get("mime_type") not in LOCAL_IMAGE_SELECTOR["accept_mime_types"]
                or not isinstance(files[0].get("size_bytes"), int)
                or not 1 <= files[0]["size_bytes"] <= LOCAL_IMAGE_SELECTOR["max_file_size_bytes"]
                or not isinstance(files[0].get("device_id"), str)
                or not files[0]["device_id"]):
            raise CandidateError("card_read_invalid")
    elif not isinstance(answer.get("answers"), list):
        raise CandidateError("card_read_invalid")
    return answer


def _verified_created_card(read, receipt, component_type=None):
    if (not isinstance(read, dict) or read.get("contract") != "interaction.card.read/1"
            or read.get("result") != "found" or read.get("status") != "PENDING"
            or read.get("interaction_id") != receipt.get("interaction_id")
            or read.get("task_key") != receipt.get("task_key")
            or read.get("interaction_revision") != receipt.get("interaction_revision")
            or read.get("version") != receipt.get("version")
            or read.get("answer") is not None or read.get("submission_receipt") is not None
            or read.get("component_type") not in {"single_select", "multi_select", "question_form", "file_selector"}
            or (component_type is not None and read["component_type"] != component_type)):
        raise CandidateError("card_read_invalid")


def _pending_stage(state, receipt):
    for stage, pending in state["pending_cards"].items():
        if (isinstance(pending, dict)
                and pending.get("interaction_id") == receipt["interaction_id"]
                and pending.get("interaction_revision") == receipt["interaction_revision"]
                and pending.get("task_key", f"{stage}-approval") == receipt["task_key"]):
            return stage
    return None


def _recoverable_initial_card(state, receipt):
    task_key = receipt.get("task_key")
    return (receipt.get("interaction_revision") == 1
            and isinstance(task_key, str)
            and (task_key.startswith("brief-") or task_key == "story-direction")
            and not state["pending_cards"]
            and not state["processed_interactions"]
            and all(not versions for versions in state["revisions"].values()))


def _consume_card(state, receipt, stage):
    updated = copy.deepcopy(state)
    updated["processed_interactions"].append(f"event:{receipt['event_id']}")
    if stage is not None:
        updated["pending_cards"].pop(stage, None)
    return updated


def _bind_created_card(state, receipt, workflow):
    if receipt.get("task_key") == LOCAL_IMAGE_TASK_KEY:
        updated = copy.deepcopy(state)
        if updated["pending_cards"].get("local_media") is not None:
            raise CandidateError("card_version_mismatch")
        updated["pending_cards"]["local_media"] = {
            "interaction_id": receipt["interaction_id"],
            "interaction_revision": receipt["interaction_revision"],
            "task_key": LOCAL_IMAGE_TASK_KEY,
        }
        return updated, True
    stage = {"script-approval": "script", "storyboard-approval": "storyboard"}.get(
        receipt.get("task_key")
    )
    if stage is None:
        task_key = receipt.get("task_key")
        if not (isinstance(task_key, str) and (
                task_key.startswith("brief-") or task_key == "story-direction"
                or task_key in {"script-revision-details", "storyboard-revision-details",
                                 "storyboard-retry", "storyboard-outline", AIGC_NEXT_TASK_KEY,
                                 POSTPRODUCTION_TASK_KEY, DOWNLOAD_STATUS_TASK_KEY,
                                 PRODUCTION_EXIT_TASK_KEY, EXISTING_VIDEO_SCRIPT_TASK_KEY,
                                 REFERENCE_ASSETS_TASK_KEY})):
            raise CandidateError("card_task_key_invalid")
        updated = copy.deepcopy(state)
        existing = updated.get("pending_cards", {}).get("interaction")
        if existing is not None and any(existing.get(key) != receipt.get(key)
                                        for key in ("interaction_id", "interaction_revision", "task_key")):
            raise CandidateError("card_version_mismatch")
        updated["pending_cards"]["interaction"] = {
            "interaction_id": receipt["interaction_id"],
            "interaction_revision": receipt["interaction_revision"],
            "task_key": receipt["task_key"],
        }
        return updated, True
    current = workflow.latest(state, stage)
    if current is None or receipt.get("interaction_revision") != int(current["version"][1:]):
        raise CandidateError("card_version_mismatch")
    existing = state.get("pending_cards", {}).get(stage)
    if existing is not None and (existing.get("interaction_id") != receipt["interaction_id"]
                                 or existing.get("interaction_revision") != receipt["interaction_revision"]):
        raise CandidateError("card_version_mismatch")
    bound = workflow.register_pending_card(state, stage, current["version"], {
        "state": "PENDING",
        "interaction_id": receipt["interaction_id"],
        "interaction_revision": receipt["interaction_revision"],
    })
    return bound, True


def _awaiting_card_result(state, workflow):
    stage = next((name for name in reversed(workflow.STAGES)
                  if workflow.latest(state, name) is not None), "brief")
    pending = state.get("pending_cards", {}).get("interaction", {})
    if stage == "brief" and not any(state["revisions"].values()):
        if pending.get("task_key") == "brief-start-source":
            reply = "可以直接说想拍什么或发已有文案；也可以选下方的快捷入口。"
        elif pending.get("task_key") == "brief-source-material":
            reply = "尚未收到所选素材；可在卡片中补充，或改用虚构示例。"
        else:
            reply = "请选择具体创作方向；提交后会生成剧本候选。"
    else:
        current = workflow.latest(state, stage)
        reply = f"{STAGE_LABELS[stage]} {current['version']} 已保存，请在选择卡中决定下一步。"
    return {"reply": reply,
            "stage": stage, "status": "awaiting_user"}


async def _replace_previous_release_card(host, context, identity, state, workflow):
    pending = state.get("pending_cards", {})
    for stage in ("script", "storyboard", "interaction"):
        card = pending.get(stage)
        if not isinstance(card, dict):
            continue
        if stage == "interaction" and card.get("task_key") != "storyboard-outline":
            continue
        card_id = card.get("interaction_id")
        if not isinstance(card_id, str):
            continue
        try:
            read = await host.call("interaction.card.read/1", {"interaction_id": card_id})
        except Exception:
            continue
        if read != {"contract": "interaction.card.read/1", "result": "not_found"}:
            continue
        current_stage = "script" if stage == "interaction" else stage
        current = workflow.latest(state, current_stage)
        if current is None or card.get("interaction_revision") != int(current["version"][1:]):
            continue
        if stage == "interaction" and state["confirmed"].get("script") != current["version"]:
            continue
        updated = copy.deepcopy(state)
        updated["pending_cards"].pop(stage)
        if stage == "interaction":
            updated = await _offer_storyboard_outline(host, identity, updated, workflow)
            reply = (_storyboard_outline(updated, workflow)
                     + "\n原分镜提纲卡属于旧版本，请在新卡中重新选择。")
        else:
            updated, _ = await _offer_candidate_choice(
                host, context, identity, updated, workflow, stage, current["version"],
            )
            reply = f"{STAGE_LABELS[stage]} {current['version']} 已保留。原选择卡属于旧版本，请在新卡中重新确认。"
        await host.call("runtime.trace", {
            "event": "agent.card.previous_release_replaced", "stage": current_stage,
        })
        return updated, current_stage, reply
    return state, None, None


def _created_aigc_binding(candidate, identity, content_revision):
    if not isinstance(candidate, dict) or not isinstance(candidate.get("text"), str):
        return None
    text = candidate["text"]
    if len(text) > 65536:
        return None
    decoder = json.JSONDecoder()
    receipts = []
    offset = 0
    while (start := text.find("{", offset)) != -1:
        try:
            value, end = decoder.raw_decode(text, start)
        except json.JSONDecodeError:
            offset = start + 1
            continue
        if isinstance(value, dict) and "event" in value and "task" in value:
            receipts.append(value)
        offset = end
    if len(receipts) != 1:
        return None
    created = receipts[0]
    event = created.get("event")
    task = created.get("task")
    binding = task.get("binding") if isinstance(task, dict) else None
    if not isinstance(event, dict) or not isinstance(binding, dict):
        return None
    material_task_id = binding.get("material_task_id")
    canvas_id = binding.get("canvas_id")
    if (event.get("event_type") != "aigc.task.created"
            or not isinstance(material_task_id, str) or not material_task_id
            or not isinstance(canvas_id, str) or not canvas_id
            or event.get("material_task_id") != material_task_id
            or event.get("canvas_id") != canvas_id
            or event.get("installation_id") != binding.get("installation_id")
            or event.get("conversation_id") != binding.get("conversation_id")
            or binding.get("installation_id") != identity["installation_id"]
            or binding.get("conversation_id") != identity["session_id"]
            or event.get("content_revision") != content_revision):
        return None
    return {"material_task_id": material_task_id, "canvas_id": canvas_id}


async def _verify_aigc_binding(host, binding):
    if (not isinstance(binding, dict)
            or not isinstance(binding.get("material_task_id"), str)
            or not binding["material_task_id"]
            or not isinstance(binding.get("canvas_id"), str)
            or not binding["canvas_id"]):
        return False
    try:
        snapshot = await host.call("aigc.task.snapshot/1", {
            "material_task_id": binding["material_task_id"],
        })
    except Exception:
        return False
    try:
        schema = json.loads(Path(__file__).with_name(
            "aigc-task-snapshot-response.schema.json").read_text(encoding="utf-8"))
        _card_pipeline_module().validate_live_schema(snapshot, schema)
    except (OSError, ValueError):
        return False
    return (isinstance(snapshot, dict)
            and snapshot.get("contract") == "aigc.task.snapshot/1"
            and snapshot.get("status") == "found"
            and snapshot.get("material_task_id") == binding["material_task_id"]
            and snapshot.get("canvas_id") == binding["canvas_id"])


async def _recover_aigc_binding(host, storyboard, state=None):
    version = storyboard.get("version") if isinstance(storyboard, dict) else None
    if state is None and (not isinstance(version, str) or not re.fullmatch(r"v[1-9][0-9]*", version)):
        return None, "invalid_storyboard_version"
    try:
        resolved = await host.call("aigc.task.binding.resolve/1", {})
    except Exception:
        return None, "binding_host_error"
    try:
        schema = json.loads(Path(__file__).with_name(
            "aigc-task-binding-response.schema.json").read_text(encoding="utf-8"))
        _card_pipeline_module().validate_live_schema(resolved, schema)
    except Exception:
        return None, "binding_contract_error"
    if resolved["status"] != "found":
        return None, resolved["status"]
    if state is not None:
        version = f"v{resolved['content_revision']}"
        if _aigc_revision_storyboard(state, version) is None:
            return None, "revision_mismatch"
    elif resolved["content_revision"] != int(version[1:]):
        return None, "revision_mismatch"
    revision = resolved["content_revision"]
    try:
        snapshot = await host.call("aigc.task.snapshot/1", {
            "material_task_id": resolved["material_task_id"],
        })
    except Exception:
        return None, "snapshot_host_error"
    try:
        snapshot_schema = json.loads(Path(__file__).with_name(
            "aigc-task-snapshot-response.schema.json").read_text(encoding="utf-8"))
        _card_pipeline_module().validate_live_schema(snapshot, snapshot_schema)
    except Exception:
        return None, "snapshot_contract_error"
    if (snapshot["status"] != "found"
            or snapshot["material_task_id"] != resolved["material_task_id"]
            or not snapshot["canvas_id"]):
        return None, "snapshot_mismatch"
    return {
        "material_task_id": resolved["material_task_id"],
        "canvas_id": snapshot["canvas_id"],
        "storyboard_version": version,
        "content_revision": revision,
        "source_installation_id": resolved["source_installation_id"],
    }, None


def _aigc_revision_storyboard(state, version):
    revisions = state.get("revisions", {}).get("storyboard", [])
    return next((item for item in reversed(revisions)
                 if isinstance(item, dict) and item.get("version") == version
                 and isinstance(item.get("shots"), dict)), None)


def _aigc_task_storyboard(state, workflow):
    binding = state.get("aigc_workflow")
    version = binding.get("storyboard_version") if isinstance(binding, dict) else None
    if not isinstance(version, str):
        version = state.get("aigc_create_attempt")
    if isinstance(version, str):
        return _aigc_revision_storyboard(state, version)
    return workflow.latest(state, "storyboard")


def _existing_video_script_options(state, storyboard, video_count):
    based_on = storyboard.get("based_on")
    bound_version = based_on.get("script") if isinstance(based_on, dict) else None
    versions = [item.get("version") for item in state.get("revisions", {}).get("script", [])
                if isinstance(item, dict)]
    if bound_version not in versions or len(versions) != len(set(versions)) or len(versions) > 19:
        return None, None
    options = [{"id": "script_" + version,
                "text": (f"《焕新小馆》原剧本 {version}（已有 {video_count} 段视频）"
                         if version == bound_version else
                         f"剧本 {version}（没有绑定这批视频）")}
               for version in versions]
    options.append({"id": "hold", "text": "暂不处理"})
    return options, bound_version


async def _read_video_progress(host, binding, storyboard):
    handoff = _asset_handoff_module()
    snapshot = await host.call("aigc.task.snapshot/1", {
        "material_task_id": binding["material_task_id"],
    })
    manifest = await host.call("aigc.task.assets.list/1", {
        "material_task_id": binding["material_task_id"],
    })
    shot_ids = [shot["shot_id"] for shot in storyboard["shots"]["shots"]]
    available = handoff.available_videos(binding, snapshot, manifest, shot_ids)
    return snapshot, manifest, available


def _local_download_result(task, video_count=None):
    if task["status"] == "succeeded":
        count = f"{video_count} 段" if video_count is not None else "现有"
        return {"reply": f"已将{count}视频下载到本地助手；素材下载已完成，剪辑尚未启动。",
                "stage": "storyboard", "status": "awaiting_user",
                "postproduction_ready": True}
    if task["status"] in {"failed", "cancelled"}:
        return {"reply": "视频素材未能下载完成。请在选择卡中决定重试或暂时保留，"
                         "本地助手任务中心可查看失败结果。",
                "stage": "storyboard", "status": "awaiting_user",
                "download_card_status": "failed"}
    return {"reply": "视频素材正在下载到本地助手。请在选择卡中查看结果或稍后再看。",
            "stage": "storyboard", "status": "awaiting_user",
            "download_card_status": "pending"}


def _local_compose_result(task):
    if task["status"] == "succeeded":
        if not task.get("artifact_ids") or not task.get("result_sha256"):
            return {"reply": "本地任务报告完成，但成片回执不完整；请先核查本地任务中心。",
                    "stage": "storyboard", "status": "blocked"}
        return {"reply": "本地助手已完成视频拼接。请在本地任务中心查看成片并验收，当前作品仍保留。",
                "stage": "storyboard", "status": "awaiting_user"}
    if task["status"] in {"failed", "cancelled"}:
        return {"reply": "本地视频拼接没有完成，原片段保留；请查看本地任务中心的失败结果。",
                "stage": "storyboard", "status": "blocked"}
    return {"reply": "本地视频拼接任务已受理，正在执行，稍后可查看同一任务结果。",
            "stage": "storyboard", "status": "awaiting_user"}


def _local_prepare_result(receipt):
    status = receipt["status"]
    if status == "ready" and not _compose_handoff_module().helper_ready_for_v2(receipt):
        reply = "本地助手需要更新到 1.4.10 或以上，现有视频已保留，拼接任务未启动。"
    elif status == "preparing":
        reply = "本地助手正在准备视频拼接能力。原视频已保留，稍后继续当前任务即可。"
    elif status == "device_not_ready":
        reply = "本地助手当前未连接。请在 DClaw 中连接本地助手，再继续当前任务。"
    elif status == "runner_update_required":
        reply = "本地助手需要更新。请在 DClaw 中完成更新，再继续当前任务。"
    else:
        reply = "视频拼接能力尚未准备就绪，原视频已保留，拼接任务未启动。"
    return {"reply": reply, "stage": "storyboard",
            "status": "awaiting_user" if status in {
                "ready", "preparing", "device_not_ready", "runner_update_required"} else "blocked"}


def _unreadable_download_result():
    return {"reply": "当前安装无法回读这项下载任务。请先在本地助手任务中心核对；"
                     "本轮不会重新下载。原视频素材仍保留。",
            "stage": "storyboard", "status": "awaiting_user",
            "download_card_status": "unavailable"}


def _verified_failed_download(identity, state):
    saved = state.get("aigc_localize_task")
    return (isinstance(saved, dict)
            and (identity["session_id"], saved.get("task_id")) == VERIFIED_FAILED_DOWNLOAD
            and saved.get("retry_index", 0) == 0)


async def _localize_video_progress(host, state, binding, storyboard, progress, attempt,
                                   *, retry_index=None):
    snapshot, manifest, available = progress
    handoff = _asset_handoff_module()
    changed = False
    phase = "aigc_asset_localize_plan"
    try:
        shot_ids = [shot["shot_id"] for shot in storyboard["shots"]["shots"]]
        plan = handoff.build_video_plan(binding, snapshot, manifest, shot_ids)
        base_key = plan["idempotency_key"]
        saved = state.get("aigc_localize_task")
        same_plan = (isinstance(saved, dict)
                     and saved.get("base_key", saved.get("key")) == base_key)
        if retry_index is not None and not same_plan:
            raise handoff.AssetHandoffError("localize_plan_changed")
        if same_plan and retry_index is None:
            task_id = saved["task_id"]
            key = saved["key"]
        else:
            key = (f"{base_key}-retry-{retry_index}" if retry_index is not None
                   else base_key)
            plan["idempotency_key"] = key
            phase = "aigc_asset_localize_start"
            await _card_pipeline_module().stage_guide(host, "aigc")
            started = await host.call("aigc.task.assets.localize/1", plan)
            started = handoff.verified_receipt(started, None, key, allow_rejected=True)
            if started["status"] == "rejected":
                await _trace_failure(host, phase, started["error_code"], attempt)
                reply = ("本地助手尚未就绪，本轮没有创建下载任务。请恢复连接后再试。"
                         if started["error_code"] == "LOCAL_GATEWAY.DEVICE_NOT_READY" else
                         "平台未受理本次素材下载，原素材仍保留；请按关联 ID 核查。")
                return {"reply": reply, "stage": "storyboard", "status": "blocked"}, changed
            task_id = started["task_id"]
            state["aigc_localize_task"] = {
                "task_id": task_id, "key": key, "base_key": base_key,
                "retry_index": retry_index or 0,
                "slots": [item["slot"] for item in plan["assets"]],
            }
            changed = True
        phase = "aigc_asset_localize_read"
        task = await host.call("local.task.read/1", {"task_id": task_id})
        if task == {"contract": "local.task.receipt/1", "status": "not_found"}:
            return _unreadable_download_result(), changed
        task = handoff.verified_receipt(task, task_id, key)
        return _local_download_result(task, len(available["asset_ids"])), changed
    except handoff.AssetHandoffError as exc:
        await _trace_failure(host, phase, str(exc), attempt)
        reply = ("当前成功视频无法确定可用素材或顺序，本轮没有启动本地化任务。"
                 if phase == "aigc_asset_localize_plan" else
                 "素材下载任务已受理，但回执暂时无法核验；请稍后查询当前下载任务。"
                 if phase == "aigc_asset_localize_read" else
                 "素材下载回执未通过核验，是否已受理暂时无法确认；请先查看本地助手任务中心。")
        return {"reply": reply,
                "stage": "storyboard", "status": "blocked"}, changed
    except Exception:
        await _trace_failure(host, phase, "host_or_input", attempt)
        reply = ("素材下载任务已受理，但状态暂时无法回读；请稍后查询当前下载任务。"
                 if phase == "aigc_asset_localize_read" else
                 "本次素材下载是否已受理暂时无法确认；请先查看本地助手任务中心。")
        return {"reply": reply, "stage": "storyboard", "status": "blocked"}, changed


async def _offer_postproduction_card(host, identity, state, workflow, request_text=""):
    saved = state.get("aigc_localize_task")
    if not isinstance(saved, dict) or not saved.get("task_id"):
        raise CandidateError("localize_task_missing")
    changed = False
    if not saved.get("slots"):
        binding = state.get("aigc_workflow")
        storyboard = _aigc_task_storyboard(state, workflow)
        if isinstance(binding, dict) and storyboard is not None:
            try:
                progress = await _read_video_progress(host, binding, storyboard)
                plan = _asset_handoff_module().build_video_plan(
                    binding, progress[0], progress[1],
                    [shot["shot_id"] for shot in storyboard["shots"]["shots"]])
                if plan["idempotency_key"] == saved.get("base_key", saved["key"]):
                    saved["slots"] = [item["slot"] for item in plan["assets"]]
                    changed = True
            except Exception:
                pass
    pending = state["pending_cards"].get("interaction")
    if pending is not None:
        existing = await host.call("interaction.card.read/1", {
            "interaction_id": pending["interaction_id"],
        })
        if existing == {"contract": "interaction.card.read/1", "result": "not_found"}:
            state["pending_cards"].pop("interaction")
            changed = True
        elif isinstance(existing, dict) and existing.get("status") == "SUBMITTED":
            receipt = existing.get("submission_receipt")
            if not isinstance(receipt, dict) or _pending_stage(state, receipt) != "interaction":
                raise CandidateError("card_read_invalid")
            answer = _verified_card(existing, receipt, identity)
            marker = f"event:{receipt['event_id']}"
            selected = answer.get("selected")
            safe_to_clear = (marker in state["processed_interactions"] or
                             (isinstance(selected, list) and len(selected) == 1
                              and ((pending.get("task_key") == PRODUCTION_EXIT_TASK_KEY
                                    and selected[0].get("id") == "stay")
                                   or (pending.get("task_key") == POSTPRODUCTION_TASK_KEY
                                       and selected[0].get("id") == "hold"))))
            if not safe_to_clear:
                return state, False, changed
            if marker not in state["processed_interactions"]:
                state["processed_interactions"].append(marker)
            state["pending_cards"].pop("interaction")
            changed = True
        else:
            _verified_created_card(existing, {**pending, "version": existing.get("version")},
                                   "single_select")
            if (pending.get("task_key") == POSTPRODUCTION_TASK_KEY
                    and pending.get("local_task_id") == saved["task_id"]
                    and pending.get("plan_version") == "2"):
                return state, True, changed
            if pending.get("task_key") != POSTPRODUCTION_TASK_KEY:
                return state, False, changed
            if pending.get("local_task_id") != saved["task_id"]:
                return state, False, changed
            state["pending_cards"].pop("interaction")
            changed = True
    revision_material = json.dumps(
        [saved["task_id"], len(state["processed_interactions"])],
        separators=(",", ":")).encode("utf-8")
    revision = 3_000_000 + int(hashlib.sha256(revision_material).hexdigest()[:8], 16)
    slots = saved.get("slots")
    can_compose = isinstance(slots, list) and len(slots) >= 2
    first_two_requested = bool(re.search(
        r"前\s*(?:2|两)\s*段|(?:只|仅|选|用|拼接).{0,8}(?:2|两)\s*段", request_text))
    compose_options = []
    if can_compose and len(slots) <= 16:
        if first_two_requested:
            compose_options.extend([
                {"id": "compose_first_two_preserve", "text": "前两段完整拼接，保留原声，导出 1280×720/25帧"},
                {"id": "compose_first_two_mute", "text": "前两段完整拼接，成片静音，导出 1280×720/25帧"},
            ])
        compose_options.extend([
            {"id": "compose_all_preserve", "text": f"本批 {len(slots)} 段完整拼接，保留原声，导出 1280×720/25帧"},
            {"id": "compose_all_mute", "text": f"本批 {len(slots)} 段完整拼接，成片静音，导出 1280×720/25帧"},
            {"id": "compose_custom", "text": "自定顺序、裁剪、声音或导出规格"},
        ])
    options = compose_options + [
        {"id": "review_order", "text": "核对片段顺序"},
        {"id": "continue_generation", "text": "回原画布继续制作"},
        {"id": "hold", "text": "结束本轮后期选择，保留当前剧本与素材"},
    ]
    option_ids = tuple(item["id"] for item in options)
    created = await _create_choice_card(
        host,
        "请选择本次使用的片段及声音处理；如需改顺序、裁剪或其他后期要求，"
        "请选自定并在补充信息里写明；自定项沿用卡上显示的导出规格，"
        "也可写具体宽×高和帧率。保留原声需要原片实际有音轨；"
        "结束本轮后期选择只保留当前剧本与素材，之后可再次发起；"
        "不会取消已经受理的本地任务，也不会重新下载。",
        identity=identity, state=state, task_key=POSTPRODUCTION_TASK_KEY,
        revision=revision, exact_option_ids=option_ids,
        required_option_ids=option_ids,
        fixed_card={"title": "本地素材下一步", "options": options},
    )
    created_read = await host.call("interaction.card.read/1", {
        "interaction_id": created["interaction_id"],
    })
    _verified_created_card(created_read, created, "single_select")
    state, _ = _bind_created_card(state, created, workflow)
    state["pending_cards"]["interaction"]["local_task_id"] = saved["task_id"]
    state["pending_cards"]["interaction"]["plan_version"] = "2"
    state["pending_cards"]["interaction"]["option_ids"] = list(option_ids)
    return state, True, True


async def _postproduction_plan(host, choice, supplement, slots):
    selected = slots[:2] if choice.startswith("compose_first_two") else slots
    chosen_audio = ("preserve" if choice.endswith("_preserve") else
                    "mute" if choice.endswith("_mute") else None)
    output = {"width": 1280, "height": 720, "fps": 25}
    if not supplement or not supplement.strip():
        if choice == "compose_custom":
            raise CandidateError("postproduction_rules_missing")
        # Submitted cards from earlier releases explicitly labelled these choices as silent.
        if choice in {"compose_first_two", "compose_all"}:
            chosen_audio = "mute"
        if chosen_audio is None:
            raise CandidateError("postproduction_audio_missing")
        return selected, [{"slot": slot} for slot in selected], chosen_audio, output

    rules = supplement.strip()
    if re.search(r"字幕|配音|旁白|转场|混音|背景音乐", rules):
        raise CandidateError("postproduction_operation_unsupported")
    wants_mute = bool(re.search(r"静音|无声|不要.{0,6}声音|关闭.{0,6}声音", rules))
    wants_preserve = bool(re.search(r"保留.{0,6}(?:原音|原声|声音|音轨)|原音|原声|有声", rules))
    if wants_mute and wants_preserve:
        raise CandidateError("postproduction_audio_conflict")
    requested_audio = "mute" if wants_mute else "preserve" if wants_preserve else None
    if chosen_audio is not None and requested_audio not in {None, chosen_audio}:
        raise CandidateError("postproduction_audio_conflict")
    expected_audio = chosen_audio or requested_audio
    if expected_audio is None:
        raise CandidateError("postproduction_audio_missing")
    dimensions = re.search(r"(?<!\d)(\d{2,4})\s*[xX×]\s*(\d{2,4})(?!\d)", rules)
    frame_rate = re.search(r"(?<!\d)(\d{1,2})\s*(?:fps|帧(?:/秒|每秒)?)(?!\d)", rules, re.I)
    if dimensions:
        output["width"], output["height"] = map(int, dimensions.groups())
    elif re.search(r"竖屏|横屏|\d+\s*:\s*\d+|分辨率|导出尺寸|\d{3,4}[pPkK]", rules):
        raise CandidateError("postproduction_output_missing")
    if frame_rate:
        output["fps"] = int(frame_rate.group(1))
    if (output["width"] % 2 or output["height"] % 2
            or not 16 <= output["width"] <= 3840
            or not 16 <= output["height"] <= 2160
            or not 1 <= output["fps"] <= 60):
        raise CandidateError("postproduction_output_invalid")
    prompt = [
        {"role": "system", "content": (
            "把用户已确认的后期规则转换为单个 JSON 对象，严格只含 clips 和 audio_policy。"
            "clips 按播放顺序排列，每项只含受信 slot，用户明确要求裁剪时才加毫秒整数"
            " trim_start_ms 或 trim_end_ms；未要求裁剪时只写 slot，不猜时长。"
            "audio_policy 仅为 mute 或 preserve，必须与客户明确选择的声音处理一致。"
            "用户没有说清的片段或时间不得推测，输出空 clips。不要输出 FFmpeg 命令。"
        )},
        {"role": "system", "content": "可用素材及原顺序：" + json.dumps(slots, ensure_ascii=False)
         + "；卡片基础选择：" + json.dumps(selected, ensure_ascii=False)
         + "；已确认声音处理：" + expected_audio},
        {"role": "user", "content": rules},
    ]
    candidate = await _execute_model(host, {
        "messages": prompt, "response_format": "json_object",
    }, "local")
    parsed = _decode_model_object(candidate)
    clips = parsed.get("clips")
    audio_policy = parsed.get("audio_policy")
    if (set(parsed) != {"clips", "audio_policy"}
            or not isinstance(clips, list) or not 1 <= len(clips) <= 16
            or audio_policy != expected_audio
            or any(not isinstance(clip, dict)
                   or not set(clip) <= {"slot", "trim_start_ms", "trim_end_ms"}
                   or clip.get("slot") not in slots for clip in clips)):
        raise CandidateError("postproduction_plan_invalid")
    if (any("trim_start_ms" in clip or "trim_end_ms" in clip for clip in clips)
            and not re.search(r"\d", rules)):
        raise CandidateError("postproduction_plan_invalid")
    selected = list(dict.fromkeys(clip["slot"] for clip in clips))
    return selected, clips, audio_policy, output


async def _offer_download_status_card(host, identity, state, workflow, status):
    saved = state.get("aigc_localize_task")
    if (status not in {"pending", "failed", "unavailable", "verified_failed"}
            or not isinstance(saved, dict) or not saved.get("task_id")):
        raise CandidateError("localize_task_missing")
    pending = state["pending_cards"].get("interaction")
    if pending is not None:
        if (pending.get("task_key") != DOWNLOAD_STATUS_TASK_KEY
                or pending.get("local_task_id") != saved["task_id"]):
            return state, False, False
        existing = await host.call("interaction.card.read/1", {
            "interaction_id": pending["interaction_id"],
        })
        if existing == {"contract": "interaction.card.read/1", "result": "not_found"}:
            state["pending_cards"].pop("interaction")
        else:
            _verified_created_card(existing, {**pending, "version": existing.get("version")},
                                   "single_select")
            return state, True, False
    options = ([{"id": "check", "text": "查看下载结果"},
                {"id": "hold", "text": "稍后再看"}] if status == "pending" else
               [{"id": "guide", "text": "查看本地任务中心"},
                {"id": "hold", "text": "暂时保留素材"}] if status == "unavailable" else
               [{"id": "retry", "text": "重试下载"},
                {"id": "hold", "text": "暂时保留素材"}])
    material = json.dumps([saved["task_id"], status, len(state["processed_interactions"])],
                          separators=(",", ":")).encode("utf-8")
    revision = 4_000_000 + int(hashlib.sha256(material).hexdigest()[:8], 16)
    created = await _create_choice_card(
        host,
        "本地下载任务尚在进行，请选择查看结果或稍后再看。" if status == "pending" else
        "当前安装无法读取先前下载任务。请引导客户查看本地助手任务中心；不得从此状态重试。" if status == "unavailable" else
        "旧下载任务已由开发者正式诊断确认失败。请客户选择是否用原视频重新下载；点击前不得启动任务。" if status == "verified_failed" else
        "本地下载任务已失败。客户可确认重试同一批素材，或暂时保留；不要自动重试。",
        identity=identity, state=state, task_key=DOWNLOAD_STATUS_TASK_KEY,
        revision=revision, exact_option_ids=tuple(item["id"] for item in options),
        required_option_ids=tuple(item["id"] for item in options),
        fixed_card={"title": "视频下载下一步", "options": options},
    )
    created_read = await host.call("interaction.card.read/1", {
        "interaction_id": created["interaction_id"],
    })
    _verified_created_card(created_read, created, "single_select")
    state, _ = _bind_created_card(state, created, workflow)
    state["pending_cards"]["interaction"].update({
        "local_task_id": saved["task_id"], "download_status": status,
    })
    return state, True, True


def _missing_workflow_card_request(user_text, state, workflow):
    storyboard = workflow.latest(state, "storyboard")
    return (storyboard is not None
            and state["confirmed"].get("storyboard") == storyboard["version"]
            and bool(re.search(r"(?:没|未|没有|不).{0,12}(?:出现|显示|看到).{0,12}(?:开始制作|制作卡|工作流卡|卡片)|"
                               r"(?:开始制作|制作卡|工作流卡|卡片).{0,12}(?:没|未|没有|不).{0,12}(?:出现|显示|看到)",
                               user_text)))


async def _prepare_image_workflow(host, work_context, request_text, *, card_trigger=False,
                                  shot_ids=None, identity=None, content_revision=None):
    if card_trigger and (not isinstance(shot_ids, list) or not shot_ids
                         or any(not isinstance(item, str) or not item for item in shot_ids)
                         or len(set(shot_ids)) != len(shot_ids)
                         or not isinstance(identity, dict)
                         or type(content_revision) is not int or content_revision < 1):
        raise CandidateError("field_validation")
    coverage = (
        f"已确认分镜的镜头 ID 按顺序为 {json.dumps(shot_ids, ensure_ascii=False)}。"
        f"工作流必须覆盖全部 {len(shot_ids)} 镜，每镜一个图片节点及一个以该图为首帧的视频节点，"
        f"共 {2 * len(shot_ids)} 个生成节点；缺少任一镜头时不要调用创建工具。"
        if card_trigger else ""
    )
    workflow_instruction = (
        "本轮创建一条完整的、客户触发的分镜制作工作流。先调用 aigc_workflow_catalog "
        "读取实时 WorkflowBlueprint Schema，确认 image_generate 的控制标识 "
        "aigc.image.generate-submit、video_generate 的控制标识 "
        "aigc.video.generate-submit，以及图生视频和节点间图片资产连接均可用。"
        "按当前已确认分镜的每个镜头，从 generation_brief、人物场景和道具锚点分别写图片提示词与"
        "图生视频提示词；每镜配置图片节点、以该图片输出为首帧输入的视频节点，按镜头顺序排列。"
        "画幅、分辨率、声音和时长依据客户本轮要求及已确认分镜决定，不套用固定制作参数。"
        "逐镜保留 dialogue 与 sound 中已确认的声音要求；声音开关须由已确认要求决定。"
        "先核对实时模型和 Schema 是否支持相应音频功能；如有声要求而当前模型不支持，"
        "不要创建会丢失声音的工作流，应说明能力差异并引导客户选择调整模型或后期配音。"
        "各视频节点按实时模型允许的时长设置，实际参数和连线字段必须遵守实时 Schema。"
        + coverage
        + f"使用 task_key={AIGC_STORYBOARD_TASK_KEY}、content_revision={content_revision}，"
        "只调用 aigc_workflow_create 一次，生成一张可从对话点击“开始制作”的工作流卡。"
        "工具返回后，最终正文只输出创建工具原样返回的 event 和 task 两个字段构成的 JSON 对象；"
        "未调用或创建失败时不要编造 event、task 或物理 ID。"
        "此时不启动生成、不声称已有图片或视频，也不要求客户在画布手工新增节点。"
        "如果实时 Schema 不支持视频节点或图片输出到视频首帧的连接，不创建只有图片的半条工作流，"
        "如实说明当前不能一次建成完整制作流程。"
        if card_trigger else
        "本轮仅创建一张图片生成工作流。先调用 aigc_workflow_catalog 读取实时"
        " WorkflowBlueprint Schema；确认 image_generate 控制标识"
        " aigc.image.generate-submit 可用后，调用 aigc_workflow_create 一次。"
        "用当前作品与客户要求写具体 prompt；图片数量、画幅和分辨率按客户要求及当前作品确定，"
        "参数以实时 Schema 为准。工作流是 CUSTOMER_TRIGGERED，需客户点击生成。"
        "不要创建第二个工作流、不要发起视频或本地任务，不要声称图片已经生成。"
    )
    try:
        candidate = await _execute_model(host, {
        "messages": [
            {"role": "system", "content": POLICY + "\n\n" + MEDIA_SKILL},
            {"role": "system", "content": "Current work state (trusted): " + work_context},
            {"role": "system" if card_trigger else "user", "content": (
                "可信选择卡已提交确认并继续：" + request_text if card_trigger else request_text
            )},
            {"role": "system", "content": workflow_instruction},
        ],
        "execution_mode": "agent_loop", "public_stream": False,
        "recover_empty_reply": True,
        "instruction": workflow_instruction,
        }, "aigc")
    except Exception:
        if not card_trigger:
            raise
        return None, "aigc_tool_call_error"
    if not card_trigger:
        return None, None
    binding = _created_aigc_binding(candidate, identity, content_revision)
    if binding is None:
        return None, "aigc_create_result_missing"
    if not await _verify_aigc_binding(host, binding):
        return None, "aigc_snapshot_mismatch"
    return ({**binding, "storyboard_version": f"v{content_revision}",
             "task_key": AIGC_STORYBOARD_TASK_KEY,
             "content_revision": content_revision}, None)


async def _create_choice_card(host, request_text, *, identity, state,
                              task_key, revision, component_type="single_select",
                              answer_kind="one_choice",
                              required_option_ids=(), allowed_option_ids=None,
                              exact_option_ids=None, candidate_excerpt="",
                              selector=None, fixed_card=None):
    message = request_text
    if candidate_excerpt:
        message += "\n当前候选摘录：" + candidate_excerpt[:1200]
    expected = {
        "task_key": task_key, "interaction_revision": revision,
        "component_type": component_type,
        "answer_kind": answer_kind,
        "input_policy": "card_or_text" if task_key == "brief-start-source" else "card_only",
        "required_option_ids": list(required_option_ids),
        "allowed_option_ids": list(allowed_option_ids) if allowed_option_ids is not None else None,
        "exact_option_ids": list(exact_option_ids) if exact_option_ids is not None else None,
    }
    if selector is not None:
        expected["selector"] = selector

    async def record_failure(category, attempt):
        await _trace_failure(host, "card_validation", category, attempt)

    async def record_schema_failure(field_path, constraint, attempt):
        try:
            await host.call("runtime.trace", {
                "event": "agent.card.schema_detail", "phase": "card_validation",
                "field_path": field_path, "constraint": constraint, "attempt": attempt,
            })
        except Exception:
            pass

    card_state = state
    if exact_option_ids is not None:
        card_state = {
            "confirmed": state["confirmed"],
            "latest_versions": {
                stage: revisions[-1]["version"]
                for stage, revisions in state["revisions"].items() if revisions
            },
        }
    try:
        return await _card_pipeline_module().create_card(
            host,
            [{"role": "system", "content": (
                 "依据本轮交互合同，只提出一个业务问题。业务内容由当前创作状态决定；"
                 "卡片建议与文字回退须指向同一个问题。"
             )},
             {"role": "user", "content": message}],
            card_state, identity, expected, record_failure, record_schema_failure,
            business_fallback=message,
            fixed_card=fixed_card,
        )
    except _card_pipeline_module().CardPipelineError as exc:
        raise CandidateError(exc.category, exc.fallback_text) from exc


async def _offer_candidate_choice(host, context, identity, state, workflow, stage, version):
    task_key = "brief-next" if stage == "brief" else f"{stage}-approval"
    next_label = ("剧本候选" if stage == "brief" else
                  "分镜候选" if stage == "script" else "逐镜要求候选")
    options = (
        "选项 ID 为 continue（按当前方向制作剧本）、revise-1 至 revise-4（按卡内具体方向修改）、"
        "hold（暂时保留）。标题指明当前版本；修改选项须依据当前简报给出具体改法，"
        "每项文字说明点击后的动作。"
        if stage == "brief" else
        "选项 ID 固定为 confirm_continue（确认当前版并"
        + ("查看分镜提纲" if stage == "script" else "准备完整制作工作流"
           if stage == "storyboard" else "制作逐镜要求候选")
        + "）、confirm（只确认当前版）、revise（选择具体修改）、"
        + f"continue（仅制作{next_label}，当前稿仍为候选）。"
        + "标题指明当前版本；四项文字须让客户看懂确认状态和点击后的结果，"
          "不能把 confirm_continue 与 continue 都笼统写成继续。"
        + ("分镜确认会用于制作工作流；卡片说明请客户核对画幅、声音与对白，"
           "若要调整这些内容应选修改当前稿。" if stage == "storyboard" else "")
    )
    current = workflow.latest(state, stage)
    created = await _create_choice_card(
        host,
        f"当前{STAGE_LABELS[stage]} {version} 候选已生成。"
        f"只创建一张选择卡，task_key={task_key}，"
        f"interaction_revision={int(version[1:])}。" + options,
        identity=identity, state=state, task_key=task_key, revision=int(version[1:]),
        required_option_ids=("continue", "hold") if stage == "brief" else
            ("confirm_continue", "confirm", "revise", "continue"),
        allowed_option_ids=("continue", "revise-1", "revise-2", "revise-3", "revise-4", "hold")
            if stage == "brief" else ("confirm_continue", "confirm", "revise", "continue"),
        exact_option_ids=None if stage == "brief" else
            ("confirm_continue", "confirm", "revise", "continue"),
        candidate_excerpt=current["content"] if stage == "brief" else "",
    )
    if (created.get("task_key") != task_key
            or created.get("interaction_revision") != int(version[1:])):
        raise CandidateError("card_version_mismatch")
    read = await host.call("interaction.card.read/1", {
        "interaction_id": created["interaction_id"],
    })
    _verified_created_card(read, created, "single_select")
    state, _ = _bind_created_card(state, created, workflow)
    return state, True


async def _offer_storyboard_retry(host, context, identity, state, workflow, revision=None):
    script = workflow.latest(state, "script")
    revision = int(script["version"][1:]) if revision is None else revision
    created = await _create_choice_card(
        host,
        "剧本已由可信选择卡确认，但本轮分镜生成未通过校验。"
        "只创建一张恢复卡，task_key=storyboard-retry，"
        f"interaction_revision={revision}；选项 ID 和顺序为 retry（重试制作完整分镜候选）、"
        "simplify（按剧本场次先做简版分镜候选）、hold（暂时保留当前剧本）。",
        identity=identity, state=state, task_key="storyboard-retry", revision=revision,
        exact_option_ids=("retry", "simplify", "hold"),
    )
    if (created.get("task_key") != "storyboard-retry"
            or created.get("interaction_revision") != revision):
        raise CandidateError("card_receipt_missing")
    read = await host.call("interaction.card.read/1", {
        "interaction_id": created["interaction_id"],
    })
    _verified_created_card(read, created, "single_select")
    return _bind_created_card(state, created, workflow)


def _storyboard_outline(state, workflow):
    script = workflow.latest(state, "script")
    if script is None or state["confirmed"].get("script") != script["version"]:
        raise CandidateError("field_validation")
    sections = _script_sections(script["content"])
    if not 1 <= len(sections) <= MAX_STORYBOARD_SHOTS:
        raise CandidateError("field_validation")
    lines = [f"剧本 {script['version']} 已确认。先核对分镜提纲："]
    for index, (title, body) in enumerate(sections, 1):
        excerpt = re.sub(r"\s+", " ", body).strip()[:90]
        lines.append(f"{index}. {title}" + (f"：{excerpt}" if excerpt else ""))
    return "\n".join(lines)


async def _offer_storyboard_outline(host, identity, state, workflow):
    script = workflow.latest(state, "script")
    revision = int(script["version"][1:])
    created = await _create_choice_card(
        host,
        "客户已确认剧本，已展示按剧本场次整理的分镜提纲。"
        "创建下一步选择卡，task_key=storyboard-outline；选项 ID 和顺序为 "
        "continue（提纲可用，继续制作完整逐镜分镜）、hold（暂时保留剧本，稍后继续）。"
        "不要把提纲称为完整分镜或已确认分镜。",
        identity=identity, state=state, task_key="storyboard-outline", revision=revision,
        exact_option_ids=("continue", "hold"),
    )
    if (created.get("task_key") != "storyboard-outline"
            or created.get("interaction_revision") != revision):
        raise CandidateError("card_version_mismatch")
    read = await host.call("interaction.card.read/1", {
        "interaction_id": created["interaction_id"],
    })
    _verified_created_card(read, created, "single_select")
    state, _ = _bind_created_card(state, created, workflow)
    return state


async def _recover_text_storyboard_retry(host, context, identity, state, workflow):
    script = workflow.latest(state, "script")
    if script is None or state["confirmed"].get("script") != script["version"]:
        raise CandidateError("field_validation")
    revision = int(script["version"][1:]) + 1
    for receipt in context.get("interaction_receipts", []):
        if (isinstance(receipt, dict) and receipt.get("task_key") == "storyboard-retry"
                and receipt.get("installation_id") == identity["installation_id"]
                and receipt.get("conversation_id") == identity["session_id"]
                and type(receipt.get("interaction_revision")) is int):
            revision = max(revision, receipt["interaction_revision"] + 1)
    pending = state["pending_cards"].get("interaction")
    if pending is not None:
        if pending.get("task_key") != "storyboard-retry":
            raise CandidateError("card_version_mismatch")
        read = await host.call("interaction.card.read/1", {
            "interaction_id": pending["interaction_id"],
        })
        if not isinstance(read, dict):
            raise CandidateError("card_read_invalid")
        if read.get("status") == "PENDING":
            _verified_created_card(read, {**pending, "version": read.get("version")}, "single_select")
            return state, False
        receipt = read.get("submission_receipt") if isinstance(read, dict) else None
        if not isinstance(receipt, dict) or _pending_stage(state, receipt) != "interaction":
            raise CandidateError("card_read_invalid")
        _verified_card(read, receipt, identity)
        state = copy.deepcopy(state)
        marker = f"event:{receipt['event_id']}"
        if marker not in state["processed_interactions"]:
            state["processed_interactions"].append(marker)
        state["pending_cards"].pop("interaction")
        revision = max(revision, pending["interaction_revision"] + 1)
    state, _ = await _offer_storyboard_retry(
        host, context, identity, state, workflow, revision=revision,
    )
    return state, True


def _script_sections(content):
    heading = re.compile(
        r"(?m)^[ \t]*(?:【[ \t]*场(?:景)?[ \t]*[一二三四五六七八九十百\d]+[ \t]*】|"
        r"第[一二三四五六七八九十百\d]+场(?:景)?|"
        r"场(?:景)?[ \t]*[一二三四五六七八九十百\d]+)"
        r"(?:[ \t]*[：:、.．-][ \t]*|[ \t]+)?([^\n]*)"
    )
    headings = list(heading.finditer(content))
    if not headings:
        return [("剧本场景", content)]
    sections = []
    for index, match in enumerate(headings):
        title = match.group(1).strip() or f"剧本第{index + 1}场"
        body = content[match.end():headings[index + 1].start()].strip() if index + 1 < len(headings) else content[match.end():].strip()
        if index == 0 and content[:match.start()].strip():
            body = content[:match.start()].strip() + "\n" + body
        sections.append((title, body))
    return sections


def _basic_storyboard(state, workflow, state_root, *, scene_only=False):
    script = workflow.latest(state, "script")
    if script is None or state["confirmed"].get("script") != script["version"]:
        raise CandidateError("field_validation")
    content = script["content"].strip()
    sections = _script_sections(content)
    if not 1 <= len(sections) <= MAX_STORYBOARD_SHOTS:
        raise CandidateError("field_validation")
    scene_beats = []
    for title, body in sections:
        source = body or title
        beats = [item.strip() for item in re.findall(r"[^。！？；，,\n]+[。！？；，,]?", source)
                 if item.strip()]
        scene_beats.append([source] if scene_only else (beats or [title]))
    if not scene_only:
        count = sum(len(beats) for beats in scene_beats)
        while count > MAX_STORYBOARD_SHOTS:
            pairs = ((len(beats[index]) + len(beats[index + 1]), scene_index, index)
                     for scene_index, beats in enumerate(scene_beats)
                     for index in range(len(beats) - 1))
            _, scene_index, index = min(pairs)
            beats = scene_beats[scene_index]
            beats[index:index + 2] = [beats[index] + beats[index + 1]]
            count -= 1
    scenes = {}
    shots = []
    elapsed = 0
    for scene_index, ((title, _), beats) in enumerate(zip(sections, scene_beats), 1):
        scene_id = f"SCENE-{scene_index:02d}"
        scenes[scene_id] = title
        previous = f"{title}，动作开始前"
        for beat in beats:
            shot_index = len(shots) + 1
            duration = min(60, max(3, (len(beat) + 3) // 4 + 2))
            shots.append({
                "shot_id": f"SHOT-{shot_index:02d}", "scene_id": scene_id,
                "script_version": script["version"], "status": "candidate",
                "duration_seconds": duration, "start_seconds": elapsed,
                "narrative_purpose": f"呈现{beat}",
                "start_state": previous, "end_state": beat,
                "characters": [], "props": [], "dialogue": [],
                "visual": beat, "action": beat,
                "framing_and_camera": "让主体动作与空间关系清楚可见",
                "sound": "环境声；出现对白时以已保存剧本为准",
                "generation_brief": (
                    f"{title}。呈现：{beat} 起点：{previous}；终点：{beat}。"
                    f"人物和道具状态按剧本保持连续，预估 {duration} 秒。"
                ),
                "negative_constraints": "不添加未经核实的品牌、价格、服务承诺或素材",
            })
            previous = beat
            elapsed += duration
    result = {
        "reply": ("已按当前剧本整理按场次概括的简版分镜候选。" if scene_only else
                  "已按当前剧本的可见动作整理基础分镜候选。"),
        "stage": "storyboard", "status": "candidate",
        "shots": {"format": {"planned_duration_seconds": elapsed},
                  "characters": {}, "scenes": scenes, "props": {}, "shots": shots},
    }
    return _validate_candidate({"text": json.dumps(result, ensure_ascii=False)}, state_root)


def _simplified_storyboard(state, workflow, state_root):
    return _basic_storyboard(state, workflow, state_root, scene_only=True)


def _is_script_request(messages):
    if "script" in _intent_module().prohibited_stages(_intent_module().latest_user_text(messages)):
        return False
    for message in reversed(messages):
        if isinstance(message, dict) and message.get("role") == "user":
            content = _message_text(message)
            if not content:
                return False
            text = content.lower()
            if any(term in text for term in ("aigc", "目录", "工作流")):
                return False
            for match in re.finditer(r"(?:写|出|做|生成|给|改|修改|完善|续写|重写).{0,8}(?:剧本|script)", text):
                prefix = text[max(0, match.start() - 5):match.start()]
                if not re.search(r"(?:不|别|无需).{0,3}$", prefix):
                    return True
            return False
    return False


def _is_design_revision_request(messages):
    if "design" in _intent_module().prohibited_stages(_intent_module().latest_user_text(messages)):
        return False
    for message in reversed(messages):
        if isinstance(message, dict) and message.get("role") == "user":
            content = _message_text(message)
            if not content:
                return False
            text = content.lower()
            return bool(re.search(
                r"(?:请|只).{0,60}(?:修订|修改|小修|调整|完善|重写).{0,60}"
                r"(?:w05|design|人物|场景|画风|设定)", text,
            ))
    return False


def _is_storyboard_request(messages):
    if "storyboard" in _intent_module().prohibited_stages(_intent_module().latest_user_text(messages)):
        return False
    for message in reversed(messages):
        if isinstance(message, dict) and message.get("role") == "user":
            content = _message_text(message)
            if not content:
                return False
            text = content.lower()
            if any(term in text for term in ("目录", "工作流")):
                return False
            for match in re.finditer(r"(?:写|出|做|制作|生成|给|修订|修改|完善).{0,12}(?:w06|分镜|storyboard)", text):
                prefix = text[max(0, match.start() - 5):match.start()]
                if not re.search(r"(?:不|别|无需).{0,3}$", prefix):
                    return True
            return False
    return False


def _is_storyboard_continuation(messages):
    if "storyboard" in _intent_module().prohibited_stages(_intent_module().latest_user_text(messages)):
        return False
    for message in reversed(messages):
        if isinstance(message, dict) and message.get("role") == "user":
            text = _message_text(message).lower()
            return "下一步" in text and not re.search(r"(?:不要|别|先不|暂不|无需)\s*(?:走|做|进入)?\s*下一步", text)
    return False


def _is_simple_continue_request(messages):
    for message in reversed(messages):
        if isinstance(message, dict) and message.get("role") == "user":
            text = _message_text(message).strip().lower().strip(" 。！!？?")
            return text in {"继续", "下一步", "继续下一步", "继续往下", "往下继续", "接着做"}
    return False


def _selected_direction(messages, brief):
    if brief is None:
        return None
    user_text = next((_message_text(message).strip() for message in reversed(messages)
                      if isinstance(message, dict) and message.get("role") == "user"), "")
    match = re.fullmatch(r"(?:选|选择|按|确认)?\s*([ABC])\s*(?:确认|方向|方案|走)?[。！!]?", user_text, re.I)
    if match is None:
        return None
    label = match.group(1).upper()
    available = re.findall(r"(?:方案|方向)\s*([ABC])(?![A-Za-z0-9])|^\s*([ABC])\s*[.、：:]",
                           brief["content"], re.I | re.M)
    return label if any(label in pair for pair in available) else None


def _confirmation_request(messages, latest_confirmable=None):
    user_text = next((_message_text(message).strip() for message in reversed(messages)
                      if isinstance(message, dict) and message.get("role") == "user"), "")
    if latest_confirmable is not None and re.fullmatch(r"(?:确认|确定|确认这版|确定这版|就这版|这版可以)[。！!]?", user_text):
        return (latest_confirmable, None)
    match = re.fullmatch(r"请?\s*(?:确认|确定)\s*(?:当前|这版|这一版)?\s*(剧本|分镜)\s*(v\d+)?[。！!]?",
                         user_text, re.I)
    if match is None:
        return None
    return ("script" if match.group(1) == "剧本" else "storyboard",
            match.group(2).lower() if match.group(2) else None)


def _requested_tool_action(messages):
    user_text = next((_message_text(message).strip().lower() for message in reversed(messages)
                      if isinstance(message, dict) and message.get("role") == "user"), "")
    if (re.search(r"(?:已生成|生成好|现有|已有|画布|aigc).{0,30}(?:视频|片段|素材)|"
                  r"(?:视频|片段|素材).{0,30}(?:已生成|生成好|现有|已有|画布|aigc)", user_text)
            and re.search(r"下载|保存到本地|同步到本地|导入本地|本地助手|先合成|先拼接", user_text)):
        return "aigc_assets_localize"
    if re.search(r"(?:查看|查询).{0,12}(?:素材下载|本地化)|(?:素材下载|本地化).{0,12}(?:进度|结果|状态)", user_text):
        return "aigc_assets_status"
    if re.search(r"(?:查询|查看|列出|有哪些|可用).{0,12}(?:aigc|目录|工作流)", user_text):
        return "aigc_catalog"
    image_to_video = (r"(?:图片|图像|参考图|首帧|这张图).{0,12}(?:做成|合成|制作|生成).{0,8}(?:视频|短片|片段)"
                      r"|(?:用|把).{0,12}(?:图片|图像|参考图|首帧|这张图).{0,12}(?:视频|短片|片段)"
                      r"|图生视频|图转视频")
    if (re.search(image_to_video, user_text)
            and not re.search(r"(?:不要|别|暂不|先不|无需).{0,12}(?:视频|短片|片段)", user_text)):
        return ("local_image_compose" if re.search(r"本地.{0,12}(?:无声|测试片段|静态片段)", user_text)
                else "aigc_video_create")
    image_request = r"(?:出图|文生图|(?:生成|制作|做|画).{0,8}(?:图片|图像|参考图|首帧|一张图|图))"
    if (re.search(image_request, user_text)
            and not re.search(r"(?:不要|别|暂不|先不|无需).{0,8}" + image_request, user_text)):
        return "aigc_image_create"
    if re.search(r"(?:让我选|给我选|供我选|选择卡|选项卡|几个|给我).{0,12}(?:故事方向|剧情方向|方向|方案)", user_text):
        return "story_direction_card"
    return None


def _aigc_next_step_request(messages, state):
    if not (state.get("aigc_workflow") or state.get("aigc_create_attempt")):
        return False
    text = _intent_module().latest_user_text(messages).lower()
    if re.fullmatch(r"\s*(?:我这边)?(?:已经|都)?(?:完成|做完|生成好|制作好)(?:了|啦)?[，。！!？?]*\s*", text):
        return True
    if re.search(r"(?:视频|素材|画布|工作流).{0,12}(?:完成|做完|生成好|制作好)", text):
        return True
    return bool(re.search(r"(?:完成|做完|生成好|制作好|视频|素材|画布|工作流).{0,35}"
                          r"(?:然后|接下来|下一步|怎么办|怎么做|如何继续)|"
                          r"(?:然后|接下来|下一步).{0,25}(?:视频|素材|合成|制作)", text))


def _production_request_action(text):
    """Only an explicit current-work edit may bypass the active production route."""
    text = text.lower()
    if re.search(r"(?:不要|别|先别|暂不|不想).{0,8}(?:结束|退出|放弃|取消)", text):
        return "resume"
    if re.search(r"(?:结束|退出|暂停).{0,12}(?:后期|剪辑|拼接)|"
                 r"(?:后期|剪辑|拼接).{0,12}(?:结束|退出|暂停)", text):
        return "finish_postproduction"
    if re.search(r"(?:结束|退出|放弃|取消).{0,12}(?:当前|原来|这次|这个|制作|任务|作品)|"
                 r"(?:当前|原来|这次|这个).{0,12}(?:任务|作品|制作).{0,12}(?:结束|退出|放弃|取消)", text):
        return "exit"
    new_work = re.search(r"(?:(?<!重)新|另|下一个|再来一个)"
                         r"[^。《》！？；;.!?，,、]{0,12}(?:故事|作品|剧本|漫剧|视频|任务)", text)
    if new_work and not re.search(r"(?:不要|别|无需|不必|先不|暂不|不)"
                                  r"[^。！？；;.!?，,]{0,12}$", text[:new_work.start()]):
        if (new_work.group().endswith("任务")
                and re.search(r"后期|剪辑|拼接", new_work.group())):
            return "resume"
        return "exit"
    if re.search(r"(?:修改|调整|修订|重写|重做|再写|补做|补充).{0,18}(?:当前|原|这版|已有|现有|刚才)|"
                 r"(?:当前|原|这版|已有|现有|刚才).{0,18}(?:剧本|分镜|镜头|画面).{0,12}"
                 r"(?:修改|调整|修订|重写|重做|再写|补做|补充)", text):
        return "revise_current"
    return "resume"


def _general_card_allowed(state, receipt, messages, workflow, intake_choice_allowed=False):
    task_key = receipt.get("task_key")
    if task_key == LOCAL_IMAGE_TASK_KEY:
        return (_requested_tool_action(messages) == "local_image_compose"
                and state["pending_cards"].get("local_media") is None)
    if task_key in {"brief-service-type", "brief-start-source"}:
        return (intake_choice_allowed and _requested_tool_action(messages) != "aigc_catalog"
                and all(not versions for versions in state["revisions"].values()))
    return (task_key == "story-direction" and _requested_tool_action(messages) == "story_direction_card"
            and workflow.latest(state, "script") is None)


def _has_multiple_story_directions(reply):
    labels = re.findall(r"^\s*(?:方案|方向)\s*([ABC])(?![A-Za-z0-9])|^\s*([ABC])\s*[.、：:]",
                        reply, re.I | re.M)
    return len({value.upper() for pair in labels for value in pair if value}) > 1


def _is_self_check_request(messages):
    for message in reversed(messages):
        if isinstance(message, dict) and message.get("role") == "user":
            content = _message_text(message)
            if not content:
                return False
            return bool(re.search(r"(?:自查|排查).{0,30}(?:失败|报错|不能|没发|未能)|"
                                  r"(?:失败|报错|不能|没发|未能).{0,30}(?:自查|排查)|"
                                  r"为什么.{0,30}(?:处理未能安全完成|报错)", content))
    return False


def _message_text(message):
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            block["text"] for block in content
            if isinstance(block, dict) and block.get("type") in {"text", "input_text"}
            and isinstance(block.get("text"), str)
        )
    return ""


def _self_check_reply(state, workflow, failure):
    saved = []
    for stage in ("story", "script", "design", "storyboard"):
        item = workflow.latest(state, stage)
        saved.append(f"{stage} {item['version']}" if item else f"{stage} 尚无版本")
    prefix = "我已检查当前保存的作品状态：" + "、".join(saved) + "。"
    if not isinstance(failure, dict) or failure.get("contract") != "runtime.failure.read/1":
        return prefix + "本次未取得可信的历史失败诊断，暂不能判断失败环节；已有稿件未修改。"
    if failure.get("status") == "no_record":
        return prefix + "平台近 30 天内没有可读取的本任务失败记录；已有稿件未修改。"
    if failure.get("status") != "found" or failure.get("transaction_status") != "discarded":
        return prefix + "平台诊断返回格式异常，暂不能判断失败环节；已有稿件未修改。"
    first = failure.get("first_failure")
    if failure.get("first_failure_source") != "agent_trace" or not isinstance(first, dict) or not first.get("phase") or not first.get("category"):
        return prefix + "平台记录了失败，但没有首错阶段与类别；事务已丢弃，已有稿件未修改。"
    phase, category = first["phase"], first["category"]
    allowed = {"model_call", "model_validation", "card_read", "state_read", "state_validation", "state_update", "state_stage", "input_validation"}
    categories = {"model_response_shape", "output_truncated", "json_parse", "field_validation", "state_processing", "host_or_input", "card_read_invalid", "card_answer_mismatch"}
    if phase not in allowed or category not in categories:
        return prefix + "平台记录了失败，但首错分类无法识别；已有稿件未修改。"
    detail = {
        "model_response_shape": "模型没有返回可用的可见正文",
        "output_truncated": "模型输出被标记为截断",
        "json_parse": "候选正文未能解析为 JSON",
        "field_validation": "候选字段或镜头表未通过校验",
        "state_processing": "作品状态处理失败",
        "host_or_input": "平台调用或输入处理失败",
        "card_read_invalid": "卡片状态或提交回执未通过核验",
        "card_answer_mismatch": "卡片答案与提交摘要不一致",
    }[category]
    attempt = first.get("attempt")
    attempt_text = f"，第 {attempt} 次尝试" if isinstance(attempt, int) and attempt > 0 else ""
    return prefix + f"最近一次失败的脱敏诊断为：{detail}（{phase}{attempt_text}）。这是专家记录的首错分类，平台只核实记录归属与失败终态；失败事务已丢弃，已有稿件未修改。"


def _validate_candidate(candidate, state_root):
    if not isinstance(candidate, dict) or not isinstance(candidate.get("text"), str) or not candidate["text"].strip():
        raise CandidateError("model_response_shape")
    if candidate.get("finish_reason") == "length" or candidate.get("finish_reason") == "max_tokens":
        raise CandidateError("output_truncated")
    try:
        result = json.loads(candidate["text"])
    except json.JSONDecodeError as exc:
        raise CandidateError("json_parse") from exc
    if not isinstance(result, dict):
        raise CandidateError("field_validation")
    if set(result) - {"reply", "stage", "status", "shots"}:
        raise CandidateError("field_validation")
    reply = result.get("reply")
    if not isinstance(reply, str) or not reply.strip() or len(reply) > 65536:
        raise CandidateError("field_validation")
    if _contains_internal_output(result) or _is_raw_json_reply(reply):
        raise CandidateError("field_validation")
    if not isinstance(result.get("stage"), str) or result["stage"] not in STAGES or not isinstance(result.get("status"), str) or result["status"] not in STATUSES:
        raise CandidateError("field_validation")
    if result["stage"] in {"storyboard", "shot_requirements"} and result["status"] == "candidate" and "shots" not in result:
        raise CandidateError("field_validation")
    if "shots" in result:
        spec = importlib.util.spec_from_file_location(
            "leadgen_shot_validation", Path(__file__).with_name("shot_validation.py")
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        try:
            errors = module.validate(result["shots"], Path(state_root))
        except (KeyError, TypeError, ValueError) as exc:
            raise CandidateError("field_validation") from exc
        if errors:
            raise CandidateError("field_validation")
        if result["stage"] == "shot_requirements" and result["status"] == "candidate":
            for shot in result["shots"]["shots"]:
                brief = shot.get("generation_brief")
                if not isinstance(brief, str) or not brief.strip():
                    raise CandidateError("field_validation")
    return result


def _timecode(seconds):
    whole = int(seconds)
    fraction = seconds - whole
    suffix = f"{fraction:.3f}"[1:].rstrip("0").rstrip(".") if fraction else ""
    return f"{whole // 60}:{whole % 60:02d}{suffix}"


def _render_shots(data):
    lines = []
    details = data.get("format", {})
    if isinstance(details, dict):
        summary = []
        for key, label in (("planned_duration_seconds", "总时长"), ("aspect_ratio", "画幅"),
                           ("visual_style", "画风")):
            value = details.get(key)
            if value is not None:
                summary.append(f"{label}：{value}{' 秒' if key == 'planned_duration_seconds' else ''}")
        if summary:
            lines.append(" · ".join(summary))
    for key, heading in (("characters", "人物"), ("scenes", "场景"), ("props", "道具")):
        definitions = data.get(key, {})
        if definitions:
            lines.extend([f"### {heading}", *(f"- {item_id}：{description}" for item_id, description in definitions.items()), ""])
    lines.append("### 镜头安排")
    elapsed = 0
    current_scene = None
    for shot in data["shots"]:
        if shot.get("scene_id") != current_scene:
            current_scene = shot.get("scene_id")
            if current_scene:
                lines.extend([f"#### {current_scene} · {data.get('scenes', {}).get(current_scene, '场景')}", ""])
        start = shot.get("start_seconds", elapsed)
        end = start + shot["duration_seconds"]
        heading = f"##### {shot['shot_id']} · {_timecode(start)}–{_timecode(end)}"
        lines.extend([heading, ""])
        for key, label in (("narrative_purpose", "镜头作用"),
                           ("start_state", "起点"), ("end_state", "终点"),
                           ("visual", "画面"), ("action", "动作"),
                           ("framing_and_camera", "构图与运镜")):
            if shot.get(key):
                lines.append(f"- {label}：{shot[key]}")
        for key, label in (("characters", "人物"), ("props", "道具")):
            if shot.get(key):
                lines.append(f"- {label}：{'、'.join(shot[key])}")
        if shot.get("dialogue"):
            dialogue = "；".join(
                f"{line['speaker']}：{line['text']}" for line in shot["dialogue"]
                if isinstance(line.get("text"), str) and line["text"].strip()
            )
            if dialogue:
                lines.append(f"- 对白：{dialogue}")
        for key, label in (("sound", "声音"), ("overlay", "后期文字"),
                           ("generation_brief", "生成要求"),
                           ("negative_constraints", "禁忌")):
            if shot.get(key):
                lines.append(f"- {label}：{shot[key]}")
        lines.append("")
        elapsed = end
    return "\n".join(lines).rstrip()


def _customer_reply(result, version):
    reply = result["reply"].strip()
    if re.search(r"(?im)^\s*关联\s*ID\s*[:：]", reply):
        raise CandidateError("field_validation")
    if version is not None:
        reply = f"## {STAGE_LABELS[result['stage']]} {version} · 候选\n\n{reply}"
    if "shots" in result:
        reply += "\n\n" + _render_shots(result["shots"])
    if any(marker in reply for marker in INTERNAL_OUTPUT_MARKERS) or len(reply) > 100000:
        raise CandidateError("field_validation")
    return reply


def _decode_model_object(candidate):
    if not isinstance(candidate, dict) or not isinstance(candidate.get("text"), str) or not candidate["text"].strip():
        raise CandidateError("model_response_shape")
    if candidate.get("finish_reason") in {"length", "max_tokens"}:
        raise CandidateError("output_truncated")
    content = candidate["text"].strip()
    fenced = re.fullmatch(r"```(?:json)?\s*\n([\s\S]*?)\n```", content, re.IGNORECASE)
    if fenced:
        content = fenced.group(1).strip()
    try:
        result = json.loads(content)
    except json.JSONDecodeError as exc:
        raise CandidateError("json_parse") from exc
    if not isinstance(result, dict):
        raise CandidateError("field_validation")
    return result


async def _storyboard_json(host, messages, validate, field_retry_instruction):
    retry_instruction = "上一份内部 JSON 无效。请从头重写本步骤的完整 JSON 对象，简洁、闭合，不要续写或加代码围栏。"
    for attempt in (1, 2):
        try:
            candidate = await _execute_model(host, {
                "messages": messages if attempt == 1 else [
                    {"role": "system", "content": retry_instruction},
                    *messages,
                ],
                "response_format": "json_object",
            })
        except (KeyError, TypeError, ValueError, OSError) as exc:
            category = "model_call_unavailable" if isinstance(exc, OSError) else "model_call_invalid"
            await _trace_failure(host, "model_call", category, attempt)
            if attempt == 2:
                raise CandidateError(category) from exc
            continue
        try:
            return validate(_decode_model_object(candidate))
        except CandidateError as exc:
            await _trace_failure(host, "model_validation", exc.category, attempt)
            if attempt == 2:
                raise
            if exc.category == "field_validation":
                retry_instruction = field_retry_instruction


async def _classify_intent(host, messages, state, workflow, prohibited):
    intent = _intent_module()
    latest = {stage: workflow.latest(state, stage) for stage in workflow.STAGES}
    versions = {stage: item["version"] if item is not None else None
                for stage, item in latest.items()}
    prompt = [
        {"role": "system", "content": INTENT_INSTRUCTION},
        {"role": "system", "content": "Current stages: " + json.dumps(versions, ensure_ascii=False)},
        {"role": "user", "content": intent.latest_user_text(messages)},
    ]
    for attempt in (1, 2):
        try:
            candidate = await _execute_model(host, {
                "messages": prompt if attempt == 1 else [
                    *prompt, {"role": "system", "content":
                              "上一份动作 JSON 无效。只输出 action 和 stage 两个字段，严格遵守已有阶段和否定约束。"},
                ],
                "response_format": "json_object",
            })
        except (KeyError, TypeError, ValueError, OSError) as exc:
            category = "model_call_unavailable" if isinstance(exc, OSError) else "model_call_invalid"
            await _trace_failure(host, "intent_model_call", category, attempt)
            return None
        try:
            return intent.validate_decision(
                _decode_model_object(candidate), latest, prohibited,
            )
        except (CandidateError, ValueError) as exc:
            category = exc.category if isinstance(exc, CandidateError) else "field_validation"
            await _trace_failure(host, "intent_validation", category, attempt)
    return None


async def _classify_intake(host, messages, awaiting_source=False):
    user_text = _intent_module().latest_user_text(messages)
    if re.sub(r"[\s，。！？!?.,]+", "", user_text).lower() in {
            "你好", "您好", "嗨", "开始创作", "开始制作", "我想开始创作"}:
        return "source_choice"
    prompt = [
        {"role": "system", "content": INTAKE_INSTRUCTION + (
            "客户此前选择提供素材。若本轮只是说‘我有文案’、问候或表示稍后再发，"
            "而没有具体想法、文案或剧情内容，选 source_choice；"
            "本轮实际发来了可用素材时选 draft。" if awaiting_source else "")},
        {"role": "user", "content": user_text},
    ]
    for attempt in (1, 2):
        candidate = await _execute_model(host, {
            "messages": prompt if attempt == 1 else [
                *prompt, {"role": "system", "content":
                          "上一份判断无效。只输出 decision 和 evidence；证据须逐字来自用户输入。"},
            ],
            "response_format": "json_object",
        })
        try:
            decision = _decode_model_object(candidate)
            if (set(decision) != {"decision", "evidence"}
                    or decision["decision"] not in {"answer", "draft", "source_choice", "service_choice"}
                    or not isinstance(decision["evidence"], str)
                    or decision["evidence"] not in user_text):
                raise CandidateError("field_validation")
            return decision["decision"]
        except CandidateError as exc:
            await _trace_failure(host, "intake_validation", exc.category, attempt)
    return "draft"


async def _candidate_for_stage(host, messages, stage, state_root, single_direction=False):
    if stage == "script":
        messages = [*messages, {"role": "system", "content": SCRIPT_SKILL}]
    for attempt in (1, 2):
        candidate = await _execute_model(host, {
            "messages": messages if attempt == 1 else [
                *messages, {"role": "system", "content": RETRY_INSTRUCTION},
            ],
            "response_format": "json_object",
        })
        try:
            result = _validate_candidate(candidate, state_root)
            if result["stage"] != stage or result["status"] != "candidate":
                raise CandidateError("field_validation")
            if single_direction and _has_multiple_story_directions(result["reply"]):
                raise CandidateError("multiple_story_directions")
            return result
        except CandidateError as exc:
            await _trace_failure(host, "model_validation", exc.category, attempt)
            if attempt == 2:
                raise


def _explicit_shot_limits(text):
    number = r"(\d+(?:\.\d+)?|[一二两三四五六七八九十])"
    count_match = re.search(r"(?<![A-Za-z0-9])" + number
                            + r"\s*(?:个|段|条)?\s*(?:镜头|镜|分镜|视频|片段)", text)
    duration_match = re.search(
        r"(?:每\s*(?:个|段|条)?\s*(?:镜头|镜|视频|片段)?|各)\s*"
        r"(?:为|时长|持续|计划|约)?\s*" + number + r"\s*秒", text,
    )
    chinese = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
               "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}

    def value(match):
        if match is None:
            return None
        raw = match.group(1)
        return float(chinese[raw]) if raw in chinese else float(raw)

    count = value(count_match)
    duration = value(duration_match)
    return {"count": int(count) if count is not None and count.is_integer() else None,
            "duration_seconds": duration}


def _check_shot_limits(shots, limits):
    if limits["count"] is not None and len(shots) != limits["count"]:
        raise CandidateError("field_validation")
    if limits["duration_seconds"] is not None and any(
        shot.get("duration_seconds") != limits["duration_seconds"] for shot in shots
    ):
        raise CandidateError("field_validation")


def _validate_storyboard_plan(plan, state, workflow, limits=None):
    if not {"reply", "characters", "scenes", "props", "shot_plan"}.issubset(plan):
        raise CandidateError("field_validation")
    if _contains_internal_output(plan):
        raise CandidateError("field_validation")
    if isinstance(plan["reply"], str) and _is_raw_json_reply(plan["reply"]):
        raise CandidateError("field_validation")
    if not isinstance(plan["reply"], str) or not plan["reply"].strip() or len(plan["reply"]) > 500:
        raise CandidateError("field_validation")
    for field in ("characters", "scenes", "props"):
        definitions = plan[field]
        if not isinstance(definitions, dict) or not all(
            isinstance(key, str) and key and isinstance(value, str) and value.strip()
            for key, value in definitions.items()
        ):
            raise CandidateError("field_validation")
    if not plan["characters"] or not plan["scenes"]:
        raise CandidateError("field_validation")
    rows = plan["shot_plan"]
    if not isinstance(rows, list) or not 1 <= len(rows) <= MAX_STORYBOARD_SHOTS:
        raise CandidateError("field_validation")
    if limits is not None:
        _check_shot_limits(rows, limits)
    ids = set()
    for row in rows:
        if not isinstance(row, dict) or not {
            "shot_id", "scene_id", "duration_seconds", "narrative_purpose"
        }.issubset(row):
            raise CandidateError("field_validation")
        if not isinstance(row["shot_id"], str) or not row["shot_id"] or row["shot_id"] in ids:
            raise CandidateError("field_validation")
        ids.add(row["shot_id"])
        if not isinstance(row["scene_id"], str) or row["scene_id"] not in plan["scenes"] or not isinstance(row["duration_seconds"], (int, float)) or isinstance(row["duration_seconds"], bool) or not 0 < row["duration_seconds"] <= 60:
            raise CandidateError("field_validation")
        if not isinstance(row["narrative_purpose"], str) or not row["narrative_purpose"].strip():
            raise CandidateError("field_validation")
    design = workflow.latest(state, "design")
    if design:
        known_scenes = set(re.findall(r"\bSCENE-\d+\b", design["content"]))
        used_scenes = {row["scene_id"] for row in rows}
        if (known_scenes and (limits is None or limits["count"] is None
                              or limits["count"] >= len(known_scenes))
                and (not known_scenes.issubset(plan["scenes"]) or not known_scenes.issubset(used_scenes))):
            raise CandidateError("field_validation")
    return {
        **{key: plan[key] for key in ("reply", "characters", "scenes", "props")},
        "shot_plan": [{key: row[key] for key in (
            "shot_id", "scene_id", "duration_seconds", "narrative_purpose"
        )} for row in rows],
    }


def _validate_storyboard_plan_result(value, state, workflow, state_root, limits=None):
    if isinstance(value, dict) and value.get("stage") == "storyboard" and "shots" in value:
        result = _validate_candidate({"text": json.dumps(value, ensure_ascii=False)}, state_root)
        if limits is not None:
            _check_shot_limits(result["shots"]["shots"], limits)
        design = workflow.latest(state, "design")
        if design:
            known_scenes = set(re.findall(r"\bSCENE-\d+\b", design["content"]))
            used_scenes = {shot["scene_id"] for shot in result["shots"]["shots"]}
            if (known_scenes and (limits is None or limits["count"] is None
                                  or limits["count"] >= len(known_scenes))
                    and (not known_scenes.issubset(result["shots"]["scenes"])
                         or not known_scenes.issubset(used_scenes))):
                raise CandidateError("field_validation")
        return result
    return _validate_storyboard_plan(value, state, workflow, limits)


def _normalize_storyboard_shot(shot):
    if not isinstance(shot, dict):
        raise CandidateError("field_validation")
    for alias, canonical in (("character_ids", "characters"), ("prop_ids", "props")):
        if alias in shot:
            if canonical in shot and shot[canonical] != shot[alias]:
                raise CandidateError("field_validation")
            shot[canonical] = shot.pop(alias)
    if shot.get("dialogue") is None:
        shot["dialogue"] = []
    return shot


def _validate_storyboard_batch(batch, expected, script_version, definitions=None):
    if set(batch) != {"shots"} or not isinstance(batch["shots"], list) or len(batch["shots"]) != len(expected):
        raise CandidateError("field_validation")
    if _contains_internal_output(batch):
        raise CandidateError("field_validation")
    checked = []
    for shot, row in zip(batch["shots"], expected):
        shot = _normalize_storyboard_shot(shot)
        if any(shot.get(key) != row[key] for key in ("shot_id", "scene_id", "duration_seconds")):
            raise CandidateError("field_validation")
        if shot.get("script_version") != script_version or shot.get("status") != "candidate":
            raise CandidateError("field_validation")
        for field in ("narrative_purpose", "start_state", "end_state", "visual", "action", "framing_and_camera", "sound", "generation_brief", "negative_constraints"):
            if not isinstance(shot.get(field), str) or not shot[field].strip():
                raise CandidateError("field_validation")
        if not isinstance(shot.get("characters"), list) or not isinstance(shot.get("props"), list) or not isinstance(shot.get("dialogue"), list):
            raise CandidateError("field_validation")
        if definitions is not None:
            for field in ("characters", "props"):
                if any(not isinstance(ref, str) or ref not in definitions[field]
                       for ref in shot[field]):
                    raise CandidateError("field_validation")
            if any(not isinstance(line, dict)
                   or not isinstance(line.get("speaker"), str)
                   or line["speaker"] not in definitions["characters"]
                   or not isinstance(line.get("text"), str)
                   for line in shot["dialogue"]):
                raise CandidateError("field_validation")
            if shot.get("asset_refs"):
                raise CandidateError("field_validation")
        checked.append(shot)
    return checked


async def _generate_storyboard(host, model_messages, state, workflow, state_root):
    script = workflow.latest(state, "script")
    if script is None:
        raise CandidateError("field_validation")
    user_text = _intent_module().latest_user_text(model_messages)
    if not user_text:
        raise CandidateError("field_validation")
    limits = {"count": None, "duration_seconds": None,
              **(state.get("shot_limits") or {})}
    limits.update({key: value for key, value in _explicit_shot_limits(user_text).items()
                   if value is not None})
    scope_instruction = ""
    if limits["count"] is not None:
        scope_instruction += f"本轮必须恰好 {limits['count']} 个镜头。"
    if limits["duration_seconds"] is not None:
        scope_instruction += f"每镜必须恰好 {limits['duration_seconds']:g} 秒。"
    current = {}
    for stage in ("brief", "script", "design"):
        item = workflow.latest(state, stage)
        if item is not None:
            current[stage] = {
                "version": item["version"],
                "status": item["status"],
                "content": item["content"],
            }
    source_messages = [
        {"role": "system", "content": "Current work state (trusted): "
         + json.dumps({"current": current, "confirmed": state["confirmed"]}, ensure_ascii=False)},
        {"role": "user", "content": user_text},
    ]
    plan_messages = [
        {"role": "system", "content": POLICY + "\n\n" + STORYBOARD_SKILL
         + "\n\n" + STORYBOARD_PLAN_INSTRUCTION + scope_instruction},
        *source_messages,
    ]
    plan = await _storyboard_json(
        host, plan_messages,
        lambda value: _validate_storyboard_plan_result(
            value, state, workflow, state_root, limits,
        ),
        STORYBOARD_PLAN_FIELD_RETRY + scope_instruction,
    )
    if plan.get("stage") == "storyboard":
        return plan
    rows = plan["shot_plan"]
    shots_by_id = {}
    for offset in range(0, len(rows), STORYBOARD_BATCH_SIZE):
        expected = rows[offset:offset + STORYBOARD_BATCH_SIZE]
        batch_messages = [
            {"role": "system", "content": POLICY + "\n\n" + STORYBOARD_SKILL
             + "\n\n" + STORYBOARD_BATCH_INSTRUCTION},
            *source_messages,
            {"role": "system", "content": "本轮人物、场景、道具定义：" + json.dumps({
                key: plan[key] for key in ("characters", "scenes", "props")
            }, ensure_ascii=False)},
            {"role": "system", "content": "仅生成本批：" + json.dumps(expected, ensure_ascii=False)},
        ]
        try:
            batch = await _storyboard_json(
                host, batch_messages,
                lambda value: _validate_storyboard_batch(
                    value, expected, script["version"], plan),
                STORYBOARD_BATCH_FIELD_RETRY,
            )
        except CandidateError as exc:
            if len(expected) == 1 or exc.category not in {
                    "json_parse", "output_truncated", "model_response_shape", "field_validation"}:
                raise
            batch = []
            for row in expected:
                single_messages = [
                    message if not str(message.get("content", "")).startswith("仅生成本批：")
                    else {"role": "system", "content": "仅生成本批：" + json.dumps([row], ensure_ascii=False)}
                    for message in batch_messages
                ]
                batch.extend(await _storyboard_json(
                    host, single_messages,
                    lambda value, item=row: _validate_storyboard_batch(
                        value, [item], script["version"], plan),
                    STORYBOARD_BATCH_FIELD_RETRY,
                ))
        for shot in batch:
            shots_by_id[shot["shot_id"]] = shot
    elapsed = 0
    shots = []
    for row in rows:
        shot = shots_by_id[row["shot_id"]]
        shot["narrative_purpose"] = row["narrative_purpose"]
        shot["start_seconds"] = elapsed
        shots.append(shot)
        elapsed += row["duration_seconds"]
    result = {
        "reply": plan["reply"], "stage": "storyboard", "status": "candidate",
        "shots": {
            "format": {"planned_duration_seconds": elapsed},
            "characters": plan["characters"], "scenes": plan["scenes"], "props": plan["props"],
            "shots": shots,
        },
    }
    return _validate_candidate({"text": json.dumps(result, ensure_ascii=False)}, state_root)


async def _trace_failure(host, phase, category, attempt):
    try:
        await host.call("runtime.trace", {
            "event": "agent.turn.failure", "phase": phase,
            "category": category, "attempt": attempt,
        })
    except Exception:
        pass


def _stage_state(destination, state):
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=destination.parent,
            prefix=".work-", suffix=".tmp", delete=False,
        ) as stream:
            temporary = Path(stream.name)
            json.dump(state, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
        os.replace(temporary, destination)
    except Exception:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
        raise


async def _offer_reference_assets_card(host, identity, state, workflow, revision):
    card = await _create_choice_card(
        host, "请核对当前参考视频的人物、场景、关键道具与画风。"
        "确认后直接沿来源逐镜资料进入分镜，不重新写剧本。",
        identity=identity, state=state, task_key=REFERENCE_ASSETS_TASK_KEY,
        revision=revision, exact_option_ids=("confirm", "hold"),
        required_option_ids=("confirm", "hold"),
        fixed_card={"title": "参考视频资产确认", "options": [
            {"id": "confirm", "text": "确认这些资产，进入来源分镜"},
            {"id": "hold", "text": "暂时保留，稍后核对"},
        ]},
    )
    read = await host.call("interaction.card.read/1", {
        "interaction_id": card["interaction_id"],
    })
    _verified_created_card(read, card, "single_select")
    state, _ = _bind_created_card(state, card, workflow)
    state["reference_source"]["card_revision"] = revision
    return state


async def _handle_reference_turn(request, host, context, identity, state, workflow, messages):
    reference = _reference_module()
    user_text = _intent_module().latest_user_text(messages)
    payload = reference.parse(user_text)
    submitted = _unprocessed_submission(context, identity, state)
    reference_card = (submitted is not None
                      and submitted.get("task_key") == REFERENCE_ASSETS_TASK_KEY
                      and _pending_stage(state, submitted) == "interaction")
    saved = state.get("reference_source")
    storyboard = workflow.latest(state, "storyboard")
    waiting_assets = isinstance(saved, dict) and not saved.get("assets_confirmed_version")
    waiting_storyboard = (isinstance(saved, dict) and storyboard is not None
                          and state["confirmed"].get("storyboard") != storyboard["version"])
    if payload is None and not reference_card and not (
            submitted is None and (waiting_assets or waiting_storyboard)):
        return False

    version = None
    if payload is not None:
        if any(state["revisions"].values()) or state.get("aigc_workflow"):
            result = {"reply": "当前任务已有作品。请在独立作品任务提交这份逆向资料，现有作品未改动。",
                      "stage": "design", "status": "blocked"}
        else:
            opening = state["pending_cards"].get("interaction")
            if opening is not None:
                if opening.get("task_key") not in {"brief-start-source", "brief-source-material"}:
                    raise reference.ReferenceSourceError("another interaction card is pending")
                state["processed_interactions"].append(opening["interaction_id"])
                state["pending_cards"].pop("interaction")
            assets = reference.render_assets(payload)
            state, version = workflow.propose(state, "design", assets)
            state["reference_source"] = {"data": payload, "design_version": version}
            state = await _offer_reference_assets_card(
                host, identity, state, workflow, int(version[1:]),
            )
            result = {"reply": assets, "stage": "design", "status": "candidate"}
    elif reference_card:
        read = await host.call("interaction.card.read/1", {
            "interaction_id": submitted["interaction_id"],
        })
        answer = _verified_card(read, submitted, identity)
        choice = (answer["selected"][0].get("id")
                  if read.get("component_type") == "single_select"
                  and len(answer.get("selected", [])) == 1 else None)
        saved = state.get("reference_source")
        design = workflow.latest(state, "design")
        if (not isinstance(saved, dict) or design is None
                or saved.get("design_version") != design["version"]
                or submitted["interaction_revision"] != saved.get("card_revision")):
            result = {"reply": "资产候选已变化，这张确认卡不能继续使用。",
                      "stage": "design", "status": "blocked"}
        elif choice == "hold":
            state = _consume_card(state, submitted, "interaction")
            result = {"reply": "逆向资料和资产候选已保留，尚未进入分镜。",
                      "stage": "design", "status": "awaiting_user"}
        elif choice == "confirm":
            data = saved["data"]
            board_text = reference.render_storyboard(data)
            board = data["storyboard"]
            checked = _validate_candidate({"text": json.dumps({
                "reply": board_text, "stage": "storyboard", "status": "candidate",
                "shots": board,
            }, ensure_ascii=False)}, request.state_root)
            state = _consume_card(state, submitted, "interaction")
            state["confirmed"]["design"] = design["version"]
            state["reference_source"]["assets_confirmed_version"] = design["version"]
            state, version = workflow.propose(
                state, "storyboard", checked["reply"], checked["shots"],
            )
            state, _ = await _offer_candidate_choice(
                host, context, identity, state, workflow, "storyboard", version,
            )
            result = {"reply": board_text, "stage": "storyboard", "status": "candidate"}
        else:
            result = {"reply": "这次选择无法对应当前资产候选，作品未改动。",
                      "stage": "design", "status": "blocked"}
    elif waiting_assets:
        if state["pending_cards"].get("interaction", {}).get("task_key") == REFERENCE_ASSETS_TASK_KEY:
            result = {"reply": "资产候选已保留，请在现有确认卡中决定是否进入来源分镜。",
                      "stage": "design", "status": "awaiting_user"}
        else:
            revision = saved.get("card_revision", 0) + 1
            state = await _offer_reference_assets_card(host, identity, state, workflow, revision)
            version = saved["design_version"]
            result = {"reply": "资产候选已保留，新的确认卡已就绪。",
                      "stage": "design", "status": "awaiting_user"}
    else:
        result = {"reply": "来源分镜已保存，请先核对当前分镜确认卡；本轮没有重写剧本。",
                  "stage": "storyboard", "status": "awaiting_user"}

    if version is not None or (reference_card and result["status"] != "blocked"):
        _stage_state(_state_location(request.transaction_root, identity), state)
    reply = _customer_reply(result, version)
    if result["status"] == "blocked":
        reply += f"\n\n关联 ID：{request.invocation_id}"
    await host.call("runtime.complete", {
        "invocation_id": request.invocation_id,
        "message": {"name": "assistant", "role": "assistant", "content": reply},
        "diagnostics": {"runtime": "leadgen_comic_drama", "stage": result["stage"],
                        "status": result["status"], "version": version,
                        "route": "reference_video"},
    })
    return True


class AgentRuntime:
    async def handle(self, request, host):
        phase = "session_context"
        attempt = 0
        try:
            context = await host.call("session.context", {})
            session_id = context["session_id"]
            if request.session_id != session_id:
                raise ValueError("session context mismatch")
            identity = {
                "installation_id": request.installation_id,
                "user_id": request.user_id,
                "session_id": session_id,
            }
            workflow = _workflow_module()
            phase = "state_read"
            source = _state_location(request.state_root, identity)
            state = json.loads(source.read_text(encoding="utf-8")) if source.is_file() else workflow.new_state(identity)
            phase = "state_validation"
            workflow.check_state(state, identity)
            phase = "input_validation"
            messages = request.normalized_input["messages"]
            if not isinstance(messages, list) or not messages:
                raise ValueError("missing input messages")
            recovered_binding = False
            recovery_text = _intent_module().latest_user_text(messages)
            if (not state.get("aigc_workflow") and not state.get("aigc_create_attempt")
                    and not state.get("production_closed")
                    and recovery_text.strip(" \t\r\n。！!") != EXISTING_VIDEO_RECOVERY_COMMAND
                    and state["revisions"]["storyboard"]
                    and re.search(r"剧本|故事|分镜|镜头|视频|素材|画布|制作|后期|剪辑|合成|完成|然后|接下来|下一步",
                                  recovery_text)):
                phase = "aigc_binding_resolve"
                binding, _ = await _recover_aigc_binding(host, None, state)
                if binding is not None:
                    state["aigc_workflow"] = binding
                    recovered_binding = True
            await host.call(
                "runtime.trace",
                {"event": "agent.turn.started"},
            )
            if _is_self_check_request(messages):
                phase = "failure_read"
                try:
                    failure = await host.call("runtime.failure.read/1", {})
                except Exception:
                    failure = None
                phase = "self_check_complete"
                await host.call("runtime.complete", {
                    "invocation_id": request.invocation_id,
                    "message": {"name": "assistant", "role": "assistant",
                                "content": _self_check_reply(state, workflow, failure)},
                    "diagnostics": {"runtime": "leadgen_comic_drama",
                                    "mode": "state_self_check", "state_changed": False},
                })
                return
            if await _handle_reference_turn(
                    request, host, context, identity, state, workflow, messages):
                return
            phase = "state_context"
            work_context = _current_work_context(state, workflow)
            submitted_card = _unprocessed_submission(context, identity, state)
            replaced_card_stage = None
            replaced_card_reply = None
            if submitted_card is None:
                phase = "card_read"
                state, replaced_card_stage, replaced_card_reply = await _replace_previous_release_card(
                    host, context, identity, state, workflow,
                )
            model_messages = [
                {"role": "system", "content": POLICY},
                {"role": "system", "content": "Current work state (trusted): " + work_context},
                *messages,
            ]
            intent_module = _intent_module()
            user_text = intent_module.latest_user_text(messages)
            stale_card_cleared = False
            continuing_postproduction = (bool(state.get("aigc_localize_task"))
                                       and bool(re.search(r"拼接|后期", user_text))
                                       and not re.search(r"(?:不要|别|先不|暂不).{0,8}(?:拼接|后期)", user_text)
                                       and _production_request_action(user_text) != "finish_postproduction")
            submitted_stage = (_pending_stage(state, submitted_card)
                               if submitted_card is not None else None)
            current_postproduction_card = (
                submitted_stage == "interaction"
                and state["pending_cards"]["interaction"].get("task_key") == POSTPRODUCTION_TASK_KEY)
            if (submitted_card is not None and continuing_postproduction
                    and not current_postproduction_card):
                # The text request supersedes an older card; no answer from it is applied.
                if submitted_stage is not None:
                    state["pending_cards"].pop(submitted_stage)
                    event_id = submitted_card.get("event_id")
                    if isinstance(event_id, str) and event_id:
                        state["processed_interactions"].append(f"event:{event_id}")
                    stale_card_cleared = True
                submitted_card = None
            if (submitted_card is not None
                    and _pending_stage(state, submitted_card) == "interaction"
                    and continuing_postproduction):
                try:
                    old_card = await host.call("interaction.card.read/1", {
                        "interaction_id": submitted_card["interaction_id"],
                    })
                except Exception:
                    old_card = None
                if old_card == {"contract": "interaction.card.read/1", "result": "not_found"}:
                    state["pending_cards"].pop("interaction")
                    submitted_card = None
                    stale_card_cleared = True
            prohibited = intent_module.prohibited_stages(user_text)
            compound_request = intent_module.requires_plan(user_text)
            simple_continue = _is_simple_continue_request(messages)
            selected_direction = _selected_direction(messages, workflow.latest(state, "brief")) if workflow.latest(state, "script") is None else None
            latest_confirmable = next((stage for stage in ("storyboard", "script")
                                       if workflow.latest(state, stage) is not None), None)
            confirmation_request = _confirmation_request(messages, latest_confirmable)
            explicit_design_revision = not compound_request and _is_design_revision_request(messages)
            storyboard_retry = not compound_request and (_is_storyboard_request(messages) or (
                not explicit_design_revision
                and (simple_continue or _is_storyboard_continuation(messages))
                and workflow.latest(state, "script") is not None
                and workflow.latest(state, "storyboard") is None
            )) and (
                workflow.latest(state, "brief") is not None
                or workflow.latest(state, "script") is not None
            )
            design_retry = not storyboard_retry and explicit_design_revision
            script_retry = not compound_request and not (storyboard_retry or design_retry) and (
                _is_script_request(messages) or (
                    (simple_continue or selected_direction is not None) and workflow.latest(state, "brief") is not None
                    and workflow.latest(state, "script") is None
                )
            )
            shot_requirements_retry = not compound_request and (
                simple_continue and workflow.latest(state, "storyboard") is not None
                and workflow.latest(state, "shot_requirements") is None
            )
            has_work = any(state["revisions"].values())
            recovery_command = user_text.strip(" \t\r\n。！!") == EXISTING_VIDEO_RECOVERY_COMMAND
            tool_action = ("existing_video_script_select" if recovery_command
                           else _requested_tool_action(messages))
            if (state.get("aigc_localize_task") and submitted_card is None
                    and (re.search(r"拼接", user_text) or
                         re.search(r"(?:继续|发起|开始|进行|做).{0,8}后期|"
                                   r"后期.{0,8}(?:制作|拼接)", user_text) or
                         (re.search(r"合成", user_text)
                          and (not re.search(r"下载", user_text)
                               or re.search(r"已下载|原下载|下载完成|下载好的", user_text))))
                    and not re.search(r"先.{0,12}下载.{0,20}(?:再|然后|后|先准备).{0,10}(?:拼接|合成)",
                                      user_text)
                    and not re.search(r"(?:不要|别|先不|暂不).{0,10}(?:拼接|合成)", user_text)):
                tool_action = "local_compose_offer"
            if (state.get("local_compose_task") and submitted_card is None
                    and re.search(r"查看|查询|进度|结果|状态|完成", user_text)
                    and not re.search(r"剧本|分镜|重新生成", user_text)):
                tool_action = "local_compose_status"
            if tool_action is None and _aigc_next_step_request(messages, state):
                tool_action = "aigc_next_step"
            if submitted_card is None and _missing_workflow_card_request(user_text, state, workflow):
                tool_action = "aigc_card_missing"
            production_open = bool(state.get("aigc_workflow") or state.get("aigc_create_attempt"))
            production_open = production_open and not state.get("production_closed")
            if submitted_card is None and production_open and not recovery_command:
                production_action = _production_request_action(user_text)
                if production_action == "exit":
                    tool_action = "production_exit"
                elif production_action == "finish_postproduction":
                    tool_action = "postproduction_end"
                elif (production_action != "revise_current"
                      and state.get("aigc_localize_task")
                      and tool_action in {None, "aigc_next_step"}):
                    tool_action = "aigc_assets_status"
                elif (production_action != "revise_current"
                      and tool_action not in {"aigc_next_step", "aigc_assets_localize",
                                              "aigc_assets_status", "local_compose_status", "aigc_card_missing",
                                              "aigc_catalog", "local_compose_offer"}):
                    tool_action = "aigc_next_step"
                if tool_action in {"production_exit", "postproduction_end", "aigc_next_step", "aigc_assets_status",
                                   "local_compose_status", "local_compose_offer"}:
                    script_retry = design_retry = storyboard_retry = shot_requirements_retry = False
                    confirmation_request = None
                    selected_direction = None
            elif submitted_card is None and state.get("production_closed"):
                tool_action = "production_closed"
                script_retry = design_retry = storyboard_retry = shot_requirements_retry = False
                confirmation_request = None
                selected_direction = None
            if (submitted_card is None and state.get("local_compose_pending")
                    and not state.get("production_closed")
                    and tool_action not in {"production_exit", "postproduction_end"}
                    and _production_request_action(user_text) not in {"revise_current", "finish_postproduction"}
                    and not re.search(r"(?:不要|别|先不|暂不|取消|停止).{0,6}(?:拼接|合成|制作)",
                                      user_text)):
                tool_action = "local_compose_prepare"
                script_retry = design_retry = storyboard_retry = shot_requirements_retry = False
                confirmation_request = None
                selected_direction = None
            if recovery_command:
                script_retry = design_retry = storyboard_retry = shot_requirements_retry = False
                confirmation_request = None
                selected_direction = None
            intake_choice_allowed = False
            intake_action = None
            intent_unavailable = False
            if not has_work and submitted_card is None and tool_action is None:
                phase = "intake_classification"
                waiting_for_source = state.get("awaiting_source_material") is not None
                if waiting_for_source and user_text.strip(" \t\r\n。！!") in {"暂时保留", "先保留", "稍后补充"}:
                    intake_action = "source_wait"
                elif waiting_for_source and user_text.strip(" \t\r\n。！!") in {"改用虚构示例", "先用虚构示例"}:
                    intake_action = "draft"
                else:
                    intake_action = await _classify_intake(
                        host, messages, awaiting_source=waiting_for_source)
                    if waiting_for_source and intake_action == "source_choice":
                        intake_action = "source_wait"
                intake_choice_allowed = intake_action in {"source_choice", "service_choice"}
                pending_opening = state["pending_cards"].get("interaction")
                if (intake_action in {"draft", "service_choice"}
                        and isinstance(pending_opening, dict)
                        and pending_opening.get("task_key") == "brief-start-source"):
                    state["processed_interactions"].append(pending_opening["interaction_id"])
                    state["pending_cards"].pop("interaction")
                    stale_card_cleared = True
                await host.call("runtime.trace", {
                    "event": "agent.intake.route",
                    "route": intake_action,
                })
            semantic = {"action": "answer", "stage": None} if intake_action == "answer" else None
            if (submitted_card is None and replaced_card_stage is None and confirmation_request is None
                    and not (script_retry or design_retry or storyboard_retry or shot_requirements_retry
                             or selected_direction or tool_action)
                    and has_work):
                if intent_module.sole_prohibition(user_text):
                    semantic = {"action": "hold", "stage": None}
                else:
                    phase = "intent_classification"
                    semantic = await _classify_intent(host, messages, state, workflow, prohibited)
                    if semantic is None:
                        intent_unavailable = True
                        semantic = {"action": "hold", "stage": None}
                if semantic["action"] == "confirm":
                    confirmation_request = (semantic["stage"], None)
                elif semantic["action"] == "continue":
                    if semantic["stage"] == "script":
                        script_retry = True
                    elif semantic["stage"] == "storyboard":
                        storyboard_retry = True
            general_tool_loop = tool_action == "aigc_catalog"
            planned_retry = (script_retry or design_retry or storyboard_retry or shot_requirements_retry
                             or semantic is not None or not general_tool_loop)
            attempts = (1, 2) if planned_retry else (1,)
            state_dirty = recovered_binding or stale_card_cleared or replaced_card_stage is not None
            if submitted_card is None and replaced_card_stage is None:
                new_limits = _explicit_shot_limits(user_text)
                if any(value is not None for value in new_limits.values()):
                    state["shot_limits"] = {**(state.get("shot_limits") or {}),
                                             **{key: value for key, value in new_limits.items()
                                                if value is not None}}
                    state_dirty = True
            await host.call("runtime.trace", {
                "event": "agent.turn.route", "route": (
                    "card_status" if submitted_card is not None else
                    "card_release_recovery" if replaced_card_stage is not None else
                    "confirmation" if confirmation_request is not None else
                    "local_image_compose" if tool_action == "local_image_compose" else
                    "aigc_assets_localize" if tool_action == "aigc_assets_localize" else
                    "aigc_assets_status" if tool_action == "aigc_assets_status" else
                    "aigc_next_step" if tool_action == "aigc_next_step" else
                    "existing_video_script_select" if tool_action == "existing_video_script_select" else
                    "production_exit" if tool_action == "production_exit" else
                    "postproduction_end" if tool_action == "postproduction_end" else
                    "production_closed" if tool_action == "production_closed" else
                    "aigc_image_create" if tool_action == "aigc_image_create" else
                    "aigc_video_create" if tool_action == "aigc_video_create" else
                    "aigc_card_missing" if tool_action == "aigc_card_missing" else
                    "shot_requirements" if shot_requirements_retry else
                    "storyboard" if storyboard_retry else "design" if design_retry else
                    "script" if script_retry else semantic["action"] if semantic else "general"
                ),
            })
            if submitted_card is not None:
                phase = "card_read"
                card_stage = _pending_stage(state, submitted_card)
                current_stage = next((name for name in reversed(workflow.STAGES)
                                      if workflow.latest(state, name) is not None), "brief")
                try:
                    read = await host.call("interaction.card.read/1", {
                        "interaction_id": submitted_card["interaction_id"],
                    })
                    answer = _verified_card(
                        read, submitted_card, identity,
                        allow_text_only=submitted_card["task_key"] in _card_pipeline_module().TEXT_ONLY_TASK_KEYS,
                    )
                except CandidateError as exc:
                    await _trace_failure(host, phase, exc.category, attempt)
                    result = {"reply": "这次卡片提交暂时无法核验，作品仍保持候选，请稍后重试。",
                              "stage": current_stage, "status": "blocked"}
                except Exception:
                    await _trace_failure(host, phase, "host_or_input", attempt)
                    result = {"reply": "这次卡片状态暂时无法读取，作品仍保持候选，请稍后重试。",
                              "stage": current_stage, "status": "blocked"}
                else:
                    supplement = answer.get("supplement")
                    if isinstance(supplement, str):
                        new_limits = _explicit_shot_limits(supplement)
                        if any(value is not None for value in new_limits.values()):
                            state["shot_limits"] = {**(state.get("shot_limits") or {}),
                                                     **{key: value for key, value in new_limits.items()
                                                        if value is not None}}
                            state_dirty = True
                    if card_stage is None and _recoverable_initial_card(state, submitted_card):
                        card_stage = "interaction"
                        await host.call("runtime.trace", {
                            "event": "agent.card.initial_binding_recovered",
                        })
                    if (state.get("production_closed")
                            or production_open and submitted_card["task_key"] not in
                            {AIGC_NEXT_TASK_KEY, PRODUCTION_EXIT_TASK_KEY,
                             EXISTING_VIDEO_SCRIPT_TASK_KEY, POSTPRODUCTION_TASK_KEY,
                             DOWNLOAD_STATUS_TASK_KEY}):
                        state = _consume_card(state, submitted_card, card_stage)
                        state_dirty = True
                        reply = ("这项制作任务已结束；旧卡不会修改作品。新作品请在 DClaw 新任务中开始。"
                                 if state.get("production_closed") else
                                 "原制作任务仍在进行；这张旧创作卡不会改动已绑定的素材。请继续原任务后期，或确认退出后另开任务。")
                        result = {"reply": reply,
                                  "stage": current_stage, "status": "awaiting_user"}
                    elif (card_stage == "interaction"
                          and submitted_card["task_key"] == DOWNLOAD_STATUS_TASK_KEY):
                        pending = state["pending_cards"]["interaction"]
                        saved = state.get("aigc_localize_task")
                        choice = answer["selected"][0].get("id") if read["component_type"] == "single_select" else None
                        if (not isinstance(saved, dict)
                                or pending.get("local_task_id") != saved.get("task_id")
                                or choice not in {"check", "retry", "guide", "hold"}):
                            result = {"reply": "这张下载选择卡已不对应当前任务，原素材仍保留。",
                                      "stage": current_stage, "status": "blocked"}
                        elif choice == "hold":
                            state = _consume_card(state, submitted_card, card_stage)
                            state_dirty = True
                            result = {"reply": "原视频和下载任务已保留，稍后可继续查看。",
                                      "stage": current_stage, "status": "awaiting_user"}
                        elif choice == "guide":
                            state = _consume_card(state, submitted_card, card_stage)
                            state_dirty = True
                            result = {"reply": "请打开 DClaw 本地助手任务中心，查看先前视频下载任务的状态和失败原因。"
                                               "当前版本无法回读旧安装任务，本轮没有重新下载；原素材仍保留。",
                                      "stage": current_stage, "status": "awaiting_user"}
                        else:
                            phase = "aigc_asset_localize_read"
                            try:
                                handoff = _asset_handoff_module()
                                task = await host.call("local.task.read/1", {"task_id": saved["task_id"]})
                                missing = task == {"contract": "local.task.receipt/1", "status": "not_found"}
                                if not missing:
                                    task = handoff.verified_receipt(task, saved["task_id"], saved["key"])
                            except Exception:
                                result = {"reply": "当前无法核验素材下载任务，原选择保留。",
                                          "stage": current_stage, "status": "blocked"}
                            else:
                                verified_old_failure = (missing
                                                        and pending.get("download_status") == "verified_failed"
                                                        and _verified_failed_download(identity, state))
                                if (choice == "retry"
                                        and (verified_old_failure or
                                             not missing and task["status"] in {"failed", "cancelled"})):
                                    binding = state.get("aigc_workflow")
                                    storyboard = _aigc_task_storyboard(state, workflow)
                                    phase = "aigc_asset_snapshot"
                                    try:
                                        if not isinstance(binding, dict) or storyboard is None:
                                            raise ValueError("missing source task")
                                        progress = await _read_video_progress(host, binding, storyboard)
                                    except Exception:
                                        result = {"reply": "原任务素材暂时无法核验，没有重新下载。",
                                                  "stage": current_stage, "status": "blocked"}
                                    else:
                                        retry_index = saved.get("retry_index", 0) + 1
                                        state = _consume_card(state, submitted_card, card_stage)
                                        state_dirty = True
                                        result, changed = await _localize_video_progress(
                                            host, state, binding, storyboard, progress, attempt,
                                            retry_index=retry_index)
                                        state_dirty = state_dirty or changed
                                else:
                                    state = _consume_card(state, submitted_card, card_stage)
                                    state_dirty = True
                                    result = (_unreadable_download_result() if missing else
                                              _local_download_result(task))
                    elif (card_stage == "interaction"
                          and submitted_card["task_key"] == POSTPRODUCTION_TASK_KEY):
                        pending = state["pending_cards"]["interaction"]
                        saved = state.get("aigc_localize_task")
                        choice = answer["selected"][0].get("id") if read["component_type"] == "single_select" else None
                        slots = saved.get("slots") if isinstance(saved, dict) else None
                        choices = set(pending.get("option_ids") or ())
                        if (not isinstance(saved, dict)
                                or pending.get("local_task_id") != saved.get("task_id")
                                or choice not in choices):
                            state = _consume_card(state, submitted_card, card_stage)
                            state_dirty = True
                            result = {"reply": "这张旧后期选择卡已过期，原视频仍保留。请在当前作品重新提出拼接要求。",
                                      "stage": current_stage, "status": "awaiting_user"}
                        elif choice in {"compose_first_two", "compose_all", "compose_custom",
                                        "compose_first_two_preserve", "compose_first_two_mute",
                                        "compose_all_preserve", "compose_all_mute"}:
                            phase = "local_outputs_bind"
                            try:
                                selected_slots, plan_clips, audio_policy, output = await _postproduction_plan(
                                    host, choice, answer.get("supplement"), slots)
                                await _card_pipeline_module().stage_guide(host, "local")
                                prepared, bound, started = await _compose_handoff_module().bind_prepare_and_start(
                                    host, saved["task_id"], selected_slots,
                                    clips=plan_clips, audio_policy=audio_policy, output=output)
                                if bound["status"] != "bound":
                                    result = {"reply": "原下载任务的文件本轮无法绑定，拼接任务未启动。"
                                              "请核对本地助手连接和原任务状态。",
                                              "stage": current_stage, "status": "blocked"}
                                elif (prepared["status"] != "ready"
                                      or not _compose_handoff_module().helper_ready_for_v2(prepared)):
                                    state = _consume_card(state, submitted_card, card_stage)
                                    if (prepared["status"] in {
                                            "ready", "preparing", "device_not_ready",
                                            "runner_update_required"}):
                                        state["local_compose_pending"] = {
                                            "source_task_id": saved["task_id"], "slots": selected_slots,
                                            "clips": plan_clips, "audio_policy": audio_policy,
                                            "output": output,
                                        }
                                    state_dirty = True
                                    result = _local_prepare_result(prepared)
                                elif started["status"] in {"rejected", "unavailable", "not_found"}:
                                    result = {"reply": "本地助手未受理视频拼接任务，原素材仍保留。",
                                              "stage": current_stage, "status": "blocked"}
                                else:
                                    state["local_compose_task"] = {
                                        "task_id": started["task_id"],
                                        "key": started["idempotency_key"],
                                        "source_task_id": saved["task_id"],
                                        "slots": selected_slots,
                                    }
                                    state = _consume_card(state, submitted_card, card_stage)
                                    state_dirty = True
                                    result = _local_compose_result(started)
                            except CandidateError as exc:
                                await _trace_failure(host, "postproduction_plan", exc.category, attempt)
                                state = _consume_card(state, submitted_card, card_stage)
                                state_dirty = True
                                detail = ("请明确选择保留原声或成片静音。" if exc.category ==
                                          "postproduction_audio_missing" else
                                          "卡片选择与补充信息中的声音要求冲突，请重新选择。" if exc.category ==
                                          "postproduction_audio_conflict" else
                                          "当前公共拼接能力不支持这项后期操作，请调整需求或等待相应能力。" if exc.category ==
                                          "postproduction_operation_unsupported" else
                                          "请给出具体宽×高和帧率，或选择卡片所列的导出规格。" if exc.category in
                                          {"postproduction_output_missing", "postproduction_output_invalid"} else
                                          "请写明要用哪些片段、顺序和需要的裁剪。")
                                result = {"reply": "本次后期任务未启动，原视频保留。" + detail,
                                          "stage": current_stage, "status": "awaiting_user"}
                            except Exception:
                                await _trace_failure(host, phase, "prepare_bind_or_start_unverified", attempt)
                                result = {"reply": "本地视频任务状态暂时无法核验。"
                                          "原素材未重新下载，请先查询本地任务中心。",
                                          "stage": current_stage, "status": "blocked"}
                        elif choice == "review_order":
                            binding = state.get("aigc_workflow")
                            storyboard = _aigc_task_storyboard(state, workflow)
                            phase = "aigc_asset_snapshot"
                            try:
                                if not isinstance(binding, dict) or storyboard is None:
                                    raise ValueError("missing source task")
                                snapshot, manifest, available = await _read_video_progress(
                                    host, binding, storyboard)
                                plan = _asset_handoff_module().build_video_plan(
                                    binding, snapshot, manifest,
                                    [shot["shot_id"] for shot in storyboard["shots"]["shots"]])
                                if plan["idempotency_key"] != saved.get("base_key", saved["key"]):
                                    raise ValueError("download selection changed")
                            except Exception:
                                state = _consume_card(state, submitted_card, card_stage)
                                state_dirty = True
                                result = {"reply": "原素材清单暂时无法与本次下载计划对应，顺序未核对。",
                                          "stage": current_stage, "status": "blocked"}
                            else:
                                names = {item["asset_id"]: item["name"] for item in manifest["assets"]}
                                rows = [f"{index}. {names.get(asset_id) or asset_id}"
                                        for index, asset_id in enumerate(available["asset_ids"][:20], 1)]
                                if len(available["asset_ids"]) > 20:
                                    rows.append(f"其余 {len(available['asset_ids']) - 20} 段仍按计划顺序保留。")
                                order_note = ("已按原分镜顺序排列。" if available["order_verified"]
                                              else "镜头号未全部对应，当前顺序按视频节点标识排列，合成前需人工核对。")
                                state = _consume_card(state, submitted_card, card_stage)
                                state_dirty = True
                                result = {"reply": "原下载计划的片段顺序：\n" + "\n".join(rows)
                                          + "\n" + order_note
                                          + "本轮未启动新后期任务；实际本地文件将在拼接前绑定核验。",
                                          "stage": current_stage, "status": "awaiting_user"}
                        else:
                            state = _consume_card(state, submitted_card, card_stage)
                            state_dirty = True
                            reply = ("请在原制作画布继续生成剩余镜头；原本地任务保持不变。"
                                     if choice == "continue_generation" else
                                     "本轮后期选择已结束，当前剧本与素材保留；"
                                     "之后可再次提出后期要求。已受理的本地任务不受影响。")
                            result = {"reply": reply, "stage": current_stage,
                                      "status": "awaiting_user"}
                    elif (card_stage == "interaction"
                          and submitted_card["task_key"] == EXISTING_VIDEO_SCRIPT_TASK_KEY):
                        pending = state["pending_cards"]["interaction"]
                        choice = answer["selected"][0].get("id") if read["component_type"] == "single_select" else None
                        binding = state.get("aigc_workflow")
                        storyboard = _aigc_task_storyboard(state, workflow)
                        based_on = storyboard.get("based_on") if isinstance(storyboard, dict) else None
                        bound_version = based_on.get("script") if isinstance(based_on, dict) else None
                        versions = {item.get("version") for item in state["revisions"]["script"]
                                    if isinstance(item, dict)}
                        allowed = {"hold"} | {"script_" + version for version in versions
                                              if isinstance(version, str)}
                        if (not isinstance(binding, dict) or storyboard is None
                                or pending.get("material_task_id") != binding.get("material_task_id")
                                or pending.get("bound_script_version") != bound_version
                                or choice not in allowed):
                            result = {"reply": "剧本选择与原制作任务无法核对；没有下载素材或新建画布。",
                                      "stage": current_stage, "status": "blocked"}
                        elif choice == "hold":
                            state = _consume_card(state, submitted_card, card_stage)
                            state_dirty = True
                            result = {"reply": "原制作任务和已有视频已保留，稍后可继续。",
                                      "stage": current_stage, "status": "awaiting_user"}
                        elif choice != "script_" + bound_version:
                            state = _consume_card(state, submitted_card, card_stage)
                            state_dirty = True
                            result = {"reply": ("所选剧本没有绑定原画布的这批视频。"
                                               "原《焕新小馆》任务未改变；要用已有视频，请重新选择原剧本。"),
                                      "stage": current_stage, "status": "awaiting_user"}
                        else:
                            phase = "aigc_asset_snapshot"
                            try:
                                progress = await _read_video_progress(host, binding, storyboard)
                                if not progress[2]["asset_ids"]:
                                    raise ValueError("no successful videos")
                            except Exception:
                                result = {"reply": "原剧本的成功视频暂时无法核验；没有启动本地任务。",
                                          "stage": current_stage, "status": "blocked"}
                            else:
                                state = _consume_card(state, submitted_card, card_stage)
                                state_dirty = True
                                result, changed = await _localize_video_progress(
                                    host, state, binding, storyboard, progress, attempt)
                                state_dirty = state_dirty or changed
                    elif (card_stage == "interaction"
                          and submitted_card["task_key"] == PRODUCTION_EXIT_TASK_KEY):
                        pending = state["pending_cards"]["interaction"]
                        choice = answer["selected"][0].get("id") if read["component_type"] == "single_select" else None
                        binding = state.get("aigc_workflow")
                        if (not isinstance(binding, dict)
                                or pending.get("material_task_id") != binding.get("material_task_id")
                                or choice not in {"exit", "stay"}):
                            result = {"reply": "退出选择无法对应原制作任务，任务仍保留。",
                                      "stage": current_stage, "status": "blocked"}
                        else:
                            state = _consume_card(state, submitted_card, card_stage)
                            state_dirty = True
                            if choice == "exit":
                                state["production_closed"] = {
                                    "material_task_id": binding["material_task_id"],
                                    "event_id": submitted_card["event_id"],
                                }
                                result = {"reply": "已结束当前剧本制作，现有素材和历史稿件保留。新剧本请在 DClaw 新任务中开始。",
                                          "stage": current_stage, "status": "awaiting_user"}
                            else:
                                result = {"reply": "当前剧本制作保持进行中，可继续使用已有视频多次发起后期处理。",
                                          "stage": current_stage, "status": "awaiting_user"}
                    elif card_stage == "local_media" and read["component_type"] == "file_selector":
                        result = {"reply": (
                            "图片选择已核验，但本地视频任务暂时无法安全启动；"
                            "选择记录仍保留，稍后可从这里继续。"
                        ), "stage": current_stage, "status": "blocked"}
                    elif card_stage == "interaction" and submitted_card["task_key"] == AIGC_NEXT_TASK_KEY:
                        pending = state["pending_cards"]["interaction"]
                        choice = answer["selected"][0].get("id") if read["component_type"] == "single_select" else None
                        binding = state.get("aigc_workflow")
                        storyboard = _aigc_task_storyboard(state, workflow)
                        phase = "aigc_asset_snapshot"
                        try:
                            if not isinstance(binding, dict) or storyboard is None:
                                raise ValueError("missing trusted AIGC work")
                            progress = await _read_video_progress(host, binding, storyboard)
                        except Exception:
                            result = {"reply": "当前制作任务或素材暂时无法核验，没有启动本地任务。",
                                      "stage": current_stage, "status": "blocked"}
                        else:
                            snapshot, _, available = progress
                            if (pending.get("material_task_id") != binding["material_task_id"]
                                    or pending.get("task_version") != snapshot["task_version"]
                                    or pending.get("asset_ids") != available["asset_ids"]):
                                result = {"reply": "视频素材状态已变化，原选择不再适用；请按当前进度重新选择。",
                                          "stage": current_stage, "status": "blocked"}
                            elif choice == "use_available" and available["asset_ids"]:
                                phase = "aigc_asset_localize"
                                result, localized = await _localize_video_progress(
                                    host, state, binding, storyboard, progress, attempt,
                                )
                                state_dirty = state_dirty or localized
                            elif choice == "continue_generation":
                                result = {"reply": "请在现有制作任务中继续生成未完成镜头；已生成的视频仍保留。",
                                          "stage": current_stage, "status": "awaiting_user"}
                            elif choice == "hold":
                                result = {"reply": "现有视频素材和制作任务已保留，稍后可继续。",
                                          "stage": current_stage, "status": "awaiting_user"}
                            else:
                                result = {"reply": "这次选择无法对应当前素材进度，没有启动本地任务。",
                                          "stage": current_stage, "status": "blocked"}
                        state = _consume_card(state, submitted_card, card_stage)
                        state_dirty = True
                    elif card_stage in {"script", "storyboard"}:
                        selected = answer.get("selected")
                        choice = selected[0].get("id") if (
                            read["component_type"] == "single_select"
                            and isinstance(selected, list) and len(selected) == 1
                        ) else None
                        if choice in {"confirm", "confirm_continue", "revise", "continue"}:
                            event = {
                                "state": "SUBMITTED", "stage": card_stage,
                                "identity": identity,
                                "interaction_id": submitted_card["interaction_id"],
                                "interaction_revision": submitted_card["interaction_revision"],
                                "version": state["pending_cards"][card_stage]["version"],
                                "task_key": submitted_card["task_key"],
                                "choice": choice, "event_id": submitted_card["event_id"],
                            }
                            label = STAGE_LABELS[card_stage]
                            if choice in {"confirm", "confirm_continue"}:
                                state = workflow.apply_verified_submission(
                                    state, {**event, "choice": "confirm"}
                                )
                                state_dirty = True
                                if choice == "confirm_continue" and card_stage == "script":
                                    phase = "card_create"
                                    try:
                                        outline = _storyboard_outline(state, workflow)
                                        state = await _offer_storyboard_outline(
                                            host, identity, state, workflow,
                                        )
                                        result = {"reply": outline, "stage": "script",
                                                  "status": "awaiting_user"}
                                    except CandidateError:
                                        result = {"reply": (
                                            f"剧本 {event['version']} 已确认，分镜提纲选择卡未能创建。"
                                            "当前剧本已保留。"
                                        ), "stage": "script", "status": "blocked"}
                                elif choice == "confirm_continue":
                                    phase = "aigc_workflow_request"
                                    storyboard = workflow.latest(state, "storyboard")
                                    shot_ids = [shot["shot_id"] for shot in storyboard["shots"]["shots"]]
                                    revision = int(storyboard["version"][1:])
                                    state["aigc_create_attempt"] = storyboard["version"]
                                    binding, reason = await _prepare_image_workflow(
                                        host, _current_work_context(state, workflow),
                                        "依据刚确认的整份分镜准备完整图片与图生视频工作流。",
                                        card_trigger=True, shot_ids=shot_ids,
                                        identity=identity, content_revision=revision,
                                    )
                                    if binding is None:
                                        await _trace_failure(host, phase, reason, 1)
                                        result = {"reply": (
                                            f"{label} {event['version']} 已确认，但制作工作流没有取得可核验的创建回执。"
                                            "本轮不能确认“开始制作”卡已创建；作品已保留。"
                                        ), "stage": card_stage, "status": "blocked"}
                                    else:
                                        state["aigc_workflow"] = binding
                                        result = {"reply": (
                                            f"{label} {event['version']} 已确认，完整制作工作流任务已创建。"
                                            "请在任务卡点击“开始制作”；此时尚未生成图片或视频。"
                                        ), "stage": card_stage, "status": "awaiting_user"}
                                else:
                                    result = {"reply": f"{label} {event['version']} 已确认。",
                                              "stage": card_stage, "status": "awaiting_user"}
                            elif choice == "continue":
                                phase = "model_call"
                                next_stage = "storyboard" if card_stage == "script" else "shot_requirements"
                                next_messages = [
                                    {"role": "system", "content": POLICY},
                                    {"role": "system", "content": "Current work state (trusted): " + work_context},
                                    {"role": "user", "content":
                                     "依据当前保存的" + label + "继续制作" + STAGE_LABELS[next_stage]
                                     + "候选；保持当前稿候选状态，不确认版本。"},
                                ]
                                if next_stage == "storyboard":
                                    result = await _generate_storyboard(
                                        host, next_messages, state, workflow, request.state_root,
                                    )
                                else:
                                    result = await _candidate_for_stage(
                                        host, next_messages, next_stage, request.state_root,
                                    )
                                state = _consume_card(state, submitted_card, card_stage)
                                state_dirty = True
                            elif isinstance(answer.get("supplement"), str) and answer["supplement"].strip():
                                phase = "model_call"
                                revision_messages = [
                                    {"role": "system", "content": POLICY},
                                    {"role": "system", "content": "Current work state (trusted): " + work_context},
                                    {"role": "system", "content": "客户通过当前确认卡选择修改 " + label
                                     + "，可信修改意见：" + answer["supplement"].strip()
                                     + "。只生成完整的当前阶段新版候选，不称已确认。"},
                                ]
                                try:
                                    if card_stage == "storyboard":
                                        result = await _generate_storyboard(
                                            host, revision_messages, state, workflow, request.state_root,
                                        )
                                    else:
                                        for revision_attempt in (1, 2):
                                            candidate = await _execute_model(host, {
                                                "messages": revision_messages,
                                                "response_format": "json_object",
                                            })
                                            try:
                                                result = _validate_candidate(candidate, request.state_root)
                                                if result["stage"] != card_stage or result["status"] != "candidate":
                                                    raise CandidateError("field_validation")
                                                break
                                            except CandidateError as exc:
                                                await _trace_failure(host, "model_validation", exc.category, revision_attempt)
                                                if revision_attempt == 2:
                                                    raise
                                    state = workflow.apply_verified_submission(state, event)
                                    state_dirty = True
                                except CandidateError:
                                    result = {"reply": "已收到修改选择，但新版候选尚未安全生成；原稿和确认状态未变。请稍后继续。",
                                              "stage": card_stage, "status": "blocked"}
                            else:
                                phase = "model_call"
                                detail_key = f"{card_stage}-revision-details"
                                created = await _create_choice_card(
                                    host,
                                    f"客户已通过 {label} {event['version']} 确认卡选择需要修改，"
                                    f"但未填写具体意见。只创建修改选择卡，task_key={detail_key}，"
                                    f"interaction_revision={submitted_card['interaction_revision']}，"
                                    "依据当前稿给出 2 到 4 个具体、互不重复且可直接执行的修改选项，"
                                    "选项 ID 使用 revise-1、revise-2 等；另给 keep（暂时保留当前稿）。"
                                    "可允许在卡片内补充说明；不要创建自由填写卡。",
                                    identity=identity, state=state, task_key=detail_key,
                                    revision=submitted_card["interaction_revision"],
                                    required_option_ids=("keep",),
                                    allowed_option_ids=("revise-1", "revise-2", "revise-3", "revise-4", "keep"),
                                    candidate_excerpt=workflow.latest(state, card_stage)["content"],
                                )
                                phase = "card_receipt_read"
                                if (created.get("task_key") == detail_key
                                        and created.get("interaction_revision") == submitted_card["interaction_revision"]):
                                    phase = "card_read"
                                    created_read = await host.call("interaction.card.read/1", {
                                        "interaction_id": created["interaction_id"],
                                    })
                                    _verified_created_card(created_read, created, "single_select")
                                    state = workflow.apply_verified_submission(state, event)
                                    state, _ = _bind_created_card(state, created, workflow)
                                    state_dirty = True
                                    result = _awaiting_card_result(state, workflow)
                                else:
                                    result = {"reply": "已收到修改选择，但本轮未能创建补充卡；原稿和确认状态未变。",
                                              "stage": card_stage, "status": "blocked"}
                        else:
                            state = _consume_card(state, submitted_card, card_stage)
                            state_dirty = True
                            result = {"reply": "这张选择卡的选项无法对应当前稿，确认状态未改变。",
                                      "stage": card_stage, "status": "blocked"}
                    elif card_stage == "interaction" and submitted_card["task_key"] == "storyboard-outline":
                        selected = answer.get("selected", [])
                        choice = selected[0].get("id") if (
                            read["component_type"] == "single_select" and len(selected) == 1
                        ) else None
                        script = workflow.latest(state, "script")
                        if (script is None or state["confirmed"].get("script") != script["version"]
                                or submitted_card["interaction_revision"] != int(script["version"][1:])):
                            result = {"reply": "剧本已变化，这张提纲卡不能继续使用。",
                                      "stage": "script", "status": "blocked"}
                        elif choice == "hold":
                            state = _consume_card(state, submitted_card, card_stage)
                            state_dirty = True
                            result = {"reply": "已保留确认的剧本，分镜尚未制作。",
                                      "stage": "script", "status": "awaiting_user"}
                        elif choice == "continue":
                            phase = "model_call"
                            try:
                                result = await _generate_storyboard(
                                    host, [{"role": "user", "content":
                                            "依据刚核对的分镜提纲和已确认剧本，制作完整逐镜分镜候选。"}],
                                    state, workflow, request.state_root,
                                )
                            except CandidateError:
                                phase = "card_create"
                                state = _consume_card(state, submitted_card, card_stage)
                                state, _ = await _offer_storyboard_retry(
                                    host, context, identity, state, workflow,
                                    revision=submitted_card["interaction_revision"] + 1,
                                )
                                state_dirty = True
                                result = {"reply": "完整分镜尚未生成，已确认剧本保留；恢复选择卡已就绪。",
                                          "stage": "script", "status": "blocked"}
                            else:
                                state = _consume_card(state, submitted_card, card_stage)
                                state_dirty = True
                        else:
                            result = {"reply": "这次选择无法对应分镜提纲，作品未改动。",
                                      "stage": "script", "status": "blocked"}
                    elif card_stage == "interaction" and submitted_card["task_key"] == "storyboard-retry":
                        selected = answer.get("selected", [])
                        choice = selected[0].get("id") if (
                            read["component_type"] == "single_select" and len(selected) == 1
                        ) else None
                        script = workflow.latest(state, "script")
                        if (script is None or state["confirmed"].get("script") != script["version"]
                                or submitted_card["interaction_revision"] < int(script["version"][1:])):
                            result = {"reply": "当前剧本已变化，这张重试卡不能继续使用。",
                                      "stage": "script", "status": "blocked"}
                        elif choice == "hold":
                            state = _consume_card(state, submitted_card, card_stage)
                            state_dirty = True
                            result = {"reply": "已保留当前剧本。", "stage": "script",
                                      "status": "awaiting_user"}
                        elif choice == "retry":
                            phase = "model_call"
                            try:
                                result = await _generate_storyboard(
                                    host, [
                                        {"role": "system", "content": POLICY},
                                        {"role": "user", "content":
                                         "依据已确认剧本重新制作完整分镜候选。"},
                                    ], state, workflow, request.state_root,
                                )
                            except CandidateError:
                                phase = "card_create"
                                state = _consume_card(state, submitted_card, card_stage)
                                state, _ = await _offer_storyboard_retry(
                                    host, context, identity, state, workflow,
                                    revision=submitted_card["interaction_revision"] + 1,
                                )
                                state_dirty = True
                                result = {"reply": "分镜候选仍未生成，当前剧本已保留；新的分镜选择卡已就绪。",
                                          "stage": "script", "status": "blocked"}
                            else:
                                state = _consume_card(state, submitted_card, card_stage)
                                state_dirty = True
                        elif choice == "simplify":
                            result = _simplified_storyboard(state, workflow, request.state_root)
                            state = _consume_card(state, submitted_card, card_stage)
                            state_dirty = True
                        else:
                            result = {"reply": "这次选择无法对应当前分镜重试卡，作品未改动。",
                                      "stage": "script", "status": "blocked"}
                    elif card_stage == "interaction" and submitted_card["task_key"] == "brief-next":
                        selected = answer.get("selected", [])
                        option = selected[0] if read["component_type"] == "single_select" and len(selected) == 1 else {}
                        choice = option.get("id")
                        if choice == "hold":
                            state = _consume_card(state, submitted_card, card_stage)
                            state_dirty = True
                            result = {"reply": "当前候选已保留。", "stage": "brief", "status": "awaiting_user"}
                        elif choice == "continue" or (isinstance(choice, str) and re.fullmatch(r"revise-[1-4]", choice)):
                            phase = "model_call"
                            target_stage = "script" if choice == "continue" else "brief"
                            direction = option["text"]
                            if isinstance(answer.get("supplement"), str) and answer["supplement"].strip():
                                direction += "；补充：" + answer["supplement"].strip()
                            next_messages = [
                                {"role": "system", "content": POLICY},
                                {"role": "system", "content": "Current work state (trusted): " + work_context},
                                {"role": "system", "content": (
                                    "客户已在当前简报选择卡中选择：" + direction
                                    + "。只生成一份完整的" + STAGE_LABELS[target_stage]
                                    + "候选，不要求客户再输入指令，也不在此模型调用中建卡。"
                                )},
                            ]
                            result = await _candidate_for_stage(
                                host, next_messages, target_stage, request.state_root,
                                single_direction=target_stage == "brief",
                            )
                            state = _consume_card(state, submitted_card, card_stage)
                            state_dirty = True
                        else:
                            result = {"reply": "这次选择无法对应当前简报，原稿未改动。",
                                      "stage": "brief", "status": "blocked"}
                    elif card_stage == "interaction" and submitted_card["task_key"].startswith("brief-"):
                        phase = "model_call"
                        task_key = submitted_card["task_key"]
                        selected = answer.get("selected", [])
                        source_choice = selected[0].get("id") if len(selected) == 1 else None
                        supplement = answer.get("supplement")
                        has_material = isinstance(supplement, str) and bool(supplement.strip())
                        missing_source = ((task_key == "brief-start-source"
                                           and source_choice in {"idea", "copy"} and not has_material)
                                          or (task_key == "brief-source-material"
                                              and source_choice == "provide" and not has_material))
                        if missing_source:
                            state = _consume_card(state, submitted_card, card_stage)
                            state["awaiting_source_material"] = (
                                "material" if source_choice == "provide" else source_choice)
                            state_dirty = True
                            result = {"reply": "已收到选择。请直接在对话中发送想法、文案或剧本；收到具体内容后继续起稿。",
                                      "stage": "brief", "status": "awaiting_user"}
                        elif task_key == "brief-source-material" and source_choice == "hold":
                            state = _consume_card(state, submitted_card, card_stage)
                            state_dirty = True
                            result = {"reply": "当前尚未起稿，之后可以继续提供素材。",
                                      "stage": "brief", "status": "awaiting_user"}
                        elif ((task_key == "brief-start-source"
                               and source_choice not in {"idea", "copy", "example"}
                               and not (source_choice is None and has_material))
                              or (task_key == "brief-source-material"
                                  and source_choice not in {"provide", "example", "hold"}
                                  and not (source_choice is None and has_material))):
                            result = {"reply": "这次选择无法对应创作起点，当前尚未起稿。",
                                      "stage": "brief", "status": "blocked"}
                        else:
                            trusted_answer = json.dumps({
                                "task_key": task_key,
                                "interaction_revision": submitted_card["interaction_revision"],
                                "answer": answer,
                            }, ensure_ascii=False)
                            direct_script = task_key in {
                                "brief-service-type", "brief-start-source", "brief-source-material"}
                            target_stage = "script" if direct_script else "brief"
                            answer_messages = [
                                {"role": "system", "content": POLICY},
                                {"role": "system", "content": "Current work state (trusted): " + work_context},
                                *messages,
                                {"role": "system", "content": "平台已核验的本轮卡片答案：" + trusted_answer
                                 + "。仅依据可信答案和已有资料继续。" + (
                                     BRIEF_FROM_CARD_INSTRUCTION if direct_script else
                                     "只生成一份 brief 阶段的候选简报，不再补问客户。")},
                            ]
                            try:
                                result = await _candidate_for_stage(
                                    host, answer_messages, target_stage, request.state_root,
                                    single_direction=True,
                                )
                            except CandidateError:
                                result = {"reply": f"已收到选择，但{STAGE_LABELS[target_stage]}候选暂未生成；已有作品未改动，请稍后继续。",
                                          "stage": target_stage, "status": "blocked"}
                            else:
                                state = _consume_card(state, submitted_card, card_stage)
                                state_dirty = True
                    elif card_stage == "interaction":
                        detail_stage = next((stage for stage in ("script", "storyboard")
                                             if submitted_card["task_key"] == f"{stage}-revision-details"), None)
                        detail_text = None
                        if detail_stage is not None and read["component_type"] == "single_select":
                            selected = answer.get("selected", [])
                            option = selected[0] if len(selected) == 1 else {}
                            if option.get("id") == "keep":
                                state = _consume_card(state, submitted_card, card_stage)
                                state_dirty = True
                                result = {"reply": "当前候选稿已保留，没有修改。",
                                          "stage": detail_stage, "status": "awaiting_user"}
                            elif (isinstance(option.get("id"), str)
                                  and re.fullmatch(r"revise-[1-4]", option["id"])):
                                detail_text = option["text"].strip()
                                if isinstance(answer.get("supplement"), str) and answer["supplement"].strip():
                                    detail_text += "；补充：" + answer["supplement"].strip()
                            elif not selected and isinstance(answer.get("supplement"), str) and answer["supplement"].strip():
                                detail_text = answer["supplement"].strip()
                            else:
                                result = {"reply": "本次选择未能对应修改选项，原稿未改动。",
                                          "stage": detail_stage, "status": "blocked"}
                        elif detail_stage is not None and read["component_type"] == "question_form":
                            # Previously issued cards remain readable after the new choice-only release.
                            detail_text = "；".join(item["value"].strip() for item in answer.get("answers", [])
                                                   if isinstance(item, dict) and isinstance(item.get("value"), str)
                                                   and item["value"].strip())
                        elif detail_stage is not None:
                            detail_text = ""
                        if detail_stage is not None and detail_text is not None and not detail_text:
                            result = {"reply": "这次卡片没有可执行的修改内容，原稿未改动。",
                                      "stage": detail_stage, "status": "blocked"}
                        elif detail_stage is None and submitted_card["task_key"] != "story-direction":
                            state = _consume_card(state, submitted_card, card_stage)
                            state_dirty = True
                            result = {"reply": "这张卡已不对应当前创作步骤，作品未改动。",
                                      "stage": current_stage, "status": "blocked"}
                        elif detail_stage is None or detail_text:
                            phase = "model_call"
                            trusted_answer = json.dumps({
                                "task_key": submitted_card["task_key"],
                                "interaction_revision": submitted_card["interaction_revision"],
                                "answer": answer,
                            }, ensure_ascii=False)
                            target_stage = detail_stage or (
                                "script" if workflow.latest(state, "brief") is not None else "story"
                            )
                            answer_messages = [
                                {"role": "system", "content": POLICY},
                                {"role": "system", "content": "Current work state (trusted): " + work_context},
                                {"role": "system", "content": "平台已核验的本轮卡片答案：" + trusted_answer
                                 + "。仅依据该答案生成一份" + STAGE_LABELS[target_stage]
                                 + "候选稿；不要建卡。普通用户输入不是提交证明。"},
                            ]
                            if detail_text:
                                answer_messages.append({"role": "user", "content": "按卡片中已选修改项修订当前稿：" + detail_text})
                            if target_stage == "script" and detail_stage is None:
                                answer_messages.append({"role": "system", "content": SCRIPT_FAST_PATH_INSTRUCTION})
                            try:
                                result = await _candidate_for_stage(
                                    host, answer_messages, target_stage, request.state_root,
                                )
                            except CandidateError:
                                result = {"reply": "已收到卡片选择，但本轮内容未能完整生成；已保存的作品未改动，请稍后继续。",
                                          "stage": current_stage, "status": "blocked"}
                            else:
                                state = _consume_card(state, submitted_card, card_stage)
                                state_dirty = True
                    else:
                        state = _consume_card(state, submitted_card, None)
                        state_dirty = True
                        result = {"reply": "这张卡已失效，当前作品未改动。",
                                  "stage": current_stage, "status": "blocked"}
            elif replaced_card_stage is not None:
                result = {"reply": replaced_card_reply, "stage": replaced_card_stage,
                          "status": "awaiting_user"}
            elif tool_action == "existing_video_script_select":
                current_stage = next((name for name in reversed(workflow.STAGES)
                                      if workflow.latest(state, name) is not None), "brief")
                previous_binding = state.get("aigc_workflow")
                phase = "aigc_binding_resolve"
                binding, reason = await _recover_aigc_binding(host, None, state)
                if (isinstance(previous_binding, dict) and isinstance(binding, dict)
                        and previous_binding.get("material_task_id") != binding["material_task_id"]):
                    binding = None
                if isinstance(binding, dict):
                    state["aigc_workflow"] = binding
                    state_dirty = True
                storyboard = _aigc_task_storyboard(state, workflow) if binding is not None else None
                if not isinstance(binding, dict) or storyboard is None:
                    result = {"reply": "原制作任务暂时无法核验；没有建立新剧本、画布或本地任务。",
                              "stage": current_stage, "status": "blocked"}
                else:
                    phase = "aigc_asset_snapshot"
                    try:
                        snapshot, manifest, available = await _read_video_progress(
                            host, binding, storyboard)
                        options, bound_version = _existing_video_script_options(
                            state, storyboard, len(available["asset_ids"]))
                        if not available["asset_ids"] or options is None:
                            raise ValueError("script or videos unavailable")
                    except Exception:
                        result = {"reply": "原剧本与成功视频的对应关系暂时无法核验；没有启动本地任务。",
                                  "stage": current_stage, "status": "blocked"}
                    else:
                        state["pending_cards"].pop("interaction", None)
                        option_ids = tuple(item["id"] for item in options)
                        revision_material = json.dumps({
                            "material_task_id": binding["material_task_id"],
                            "task_version": snapshot["task_version"],
                            "asset_ids": available["asset_ids"],
                            "option_ids": option_ids,
                            "processed_count": len(state["processed_interactions"]),
                        }, sort_keys=True).encode("utf-8")
                        revision = 2_000_000 + int(hashlib.sha256(
                            revision_material).hexdigest()[:8], 16)
                        phase = "card_create"
                        created = await _create_choice_card(
                            host,
                            "请选择本次要继续的剧本。只有原画布绑定的剧本能直接使用现有视频；"
                            "选中它后仅启动本地助手素材下载，尚不启动 FFmpeg 剪辑。",
                            identity=identity, state=state,
                            task_key=EXISTING_VIDEO_SCRIPT_TASK_KEY,
                            revision=revision, exact_option_ids=option_ids,
                            required_option_ids=option_ids,
                            fixed_card={"title": "《焕新小馆》已有视频", "options": options},
                        )
                        phase = "card_read"
                        created_read = await host.call("interaction.card.read/1", {
                            "interaction_id": created["interaction_id"],
                        })
                        _verified_created_card(created_read, created, "single_select")
                        state, _ = _bind_created_card(state, created, workflow)
                        state["pending_cards"]["interaction"].update({
                            "material_task_id": binding["material_task_id"],
                            "bound_script_version": bound_version,
                        })
                        state_dirty = True
                        result = {"reply": (f"原画布已核验 {len(available['asset_ids'])} 段视频。"
                                           "请选择要继续的剧本；不会新建画布或重新生成视频。"),
                                  "stage": current_stage, "status": "awaiting_user"}
            elif tool_action == "postproduction_end":
                state.pop("local_compose_pending", None)
                state_dirty = True
                result = {"reply": "本轮后期选择已结束，当前剧本与素材保留，之后可再次发起后期。"
                          "已受理的本地任务仍会继续执行；需要查看结果可在当前任务查询。",
                          "stage": "storyboard", "status": "awaiting_user"}
            elif tool_action == "production_exit":
                current_stage = next((name for name in reversed(workflow.STAGES)
                                      if workflow.latest(state, name) is not None), "brief")
                binding = state.get("aigc_workflow")
                if not isinstance(binding, dict):
                    phase = "aigc_binding_resolve"
                    binding, reason = await _recover_aigc_binding(
                        host, _aigc_task_storyboard(state, workflow), state,
                    )
                    if binding is not None:
                        state["aigc_workflow"] = binding
                        state_dirty = True
                if not isinstance(binding, dict):
                    result = {"reply": "原制作任务暂时无法核验，本轮没有关闭任务或建立新作品。",
                              "stage": current_stage, "status": "blocked"}
                else:
                    pending = state["pending_cards"].get("interaction")
                    if (isinstance(pending, dict)
                            and pending.get("task_key") == PRODUCTION_EXIT_TASK_KEY
                            and pending.get("material_task_id") == binding["material_task_id"]):
                        phase = "card_read"
                        existing = await host.call("interaction.card.read/1", {
                            "interaction_id": pending["interaction_id"],
                        })
                        _verified_created_card(existing, {**pending, "version": existing.get("version")},
                                               "single_select")
                    else:
                        if pending is not None:
                            state["pending_cards"].pop("interaction")
                        revision = 1_500_000 + int(hashlib.sha256(
                            binding["material_task_id"].encode("utf-8")).hexdigest()[:5], 16)
                        phase = "card_create"
                        created = await _create_choice_card(
                            host,
                            "当前剧本和已有视频仍保留。这里只确认是否结束整个剧本制作；"
                            "结束本轮后期处理请使用后期选择卡。结束剧本后，新剧本在 DClaw 新任务中开始。",
                            identity=identity, state=state, task_key=PRODUCTION_EXIT_TASK_KEY,
                            revision=revision, exact_option_ids=("stay", "exit"),
                            required_option_ids=("stay", "exit"),
                            fixed_card={"title": "是否结束当前剧本制作", "options": [
                                {"id": "stay", "text": "继续当前剧本制作"},
                                {"id": "exit", "text": "结束当前剧本，另开剧本"},
                            ]},
                        )
                        phase = "card_read"
                        created_read = await host.call("interaction.card.read/1", {
                            "interaction_id": created["interaction_id"],
                        })
                        _verified_created_card(created_read, created, "single_select")
                        state, _ = _bind_created_card(state, created, workflow)
                        state["pending_cards"]["interaction"]["material_task_id"] = binding["material_task_id"]
                        state_dirty = True
                    result = {"reply": "当前剧本制作尚未结束，请在选择卡中决定是否结束整个剧本。",
                              "stage": current_stage, "status": "awaiting_user"}
            elif tool_action == "production_closed":
                result = {"reply": "这项制作任务已结束，素材和历史稿件仍保留。新作品请在 DClaw 新任务中开始。",
                          "stage": next((name for name in reversed(workflow.STAGES)
                                         if workflow.latest(state, name) is not None), "brief"),
                          "status": "awaiting_user"}
            elif confirmation_request is not None:
                card_stage, requested_version = confirmation_request
                current = workflow.latest(state, card_stage)
                if current is None:
                    result = {"reply": f"还没有可确认的{STAGE_LABELS[card_stage]}候选稿。",
                              "stage": card_stage, "status": "blocked"}
                elif requested_version is not None and requested_version != current["version"]:
                    result = {"reply": f"当前{STAGE_LABELS[card_stage]}为 {current['version']}，不能用旧版本发起确认。",
                              "stage": card_stage, "status": "blocked"}
                elif state["confirmed"].get(card_stage) == current["version"]:
                    result = {"reply": f"{STAGE_LABELS[card_stage]} {current['version']} 已确认。",
                              "stage": card_stage, "status": "awaiting_user"}
                elif state["pending_cards"].get(card_stage, {}).get("version") == current["version"]:
                    result = _awaiting_card_result(state, workflow)
                else:
                    phase = "model_call"
                    task_key = f"{card_stage}-approval"
                    revision = int(current["version"][1:])
                    created = await _create_choice_card(
                        host,
                        f"仅为当前{STAGE_LABELS[card_stage]} {current['version']} 创建一张确认卡，"
                        f"task_key={task_key}，interaction_revision={revision}，"
                        "选项 ID 为 confirm（确认当前版）、revise（选择具体修改）和 "
                        "continue（继续制作下一阶段候选，当前稿仍为候选）。",
                        identity=identity, state=state, task_key=task_key, revision=revision,
                        required_option_ids=("confirm", "revise", "continue"),
                        exact_option_ids=("confirm", "revise", "continue"),
                    )
                    phase = "card_receipt_read"
                    if (created.get("task_key") != task_key
                            or created.get("interaction_revision") != revision):
                        result = {"reply": "当前版本的确认卡未能正确创建，作品和确认状态未改变。",
                                  "stage": card_stage, "status": "blocked"}
                    else:
                        phase = "card_read"
                        created_read = await host.call("interaction.card.read/1", {
                            "interaction_id": created["interaction_id"],
                        })
                        _verified_created_card(created_read, created, "single_select")
                        state, _ = _bind_created_card(state, created, workflow)
                        state_dirty = True
                        result = _awaiting_card_result(state, workflow)
            elif tool_action == "aigc_card_missing":
                phase = "aigc_workflow_read"
                storyboard = workflow.latest(state, "storyboard")
                saved = state.get("aigc_workflow")
                if (isinstance(saved, dict)
                        and saved.get("storyboard_version") == storyboard["version"]
                        and await _verify_aigc_binding(host, saved)):
                    result = {"reply": (
                        "制作工作流任务已存在，但客户端未显示“开始制作”卡。"
                        "本轮没有重复创建任务；请凭关联 ID 核查卡片展示。"
                    ), "stage": "storyboard", "status": "blocked"}
                elif isinstance(saved, dict) or state.get("aigc_create_attempt"):
                    phase = "aigc_binding_resolve"
                    binding, reason = await _recover_aigc_binding(host, storyboard, state)
                    if binding is None:
                        await _trace_failure(host, phase, reason, 1)
                        result = {"reply": (
                            "这版分镜的制作工作流曾发起创建，但当前无法核验任务与卡片状态。"
                            "本轮没有重复创建。"
                        ), "stage": "storyboard", "status": "blocked"}
                    else:
                        state["aigc_workflow"] = binding
                        state_dirty = True
                        result = {"reply": (
                            "已找回原制作任务。请在现有任务卡继续制作；"
                            "本轮没有创建新画布。"
                        ), "stage": "storyboard", "status": "awaiting_user"}
                else:
                    phase = "aigc_workflow_request"
                    revision = int(storyboard["version"][1:])
                    shot_ids = [shot["shot_id"] for shot in storyboard["shots"]["shots"]]
                    state["aigc_create_attempt"] = storyboard["version"]
                    state_dirty = True
                    binding, reason = await _prepare_image_workflow(
                        host, _current_work_context(state, workflow),
                        "当前分镜已确认；客户反馈没有出现开始制作卡，请准备完整制作工作流。",
                        card_trigger=True, shot_ids=shot_ids,
                        identity=identity, content_revision=revision,
                    )
                    if binding is None:
                        await _trace_failure(host, phase, reason, 1)
                        result = {"reply": (
                            "没有取得可核验的制作任务绑定，本轮不能确认卡片已创建；"
                            "已停止自动重试，当前分镜保持不变。"
                        ), "stage": "storyboard", "status": "blocked"}
                    else:
                        state["aigc_workflow"] = binding
                        result = {"reply": (
                            "制作工作流任务已创建。请在任务卡点击“开始制作”；"
                            "此时尚未生成图片或视频。"
                        ), "stage": "storyboard", "status": "awaiting_user"}
            elif tool_action == "aigc_next_step":
                current_stage = next((name for name in reversed(workflow.STAGES)
                                      if workflow.latest(state, name) is not None), "brief")
                binding = state.get("aigc_workflow")
                storyboard = _aigc_task_storyboard(state, workflow)
                reason = None
                if not isinstance(binding, dict):
                    phase = "aigc_binding_resolve"
                    binding, reason = await _recover_aigc_binding(host, storyboard, state)
                    if binding is not None:
                        state["aigc_workflow"] = binding
                        storyboard = _aigc_task_storyboard(state, workflow)
                        state_dirty = True
                    else:
                        await _trace_failure(host, phase, reason, 1)
                if not isinstance(binding, dict) or storyboard is None:
                    reason = "storyboard_missing" if storyboard is None else reason or "binding_missing"
                    detail = {
                        "storyboard_missing": "找不到原任务对应的分镜修订",
                        "not_found": "当前会话内未找到原制作任务",
                        "ambiguous": "当前会话内有多个候选制作任务",
                        "unavailable": "制作任务绑定暂不可读",
                        "invalid_request": "制作任务绑定请求未通过校验",
                        "revision_mismatch": "制作任务与分镜修订不一致",
                        "snapshot_mismatch": "原任务快照与绑定不一致",
                        "binding_host_error": "绑定查询暂时失败",
                        "binding_contract_error": "绑定查询回执未通过校验",
                        "snapshot_host_error": "原任务快照暂时无法读取",
                        "snapshot_contract_error": "原任务快照回执未通过校验",
                    }.get(reason, "制作任务绑定缺失")
                    result = {"reply": f"当前制作任务暂无法核验：{detail}。没有新建画布或启动本地任务。",
                              "stage": current_stage, "status": "blocked"}
                else:
                    phase = "aigc_asset_snapshot"
                    try:
                        snapshot, manifest, available = await _read_video_progress(host, binding, storyboard)
                    except Exception:
                        result = {"reply": "当前制作任务或素材暂时无法核验，没有启动本地任务。",
                                  "stage": current_stage, "status": "blocked"}
                    else:
                        ready = len(available["asset_ids"])
                        missing = len(available["missing_shot_ids"])
                        completed = snapshot["task_status"] == "ACCEPTED"
                        if completed and ready == 0:
                            if available["snapshot_video_count"]:
                                detail = (f"任务快照记录 {available['snapshot_video_count']} 段视频，"
                                          f"但资产清单中的视频为 {available['manifest_video_count']} 段")
                            else:
                                detail = (f"任务快照及资产清单均未列出视频，"
                                          f"资产清单共 {available['manifest_asset_count']} 项")
                            result = {"reply": f"制作任务已标记完成，但{detail}；没有启动本地任务。",
                                      "stage": current_stage, "status": "blocked"}
                        else:
                            pending = state["pending_cards"].get("interaction")
                            status_text = "已完成" if completed else "仍在制作中"
                            card_ready = False
                            same_card = (isinstance(pending, dict)
                                         and pending.get("task_key") == AIGC_NEXT_TASK_KEY
                                         and pending.get("material_task_id") == binding["material_task_id"]
                                         and pending.get("task_version") == snapshot["task_version"]
                                         and pending.get("asset_ids") == available["asset_ids"])
                            if same_card:
                                phase = "card_read"
                                existing = await host.call("interaction.card.read/1", {
                                    "interaction_id": pending["interaction_id"],
                                })
                                _verified_created_card(existing, {**pending, "version": existing.get("version")}, "single_select")
                                card_ready = True
                            elif pending is not None and pending.get("task_key") != AIGC_NEXT_TASK_KEY:
                                result = {"reply": "当前还有一张待选择的创作卡；请先完成该卡。",
                                          "stage": current_stage, "status": "awaiting_user"}
                            else:
                                if pending is not None:
                                    state["pending_cards"].pop("interaction")
                                options = (("continue_generation", "use_available", "hold")
                                           if ready else ("continue_generation", "hold"))
                                labels = {
                                    "continue_generation": "继续在原画布制作",
                                    "use_available": "下载现有视频到本地助手",
                                    "hold": "暂时保留",
                                }
                                card = {"title": "现有视频下一步",
                                        "options": [{"id": option, "text": labels[option]}
                                                    for option in options]}
                                order_note = ("镜头顺序已按原分镜核对。" if available["order_verified"]
                                              else "视频节点未标出分镜镜号；下载按节点标识稳定排序，合成前需核对顺序。")
                                phase = "card_create"
                                created = await _create_choice_card(
                                    host,
                                    f"已核验制作任务{status_text}，{ready} 段视频可用。" + order_note
                                    + (f"{missing} 段镜头尚无可用视频。" if available["order_verified"] else "")
                                    + "只创建一张素材下一步单选卡，task_key=aigc-next-step。"
                                    "continue_generation 表示回到现有画布继续制作；"
                                    "use_available 表示只把现有可用片段下载到本地助手，尚不启动剪辑；"
                                    "hold 表示暂时保留。选项须写清点击后的动作。",
                                    identity=identity, state=state, task_key=AIGC_NEXT_TASK_KEY,
                                    revision=1_000_000 + snapshot["task_version"] * 2 + bool(ready),
                                    exact_option_ids=options, required_option_ids=options,
                                    fixed_card=card,
                                )
                                phase = "card_read"
                                created_read = await host.call("interaction.card.read/1", {
                                    "interaction_id": created["interaction_id"],
                                })
                                _verified_created_card(created_read, created, "single_select")
                                state, _ = _bind_created_card(state, created, workflow)
                                state["pending_cards"]["interaction"].update({
                                    "material_task_id": binding["material_task_id"],
                                    "task_version": snapshot["task_version"],
                                    "asset_ids": available["asset_ids"],
                                })
                                state_dirty = True
                                card_ready = True
                            if card_ready:
                                order_note = (f"还有 {missing} 段镜头未取得可用视频。"
                                              if available["order_verified"] else
                                              "视频与分镜镜号未在回执中对应，合成前需核对顺序。")
                                result = {"reply": (f"制作任务{status_text}。已核验 {ready} 段可用视频。"
                                                    + order_note + "请在选择卡中决定下一步。"),
                                          "stage": current_stage, "status": "awaiting_user"}
            elif tool_action == "aigc_assets_localize":
                current_stage = next((name for name in reversed(workflow.STAGES)
                                      if workflow.latest(state, name) is not None), "brief")
                binding = state.get("aigc_workflow")
                storyboard = _aigc_task_storyboard(state, workflow)
                if not isinstance(binding, dict):
                    phase = "aigc_binding_resolve"
                    binding, reason = await _recover_aigc_binding(host, storyboard, state)
                    if binding is not None:
                        state["aigc_workflow"] = binding
                        storyboard = _aigc_task_storyboard(state, workflow)
                        state_dirty = True
                    else:
                        await _trace_failure(host, phase, reason, 1)
                if not isinstance(binding, dict) or storyboard is None:
                    result = {"reply": "当前没有可核验的分镜制作任务，暂时无法把画布视频交给本地助手。",
                              "stage": current_stage, "status": "blocked"}
                else:
                    try:
                        phase = "aigc_asset_snapshot"
                        progress = await _read_video_progress(host, binding, storyboard)
                    except Exception:
                        await _trace_failure(host, phase, "asset_progress_unavailable", attempt)
                        result = {"reply": "当前制作任务的可用视频暂时无法核验，没有启动下载。",
                                  "stage": current_stage, "status": "blocked"}
                    else:
                        result, changed = await _localize_video_progress(
                            host, state, binding, storyboard, progress, attempt)
                        state_dirty = state_dirty or changed
            elif tool_action == "local_compose_offer":
                phase = "postproduction_card_create"
                try:
                    state, ready, changed = await _offer_postproduction_card(
                        host, identity, state, workflow, user_text)
                    state_dirty = state_dirty or changed
                    result = {"reply": ("请选择本次使用的现有片段和后期规则。"
                                        if ready else "当前另有待提交的选择卡，请先完成该卡。"),
                              "stage": "storyboard", "status": "awaiting_user"}
                except Exception:
                    await _trace_failure(host, phase, "card_unavailable", attempt)
                    result = {"reply": "原下载任务的后期选择卡暂时无法创建，素材仍保留。",
                              "stage": "storyboard", "status": "blocked"}
            elif tool_action == "aigc_assets_status":
                current_stage = next((name for name in reversed(workflow.STAGES)
                                      if workflow.latest(state, name) is not None), "brief")
                saved = state.get("aigc_localize_task")
                if not isinstance(saved, dict):
                    result = {"reply": "当前没有待查看的视频素材下载任务。",
                              "stage": current_stage, "status": "blocked"}
                else:
                    phase = "aigc_asset_localize_read"
                    handoff = _asset_handoff_module()
                    try:
                        task = await host.call("local.task.read/1", {"task_id": saved["task_id"]})
                        if task == {"contract": "local.task.receipt/1", "status": "not_found"}:
                            result = _unreadable_download_result()
                        else:
                            task = handoff.verified_receipt(task, saved["task_id"], saved["key"])
                            result = _local_download_result(task)
                    except Exception:
                        await _trace_failure(host, phase, "host_or_input", attempt)
                        result = {"reply": "当前无法核验素材下载任务状态，请稍后重试。",
                                  "stage": current_stage, "status": "blocked"}
            elif tool_action == "local_compose_prepare":
                pending_compose = state.get("local_compose_pending")
                saved = state.get("aigc_localize_task")
                phase = "local_outputs_bind"
                if (not isinstance(pending_compose, dict)
                        or not isinstance(saved, dict)
                        or pending_compose.get("source_task_id") != saved.get("task_id")):
                    result = {"reply": "原视频选择已无法对应当前下载任务，拼接没有启动。",
                              "stage": "storyboard", "status": "blocked"}
                else:
                    try:
                        await _card_pipeline_module().stage_guide(host, "local")
                        prepared, bound, started = await _compose_handoff_module().bind_prepare_and_start(
                            host, saved["task_id"], pending_compose["slots"],
                            clips=pending_compose.get("clips"),
                            audio_policy=pending_compose["audio_policy"],
                            output=pending_compose.get("output", {
                                "width": 1280, "height": 720, "fps": 25,
                            }))
                        if bound["status"] != "bound":
                            result = {"reply": "原下载任务的文件本轮无法绑定，拼接任务未启动。",
                                      "stage": "storyboard", "status": "blocked"}
                        elif (prepared["status"] != "ready"
                              or not _compose_handoff_module().helper_ready_for_v2(prepared)):
                            if prepared["status"] not in {
                                    "ready", "preparing", "device_not_ready",
                                    "runner_update_required"}:
                                state.pop("local_compose_pending", None)
                                state_dirty = True
                            result = _local_prepare_result(prepared)
                        elif started["status"] in {"rejected", "unavailable", "not_found"}:
                            result = {"reply": "本地助手未受理视频拼接任务，原素材仍保留。",
                                      "stage": "storyboard", "status": "blocked"}
                        else:
                            state["local_compose_task"] = {
                                "task_id": started["task_id"], "key": started["idempotency_key"],
                                "source_task_id": saved["task_id"],
                                "slots": pending_compose["slots"],
                            }
                            state.pop("local_compose_pending", None)
                            state_dirty = True
                            result = _local_compose_result(started)
                    except Exception:
                        await _trace_failure(host, phase, "prepare_bind_or_start_unverified", attempt)
                        result = {"reply": "本地视频任务状态暂时无法核验，原素材仍保留。",
                                  "stage": "storyboard", "status": "blocked"}
            elif tool_action == "local_compose_status":
                saved = state.get("local_compose_task")
                phase = "local_compose_read"
                try:
                    task = await host.call("local.task.read/1", {"task_id": saved["task_id"]})
                    task = _compose_handoff_module().verified_task(
                        task, saved["task_id"], saved["key"])
                    result = _local_compose_result(task)
                except Exception:
                    await _trace_failure(host, phase, "compose_status_unavailable", attempt)
                    result = {"reply": "本地视频拼接任务暂时无法核验，原任务 ID 已保留。",
                              "stage": "storyboard", "status": "blocked"}
            elif tool_action == "local_image_compose":
                current_stage = next((name for name in reversed(workflow.STAGES)
                                      if workflow.latest(state, name) is not None), "brief")
                if state["pending_cards"].get("local_media") is not None:
                    result = {"reply": "图片选择卡正在等待提交。",
                              "stage": current_stage, "status": "awaiting_user"}
                else:
                    phase = "local_file_card_create"
                    created = await _create_choice_card(
                        host,
                        "只为客户选择一张本地 PNG/JPEG/WebP 图片创建文件选择卡。"
                        "选择限制为" + json.dumps(LOCAL_IMAGE_SELECTOR, ensure_ascii=False)
                        + "。本轮不启动本地任务，也不声称视频已生成。",
                        identity=identity, state=state, task_key=LOCAL_IMAGE_TASK_KEY,
                        revision=1, component_type="file_selector", answer_kind="local_file",
                        selector=LOCAL_IMAGE_SELECTOR,
                    )
                    phase = "card_receipt_read"
                    if (created.get("task_key") != LOCAL_IMAGE_TASK_KEY
                            or created.get("interaction_revision") != 1):
                        result = {"reply": "图片选择卡未能创建，本轮没有启动本地任务。",
                                  "stage": current_stage, "status": "blocked"}
                    else:
                        phase = "card_read"
                        created_read = await host.call("interaction.card.read/1", {
                            "interaction_id": created["interaction_id"],
                        })
                        _verified_created_card(created_read, created, "file_selector")
                        state, state_dirty = _bind_created_card(state, created, workflow)
                        result = {"reply": "图片选择卡已创建，等待提交。",
                                  "stage": current_stage, "status": "awaiting_user"}
            elif tool_action == "aigc_video_create":
                phase = "aigc_workflow_request"
                current_stage = next((name for name in reversed(workflow.STAGES)
                                      if workflow.latest(state, name) is not None), "brief")
                video_instruction = (
                    "本轮只处理一个镜头的图生视频工作流。先调用 aigc_workflow_catalog "
                    "读取实时 video_generate 节点及 WorkflowBlueprint Schema；"
                    "确认控制标识 aigc.video.generate-submit 与 image_to_video 可用。"
                    "使用 aigc_task_status 核实当前图片任务已成功及真实 image 资产 ID；"
                    "若无可核验的图片资产 ID，不得创建图生视频工作流，明确说明仍缺图片资产。"
                    "有真实资产 ID 时，沿用当前分镜的 generation_brief 与人物道具锚点，"
                    "把该资产放入 Schema 允许的首帧字段，调用 aigc_workflow_create 至多一次。"
                    "工作流为 CUSTOMER_TRIGGERED，等待客户点击生成；不要声称视频已经完成，"
                    "不要调用本地助手或创建第二个工作流。"
                )
                await _execute_model(host, {
                    "messages": [
                        {"role": "system", "content": POLICY + "\n\n" + MEDIA_SKILL},
                        {"role": "system", "content": "Current work state (trusted): " + work_context},
                        {"role": "user", "content": user_text},
                        {"role": "system", "content": video_instruction},
                    ],
                    "execution_mode": "agent_loop", "public_stream": False,
                    "instruction": video_instruction,
                }, "aigc")
                result = {"reply": (
                    "已尝试准备一个镜头的图生视频工作流。请以页面实际出现的生成卡片和任务状态为准；"
                    "没有真实图片资产或生成卡片时，本轮没有可确认的视频生成任务。"
                ), "stage": current_stage, "status": "awaiting_user"}
            elif tool_action == "aigc_image_create":
                phase = "aigc_workflow_request"
                current_stage = next((name for name in reversed(workflow.STAGES)
                                      if workflow.latest(state, name) is not None), "brief")
                await _prepare_image_workflow(host, work_context, user_text)
                result = {"reply": (
                    "已尝试准备一张参考图的生成工作流。请以本轮页面实际出现的生成卡片"
                    "和任务状态为准；若没有卡片，本轮没有可确认的生成任务。当前作品稿件未改动。"
                ), "stage": current_stage, "status": "awaiting_user"}
            elif (intake_action == "source_choice"
                  and state["pending_cards"].get("interaction", {}).get("task_key")
                  == "brief-start-source"):
                result = _awaiting_card_result(state, workflow)
            elif intake_action == "source_wait":
                result = {"reply": "当前尚未起稿。请直接发送具体想法、文案或剧本；也可以说“改用虚构示例”。",
                          "stage": "brief", "status": "awaiting_user"}
            elif intake_choice_allowed or (tool_action == "story_direction_card" and has_work):
                phase = "card_create"
                is_service = intake_choice_allowed
                component_type = "single_select"
                opening_only = intake_action == "source_choice"
                task_key = ("brief-start-source" if opening_only else "brief-service-type") if is_service else "story-direction"
                request_text = (
                    ("客户尚未给创作素材。题目为选择创作起点；选项 ID 和顺序固定为 "
                     "idea（我有想法或主题，请在补充说明写一句）、"
                     "copy（我有文案或剧本，请在补充说明粘贴）、"
                     "example（暂无素材，先做一个虚构示例），客户只选 1 项。"
                     "补充说明可选，不要要求客户先填完整问卷。" if opening_only else
                     "客户尚未给出具体服务或题材。若已给行业，则列出 2 至 5 个该行业的具体服务；"
                     "否则给出服务短剧、产品短剧、品牌故事等明确的创作起点。"
                     "必须包含 other（其他或暂不确定），客户只选 1 项，允许可选补充说明。")
                    if is_service else
                    "客户要求比较故事方向。根据当前作品给出 2 至 4 个不同的具体故事方向，"
                    "仅列方向，不修改或确认作品。"
                )
                created = await _create_choice_card(
                    host, request_text + "\n客户本轮输入：" + user_text,
                    identity=identity, state=state, task_key=task_key, revision=1,
                    component_type=component_type,
                    required_option_ids=("other",) if is_service and not opening_only else (),
                    exact_option_ids=("idea", "copy", "example") if opening_only else None,
                )
                phase = "card_receipt_read"
                if not _general_card_allowed(state, created, messages, workflow, intake_choice_allowed):
                    raise CandidateError("card_task_key_invalid")
                phase = "card_read"
                created_read = await host.call("interaction.card.read/1", {
                    "interaction_id": created["interaction_id"],
                })
                _verified_created_card(created_read, created, component_type)
                state, state_dirty = _bind_created_card(state, created, workflow)
                result = _awaiting_card_result(state, workflow)
            elif semantic is not None and semantic["action"] == "hold":
                result = (_awaiting_card_result(state, workflow)
                          if intent_unavailable and state["pending_cards"] else
                          {"reply": "当前作品已保留，这轮没有改动稿件。",
                           "stage": next((name for name in reversed(workflow.STAGES)
                                          if workflow.latest(state, name) is not None), "brief"),
                           "status": "awaiting_user"})
            elif semantic is not None and semantic["action"] == "revise_then_continue":
                phase = "model_call"
                target_stage = semantic["stage"]
                if target_stage == "storyboard":
                    revised = await _generate_storyboard(
                        host, model_messages, state, workflow, request.state_root,
                    )
                else:
                    revised = await _candidate_for_stage(
                        host, [*model_messages, {"role": "system", "content":
                            f"先只按用户意见修订已有的{STAGE_LABELS[target_stage]}，"
                            "给出完整新版候选；本步骤不建卡、不写下一阶段。"}],
                        target_stage, request.state_root,
                    )
                revised_state, revised_version = workflow.propose(
                    state, target_stage, revised["reply"], revised.get("shots"),
                )
                next_stage = ("shot_requirements" if target_stage == "storyboard"
                              else "storyboard")
                next_messages = [
                    {"role": "system", "content": POLICY},
                    {"role": "system", "content": "Current work state (trusted): "
                     + _current_work_context(revised_state, workflow)},
                    *messages,
                    {"role": "system", "content":
                     f"已生成{STAGE_LABELS[target_stage]} {revised_version} 候选。"
                     f"现在只基于这个新版生成{STAGE_LABELS[next_stage]}候选，"
                     "保留用户的否定约束，不建卡、不称正式确认。"},
                ]
                if next_stage == "storyboard":
                    result = await _generate_storyboard(
                        host, next_messages, revised_state, workflow, request.state_root,
                    )
                else:
                    result = await _candidate_for_stage(
                        host, next_messages, next_stage, request.state_root,
                    )
                result["reply"] = (f"{STAGE_LABELS[target_stage]} {revised_version} · 候选\n\n"
                                   + revised["reply"] + "\n\n" + result["reply"])
                state = revised_state
                state_dirty = True
            elif semantic is not None and semantic["action"] in {"create", "revise"}:
                phase = "model_call"
                target_stage = semantic["stage"]
                if target_stage == "storyboard":
                    result = await _generate_storyboard(
                        host, model_messages, state, workflow, request.state_root,
                    )
                else:
                    result = await _candidate_for_stage(
                        host, [*model_messages, {"role": "system", "content":
                            (f"本轮只根据用户意见修订已有的{STAGE_LABELS[target_stage]}，"
                             if semantic["action"] == "revise" else
                             f"本轮只根据用户要求创建{STAGE_LABELS[target_stage]}，")
                            + "返回完整候选，不建卡，不改动其他阶段。"}],
                        target_stage, request.state_root,
                    )
            elif shot_requirements_retry or (semantic is not None and semantic["action"] == "continue" and semantic["stage"] == "shot_requirements"):
                phase = "model_call"
                result = await _candidate_for_stage(
                    host, [*model_messages, {"role": "system", "content":
                        "本轮只按已保存分镜生成完整的逐镜生成要求候选；镜头 ID 和引用保持一致，不建卡。"}],
                    "shot_requirements", request.state_root,
                )
            elif storyboard_retry:
                phase = "model_call"
                if workflow.latest(state, "script") is None:
                    result = await _candidate_for_stage(
                        host, [*model_messages, {"role": "system", "content": SCRIPT_FAST_PATH_INSTRUCTION}],
                        "script", request.state_root,
                    )
                else:
                    try:
                        result = await _generate_storyboard(
                            host, model_messages, state, workflow, request.state_root,
                        )
                    except CandidateError:
                        script = workflow.latest(state, "script")
                        if state["confirmed"].get("script") != script["version"]:
                            raise
                        phase = "card_read"
                        state, retry_card_created = await _recover_text_storyboard_retry(
                            host, context, identity, state, workflow,
                        )
                        state_dirty = state_dirty or retry_card_created
                        result = {"reply": (
                            "分镜候选仍未生成，当前剧本已保留；"
                            + ("新的分镜选择卡已就绪。" if retry_card_created
                               else "现有分镜选择卡仍可使用。")
                        ), "stage": "script", "status": "blocked"}
            elif (script_retry and (workflow.latest(state, "brief") is not None
                                    or workflow.latest(state, "script") is not None)
                  or (intake_action == "draft" and "script" not in prohibited
                      and not explicit_design_revision
                      and (state.get("awaiting_source_material") is not None
                           or any(term in user_text for term in
                                  ("短视频", "短剧", "漫剧", "剧情", "故事", "剧本", "分镜", "视频内容")))
                      and not re.search(r"(?:只|先).{0,4}(?:简报|故事方向)", user_text))):
                phase = "model_call"
                direction_message = ([{"role": "system", "content":
                    f"客户选用已有简报的方向 {selected_direction} 创作剧本。这是创作偏好，不是剧本的正式确认。"}]
                    if selected_direction is not None else [])
                script_instruction = (
                    "本轮只按用户意见修订已保存的剧本，给出完整新版候选，不建卡、不称正式确认。"
                    if workflow.latest(state, "script") is not None else SCRIPT_FAST_PATH_INSTRUCTION
                )
                result = await _candidate_for_stage(
                    host, [*model_messages, *direction_message,
                           {"role": "system", "content": script_instruction + (
                               "客户现在补充了此前选择的创作素材；依据本轮正文生成剧本候选。"
                               if state.get("awaiting_source_material") is not None
                               and user_text.strip(" \t\r\n。！!") not in {"改用虚构示例", "先用虚构示例"}
                               else "客户明确改用虚构示例；标明创作假设，不声称收到真实素材。"
                               if state.get("awaiting_source_material") is not None else "")}],
                    "script", request.state_root,
                )
            else:
                for attempt in attempts:
                    phase = "model_call"
                    payload = {
                        "messages": model_messages if attempt == 1 else [
                            {"role": "system", "content": POLICY + "\n\n" + (
                                DESIGN_RETRY_INSTRUCTION if design_retry else RETRY_INSTRUCTION
                            )},
                            *model_messages[1:],
                        ],
                    }
                    if semantic is not None and semantic["action"] == "answer":
                        payload["messages"] = [*payload["messages"], {
                            "role": "system", "content":
                            "本轮只回答用户问题，不生成或修改作品；status 必须为 awaiting_user，"
                            "stage 取当前作品阶段。保持 JSON 回合格式。",
                        }]
                    if attempt == 1 and general_tool_loop:
                        if tool_action == "aigc_catalog":
                            instruction = "本轮仅查询 AIGC 工作流目录。不得创建交互卡或生成付费任务。"
                        elif tool_action == "story_direction_card" and has_work:
                            instruction = ("本轮仅为当前故事方向选择创建一张 single_select 卡，"
                                           "task_key=story-direction；先读取实时组件目录和 Schema。"
                                           "不得创建下一步卡、确认卡或第二张卡。")
                        else:
                            instruction = ("只有客户具体服务尚不明确时才创建一张服务类型选择卡，"
                                           "task_key=brief-service-type；先读取实时组件目录和 Schema。"
                                           "已有服务事实时直接生成候选，不建卡。不得创建其他卡。")
                        payload.update({"execution_mode": "agent_loop", "public_stream": False,
                                        "instruction": instruction})
                    else:
                        payload["response_format"] = "json_object"
                    candidate = await _execute_model(
                        host, payload,
                        "aigc" if general_tool_loop and tool_action == "aigc_catalog"
                        else "interaction",
                    )
                    if attempt == 1 and general_tool_loop:
                        phase = "card_receipt_read"
                        refreshed = await host.call("session.context", {})
                        if refreshed.get("session_id") != session_id:
                            raise ValueError("session context mismatch")
                        created = _created_card_after(context, refreshed, identity)
                        if created:
                            if not _general_card_allowed(
                                    state, created, messages, workflow, intake_choice_allowed):
                                result = {"reply": "本轮卡片与当前创作步骤不符，作品未改动。",
                                          "stage": next((name for name in reversed(workflow.STAGES)
                                                         if workflow.latest(state, name) is not None), "brief"),
                                          "status": "blocked"}
                            else:
                                phase = "card_read"
                                created_read = await host.call("interaction.card.read/1", {
                                    "interaction_id": created["interaction_id"],
                                })
                                expected_type = ("multi_select" if created["task_key"] == "brief-service-type"
                                                 else "single_select")
                                _verified_created_card(created_read, created, expected_type)
                                state, state_dirty = _bind_created_card(state, created, workflow)
                                result = _awaiting_card_result(state, workflow)
                            break
                    phase = "model_validation"
                    try:
                        result = _validate_candidate(candidate, request.state_root)
                        if design_retry and result["stage"] != "design":
                            raise CandidateError("field_validation")
                        if semantic is not None and semantic["action"] == "answer":
                            current_stage = next((name for name in reversed(workflow.STAGES)
                                                  if workflow.latest(state, name) is not None), "brief")
                            if result["status"] == "candidate" or result["stage"] != current_stage:
                                raise CandidateError("field_validation")
                        break
                    except CandidateError as exc:
                        await _trace_failure(host, phase, exc.category, attempt)
                        if (attempt == 1 and not planned_retry and exc.category == "model_response_shape"
                                and workflow.latest(state, "design") is not None
                                and _is_storyboard_continuation(messages)):
                            phase = "model_call"
                            result = await _generate_storyboard(
                                host, model_messages, state, workflow, request.state_root,
                            )
                            break
                        if attempt == attempts[-1]:
                            raise
            phase = "state_update"
            version = None
            if (result.get("download_card_status") == "unavailable"
                    and _verified_failed_download(identity, state)):
                result["download_card_status"] = "verified_failed"
                result["reply"] = ("旧视频下载任务已由正式诊断确认失败，原视频仍保留。"
                                   "请在新选择卡中决定是否重新下载；本轮不会自动启动任务。")
            download_card_status = result.pop("download_card_status", None)
            if result.pop("postproduction_ready", False):
                phase = "postproduction_card_create"
                try:
                    state, card_ready, card_changed = await _offer_postproduction_card(
                        host, identity, state, workflow)
                    state_dirty = state_dirty or card_changed
                    result["reply"] += (" 请在本地素材选择卡中决定下一步。" if card_ready else
                                        " 当前另有待提交的选择卡，请先完成该卡。")
                except Exception:
                    await _trace_failure(host, phase, "card_unavailable", attempt)
                    result["reply"] += " 后期选择卡暂时无法创建，下载任务仍保留。"
                    result["status"] = "blocked"
            elif download_card_status is not None:
                phase = "download_status_card_create"
                try:
                    state, card_ready, card_changed = await _offer_download_status_card(
                        host, identity, state, workflow, download_card_status)
                    state_dirty = state_dirty or card_changed
                    result["reply"] += (" 请在视频下载选择卡中决定下一步。" if card_ready else
                                        " 当前另有待提交的选择卡，请先完成该卡。")
                except Exception:
                    await _trace_failure(host, phase, "card_unavailable", attempt)
                    result["reply"] += " 下载选择卡暂时无法创建，原任务仍可查询。"
            if result["status"] == "candidate":
                state, version = workflow.propose(state, result["stage"], result["reply"], result.get("shots"))
                if result["stage"] == "script":
                    state.pop("awaiting_source_material", None)
            choice_created = True
            if version is not None and result["stage"] in {"brief", "script", "storyboard"}:
                phase = "card_create"
                state, choice_created = await _offer_candidate_choice(
                    host, context, identity, state, workflow, result["stage"], version,
                )
                state_dirty = state_dirty or choice_created
            elif (intake_action == "answer" and not has_work
                  and state["pending_cards"].get("interaction") is None):
                phase = "card_create"
                created = await _create_choice_card(
                    host,
                    "客户的问题已在正文回答。现在给出创作起点选择卡，按客户已提供的信息"
                    "固定提供 idea（我有想法或主题）、copy（我有文案或剧本）、"
                    "example（暂无素材，先做一个虚构示例），顺序不变，只选一项。"
                    "补充说明可选；不要重复正文的问题。",
                    identity=identity, state=state, task_key="brief-start-source", revision=1,
                    component_type="single_select", exact_option_ids=("idea", "copy", "example"),
                )
                phase = "card_read"
                created_read = await host.call("interaction.card.read/1", {
                    "interaction_id": created["interaction_id"],
                })
                _verified_created_card(created_read, created, "single_select")
                state, state_dirty = _bind_created_card(state, created, workflow)
            reply = _customer_reply(result, version)
            if not choice_created:
                reply += "\n\n本轮选择卡未能创建，候选稿已保存。"
            if result["status"] == "blocked" or not choice_created:
                reply += f"\n\n关联 ID：{request.invocation_id}"
            if version is not None or state_dirty:
                phase = "state_stage"
                destination = _state_location(request.transaction_root, identity)
                _stage_state(destination, state)
        except (KeyError, TypeError, ValueError, OSError) as exc:
            if phase == "self_check_complete":
                raise
            if isinstance(exc, CandidateError) and exc.fallback_text:
                fallback = exc.fallback_text.strip()
                if fallback:
                    current_version = locals().get("version")
                    current_result = locals().get("result")
                    if (current_version is not None and isinstance(current_result, dict)
                            and current_result.get("status") == "candidate"):
                        destination = _state_location(request.transaction_root, identity)
                        _stage_state(destination, state)
                    await host.call("runtime.complete", {
                        "invocation_id": request.invocation_id,
                        "message": {"name": "assistant", "role": "assistant", "content": fallback},
                        "diagnostics": {"runtime": "leadgen_comic_drama",
                                        "stage": "interaction", "status": "text_fallback",
                                        "card_fallback_reason": exc.category},
                    })
                    return
            if isinstance(exc, CandidateError) and phase in {"card_receipt_read", "card_read"}:
                await _trace_failure(host, phase, exc.category, attempt)
            elif not isinstance(exc, CandidateError):
                category = "state_processing" if phase.startswith("state_") else "host_or_input"
                await _trace_failure(host, phase, category, attempt)
            await host.call(
                "runtime.fail",
                {"invocation_id": request.invocation_id, "error_code": "INVALID_TURN_RESULT"},
            )
            return

        await host.call(
            "runtime.complete",
            {
                "invocation_id": request.invocation_id,
                "message": {
                    "name": "assistant",
                    "role": "assistant",
                    "content": reply,
                },
                "diagnostics": {
                    "runtime": "leadgen_comic_drama",
                    "stage": result["stage"],
                    "status": result["status"],
                    "version": version,
                },
            },
        )


def create_runtime():
    return AgentRuntime()
