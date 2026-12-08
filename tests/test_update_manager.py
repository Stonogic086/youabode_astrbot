import asyncio
import hashlib
import io
import json
from pathlib import Path
import tarfile
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock, Mock, patch

import httpx

from _package import load_test_package

load_test_package()
from youabode_astrbot import managed_sidecar as runtime
from youabode_astrbot import update_manager as manager_mod
from youabode_astrbot.log_buffer import AdapterLogBuffer
from youabode_astrbot.update_state import SNOOZE_DURATION_MS, load_update_state, now_ms


class FakeSidecar:
    def __init__(self, version: str | None = "0.2.0", *, running: bool = True, fail_versions: set[str] | None = None):
        self.version = version
        self._running = running
        self.fail_versions = set(fail_versions or ())
        self.started_packages: list[str] = []
        self.closed_count = 0

    @property
    def running(self) -> bool:
        return self._running and self.version is not None

    async def start(self, data_dir: Path, *, package: Path | None = None) -> tuple[str, str]:
        assert package is not None
        self.started_packages.append(package.name)
        if package.name in self.fail_versions:
            raise runtime.ManagedSidecarError("启动失败", reason="spawn_failed")
        self.version = package.name
        self._running = True
        return f"http://127.0.0.1:{40000 + len(self.started_packages)}", "fixture-token"

    async def close(self) -> None:
        self.closed_count += 1
        self._running = False
        self.version = None


class UpdateManagerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)
        self.cache = self.directory / "runtime"
        self.cache.mkdir(parents=True, exist_ok=True)
        self.logs = AdapterLogBuffer()
        self.releases = []
        self.assets = {}
        self.requests = []
        self.probe_results = {}

        def respond(request):
            self.requests.append(str(request.url))
            if str(request.url) == runtime.RELEASES_URL:
                return httpx.Response(200, json=self.releases)
            return httpx.Response(200, content=self.assets[str(request.url)])

        real_client = httpx.AsyncClient
        self.enterContext(patch.object(httpx, "AsyncClient", side_effect=lambda **kwargs: real_client(
            transport=httpx.MockTransport(respond), **kwargs,
        )))

    def archive(self, version: str) -> bytes:
        stream = io.BytesIO()
        with tarfile.open(fileobj=stream, mode="w:gz") as archive:
            for path in runtime.UPSTREAM_FILES:
                body = b"console.log('bundle')" if path == "house-web/app.js" else b"fixture"
                if path == "package.json":
                    body = json.dumps({"name": "youabode", "version": version}).encode()
                member = tarfile.TarInfo(f"package/{path}")
                member.size = len(body)
                archive.addfile(member, io.BytesIO(body))
        return stream.getvalue()

    def release(self, version: str, *, data: bytes | None = None):
        data = self.archive(version) if data is None else data
        url = runtime.asset_url(version)
        self.assets[url] = data
        self.releases.append({
            "tag_name": f"v{version}", "draft": False, "prerelease": False,
            "assets": [{
                "name": f"youabode-{version}.tgz",
                "size": len(data),
                "digest": "sha256:" + hashlib.sha256(data).hexdigest(),
            }],
        })

    def install_local(self, version: str):
        runtime._install(self.archive(version), self.cache / version)

    async def wait_done(self, updater: manager_mod.SidecarUpdateManager):
        if updater._task is not None:
            await updater._task

    async def test_check_dismiss_and_ignore_version_lifecycle(self):
        self.install_local("0.2.0")
        self.release("0.2.2")
        sidecar = FakeSidecar("0.2.0")
        updater = manager_mod.SidecarUpdateManager(mode="managed", data_dir=self.directory, sidecar=sidecar, logs=self.logs)
        updater.mark_healthy_startup("0.2.0")

        accepted = await updater.start_check(request_id="req-1")
        self.assertEqual(await updater.start_check(request_id="req-1"), accepted)
        await self.wait_done(updater)

        status = updater.get_status()
        self.assertEqual(status["service"], "online")
        self.assertEqual(status["runningVersion"], "0.2.0")
        self.assertEqual(status["candidate"]["version"], "0.2.2")
        self.assertFalse(status["candidate"]["locallyVerified"])
        self.assertEqual(status["notice"], "eligible")
        self.assertFalse((self.cache / "0.2.2").exists())

        cid = status["candidate"]["id"]
        await updater.dismiss(candidate_id=cid)
        self.assertEqual(updater.get_status()["notice"], "snoozed")
        self.assertEqual(updater.get_status(current_ms=now_ms() + SNOOZE_DURATION_MS + 1)["notice"], "eligible")

        await updater.ignore_version(candidate_id=cid)
        ignored_status = updater.get_status()
        self.assertEqual(ignored_status["notice"], "ignored")
        self.assertTrue(ignored_status["can"]["apply"])

        # 出现更高版本时仍应恢复弹窗提醒。
        self.release("0.2.3")
        await updater.start_check(request_id="req-2")
        await self.wait_done(updater)
        newer = updater.get_status()
        self.assertEqual(newer["candidate"]["version"], "0.2.3")
        self.assertEqual(newer["notice"], "eligible")

    async def test_apply_switches_smoothly_retains_previous_and_prunes_n_minus_2(self):
        self.install_local("0.2.0")
        self.install_local("0.2.1")
        self.release("0.2.2")
        sidecar = FakeSidecar("0.2.1")
        drained = AsyncMock()
        switched = AsyncMock()
        updater = manager_mod.SidecarUpdateManager(
            mode="managed", data_dir=self.directory, sidecar=sidecar, logs=self.logs,
            on_draining=drained, on_switched=switched,
        )
        updater.mark_healthy_startup("0.2.1")
        await updater.start_check(request_id="check-1")
        await self.wait_done(updater)
        cid = updater.get_status()["candidate"]["id"]

        with patch.object(manager_mod, "probe_sidecar_meta", AsyncMock(return_value={"apiMajor": 1, "ready": True})):
            await updater.start_apply(candidate_id=cid, request_id="apply-1")
            await self.wait_done(updater)

        status = updater.get_status()
        self.assertEqual(status["operation"]["phase"], "succeeded")
        self.assertEqual(status["runningVersion"], "0.2.2")
        self.assertEqual(status["lastHealthyVersion"], "0.2.2")
        self.assertIsNone(status["candidate"])
        drained.assert_awaited_once()
        switched.assert_awaited_once()
        self.assertTrue((self.cache / "0.2.2").is_dir())
        self.assertTrue((self.cache / "0.2.1").is_dir())
        self.assertFalse((self.cache / "0.2.0").exists())
        state = load_update_state(self.cache)
        self.assertEqual(state["previousHealthyVersion"], "0.2.1")
        self.assertIsNone(state["pendingSwitch"])

    async def test_apply_rolls_back_to_previous_healthy_version_on_probe_failure(self):
        self.install_local("0.2.1")
        self.release("0.2.2")
        sidecar = FakeSidecar("0.2.1")
        switched = AsyncMock()
        updater = manager_mod.SidecarUpdateManager(
            mode="managed", data_dir=self.directory, sidecar=sidecar, logs=self.logs, on_switched=switched,
        )
        updater.mark_healthy_startup("0.2.1")
        await updater.start_check(request_id="check-rb")
        await self.wait_done(updater)
        cid = updater.get_status()["candidate"]["id"]

        # 候选 0.2.2 探活失败，回滚 0.2.1 探活成功。
        probe = AsyncMock(side_effect=[None, {"apiMajor": 1, "ready": True}])
        with patch.object(manager_mod, "probe_sidecar_meta", probe):
            await updater.start_apply(candidate_id=cid, request_id="apply-rb")
            await self.wait_done(updater)

        status = updater.get_status()
        self.assertEqual(status["operation"]["phase"], "rolled_back")
        self.assertEqual(status["runningVersion"], "0.2.1")
        self.assertEqual(sidecar.started_packages, ["0.2.2", "0.2.1"])
        switched.assert_awaited_once()
        self.assertTrue(any(e["msg"] == "新版本启动失败，已回滚至原版本" for e in self.logs.snapshot()))

    async def test_recover_restarts_last_healthy_package_when_offline(self):
        self.install_local("0.2.1")
        sidecar = FakeSidecar(None, running=False)
        switched = AsyncMock()
        updater = manager_mod.SidecarUpdateManager(
            mode="managed", data_dir=self.directory, sidecar=sidecar, logs=self.logs, on_switched=switched,
        )
        updater.mark_healthy_startup("0.2.1")
        before = updater.get_status()
        self.assertEqual(before["service"], "offline")
        self.assertTrue(before["can"]["recover"])

        with patch.object(manager_mod, "probe_sidecar_meta", AsyncMock(return_value={"apiMajor": 1, "ready": True})):
            await updater.start_recover(request_id="rec-1")
            await self.wait_done(updater)

        after = updater.get_status()
        self.assertEqual(after["service"], "online")
        self.assertEqual(after["runningVersion"], "0.2.1")
        self.assertEqual(after["operation"]["phase"], "succeeded")
        switched.assert_awaited_once()

        # 在线状态下再次 recover 须被锁内前置条件拒绝。
        with self.assertRaises(manager_mod.UpdateActionError) as raised:
            await updater.start_recover(request_id="rec-2")
        self.assertEqual(raised.exception.code, "already_online")

    async def test_manual_check_reuses_inflight_background_check(self):
        self.install_local("0.2.0")
        self.release("0.2.2")
        sidecar = FakeSidecar("0.2.0")
        updater = manager_mod.SidecarUpdateManager(mode="managed", data_dir=self.directory, sidecar=sidecar, logs=self.logs)
        updater.mark_healthy_startup("0.2.0")

        gate = asyncio.Event()
        orig_latest = manager_mod._latest_release

        async def slow_latest(http):
            await gate.wait()
            return await orig_latest(http)

        with patch.object(manager_mod, "_latest_release", side_effect=slow_latest):
            updater.schedule_startup_check()
            bg_task = updater._task
            self.assertIsNotNone(bg_task)
            accepted = await updater.start_check(request_id="manual-join")
            self.assertIs(updater._task, bg_task)
            gate.set()
            await self.wait_done(updater)

        status = updater.get_status()
        self.assertEqual(status["operation"]["id"], accepted["operationId"])
        self.assertEqual(status["operation"]["phase"], "succeeded")
        self.assertEqual(status["candidate"]["version"], "0.2.2")
