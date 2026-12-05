import asyncio
import re
import time

import httpx
from astrbot.api import AstrBotConfig, FunctionTool, logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.event.filter import EventMessageType
from astrbot.api.provider import ProviderRequest
from astrbot.api.star import Context, Star, register
from astrbot.core.agent.message import TextPart
from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.agent.tool import ToolSet
from astrbot.core.astr_agent_context import AstrAgentContext

from .client import YouAbodeClient
from .ingress import (
    MOVE_TOOL_NAME,
    classify_message,
    has_single_mention,
    literal_command,
    mailbox_text,
    matches_model_wake_prefix,
    resolve_call_id,
    resolve_scope,
    resolve_turn_id,
    sanitize_tool_parameters,
)
from .wake_reply import generate_wake_reply, qq_chat_target, reply_to_wake


FORCE_WAKE = "/强制唤醒"
HOLD_FAILED = "筑由：免打扰拦截信息时，暂存至账本失败，请稍后重试"
WAKE_UNAVAILABLE = "筑由：强制唤醒暂不可用，请稍后重试"
AUTHORIZED_EVENT = "youabode_host_admitted"
RECENT_WAKE_EVENTS = 256
WAKE_REPLY_TIMEOUT_SECONDS = 90


def _bounded_int(value: object, default: int, maximum: int) -> int:
    return min(maximum, max(0, value)) if type(value) is int else default


class PositionMoveTool(FunctionTool[AstrAgentContext]):
    async def call(self, context: ContextWrapper[AstrAgentContext], /, **kwargs) -> str:
        event = getattr(getattr(context, "context", None), "event", None)
        plugin = getattr(self, "_plugin", None)
        if event is None:
            return "本次对话缺少会话信息，暂时无法移动。"
        if plugin is None or not plugin._move_available():
            return "房屋移动工具当前不可用。"

        turn_id = resolve_turn_id(event)
        response = await plugin.client.post_move(
            scope=resolve_scope(event),
            turn_id=turn_id,
            call_id=resolve_call_id(context, event, turn_id),
            args=kwargs,
        )
        feedback = (response or {}).get("feedbackText")
        return feedback if isinstance(feedback, str) and feedback else "房屋服务暂时不可用，请稍后再试。"


