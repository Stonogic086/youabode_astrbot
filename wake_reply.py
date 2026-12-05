from collections.abc import Awaitable, Callable
from uuid import uuid4

from astrbot.api.platform import AstrBotMessage, At, Group, MessageMember, MessageType, Plain


def qq_chat_target(event) -> str | None:
    if event.get_platform_name() != "qq_official":
        return None
    source = getattr(event.message_obj, "raw_message", None)
    if event.is_private_chat():
        target = getattr(getattr(source, "author", None), "user_openid", None)
    else:
        target = getattr(source, "group_openid", None)
    return target if isinstance(target, str) and target else None


def qq_route(event, target: str) -> dict:
    return {
        "origin": event.unified_msg_origin,
        "platform": event.get_platform_id(),
        "target": target,
        "private": event.is_private_chat(),
        "sender": event.get_sender_id(),
        "self_id": event.get_self_id(),
    }


def background_event(platform, route):
    message = AstrBotMessage()
    message.type = MessageType.FRIEND_MESSAGE if route["private"] else MessageType.GROUP_MESSAGE
    message.self_id = route["self_id"]
    message.sender = MessageMember(route["sender"])
    if not route["private"]:
        message.group = Group(group_id=route["target"])
    message.session_id = route["origin"].split(":", 2)[2]
    message.message = [At(qq=route["self_id"]), Plain("")]
    message.message_str = ""
    message.message_id = uuid4().hex
    message.raw_message = None
    event = platform.create_event(message)
    return event if event.unified_msg_origin == route["origin"] else None


def _has_qq_receipt(response) -> bool:
    message_id = response.get("id") if isinstance(response, dict) else getattr(response, "id", None)
    return isinstance(message_id, str) and bool(message_id)


class NativeMailDelivery:
    """让 AstrBot 照常装饰、分段和发送，只观察本次 QQ 事件的投递回执。"""

    def __init__(self, event, can_send: Callable[[], Awaitable[bool]]):
        self.confirmed: bool | None = None
        self._event = event
        self._original = vars(event).get("_post_send_one")
        post_one = event._post_send_one

        async def post_and_confirm(*args, **kwargs):
            result = event.get_result()
            if result is None or not result.is_llm_result():
                return await post_one(*args, **kwargs)
            if self.confirmed is False:
                return None
            self.confirmed = False
            if not await can_send():
                return None
            response = await post_one(*args, **kwargs)
            self.confirmed = _has_qq_receipt(response)
            return response

        self._observer = post_and_confirm
        # v4.29.1 的公开 send() 不返回回执。只在本事件观察每次平台发送，
        # 包括 AstrBot 将同一消息链中的媒体拆开发送的情况。
        event._post_send_one = post_and_confirm

    def close(self) -> None:
        if vars(self._event).get("_post_send_one") is self._observer:
            if self._original is None:
                del self._event._post_send_one
            else:
                self._event._post_send_one = self._original


async def send_proactive_mail_reply(event, route, text) -> bool:
    payload = {"content": text, "msg_type": 0}
    if route["private"]:
        response = await event.post_c2c_message(openid=route["target"], **payload)
    else:
        response = await event.bot.api.post_group_message(group_openid=route["target"], **payload)
    return _has_qq_receipt(response)
