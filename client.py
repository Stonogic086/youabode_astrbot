import asyncio
import logging
from typing import Any

import httpx

logger = logging.getLogger(__name__)


class YouAbodeClient:
    def __init__(self, base_url: str, api_token: str, timeout_ms: int = 500):
        self._timeout = max(0.05, float(timeout_ms) / 1000.0)
        self._http = httpx.AsyncClient(
            base_url=base_url,
            headers={"Authorization": f"Bearer {api_token}"},
            timeout=httpx.Timeout(self._timeout, connect=self._timeout),
            trust_env=False,
        )

    async def _request(self, method: str, route: str, **kwargs) -> dict[str, Any] | None:
        try:
            response = await asyncio.wait_for(
                self._http.request(method, route, **kwargs), timeout=self._timeout
            )
            if response.status_code != 200:
                logger.debug("筑由 %s 返回 HTTP %d", route, response.status_code)
                return None
            data = response.json()
        except (httpx.HTTPError, httpx.InvalidURL, TimeoutError, ValueError, RuntimeError):
            logger.debug("筑由 %s 请求失败", route)
            return None
        if not isinstance(data, dict):
            logger.debug("筑由 %s 返回的 JSON 不是对象", route)
            return None
        return data

    async def get_meta(self) -> dict[str, Any] | None:
        meta = await self._request("GET", "/v1/meta")
        if meta and type(meta.get("apiMajor")) is int and meta["apiMajor"] == 1:
            if meta.get("ready") is True:
                return meta
        return None

    async def post_ingress(
        self, *, scope: str, event_id: str, shape: str, addressed: bool,
        text: str | None = None, actor_label: str | None = None,
    ) -> dict[str, Any] | None:
        body = {"scope": scope, "eventId": event_id, "shape": shape, "addressed": addressed}
        if text is not None:
            body["text"] = text
        if actor_label:
            # Zod 按 UTF-16 码元校验长度，截断时保留完整字符。
            body["actorLabel"] = actor_label[:256].encode("utf-16-le", errors="surrogatepass")[:512].decode(
                "utf-16-le", errors="ignore"
            )
        return await self._request("POST", "/v1/ingress", json=body)

    async def get_context(
        self, *, scope: str, turn_id: str, mode: str = "snapshot", layout: str = "split",
        snapshot: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        body = {"scope": scope, "turnId": turn_id, "mode": mode, "layout": layout}
        if snapshot is not None:
            body["snapshot"] = snapshot
        return await self._request("POST", "/v1/context", json=body)

    async def post_move(
        self, *, scope: str, turn_id: str, call_id: str, args: dict[str, Any],
    ) -> dict[str, Any] | None:
        clean_args = {
            key: value for key, value in args.items()
            if key in ("room", "anchor", "activity") and isinstance(value, str)
        }
        body = {"scope": scope, "turnId": turn_id, "callId": call_id, "args": clean_args}
        return await self._request("POST", "/v1/move", json=body)

    async def aclose(self) -> None:
        await self._http.aclose()
