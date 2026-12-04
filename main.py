import asyncio
import re
import time

import httpx
from astrbot.api import AstrBotConfig, FunctionTool, logger
from astrbot.api.event import AstrMessageEvent, filter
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
    resolve_call_id,
    resolve_scope,
    resolve_turn_id,
    sanitize_tool_parameters,
)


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
        if (
            client is None or not self.config.get("enabled", True)
            or not self.config.get("enable_cmd", True)
        ):
            return

        commands = (self._meta or {}).get("commands", [{"name": "/状态"}])
        shape, addressed, text = classify_message(
            event.get_messages(),
            platform_name=event.get_platform_name(),
            is_private=event.is_private_chat(),
            self_id=event.get_self_id(),
            is_at_or_wake=event.is_at_or_wake_command,
        )
        if shape == "other" or not any(command.get("name") == text for command in commands):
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
