import asyncio
import hashlib
import io
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import tarfile
from tempfile import TemporaryDirectory

import httpx


VERSION = "0.1.1"
RELEASE_TAG = f"v{VERSION}"
UPSTREAM = "Stonogic086/youabode"
ASSET = f"youabode-{VERSION}.tgz"
RELEASE_URL = f"https://api.github.com/repos/{UPSTREAM}/releases/tags/{RELEASE_TAG}"
ASSET_URL = f"https://github.com/{UPSTREAM}/releases/download/{RELEASE_TAG}/{ASSET}"
MAX_BYTES = 4 * 1024 * 1024
UPSTREAM_FILES = (
    "index.mjs", "shared.mjs", "package.json", "LICENSE", "THIRD_PARTY_LICENSES.txt",
    "house-web/index.html", "house-web/app.js",
)


class ManagedSidecarError(RuntimeError):
    pass


async def _download() -> bytes:
    try:
        async with asyncio.timeout(25), httpx.AsyncClient(timeout=10, follow_redirects=True) as http:
            release = (await http.get(RELEASE_URL)).raise_for_status().json()
            if release.get("tag_name") != RELEASE_TAG:
                raise ValueError("unexpected release tag")
            asset = next(item for item in release["assets"] if item.get("name") == ASSET)
            digest = asset.get("digest") or ""
            size = asset.get("size")
            if type(size) is not int or not 0 < size <= MAX_BYTES or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
                raise ValueError("invalid release asset metadata")
            body = bytearray()
            async with http.stream("GET", ASSET_URL) as response:
                response.raise_for_status()
                async for chunk in response.aiter_bytes():
                    body.extend(chunk)
                    if len(body) > size:
                        raise ValueError("upstream asset exceeds expected size")
            if len(body) != size or "sha256:" + hashlib.sha256(body).hexdigest() != digest:
                raise ValueError("upstream asset digest mismatch")
            return bytes(body)
    except (httpx.HTTPError, TimeoutError, AttributeError, KeyError, TypeError, ValueError, StopIteration) as exc:
        raise ManagedSidecarError(f"无法下载或校验筑由上游 {RELEASE_TAG}，请检查网络后重载插件") from exc


def _unpack(data: bytes, target: Path) -> None:
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
        for name in UPSTREAM_FILES:
            member = archive.getmember(f"package/{name}")
            if not member.isfile() or not 0 < member.size <= MAX_BYTES:
                raise ValueError("invalid upstream archive member")
            path = target / name
            path.parent.mkdir(parents=True, exist_ok=True)
            with archive.extractfile(member) as source, path.open("wb") as destination:
                shutil.copyfileobj(source, destination)
    manifest = json.loads((target / "package.json").read_bytes())
    if (manifest.get("name"), manifest.get("version")) != ("youabode", VERSION):
        raise ValueError("invalid upstream package identity")


async def _runtime(data_dir: Path) -> Path:
    cache = data_dir / "runtime"
    cache.mkdir(parents=True, exist_ok=True)
    package = cache / VERSION
    if not all((package / name).is_file() for name in UPSTREAM_FILES):
        data = await _download()
        try:
            with TemporaryDirectory(dir=cache) as temporary:
                staged = Path(temporary) / "package"
                _unpack(data, staged)
                try:
                    staged.rename(package)
                except OSError:
                    if not all((package / name).is_file() for name in UPSTREAM_FILES):
                        raise
        except (OSError, tarfile.TarError, AttributeError, KeyError, ValueError) as exc:
            raise ManagedSidecarError("筑由上游安装包无法解包或写入，请检查插件数据目录后重载") from exc
    return package / "index.mjs"


def _token(data_dir: Path) -> str:
    path = data_dir / "sidecar.key"
    if not path.exists():
        with TemporaryDirectory(dir=data_dir) as temporary:
            staged = Path(temporary) / "key"
            with os.fdopen(os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as stream:
                stream.write(secrets.token_urlsafe(32))
            try:
                os.link(staged, path)
            except FileExistsError:
                pass
    token = path.read_text(encoding="ascii")
    if not re.fullmatch(r"[A-Za-z0-9_-]{43}", token):
        raise ManagedSidecarError("筑由本地凭证无法读取，请检查插件数据目录")
    return token


async def _node_executable() -> str:
    executable = shutil.which("node")
    if not executable:
        raise ManagedSidecarError("缺少 Node.js。请使用 AstrBot 官方 Docker 或安装 Node.js 22.19 / 24 以上版本")
    process = await asyncio.create_subprocess_exec(
        executable, "--version", stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        output, _ = await asyncio.wait_for(process.communicate(), timeout=5)
    except (TimeoutError, asyncio.CancelledError):
        if process.returncode is None:
            process.kill()
        await process.wait()
        raise
    match = re.fullmatch(rb"v(\d+)\.(\d+)\.\d+\s*", output)
    if process.returncode == 0 and match:
        major, minor = map(int, match.groups())
        if major >= 24 or major == 22 and minor >= 19:
            return executable
    raise ManagedSidecarError("当前 Node.js 版本不受支持，请使用 Node.js 22.19 / 24 以上版本")


class ManagedSidecar:
    def __init__(self):
        self._process: asyncio.subprocess.Process | None = None

    async def start(self, data_dir: Path) -> tuple[str, str]:
        try:
            node = await _node_executable()
            entry = await _runtime(data_dir)
            token = _token(data_dir)
            env = {key: value for key, value in os.environ.items() if key not in {"NODE_OPTIONS", "NODE_PATH"}}
            self._process = await asyncio.create_subprocess_exec(
                node, str(Path(__file__).with_name("managed_sidecar.mjs")), str(entry), str(data_dir / "house"),
                env={**env, "HOUSE_API_TOKEN": token}, stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            )
            line = await asyncio.wait_for(self._process.stdout.readline(), timeout=12)
            url = line.decode("ascii").strip()
            if not re.fullmatch(r"http://127\.0\.0\.1:[1-9][0-9]{0,4}", url):
                raise ValueError("unexpected sidecar startup result")
            return url, token
        except (OSError, TimeoutError, ValueError) as exc:
            await self.close()
            raise ManagedSidecarError("筑由本地运行时启动失败，请检查插件数据目录后重载") from exc
        except asyncio.CancelledError:
            await self.close()
            raise

    async def close(self) -> None:
        process, self._process = self._process, None
        if process is None:
            return
        process.stdin.close()
        try:
            await asyncio.wait_for(process.wait(), timeout=5)
        except TimeoutError:
            if process.returncode is None:
                process.kill()
            await process.wait()
