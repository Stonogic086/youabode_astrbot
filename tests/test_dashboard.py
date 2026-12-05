import importlib
import json
import sys
import unittest
from time import time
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
            self.module = importlib.import_module("astrbot_plugin_youabode.dashboard")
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
        self.assertEqual(self.context.register_web_api.call_count, 3)
        for username in (None, "api_key:fixture"):
            self.request.username = username
            self.assertEqual((await self.console("GET", "bootstrap")).code, 403)
            self.assertEqual((await self.dashboard.bundle()).code, 403)
        self.request.username = "fixture-dashboard"
        self.request.headers = {"sec-fetch-site": "cross-site"}
        self.assertEqual((await self.console("PUT", "draft", {})).code, 403)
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
