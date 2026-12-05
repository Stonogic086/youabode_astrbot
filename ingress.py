import uuid
from copy import deepcopy
from typing import Any

MOVE_TOOL_NAME = "position_move"


def _component_kind(component) -> str:
    kind = getattr(component, "type", None)
    name = str(getattr(kind, "value", kind)).lower()
    if name in ("plain", "at", "atall", "image", "reply", "file", "record", "video"):
        return name
    return type(component).__name__.lower()


def classify_message(
    components, *, platform_name: str, is_private: bool, self_id: str, is_at_or_wake: bool,
) -> tuple[str, bool, str]:
    plain_parts = []
    mentions = []
    for component in components:
        kind = _component_kind(component)
        if kind == "plain":
            plain_parts.append(component)
        elif kind == "at":
            target = str(getattr(component, "qq", ""))
            if platform_name == "qq_official" and is_private and target == "qq_official":
                continue
            mentions.append(target)
        else:
            return "other", False, ""

    text = "".join(str(getattr(part, "text", "")) for part in plain_parts).strip()
    if mentions:
        if self_id and all(target == str(self_id) for target in mentions):
            return "addressedPlain", True, text
        return "other", False, ""
    if plain_parts:
        return "plain", bool(is_private or is_at_or_wake), text
    return "other", False, ""


def has_single_mention(components) -> bool:
    return sum(_component_kind(component) == "at" for component in components) == 1


def literal_command(components, *, is_private: bool) -> str:
    parts = []
    for component in components:
        kind = _component_kind(component)
        if kind == "plain":
            parts.append(str(getattr(component, "text", "")))
        elif kind == "at" and (not is_private or getattr(component, "qq", None) == "qq_official"):
            parts.append(" ")
        else:
            return ""
    return "".join(parts).strip()


def matches_model_wake_prefix(config, platform_name: str, message_str: str) -> bool:
    prefix = config.get("provider_settings", {}).get("wake_prefix", "")
    for bot_prefix in config.get("wake_prefix", ()):
        if prefix.startswith(bot_prefix):
            prefix = prefix[len(bot_prefix):]
    if platform_name == "lark":
        message_str = message_str.lstrip()
    return platform_name == "webchat" or not prefix or message_str.startswith(prefix)


def mailbox_text(components) -> str:
    placeholders = {
        "reply": "引用", "image": "图片", "file": "文件", "record": "语音", "video": "视频",
    }
    parts = []
    for component in components:
        kind = _component_kind(component)
        if kind == "plain":
            parts.append(str(getattr(component, "text", "")))
        elif kind not in ("at", "atall"):
            parts.append(f"［{placeholders.get(kind, '其他消息内容')}］")
    return "".join(parts).strip()


def _clean_id(value) -> str:
    return str(value).strip() if value is not None else ""


def resolve_scope(event) -> str:
    for attr in ("unified_msg_origin", "session_id"):
        if value := _clean_id(getattr(event, attr, None)):
            return value
    get_session_id = getattr(event, "get_session_id", None)
    return (_clean_id(get_session_id()) if callable(get_session_id) else "") or "default"


def _get_extra(event, key):
    getter = getattr(event, "get_extra", None)
    return getter(key) if callable(getter) else getattr(event, key, None)


def _set_extra(event, key, value) -> None:
    setter = getattr(event, "set_extra", None)
    if callable(setter):
        setter(key, value)
    else:
        setattr(event, key, value)


def resolve_turn_id(event) -> str:
    key = "youabode_turn_id"
    if cached := _get_extra(event, key):
        return cached
    message = getattr(event, "message_obj", None)
    turn_id = _clean_id(getattr(message, "message_id", None)) or uuid.uuid4().hex
    _set_extra(event, key, turn_id)
    return turn_id


def _field(value, key):
    return value.get(key) if isinstance(value, dict) else getattr(value, key, None)


def resolve_call_id(run_context, event, turn_id: str) -> str:
    used_key = "youabode_used_call_ids"
    used = set(_get_extra(event, used_key) or ())
    completed = set()
    for message in reversed(getattr(run_context, "messages", None) or []):
        role = _field(message, "role")
        if role == "tool":
            completed.add(_field(message, "tool_call_id"))
        if role != "assistant":
            continue
        for call in _field(message, "tool_calls") or []:
            call_id = _clean_id(_field(call, "id"))
            name = _field(_field(call, "function"), "name")
            if name == MOVE_TOOL_NAME and call_id and call_id not in used | completed:
                used.add(call_id)
                _set_extra(event, used_key, used)
                return call_id
        break

    seq_key = "youabode_move_seq"
    seq = (_get_extra(event, seq_key) or 0) + 1
    _set_extra(event, seq_key, seq)
    return f"{turn_id}:move:{seq}"


def sanitize_tool_parameters(schema: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(schema, dict):
        return {
            "type": "object",
            "properties": {key: {"type": "string"} for key in ("room", "anchor", "activity")},
            "additionalProperties": False,
        }
    parameters = deepcopy(schema)
    parameters.pop("$schema", None)
    return parameters
