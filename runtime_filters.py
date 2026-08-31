"""运行时会话过滤（暂停/热更新名单），WebUI 与核心进程共享的内存状态。

入站侧：``local_wechat_listener`` 在回调前检查 paused（命中则 ACK 丢弃，
不阻塞水位）；allowlist/blocklist 的权威过滤在 Node sidecar（inbound-filter.js），
这里只保存一份镜像供 WebUI 展示与出站侧判断。

出站侧：``wx_Processor._deliver_with_retry`` 在投递前检查 paused。
"""

from __future__ import annotations

import threading


def _normalize(value):
    return str(value or "").strip()


class RuntimeFilters:
    def __init__(self):
        self._lock = threading.RLock()
        self._paused = set()
        self._allowlist = set()
        self._blocklist = set()

    def apply(self, paused=None, allowlist=None, blocklist=None):
        """整体替换过滤状态（核心进程执行 update_filters 命令时调用）。

        未提供的字段（None）保持不变；传空列表表示清空。
        """
        with self._lock:
            if paused is not None:
                self._paused = {_normalize(item) for item in paused if _normalize(item)}
            if allowlist is not None:
                self._allowlist = {_normalize(item) for item in allowlist if _normalize(item)}
            if blocklist is not None:
                self._blocklist = {_normalize(item) for item in blocklist if _normalize(item)}

    def is_paused(self, *names):
        """出站侧：接收方（显示名或原生 ID）是否被暂停。"""
        with self._lock:
            return any(_normalize(name) in self._paused for name in names)

    def should_filter_inbound(self, chat_name, session_id, chat_type):
        """入站侧：会话是否被运行时暂停（按原生 ID 或显示名匹配）。"""
        return self.is_paused(session_id, chat_name)

    def snapshot(self):
        with self._lock:
            return {
                "paused": sorted(self._paused),
                "allowlist": sorted(self._allowlist),
                "blocklist": sorted(self._blocklist),
            }


# 模块级单例：两个进程各持一份，核心进程负责写入与持久化镜像。
runtime_filters = RuntimeFilters()
