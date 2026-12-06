import json
from pathlib import Path
import unittest
from tempfile import TemporaryDirectory
from unittest.mock import Mock

from test_plugin import YouAbodeClient  # 初始化插件包导入路径。
from astrbot_plugin_youabode.log_buffer import AdapterLogBuffer


class LogBufferTests(unittest.IsolatedAsyncioTestCase):
    async def test_retains_300_entries_and_limits_slow_subscribers(self):
        host = Mock()
        logs = AdapterLogBuffer(host_logger=host)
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
