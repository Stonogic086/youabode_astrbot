import asyncio
from collections import deque
from contextlib import asynccontextmanager
from pathlib import Path
import re
from time import time_ns

DEBUG_DURATION_MS = 30 * 60 * 1000

_EVENTS = {
    "connected": ("info", "lifecycle", "筑由插件已连接 Sidecar", ("mode", "features", "version")),
    "configuration": ("warn", "lifecycle", "筑由插件配置或环境异常", ("reason",)),
    "cleanup": ("error", "lifecycle", "筑由插件清理异常", ("step", "error")),
    "started": ("info", "sidecar", "内置 Sidecar 已启动", ("nodeVersion", "port", "version")),
    "runtime_upgraded": ("info", "sidecar", "内置 Sidecar 已升级", ("fromVersion", "toVersion")),
    "runtime_update_available": ("info", "sidecar", "发现筑由新版本", ("currentVersion", "latestVersion")),
    "runtime_rolled_back": ("warn", "sidecar", "新版本启动失败，已回滚至原版本", ("fromVersion", "toVersion", "reason")),
    "runtime_update_failed": ("warn", "sidecar", "内置 Sidecar 更新下载或校验失败", ("version", "reason")),
    "runtime_recovered": ("info", "sidecar", "内置 Sidecar 已恢复启动", ("version",)),
    "runtime_check_failed": ("warn", "sidecar", "内置 Sidecar 检查更新失败，已使用本地缓存", ("version", "reason")),
    "startup_failed": ("error", "sidecar", "内置 Sidecar 启动失败", ("step", "reason", "stderr")),
    "runtime_warning": ("warn", "sidecar", "内置 Sidecar 运行异常", ("exitCode", "summary")),
    "runtime_error": ("error", "sidecar", "内置 Sidecar 运行异常", ("exitCode", "summary")),
    "request_ok": ("debug", "client", "Sidecar 请求成功", ("route", "elapsedMs")),
    "request_status": ("warn", "client", "Sidecar 返回非预期状态", ("route", "status", "code", "elapsedMs")),
    "request_failed": ("warn", "client", "Sidecar 请求失败或超时", ("route", "errorType", "elapsedMs")),
    "ingress": ("debug", "ingress", "消息处理完成", ("action", "mode")),
    "delivered": ("info", "mailbox", "代收留言补发完成", ("trigger", "count", "settled")),
    "mail_failed": ("warn", "mailbox", "代收留言处理异常", ("step", "errorType")),
    "bridge_failed": ("warn", "dashboard", "控制台桥接请求失败", ("route", "status")),
}
_FIELDS = {event[:3]: event[3] for event in _EVENTS.values()}
_SENSITIVE = re.compile(r"token|password|cookie|authorization|text|prompt", re.I)
_BEARER = re.compile(r"\bBearer\s+[^\s,;]+", re.I)
_LINE_BREAKS = re.compile(r"[\r\n\v\f\x85\u2028\u2029]+")
_CODE = frozenset("""
body_too_large conflict cross_origin feature_disabled forbidden idempotency_conflict internal_error
invalid_delivery_receipt invalid_receipt invalid_request invalid_schedule mailbox_full method_not_allowed
not_found stale_epoch unauthorized invalid_agent_profile invalid_prompt_target invalid_prompt_text
EACCES EADDRINUSE EADDRNOTAVAIL EBUSY EINVAL EIO EISDIR ENOENT ENOSPC ENOTDIR EPERM EROFS ERR_SQLITE_ERROR
""".split())
_ADAPTER_VERSION = re.search(r"(?m)^version:\s*([0-9]+\.[0-9]+\.[0-9]+)\s*$",
                             Path(__file__).with_name("metadata.yaml").read_text(encoding="utf-8"))


def safe_code(value) -> str | None:
    return value if isinstance(value, str) and value in _CODE else None


def error_type(error: Exception) -> str:
    name = type(error).__name__
    return name if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,63}", name) else "Error"


def _identifier(value) -> str | None:
    return value[:8].lower() if isinstance(value, str) and re.fullmatch(r"[0-9a-fA-F]{8}", value[:8]) else None


