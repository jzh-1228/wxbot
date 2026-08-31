"""sidecar 请求-响应机制测试：receipt/backfill 的响应分发与超时语义。"""

import json
import tempfile
import threading
import time
import unittest
from pathlib import Path

from local_wechat_listener import LocalWechatListener


class _FakeProcess:
    """可写 stdin 的伪进程，记录控制命令。"""

    def __init__(self):
        self.stdin = _FakeStdin()
        self.stderr = _FakeStdin()
        self.stdout = None

    def poll(self):
        return None


class _FakeStdin:
    def __init__(self):
        self.writes = []
        self.lines = []

    def write(self, value):
        self.writes.append(value)

    def flush(self):
        pass


class _FakeCallback:
    def __init__(self, result=None, error=None):
        self.result = result
        self.error = error

    def __call__(self, event):
        if self.error:
            return {"success": False, "error": self.error}
        return self.result or {"success": True}


class _AliveThread:
    """让 is_running 通过的最小假线程。"""

    def is_alive(self):
        return True


def _listener(tmp_path, callback):
    listener = LocalWechatListener(
        callback=callback,
        stop_event=threading.Event(),
        credentials_file=str(tmp_path / "credentials.json"),
        node_executable="node",
        sidecar_script="sidecar.js",
        media_dir=str(tmp_path / "media"),
        state_file=str(tmp_path / "state.json"),
        native_image_addon="",
    )
    listener.running = True
    return listener


class SidecarRequestTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.listener = _listener(Path(self.tmp.name), _FakeCallback())
        self.process = _FakeProcess()
        self.listener._process = self.process
        self.listener._thread = _AliveThread()

    def tearDown(self):
        self.listener._process = None
        self.tmp.cleanup()

    def _dispatch_response(self, message):
        """模拟 stdout 线程收到 sidecar 响应。"""
        self.listener._handle_response(message)

    def test_response_dispatches_to_pending_request(self):
        result = {}

        def _request():
            result["value"] = self.listener._request_sidecar(
                "query_outgoing_receipt",
                {"chatId": "wxid_a", "sinceMs": 1000},
                timeout=3.0,
            )

        thread = threading.Thread(target=_request)
        thread.start()
        time.sleep(0.1)
        # 从写入的命令行取出 requestId
        sent = json.loads(self.process.stdin.writes[-1])
        self.assertEqual("query_outgoing_receipt", sent["type"])
        self._dispatch_response({
            "type": "response",
            "requestId": sent["requestId"],
            "ok": True,
            "found": True,
            "matchedCreateTime": 1234,
        })
        thread.join(timeout=3)
        self.assertTrue(result["value"]["found"])

    def test_request_times_out_without_response(self):
        started = time.monotonic()
        with self.assertRaises(TimeoutError):
            self.listener._request_sidecar("backfill_messages", {}, timeout=0.3)
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 3.0, "超时应在限定时间内返回")

    def test_failed_response_raises(self):
        result = {}

        def _request():
            try:
                self.listener._request_sidecar("backfill_messages", {}, timeout=3.0)
                result["error"] = None
            except Exception as exc:
                result["error"] = exc

        thread = threading.Thread(target=_request)
        thread.start()
        time.sleep(0.1)
        sent = json.loads(self.process.stdin.writes[-1])
        self._dispatch_response({
            "type": "response",
            "requestId": sent["requestId"],
            "ok": False,
            "error": "database locked",
        })
        thread.join(timeout=3)
        self.assertIsNotNone(result["error"])
        self.assertIn("database locked", str(result["error"]))

    def test_stale_response_is_ignored(self):
        # 未知 requestId 的响应不应抛异常
        self.listener._handle_response({"type": "response", "requestId": "nope", "ok": True})

    def test_receipt_wrapper_returns_found(self):
        def _stub(action, payload, timeout=10.0):
            return {"ok": True, "found": True, "matchedCreateTime": 99}

        self.listener._request_sidecar = _stub
        found, matched = self.listener.request_outgoing_receipt("wxid_a", 1000, timeout=1.0)
        self.assertTrue(found)
        self.assertEqual(99, matched)

    def test_backfill_wrapper_returns_dispatched(self):
        def _stub(action, payload, timeout=10.0):
            return {"ok": True, "dispatched": 7}

        self.listener._request_sidecar = _stub
        dispatched = self.listener.request_backfill("wxid_a", 1000, count=50, timeout=1.0)
        self.assertEqual(7, dispatched)


if __name__ == "__main__":
    unittest.main()
