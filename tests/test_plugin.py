import asyncio
import importlib
import json
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import httpx

from _package import load_test_package

load_test_package()
from youabode_astrbot.client import YouAbodeClient
from youabode_astrbot.ingress import MOVE_TOOL_NAME


class ClientSetup:
    async def asyncSetUp(self):
        self.responder = Mock(return_value=httpx.Response(200, json={"ok": True}))
        self.requests = []

        async def handle(request):
            self.requests.append(request)
            return self.responder(request)

        real_client = httpx.AsyncClient
        with patch("httpx.AsyncClient", side_effect=lambda **kw: real_client(
            transport=httpx.MockTransport(handle), **kw
        )):
            self.client = YouAbodeClient("http://sidecar.example", "fixture-credential", 1)
        self.addAsyncCleanup(self.client.aclose)


class ClientTests(ClientSetup, unittest.IsolatedAsyncioTestCase):
    async def test_meta_uses_bearer_and_requires_ready_v1(self):
        ready = {"apiMajor": 1, "ready": True, "published": False}
        self.responder.return_value = httpx.Response(200, json=ready)
        self.assertEqual(await self.client.get_meta(), ready)
        request = self.requests[-1]
        self.assertEqual((request.method, request.url.path), ("GET", "/v1/meta"))
        self.assertEqual(request.headers["Authorization"], "Bearer fixture-credential")
        self.assertEqual(request.extensions["timeout"]["connect"], 0.05)

        for data in ({"apiMajor": 2, "ready": True}, {"apiMajor": True, "ready": True},
                     {"apiMajor": 1, "ready": 1}):
            self.responder.return_value = httpx.Response(200, json=data)
            self.assertIsNone(await self.client.get_meta())

    async def test_move_only_passes_string_arguments_from_the_contract(self):
        await self.client.post_move(
            scope="scope", turn_id="turn", call_id="call",
            args={"room": "客厅", "anchor": None, "activity": 42, "unexpected": "忽略"},
        )
        request = self.requests[-1]
        self.assertEqual((request.method, request.url.path), ("POST", "/v1/move"))
        self.assertEqual(json.loads(request.content), {
            "scope": "scope", "turnId": "turn", "callId": "call", "args": {"room": "客厅"},
        })

    async def test_ingress_optional_keys_and_actor_limit(self):
        args = {"scope": "scope", "event_id": "event", "shape": "plain", "addressed": True}
        await self.client.post_ingress(**args, text=None, actor_label="")
        request = self.requests[-1]
        self.assertEqual((request.method, request.url.path), ("POST", "/v1/ingress"))
        self.assertEqual(json.loads(request.content), {
            "scope": "scope", "eventId": "event", "shape": "plain", "addressed": True,
        })

        await self.client.post_ingress(**args, text="", actor_label="人" * 255 + "😀")
        body = json.loads(self.requests[-1].content)
        self.assertEqual(body["text"], "")
        self.assertEqual(body["actorLabel"], "人" * 255)

    async def test_context_sends_snapshot_and_split_by_default(self):
        await self.client.get_context(scope="scope", turn_id="turn")
        request = self.requests[-1]
        self.assertEqual((request.method, request.url.path), ("POST", "/v1/context"))
        self.assertEqual(json.loads(request.content), {
            "scope": "scope", "turnId": "turn", "mode": "snapshot", "layout": "split",
        })

    async def test_context_sends_snapshot_options_when_provided(self):
        options = {"recentWindowHours": 0, "maxRecentEvents": 20}
        await self.client.get_context(scope="scope", turn_id="turn", snapshot=options)
        self.assertEqual(json.loads(self.requests[-1].content), {
            "scope": "scope", "turnId": "turn", "mode": "snapshot", "layout": "split",
            "snapshot": options,
        })

    async def test_http_timeout_does_not_log_exception_or_request_body(self):
        self.responder.side_effect = httpx.ReadTimeout("fixture-credential 不应回显正文")
        self.assertIsNone(await self.client.post_ingress(
            scope="fixture-scope", event_id="fixture-event", shape="plain", addressed=True, text="不应回显正文",
        ))
        entry, = self.client.logs.snapshot()
        self.assertEqual(entry["msg"], "Sidecar 请求失败或超时")
        self.assertEqual(entry["meta"]["route"], "/v1/ingress")
        self.assertEqual(entry["meta"]["errorType"], "ReadTimeout")
        self.assertNotIn("fixture-credential", str(entry))
        self.assertNotIn("不应回显正文", str(entry))

    async def test_wall_clock_deadline_and_invalid_responses_degrade(self):
        async def pending(*args, **kwargs):
            await asyncio.Event().wait()

        with patch.object(self.client._http, "request", side_effect=pending):
            self.assertIsNone(await self.client.get_meta())
        for response in (httpx.Response(503), httpx.Response(200, content=b"not JSON"),
                         httpx.Response(200, json=[])):
            self.responder.return_value = response
            self.assertIsNone(await self.client.get_meta())


