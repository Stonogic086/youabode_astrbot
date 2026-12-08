import asyncio
import hmac
import re
from time import perf_counter
from typing import Any

import httpx

from .log_buffer import AdapterLogBuffer, error_type, safe_code


def _bounded_utf16(value: str, limit: int) -> str:
    return value[:limit].encode("utf-16-le", errors="surrogatepass")[:2 * limit].decode(
        "utf-16-le", errors="ignore"
    )


class YouAbodeClient:
    def __init__(self, base_url: str, api_token: str, timeout_ms: int = 500, *, logs: AdapterLogBuffer | None = None):
        self.logs = logs if logs is not None else AdapterLogBuffer()
        self.logs.protect(credential=api_token)
        self._route_key = api_token.encode("utf-8")
        self._timeout = max(0.05, float(timeout_ms) / 1000.0)
        self._http = httpx.AsyncClient(
            base_url=base_url,
            headers={"Authorization": f"Bearer {api_token}"},
            timeout=httpx.Timeout(self._timeout, connect=self._timeout),
            trust_env=False,
        )

    def retarget(self, base_url: str) -> None:
        self._http.base_url = httpx.URL(base_url)

    async def _request(self, method: str, route: str, **kwargs) -> dict[str, Any] | None:
        start = perf_counter()
        body = kwargs.get("json") or {}
        raw_scope = body.get("scope") if isinstance(body, dict) else None
        scope = self.mailbox_scope(raw_scope) if isinstance(raw_scope, str) else None
        fields = {"route": route, "scope": scope}

        def elapsed():
            return round((perf_counter() - start) * 1000)

        try:
            response = await asyncio.wait_for(
                self._http.request(method, route, **kwargs), timeout=self._timeout
            )
            req = response.headers.get("x-request-id", "")
            if re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", req, re.I):
                fields["req"] = req
            if response.status_code != 200:
                try:
                    error = response.json()
                except ValueError:
                    error = None
                code = safe_code(error.get("code")) if isinstance(error, dict) else None
                self.logs.record("request_status", **fields, status=response.status_code, code=code, elapsedMs=elapsed())
                return None
            data = response.json()
            if not isinstance(data, dict):
                raise ValueError("invalid_json_object")
        except (httpx.HTTPError, httpx.InvalidURL, TimeoutError, ValueError, RuntimeError) as exc:
            self.logs.record("request_failed", **fields, errorType=error_type(exc), elapsedMs=elapsed())
            return None
        self.logs.record("request_ok", **fields, elapsedMs=elapsed())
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
            body["actorLabel"] = _bounded_utf16(actor_label, 256)
        return await self._request("POST", "/v1/ingress", json=body)

    def mailbox_scope(self, origin: str) -> str:
        return hmac.digest(self._route_key, b"youabode-l2\0" + origin.encode("utf-8"), "sha256").hex()

    async def get_l2_state(self, *, scope: str) -> dict[str, Any] | None:
        return await self._request("POST", "/v1/l2/state", json={"scope": scope})

    async def hold_l2_message(
        self, *, scope: str, epoch: int, event_id: str, text: str, actor_label: str,
    ) -> dict[str, Any] | None:
        if _bounded_utf16(text, 2048) != text:
            return None
        body = {"scope": scope, "epoch": epoch, "eventId": event_id, "addressed": True, "text": text,
                "actorLabel": _bounded_utf16(actor_label, 128)}
        return await self._request("POST", "/v1/l2/ingress", json=body)

    async def force_l2_wake(
        self, *, scope: str, epoch: int, event_id: str, actor_label: str, limit: int | None = None,
    ) -> dict[str, Any] | None:
        body = {"scope": scope, "epoch": epoch, "eventId": event_id, "actorLabel": _bounded_utf16(actor_label, 128),
                "claimPending": True}
        if limit is not None:
            body["limit"] = limit
        return await self._request("POST", "/v1/l2/wake", json=body)

    async def ready_l2_scopes(self) -> list[dict]:
        result = await self._request("GET", "/v1/l2/ready")
        scopes = (result or {}).get("scopes")
        return scopes if isinstance(scopes, list) else []

    async def claim_l2_batch(
        self, *, scope: str, epoch: int, request_id: str, trigger: str, limit: int | None = None,
    ) -> dict[str, Any] | None:
        body = {"scope": scope, "epoch": epoch, "requestId": request_id, "trigger": trigger}
        if limit is not None:
            body["limit"] = limit
        result = await self._request("POST", "/v1/l2/claim", json=body)
        return (result or {}).get("batch")

    async def reanchor_l2(self, *, scope: str, epoch: int, change_id: str) -> dict[str, Any] | None:
        body = {"scope": scope, "epoch": epoch, "changeId": change_id}
        return await self._request("POST", "/v1/l2/reanchor", json=body)

    async def settle_l2_batch(
        self, *, scope: str, epoch: int, receipt: str, outcome: str,
    ) -> bool:
        body = {"scope": scope, "epoch": epoch, "receipt": receipt, "outcome": outcome}
        for _ in range(2):
            response = await self._request("POST", "/v1/l2/settle", json=body)
            if (response or {}).get("applied") is True:
                return True
        self.logs.record("mail_failed", scope=self.mailbox_scope(scope), step="settle", errorType="SettlementRejected")
        return False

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
