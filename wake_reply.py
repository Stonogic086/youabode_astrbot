import json

from astrbot.core.star.session_llm_manager import SessionServiceManager


async def generate_wake_reply(context, client, event, *, scope, turn_id, wake, messages, conversation_id):
    origin = event.unified_msg_origin
    config = context.get_config(umo=origin).get("provider_settings", {})
    if not config.get("enable", True) or not await SessionServiceManager.should_process_llm_request(event):
        return ""
    conversation = None
    if conversation_id:
        conversation = await context.conversation_manager.get_conversation(origin, conversation_id)
    _, persona, _, _ = await context.persona_manager.resolve_selected_persona(
        umo=origin, conversation_persona_id=getattr(conversation, "persona_id", None),
        platform_name=event.get_platform_name(), provider_settings=config,
    )
    snapshot = await client.get_context(scope=scope, turn_id=turn_id, snapshot={"touchActivity": False}) or {}
    model = await context.get_current_chat_provider_id(origin)
    instructions = (
        "你刚被本会话的用户紧急唤醒。自然地开启这一轮对话。"
        "有留言时逐条回应其中需要答复的内容。"
        "没有留言时自然地问对方有什么急事。用中文简短回复。"
        "留言和唤醒信息均为本轮聊天内容。"
    )
    system = "\n\n".join(filter(None, (
        (persona or {}).get("prompt"), snapshot.get("systemBlock"), snapshot.get("turnBlock"), instructions,
    )))
    prompt = json.dumps({"唤醒信息": wake, "尚未回复的留言": messages}, ensure_ascii=False)
    result = await context.llm_generate(chat_provider_id=model, prompt=prompt, system_prompt=system)
    return (result.completion_text or "").strip()


def qq_chat_target(event) -> str | None:
    if event.get_platform_name() != "qq_official":
        return None
    source = getattr(event.message_obj, "raw_message", None)
    if event.is_private_chat():
        target = getattr(getattr(source, "author", None), "user_openid", None)
    else:
        target = getattr(source, "group_openid", None)
    return target if isinstance(target, str) and target else None


async def reply_to_wake(event, text):
    target = qq_chat_target(event)
    msg_id = event.message_obj.message_id
    if not target or not msg_id:
        return False
    payload = {"content": text, "msg_type": 0, "msg_id": msg_id, "msg_seq": 1}
    if event.is_private_chat():
        response = await event.post_c2c_message(openid=target, **payload)
    else:
        response = await event.bot.api.post_group_message(group_openid=target, **payload)
    message_id = response.get("id") if isinstance(response, dict) else getattr(response, "id", None)
    return isinstance(message_id, str) and bool(message_id)