class FakeStar:
    def __init__(self, context):
        self.context = context
        self.kv_data = {}

    async def get_kv_data(self, key, default):
        return self.kv_data.get(key, default)

    async def put_kv_data(self, key, value):
        self.kv_data[key] = value


class FakeFunctionTool:
    def __class_getitem__(cls, _item):
        return cls

    def __init__(self, *, name, parameters, description, handler_module_path):
        self.name = name
        self.parameters = parameters
        self.description = description
        self.handler_module_path = handler_module_path
        self.handler = None
        self.active = True


class FakeToolSet:
    def __init__(self, tools=()):
        self.tools = list(tools)

    def remove_tool(self, name):
        self.tools = [tool for tool in self.tools if tool.name != name]

    def add_tool(self, tool):
        self.remove_tool(tool.name)
        self.tools.append(tool)


class FakeTextPart:
    def __init__(self, *, text):
        self.text = text
        self._no_save = False

    def mark_as_temp(self):
        self._no_save = True
        return self


class FakeEvent:
    def __init__(self, text="/状态", *, origin="qq:FriendMessage:31"):
        self.unified_msg_origin = origin
        self.message_obj = SimpleNamespace(message_id="m-1")
        self.is_at_or_wake_command = False
        self._text = text
        self._extra = {}
        self.stopped = False
        self.sent = []
        self.result = None

    def get_messages(self):
        return [SimpleNamespace(type="At", qq="qq_official"),
                SimpleNamespace(type="Plain", text=self._text)]

    def get_message_str(self):
        return self._text.lstrip("/")

    def get_platform_name(self):
        return "qq_official"

    def get_platform_id(self):
        return "qq"

    def is_private_chat(self):
        return True

    def get_self_id(self):
        return "qq_official"

    def get_sender_id(self):
        return "fixture-user"

    async def send(self, chain):
        self.sent.append(chain.text)

    def get_sender_name(self):
        return "测试用户"

    def get_extra(self, key):
        return self._extra.get(key)

    def set_extra(self, key, value):
        self._extra[key] = value

    def plain_result(self, text):
        return ("plain", text)

    def stop_event(self):
        self.stopped = True

    def is_stopped(self):
        return self.stopped

    def get_result(self):
        return self.result

    def clear_result(self):
        self.result = None

    def request_llm(self, *, prompt, conversation):
        return SimpleNamespace(prompt=prompt, conversation=conversation, extra_user_content_parts=[],
                               func_tool=None, system_prompt="原人设")


def _load_plugin():
    decorator = lambda *args, **kwargs: lambda function: function
    filters = ModuleType("astrbot.api.event.filter")
    filters.EventMessageType = SimpleNamespace(ALL="all")
    filters.event_message_type = filters.on_llm_request = filters.on_waiting_llm_request = decorator
    filters.on_decorating_result = filters.after_message_sent = decorator
    class FakeMessageChain:
        def message(self, text):
            self.text = text
            return self

    modules = {
        "astrbot": {},
        "astrbot.api": {"AstrBotConfig": dict, "FunctionTool": FakeFunctionTool, "logger": Mock()},
        "astrbot.api.event": {"AstrMessageEvent": FakeEvent, "MessageChain": FakeMessageChain, "filter": filters},
        "astrbot.api.event.filter": vars(filters),
        "astrbot.api.platform": {
            "AstrBotMessage": SimpleNamespace,
            "MessageMember": lambda sender: SimpleNamespace(user_id=sender),
            "At": lambda **kw: SimpleNamespace(type="At", **kw),
            "Plain": lambda text: SimpleNamespace(type="Plain", text=text),
            "Group": SimpleNamespace,
            "MessageType": SimpleNamespace(FRIEND_MESSAGE="FriendMessage", GROUP_MESSAGE="GroupMessage"),
        },
        "astrbot.api.provider": {"ProviderRequest": SimpleNamespace},
        "astrbot.api.star": {"Context": SimpleNamespace, "Star": FakeStar, "StarTools": SimpleNamespace()},
        "astrbot.core": {},
        "astrbot.core.star": {},
        "astrbot.core.star.session_llm_manager": {"SessionServiceManager": SimpleNamespace(
            should_process_llm_request=AsyncMock(return_value=True),
        )},
        "astrbot.core.star.session_plugin_manager": {"SessionPluginManager": SimpleNamespace(
            is_plugin_enabled_for_session=AsyncMock(return_value=True),
        )},
        "astrbot.core.agent": {},
        "astrbot.core.agent.message": {"TextPart": FakeTextPart},
        "astrbot.core.agent.run_context": {"ContextWrapper": FakeFunctionTool},
        "astrbot.core.agent.tool": {"ToolSet": FakeToolSet},
        "astrbot.core.astr_agent_context": {"AstrAgentContext": SimpleNamespace},
    }
    stubs = {}
    for name, attrs in modules.items():
        stubs[name] = ModuleType(name)
        stubs[name].__dict__.update(attrs)
    with patch.dict(sys.modules, stubs):
        return importlib.import_module("youabode_astrbot.main")


