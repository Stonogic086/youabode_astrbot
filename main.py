import asyncio
from datetime import datetime, timezone
import re
import time

import httpx
from astrbot.api import AstrBotConfig, FunctionTool, logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.event.filter import EventMessageType
from astrbot.api.provider import ProviderRequest
from astrbot.api.star import Context, Star, StarTools
from astrbot.core.agent.message import TextPart
from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.agent.tool import ToolSet
from astrbot.core.astr_agent_context import AstrAgentContext
from astrbot.core.star.session_plugin_manager import SessionPluginManager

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
from .log_buffer import AdapterLogBuffer, error_type
from .mailbox import FORCE_WAKE_INPUT, MAIL_TURN, NEW_CHAT, MailboxRoutes, MailTurn
from .managed_sidecar import STABLE_VERSION_PATTERN, ManagedSidecar, ManagedSidecarError
from .update_manager import SidecarUpdateManager
from .wake_reply import NativeMailDelivery, background_event, qq_chat_target, qq_route, send_proactive_mail_reply


DEFAULT_COMMANDS = {"status": "/状态", "force_wake": "/强制唤醒"}
HOLD_FAILED = "筑由：免打扰拦截信息时，暂存至账本失败，请稍后重试"
WAKE_UNAVAILABLE = "筑由：强制唤醒暂不可用，请稍后重试"
AUTHORIZED_EVENT = "youabode_host_admitted"
RECENT_WAKE_EVENTS = 256
WAKE_REPLY_TIMEOUT_SECONDS = 90
MAIL_POLL_SECONDS = 5
MAIL_DELIVERY = "youabode_native_mail_delivery"
DEFAULT_EXTERNAL_URL = "http://127.0.0.1:18790"


def _bounded_int(value: object, default: int, maximum: int) -> int:
    return min(maximum, max(0, value)) if type(value) is int else default


def _command_name(value) -> bool:
    return (isinstance(value, str) and value != "/new"
            and 2 <= len(value.encode("utf-16-le", errors="surrogatepass")) // 2 <= 16
            and re.fullmatch(r"/[^\s\ufeff]+", value) is not None)


def _advertised_commands(meta: dict | None) -> dict[str, str]:
    if meta is None:
        return DEFAULT_COMMANDS.copy()
    commands = {}
    advertised = meta.get("commands")
    for item in advertised if isinstance(advertised, list) else ():
        if isinstance(item, dict):
            kind, name = item.get("kind"), item.get("name")
            if isinstance(kind, str) and kind in DEFAULT_COMMANDS and _command_name(name):
                commands.setdefault(kind, name)
    # 早期 v1 已支持 L2 唤醒，但 commands 只公布状态命令。
    features = meta.get("features")
    if isinstance(features, dict) and features.get("l2") is True:
        commands.setdefault("force_wake", DEFAULT_COMMANDS["force_wake"])
    return commands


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
            scope=plugin.house_scope(event),
            turn_id=turn_id,
            call_id=resolve_call_id(context, event, turn_id),
            args=kwargs,
        )
        feedback = (response or {}).get("feedbackText")
        return feedback if isinstance(feedback, str) and feedback else "房屋服务暂时不可用，请稍后再试。"


class YouAbodePlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config
        self.logs = AdapterLogBuffer(host_logger=logger)
        self.client: YouAbodeClient | None = None
        self._meta: dict | None = None
        self._meta_until = 0.0
        self._meta_lock = asyncio.Lock()
        self._tool: PositionMoveTool | None = None
        self._dashboard = None
        self._managed_sidecar: ManagedSidecar | None = None
        self._updater: SidecarUpdateManager | None = None
        self._wake_events: dict[tuple[str, str], None] = {}
        self._routes = MailboxRoutes(self)
        self._mail_worker: asyncio.Task | None = None

    def _register_dashboard(self) -> None:
        if not callable(getattr(self.context, "register_web_api", None)):
            self.logs.record("configuration", reason="web_api_unavailable")
            return
        try:
            from .dashboard import HouseDashboard
        except ImportError:
            self.logs.record("configuration", reason="web_api_unavailable")
        else:
            self._dashboard = HouseDashboard(self.context, logs=self.logs)

    async def initialize(self) -> None:
        self._register_dashboard()
        base_url = self.config.get("base_url", "")
        token = self.config.get("api_token", "")
        if not isinstance(token, str) or not isinstance(base_url, str):
            self.logs.record("configuration", reason="invalid_configuration")
            return
        base_url, token = base_url.strip(), token.strip()
        self.logs.protect(credential=token)
        if base_url in ("", DEFAULT_EXTERNAL_URL) and not token:
            self.logs.host_mode = "managed"
            try:
                data_dir = StarTools.get_data_dir("youabode_astrbot")
            except (OSError, RuntimeError, ValueError):
                self.logs.record("configuration", reason="data_dir_unavailable")
                return
            managed = ManagedSidecar(self.logs)
            self._managed_sidecar = managed
            self._updater = SidecarUpdateManager(
                mode="managed",
                data_dir=data_dir,
                sidecar=managed,
                logs=self.logs,
                on_draining=self._on_sidecar_draining,
                on_switched=self._on_sidecar_switched,
            )
            self._updater.set_starting(True)
            if self._dashboard is not None:
                self._dashboard.bind_updater(self._updater)
            try:
                base_url, token = await managed.start(data_dir)
            except ManagedSidecarError:
                return
            except (OSError, RuntimeError, ValueError):
                self.logs.record("configuration", reason="data_dir_unavailable")
                return
            finally:
                self._updater.set_starting(False)
            if managed.version:
                self._updater.mark_healthy_startup(managed.version)
        else:
            self.logs.host_mode = "external"
            self._updater = SidecarUpdateManager(mode="external", logs=self.logs)
            if self._dashboard is not None:
                self._dashboard.bind_updater(self._updater)
        try:
            base_url = base_url or DEFAULT_EXTERNAL_URL
            url = httpx.URL(base_url)
            if (
                url.scheme not in ("http", "https") or not url.host
                or url.userinfo or url.query or url.fragment
                or not re.fullmatch(r"[\x21-\x2b\x2d-\x7e]+", token)
            ):
                self.logs.record("configuration", reason="invalid_address_or_credential")
                await self._close_managed_sidecar()
                return
            self.client = YouAbodeClient(base_url, token, self.config.get("timeout_ms", 500), logs=self.logs)
        except (httpx.InvalidURL, TypeError, ValueError, OverflowError):
            self.logs.record("configuration", reason="invalid_configuration")
            await self._close_managed_sidecar()
            return
        try:
            if self._dashboard is not None:
                self._dashboard.connect(url)
            await self._ensure_meta(force=True)
            await self._routes.load()
            self._mail_worker = asyncio.create_task(self._poll_mailboxes())
            if self._updater is not None and self.logs.host_mode == "managed":
                self._updater.schedule_startup_check()
        except (Exception, asyncio.CancelledError):
            await self.terminate()
            raise

    async def _on_sidecar_draining(self) -> None:
        if self._dashboard is not None:
            self._dashboard.disconnect()

    async def _on_sidecar_switched(self, base_url: str, token: str, _version: str) -> None:
        url = httpx.URL(base_url)
        async with self._meta_lock:
            if self.client is not None:
                self.client.retarget(base_url)
            else:
                self.client = YouAbodeClient(base_url, token, self.config.get("timeout_ms", 500), logs=self.logs)
            self._meta = None
            self._meta_until = 0.0
        meta = await self._ensure_meta(force=True)
        if meta is None:
            raise RuntimeError("sidecar_meta_unavailable")
        if self._dashboard is not None:
            self._dashboard.connect(url)
        if self._mail_worker is None:
            await self._routes.load()
            self._mail_worker = asyncio.create_task(self._poll_mailboxes())

    async def _close_updater(self) -> None:
        updater, self._updater = self._updater, None
        if updater is not None:
            try:
                await updater.close()
            except Exception as exc:
                self.logs.record("cleanup", step="updater", error=error_type(exc))

    async def _close_managed_sidecar(self) -> None:
        managed, self._managed_sidecar = self._managed_sidecar, None
        if managed is not None:
            try:
                await managed.close()
            except Exception as exc:
                self.logs.record("cleanup", step="sidecar", error=error_type(exc))
                raise

    def _remove_move_tool(self) -> None:
        if self._tool is not None:
            self.context.get_llm_tool_manager().remove_func(MOVE_TOOL_NAME)
            self._tool = None

    async def terminate(self) -> None:
        # 先停更新器并拒绝新动作，避免切换回调在清理途中重建客户端或后台任务。
        await self._close_updater()
        try:
            await self._close_plugin_resources()
        finally:
            await self._close_managed_sidecar()

    async def _close_plugin_resources(self) -> None:
        if self._dashboard is not None:
            try:
                await self._dashboard.close()
            except Exception as exc:
                self.logs.record("cleanup", step="dashboard", error=error_type(exc))
            self._dashboard = None
        if self._mail_worker is not None:
            self._mail_worker.cancel()
            await asyncio.gather(self._mail_worker, return_exceptions=True)
            self._mail_worker = None
        async with self._meta_lock:
            client = self.client
            self.client = self._meta = None
            self._meta_until = 0.0
            self._wake_events.clear()
            try:
                self._remove_move_tool()
            except Exception as exc:
                self.logs.record("cleanup", step="move_tool", error=error_type(exc))
            finally:
                self._tool = None
                if client is not None:
                    try:
                        await client.aclose()
                    except Exception as exc:
                        self.logs.record("cleanup", step="client", error=error_type(exc))

    async def _ensure_meta(self, force: bool = False) -> dict | None:
        async with self._meta_lock:
            if self.client is None:
                return None
            if not force and time.monotonic() < self._meta_until:
                return self._meta

            previously_connected = self._meta is not None
            self._meta = await self.client.get_meta()
            if self._meta is not None and not previously_connected:
                features = self._meta.get("features")
                features = features if isinstance(features, dict) else {}
                version = self._meta.get("version")
                if self.logs.host_mode == "managed" and self._managed_sidecar is not None:
                    managed_version = self._managed_sidecar.version
                    if isinstance(managed_version, str) and STABLE_VERSION_PATTERN.fullmatch(managed_version):
                        version = managed_version
                semver = version if isinstance(version, str) and re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version) else None
                enabled = ",".join(name for name in ("cmd", "move", "delta", "assets", "l2") if features.get(name) is True)
                self.logs.record("connected", mode=self.logs.host_mode, features=enabled, version=semver)
            published = (self._meta or {}).get("published") is True
            self._meta_until = time.monotonic() + (30 if published else 5)
            try:
                self._sync_move_tool(self._meta or {})
            except Exception:
                self.logs.record("configuration", reason="move_tool_sync_failed")
            return self._meta

    def _sync_move_tool(self, meta: dict) -> None:
        features = meta.get("features") or {}
        if not features.get("move"):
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
            self.client is not None and (self._meta or {}).get("published")
            and self._tool is not None and self._tool.active
        )

    @filter.event_message_type(EventMessageType.ALL, priority=100)
    async def intercept_status(self, event: AstrMessageEvent):
        client = self.client
        if client is None:
            return

        event.set_extra(AUTHORIZED_EVENT, True)
        if isinstance(turn := event.get_extra(MAIL_TURN), MailTurn) and turn.trigger == "background":
            try:
                if request := await self._mail_request(event, turn):
                    yield request
            finally:
                turn.done.set()
                event.stop_event()
            return
        components = event.get_messages()
        private = event.is_private_chat()
        shape, addressed, text = classify_message(
            components,
            platform_name=event.get_platform_name(),
            is_private=private,
            self_id=event.get_self_id(),
            is_at_or_wake=event.is_at_or_wake_command,
        )
        command = literal_command(components, is_private=private)
        if command == "/new":
            if addressed and event.get_extra("provider_request") is None:
                origin = await self._l2_origin(event, client)
                if origin is not None:
                    await self._observe_new_chat(event, client, origin)
            return
        if not _command_name(command) and not _command_name(text):
            return
        # 独立 WebUI 也能保存命令，收到形如命令的消息时读取最新契约。
        commands = _advertised_commands(await self._ensure_meta(force=True))
        if client is not self.client:
            return
        if command == commands.get("force_wake"):
            origin = await self._l2_origin(event, client)
            if origin is not None:
                allowed = addressed and (private or shape == "addressedPlain" and has_single_mention(components))
                if not allowed or event.get_sender_id() == event.get_self_id():
                    event.stop_event()
                    return
                reply = await self._force_wake(event, client, origin)
                self.logs.record("ingress", action="wake", mode=self.logs.host_mode)
                if isinstance(reply, MailTurn):
                    try:
                        if request := await self._mail_request(event, reply):
                            yield request
                    finally:
                        if delivery := event.get_extra(MAIL_DELIVERY):
                            delivery.close()
                        await self._finish_mail(client, reply)
                elif reply:
                    yield event.plain_result(reply)
                event.stop_event()
                return
        if shape == "other":
            return
        if text != commands.get("status"):
            return

        response = await client.post_ingress(
            scope=resolve_scope(event), event_id=resolve_turn_id(event),
            shape=shape, addressed=addressed, text=text, actor_label=event.get_sender_name(),
        )
        if not response:
            return
        self.logs.record("ingress", action="status", mode=self.logs.host_mode)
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
        if not isinstance(origin, str) or not origin.strip() or not qq_chat_target(event):
            return None
        meta = await self._ensure_meta()
        if client is self.client and meta and (meta.get("features") or {}).get("l2") is True:
            return origin
        return None

    @staticmethod
    def _epoch(state: dict | None) -> int | None:
        epoch = (state or {}).get("epoch")
        return epoch if type(epoch) is int and epoch >= 0 else None

    def _claim_options(self) -> dict:
        options = (self._meta or {}).get("l2Options") or {}
        return {"limit": 24} if options.get("claimLimit") is True else {}

    def house_scope(self, event: AstrMessageEvent) -> str:
        origin = resolve_scope(event)
        if self.client is not None:
            scope = self.client.mailbox_scope(origin)
            if self._routes.get(scope).get("reanchored"):
                return scope
        return origin

    async def _force_wake(self, event: AstrMessageEvent, client: YouAbodeClient, origin: str) -> MailTurn | str:
        manager = self.context.conversation_manager
        conversation_id = await manager.get_curr_conversation_id(origin)
        scope = client.mailbox_scope(origin)
        if not await self._prepare_route(event, client, scope, conversation_id):
            return WAKE_UNAVAILABLE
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
            scope=scope, epoch=epoch, event_id=event_id, actor_label=event.get_sender_name() or "", **self._claim_options(),
        )
        if client is not self.client:
            return ""
        if (reply or {}).get("triggered") is True:
            return MailTurn(
                scope, epoch, conversation_id, "force", reply.get("batch"), reply.get("wakeText") or "",
                route=self._routes.get(scope).get("route"),
            )
        if not reply:
            self._wake_events.pop(key, None)
        text = (reply or {}).get("replyText")
        return text if isinstance(text, str) and text else WAKE_UNAVAILABLE

    async def _mail_request(self, event, turn: MailTurn):
        manager = self.context.conversation_manager
        origin = event.unified_msg_origin
        if turn.done.is_set() or await manager.get_curr_conversation_id(origin) != turn.conversation_id:
            return None
        if turn.conversation_id is None:
            turn.conversation_id = await manager.new_conversation(origin, event.get_platform_id())
            await self._routes.update(turn.scope, conversation=turn.conversation_id)
        conversation = await manager.get_conversation(origin, turn.conversation_id)
        if conversation is None:
            return None
        event.set_extra(MAIL_TURN, turn)
        event.set_extra("enable_streaming", False)
        prompt_parts = (turn.pending_text, FORCE_WAKE_INPUT if turn.trigger == "force" else "")
        return event.request_llm(
            prompt="\n\n".join(part for part in prompt_parts if part),
            conversation=conversation,
        )

    async def _prepare_route(self, event, client, scope, conversation_id) -> bool:
        route = self._routes.get(scope)
        if route.get("reset") and not await self._reanchor_if_switched(client, scope, conversation_id):
            return False
        target = qq_chat_target(event)
        if target is None:
            return False
        return await self._routes.update(scope, route=qq_route(event, target), conversation=conversation_id)

    async def _observe_new_chat(self, event, client, origin) -> None:
        scope = client.mailbox_scope(origin)
        selected = await self.context.conversation_manager.get_curr_conversation_id(origin)
        if not await self._prepare_route(event, client, scope, selected):
            return
        epoch = self._epoch(await client.get_l2_state(scope=scope))
        if await self._routes.update(scope, reset={"before": selected, "epoch": epoch}):
            event.set_extra(NEW_CHAT, scope)

    async def _reanchor_if_switched(self, client, scope, selected) -> bool:
        reset = self._routes.get(scope).get("reset")
        if not reset:
            return True
        if selected is None or selected == reset["before"]:
            return False
        expected = reset["epoch"]
        if expected is None:
            expected = self._epoch(await client.get_l2_state(scope=scope))
        if expected is None:
            return False
        result = await client.reanchor_l2(scope=scope, epoch=expected, change_id=selected)
        epoch = self._epoch(result)
        if epoch is None:
            return False
        return await self._routes.update(
            scope, conversation=selected, reset=None, reanchored=True, settled=None,
        )

    async def _finish_mail(self, client, turn: MailTurn) -> None:
        turn.done.set()
        if turn.receipt and not turn.sent and not turn.deferred and client is self.client:
            turn.deferred = True
            await client.settle_l2_batch(scope=turn.scope, epoch=turn.epoch, receipt=turn.receipt, outcome="defer")

    async def _retry_settlement(self, client, scope) -> bool:
        settled = self._routes.get(scope).get("settled")
        if not settled:
            return True
        if await client.settle_l2_batch(scope=scope, epoch=settled["epoch"], receipt=settled["receipt"], outcome="delivered"):
            await self._routes.update(scope, settled=None)
            return True
        expires = settled.get("expires")
        if expires and datetime.fromisoformat(expires) <= datetime.now(timezone.utc):
            await self._routes.update(scope, settled=None)
        return False

    async def _can_send_mail(self, event, client, turn: MailTurn) -> bool:
        selected = await self.context.conversation_manager.get_curr_conversation_id(event.unified_msg_origin)
        return (
            client is self.client and not turn.done.is_set() and not event.is_stopped()
            and selected == turn.conversation_id and not self._routes.get(turn.scope).get("reset")
        )

    @filter.on_decorating_result(priority=-100)
    async def deliver_mail(self, event: AstrMessageEvent):
        client = self.client
        if client is None:
            return
        if (scope := event.get_extra(NEW_CHAT)) and event.get_extra("_clean_group_context_session"):
            selected = await self.context.conversation_manager.get_curr_conversation_id(event.unified_msg_origin)
            await self._reanchor_if_switched(client, scope, selected)
        turn = event.get_extra(MAIL_TURN)
        if not isinstance(turn, MailTurn):
            return
        result = event.get_result()
        if result is None or not result.is_llm_result():
            return
        if turn.sent or turn.done.is_set() or event.is_stopped():
            event.clear_result()
            return
        if turn.trigger != "background":
            if (
                turn.route and event.message_obj.message_id and qq_chat_target(event) == turn.route["target"]
                and callable(getattr(event, "_post_send_one", None))
                and await self._can_send_mail(event, client, turn)
            ):
                if event.get_extra(MAIL_DELIVERY) is None:
                    event.set_extra(MAIL_DELIVERY, NativeMailDelivery(
                        event, lambda: self._can_send_mail(event, client, turn),
                    ))
                return
            event.clear_result()
            await self._settle_mail_reply(event, client, turn)
            return

        text = result.get_plain_text().strip()
        event.clear_result()
        try:
            if text and turn.route and await self._can_send_mail(event, client, turn):
                turn.sent = await send_proactive_mail_reply(event, turn.route, text)
        except Exception as exc:
            self.logs.record("mail_failed", step="send", errorType=error_type(exc), scope=turn.scope)
        await self._settle_mail_reply(event, client, turn)

    @filter.after_message_sent(priority=100)
    async def confirm_mail_reply(self, event: AstrMessageEvent) -> None:
        delivery = event.get_extra(MAIL_DELIVERY)
        if not isinstance(delivery, NativeMailDelivery):
            return
        delivery.close()
        event.set_extra(MAIL_DELIVERY, None)
        client = self.client
        turn = event.get_extra(MAIL_TURN)
        if client is not None and isinstance(turn, MailTurn):
            turn.sent = delivery.confirmed is True and await self._can_send_mail(event, client, turn)
            await self._settle_mail_reply(event, client, turn)

    async def _settle_mail_reply(self, event, client, turn: MailTurn) -> None:
        if turn.sent and turn.receipt:
            saved = await self._routes.update(turn.scope, settled={
                "epoch": turn.epoch, "receipt": turn.receipt, "expires": turn.batch.get("expiresAt"),
            })
            if saved:
                settled = await self._retry_settlement(client, turn.scope)
            else:
                settled = await client.settle_l2_batch(
                    scope=turn.scope, epoch=turn.epoch, receipt=turn.receipt, outcome="delivered",
                )
            self.logs.record("delivered", scope=turn.scope, trigger=turn.trigger,
                             count=len(turn.batch.get("messages") or []), settled=settled is True)
        if not turn.sent:
            event.stop_event()
            await self._finish_mail(client, turn)

    async def _poll_mailboxes(self) -> None:
        while self.client is not None:
            try:
                meta = await self._ensure_meta()
                client = self.client
                if client and meta and (meta.get("features") or {}).get("l2"):
                    for scope, route in list(self._routes.routes.items()):
                        if route.get("settled"):
                            await self._retry_settlement(client, scope)
                    for ready in await client.ready_l2_scopes():
                        await self._release_mailbox(client, ready)
            except Exception as exc:
                self.logs.record("mail_failed", step="poll", errorType=error_type(exc))
            await asyncio.sleep(MAIL_POLL_SECONDS)

    async def _release_mailbox(self, client, ready) -> None:
        scope, epoch = ready.get("scope"), self._epoch(ready)
        state = self._routes.get(scope)
        route = state.get("route")
        if not route or epoch is None or state.get("settled"):
            return
        origin = route["origin"]
        if client.mailbox_scope(origin) != scope or not await SessionPluginManager.is_plugin_enabled_for_session(
            origin, "youabode_astrbot",
        ):
            return
        config = self.context.get_config(umo=origin)
        plugin_set = config.get("plugin_set", ["*"])
        if plugin_set != ["*"] and "youabode_astrbot" not in plugin_set:
            return
        selected = await self.context.conversation_manager.get_curr_conversation_id(origin)
        if state.get("reset"):
            await self._reanchor_if_switched(client, scope, selected)
            return
        if selected != state.get("conversation"):
            return
        platform = self.context.get_platform_inst(route["platform"])
        if platform is None or platform.meta().name != "qq_official":
            return
        event = background_event(platform, route)
        if event is None:
            return
        batch = await client.claim_l2_batch(
            scope=scope, epoch=epoch, request_id=resolve_turn_id(event), trigger="background", **self._claim_options(),
        )
        if not batch:
            return
        turn = MailTurn(scope, epoch, selected, "background", batch=batch, route=route)
        event.set_extra(MAIL_TURN, turn)
        try:
            platform.commit_event(event)
            async with asyncio.timeout(WAKE_REPLY_TIMEOUT_SECONDS):
                await turn.done.wait()
        except TimeoutError:
            event.stop_event()
        finally:
            await self._finish_mail(client, turn)

    @filter.on_waiting_llm_request(priority=100)
    async def hold_sleep_message(self, event: AstrMessageEvent) -> None:
        client = self.client
        if (client is None or not event.get_extra(AUTHORIZED_EVENT) or not event.is_at_or_wake_command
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
        if event.get_extra(NEW_CHAT) or literal_command(event.get_messages(), is_private=event.is_private_chat()) == "/new":
            if event.get_extra(NEW_CHAT):
                await self._routes.update(scope, reset=None)
            return
        conversation = await self.context.conversation_manager.get_curr_conversation_id(origin)
        if self._routes.get(scope).get("reset"):
            await self._reanchor_if_switched(client, scope, conversation)
        state = await client.get_l2_state(scope=scope)
        if not state or client is not self.client:
            return
        epoch = self._epoch(state)
        if state.get("dnd") is not True:
            if epoch is not None:
                await self._attach_inbound_mail(event, client, scope, epoch, conversation)
            return
        if not await self._prepare_route(event, client, scope, conversation):
            event.stop_event()
            await event.send(MessageChain().message(HOLD_FAILED))
            return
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

    async def _attach_inbound_mail(self, event, client, scope, epoch, conversation):
        known = self._routes.get(scope)
        if not await self._retry_settlement(client, scope):
            return
        if known and known.get("conversation") is not None and known["conversation"] != conversation:
            return
        if known and known.get("reset"):
            return
        batch = await client.claim_l2_batch(
            scope=scope, epoch=epoch, request_id=resolve_turn_id(event), trigger="inbound", **self._claim_options(),
        )
        if batch and await self._prepare_route(event, client, scope, conversation):
            event.set_extra(MAIL_TURN, MailTurn(
                scope, epoch, conversation, "inbound", batch=batch, route=self._routes.get(scope).get("route"),
            ))
            event.set_extra("enable_streaming", False)
        elif batch and isinstance(receipt := batch.get("receipt"), str):
            await client.settle_l2_batch(scope=scope, epoch=epoch, receipt=receipt, outcome="defer")

    @staticmethod
    def _strip_move_tool(req: ProviderRequest) -> None:
        if req.func_tool is not None and req.func_tool.tools:
            req.func_tool.remove_tool(MOVE_TOOL_NAME)

    @filter.on_llm_request(priority=10)
    async def inject_house_context(self, event: AstrMessageEvent, req: ProviderRequest) -> None:
        client = self.client
        self._strip_move_tool(req)
        if client is None:
            return
        turn = event.get_extra(MAIL_TURN)
        if isinstance(turn, MailTurn):
            current = await self.context.conversation_manager.get_curr_conversation_id(event.unified_msg_origin)
            request_conversation = getattr(getattr(req, "conversation", None), "cid", None)
            if self._routes.get(turn.scope).get("reset") or current != request_conversation or (
                turn.conversation_id is not None and current != turn.conversation_id
            ):
                event.stop_event()
                if turn.trigger == "inbound":
                    await self._finish_mail(client, turn)
                return
            turn.conversation_id = current
            await self._routes.update(turn.scope, conversation=current)
            if turn.trigger == "inbound" and turn.pending_text:
                req.prompt = "\n\n".join(part for part in (turn.pending_text, req.prompt) if part)
            req.func_tool = None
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
                if isinstance(turn, MailTurn):
                    options["snapshot"]["touchActivity"] = False
                    if turn.wake_text:
                        options["snapshot"]["maxRecentEvents"] = 0
            response = await client.get_context(
                scope=self.house_scope(event), turn_id=resolve_turn_id(event),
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
            if isinstance(turn, MailTurn) and turn.wake_text:
                req.extra_user_content_parts.append(TextPart(text=turn.wake_text).mark_as_temp())
            event.set_extra("youabode_ctx_injected", True)
            self.logs.record("ingress", action="snapshot", mode=self.logs.host_mode)

        if not isinstance(turn, MailTurn) and self._move_available():
            if req.func_tool is None:
                req.func_tool = ToolSet()
            req.func_tool.add_tool(self._tool)
