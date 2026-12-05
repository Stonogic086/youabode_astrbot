import hashlib
import importlib
import io
import json
from pathlib import Path
import tarfile
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock, patch

import httpx

from test_plugin import _load_plugin


class ManagedSidecarTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.main = _load_plugin()
        self.runtime = importlib.import_module("astrbot_plugin_youabode.managed_sidecar")

    def archive(self, *, version=None):
        stream = io.BytesIO()
        with tarfile.open(fileobj=stream, mode="w:gz") as archive:
            for path in (*self.runtime.UPSTREAM_FILES, "../../outside"):
                body = b"fixture"
                if path == "package.json":
                    body = json.dumps({"name": "youabode", "version": version or self.runtime.VERSION}).encode()
                member = tarfile.TarInfo(f"package/{path}")
                member.size = len(body)
                archive.addfile(member, io.BytesIO(body))
        return stream.getvalue()

    async def test_install_caches_validated_package_and_keeps_token_on_reload(self):
        data = self.archive()
        with TemporaryDirectory() as tmp, patch.object(self.runtime, "_download", AsyncMock(return_value=data)) as fetch:
            directory = Path(tmp)
            first = await self.runtime._runtime(directory)
            second = await self.runtime._runtime(directory)
            self.assertEqual(first, second)
            self.assertTrue(first.is_file())
            self.assertFalse((directory / "runtime" / "outside").exists())
            self.assertEqual(self.runtime._token(directory), self.runtime._token(directory))
            fetch.assert_awaited_once()

    async def test_wrong_version_leaves_no_cached_runtime(self):
        data = self.archive(version="0.1.0")
        with TemporaryDirectory() as tmp, patch.object(self.runtime, "_download", AsyncMock(return_value=data)):
            directory = Path(tmp)
            with self.assertRaises(self.runtime.ManagedSidecarError):
                await self.runtime._runtime(directory)
            self.assertEqual(list((directory / "runtime").iterdir()), [])

    async def test_github_asset_requires_matching_sha256(self):
        data = self.archive()
        digest = hashlib.sha256(data).hexdigest()
        asset_content = data

        def response(request):
            if str(request.url) == self.runtime.RELEASE_URL:
                return httpx.Response(200, json={"tag_name": self.runtime.RELEASE_TAG, "assets": [{
                    "name": self.runtime.ASSET, "digest": "sha256:" + digest, "size": len(data),
                }]})
            self.assertEqual(str(request.url), self.runtime.ASSET_URL)
            return httpx.Response(200, content=asset_content)

        client = httpx.AsyncClient
        with patch.object(httpx, "AsyncClient", side_effect=lambda **kwargs: client(
            transport=httpx.MockTransport(response), **kwargs,
        )):
            self.assertEqual(await self.runtime._download(), data)
            asset_content = b"X" + data[1:]
            with self.assertRaises(self.runtime.ManagedSidecarError):
                await self.runtime._download()

    async def test_missing_node_does_not_download_runtime(self):
        with TemporaryDirectory() as tmp, patch.object(self.runtime.shutil, "which", return_value=None), \
                patch.object(self.runtime, "_runtime", AsyncMock()) as package:
            with self.assertRaisesRegex(self.runtime.ManagedSidecarError, "缺少 Node.js"):
                await self.runtime.ManagedSidecar().start(Path(tmp))
            package.assert_not_awaited()
