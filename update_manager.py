import asyncio
from contextlib import asynccontextmanager, suppress
from pathlib import Path
import secrets
import tarfile
import zlib

import httpx

from .log_buffer import AdapterLogBuffer, error_type
from .managed_sidecar import (
    ManagedSidecar,
    ManagedSidecarError,
    UPDATE_CHECK_INTERVAL_SECONDS,
    _complete_package,
    _download,
    _install,
    _latest_release,
    _stable_version,
    is_compatible_version,
    local_bundle_source,
    probe_sidecar_meta,
    prune_old_packages,
    resolve_local_package,
)
from .update_state import (
    SNOOZE_DURATION_MS,
    compute_notice,
    load_update_state,
    now_ms,
    save_update_state,
)


ACTIVE_PHASES = frozenset({
    "checking", "downloading", "verifying", "staging",
    "draining", "starting", "switching", "rolling_back",
})


class UpdateActionError(RuntimeError):
    def __init__(self, code: str, message: str, *, status_code: int = 400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


class SidecarUpdateManager:
    """Managed Sidecar 的版本检测、原子下载、平滑切换与回滚状态机。"""

    def __init__(
        self,
        *,
        mode: str,
        data_dir: Path | None = None,
        sidecar: ManagedSidecar | None = None,
        logs: AdapterLogBuffer | None = None,
        on_draining=None,
        on_switched=None,
    ):
        self.mode = "managed" if mode == "managed" else "external"
        self._data_dir = Path(data_dir) if data_dir is not None else None
        self._sidecar = sidecar
        self.logs = logs if logs is not None else AdapterLogBuffer()
        self._on_draining = on_draining
        self._on_switched = on_switched
        self._lock = asyncio.Lock()
        self._operation: dict | None = None
        self._active_candidate_id: str | None = None
        self._active_kind: str | None = None
        self._active_op_id: str | None = None
        self._bg_silent = False
        self._task: asyncio.Task | None = None
        self._requests: dict[str, tuple[tuple, str]] = {}
        self._subscribers: set[asyncio.Queue] = set()
        self._restarting = False
        self._starting = False
        self._closed = False
        self._memory_release: dict | None = None
        self._persist_warning: str | None = None

    @property
    def _cache(self) -> Path | None:
        return (self._data_dir / "runtime") if self._data_dir is not None else None

    def set_starting(self, value: bool) -> None:
        self._starting = value
        self._notify()

    def _notify(self) -> None:
        for queue in tuple(self._subscribers):
            if queue.full():
                with suppress(asyncio.QueueEmpty):
                    queue.get_nowait()
            with suppress(asyncio.QueueFull):
                queue.put_nowait(True)

    @asynccontextmanager
    async def subscribe(self):
        queue: asyncio.Queue = asyncio.Queue(maxsize=8)
        self._subscribers.add(queue)
        try:
            yield queue
        finally:
            self._subscribers.discard(queue)

    def local_bundle_source(self) -> str | None:
        if self.mode != "managed" or self._data_dir is None:
            return None
        preferred = self._sidecar.version if self._sidecar is not None else None
        return local_bundle_source(self._data_dir, preferred_version=preferred)

    def mark_healthy_startup(self, version: str) -> None:
        if self.mode != "managed" or self._cache is None or not is_compatible_version(version):
            return
        try:
            state = load_update_state(self._cache)
            previous = state.get("lastHealthyVersion")
            if previous and previous != version and _complete_package(self._cache / previous):
                state["previousHealthyVersion"] = previous
            state["lastHealthyVersion"] = version
            state["pendingSwitch"] = None
            save_update_state(self._cache, state)
            self._persist_warning = None
        except OSError:
            self._persist_warning = "运行目录不可写，仅保留内存状态"
        self._notify()

    def _task_running(self) -> bool:
        return self._task is not None and not self._task.done()

    def _is_busy(self) -> bool:
        return self._starting or self._restarting or (
            self._operation is not None and self._operation["phase"] in ACTIVE_PHASES
        ) or (self._task_running() and not self._bg_silent)

    def _is_package_verified(self, state: dict, version: str, expected_digest: str | None) -> bool:
        if self._cache is None or not _complete_package(self._cache / version):
            return False
        if expected_digest is None:
            return True
        return state.get("verifiedPackages", {}).get(version) == expected_digest

    def _resolve_candidate(self, state: dict) -> dict | None:
        if self._cache is None:
            return None
        running = self._sidecar.version if (self._sidecar is not None and self._sidecar.running) else None
        baseline = running or state.get("lastHealthyVersion")
        baseline_parsed = _stable_version(baseline) if baseline else None
        known = self._memory_release or state.get("knownRelease")
        if known is not None:
            ver = known["version"]
            parsed = _stable_version(ver)
            if parsed is not None and is_compatible_version(ver):
                if baseline_parsed is None or parsed > baseline_parsed:
                    return {
                        "id": known["candidateId"],
                        "version": ver,
                        "locallyVerified": self._is_package_verified(state, ver, known["digest"]),
                        "size": known["size"],
                        "digest": known["digest"],
                    }
        local = resolve_local_package(self._cache)
        if local is not None:
            local_parsed = _stable_version(local.name)
            if local_parsed is not None and (baseline_parsed is None or local_parsed > baseline_parsed):
                return {
                    "id": f"{local.name}:local",
                    "version": local.name,
                    "locallyVerified": True,
                    "size": None,
                    "digest": None,
                }
        return None

    def get_status(self, *, current_ms: int | None = None) -> dict:
        if self.mode != "managed":
            return {"contractVersion": 1, "mode": "external"}
        ts = now_ms() if current_ms is None else current_ms
        cache = self._cache
        state = load_update_state(cache) if cache is not None else {}
        running = self._sidecar.version if (self._sidecar is not None and self._sidecar.running) else None
        if self._restarting or self._starting:
            service = "restarting"
        elif running is not None:
            service = "online"
        else:
            service = "offline"

        last_checked = state.get("lastCheckedAt")
        last_attempt = state.get("lastAttemptAt")
        last_ok = state.get("lastCheckOk")
        if last_checked is None and self._memory_release is None:
            check_state = "unavailable" if last_ok is False else "never"
        elif last_ok is False or (last_checked is not None and (ts - last_checked) >= UPDATE_CHECK_INTERVAL_SECONDS * 1000):
            check_state = "stale"
        else:
            check_state = "fresh"

        candidate_internal = self._resolve_candidate(state)
        candidate = None
        if candidate_internal is not None:
            candidate = {
                "id": candidate_internal["id"],
                "version": candidate_internal["version"],
                "locallyVerified": candidate_internal["locallyVerified"],
            }
        notice = compute_notice(state, candidate, ts)
        has_local_package = cache is not None and resolve_local_package(cache, state.get("lastHealthyVersion")) is not None
        busy = self._is_busy()
        blocked_reason = None
        if cache is None:
            blocked_reason = "插件数据目录不可用，无法执行更新操作"
        elif self._persist_warning:
            blocked_reason = self._persist_warning

        known = self._memory_release or state.get("knownRelease")
        latest_ver = known["version"] if isinstance(known, dict) else (candidate["version"] if candidate else running)

        return {
            "contractVersion": 1,
            "mode": "managed",
            "service": service,
            "runningVersion": running,
            "lastHealthyVersion": state.get("lastHealthyVersion"),
            "latestCompatibleVersion": latest_ver,
            "lastAttemptAt": last_attempt,
            "lastCheckedAt": last_checked,
            "checkState": check_state,
            "candidate": candidate,
            "notice": notice,
            "can": {
                "check": cache is not None and not busy and not self._closed,
                "apply": cache is not None and candidate is not None and not busy and not self._closed,
                "recover": cache is not None and service == "offline" and has_local_package and not busy and not self._closed,
            },
            **({"blockedReason": blocked_reason} if blocked_reason else {}),
            "operation": dict(self._operation) if self._operation is not None else None,
        }

    def _remember_request(self, request_id: str, signature: tuple, operation_id: str) -> None:
        self._requests[request_id] = (signature, operation_id)
        if len(self._requests) > 64:
            self._requests.pop(next(iter(self._requests)))

    def _check_idempotency(self, request_id: str, signature: tuple) -> str | None:
        existing = self._requests.get(request_id)
        if existing is None:
            return None
        prev_sig, op_id = existing
        if prev_sig != signature:
            raise UpdateActionError("idempotency_conflict", "请求标识冲突，请重试", status_code=409)
        return op_id

    def _set_operation(self, op_id: str, kind: str, phase: str, *, progress: dict | None = None, error_code: str | None = None) -> None:
        entry = {"id": op_id, "kind": kind, "phase": phase}
        if progress is not None:
            entry["progress"] = progress
        if error_code is not None:
            entry["errorCode"] = error_code
        self._operation = entry
        self._notify()

    async def start_check(self, *, request_id: str) -> dict:
        if self.mode != "managed" or self._cache is None or self._closed:
            raise UpdateActionError("unsupported", "当前模式不支持内置更新检查", status_code=400)
        async with self._lock:
            if self._closed:
                raise UpdateActionError("closing", "插件正在关闭", status_code=409)
            sig = ("check",)
            if (existing := self._check_idempotency(request_id, sig)) is not None:
                return {"operationId": existing}
            if self._starting or self._restarting:
                raise UpdateActionError("busy", "房屋服务正在启动或切换，请稍候", status_code=409)
            if self._task_running():
                if self._active_kind == "check" and self._active_op_id is not None:
                    # 复用进行中的后台或手动检查，避免双并发写覆盖。
                    self._bg_silent = False
                    if self._operation is None or self._operation["id"] != self._active_op_id:
                        self._set_operation(self._active_op_id, "check", "checking")
                    self._remember_request(request_id, sig, self._active_op_id)
                    return {"operationId": self._active_op_id}
                raise UpdateActionError("busy", "已有更新任务正在进行", status_code=409)
            op_id = secrets.token_hex(8)
            self._active_kind = "check"
            self._active_op_id = op_id
            self._bg_silent = False
            self._remember_request(request_id, sig, op_id)
            self._set_operation(op_id, "check", "checking")
            self._task = asyncio.create_task(self._run_check(op_id))
            return {"operationId": op_id}

    def schedule_startup_check(self) -> None:
        """启动后按 12 小时节流在后台只读检查新版本，不下载、不覆盖当前运行包。"""
        if self.mode != "managed" or self._cache is None or self._closed or self._starting or self._restarting:
            return
        if self._task_running():
            return
        state = load_update_state(self._cache)
        last_checked = state.get("lastCheckedAt")
        current = now_ms()
        if last_checked is not None and 0 <= current - last_checked < UPDATE_CHECK_INTERVAL_SECONDS * 1000:
            return
        op_id = f"boot-{secrets.token_hex(6)}"
        self._active_kind = "check"
        self._active_op_id = op_id
        self._bg_silent = True
        self._task = asyncio.create_task(self._run_check(op_id))

    async def _run_check(self, op_id: str) -> None:
        cache = self._cache
        if cache is None:
            return
        current = now_ms()
        try:
            async with httpx.AsyncClient(follow_redirects=True) as http:
                _, version, size, digest = await _latest_release(http)
            release = {
                "version": version,
                "size": size,
                "digest": digest,
                "candidateId": f"{version}:{digest}",
            }
            self._memory_release = release
            state = load_update_state(cache)
            state["lastAttemptAt"] = current
            state["lastCheckedAt"] = current
            state["lastCheckOk"] = True
            state["knownRelease"] = release
            try:
                save_update_state(cache, state)
                self._persist_warning = None
            except OSError:
                self._persist_warning = "运行目录只读或不可写，更新检测结果未持久化"
            running = self._sidecar.version if (self._sidecar is not None and self._sidecar.running) else state.get("lastHealthyVersion")
            running_parsed = _stable_version(running) if running else None
            latest_parsed = _stable_version(version)
            if running_parsed is not None and latest_parsed is not None and latest_parsed > running_parsed:
                self.logs.record("runtime_update_available", currentVersion=running, latestVersion=version)
            if not self._bg_silent:
                self._set_operation(op_id, "check", "succeeded")
            else:
                self._notify()
        except asyncio.CancelledError:
            raise
        except (httpx.HTTPError, OSError, ValueError, KeyError, RecursionError) as exc:
            with suppress(OSError):
                state = load_update_state(cache)
                state["lastAttemptAt"] = current
                state["lastCheckOk"] = False
                save_update_state(cache, state)
            running = self._sidecar.version if (self._sidecar is not None and self._sidecar.running) else "offline"
            self.logs.record("runtime_check_failed", version=running, reason=error_type(exc))
            if not self._bg_silent:
                self._set_operation(op_id, "check", "failed", error_code="check_failed")
            else:
                self._notify()
        finally:
            if self._active_op_id == op_id:
                self._active_kind = None
                self._active_op_id = None
                self._bg_silent = False

    async def dismiss(self, *, candidate_id: str) -> None:
        if self.mode != "managed" or self._cache is None or self._closed:
            raise UpdateActionError("unsupported", "当前模式不支持内置更新", status_code=400)
        async with self._lock:
            state = load_update_state(self._cache)
            candidate = self._resolve_candidate(state)
            if candidate is None or candidate["id"] != candidate_id:
                raise UpdateActionError("stale_candidate", "更新候选已过期，请刷新状态", status_code=409)
            state["snoozedUntil"][candidate["version"]] = now_ms() + SNOOZE_DURATION_MS
            try:
                save_update_state(self._cache, state)
            except OSError as exc:
                raise UpdateActionError("state_write_failed", "无法保存暂缓状态", status_code=500) from exc
            self._notify()

    async def ignore_version(self, *, candidate_id: str) -> None:
        if self.mode != "managed" or self._cache is None or self._closed:
            raise UpdateActionError("unsupported", "当前模式不支持内置更新", status_code=400)
        async with self._lock:
            state = load_update_state(self._cache)
            candidate = self._resolve_candidate(state)
            if candidate is None or candidate["id"] != candidate_id:
                raise UpdateActionError("stale_candidate", "更新候选已过期，请刷新状态", status_code=409)
            version = candidate["version"]
            if version not in state["ignoredVersions"]:
                state["ignoredVersions"].append(version)
            try:
                save_update_state(self._cache, state)
            except OSError as exc:
                raise UpdateActionError("state_write_failed", "无法保存跳过设置", status_code=500) from exc
            self._notify()

    async def start_apply(self, *, candidate_id: str, request_id: str) -> dict:
        if self.mode != "managed" or self._cache is None or self._data_dir is None or self._sidecar is None or self._closed:
            raise UpdateActionError("unsupported", "当前模式不支持内置更新", status_code=400)
        async with self._lock:
            if self._closed:
                raise UpdateActionError("closing", "插件正在关闭", status_code=409)
            sig = ("apply", candidate_id)
            if (existing := self._check_idempotency(request_id, sig)) is not None:
                return {"operationId": existing}
            if self._starting or self._restarting:
                raise UpdateActionError("busy", "房屋服务正在启动或切换，请稍候", status_code=409)
            if self._task_running():
                if self._active_kind == "apply" and self._active_candidate_id == candidate_id and self._active_op_id is not None:
                    self._remember_request(request_id, sig, self._active_op_id)
                    return {"operationId": self._active_op_id}
                if self._bg_silent and self._active_kind == "check" and self._task is not None:
                    self._task.cancel()
                    await asyncio.gather(self._task, return_exceptions=True)
                else:
                    raise UpdateActionError("busy", "已有更新任务正在进行", status_code=409)
            state = load_update_state(self._cache)
            candidate = self._resolve_candidate(state)
            if candidate is None or candidate["id"] != candidate_id:
                raise UpdateActionError("stale_candidate", "更新候选已过期，请重新检查更新", status_code=409)
            op_id = secrets.token_hex(8)
            self._active_kind = "apply"
            self._active_op_id = op_id
            self._active_candidate_id = candidate_id
            self._bg_silent = False
            self._remember_request(request_id, sig, op_id)
            initial_phase = "staging" if candidate["locallyVerified"] else "downloading"
            self._set_operation(op_id, "apply", initial_phase)
            self._task = asyncio.create_task(self._run_apply(op_id, candidate))
            return {"operationId": op_id}

    async def _run_apply(self, op_id: str, candidate: dict) -> None:
        cache = self._cache
        data_dir = self._data_dir
        sidecar = self._sidecar
        assert cache is not None and data_dir is not None and sidecar is not None

        target_version = candidate["version"]
        target_package = cache / target_version
        state = load_update_state(cache)
        previous_version = sidecar.version if sidecar.running else state.get("lastHealthyVersion")
        previous_package = (cache / previous_version) if (previous_version and _complete_package(cache / previous_version)) else None

        try:
            # 阶段 1：旧服务保持在线，完成下载、完整性校验与原子暂存。
            try:
                if not self._is_package_verified(state, target_version, candidate["digest"]):
                    if candidate["size"] is None or candidate["digest"] is None:
                        raise ValueError("missing_release_metadata")
                    last_emit = 0

                    def on_progress(done: int, total: int) -> None:
                        nonlocal last_emit
                        if done == total or done - last_emit >= 65_536:
                            last_emit = done
                            self._set_operation(op_id, "apply", "downloading", progress={"bytesDone": done, "bytesTotal": total})

                    def on_verifying() -> None:
                        self._set_operation(op_id, "apply", "verifying")

                    self._set_operation(op_id, "apply", "downloading", progress={"bytesDone": 0, "bytesTotal": candidate["size"]})
                    async with httpx.AsyncClient(follow_redirects=True) as http:
                        data = await _download(
                            http, target_version, candidate["size"], candidate["digest"],
                            on_progress=on_progress, on_verifying=on_verifying,
                        )
                    self._set_operation(op_id, "apply", "staging")
                    _install(data, target_package)
                    state = load_update_state(cache)
                    state["verifiedPackages"][target_version] = candidate["digest"]
                    save_update_state(cache, state)
            except asyncio.CancelledError:
                raise
            except (httpx.HTTPError, OSError, EOFError, tarfile.TarError, zlib.error, KeyError, ValueError, RecursionError) as exc:
                self.logs.record("runtime_update_failed", version=target_version, reason=error_type(exc))
                self._set_operation(op_id, "apply", "failed", error_code="download_or_verify_failed")
                return

            # 阶段 2：持久化待切换事务，排空并停止旧 Sidecar（确认退出释放目录锁）。
            self._restarting = True
            self._set_operation(op_id, "apply", "draining")
            try:
                state = load_update_state(cache)
                state["pendingSwitch"] = {
                    "fromVersion": previous_version,
                    "toVersion": target_version,
                    "startedAt": now_ms(),
                }
                save_update_state(cache, state)
            except OSError:
                self._restarting = False
                self._set_operation(op_id, "apply", "failed", error_code="state_write_failed")
                return

            try:
                if self._on_draining is not None:
                    await self._on_draining()
                await sidecar.close()

                # 阶段 3：拉起候选版本 -> /v1/meta 探活 -> 持久化提交健康版本 -> 切换流量。
                self._set_operation(op_id, "apply", "starting")
                url, token = await sidecar.start(data_dir, package=target_package)
                self._set_operation(op_id, "apply", "switching")
                meta = await probe_sidecar_meta(url, token)
                if meta is None:
                    raise ManagedSidecarError("新版本探活失败", reason="meta_probe_failed")

                state = load_update_state(cache)
                if previous_version and previous_version != target_version:
                    state["previousHealthyVersion"] = previous_version
                state["lastHealthyVersion"] = target_version
                state["pendingSwitch"] = None
                save_update_state(cache, state)

                if self._on_switched is not None:
                    await self._on_switched(url, token, target_version)

                keep = {target_version}
                if previous_version:
                    keep.add(previous_version)
                prune_old_packages(cache, keep)
                if previous_version and previous_version != target_version:
                    self.logs.record("runtime_upgraded", fromVersion=previous_version, toVersion=target_version)
                self._restarting = False
                self._set_operation(op_id, "apply", "succeeded")
                return
            except asyncio.CancelledError:
                self._restarting = False
                raise
            except (ManagedSidecarError, OSError, RuntimeError, ValueError) as exc:
                failure_reason = exc.reason if isinstance(exc, ManagedSidecarError) and exc.reason else error_type(exc)
                # 阶段 4：先断开代理并停候选，再回滚至保留的上一健康版本。
                if self._on_draining is not None:
                    with suppress(Exception):
                        await self._on_draining()
                await sidecar.close()
                if previous_package is not None and previous_version is not None:
                    self._set_operation(op_id, "apply", "rolling_back", error_code=failure_reason)
                    try:
                        url, token = await sidecar.start(data_dir, package=previous_package)
                        meta = await probe_sidecar_meta(url, token)
                        if meta is None:
                            raise ManagedSidecarError("回滚版本探活失败", reason="rollback_probe_failed")
                        with suppress(OSError):
                            state = load_update_state(cache)
                            state["lastHealthyVersion"] = previous_version
                            state["pendingSwitch"] = None
                            save_update_state(cache, state)
                        if self._on_switched is not None:
                            await self._on_switched(url, token, previous_version)
                        self.logs.record(
                            "runtime_rolled_back",
                            fromVersion=target_version,
                            toVersion=previous_version,
                            reason=failure_reason,
                        )
                        self._restarting = False
                        self._set_operation(op_id, "apply", "rolled_back", error_code=failure_reason)
                        return
                    except (ManagedSidecarError, OSError, RuntimeError, ValueError):
                        if self._on_draining is not None:
                            with suppress(Exception):
                                await self._on_draining()
                        await sidecar.close()

                with suppress(OSError):
                    state = load_update_state(cache)
                    state["pendingSwitch"] = None
                    save_update_state(cache, state)
                self._restarting = False
                self._set_operation(op_id, "apply", "failed", error_code="rollback_failed" if previous_package else failure_reason)
        finally:
            if self._active_op_id == op_id:
                self._active_kind = None
                self._active_op_id = None
                self._active_candidate_id = None

    async def start_recover(self, *, request_id: str) -> dict:
        if self.mode != "managed" or self._cache is None or self._data_dir is None or self._sidecar is None or self._closed:
            raise UpdateActionError("unsupported", "当前模式不支持内置恢复", status_code=400)
        async with self._lock:
            if self._closed:
                raise UpdateActionError("closing", "插件正在关闭", status_code=409)
            sig = ("recover",)
            if (existing := self._check_idempotency(request_id, sig)) is not None:
                return {"operationId": existing}
            if self._starting or self._restarting:
                raise UpdateActionError("busy", "房屋服务正在启动或切换，请稍候", status_code=409)
            if self._sidecar.running:
                raise UpdateActionError("already_online", "房屋服务当前已在线", status_code=409)
            if self._task_running():
                if self._bg_silent and self._active_kind == "check" and self._task is not None:
                    self._task.cancel()
                    await asyncio.gather(self._task, return_exceptions=True)
                else:
                    raise UpdateActionError("busy", "已有更新或恢复任务正在进行", status_code=409)
            state = load_update_state(self._cache)
            package = resolve_local_package(self._cache, state.get("lastHealthyVersion"))
            if package is None:
                raise UpdateActionError("no_local_package", "本地无可用运行包，请先检查并下载更新", status_code=409)
            op_id = secrets.token_hex(8)
            self._active_kind = "recover"
            self._active_op_id = op_id
            self._bg_silent = False
            self._remember_request(request_id, sig, op_id)
            self._set_operation(op_id, "recover", "starting")
            self._task = asyncio.create_task(self._run_recover(op_id, package))
            return {"operationId": op_id}

    async def _run_recover(self, op_id: str, package: Path) -> None:
        cache = self._cache
        data_dir = self._data_dir
        sidecar = self._sidecar
        assert cache is not None and data_dir is not None and sidecar is not None
        self._restarting = True
        try:
            await sidecar.close()
            url, token = await sidecar.start(data_dir, package=package)
            self._set_operation(op_id, "recover", "switching")
            meta = await probe_sidecar_meta(url, token)
            if meta is None:
                raise ManagedSidecarError("恢复探活失败", reason="meta_probe_failed")
            with suppress(OSError):
                state = load_update_state(cache)
                state["lastHealthyVersion"] = package.name
                state["pendingSwitch"] = None
                save_update_state(cache, state)
            if self._on_switched is not None:
                await self._on_switched(url, token, package.name)
            self.logs.record("runtime_recovered", version=package.name)
            self._restarting = False
            self._set_operation(op_id, "recover", "succeeded")
        except asyncio.CancelledError:
            self._restarting = False
            raise
        except (ManagedSidecarError, OSError, RuntimeError, ValueError) as exc:
            if self._on_draining is not None:
                with suppress(Exception):
                    await self._on_draining()
            await sidecar.close()
            self._restarting = False
            reason = exc.reason if isinstance(exc, ManagedSidecarError) and exc.reason else error_type(exc)
            self._set_operation(op_id, "recover", "failed", error_code=reason)
        finally:
            if self._active_op_id == op_id:
                self._active_kind = None
                self._active_op_id = None

    async def close(self) -> None:
        async with self._lock:
            self._closed = True
            task, self._task = self._task, None
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
