import asyncio
from collections import deque
from contextlib import suppress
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
from time import time
import zlib

import httpx

from .log_buffer import AdapterLogBuffer, error_type, safe_code


UPSTREAM = "Stonogic086/youabode"
MIN_VERSION = (0, 2, 0)
MAX_EXCLUSIVE_VERSION = (0, 3, 0)
VERSION_RANGE = ">=0.2.0, <0.3.0"
RELEASES_URL = f"https://api.github.com/repos/{UPSTREAM}/releases?per_page=20"
UPDATE_CHECK_INTERVAL_SECONDS = 12 * 3600
PROBE_TIMEOUT_SECONDS = 5
DOWNLOAD_TIMEOUT_SECONDS = 25
NODE_FALLBACK_PATHS = ("/usr/local/bin/node", "/opt/homebrew/bin/node", "/usr/bin/node") if os.name != "nt" else ()
MAX_BYTES = 4 * 1024 * 1024
UPSTREAM_FILES = (
    "index.mjs", "shared.mjs", "package.json", "LICENSE", "THIRD_PARTY_LICENSES.txt",
    "house-web/index.html", "house-web/app.js",
)
STABLE_VERSION_PATTERN = re.compile(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")
_ASSET_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")


class ManagedSidecarError(RuntimeError):
    def __init__(self, *args, reason: str | None = None):
        super().__init__(*args)
        self.reason = reason


def _stable_version(version: str) -> tuple[int, int, int] | None:
    match = STABLE_VERSION_PATTERN.fullmatch(version)
    if match is None:
        return None
    try:
        major, minor, patch = map(int, match.groups())
    except ValueError:
        return None
    return major, minor, patch


def parse_compatible_version(tag: str) -> tuple[tuple[int, int, int], str] | None:
    if not isinstance(tag, str) or not tag.startswith("v"):
        return None
    version = tag[1:]
    parsed = _stable_version(version)
    if parsed is not None and MIN_VERSION <= parsed < MAX_EXCLUSIVE_VERSION:
        return parsed, version
    return None


def asset_url(version: str) -> str:
    return f"https://github.com/{UPSTREAM}/releases/download/v{version}/youabode-{version}.tgz"


async def _latest_release(http: httpx.AsyncClient) -> tuple[tuple[int, int, int], str, int, str]:
    async with asyncio.timeout(PROBE_TIMEOUT_SECONDS):
        releases = (await http.get(RELEASES_URL, timeout=PROBE_TIMEOUT_SECONDS)).raise_for_status().json()
    if not isinstance(releases, list):
        raise ValueError

    latest = None
    for release in releases:
        if not isinstance(release, dict) or release.get("draft") or release.get("prerelease"):
            continue
        candidate = parse_compatible_version(release.get("tag_name"))
        assets = release.get("assets")
        if candidate is None or not isinstance(assets, list):
            continue
        parsed, version = candidate
        if latest is not None and parsed <= latest[0]:
            continue
        for asset in assets:
            if not isinstance(asset, dict) or asset.get("name") != f"youabode-{version}.tgz":
                continue
            size, digest = asset.get("size"), asset.get("digest")
            if (type(size) is int and 0 < size <= MAX_BYTES
                    and isinstance(digest, str) and _ASSET_DIGEST.fullmatch(digest)):
                latest = parsed, version, size, digest
                break
    if latest is None:
        raise ValueError
    return latest


async def _download(http: httpx.AsyncClient, version: str, size: int, digest: str) -> bytes:
    body = bytearray()
    async with asyncio.timeout(DOWNLOAD_TIMEOUT_SECONDS):
        async with http.stream("GET", asset_url(version), timeout=DOWNLOAD_TIMEOUT_SECONDS) as response:
            response.raise_for_status()
            async for chunk in response.aiter_bytes():
                if len(body) + len(chunk) > size:
                    raise ValueError("upstream asset exceeds expected size")
                body.extend(chunk)
    if len(body) != size or "sha256:" + hashlib.sha256(body).hexdigest() != digest:
        raise ValueError("upstream asset digest mismatch")
    return bytes(body)


def _unpack(data: bytes, target: Path, version: str) -> None:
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
    if not isinstance(manifest, dict) or (manifest.get("name"), manifest.get("version")) != ("youabode", version):
        raise ValueError("invalid upstream package identity")


def _complete_package(package: Path) -> bool:
    return not package.is_symlink() and package.is_dir() and all(
        (package / name).is_file() for name in UPSTREAM_FILES
    )


def _cached_packages(cache: Path) -> list[tuple[tuple[int, int, int], Path]]:
    packages = []
    for package in cache.iterdir():
        parsed = _stable_version(package.name)
        if parsed is not None and _complete_package(package):
            packages.append((parsed, package))
    return packages


def _latest_compatible_cache(packages: list[tuple[tuple[int, int, int], Path]]) -> tuple[tuple[int, int, int], Path] | None:
    return max((item for item in packages if MIN_VERSION <= item[0] < MAX_EXCLUSIVE_VERSION), default=None)


def _read_update_check(cache: Path) -> int | None:
    try:
        data = json.loads((cache / ".update-check.json").read_bytes())
    except (OSError, ValueError, RecursionError):
        return None
    checked_at = data.get("checkedAt") if isinstance(data, dict) else None
    return checked_at if type(checked_at) is int and checked_at > 0 else None


def _write_update_check(cache: Path, checked_at: int) -> None:
    with TemporaryDirectory(dir=cache) as temporary:
        staged = Path(temporary) / ".update-check.json"
        staged.write_text(json.dumps({"checkedAt": checked_at}), encoding="utf-8")
        staged.replace(cache / staged.name)


def _install(data: bytes, package: Path) -> None:
    with TemporaryDirectory(dir=package.parent) as temporary:
        staged = Path(temporary) / "package"
        _unpack(data, staged, package.name)
        if package.is_dir() and not package.is_symlink() and not _complete_package(package):
            package.rename(Path(temporary) / "incomplete")
        try:
            staged.rename(package)
        except OSError:
            if not _complete_package(package):
                raise


async def _runtime(data_dir: Path, logs: AdapterLogBuffer | None = None, now: int | None = None) -> tuple[Path, str]:
    cache = data_dir / "runtime"
    current_now = int(time()) if now is None else int(now)
    cached = None
    try:
        cache.mkdir(parents=True, exist_ok=True)
        cached = _latest_compatible_cache(_cached_packages(cache))
        if cached is not None:
            checked_at = _read_update_check(cache)
            if checked_at is not None and 0 <= current_now - checked_at < UPDATE_CHECK_INTERVAL_SECONDS:
                package = cached[1]
                return package / "index.mjs", package.name

        async with httpx.AsyncClient(follow_redirects=True) as http:
            latest, version, size, digest = await _latest_release(http)
            cached = _latest_compatible_cache(_cached_packages(cache))
            if cached is not None and latest <= cached[0]:
                _write_update_check(cache, current_now)
                package = cached[1]
                return package / "index.mjs", package.name
            data = await _download(http, version, size, digest)

        packages = _cached_packages(cache)
        cached = _latest_compatible_cache(packages)
        if cached is not None and latest <= cached[0]:
            package = cached[1]
        else:
            package = cache / version
            _install(data, package)
        _write_update_check(cache, current_now)
    except (httpx.HTTPError, OSError, EOFError, tarfile.TarError, zlib.error, KeyError, ValueError, RecursionError) as exc:
        try:
            cached = _latest_compatible_cache(_cached_packages(cache))
        except OSError:
            pass
        if cached is None:
            raise ManagedSidecarError(
                f"无法下载或校验筑由上游（兼容版本 {VERSION_RANGE}），请检查网络后重载插件",
                reason="download_failed",
            ) from exc
        package = cached[1]
        if logs is not None:
            logs.record("runtime_check_failed", version=package.name, reason=error_type(exc))
        return package / "index.mjs", package.name

    if cached is not None and package != cached[1]:
        for old_version, old_package in packages:
            if old_version < latest:
                shutil.rmtree(old_package, ignore_errors=True)
        if logs is not None:
            logs.record("runtime_upgraded", fromVersion=cached[1].name, toVersion=package.name)
    return package / "index.mjs", package.name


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
        raise ManagedSidecarError("筑由本地凭证无法读取，请检查插件数据目录", reason="invalid_credentials")
    return token


async def _node_executable() -> tuple[str, str]:
    executable = shutil.which("node")
    paths = [executable] if executable else []
    paths.extend(path for path in NODE_FALLBACK_PATHS if os.path.isfile(path) and os.access(path, os.X_OK))
    candidates = {}
    for path in paths:
        try:
            real_path = os.path.realpath(path)
        except OSError:
            real_path = path
        candidates.setdefault(real_path, path)

    if not candidates:
        raise ManagedSidecarError(
            "缺少 Node.js。请使用 AstrBot 官方 Docker 或安装 Node.js 22.19 / 24 以上版本",
            reason="node_not_found",
        )

    for executable in candidates.values():
        try:
            process = await asyncio.create_subprocess_exec(
                executable, "--version", stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            )
            try:
                output, _ = await asyncio.wait_for(process.communicate(), timeout=PROBE_TIMEOUT_SECONDS)
            except (TimeoutError, asyncio.CancelledError):
                if process.returncode is None:
                    with suppress(OSError):
                        process.kill()
                with suppress(OSError):
                    await process.wait()
                raise
        except (OSError, TimeoutError):
            continue
        match = re.fullmatch(rb"v(\d+)\.(\d+)\.\d+\s*", output)
        if process.returncode == 0 and match:
            major, minor = map(int, match.groups())
            if major >= 24 or major == 22 and minor >= 19:
                return executable, output.decode("ascii").strip()
    raise ManagedSidecarError(
        "当前 Node.js 版本不受支持，请使用 Node.js 22.19 / 24 以上版本",
        reason="node_version_unsupported",
    )


class ManagedSidecar:
    def __init__(self, logs: AdapterLogBuffer | None = None):
        self.logs = logs if logs is not None else AdapterLogBuffer()
        self._process: asyncio.subprocess.Process | None = None
        self._stderr_task: asyncio.Task | None = None
        self._stderr = deque(maxlen=4)
        self._ready = False
        self.version: str | None = None

    async def start(self, data_dir: Path) -> tuple[str, str]:
        self._stderr.clear()
        step = "node"
        try:
            node, node_version = await _node_executable()
            step = "download"
            entry, sidecar_version = await _runtime(data_dir, self.logs)
            self.version = sidecar_version
            step = "credentials"
            token = _token(data_dir)
            self.logs.protect(credential=token, data_dir=data_dir)
            env = {key: value for key, value in os.environ.items() if key not in {"NODE_OPTIONS", "NODE_PATH"}}
            step = "spawn"
            self._process = await asyncio.create_subprocess_exec(
                node, str(Path(__file__).with_name("managed_sidecar.mjs")), str(entry), str(data_dir / "house"),
                env={**env, "HOUSE_API_TOKEN": token}, stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
            self._stderr_task = asyncio.create_task(self._read_stderr(self._process))
            step = "ready"
            line = await asyncio.wait_for(self._process.stdout.readline(), timeout=12)
            url = line.decode("ascii").strip()
            if not re.fullmatch(r"http://127\.0\.0\.1:[1-9][0-9]{0,4}", url):
                raise ValueError("unexpected sidecar startup result")
            self._ready = True
            self.logs.record("started", nodeVersion=node_version, port=int(url.rsplit(":", 1)[1]), version=sidecar_version)
            return url, token
        except (OSError, TimeoutError, ValueError, ManagedSidecarError) as exc:
            await self.close()
            reason = exc.reason if isinstance(exc, ManagedSidecarError) and exc.reason else error_type(exc)
            self.logs.record("startup_failed", step=step, reason=reason, stderr=" | ".join(self._stderr) or None)
            if isinstance(exc, ManagedSidecarError):
                raise
            raise ManagedSidecarError("筑由本地运行时启动失败，请检查插件数据目录后重载") from exc
        except asyncio.CancelledError:
            await self.close()
            raise

    async def _read_stderr(self, process) -> None:
        line = bytearray()
        truncated = False
        while chunk := await process.stderr.read(4096):
            for index, part in enumerate(chunk.split(b"\n")):
                if index:
                    if line or truncated:
                        self._record_stderr(line, truncated)
                    line.clear()
                    truncated = False
                if not truncated:
                    if len(line) + len(part) <= 4096:
                        line.extend(part)
                    else:
                        line.clear()
                        truncated = True
        if line or truncated:
            self._record_stderr(line, truncated)
        code = await process.wait()
        if self._process is process and self._ready:
            self.logs.sidecar_stderr("error" if code else "warn", "unexpected_exit", exit_code=code)

    def _record_stderr(self, line: bytearray, truncated: bool) -> None:
        try:
            data = None if truncated else json.loads(line)
        except (ValueError, RecursionError):
            data = None
        if not isinstance(data, dict) or data.get("level") not in ("warn", "error"):
            summary = "oversized_stderr" if truncated else "unstructured_stderr"
            self.logs.sidecar_stderr("warn", summary)
        else:
            status = data.get("status")
            code = safe_code(data.get("code"))
            kind = data.get("summary")
            module = data.get("module")
            if type(status) is int and 400 <= status <= 599:
                summary = f"HTTP {status}"
            elif kind in ("startup_failed", "close_failed"):
                summary = kind
            elif module in ("sidecar", "storage", "http", "l2"):
                summary = module
            else:
                summary = "structured_stderr"
            if code:
                summary += f" {code}"
            self.logs.sidecar_stderr(data["level"], summary, req=data.get("req"), scope=data.get("scope"))
        self._stderr.append(summary)

    async def close(self) -> None:
        self.version = None
        process, self._process = self._process, None
        reader, self._stderr_task = self._stderr_task, None
        self._ready = False
        if process is None:
            return
        process.stdin.close()
        try:
            try:
                await asyncio.wait_for(process.wait(), timeout=5)
            except TimeoutError:
                if process.returncode is None:
                    process.kill()
                await process.wait()
        finally:
            if reader is not None:
                try:
                    await asyncio.wait_for(reader, timeout=1)
                except TimeoutError:
                    pass