class AdapterLogBuffer:
    """保持插件日志、宿主输出和控制台订阅使用同一份脱敏条目。"""

    def __init__(self, maxlen=300, *, host_logger=None):
        self._host_logger = host_logger
        self._entries = deque(maxlen=maxlen)
        self._subscribers = set()
        self._limit = maxlen
        self._secrets = set()
        self._paths = {str(Path.home()): "~"}
        self._debug_until_ms: int | None = None
        self.host_mode = "managed"

    def set_debug(self, enabled: bool, expires_at_ms: int | None = None) -> None:
        if not enabled:
            self._debug_until_ms = None
        elif type(expires_at_ms) is int and expires_at_ms > 0:
            self._debug_until_ms = expires_at_ms
        else:
            self._debug_until_ms = time_ns() // 1_000_000 + DEBUG_DURATION_MS

    @property
    def debug_enabled(self) -> bool:
        if self._debug_until_ms is None:
            return False
        if self._debug_until_ms <= time_ns() // 1_000_000:
            self._debug_until_ms = None
            return False
        return True

    def protect(self, *, credential: str = "", data_dir: Path | None = None) -> None:
        if credential:
            self._secrets.add(credential)
        if data_dir is not None:
            self._paths[str(data_dir.resolve())] = "<dataDir>"

    def _clean(self, value: str) -> str:
        for path in sorted(self._paths, key=len, reverse=True):
            value = re.sub(re.escape(path) + r"(?=$|[/\\:\s])", self._paths[path], value)
        value = _BEARER.sub("[redacted]", value)
        for credential in self._secrets:
            value = value.replace(credential, "[redacted]")
        return _LINE_BREAKS.sub(" ", value)[:160]

    def emit(self, level, module, msg, *, req=None, scope=None, **meta):
        return self._emit(level, module, msg, req, scope, meta)

    def record(self, event, **fields):
        level, module, msg, _ = _EVENTS[event]
        return self.emit(level, module, msg, **fields)

    def sidecar_stderr(self, level, summary, *, req=None, scope=None, exit_code=None):
        event = "runtime_error" if level == "error" else "runtime_warning"
        level, module, msg, _ = _EVENTS[event]
        return self._emit(level, module, msg, req, scope, {"summary": summary, "exitCode": exit_code}, core_prefix=True)

    def _emit(self, level, module, msg, req, scope, meta, *, core_prefix=False):
        allowed = _FIELDS.get((level, module, msg))
        if allowed is None:
            return None
        if level == "debug" and not self.debug_enabled:
            return None
        clean = {}
        for key, value in meta.items():
            if key not in allowed or _SENSITIVE.search(key):
                continue
            if isinstance(value, str):
                clean[key] = self._clean(value)
            elif type(value) in (int, bool):
                clean[key] = value
        entry = {"ts": time_ns() // 1_000_000, "level": level, "source": "adapter", "module": module, "msg": msg}
        if req := _identifier(req):
            entry["req"] = req
        if scope := _identifier(scope):
            entry["scope"] = scope
        if clean:
            entry["meta"] = clean
        self._entries.append(entry)
        for queue in self._subscribers:
            if queue.full():
                queue.get_nowait()
            queue.put_nowait(entry)
        prefix = "[youabode.core/sidecar]" if core_prefix else f"[youabode.adapter/{module}]"
        fields = {**({"req": req} if req else {}), **({"scope": scope} if scope else {}), **clean}
        parts = [prefix, msg, *(f"{key}={value}" for key, value in fields.items())]
        if self._host_logger is not None:
            try:
                getattr(self._host_logger, "warning" if level == "warn" else level)(" ".join(parts))
            except Exception:
                pass
        return entry

    def snapshot(self):
        return [dict(entry, **({"meta": dict(entry["meta"])} if "meta" in entry else {})) for entry in self._entries]

    def dashboard_snapshot(self):
        return {
            "adapterName": "youabode_astrbot",
            "adapterVersion": _ADAPTER_VERSION.group(1) if _ADAPTER_VERSION else "",
            "hostMode": self.host_mode,
            "entries": self.snapshot(),
        }

    @asynccontextmanager
    async def subscribe(self):
        queue = asyncio.Queue(maxsize=self._limit)
        self._subscribers.add(queue)
        try:
            yield queue
        finally:
            self._subscribers.discard(queue)
