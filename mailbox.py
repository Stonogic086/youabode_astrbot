import asyncio
from dataclasses import dataclass, field
import json

from .log_buffer import error_type


MAIL_TURN = "youabode_mail_turn"
NEW_CHAT = "youabode_new_chat"
FORCE_WAKE_INPUT = "本会话触发了强制唤醒。"


@dataclass
class MailTurn:
    scope: str
    epoch: int
    conversation_id: str | None
    trigger: str
    batch: dict | None = None
    wake_text: str = ""
    route: dict | None = None
    done: asyncio.Event = field(default_factory=asyncio.Event)
    sent: bool = False
    deferred: bool = False

    @property
    def pending_text(self) -> str:
        messages = (self.batch or {}).get("messages")
        return json.dumps(messages, ensure_ascii=False) if messages else ""

    @property
    def receipt(self) -> str | None:
        receipt = (self.batch or {}).get("receipt")
        return receipt if isinstance(receipt, str) and receipt else None


class MailboxRoutes:
    """在宿主存储中保存可重启恢复的路由、重锚意向与已发送回执。"""

    key = "l2_chat_routes"

    def __init__(self, star):
        self.star = star
        self.routes: dict[str, dict] = {}
        self.lock = asyncio.Lock()

    async def load(self) -> None:
        data = await self.star.get_kv_data(self.key, {})
        self.routes = data if isinstance(data, dict) else {}

    def get(self, scope: str) -> dict:
        return self.routes.get(scope, {})

    async def update(self, scope: str, **values) -> bool:
        async with self.lock:
            current = self.get(scope)
            if current and all(current.get(name) == value for name, value in values.items()):
                return True
            candidate = {**self.routes, scope: {**current, **values}}
            try:
                await self.star.put_kv_data(self.key, candidate)
            except Exception as exc:
                self.star.logs.record("mail_failed", step="route_registration", errorType=error_type(exc), scope=scope)
                return False
            self.routes = candidate
            return True
