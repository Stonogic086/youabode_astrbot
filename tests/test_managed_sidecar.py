import asyncio
import hashlib
import io
import json
from pathlib import Path
import shutil
import tarfile
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock, Mock, patch

import httpx

from _package import load_test_package

load_test_package()
from youabode_astrbot import managed_sidecar as runtime
from youabode_astrbot.log_buffer import AdapterLogBuffer


START_TIME = 1_700_000_000
INSTALL_ERROR = "无法下载或校验筑由上游（兼容版本 >=0.2.0, <0.3.0），请检查网络后重载插件"


class ManagedSidecarTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.cache = self.directory / "runtime"
        self.stamp = self.cache / ".update-check.json"
        self.logs = AdapterLogBuffer()
        self.requests = []
        self.releases = []
        self.assets = {}
        self.probe = Mock(side_effect=lambda: httpx.Response(200, json=self.releases))

        def respond(request):
            self.requests.append(str(request.url))
            self.assertEqual(request.method, "GET")
            if str(request.url) == runtime.RELEASES_URL:
                self.assertEqual(request.extensions["timeout"]["read"], 5)
                return self.probe()
            self.assertEqual(request.extensions["timeout"]["read"], 25)
            return httpx.Response(200, content=self.assets[str(request.url)])

        client = httpx.AsyncClient
        self.enterContext(patch.object(httpx, "AsyncClient", side_effect=lambda **kwargs: client(
            transport=httpx.MockTransport(respond), **kwargs,
        )))

    def archive(self, version):
        stream = io.BytesIO()
        with tarfile.open(fileobj=stream, mode="w:gz") as archive:
            for path in (*runtime.UPSTREAM_FILES, "../../outside"):
                body = b"fixture"
                if path == "package.json":
                    body = json.dumps({"name": "youabode", "version": version}).encode()
                member = tarfile.TarInfo(f"package/{path}")
                member.size = len(body)
                archive.addfile(member, io.BytesIO(body))
        return stream.getvalue()

    def asset_url(self, version):
        return f"https://github.com/Stonogic086/youabode/releases/download/v{version}/youabode-{version}.tgz"

    def release(self, version, *, data=None, **metadata):
        data = self.archive(version) if data is None else data
        self.assets[self.asset_url(version)] = data
        release = {"tag_name": f"v{version}", "draft": False, "prerelease": False, "assets": [{
            "name": f"youabode-{version}.tgz", "size": len(data),
            "digest": "sha256:" + hashlib.sha256(data).hexdigest(),
            "browser_download_url": "https://asset.invalid/ignored.tgz",
        }], **metadata}
        self.releases.append(release)
        return release

    async def install_baseline(self):
        self.release("0.2.0")
        result = await runtime._runtime(self.directory, self.logs, now=START_TIME)
        self.requests.clear()
        return result

    async def test_selects_highest_compatible_stable_release_with_valid_asset(self):
        self.release("0.3.0")
        self.release("0.2.1-beta.1", prerelease=True)
        self.release("0.2.2", draft=True)
        self.release("0.2.8", prerelease=True)
        self.release("0.1.1")
        self.release("0.2.1")
        self.release("0.2.0")
        self.release("0.02.9")
        self.release("0.2.9+build")
        self.release("0.2.9", tag_name="0.2.9")
        self.release("0.2.10", assets=[])
        self.release("0.2.11")["assets"][0]["digest"] = "sha256:" + "A" * 64
        entry, version = await runtime._runtime(self.directory, now=START_TIME)
        self.assertEqual((entry, version), (self.cache / "0.2.1" / "index.mjs", "0.2.1"))
        self.assertEqual(self.requests, [runtime.RELEASES_URL, self.asset_url("0.2.1")])

    async def test_install_caches_validated_package_and_keeps_token_on_reload(self):
        first = await self.install_baseline()
        self.assertTrue(first[0].is_file())
        self.assertFalse((self.cache / "outside").exists())
        self.assertEqual(json.loads(self.stamp.read_text()), {"checkedAt": START_TIME})
        token = runtime._token(self.directory)
        second = await runtime._runtime(self.directory, now=START_TIME + 12 * 3600 - 1)
        self.assertEqual(first, second)
        self.assertEqual(runtime._token(self.directory), token)
        self.assertEqual(self.requests, [])

    async def test_rejects_invalid_release_assets_without_leaving_files(self):
        data = self.archive("0.2.0")
        for metadata, content, expected_download in (
            (None, data, False),
            ({"size": runtime.MAX_BYTES + 1}, data, False),
            ({"size": True}, data, False),
            ({"size": len(data) - 1}, data, True),
            ({"size": len(data) + 1}, data, True),
            ({"digest": "sha256:" + "0" * 64}, data, True),
            ({}, self.archive("0.2.9"), True),
            ({}, b"not a tar archive", True),
        ):
            with self.subTest(metadata=metadata, expected_download=expected_download, size=len(content)):
                self.requests.clear()
                self.releases.clear()
                release = self.release("0.2.0", data=content)
                if metadata is None:
                    release["assets"].clear()
                else:
                    release["assets"][0].update(metadata)
                with self.assertRaises(runtime.ManagedSidecarError) as raised:
                    await runtime._runtime(self.directory, now=START_TIME)
                self.assertEqual(str(raised.exception), INSTALL_ERROR)
                self.assertEqual(list(self.cache.iterdir()), [])
                expected = [runtime.RELEASES_URL]
                if expected_download:
                    expected.append(self.asset_url("0.2.0"))
                self.assertEqual(self.requests, expected)

    async def test_upgrades_at_interval_and_removes_older_cache(self):
        old_entry, old_version = await self.install_baseline()
        self.release("0.2.2")
        now = START_TIME + 12 * 3600
        entry, version = await runtime._runtime(self.directory, self.logs, now=now)
        self.assertEqual((entry, version), (self.cache / "0.2.2" / "index.mjs", "0.2.2"))
        self.assertTrue(entry.is_file())
        self.assertFalse(old_entry.parent.exists())
        self.assertEqual(json.loads(self.stamp.read_text()), {"checkedAt": now})
        self.assertEqual(self.requests, [runtime.RELEASES_URL, self.asset_url("0.2.2")])
        log, = self.logs.snapshot()
        self.assertEqual((log["level"], log["msg"], log["meta"]), (
            "info", "内置 Sidecar 已自动升级", {"fromVersion": old_version, "toVersion": version},
        ))

    async def test_keeps_highest_complete_compatible_cache_when_remote_is_older(self):
        await self.install_baseline()
        for version in ("0.2.2", "0.2.10", "0.3.0", "0.2.020", "0.2.99-beta"):
            runtime._install(self.archive(version), self.cache / version)
        incomplete = self.cache / "0.2.20"
        incomplete.mkdir()
        (incomplete / "index.mjs").touch()
        now = START_TIME + 12 * 3600
        self.assertEqual(await runtime._runtime(self.directory, self.logs, now=now),
                         (self.cache / "0.2.10" / "index.mjs", "0.2.10"))
        self.assertEqual(self.requests, [runtime.RELEASES_URL])
        self.assertEqual(json.loads(self.stamp.read_text()), {"checkedAt": now})
        self.assertEqual(self.logs.snapshot(), [])

    async def test_replaces_incomplete_cache_at_selected_version(self):
        package = self.cache / "0.2.0"
        package.mkdir(parents=True)
        (package / "partial").touch()
        self.release("0.2.0")
        self.assertEqual(await runtime._runtime(self.directory, now=START_TIME), (package / "index.mjs", "0.2.0"))
        self.assertTrue(all((package / name).is_file() for name in runtime.UPSTREAM_FILES))
        self.assertEqual(set(self.cache.iterdir()), {self.stamp, package})
        self.assertFalse((package / "partial").exists())

    async def test_checks_again_when_timestamp_is_missing_invalid_or_in_future(self):
        cached = await self.install_baseline()
        self.stamp.unlink()
        for stamp in (None, "{", "[]", '{"checkedAt":true}', '{"checkedAt":0}',
                      '{"checkedAt":-1}', '{"checkedAt":1700000001}'):
            with self.subTest(stamp=stamp):
                self.requests.clear()
                if stamp is not None:
                    self.stamp.write_text(stamp)
                self.assertEqual(await runtime._runtime(self.directory, now=START_TIME), cached)
                self.assertEqual(self.requests, [runtime.RELEASES_URL])
                self.assertEqual(json.loads(self.stamp.read_text()), {"checkedAt": START_TIME})

    async def test_update_failures_keep_cache_and_allow_retry(self):
        cached = await self.install_baseline()
        data = self.archive("0.2.2")
        self.release("0.2.2", data=data)
        now = START_TIME + 12 * 3600
        for status, reason in ((500, "HTTPStatusError"), (403, "HTTPStatusError"), (429, "HTTPStatusError"),
                               (None, "ReadTimeout"), (200, "ValueError")):
            with self.subTest(status=status):
                self.probe.side_effect = None
                if status is None:
                    self.probe.side_effect = httpx.ReadTimeout("fixture-timeout")
                else:
                    self.probe.return_value = httpx.Response(status, json=self.releases)
                self.assets[self.asset_url("0.2.2")] = b"X" + data[1:]
                self.assertEqual(await runtime._runtime(self.directory, self.logs, now=now), cached)
                self.assertEqual(set(self.cache.iterdir()), {self.stamp, cached[0].parent})
                self.assertEqual(json.loads(self.stamp.read_text()), {"checkedAt": START_TIME})
                log = self.logs.snapshot()[-1]
                self.assertEqual((log["level"], log["msg"], log["meta"]), (
                    "warn", "内置 Sidecar 检查更新失败，已使用本地缓存", {"version": "0.2.0", "reason": reason},
                ))
        self.assets[self.asset_url("0.2.2")] = data
        self.assertEqual((await runtime._runtime(self.directory, self.logs, now=now))[1], "0.2.2")

    async def test_first_install_requires_a_usable_release(self):
        for response in (httpx.Response(500), httpx.Response(200, json={}), httpx.Response(200, json=[])):
            with self.subTest(status=response.status_code, text=response.text):
                self.probe.side_effect = None
                self.probe.return_value = response
                with self.assertRaises(runtime.ManagedSidecarError) as raised:
                    await runtime._runtime(self.directory, now=START_TIME)
                self.assertEqual(str(raised.exception), INSTALL_ERROR)
                self.assertEqual(raised.exception.reason, "download_failed")
                self.assertEqual(list(self.cache.iterdir()), [])

    async def test_missing_node_does_not_download_runtime(self):
        with patch.object(runtime.shutil, "which", return_value=None), \
                patch.object(runtime, "NODE_FALLBACK_PATHS", ()), \
                patch.object(runtime, "_runtime", AsyncMock()) as package:
            with self.assertRaisesRegex(runtime.ManagedSidecarError, "缺少 Node.js"):
                await runtime.ManagedSidecar(self.logs).start(self.directory)
            package.assert_not_awaited()
        log, = self.logs.snapshot()
        self.assertEqual((log["msg"], log["meta"]), (
            "内置 Sidecar 启动失败", {"step": "node", "reason": "node_not_found"},
        ))

    async def test_node_uses_standard_fallback_when_missing_from_path(self):
        fallback = "/usr/local/bin/node"
        process = Mock(returncode=0, communicate=AsyncMock(return_value=(b"v24.15.0\n", None)))
        with (
            patch.object(runtime.shutil, "which", return_value=None),
            patch.object(runtime, "NODE_FALLBACK_PATHS", (fallback,)),
            patch.object(runtime.os.path, "isfile", return_value=True),
            patch.object(runtime.os, "access", return_value=True) as access,
            patch.object(asyncio, "create_subprocess_exec", return_value=process) as spawn,
        ):
            self.assertEqual(await runtime._node_executable(), (fallback, "v24.15.0"))
        access.assert_called_once_with(fallback, runtime.os.X_OK)
        spawn.assert_awaited_once_with(
            fallback, "--version", stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )

    async def test_node_skips_unsupported_path_version_for_supported_fallback(self):
        executable = "/usr/bin/node"
        fallback = "/usr/local/bin/node"
        alias = "/opt/homebrew/bin/node"
        old = Mock(returncode=0, communicate=AsyncMock(return_value=(b"v18.20.0\n", None)))
        supported = Mock(returncode=0, communicate=AsyncMock(return_value=(b"v24.15.0\n", None)))
        with (
            patch.object(runtime.shutil, "which", return_value=executable),
            patch.object(runtime, "NODE_FALLBACK_PATHS", (alias, fallback, executable)),
            patch.object(runtime.os.path, "isfile", return_value=True),
            patch.object(runtime.os, "access", return_value=True),
            patch.object(runtime.os.path, "realpath", side_effect=lambda path: executable if path == alias else path),
            patch.object(asyncio, "create_subprocess_exec", side_effect=[old, supported]) as spawn,
        ):
            self.assertEqual(await runtime._node_executable(), (fallback, "v24.15.0"))
        self.assertEqual([probe.args for probe in spawn.await_args_list], [
            (executable, "--version"), (fallback, "--version"),
        ])

    async def test_unsupported_node_does_not_download_runtime(self):
        executable = "/usr/bin/node"
        fallback = "/usr/local/bin/node"
        process = Mock(returncode=0, communicate=AsyncMock(return_value=(b"v20.11.0\n", None)))
        with (
            patch.object(runtime.shutil, "which", return_value=executable),
            patch.object(runtime, "NODE_FALLBACK_PATHS", (fallback,)),
            patch.object(runtime.os.path, "isfile", return_value=True),
            patch.object(runtime.os, "access", return_value=True),
            patch.object(runtime.os.path, "realpath", side_effect=lambda path: path),
            patch.object(asyncio, "create_subprocess_exec", return_value=process) as spawn,
            patch.object(runtime, "_runtime", AsyncMock()) as package,
        ):
            with self.assertRaisesRegex(runtime.ManagedSidecarError, "版本不受支持") as raised:
                await runtime._node_executable()
            self.assertEqual(raised.exception.reason, "node_version_unsupported")
            with self.assertRaisesRegex(runtime.ManagedSidecarError, "版本不受支持"):
                await runtime.ManagedSidecar(self.logs).start(self.directory)
            package.assert_not_awaited()
        self.assertEqual(spawn.await_count, 4)
        log, = self.logs.snapshot()
        self.assertEqual((log["msg"], log["meta"]), (
            "内置 Sidecar 启动失败", {"step": "node", "reason": "node_version_unsupported"},
        ))

    @unittest.skipUnless(shutil.which("node"), "需要 Node.js 执行托管入口")
    async def test_stderr_is_drained_before_readiness_and_forwarded_safely(self):
        host = Mock()
        logs = AdapterLogBuffer(host_logger=host)
        managed = runtime.ManagedSidecar(logs)
        with TemporaryDirectory() as tmp:
            directory = Path(tmp)
            entry = directory / "fixture.mjs"
            entry.write_text(r"""
export async function createHouseSidecar({ log, onLog }) {
  await new Promise(resolve => process.stderr.write("fixture-private-noise".repeat(12_000) + "\n", resolve))
  log({ status: 409, requestId: "aabbccdd-ffff-4444-9999-000000000000", scopeHash: "0123456789abcdef" })
  onLog({ level: "warn", module: "http", req: "aabbccdd", scope: "01234567",
    meta: { status: 409, code: "stale_epoch", error: "fixture-private-error" } })
  return { url: "http://127.0.0.1:43210", async close() {} }
}
""", encoding="utf-8")
            with patch.object(runtime, "_runtime", AsyncMock(return_value=(entry, "0.2.1"))) as package:
                try:
                    url, token = await asyncio.wait_for(managed.start(directory), timeout=5)
                    self.assertEqual(url, "http://127.0.0.1:43210")
                    self.assertEqual(managed.version, "0.2.1")
                    package.assert_awaited_once_with(directory, logs)
                finally:
                    await managed.close()
            self.assertIsNone(managed.version)
            entries = logs.snapshot()
            started, = [row for row in entries if row["msg"] == "内置 Sidecar 已启动"]
            self.assertEqual(started["meta"]["version"], "0.2.1")
            matched = [row for row in entries if row.get("req") == "aabbccdd"]
            self.assertEqual(len(matched), 1)
            self.assertEqual(matched[0]["scope"], "01234567")
            self.assertEqual(matched[0]["meta"], {"summary": "HTTP 409 stale_epoch"})
            host.warning.assert_any_call(
                "[youabode.core/sidecar] 内置 Sidecar 运行异常 req=aabbccdd scope=01234567 summary=HTTP 409 stale_epoch",
            )
            for private in (token, "fixture-private-noise", "fixture-private-error"):
                self.assertNotIn(private, str(entries))
