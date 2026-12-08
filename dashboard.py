import asyncio
import base64
from contextlib import aclosing
import json
import re
from time import time
from urllib.parse import urlsplit

import httpx
from astrbot.api.web import error_response, json_response, request, stream_response

from .log_buffer import AdapterLogBuffer
from .update_manager import SidecarUpdateManager, UpdateActionError


PREFIX = "/youabode_astrbot/house"
# Sidecar 允许 1 MiB 请求体，Bridge 外层需要容纳路径与页面会话标识。
BODY_LIMIT = 1024 * 1024 + 1024
CONSOLE_ROUTES = {
    "GET": frozenset({"bootstrap", "state", "draft", "templates", "export/l3", "logs", "logs/export-data", "settings"}),
    "POST": frozenset({"auth/verify", "draft/preview-publish", "publish"}),
    "PUT": frozenset({"draft", "schedule", "baked-prompts", "agent-profile", "logs/debug", "settings"}),
    "DELETE": frozenset({"draft"}),
}


class HouseDashboard:
    """在 AstrBot 登录态内提供控制台，保留 Sidecar 自己的解锁校验。"""

    def __init__(
        self,
        context,
        base_url: httpx.URL | None = None,
        *,
        logs: AdapterLogBuffer | None = None,
        updater: SidecarUpdateManager | None = None,
    ):
        self._origin = base_url.copy_with(path="/") if base_url is not None else None
        self.logs = logs if logs is not None else AdapterLogBuffer()
        self._updater = updater
        self._http = httpx.AsyncClient(timeout=httpx.Timeout(25, connect=3), trust_env=False)
        self._sessions: dict[tuple[str, str], str] = {}
        context.register_web_api(f"{PREFIX}/bundle", self.bundle, ["GET"], "加载筑由控制台")
        context.register_web_api(f"{PREFIX}/request", self.console_request, ["POST"], "访问筑由控制台")
        context.register_web_api(f"{PREFIX}/events", self.events, ["GET"], "订阅房屋动态")
        context.register_web_api(f"{PREFIX}/adapter-logs", self.adapter_logs, ["GET"], "日志")
        context.register_web_api(f"{PREFIX}/update", self.update_status, ["GET"], "更新状态")
        context.register_web_api(f"{PREFIX}/update-action", self.update_action, ["POST"], "执行更新操作")

    def bind_updater(self, updater: SidecarUpdateManager | None) -> None:
        self._updater = updater

    def connect(self, url: httpx.URL) -> None:
        self._origin = url.copy_with(path="/")

    def disconnect(self) -> None:
        self._origin = None
        self._sessions.clear()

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

    @staticmethod
    def _same_origin() -> bool:
        site = request.headers.get("sec-fetch-site")
        if site == "same-origin":
            return True
        if site not in (None, "none"):
            return False
        origin = request.headers.get("origin")
        if origin is None:
            return True
        try:
            parsed = urlsplit(origin)
        except ValueError:
            return False
        return parsed.scheme in ("http", "https") and parsed.netloc == request.headers.get("host")

    async def adapter_logs(self):
        if not self._dashboard_user() or not self._same_origin():
            return error_response("请从 AstrBot 管理面板访问房屋", status_code=403)
        return json_response(self.logs.dashboard_snapshot())

    async def update_status(self):
        if not self._dashboard_user() or not self._same_origin():
            return error_response("请从 AstrBot 管理面板访问房屋", status_code=403)
        if self._updater is None:
            return json_response({"contractVersion": 1, "mode": "external"})
        return json_response(self._updater.get_status())

    async def update_action(self):
        if not self._dashboard_user() or not self._same_origin():
            return error_response("请从 AstrBot 管理面板访问房屋", status_code=403)
        if (request.content_type or "").split(";", 1)[0].strip().lower() != "application/json":
            return error_response("更新请求格式不正确", status_code=400)
        size = request.headers.get("content-length", "")
        if size and (not size.isascii() or not size.isdecimal() or len(size) > 5 or int(size) > 4096):
            return error_response("更新请求过大", status_code=413)
        if len(await request.body()) > 4096:
            return error_response("更新请求过大", status_code=413)
        try:
            payload = await request.json()
        except (ValueError, RecursionError):
            return error_response("更新请求格式不正确", status_code=400)
        if not isinstance(payload, dict):
            return error_response("更新请求格式不正确", status_code=400)
        if self._updater is None:
            return error_response("当前模式不支持内置更新", status_code=400)
        action = payload.get("action")
        request_id = payload.get("requestId")
        candidate_id = payload.get("candidateId")
        valid_id = lambda v: isinstance(v, str) and 1 <= len(v) <= 128
        try:
            if action == "check":
                if not valid_id(request_id):
                    return error_response("缺少有效的请求标识", status_code=400)
                return json_response(await self._updater.start_check(request_id=request_id))
            if action == "apply":
                if not valid_id(candidate_id) or not valid_id(request_id):
                    return error_response("缺少有效的候选或请求标识", status_code=400)
                return json_response(await self._updater.start_apply(candidate_id=candidate_id, request_id=request_id))
            if action == "dismiss":
                if not valid_id(candidate_id):
                    return error_response("缺少有效的候选标识", status_code=400)
                await self._updater.dismiss(candidate_id=candidate_id)
                return json_response({"ok": True})
            if action == "ignore":
                if not valid_id(candidate_id):
                    return error_response("缺少有效的候选标识", status_code=400)
                await self._updater.ignore_version(candidate_id=candidate_id)
                return json_response({"ok": True})
            if action == "recover":
                if not valid_id(request_id):
                    return error_response("缺少有效的请求标识", status_code=400)
                return json_response(await self._updater.start_recover(request_id=request_id))
        except UpdateActionError as exc:
            return error_response(exc.message, status_code=exc.status_code)
        return error_response("不支持此更新操作", status_code=400)

    async def _send(self, method, path, *, key=None, body=None, stream=False):
        if self._origin is None:
            return None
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
        if not self._dashboard_user() or not self._same_origin():
            return error_response("请先登录 AstrBot 管理面板", status_code=403)
        response = await self._send("GET", "/app.js")
        if response is not None and response.status_code == 200 and "javascript" in response.headers.get("content-type", ""):
            return json_response({"source": response.text})
        # Sidecar 离线时优先回退至本地已校验包内的控制台前端，保证「日志与更新」恢复入口可用。
        local_source = self._updater.local_bundle_source() if self._updater is not None else None
        if local_source:
            return json_response({"source": local_source})
        self.logs.record("bridge_failed", route="/app.js", status=502)
        return error_response("无法加载筑由控制台资源", status_code=502)

    def _sync_debug(self, route: str, body: object) -> None:
        if route == "logs/debug" and isinstance(body, dict):
            debug = body
        elif route == "logs" and isinstance(body, dict):
            debug = body.get("debug")
        else:
            return
        if isinstance(debug, dict) and type(debug.get("enabled")) is bool:
            expires_at = debug.get("expiresAt")
            self.logs.set_debug(debug["enabled"], expires_at if type(expires_at) is int else None)

    async def console_request(self):
        user = self._dashboard_user()
        if not user or not self._same_origin():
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
            self.logs.record("bridge_failed", route=f"/api/house/{route}", status=502)
            return json_response({"httpStatus": 502, "body": {"message": "房屋服务暂时不可用"}})
        status = response.status_code
        if status == 502:
            self.logs.record("bridge_failed", route=f"/api/house/{route}", status=status)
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
            data = response.json()
        except ValueError:
            if status != 502:
                self.logs.record("bridge_failed", route=f"/api/house/{route}", status=502)
            return json_response({"httpStatus": 502, "body": {"message": "房屋服务响应格式不正确"}})
        if status == 200:
            self._sync_debug(route, data)
        return json_response({"httpStatus": status, "body": data})

    async def events(self):
        user, session = self._dashboard_user(), request.query.get("session", "")
        if not user or not self._same_origin() or not re.fullmatch(r"[0-9a-f]{32}", session):
            return error_response("请从 AstrBot 管理面板访问房屋", status_code=403)
        response = None
        if request.query.get("adapterOnly") != "1":
            response = await self._send("GET", "/api/house/events", key=(user, session), stream=True)
            if response is None or response.status_code != 200 or not response.headers.get("content-type", "").startswith("text/event-stream"):
                if response is not None:
                    await response.aclose()
                self.logs.record("bridge_failed", route="/api/house/events", status=502)
                return error_response("房屋动态暂时不可用", status_code=502)
        return stream_response(self._relay(response), headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"})

    def _sync_debug_from_frame(self, frame: bytes) -> None:
        data = b"\n".join(line[5:].removeprefix(b" ") for line in frame.split(b"\n") if line.startswith(b"data:"))
        try:
            entry = json.loads(data)
        except (ValueError, RecursionError):
            return
        if isinstance(entry, dict) and entry.get("module") == "console":
            meta = entry.get("meta")
            if isinstance(meta, dict) and type(meta.get("enabled")) is bool and not meta["enabled"]:
                self.logs.set_debug(False)

    async def _relay(self, response):
        upstream = _frames(response) if response is not None else None
        updater = self._updater
        async with self.logs.subscribe() as queue:
            if updater is not None:
                async with updater.subscribe() as update_queue:
                    async with aclosing(self._relay_loop(upstream, queue, update_queue, response)) as stream:
                        async for frame in stream:
                            yield frame
            else:
                async with aclosing(self._relay_loop(upstream, queue, None, response)) as stream:
                    async for frame in stream:
                        yield frame

    async def _relay_loop(self, upstream, queue, update_queue, response):
        adapter = asyncio.create_task(queue.get())
        update_task = asyncio.create_task(update_queue.get()) if update_queue is not None else None
        core = asyncio.create_task(anext(upstream, None)) if upstream is not None else None
        try:
            if upstream is None:
                yield b": connected\n\n"
            while True:
                active = [t for t in (adapter, update_task, core) if t is not None]
                done, _ = await asyncio.wait(active, timeout=15, return_when=asyncio.FIRST_COMPLETED)
                if not done:
                    yield b": heartbeat\n\n"
                if adapter in done:
                    data = json.dumps(adapter.result(), ensure_ascii=False, separators=(",", ":"))
                    adapter = asyncio.create_task(queue.get())
                    yield f"event: adapter_log\ndata: {data}\n\n".encode()
                if update_task is not None and update_task in done:
                    update_task.result()
                    update_task = asyncio.create_task(update_queue.get())
                    yield b"event: sidecar_update\ndata: {}\n\n"
                if core is not None and core in done:
                    frame = core.result()
                    if frame is None:
                        # AstrBot 4.29.1 的页面桥接不会把正常结束转给 onClose。
                        yield b"\n\nevent: youabode.disconnect\ndata: {}\n\n"
                        return
                    core = asyncio.create_task(anext(upstream, None))
                    if frame.startswith(b"event: log\n"):
                        self._sync_debug_from_frame(frame)
                    yield frame
        finally:
            for task in (adapter, update_task, core):
                if task is not None:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
            if response is not None:
                await response.aclose()


async def _frames(response):
    # 按完整 SSE 帧转发，避免在上游分块边界把一条事件拆开。
    lines = []
    try:
        async for line in response.aiter_lines():
            if line:
                lines.append(line)
            elif lines:
                yield ("\n".join(lines) + "\n\n").encode()
                lines.clear()
    except httpx.HTTPError:
        pass