class PluginSetup:
    async def asyncSetUp(self):
        self.main = _load_plugin()
        self.manager = Mock()
        self.context = SimpleNamespace(
            add_llm_tools=Mock(), get_llm_tool_manager=lambda: self.manager, get_config=Mock(return_value={}),
        )
        self.meta = {
            "apiMajor": 1, "ready": True, "published": True,
            "features": {"cmd": True, "move": True}, "commands": [{"name": "/状态", "kind": "status"}],
            "toolSchema": {
                "name": MOVE_TOOL_NAME, "description": "移动",
                "parameters": {"$schema": "https://json-schema.org/draft/2020-12/schema",
                               "type": "object", "properties": {"room": {"type": "string"}}},
            },
        }
        self.client = Mock(spec=YouAbodeClient)
        self.client.get_meta.return_value = self.meta
        self.client.ready_l2_scopes.return_value = []
        self.config = {
            "api_token": "fixture-credential",
            "enabled": False,
            "enable_cmd": False,
            "enable_move": False,
            "enable_l2": False,
        }
        self.plugin = self.main.YouAbodePlugin(self.context, self.config)
        with patch.object(self.main, "YouAbodeClient", return_value=self.client):
            await self.plugin.initialize()
        self.addAsyncCleanup(self.plugin.terminate)

    def request(self, tools=()):
        return SimpleNamespace(
            system_prompt="原人设", extra_user_content_parts=[], func_tool=FakeToolSet(tools),
        )


