"""监督只读微信数据库 sidecar。

sidecar 输出标准化 JSON 行；本模块把它转换为 WeMai 的 ``_InboundEvent``，
仅在 Python 可靠队列成功落盘后确认消息。
"""

from __future__ import annotations

import contextlib
import json
import logging
import queue
import subprocess
import threading
import time
import uuid
from pathlib import Path

from local_inbound_credentials import load_credentials
from runtime_filters import runtime_filters
from unicode_utils import sanitize_unicode
from wx_Listener import _InboundEvent

logger = logging.getLogger(__name__)


class LocalWechatListener:
    """运行一个本地数据库 sidecar，并在异常时退避重启。"""

    def __init__(
        self,
        *,
        callback,
        stop_event,
        credentials_file,
        node_executable,
        sidecar_script,
        media_dir,
        state_file,
        native_image_addon,
        dispatch_workers=8,
        poll_interval_ms=250,
        media_wait_seconds=120,
        allowlist=(),
        blocklist=(),
        recency_recorder=None,
        account_profile_callback=None,
        event_recorder=None,
    ):
        self.callback = callback
        self.stop_event = stop_event
        self.credentials_file = str(credentials_file)
        self.node_executable = str(node_executable)
        self.sidecar_script = str(sidecar_script)
        self.media_dir = str(media_dir)
        self.state_file = str(state_file)
        self.native_image_addon = str(native_image_addon)
        self.dispatch_workers = int(dispatch_workers)
        self.poll_interval_ms = int(poll_interval_ms)
        self.media_wait_seconds = int(media_wait_seconds)
        self.allowlist = list(allowlist or ())
        self.blocklist = list(blocklist or ())
        self.recency_recorder = recency_recorder
        self.account_profile_callback = account_profile_callback
        self.event_recorder = event_recorder
        self.ready_event = threading.Event()
        self.startup_error = None
        self.running = False
        self._thread = None
        self._process = None
        self._process_lock = threading.RLock()
        self._stdin_lock = threading.Lock()
        # 内部停止标志：restart 需要先停再启，不能触碰外部分享的 stop_event。
        self._stop_internal = threading.Event()
        # sidecar 请求-响应：requestId -> 结果队列（receipt/backfill 等）。
        self._responses_lock = threading.Lock()
        self._pending_responses = {}
        self.last_heartbeat_at = None

    @property
    def thread(self):
        return self._thread

    @property
    def is_running(self):
        return self.running and self._thread is not None and self._thread.is_alive()

    def start(self, timeout=20):
        if self._thread and self._thread.is_alive():
            return
        self.ready_event.clear()
        self.startup_error = None
        self.running = True
        self._stop_internal.clear()
        self._thread = threading.Thread(
            target=self._run_forever,
            name="local-wechat-inbound",
            daemon=True,
        )
        self._thread.start()
        if not self.ready_event.wait(timeout):
            self.close(timeout=5)
            detail = f": {self.startup_error}" if self.startup_error else ""
            raise TimeoutError(f"本地微信数据库入站启动超时{detail}")
        if self.startup_error is not None and not self.is_running:
            raise RuntimeError("本地微信数据库入站启动失败") from self.startup_error

    def close(self, timeout=10):
        self._stop_internal.set()
        self.running = False
        with self._process_lock:
            process = self._process
        if process is not None and process.poll() is None:
            self._send_control({"type": "stop"}, process=process, suppress_errors=True)
            try:
                process.wait(timeout=min(float(timeout), 3.0))
            except subprocess.TimeoutExpired:
                process.terminate()
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    process.kill()
        if self._thread and self._thread is not threading.current_thread():
            self._thread.join(timeout)

    def restart(self, timeout=30):
        """心跳 watchdog 或外部修复时重启 sidecar；返回是否就绪。"""
        self.close(timeout=5)
        if self.stop_event.is_set():
            return False
        self.ready_event.clear()
        self.startup_error = None
        self.running = True
        self._stop_internal.clear()
        self._thread = threading.Thread(
            target=self._run_forever,
            name="local-wechat-inbound",
            daemon=True,
        )
        self._thread.start()
        return self.ready_event.wait(timeout)

    def _sidecar_config(self):
        credentials = load_credentials(self.credentials_file)
        return {
            "accountDir": credentials["account_dir"],
            "wxid": credentials["wxid"],
            "dbKeyHex": credentials["db_key"],
            "imageXorKey": credentials["image_xor_key"],
            "imageAesKey": credentials["image_aes_key"],
            "mediaDir": str(Path(self.media_dir).resolve()),
            "statePath": str(Path(self.state_file).resolve()),
            "nativeImageAddonPath": str(Path(self.native_image_addon).resolve()),
            "dispatchWorkers": self.dispatch_workers,
            "pollIntervalMs": self.poll_interval_ms,
            "mediaWaitTimeoutMs": self.media_wait_seconds * 1000,
            "allowlist": self.allowlist,
            "blocklist": self.blocklist,
        }

    def _spawn(self):
        creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        process = subprocess.Popen(
            [self.node_executable, self.sidecar_script],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            creationflags=creation_flags,
        )
        with self._process_lock:
            self._process = process
        threading.Thread(
            target=self._consume_stderr,
            args=(process,),
            name="local-wechat-stderr",
            daemon=True,
        ).start()
        self._send_control(self._sidecar_config(), process=process)
        return process

    def _run_forever(self):
        restart_delay = 1.0
        try:
            while self.running and not self._stop_internal.is_set() \
                    and not self.stop_event.is_set():
                process = None
                became_ready = False
                ready_at = None
                try:
                    process = self._spawn()
                    ready_at = time.monotonic()
                    became_ready = self._consume_stdout(process)
                    if self.stop_event.is_set() or not self.running \
                            or self._stop_internal.is_set():
                        break
                    code = process.poll()
                    raise RuntimeError(f"本地入站 sidecar 异常退出，退出码 {code}")
                except Exception as exc:
                    self.startup_error = exc
                    if self.stop_event.is_set() or not self.running \
                            or self._stop_internal.is_set():
                        break
                    self._record_sidecar_restart(exc)
                    logger.warning(
                        "本地微信数据库入站中断，将在 %.1f 秒后重启: %s",
                        restart_delay,
                        exc,
                    )
                    if self.stop_event.wait(restart_delay):
                        break
                    restart_delay = min(30.0, restart_delay * 2)
                finally:
                    if process is not None and process.poll() is None:
                        process.terminate()
                        try:
                            process.wait(timeout=2)
                        except subprocess.TimeoutExpired:
                            process.kill()
                    with self._process_lock:
                        if self._process is process:
                            self._process = None
                if became_ready:
                    # 只在本次 sidecar 存活满 5 分钟后才复位退避间隔，
                    # 防止"重启→就绪→立刻再崩"的循环把退避永远重置为 1 秒。
                    elapsed = (time.monotonic() - ready_at) if ready_at else 0.0
                    if elapsed >= 300.0:
                        restart_delay = 1.0
        finally:
            self.running = False
            self.ready_event.set()

    def _record_sidecar_restart(self, exc):
        recorder = self.event_recorder
        if recorder is None:
            return
        with contextlib.suppress(Exception):
            recorder("warning", f"本地入站 sidecar 中断重启: {str(exc)[:200]}")

    def _consume_stdout(self, process):
        became_ready = False
        assert process.stdout is not None
        for raw_line in process.stdout:
            if self.stop_event.is_set() or not self.running:
                return became_ready
            line = raw_line.strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except json.JSONDecodeError:
                logger.warning("忽略本地入站 sidecar 的无效 JSON")
                continue
            kind = str(message.get("type") or "")
            if kind == "ready":
                self._handle_account_profile(message.get("accountProfile"))
                became_ready = True
                self.startup_error = None
                self.ready_event.set()
                logger.info(
                    "本地微信数据库入站已就绪 sessions=%s tables=%s baseline=%s "
                    "allowlist=%s blocklist=%s",
                    message.get("sessions"),
                    message.get("messageTables"),
                    message.get("sourceBaseline"),
                    message.get("allowlistEntries", 0),
                    message.get("blocklistEntries", 0),
                )
            elif kind == "account_profile":
                self._handle_account_profile(message.get("accountProfile"))
            elif kind == "event":
                self._handle_event(process, message)
            elif kind == "warning":
                logger.warning("本地入站 sidecar: %s", message.get("error"))
            elif kind == "fatal":
                raise RuntimeError(str(message.get("error") or "本地入站 sidecar 致命错误"))
            elif kind == "heartbeat":
                self.last_heartbeat_at = time.monotonic()
                logger.debug(
                    "本地入站心跳 workers=%s pending_sessions=%s filtered=%s",
                    message.get("activeWorkers"),
                    message.get("pendingSessions"),
                    message.get("filteredEvents", 0),
                )
            elif kind == "response":
                self._handle_response(message)
        return became_ready

    def _handle_response(self, message):
        request_id = str(message.get("requestId") or "")
        with self._responses_lock:
            result_queue = self._pending_responses.get(request_id)
        if result_queue is None:
            logger.debug("忽略未知请求响应 request_id=%s", request_id)
            return
        with contextlib.suppress(queue.Full):
            result_queue.put_nowait(message)

    def _request_sidecar(self, action, payload, timeout=10.0):
        """向 sidecar 发起请求并等待响应；超时抛 TimeoutError。"""
        if not self.is_running:
            raise RuntimeError("本地入站 sidecar 未运行")
        request_id = uuid.uuid4().hex
        result_queue = queue.Queue(maxsize=1)
        with self._responses_lock:
            self._pending_responses[request_id] = result_queue
        try:
            self._send_control({
                "type": action,
                "requestId": request_id,
                **payload,
            })
            try:
                response = result_queue.get(timeout=float(timeout))
            except queue.Empty as exc:
                raise TimeoutError(
                    f"sidecar 命令 {action} 在 {float(timeout):g} 秒内未响应"
                ) from exc
            if not response.get("ok"):
                raise RuntimeError(
                    str(response.get("error") or f"sidecar 命令 {action} 失败")
                )
            return response
        finally:
            with self._responses_lock:
                self._pending_responses.pop(request_id, None)

    def request_outgoing_receipt(self, chat_id, since_ms, timeout=5.0):
        """出站回执确认：查询 sidecar 数据库是否存在 IsSend=1 的新消息。

        返回 (found, matched_create_time)；超时或失败时抛异常，调用方按
        "结果未知"处理（绝不重试）。
        """
        response = self._request_sidecar(
            "query_outgoing_receipt",
            {"chatId": str(chat_id or ""), "sinceMs": int(since_ms or 0)},
            timeout=timeout,
        )
        return bool(response.get("found")), response.get("matchedCreateTime")

    def request_backfill(self, session_id, since_ms, count=50, timeout=30.0):
        """停机消息补拉：让 sidecar 按时间窗口重放指定会话的历史消息。

        返回实际分发的事件数（被过滤的不计入）。
        """
        response = self._request_sidecar(
            "backfill_messages",
            {"sessionId": str(session_id or ""), "sinceMs": int(since_ms or 0),
             "count": int(count or 50)},
            timeout=timeout,
        )
        return int(response.get("dispatched") or 0)

    def update_filters(self, allowlist=(), blocklist=(), timeout=10.0):
        """热更新 sidecar 的入站名单（allowlist/blocklist），无需重启。"""
        response = self._request_sidecar(
            "update_filter",
            {"allowlist": list(allowlist or ()), "blocklist": list(blocklist or ())},
            timeout=timeout,
        )
        return {
            "allowlistEntries": int(response.get("allowlistEntries") or 0),
            "blocklistEntries": int(response.get("blocklistEntries") or 0),
        }

    def _handle_account_profile(self, profile):
        if not isinstance(profile, dict):
            return
        callback = self.account_profile_callback
        if callback is None:
            return
        callback(profile)

    def _consume_stderr(self, process):
        if process.stderr is None:
            return
        for line in process.stderr:
            cleaned = line.strip()
            if cleaned:
                logger.warning("本地入站 sidecar stderr: %s", cleaned[:1000])

    def _handle_event(self, process, message):
        received_at = time.time()
        message, repaired_units = sanitize_unicode(message)
        if repaired_units:
            logger.warning(
                "本地微信事件包含不完整 UTF-16 字符，已安全修复 units=%d event_id=%s",
                repaired_units,
                message.get("eventId"),
            )
        event_id = str(message.get("eventId") or "")
        payload = message.get("event")
        try:
            if not event_id or not isinstance(payload, dict):
                raise ValueError("本地入站事件缺少 eventId 或 payload")
            raw = payload.get("raw") if isinstance(payload.get("raw"), dict) else {}
            event = _InboundEvent(
                group=str(payload.get("chatName") or payload.get("sessionId") or ""),
                content=str(payload.get("content") or ""),
                timestamp=float(payload.get("timestamp") or time.time()),
                raw=raw,
                message_type=str(payload.get("messageType") or "text"),
                file_name=str(payload.get("fileName") or ""),
                sender=str(payload.get("sender") or "未知发送者"),
                chat_type=str(payload.get("chatType") or ""),
                avatar_url=str(payload.get("avatarUrl") or ""),
                group_avatar_url=str(payload.get("groupAvatarUrl") or ""),
                session_id=str(payload.get("sessionId") or ""),
                sender_wxid=str(payload.get("senderWxid") or ""),
                user_nickname=str(payload.get("userNickname") or ""),
                group_card_name=str(payload.get("groupCardName") or ""),
            )
            recorder = self.recency_recorder
            if recorder is not None:
                recorder(event.group, event.session_id, event.chat_type)
            # 运行时暂停：命中则确认并跳过（不阻塞水位、不交给 MaiBot）。
            if runtime_filters.should_filter_inbound(
                event.group, event.session_id, event.chat_type
            ):
                logger.info(
                    "会话已被运行时暂停，确认并跳过 chat=%s session=%s",
                    event.group,
                    event.session_id,
                )
                self._send_control(
                    {"type": "ack", "eventId": event_id}, process=process
                )
                return
            result = self.callback(event)
            if isinstance(result, dict) and not result.get("success"):
                raise RuntimeError(result.get("error") or "入站消息持久化失败")
            self._send_control({"type": "ack", "eventId": event_id}, process=process)
            source_timestamp = event.timestamp / 1000 if event.timestamp > 10_000_000_000 else event.timestamp
            timing = message.get("timing") if isinstance(message.get("timing"), dict) else {}
            emitted_at_ms = float(timing.get("emittedAtMs") or received_at * 1000)
            logger.info(
                "收到本地微信消息 chat=%s session=%s chat_type=%s sender=%s "
                "type=%s rawid=%s source_lag=%.3fs "
                "inbound_trigger=%s trigger_wait=%.3fms structure=%.3fms "
                "query=%.3fms content_parse=%.3fms identity=%.3fms "
                "parse_total=%.3fms scan=%.3fms media=%.3fms "
                "dispatch_queue=%.3fms node_python=%.3fms python_callback=%.3fms "
                "targeted=%s database=%s",
                event.group,
                event.session_id,
                event.chat_type,
                event.sender,
                event.message_type,
                raw.get("rawid"),
                max(time.time() - source_timestamp, 0.0),
                timing.get("trigger", "unknown"),
                max(float(timing.get("scanStartedAtMs") or 0) - float(timing.get("requestedAtMs") or 0), 0.0),
                float(timing.get("structureMs") or 0),
                float(timing.get("queryMs") or 0),
                float(timing.get("contentParseMs") or 0),
                float(timing.get("identityMs") or 0),
                float(timing.get("parseMs") or 0),
                float(timing.get("scanMs") or 0),
                float(timing.get("mediaMs") or 0),
                float(timing.get("dispatchQueueMs") or 0),
                max(received_at * 1000 - emitted_at_ms, 0.0),
                max(time.time() - received_at, 0.0) * 1000,
                bool(timing.get("targeted")),
                timing.get("databaseName", ""),
            )
        except Exception as exc:
            self._send_control(
                {"type": "nack", "eventId": event_id, "error": str(exc)[:500]},
                process=process,
                suppress_errors=True,
            )
            # 只 NACK 不 raise：Node 侧对 NACK 有会话级退避重试，进程级重启
            # 会让水位回退并重启所有会话，一条坏消息不应拖垮整个入站。
            logger.warning(
                "入站事件处理失败，已 NACK 交回 sidecar 退避重试 event_id=%s: %s",
                event_id,
                exc,
            )

    def _send_control(self, value, *, process=None, suppress_errors=False):
        process = process or self._process
        if process is None or process.stdin is None or process.poll() is not None:
            if suppress_errors:
                return
            raise RuntimeError("本地入站 sidecar 不可写")
        try:
            line = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
            with self._stdin_lock:
                process.stdin.write(line + "\n")
                process.stdin.flush()
        except (BrokenPipeError, OSError):
            if not suppress_errors:
                raise
