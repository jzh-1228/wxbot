"""runtime_store 三表（control_commands/runtime_events/runtime_status）测试。"""

import os
import tempfile
import time
import unittest

import runtime_store as store


class RuntimeStoreTests(unittest.TestCase):
    def setUp(self):
        self.db_path = os.path.join(
            tempfile.mkdtemp(prefix="wemai_test_runtime_"), "id_map.sqlite3"
        )
        store.ensure_tables(self.db_path)

    def test_event_roundtrip_and_incremental_read(self):
        store.record_event(self.db_path, "info", "启动")
        store.record_event(self.db_path, "warning", "sidecar 重启")
        events = store.read_events(self.db_path, after_id=0, limit=10)
        self.assertEqual(2, len(events))
        self.assertEqual("info", events[0]["level"])
        self.assertEqual("sidecar 重启", events[1]["message"])
        # 增量读取：after_id 之后不再返回旧事件
        newer = store.read_events(self.db_path, after_id=events[1]["id"], limit=10)
        self.assertEqual([], newer)

    def test_event_purge(self):
        store.record_event(self.db_path, "info", "x")
        with store._connect(self.db_path) as db:
            db.execute(
                "UPDATE runtime_events SET created=?",
                (time.time() - 10 * 86400,),
            )
        store.purge_events(self.db_path)
        events = store.read_events(self.db_path, after_id=0, limit=10)
        self.assertEqual([], events)

    def test_status_upsert_and_read(self):
        store.upsert_status(self.db_path, {"router_connected": True, "count": 3})
        status = store.read_status(self.db_path)
        self.assertIs(True, status["router_connected"])
        self.assertEqual(3, status["count"])
        # 覆盖更新
        store.upsert_status(self.db_path, {"count": 5})
        status = store.read_status(self.db_path)
        self.assertEqual(5, status["count"])

    def test_command_lifecycle(self):
        command_id = store.submit_command(self.db_path, "backfill", {"sessionId": "wxid_a"})
        claimed = store.claim_commands(self.db_path, 10)
        self.assertEqual(1, len(claimed))
        self.assertEqual(command_id, claimed[0]["id"])
        self.assertEqual("backfill", claimed[0]["command"])
        self.assertEqual("wxid_a", claimed[0]["payload"]["sessionId"])
        # 认领后不再重复认领
        self.assertEqual([], store.claim_commands(self.db_path, 10))
        store.finish_command(self.db_path, command_id, True, {"dispatched": 7})
        history = store.read_commands(self.db_path, 10)
        self.assertEqual("done", history[0]["status"])
        self.assertIn("dispatched", history[0]["result"])

    def test_command_failed_result(self):
        store.submit_command(self.db_path, "update_filters", {})
        claimed = store.claim_commands(self.db_path, 10)
        store.finish_command(self.db_path, claimed[0]["id"], False, {"error": "boom"})
        history = store.read_commands(self.db_path, 10)
        self.assertEqual("failed", history[0]["status"])


if __name__ == "__main__":
    unittest.main()
