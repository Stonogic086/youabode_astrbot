import json
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from time import time_ns


STATE_FILENAME = ".update-state.json"
LEGACY_STAMP_FILENAME = ".update-check.json"
SNOOZE_DURATION_MS = 24 * 3600 * 1000
MAX_STATE_BYTES = 64 * 1024
MAX_ASSET_BYTES = 4 * 1024 * 1024
_VERSION_RE = re.compile(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")
_DIGEST_RE = re.compile(r"sha256:[0-9a-f]{64}")


def now_ms() -> int:
    return time_ns() // 1_000_000


def _valid_version(value: object) -> str | None:
    return value if isinstance(value, str) and _VERSION_RE.fullmatch(value) else None


def _valid_ts(value: object) -> int | None:
    return value if type(value) is int and value > 0 else None


def _valid_digest(value: object) -> str | None:
    return value if isinstance(value, str) and _DIGEST_RE.fullmatch(value) else None


def default_state() -> dict:
    return {
        "version": 1,
        "lastAttemptAt": None,
        "lastCheckedAt": None,
        "lastCheckOk": None,
        "lastHealthyVersion": None,
        "previousHealthyVersion": None,
        "knownRelease": None,
        "verifiedPackages": {},
        "snoozedUntil": {},
        "ignoredVersions": [],
        "pendingSwitch": None,
    }


def _normalize_release(raw: object) -> dict | None:
    if not isinstance(raw, dict):
        return None
    version = _valid_version(raw.get("version"))
    size = raw.get("size")
    digest = _valid_digest(raw.get("digest"))
    if version is None or type(size) is not int or not (0 < size <= MAX_ASSET_BYTES) or digest is None:
        return None
    return {
        "version": version,
        "size": size,
        "digest": digest,
        "candidateId": f"{version}:{digest}",
    }


def _normalize_pending(raw: object) -> dict | None:
    if not isinstance(raw, dict):
        return None
    to_version = _valid_version(raw.get("toVersion"))
    started_at = _valid_ts(raw.get("startedAt"))
    if to_version is None or started_at is None:
        return None
    from_version = _valid_version(raw.get("fromVersion"))
    return {"fromVersion": from_version, "toVersion": to_version, "startedAt": started_at}


def _read_json_bounded(path: Path) -> object:
    if path.stat().st_size > MAX_STATE_BYTES:
        return None
    return json.loads(path.read_bytes())


def _read_legacy_checked_at_ms(cache: Path) -> int | None:
    try:
        data = _read_json_bounded(cache / LEGACY_STAMP_FILENAME)
    except (OSError, ValueError, RecursionError):
        return None
    checked_at = data.get("checkedAt") if isinstance(data, dict) else None
    return checked_at * 1000 if type(checked_at) is int and checked_at > 0 else None


def load_update_state(cache: Path) -> dict:
    state = default_state()
    path = cache / STATE_FILENAME
    raw = None
    try:
        raw = _read_json_bounded(path)
    except (OSError, ValueError, RecursionError):
        raw = None

    if not isinstance(raw, dict):
        legacy_ms = _read_legacy_checked_at_ms(cache)
        if legacy_ms is not None:
            state["lastCheckedAt"] = legacy_ms
            state["lastAttemptAt"] = legacy_ms
            state["lastCheckOk"] = True
        return state

    state["lastAttemptAt"] = _valid_ts(raw.get("lastAttemptAt"))
    state["lastCheckedAt"] = _valid_ts(raw.get("lastCheckedAt"))
    state["lastCheckOk"] = raw.get("lastCheckOk") if type(raw.get("lastCheckOk")) is bool else None
    state["lastHealthyVersion"] = _valid_version(raw.get("lastHealthyVersion"))
    state["previousHealthyVersion"] = _valid_version(raw.get("previousHealthyVersion"))
    state["knownRelease"] = _normalize_release(raw.get("knownRelease"))
    state["pendingSwitch"] = _normalize_pending(raw.get("pendingSwitch"))

    raw_verified = raw.get("verifiedPackages")
    if isinstance(raw_verified, dict):
        state["verifiedPackages"] = {
            ver: digest
            for ver, digest in raw_verified.items()
            if _valid_version(ver) is not None and _valid_digest(digest) is not None
        }
    raw_snooze = raw.get("snoozedUntil")
    if isinstance(raw_snooze, dict):
        state["snoozedUntil"] = {
            ver: ts
            for ver, ts in raw_snooze.items()
            if _valid_version(ver) is not None and _valid_ts(ts) is not None
        }
    raw_ignored = raw.get("ignoredVersions")
    if isinstance(raw_ignored, list):
        seen = []
        for ver in raw_ignored:
            if _valid_version(ver) is not None and ver not in seen:
                seen.append(ver)
        state["ignoredVersions"] = seen
    return state


def save_update_state(cache: Path, state: dict) -> None:
    cache.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(state, ensure_ascii=False, indent=2)
    with TemporaryDirectory(dir=cache) as temporary:
        staged = Path(temporary) / STATE_FILENAME
        with staged.open("w", encoding="utf-8") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(staged, cache / STATE_FILENAME)


def compute_notice(state: dict, candidate: dict | None, current_ms: int) -> str:
    if candidate is None:
        return "none"
    version = candidate["version"]
    if version in state.get("ignoredVersions", ()):
        return "ignored"
    until = state.get("snoozedUntil", {}).get(version)
    if type(until) is int and until > current_ms:
        return "snoozed"
    return "eligible"
