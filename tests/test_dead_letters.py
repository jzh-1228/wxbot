"""死信链路语义测试：retry_safe、created 透传、partial 悬挂、inbound 去重、manual 重发。"""

import asyncio
import json
import os
import tempfile
import threading
import time
import unittest

from wx_Processor import MessageProcessor, OutboundDeliveryError


def _processor_with_db():
    processor = object.__new__(MessageProcessor)
    processor._db_path = os.path.join(
        tempfile.mkdtemp(prefix="wemai_test_dead_"), "id_map.sqlite3"
    )
    processor._init_storage()
    processor._loop = None
    return processor


class _ResultUnknownError(RuntimeError):
    """模拟 UICommandTimeout 这类"已开始发送、结果未知"的异常。"""

    retry_safe = False


def _unsafe_delivery_error():
    return OutboundDeliveryError(_ResultUnknownError("unknown"))


class DeadLetterStoreTests(unittest.TestCase):
    def setUp(self):
        self.processor = _processor_with_db()
        self._loop_thread = None

    def tearDown(self):
        loop = self.processor._loop
        if loop is not None:
            loop.call_soon_threadsafe(loop.stop)
            if self._loop_thread is not None:
                self._loop_thread.join(timeout=2)
            loop.close()
            self.processor._loop = None

    def _dead_rows(self):
        with self.processor._connect() as db:
            return db.execute(
                "SELECT message_id,payload,error,created,replayed,manual "
                "FROM dead_letters ORDER BY id"
            ).fetchall()

    def _make_replayable(self):
        """replay 路径需要正在运行的事件循环；handler 记录被调用的 created。"""
        loop = asyncio.new_event_loop()
        thread = threading.Thread(target=loop.run_forever, daemon=True)
        thread.start()
        self._loop_thread = thread
        self.processor._loop = loop
        calls = []

        async def fake_handle(_message, _orig_created=None):
            calls.append(_orig_created)

        self.processor._handle_maibot_response = fake_handle
        return calls

    def _settle(self):
        time.sleep(0.05)

    def test_retry_unsafe_error_is_marked_in_error_column(self):
        self.processor._store_dead_letter("m1", {"direction": "outbound"}, _unsafe_delivery_error())
        rows = self._dead_rows()
        self.assertEqual(1, len(rows))
        self.assertTrue(rows[0][2].startswith("[not-retry-safe] "))

    def test_retry_safe_error_is_not_marked(self):
        self.processor._store_dead_letter("m2", {"direction": "outbound"}, OutboundDeliveryError(ValueError("boom")))
        rows = self._dead_rows()
        self.assertFalse(rows[0][2].startswith("[not-retry-safe] "))

    def test_orig_created_passthrough(self):
        created = 1234567890.0
        self.processor._store_dead_letter(
            "m3", {"direction": "outbound"}, OutboundDeliveryError(ValueError("boom")),
            created=created,
        )
        rows = self._dead_rows()
        self.assertEqual(created, rows[0][3])

    def test_retry_unsafe_dead_letter_is_skipped_on_replay(self):
        self.processor._store_dead_letter(
            "m7", {"direction": "outbound", "message": {}}, _unsafe_delivery_error()
        )
        calls = self._make_replayable()
        try:
            replayed = self.processor.replay_dead_letters(limit=50)
        finally:
            self._settle()
        self.assertEqual(1, replayed)
        self.assertEqual([], calls, "retry_safe=False 的死信不应被自动补发")
        self.assertEqual(1, self._dead_rows()[0][4], "跳过时应标记 replayed 防每轮重复检查")

    def test_partial_dead_letter_is_marked_not_hung(self):
        self.processor._store_dead_letter(
            "m4", {"direction": "outbound_partial", "message": {}}, OutboundDeliveryError(ValueError("part"))
        )
        calls = self._make_replayable()
        try:
            replayed = self.processor.replay_dead_letters(limit=50)
        finally:
            self._settle()
        self.assertEqual(1, replayed)
        self.assertEqual([], calls, "outbound_partial 不应被重放")
        self.assertEqual(1, self._dead_rows()[0][4], "outbound_partial 应标记 replayed 而不是悬挂")

    def test_inbound_dead_letter_skips_when_original_sent(self):
        self.processor._store_dead_letter(
            "m5",
            {"direction": "inbound", "message": {"chat_type": "private", "type": "text"}},
            OutboundDeliveryError(ValueError("router")),
        )
        with self.processor._connect() as db:
            db.execute(
                "INSERT INTO inbound(message_id,payload,state,attempts,next_try,created,session_key) "
                "VALUES(?,?,'sent',0,0,?,?)",
                ("m5", "{}", 1.0, "legacy:m5"),
            )
        calls = self._make_replayable()
        self.processor._inbound_session_key_from_stored = lambda stored, mid: "key"
        try:
            replayed = self.processor.replay_dead_letters(limit=50)
        finally:
            self._settle()
        self.assertEqual(1, replayed)
        with self.processor._connect() as db:
            state = db.execute(
                "SELECT state FROM inbound WHERE message_id=?", ("m5",)
            ).fetchone()[0]
        self.assertEqual("sent", state, "已 sent 的 inbound 不应被覆盖回 pending")

    def test_manual_row_ignores_ttl_expiry(self):
        old = time.time() - 10 * 86400
        with self.processor._connect() as db:
            db.execute(
                "INSERT INTO dead_letters(message_id,payload,error,created,replayed,manual) "
                "VALUES(?,?,?,?,0,1)",
                ("m6", json.dumps({"direction": "outbound", "message": {}}), "err", old),
            )
        calls = self._make_replayable()
        try:
            replayed = self.processor.replay_dead_letters(limit=50)
        finally:
            self._settle()
        self.assertEqual(1, replayed, "manual 行超过 TTL 也应重放")
        self.assertEqual(1, len(calls))

    def test_replay_passes_orig_created_to_handler(self):
        created = time.time() - 100.0
        self.processor._store_dead_letter(
            "m8", {"direction": "outbound", "message": {}}, OutboundDeliveryError(ValueError("boom")),
            created=created,
        )
        calls = self._make_replayable()
        try:
            self.processor.replay_dead_letters(limit=50)
        finally:
            self._settle()
        self.assertEqual([created], calls, "重放应把原始 created 透传给 handler")


if __name__ == "__main__":
    unittest.main()
