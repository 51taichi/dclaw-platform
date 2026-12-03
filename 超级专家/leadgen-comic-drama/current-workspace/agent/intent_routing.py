"""Interpret user requests without giving model output authority over work state."""

import re


STAGE_TERMS = {
    "script": r"(?:剧本|script)",
    "design": r"(?:人物设定|场景设定|画风设定|设定|design|w05)",
    "storyboard": r"(?:分镜|storyboard|w06)",
}
NEGATION = r"(?:不要|别|先别|先不|暂不|暂时不|无需|不用|不必|不)"
ACTION = r"(?:做|出|写|生成|制作|进入|继续做|继续写|改|修改|修订)?"
ACTIONS = frozenset({"create", "continue", "revise", "revise_then_continue", "confirm", "answer", "hold"})


def requires_plan(text):
    """Keep edits with a second action out of the single-step shortcuts."""
    return bool(re.search(
        r"(?:删|删除|改|修改|修订|调整|重写|去掉).{0,80}"
        r"(?:之后|然后|接着|同时|并且|后|再)",
        text.lower(),
    ))


def latest_user_text(messages):
    for message in reversed(messages):
        if isinstance(message, dict) and message.get("role") == "user":
            content = message.get("content")
            if isinstance(content, str):
                return content.strip()
            if isinstance(content, list):
                return "\n".join(
                    block["text"] for block in content
                    if isinstance(block, dict) and block.get("type") in {"text", "input_text"}
                    and isinstance(block.get("text"), str)
                ).strip()
            return ""
    return ""


def prohibited_stages(text):
    text = text.lower()
    blocked = set()
    for stage, term in STAGE_TERMS.items():
        for match in re.finditer(NEGATION + r"\s*" + ACTION + r"\s*" + term, text):
            blocked.add(stage)
            tail = text[match.end():]
            while True:
                connector = re.match(r"\s*(?:或|和|与|、|/)\s*", tail)
                if connector is None:
                    break
                tail = tail[connector.end():]
                following = next(((name, re.match(pattern, tail))
                                  for name, pattern in STAGE_TERMS.items()
                                  if re.match(pattern, tail)), None)
                if following is None:
                    break
                blocked.add(following[0])
                tail = tail[following[1].end():]
    return frozenset(blocked)


def sole_prohibition(text):
    text = text.lower().strip(" 。！!？?")
    return any(re.fullmatch(NEGATION + r"\s*" + ACTION + r"\s*" + term, text)
               for term in STAGE_TERMS.values())


def validate_decision(value, latest, prohibited):
    if not isinstance(value, dict) or set(value) != {"action", "stage"}:
        raise ValueError("invalid intent shape")
    action, stage = value["action"], value["stage"]
    if action not in ACTIONS or stage is not None and stage not in latest:
        raise ValueError("unknown intent")
    if action in {"answer", "hold"}:
        if stage is not None:
            raise ValueError("invalid non-work intent")
    if stage in prohibited and action in {"create", "continue", "revise", "revise_then_continue", "confirm"}:
        raise ValueError("prohibited stage")
    if action == "revise_then_continue":
        next_stage = {"script": "storyboard", "design": "storyboard",
                      "storyboard": "shot_requirements"}.get(stage)
        if next_stage is None or latest[stage] is None or next_stage in prohibited:
            raise ValueError("invalid chained revision")
    if action == "create":
        prerequisite = {
            "story": "brief", "script": "brief", "design": "script",
            "storyboard": "script", "shot_requirements": "storyboard",
        }
        if stage not in prerequisite or latest[stage] is not None or latest[prerequisite[stage]] is None:
            raise ValueError("cannot create stage")
    elif action == "continue":
        expected = ("script" if latest["brief"] and not latest["script"] else
                    "storyboard" if latest["script"] and not latest["storyboard"] else
                    "shot_requirements" if latest["storyboard"] and not latest["shot_requirements"] else None)
        if stage != expected:
            raise ValueError("invalid next stage")
    elif action == "revise" and (stage is None or latest[stage] is None):
        raise ValueError("cannot revise missing stage")
    elif action == "confirm" and (stage not in {"script", "storyboard"} or latest[stage] is None):
        raise ValueError("cannot confirm missing stage")
    return value