@register("astrbot_plugin_youabode", "Stonogic086", "筑由房屋适配", "v0.1.0")
class YouAbodePlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config
        self.client: YouAbodeClient | None = None
        self._meta: dict | None = None
        self._meta_until = 0.0
        self._meta_lock = asyncio.Lock()
        self._tool: PositionMoveTool | None = None
        self._wake_events: dict[tuple[str, str], None] = {}

    async def initialize(self) -> None:
        if not self.config.get("enabled", True):
            return
        base_url = self.config.get("base_url", "http://127.0.0.1:18790")
        token = self.config.get("api_token", "")
        if not isinstance(token, str):
            return
        token = token.strip()
        try:
            url = httpx.URL(base_url)
            if (
                url.scheme not in ("http", "https") or not url.host
                or url.userinfo or url.query or url.fragment
                or not re.fullmatch(r"[\x21-\x2b\x2d-\x7e]+", token)
            ):
                return
            self.client = YouAbodeClient(base_url, token, self.config.get("timeout_ms", 500))
        except (httpx.InvalidURL, TypeError, ValueError, OverflowError):
            logger.warning("筑由 Sidecar 配置无效")
            return
        await self._ensure_meta(force=True)

    def _remove_move_tool(self) -> None:
        if self._tool is not None:
            self.context.get_llm_tool_manager().remove_func(MOVE_TOOL_NAME)
            self._tool = None

    async def terminate(self) -> None:
        async with self._meta_lock:
            client = self.client
            self.client = self._meta = None
            self._meta_until = 0.0
            self._wake_events.clear()
            try:
                self._remove_move_tool()
            except Exception:
                logger.warning("筑由移动工具清理失败")
            finally:
                self._tool = None
                if client is not None:
                    try:
                        await client.aclose()
                    except Exception:
                        logger.warning("筑由 Sidecar 客户端关闭失败")

    async def _ensure_meta(self, force: bool = False) -> dict | None:
        async with self._meta_lock:
            if self.client is None:
                return None
            if not force and time.monotonic() < self._meta_until:
                return self._meta

            self._meta = await self.client.get_meta()
            published = (self._meta or {}).get("published") is True
            self._meta_until = time.monotonic() + (30 if published else 5)
            try:
                self._sync_move_tool(self._meta or {})
            except Exception:
                logger.warning("筑由移动工具同步失败")
            return self._meta

    def _sync_move_tool(self, meta: dict) -> None:
        features = meta.get("features") or {}
        if not (self.config.get("enable_move", True) and features.get("move")):
            self._remove_move_tool()
            return

        schema = meta.get("toolSchema") or {}
        parameters = sanitize_tool_parameters(schema.get("parameters"))
        description = schema.get("description") or "在房屋内移动落脚点或进行活动。"
        current = self._tool
        if current and current.parameters == parameters and current.description == description:
            return

        self._remove_move_tool()
        tool = PositionMoveTool(
            name=MOVE_TOOL_NAME, description=description, parameters=parameters,
            handler_module_path=__name__,
        )
        object.__setattr__(tool, "_plugin", self)
        self.context.add_llm_tools(tool)
        self._tool = tool

    def _move_available(self) -> bool:
        return bool(
            self.client is not None and self.config.get("enabled", True)
            and self.config.get("enable_move", True) and (self._meta or {}).get("published")
            and self._tool is not None and self._tool.active
        )

    @filter.event_message_type(EventMessageType.ALL, priority=100)
    async def intercept_status(self, event: AstrMessageEvent):
        client = self.client
        if client is None or not self.config.get("enabled", True):
            return

        event.set_extra(AUTHORIZED_EVENT, True)
        if not self.config.get("enable_cmd", True) and not self.config.get("enable_l2", True):
            return
        commands = (self._meta or {}).get("commands", [{"name": "/状态"}])
        components = event.get_messages()
        private = event.is_private_chat()
        shape, addressed, text = classify_message(
            components,
            platform_name=event.get_platform_name(),
            is_private=private,
            self_id=event.get_self_id(),
            is_at_or_wake=event.is_at_or_wake_command,
        )
        if literal_command(components, is_private=private) == FORCE_WAKE:
            origin = await self._l2_origin(event, client)
            if origin is not None:
                allowed = addressed and (private or shape == "addressedPlain" and has_single_mention(components))
                if not allowed or event.get_sender_id() == event.get_self_id():
                    event.stop_event()
                    return
                reply = await self._force_wake(event, client, origin)
                if reply:
                    yield event.plain_result(reply)
                event.stop_event()
                return
        if shape == "other":
            return
        if not self.config.get("enable_cmd", True) or not any(command.get("name") == text for command in commands):
            return

        response = await client.post_ingress(
            scope=resolve_scope(event), event_id=resolve_turn_id(event),
            shape=shape, addressed=addressed, text=text, actor_label=event.get_sender_name(),
        )
        if not response:
            return
        if response.get("decision") == "suppress":
            event.stop_event()
            return
        reply = response.get("replyText")
        if response.get("decision") == "reply" and isinstance(reply, str) and reply:
            # 调度器在 yield 后先运行发送阶段，再恢复本处理器。
            yield event.plain_result(reply)
            event.stop_event()

    async def _l2_origin(self, event: AstrMessageEvent, client: YouAbodeClient) -> str | None:
        origin = event.unified_msg_origin
        if (not self.config.get("enable_l2", True) or not isinstance(origin, str) or not origin.strip()
                or not qq_chat_target(event)):
            return None
        meta = await self._ensure_meta()
        if client is self.client and meta and (meta.get("features") or {}).get("l2") is True:
            return origin
        return None

    @staticmethod
    def _epoch(state: dict | None) -> int | None:
        epoch = (state or {}).get("epoch")
        return epoch if type(epoch) is int and epoch >= 0 else None

    async def _force_wake(self, event: AstrMessageEvent, client: YouAbodeClient, origin: str) -> str:
        """空串表示命令已消费，其他文本用于发送确定性的命令回执。"""
        manager = self.context.conversation_manager
        conversation_id = await manager.get_curr_conversation_id(origin)
        scope = client.mailbox_scope(origin)
        epoch = self._epoch(await client.get_l2_state(scope=scope))
        if epoch is None:
            return WAKE_UNAVAILABLE
        if await manager.get_curr_conversation_id(origin) != conversation_id or client is not self.client:
            return ""
        event_id = resolve_turn_id(event)
        key = (scope, event_id)
        if key in self._wake_events:
            return ""
        self._wake_events[key] = None
        if len(self._wake_events) > RECENT_WAKE_EVENTS:
            del self._wake_events[next(iter(self._wake_events))]
        reply = await client.force_l2_wake(
            scope=scope, epoch=epoch, event_id=event_id, actor_label=event.get_sender_name() or "",
        )
        if client is not self.client:
            return ""
        if (reply or {}).get("triggered") is True:
            await self._reply_after_wake(
                event, client, scope, epoch, event_id, reply, conversation_id=conversation_id,
            )
            return ""
        if not reply:
            self._wake_events.pop(key, None)
        text = (reply or {}).get("replyText")
        return text if isinstance(text, str) and text else WAKE_UNAVAILABLE

    async def _reply_after_wake(self, event, client, scope, epoch, event_id, wake_result, *, conversation_id):
        batch = wake_result.get("batch") or {}
        receipt = batch.get("receipt")
        messages = batch.get("messages", [])
        manager = self.context.conversation_manager
        outcome = "defer"
        try:
            async with asyncio.timeout(WAKE_REPLY_TIMEOUT_SECONDS):
                if await manager.get_curr_conversation_id(event.unified_msg_origin) != conversation_id:
                    return
                text = await generate_wake_reply(
                    self.context, client, event, scope=scope, turn_id=event_id, wake=wake_result.get("wakeText"),
                    messages=messages, conversation_id=conversation_id,
                )
                selected = await manager.get_curr_conversation_id(event.unified_msg_origin)
                if text and selected == conversation_id and client is self.client:
                    if await reply_to_wake(event, text):
                        outcome = "delivered"
        except Exception:
            logger.warning("筑由强制唤醒回复未完成")
        finally:
            if receipt and client is self.client:
                await client.settle_l2_batch(scope=scope, epoch=epoch, receipt=receipt, outcome=outcome)

    @filter.on_waiting_llm_request(priority=100)
    async def hold_sleep_message(self, event: AstrMessageEvent) -> None:
        client = self.client
        if (client is None or not self.config.get("enabled", True)
                or not event.get_extra(AUTHORIZED_EVENT) or not event.is_at_or_wake_command
                or event.get_extra("provider_request") is not None
                or event.get_sender_id() == event.get_self_id()):
            return
        origin = await self._l2_origin(event, client)
        if origin is None:
            return
        # AstrBot 此时已完成命令分发，但还没检查单独配置的模型唤醒前缀。
        if not matches_model_wake_prefix(
            self.context.get_config(umo=origin), event.get_platform_name(), event.get_message_str() or "",
        ):
            return

        text = mailbox_text(event.get_messages())
        if not text:
            return
        scope = client.mailbox_scope(origin)
        state = await client.get_l2_state(scope=scope)
        if not state or state.get("dnd") is not True or client is not self.client:
            return
        epoch = self._epoch(state)
        response = None if epoch is None else await client.hold_l2_message(
            scope=scope, epoch=epoch, event_id=resolve_turn_id(event), text=text,
            actor_label=event.get_sender_name() or "",
        )
        decision = (response or {}).get("decision")
        if decision == "pass":
            return
        if decision == "held":
            event.stop_event()
            return
        if client is self.client:
            event.stop_event()
            await event.send(MessageChain().message(HOLD_FAILED))

    @staticmethod
    def _strip_move_tool(req: ProviderRequest) -> None:
        if req.func_tool is not None and req.func_tool.tools:
            req.func_tool.remove_tool(MOVE_TOOL_NAME)

    @filter.on_llm_request(priority=10)
    async def inject_house_context(self, event: AstrMessageEvent, req: ProviderRequest) -> None:
        client = self.client
        self._strip_move_tool(req)
        if client is None or not self.config.get("enabled", True):
            return
        meta = await self._ensure_meta()
        if not meta or not meta.get("published"):
            return

        if not event.get_extra("youabode_ctx_injected"):
            options = {}
            if isinstance(meta.get("snapshotDefaults"), dict):
                options["snapshot"] = {
                    "recentWindowHours": _bounded_int(self.config.get("snapshot_recent_window_hours"), 12, 24),
                    "maxRecentEvents": _bounded_int(self.config.get("snapshot_max_recent_events"), 8, 20),
                }
            response = await client.get_context(
                scope=resolve_scope(event), turn_id=resolve_turn_id(event),
                mode="snapshot", layout="split", **options,
            )
            if response is None or client is not self.client:
                return
            system_block = response.get("systemBlock")
            if isinstance(system_block, str) and system_block:
                req.system_prompt = (
                    f"{req.system_prompt}\n\n{system_block}" if req.system_prompt else system_block
                )
            turn_block = response.get("turnBlock")
            if isinstance(turn_block, str) and turn_block:
                req.extra_user_content_parts.append(TextPart(text=turn_block).mark_as_temp())
            event.set_extra("youabode_ctx_injected", True)

        if self._move_available():
            if req.func_tool is None:
                req.func_tool = ToolSet()
            req.func_tool.add_tool(self._tool)
