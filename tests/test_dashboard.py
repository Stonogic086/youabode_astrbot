import asyncio
import importlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import unittest
from time import time, time_ns
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import httpx

from test_plugin import _load_plugin


class DashboardTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        _load_plugin()
        web = ModuleType("astrbot.api.web")
        web.request = SimpleNamespace()
        web.json_response = lambda data: SimpleNamespace(code=200, data=data)
        web.error_response = lambda message, *, status_code: SimpleNamespace(code=status_code, data=message)
        web.stream_response = lambda stream, *, headers: SimpleNamespace(stream=stream, headers=headers)
        with patch.dict(sys.modules, {"astrbot.api.web": web}):
            self.module = importlib.import_module("youabode_astrbot.dashboard")
        self.context = SimpleNamespace(register_web_api=Mock())
        self.dashboard = self.module.HouseDashboard(self.context, httpx.URL("http://sidecar.invalid/"))
        await self.dashboard._http.aclose()
        self.upstream = Mock(return_value=httpx.Response(200, json={"data": "房屋"}))
        self.dashboard._http = httpx.AsyncClient(transport=httpx.MockTransport(self.upstream))
        self.addAsyncCleanup(self.dashboard.close)
        self.request = self.module.request
        self.request.username = "fixture-dashboard"
        self.request.headers = {}
        self.request.content_type = "application/json"
        self.session = "a" * 32

    async def console(self, method, route, body=None, session=None):
        payload = {"method": method, "route": route, "body": body, "session": session or self.session}
        self.request.body = AsyncMock(return_value=json.dumps(payload).encode())
        self.request.json = AsyncMock(return_value=payload)
        return await self.dashboard.console_request()

    async def test_dashboard_routes_reject_openapi_keys_and_other_sidecar_paths(self):
        self.assertEqual([call.args[0] for call in self.context.register_web_api.call_args_list], [
            "/youabode_astrbot/house/bundle", "/youabode_astrbot/house/request",
            "/youabode_astrbot/house/events", "/youabode_astrbot/house/adapter-logs",
            "/youabode_astrbot/house/update", "/youabode_astrbot/house/update-action",
        ])
        for username in (None, "api_key:fixture"):
            self.request.username = username
            self.assertEqual((await self.console("GET", "bootstrap")).code, 403)
            self.assertEqual((await self.dashboard.bundle()).code, 403)
            self.assertEqual((await self.dashboard.adapter_logs()).code, 403)
            self.assertEqual((await self.dashboard.update_status()).code, 403)
            self.assertEqual((await self.dashboard.update_action()).code, 403)
        self.request.username = "fixture-dashboard"
        self.request.headers = {"sec-fetch-site": "cross-site"}
        self.assertEqual((await self.console("PUT", "draft", {})).code, 403)
        self.assertEqual((await self.dashboard.adapter_logs()).code, 403)
        self.assertEqual((await self.dashboard.update_status()).code, 403)
        self.assertEqual((await self.dashboard.update_action()).code, 403)
        self.request.headers = {"origin": "https://other.invalid", "host": "dashboard.invalid"}
        self.assertEqual((await self.dashboard.adapter_logs()).code, 403)
        self.assertEqual((await self.dashboard.update_status()).code, 403)
        self.request.headers = {}
        for method, route in (("GET", "publish"), ("GET", "../v1/meta"), ("POST", "//sidecar.invalid")):
            self.assertEqual((await self.console(method, route)).code, 400)
        self.upstream.assert_not_called()

    async def test_cookie_stays_with_the_unlocking_page_and_upstream_status_is_preserved(self):
        cookie = f"{int(time()) + 600}.{'c' * 32}.{'d' * 64}"
        self.upstream.side_effect = [
            httpx.Response(204, headers={"Set-Cookie": f"house_session={cookie}; Path=/; HttpOnly"}),
            httpx.Response(409, json={"code": "conflict", "latest": {}}),
            httpx.Response(401, json={"code": "unauthorized"}),
        ]
        self.assertEqual((await self.console("POST", "auth/verify", {"passcode": "测试口令"})).data, {"httpStatus": 204})
        saved = await self.console("PUT", "draft", {"blueprint": {}})
        self.assertEqual(saved.data, {"httpStatus": 409, "body": {"code": "conflict", "latest": {}}})
        other = await self.console("GET", "bootstrap", session="b" * 32)
        self.assertEqual(other.data["httpStatus"], 401)
        verify, write, read = (call.args[0] for call in self.upstream.call_args_list)
        self.assertEqual(verify.url.path, "/api/house/auth/verify")
        self.assertEqual(write.headers.get("cookie"), f"house_session={cookie}")
        self.assertIsNone(read.headers.get("cookie"))
        self.assertTrue(all("authorization" not in req.headers for req in (verify, write, read)))

    async def test_bundle_and_house_events_use_fixed_routes(self):
        self.upstream.side_effect = [
            httpx.Response(200, headers={"Content-Type": "text/javascript"}, text="export const fixture = 1"),
            httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=b"event: test\ndata: {}\n\n"),
        ]
        self.assertEqual((await self.dashboard.bundle()).data, {"source": "export const fixture = 1"})
        self.request.query = {"session": self.session}
        result = await self.dashboard.events()
        self.assertEqual(
            b"".join([chunk async for chunk in result.stream]),
            b"event: test\ndata: {}\n\n\n\nevent: youabode.disconnect\ndata: {}\n\n",
        )
        self.assertEqual(
            [call.args[0].url.path for call in self.upstream.call_args_list], ["/app.js", "/api/house/events"],
        )

    async def test_adapter_logs_and_stream_work_without_the_core(self):
        self.dashboard._origin = None
        self.dashboard.logs.host_mode = "managed"
        self.dashboard.logs.record("configuration", reason="invalid_configuration")
        data = (await self.dashboard.adapter_logs()).data
        self.assertEqual((data["adapterName"], data["adapterVersion"], data["hostMode"]),
                         ("youabode_astrbot", "0.1.4", "managed"))
        self.assertEqual(data["entries"][0]["msg"], "筑由插件配置或环境异常")
        self.request.query = {"session": self.session, "adapterOnly": "1"}
        result = await self.dashboard.events()
        try:
            self.assertEqual(await anext(result.stream), b": connected\n\n")
            self.dashboard.logs.record("bridge_failed", route="/app.js", status=502)
            frame = (await asyncio.wait_for(anext(result.stream), timeout=1)).decode()
            self.assertTrue(frame.startswith("event: adapter_log\n"))
            self.assertEqual(json.loads(frame.split("data: ")[1])["msg"], "控制台桥接请求失败")
        finally:
            await result.stream.aclose()
        self.assertEqual(len(self.dashboard.logs._subscribers), 0)
        self.upstream.assert_not_called()

    async def test_proxy_supports_all_diagnostic_routes_and_logs_502(self):
        self.upstream.side_effect = [
            httpx.Response(200, json={"entries": []}),
            httpx.Response(200, json={"enabled": True}),
            httpx.Response(502, json={"code": "gateway"}),
        ]
        self.assertEqual((await self.console("GET", "logs")).data["body"], {"entries": []})
        self.assertEqual((await self.console("PUT", "logs/debug", {"enabled": True})).data["httpStatus"], 200)
        self.assertEqual((await self.console("GET", "logs/export-data")).data["httpStatus"], 502)
        entry, = self.dashboard.logs.snapshot()
        self.assertEqual(entry["meta"], {"route": "/api/house/logs/export-data", "status": 502})

    async def test_put_logs_debug_syncs_adapter_debug_state(self):
        enabled = {"enabled": True, "expiresAt": time_ns() // 1_000_000 + 60_000}
        disabled = {"enabled": False, "expiresAt": None}
        self.upstream.side_effect = [httpx.Response(200, json=body) for body in (enabled, disabled)]

        self.assertFalse(self.dashboard.logs.debug_enabled)
        result = await self.console("PUT", "logs/debug", {"enabled": True})
        self.assertEqual(result.data, {"httpStatus": 200, "body": enabled})
        self.assertTrue(self.dashboard.logs.debug_enabled)
        result = await self.console("PUT", "logs/debug", {"enabled": False})
        self.assertEqual(result.data, {"httpStatus": 200, "body": disabled})
        self.assertFalse(self.dashboard.logs.debug_enabled)

    async def test_get_logs_syncs_adapter_debug_state(self):
        body = {"entries": [], "debug": {"enabled": True, "expiresAt": time_ns() // 1_000_000 + 60_000}}
        self.upstream.return_value = httpx.Response(200, json=body)

        self.assertFalse(self.dashboard.logs.debug_enabled)
        result = await self.console("GET", "logs")
        self.assertEqual(result.data, {"httpStatus": 200, "body": body})
        self.assertTrue(self.dashboard.logs.debug_enabled)

    async def test_relay_forwards_frames_and_disables_debug_on_console_expiration(self):
        malformed = b"event: log\ndata: {\n\n"
        numeric_flag = b'event: log\ndata: {"module":"console","meta":{"enabled":0}}\n\n'
        expired = b'event: log\ndata: {"module":"console","meta":{"enabled":false,"reason":"expired"}}\n\n'
        enabled = b'event: log\ndata: {"module":"console","meta":{"enabled":true}}\n\n'
        self.upstream.return_value = httpx.Response(
            200, headers={"Content-Type": "text/event-stream"}, content=malformed + numeric_flag + expired + enabled,
        )
        self.dashboard.logs.set_debug(True)
        self.request.query = {"session": self.session}
        result = await self.dashboard.events()
        try:
            for frame, debug_enabled in ((malformed, True), (numeric_flag, True), (expired, False), (enabled, False)):
                self.assertEqual(await asyncio.wait_for(anext(result.stream), timeout=1), frame)
                self.assertIs(self.dashboard.logs.debug_enabled, debug_enabled)
        finally:
            await result.stream.aclose()
        self.assertEqual(len(self.dashboard.logs._subscribers), 0)

    async def test_proxies_settings_read_and_write_to_the_same_endpoint(self):
        settings = {"commands": {"status": "/看看", "wake": "/叫醒"}}
        self.upstream.side_effect = [httpx.Response(200, json=settings), httpx.Response(200, json=settings)]
        self.assertEqual((await self.console("GET", "settings")).data, {"httpStatus": 200, "body": settings})
        self.assertEqual((await self.console("PUT", "settings", settings)).data, {"httpStatus": 200, "body": settings})
        read, write = (call.args[0] for call in self.upstream.call_args_list)
        self.assertEqual(read.url.path, "/api/house/settings")
        self.assertEqual(write.url.path, "/api/house/settings")
        self.assertEqual(json.loads(write.content), settings)

    async def test_adapter_events_do_not_split_core_frames(self):
        partial_sent = asyncio.Event()
        release = asyncio.Event()

        class SplitFrames(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b"event: log\n"
                partial_sent.set()
                await release.wait()
                yield b"data: {}\n\n"

        self.upstream.return_value = httpx.Response(
            200, headers={"Content-Type": "text/event-stream"}, stream=SplitFrames(),
        )
        self.request.query = {"session": self.session}
        result = await self.dashboard.events()
        first = asyncio.create_task(anext(result.stream))
        try:
            await asyncio.wait_for(partial_sent.wait(), timeout=1)
            self.dashboard.logs.record("configuration", reason="test")
            self.assertTrue((await asyncio.wait_for(first, timeout=1)).startswith(b"event: adapter_log\n"))
            release.set()
            self.assertEqual(await asyncio.wait_for(anext(result.stream), timeout=1), b"event: log\ndata: {}\n\n")
        finally:
            if not first.done():
                first.cancel()
                await asyncio.gather(first, return_exceptions=True)
            await result.stream.aclose()

    @unittest.skipUnless(shutil.which("node"), "需要 Node.js 验证侧栏静态脚本")
    def test_bundle_failure_leaves_a_working_offline_download(self):
        script = r"""
import assert from 'node:assert/strict'
const status = { textContent: '' }
let button, clicked, blob
const root = { querySelector() { return status }, append(element) { button = element } }
globalThis.document = {
  getElementById() { return root },
  createElement(tag) {
    if (tag === 'a') return { click() { clicked = this.download } }
    return { addEventListener(type, listener) { this.listener = listener } }
  },
}
globalThis.window = { AstrBotPluginView: {
  async ready() {},
  async apiGet(route) {
    if (route === 'house/bundle') throw new Error('offline')
    assert.equal(route, 'house/adapter-logs')
    return { adapterName: 'youabode_astrbot', adapterVersion: '0.1.1',
      hostMode: 'managed', entries: [{ ts: 0, level: 'warn', source: 'adapter',
        module: 'dashboard', msg: '控制台桥接请求失败' }] }
  },
} }
URL.createObjectURL = value => (blob = value, 'blob:fixture')
URL.revokeObjectURL = () => {}
await import('./pages/house/bridge.js')
await new Promise(resolve => setImmediate(resolve))
assert.equal(button.textContent, '下载诊断日志')
await button.listener()
assert.match(clicked, /^youabode-diag-\d{8}-\d{6}\.log$/)
assert.match(await blob.text(), /主仓版本: 离线不可达/)
assert.match(await blob.text(), /\[adapter\/dashboard\] 控制台桥接请求失败/)
assert.equal(status.textContent, '诊断日志已下载')
"""
        subprocess.run([shutil.which("node"), "--input-type=module", "-e", script],
                       cwd=Path(__file__).resolve().parents[1], check=True, timeout=5, capture_output=True)

    async def test_bundle_falls_back_to_local_package_and_update_routes_work(self):
        from youabode_astrbot.update_manager import SidecarUpdateManager
        updater = SidecarUpdateManager(mode="managed", logs=self.dashboard.logs)
        updater.local_bundle_source = Mock(return_value="export function mountHouseConsole() {}")
        updater.get_status = Mock(return_value={"contractVersion": 1, "mode": "managed", "service": "offline"})
        updater.start_check = AsyncMock(return_value={"operationId": "op-1"})
        updater.dismiss = AsyncMock()
        self.dashboard.bind_updater(updater)
        self.dashboard.disconnect()

        bundle = await self.dashboard.bundle()
        self.assertEqual(bundle.data, {"source": "export function mountHouseConsole() {}"})
        self.assertEqual((await self.dashboard.update_status()).data["mode"], "managed")

        payload = {"action": "check", "requestId": "req-1"}
        self.request.body = AsyncMock(return_value=json.dumps(payload).encode())
        self.request.json = AsyncMock(return_value=payload)
        self.assertEqual((await self.dashboard.update_action()).data, {"operationId": "op-1"})

        # SSE 在 adapterOnly 模式下也能转发 sidecar_update 通知
        self.request.query = {"session": self.session, "adapterOnly": "1"}
        result = await self.dashboard.events()
        try:
            self.assertEqual(await anext(result.stream), b": connected\n\n")
            updater._notify()
            frame = (await asyncio.wait_for(anext(result.stream), timeout=1)).decode()
            self.assertEqual(frame, "event: sidecar_update\ndata: {}\n\n")
        finally:
            await result.stream.aclose()
        # 验证 aclosing 同步清理了订阅队列。
        self.assertEqual(len(self.dashboard.logs._subscribers), 0)
        self.assertEqual(len(updater._subscribers), 0)
