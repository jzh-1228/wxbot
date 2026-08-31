"""运行时过滤（会话暂停/名单热更新）语义测试。"""

import unittest

from runtime_filters import RuntimeFilters


class RuntimeFiltersTests(unittest.TestCase):
    def setUp(self):
        self.filters = RuntimeFilters()

    def test_pause_by_session_id_or_display_name(self):
        self.filters.apply(paused=["wxid_sender"])
        self.assertTrue(self.filters.is_paused("wxid_sender"))
        self.assertTrue(self.filters.is_paused("wxid_sender", "别名"))
        self.assertFalse(self.filters.is_paused("wxid_other"))

    def test_pause_matches_inbound_by_any_key(self):
        self.filters.apply(paused=["元宝原宝"])
        self.assertTrue(self.filters.should_filter_inbound("元宝原宝", "wxid_a", "private"))
        self.assertTrue(self.filters.should_filter_inbound("显示名", "元宝原宝", "group"))
        self.assertFalse(self.filters.should_filter_inbound("显示名", "wxid_b", "group"))

    def test_apply_replaces_state(self):
        self.filters.apply(paused=["a"], allowlist=["b"], blocklist=[])
        self.filters.apply(paused=["c"])
        # paused 整体替换，allowlist 保持（None 表示不修改）
        self.assertFalse(self.filters.is_paused("a"))
        self.assertTrue(self.filters.is_paused("c"))
        snapshot = self.filters.snapshot()
        self.assertEqual(["b"], snapshot["allowlist"])

    def test_snapshot_returns_sorted_copy(self):
        self.filters.apply(paused=["b", "a"], allowlist=["y", "x"])
        snapshot = self.filters.snapshot()
        self.assertEqual(["a", "b"], snapshot["paused"])
        self.assertEqual(["x", "y"], snapshot["allowlist"])
        # 快照是副本，修改不影响内部状态
        snapshot["paused"].append("z")
        self.assertFalse(self.filters.is_paused("z"))

    def test_empty_names_never_match(self):
        self.filters.apply(paused=[""])
        self.assertFalse(self.filters.is_paused(""))
        self.assertFalse(self.filters.is_paused("anything"))


if __name__ == "__main__":
    unittest.main()