class PluginTests(PluginSetup, unittest.IsolatedAsyncioTestCase):
    async def test_new_install_starts_managed_sidecar_and_stops_it_on_unload(self):
        from tempfile import TemporaryDirectory
        await self.plugin.terminate()
        self.plugin.config = {"base_url": "", "api_token": ""}
        self.meta["version"] = "0.2.0"
        managed = Mock(version="0.2.2", close=AsyncMock(),
                       start=AsyncMock(return_value=("http://127.0.0.1:40123", "fixture-credential")))
        with TemporaryDirectory() as tmpdir:
            with patch.object(self.main, "ManagedSidecar", return_value=managed), patch.object(
                self.main.StarTools, "get_data_dir", return_value=tmpdir, create=True,
            ) as data_dir, patch.object(self.main, "YouAbodeClient", return_value=self.client) as client_factory:
                await self.plugin.initialize()
            data_dir.assert_called_once_with("youabode_astrbot")
            managed.start.assert_awaited_once_with(tmpdir)
            client_factory.assert_called_once_with("http://127.0.0.1:40123", "fixture-credential", 500, logs=self.plugin.logs)
            self.assertEqual(self.plugin.logs.snapshot()[-1]["meta"]["version"], "0.2.2")
            await self.plugin.terminate()
            managed.close.assert_awaited_once()

    async def test_connection_reports_metadata_when_managed_version_is_unavailable_or_external(self):
        self.meta["version"] = "0.2.1"
        for mode, managed_version in (("managed", None), ("managed", "0.02.2"), ("external", "0.2.2")):
            with self.subTest(mode=mode, managed_version=managed_version):
                self.plugin.logs.host_mode = mode
                self.plugin._meta = None
                self.plugin._managed_sidecar = Mock(version=managed_version, close=AsyncMock())
                await self.plugin._ensure_meta(force=True)
                self.assertEqual(self.plugin.logs.snapshot()[-1]["meta"]["version"], "0.2.1")

    async def test_status_yields_before_stopping_event(self):
        self.client.post_ingress.return_value = {"decision": "reply", "replyText": "正在客厅阅读"}
        event = FakeEvent()
        self.assertEqual(event.get_message_str(), "状态")
        handler = self.plugin.intercept_status(event)
        self.assertEqual(await anext(handler), ("plain", "正在客厅阅读"))
        self.assertFalse(event.stopped)
        with self.assertRaises(StopAsyncIteration):
            await anext(handler)
        self.assertTrue(event.stopped)
        self.client.post_ingress.assert_awaited_once_with(
            scope="qq:FriendMessage:31", event_id="m-1", shape="plain",
            addressed=True, text="/状态", actor_label="测试用户",
        )

    async def test_command_fast_path_misses_without_any_http(self):
        self.client.get_meta.reset_mock()
        for text in ("状态", "/状态 extra", "普通聊天"):
            event = FakeEvent(text)
            self.assertEqual([result async for result in self.plugin.intercept_status(event)], [])
            self.assertFalse(event.stopped)
        self.client.post_ingress.assert_not_awaited()
        self.client.get_meta.assert_not_awaited()
        self.client.get_context.assert_not_awaited()

    async def test_status_passes_on_sidecar_failure_and_honors_suppress(self):
        for response, stops in ((None, False), ({"decision": "pass"}, False),
                                ({"decision": "suppress"}, True)):
            self.client.post_ingress.return_value = response
            event = FakeEvent()
            self.assertEqual([result async for result in self.plugin.intercept_status(event)], [])
            self.assertEqual(event.stopped, stops)

    async def test_snapshot_appends_temp_content_and_keeps_one_move_tool_per_turn(self):
        event = FakeEvent()
        other_tool = SimpleNamespace(name="other")
        req = self.request([other_tool, self.plugin._tool, self.plugin._tool])
        self.client.get_context.return_value = {"systemBlock": "全屋说明", "turnBlock": "当前状态"}
        await self.plugin.inject_house_context(event, req)
        await self.plugin.inject_house_context(event, req)

        self.assertEqual(req.system_prompt, "原人设\n\n全屋说明")
        self.assertEqual([part.text for part in req.extra_user_content_parts], ["当前状态"])
        self.assertIs(req.extra_user_content_parts[0]._no_save, True)
        self.assertEqual(req.func_tool.tools, [other_tool, self.plugin._tool])
        self.client.get_context.assert_awaited_once_with(
            scope="qq:FriendMessage:31", turn_id="m-1", mode="snapshot", layout="split",
        )

    async def test_snapshot_options_are_bounded_when_sidecar_advertises_support(self):
        self.client.get_meta.return_value = dict(self.meta, snapshotDefaults={})
        await self.plugin._ensure_meta(force=True)
        self.client.get_context.return_value = {"turnBlock": "当前状态"}
        for hours, events, expected in (
            (6, 4, (6, 4)), (-3, 100, (0, 20)), (99, -1, (24, 0)), (0, 0, (0, 0)),
            (True, False, (12, 8)), ("6", 3.5, (12, 8)), (None, None, (12, 8)),
        ):
            with self.subTest(hours=hours, events=events):
                self.config.update(snapshot_recent_window_hours=hours, snapshot_max_recent_events=events)
                self.client.get_context.reset_mock()
                await self.plugin.inject_house_context(FakeEvent(), self.request())
                self.client.get_context.assert_awaited_once_with(
                    scope="qq:FriendMessage:31", turn_id="m-1", mode="snapshot", layout="split",
                    snapshot={"recentWindowHours": expected[0], "maxRecentEvents": expected[1]},
                )

    async def test_snapshot_options_are_omitted_without_a_capability_object(self):
        self.config.update(snapshot_recent_window_hours=2, snapshot_max_recent_events=1)
        self.client.get_context.return_value = {"turnBlock": "当前状态"}
        for meta in (self.meta, dict(self.meta, snapshotDefaults=True)):
            self.client.get_meta.return_value = meta
            await self.plugin._ensure_meta(force=True)
            self.client.get_context.reset_mock()
            await self.plugin.inject_house_context(FakeEvent(), self.request())
            self.client.get_context.assert_awaited_once_with(
                scope="qq:FriendMessage:31", turn_id="m-1", mode="snapshot", layout="split",
            )

    def test_snapshot_config_schema_exposes_integer_defaults(self):
        schema = json.loads(Path(__file__).resolve().parents[1].joinpath("_conf_schema.json").read_text(encoding="utf-8"))
        for name, default in (("snapshot_recent_window_hours", 12), ("snapshot_max_recent_events", 8)):
            with self.subTest(name=name):
                self.assertEqual(schema[name]["type"], "int")
                self.assertEqual(schema[name]["default"], default)

    async def test_snapshot_strips_move_when_unpublished_or_context_times_out(self):
        self.client.get_context.return_value = None
        event = FakeEvent()
        tool = self.plugin._tool
        for published in (False, True):
            self.client.get_context.reset_mock()
            self.client.get_meta.return_value = dict(self.meta, published=published)
            await self.plugin._ensure_meta(force=True)
            req = self.request([tool])
            await self.plugin.inject_house_context(event, req)
            self.assertEqual(req.func_tool.tools, [])
            self.assertEqual(req.system_prompt, "原人设")
            self.assertEqual(req.extra_user_content_parts, [])
            self.assertFalse(event.stopped)
            self.assertEqual(self.client.get_context.await_count, int(published))

    async def test_hot_discovery_caches_outage_then_recovers_and_unregisters_move(self):
        with patch.object(self.main.time, "monotonic", new=Mock(return_value=100)) as clock:
            self.client.get_meta.return_value = None
            await self.plugin._ensure_meta(force=True)
            self.manager.remove_func.assert_called_once_with(MOVE_TOOL_NAME)
            self.client.get_meta.reset_mock()
            self.context.add_llm_tools.reset_mock()

            self.client.get_meta.return_value = self.meta
            clock.return_value = 104
            self.assertIsNone(await self.plugin._ensure_meta())
            self.client.get_meta.assert_not_awaited()
            clock.return_value = 105
            self.client.get_context.return_value = {"turnBlock": "当前状态"}
            req = self.request()
            req.func_tool = None
            await self.plugin.inject_house_context(FakeEvent(), req)
            self.context.add_llm_tools.assert_called_once_with(self.plugin._tool)
            self.assertEqual(req.func_tool.tools, [self.plugin._tool])
            clock.return_value = 134
            await self.plugin._ensure_meta()
            self.client.get_meta.assert_awaited_once()
            clock.return_value = 135
            self.client.get_meta.return_value = dict(self.meta, features={"move": False})
            await self.plugin._ensure_meta()
            self.assertIsNone(self.plugin._tool)
            self.assertEqual(self.manager.remove_func.call_count, 2)

    async def test_move_uses_scoped_ids_and_returns_feedback_or_graceful_failure(self):
        context = SimpleNamespace(
            context=SimpleNamespace(event=FakeEvent(origin="qq:GroupMessage:17")),
            messages=[{"role": "assistant", "tool_calls": [
                {"id": "real-call", "function": {"name": MOVE_TOOL_NAME}},
            ]}],
        )
        tool = self.plugin._tool
        self.assertIsNone(tool.handler)
        self.assertEqual(tool.handler_module_path, self.main.__name__)
        self.assertNotIn("$schema", tool.parameters)
        self.client.post_move.return_value = {"feedbackText": "已到客厅"}
        self.assertEqual(await tool.call(context, room="客厅"), "已到客厅")
        self.client.post_move.assert_awaited_once_with(
            scope="qq:GroupMessage:17", turn_id="m-1", call_id="real-call", args={"room": "客厅"},
        )
        self.client.post_move.return_value = None
        self.assertIn("暂时不可用", await tool.call(context, room="书房"))
        self.assertEqual(self.client.post_move.await_args.kwargs["call_id"], "m-1:move:1")
        self.assertIn("缺少会话", await tool.call(SimpleNamespace(context=None)))

    async def test_terminate_removes_tool_and_closes_client(self):
        await self.plugin.terminate()
        self.manager.remove_func.assert_called_once_with(MOVE_TOOL_NAME)
        self.client.aclose.assert_awaited_once_with()
        self.assertIsNone(self.plugin.client)
        self.assertIsNone(self.plugin._tool)
        self.assertIsNone(await self.plugin._ensure_meta())
