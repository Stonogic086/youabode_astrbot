import json
from pathlib import Path
import unittest
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from _package import load_test_package

load_test_package()
from youabode_astrbot.log_buffer import AdapterLogBuffer


class LogBufferTests(unittest.IsolatedAsyncioTestCase):
    async def test_retains_300_entries_and_limits_slow_subscribers(self):
        host = Mock()
        logs = AdapterLogBuffer(host_logger=host)
        logs.set_debug(True)
        async with logs.subscribe() as queue:
            for elapsed in range(320):
                logs.record("request_ok", route="/v1/meta", elapsedMs=elapsed)
            self.assertEqual(queue.qsize(), 300)
            self.assertEqual(queue.get_nowait()["meta"]["elapsedMs"], 20)
        snapshot = logs.snapshot()
        self.assertEqual(len(snapshot), 300)
        self.assertEqual(snapshot[-1]["meta"]["elapsedMs"], 319)
        snapshot[-1]["meta"].clear()
        self.assertEqual(logs.snapshot()[-1]["meta"]["elapsedMs"], 319)
        host.debug.assert_called_with("[youabode.adapter/client] Sidecar 请求成功 route=/v1/meta elapsedMs=319")

    async def test_debug_is_disabled_by_default(self):
        host = Mock()
        logs = AdapterLogBuffer(host_logger=host)
        async with logs.subscribe() as queue:
            self.assertFalse(logs.debug_enabled)
            self.assertIsNone(logs.record("request_ok", route="/v1/meta"))
            self.assertIsNone(logs.record("ingress", action="fixture"))
            self.assertEqual(logs.snapshot(), [])
            self.assertTrue(queue.empty())
            host.debug.assert_not_called()

            events = [logs.record(event) for event in ("connected", "configuration", "cleanup")]
            self.assertEqual([entry["level"] for entry in logs.snapshot()], ["info", "warn", "error"])
            self.assertEqual([queue.get_nowait() for _ in events], events)
            host.info.assert_called_once()
            host.warning.assert_called_once()
            host.error.assert_called_once()

    async def test_debug_records_until_expiration_or_manual_disable(self):
        host = Mock()
        logs = AdapterLogBuffer(host_logger=host)
        async with logs.subscribe() as queue:
            with patch("youabode_astrbot.log_buffer.time_ns", return_value=1_000_000_000) as clock:
                logs.set_debug(True, expires_at_ms=1001)
                self.assertTrue(logs.debug_enabled)
                request = logs.record("request_ok", route="/v1/meta")
                self.assertEqual(request["level"], "debug")

                clock.return_value = 1_001_000_000
                self.assertIsNone(logs.record("ingress", action="fixture"))
                self.assertFalse(logs.debug_enabled)

                logs.set_debug(True, expires_at_ms=1002)
                ingress = logs.record("ingress", action="fixture")
                self.assertEqual(ingress["level"], "debug")
                logs.set_debug(False)
                self.assertFalse(logs.debug_enabled)
                self.assertIsNone(logs.record("request_ok", route="/v1/meta"))

            self.assertEqual(logs.snapshot(), [request, ingress])
            self.assertEqual([queue.get_nowait(), queue.get_nowait()], [request, ingress])
            self.assertTrue(queue.empty())
            self.assertEqual(host.debug.call_count, 2)

    def test_debug_defaults_to_thirty_minutes_without_a_positive_integer_expiry(self):
        logs = AdapterLogBuffer()
        with patch("youabode_astrbot.log_buffer.time_ns") as clock:
            for expires_at in (None, 0, -1, True):
                with self.subTest(expires_at=expires_at):
                    clock.return_value = 1_000_000_000
                    logs.set_debug(True, expires_at_ms=expires_at)
                    clock.return_value += (30 * 60 * 1000 - 1) * 1_000_000
                    self.assertTrue(logs.debug_enabled)
                    clock.return_value += 1_000_000
                    self.assertFalse(logs.debug_enabled)

    async def test_sanitizes_fields_before_buffering_and_host_output(self):
        host = Mock()
        logs = AdapterLogBuffer(host_logger=host)
        with TemporaryDirectory() as temporary:
            directory = Path(temporary).resolve()
            logs.protect(credential="fixture-key-that-must-stay-private", data_dir=directory)
            logs.emit("warn", "sidecar", "内置 Sidecar 运行异常",
                      req="aabbccdd-fake", scope="a1b2c3d4" * 8,
                      summary=f"{directory}/sub\nBearer fixture-key-that-must-stay-private " + "中" * 200,
                      token="secret", password="secret", rawText="secret", Cookie="secret",
                      Authorization="secret", prompt="secret", unknown="secret")
            entry, = logs.snapshot()
            self.assertEqual(entry["req"], "aabbccdd")
            self.assertEqual(entry["scope"], "a1b2c3d4")
            self.assertEqual(list(entry["meta"]), ["summary"])
            summary = entry["meta"]["summary"]
            self.assertEqual(len(summary), 160)
            self.assertTrue(summary.startswith("<dataDir>/sub [redacted]"))
            self.assertNotIn("fixture-key", json.dumps(entry))
            self.assertNotIn("secret", str(host.mock_calls))
            logs.sidecar_stderr("warn", "HTTP 409")
            host.warning.assert_called_with("[youabode.core/sidecar] 内置 Sidecar 运行异常 summary=HTTP 409")
