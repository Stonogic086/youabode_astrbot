import base64
import re
from time import time

import httpx
from astrbot.api.web import error_response, json_response, request, stream_response


PREFIX = "/astrbot_plugin_youabode/house"
# Sidecar 允许 1 MiB 请求体，Bridge 外层需要容纳路径与页面会话标识。
BODY_LIMIT = 1024 * 1024 + 1024
CONSOLE_ROUTES = {
    "GET": frozenset({"bootstrap", "state", "draft", "templates", "export/l3"}),
    "POST": frozenset({"auth/verify", "draft/preview-publish", "publish"}),
    "PUT": frozenset({"draft", "schedule", "baked-prompts", "agent-profile"}),
    "DELETE": frozenset({"draft"}),
}


class HouseDashboard:
    """在 AstrBot 登录态内提供控制台，保留 Sidecar 自己的解锁校验。"""

    def __init__(self, context, base_url: httpx.URL):
        self._origin = base_url.copy_with(path="/")
        self._http = httpx.AsyncClient(timeout=httpx.Timeout(25, connect=3), trust_env=False)
        self._sessions: dict[tuple[str, str], str] = {}
        context.register_web_api(f"{PREFIX}/bundle", self.bundle, ["GET"], "加载筑由控制台")
        context.register_web_api(f"{PREFIX}/request", self.console_request, ["POST"], "访问筑由控制台")
        context.register_web_api(f"{PREFIX}/events", self.events, ["GET"], "订阅房屋动态")

    async def close(self) -> None:
        self._sessions.clear()
        await self._http.aclose()

    @staticmethod
    def _dashboard_user() -> str | None:
        # AstrBot 的插件路由也可用 Open API Key 访问，房屋控制台仅接受 WebUI 登录。
        name = request.username
        if name and not name.startswith("api_key:"):
            return name
        return None

    async def _send(self, method, path, *, key=None, body=None, stream=False):
        headers = {}
        if body is not None:
            headers["Content-Type"] = "application/json"
        if key and (cookie := self._sessions.get(key)):
            if int(cookie.split(".", 1)[0]) > time():
                headers["Cookie"] = f"house_session={cookie}"
            else:
                self._sessions.pop(key, None)
        # 构造独立请求，禁止 HTTP 客户端的共享 Cookie 影响其他浏览器会话。
        upstream = httpx.Request(method, self._origin.copy_with(path=path), headers=headers, json=body)
        try:
            return await self._http.send(upstream, stream=stream, follow_redirects=False)
        except (httpx.HTTPError, RuntimeError):
            return None
        finally:
            self._http.cookies.clear()

    async def bundle(self):
        if not self._dashboard_user():
            return error_response("请先登录 AstrBot 管理面板", status_code=403)
        response = await self._send("GET", "/app.js")
        if response is None or response.status_code != 200 or "javascript" not in response.headers.get("content-type", ""):
            return error_response("无法加载筑由控制台资源", status_code=502)
        return json_response({"source": response.text})

    async def console_request(self):
        user = self._dashboard_user()
        if not user or request.headers.get("sec-fetch-site") == "cross-site":
            return error_response("请从 AstrBot 管理面板访问房屋", status_code=403)
        if (request.content_type or "").split(";", 1)[0].strip().lower() != "application/json":
            return error_response("房屋控制台请求格式不正确", status_code=400)
        size = request.headers.get("content-length", "")
        if size and (not size.isascii() or not size.isdecimal() or len(size) > 7 or int(size) > BODY_LIMIT):
            return error_response("房屋控制台请求过大", status_code=413)
        if len(await request.body()) > BODY_LIMIT:
            return error_response("房屋控制台请求过大", status_code=413)
        payload = await request.json()
        if not isinstance(payload, dict):
            return error_response("房屋控制台请求格式不正确", status_code=400)
        method, route, session = (payload.get(name) for name in ("method", "route", "session"))
        if (
            not isinstance(method, str) or not isinstance(route, str)
            or route not in CONSOLE_ROUTES.get(method, ())
            or not isinstance(session, str) or not re.fullmatch(r"[0-9a-f]{32}", session)
        ):
            return error_response("不支持此房屋控制台操作", status_code=400)
        key = (user, session)
        body = payload.get("body")
        if method in ("POST", "PUT") and not isinstance(body, dict):
            return error_response("房屋控制台请求格式不正确", status_code=400)
        response = await self._send(
            method, f"/api/house/{route}", key=key, body=body if method in ("POST", "PUT") else None,
        )
        if response is None or response.is_redirect:
            return json_response({"httpStatus": 502, "body": {"message": "房屋服务暂时不可用"}})
        status = response.status_code
        if status == 401:
            self._sessions.pop(key, None)
        if route == "auth/verify" and status == 204:
            cookie = response.cookies.get("house_session")
            if cookie and re.fullmatch(r"\d{1,12}\.[0-9a-f]{32}\.[0-9a-f]{64}", cookie):
                self._sessions.pop(key, None)
                self._sessions[key] = cookie
                if len(self._sessions) > 128:
                    self._sessions.pop(next(iter(self._sessions)))
        if status == 204:
            return json_response({"httpStatus": status})
        if route == "export/l3" and status == 200 and response.headers.get("content-type") == "image/png":
            return json_response({"httpStatus": status, "png": base64.b64encode(response.content).decode("ascii")})
        try:
            return json_response({"httpStatus": status, "body": response.json()})
        except ValueError:
            return json_response({"httpStatus": 502, "body": {"message": "房屋服务响应格式不正确"}})

    async def events(self):
        user, session = self._dashboard_user(), request.query.get("session", "")
        if not user or not re.fullmatch(r"[0-9a-f]{32}", session):
            return error_response("请从 AstrBot 管理面板访问房屋", status_code=403)
        response = await self._send("GET", "/api/house/events", key=(user, session), stream=True)
        if response is None:
            return error_response("房屋动态暂时不可用", status_code=502)
        if response.status_code != 200 or not response.headers.get("content-type", "").startswith("text/event-stream"):
            await response.aclose()
            return error_response("房屋动态暂时不可用", status_code=502)

        async def relay():
            try:
                async for chunk in response.aiter_bytes():
                    yield chunk
            except httpx.HTTPError:
                pass
            finally:
                await response.aclose()
            # v4.29.1 的页面桥接不会把流正常结束转给 onClose。
            yield b"\n\nevent: youabode.disconnect\ndata: {}\n\n"

        return stream_response(relay(), headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"})
