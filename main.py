"""WeMai 核心进程入口与运行生命周期管理。

启动顺序为：配置日志 -> 启动可选扩展宿主 -> 启动 MaiBot Router ->
启动微信 UI 工作线程 -> 建立所选微信入站连接。关闭时按相反顺序回收，
避免消息仍在进入时先销毁投递端或微信窗口。

本模块只负责组件编排和健康检查；消息格式转换在 ``wx_Processor.py``，
本地数据库入站在 ``local_wechat_listener.py``，微信 UI 操作在
``wx_Listener.py``。
"""

import argparse
import asyncio
import contextlib
import logging
import os
import signal
import sys
import threading
import time
import traceback
from datetime import UTC, datetime
from logging.handlers import RotatingFileHandler

from config import (
    EXIT_LOG_BACKUP_COUNT,
    EXIT_LOG_FILE,
    EXIT_LOG_MAX_BYTES,
    IMAGE_AUTO_DOWNLOAD,
    IMAGE_SAVE_DIR,
    LOCAL_INBOUND_ALLOWLIST,
    LOCAL_INBOUND_BLOCKLIST,
    LOCAL_INBOUND_CREDENTIALS_FILE,
    LOCAL_INBOUND_DISPATCH_WORKERS,
    LOCAL_INBOUND_MEDIA_WAIT_SECONDS,
    LOCAL_INBOUND_NATIVE_IMAGE_ADDON,
    LOCAL_INBOUND_NODE,
    LOCAL_INBOUND_POLL_INTERVAL_MS,
    LOCAL_INBOUND_SCRIPT,
    LOCAL_INBOUND_STARTUP_TIMEOUT_SECONDS,
    LOCAL_INBOUND_STATE_FILE,
    LOG_BACKUP_COUNT,
    LOG_DATE_FORMAT,
    LOG_FILE,
    LOG_FORMAT,
    LOG_LEVEL,
    LOG_MAX_BYTES,
    UI_WORKER_AUTO_RESTART,
    UI_WORKER_BUSY_TIMEOUT_SECONDS,
    UI_WORKER_IDLE_TIMEOUT_SECONDS,
    UI_WORKER_STARTUP_TIMEOUT_SECONDS,
    print_config_info,
)
from local_wechat_listener import LocalWechatListener
from outgoing_registry import OutgoingMessageRegistry
from runtime_store import upsert_status
from scheduled_tasks import ScheduledTaskManager
from voice_host_backend import OutboundUIGate, WeMaiVoiceBackend
from wx_Listener import (
    UICommandQueue,
    WeChatListener,
    create_message_processor,
    message_callback,
    set_global_processor,
)
from wx_Listener_4113 import WeChatListenerCompat4113


def _detect_compat_ui_mode():
    """微信 4.1.13+ 主窗口类名为 Qt 通用类，UIA 树已不可读，返回 True 走兼容后端。"""
    mode = os.getenv("WEMAI_OUTBOUND_UI_MODE", "auto").strip().lower()
    if mode == "compat":
        return True
    if mode == "uia":
        return False
    try:
        from wx_Listener_4113 import find_weixin_windows
        windows = find_weixin_windows(title="微信") or find_weixin_windows()
        if not windows:
            # 一个窗口都枚举不到(全部最小化/瞬时不可见)时, 判 False 会走
            # 旧 UIA 监听器并在 4.1.13 上必然启动失败——保守走兼容后端。
            logger.warning("compat 探测未枚举到微信窗口，保守走兼容后端")
            return True
        return any(klass != "mmui::MainWindow" for _h, _p, _t, klass in windows)
    except Exception:
        logger.debug("compat 模式探测失败，回退 UIA", exc_info=True)
        return False

logger = logging.getLogger(__name__)
exit_logger = logging.getLogger("wemai.exit")
stop_event = threading.Event()
_runtime = {"started": time.monotonic(), "state": None, "processor": None,
            "ui_thread": None, "shutdown_reason": None}
DEFAULT_LOG_FORMAT = '%(asctime)s.%(msecs)03d - %(levelname)s - %(message)s'


class UIWorkerStalledError(RuntimeError):
    """UI 工作线程仍存活，但心跳长时间没有推进。"""


def _log_formatter():
    """构造本进程日志格式，不继承宿主可能设置的 JSON 日志模式。"""
    try:
        return logging.Formatter(LOG_FORMAT, datefmt=LOG_DATE_FORMAT)
    except (TypeError, ValueError):
        return logging.Formatter(DEFAULT_LOG_FORMAT, datefmt=LOG_DATE_FORMAT)


def configure_logging():
    root = logging.getLogger()
    root.handlers.clear()
    root.setLevel(getattr(logging, LOG_LEVEL))
    formatter = _log_formatter()
    stream = logging.StreamHandler()
    stream.setFormatter(formatter)
    rotating = RotatingFileHandler(LOG_FILE, maxBytes=LOG_MAX_BYTES,
                                   backupCount=LOG_BACKUP_COUNT, encoding="utf-8")
    rotating.setFormatter(formatter)
    root.addHandler(stream)
    root.addHandler(rotating)
    # 核心模块已经记录连接状态，隐藏第三方库重复且格式不一致的 INFO 输出。
    for noisy_logger in (
        "comtypes",
        "maim_message",
        "asyncio",
        "PIL",
        "urllib3",
    ):
        logging.getLogger(noisy_logger).setLevel(logging.WARNING)


def configure_exit_logging():
    for handler in exit_logger.handlers:
        with contextlib.suppress(Exception):
            handler.close()
    exit_logger.handlers.clear()
    exit_logger.setLevel(logging.INFO)
    exit_logger.propagate = False
    formatter = _log_formatter()
    handler = RotatingFileHandler(
        EXIT_LOG_FILE, maxBytes=EXIT_LOG_MAX_BYTES,
        backupCount=EXIT_LOG_BACKUP_COUNT, encoding="utf-8", delay=True)
    handler.setFormatter(formatter)
    exit_logger.addHandler(handler)


def _flush_logs():
    seen = set()
    for current_logger in (logging.getLogger(), exit_logger):
        for handler in current_logger.handlers:
            if id(handler) not in seen:
                seen.add(id(handler))
                with contextlib.suppress(Exception):
                    handler.flush()


def log_exit(reason, exc=None):
    """向独立退出日志写入完整的运行状态快照。"""
    now = time.monotonic()
    state = _runtime.get("state") or {}
    processor = _runtime.get("processor")
    ui_thread = _runtime.get("ui_thread")
    listener = state.get("listener")
    voice_backend = state.get("voice_backend")
    heartbeat = state.get("heartbeat")
    heartbeat_age = now - heartbeat if heartbeat is not None else None
    router_thread = getattr(processor, "_thread", None)
    router_connected = getattr(processor, "_router_connected", None)
    threads = [
        {"name": thread.name, "ident": thread.ident, "alive": thread.is_alive(),
         "daemon": thread.daemon}
        for thread in threading.enumerate()
    ]
    ui_status = listener.status if listener is not None else None
    details = {
        "exit_time": datetime.now(UTC).astimezone().isoformat(),
        "runtime_seconds": round(now - _runtime["started"], 3),
        "reason": reason,
        "threads": threads,
        "ui_thread_alive": ui_thread.is_alive() if ui_thread else None,
        "router_thread_alive": router_thread.is_alive() if router_thread else None,
        "last_heartbeat": state.get("heartbeat_at"),
        "heartbeat_age_seconds": round(heartbeat_age, 3) if heartbeat_age is not None else None,
        "ui_phase": state.get("phase"),
        "ui_thread_stack": state.get("ui_thread_stack"),
        "ui_command_active": ui_status.command_active if ui_status else None,
        "ui_recovery_active": ui_status.recovery_active if ui_status else None,
        "ui_media_active": ui_status.media_active if ui_status else None,
        "ui_reconnecting": ui_status.reconnecting if ui_status else None,
        "ui_command_age_seconds": (
            round(now - ui_status.command_started, 3)
            if ui_status and ui_status.command_started is not None else None),
        "ui_recovery_age_seconds": (
            round(now - ui_status.recovery_started, 3)
            if ui_status and ui_status.recovery_started is not None else None),
        "ui_media_age_seconds": (
            round(now - ui_status.media_started, 3)
            if ui_status and ui_status.media_started is not None else None),
        "listen_chat_count": (
            len(ui_status.listening_target_names) if ui_status else None),
        "wemai_ui_processor_running": (
            ui_status.wemai_ui_processor_running if ui_status else None),
        # 看门狗线程不能跨线程调用 UI 线程持有的自动化对象。
        "wemai_ui_connected": ui_status.connected if ui_status else None,
        "router_connected": router_connected,
        "router_restart_count": getattr(processor, "_router_restart_count", None),
        "router_error": repr(getattr(processor, "startup_error", None)) if processor else None,
        "outbound_backend": "wemai_voice_host",
        "voice_host_running": (
            voice_backend.is_running if voice_backend else None
        ),
        "voice_host_error": (
            repr(voice_backend.last_error) if voice_backend else None
        ),
    }
    exc_info = (type(exc), exc, exc.__traceback__) if exc is not None else None
    exit_logger.error("EXIT_DIAGNOSTIC %s", details, exc_info=exc_info)
    _flush_logs()


def _update_heartbeat(state):
    """UI worker 心跳：monotonic 时间每次循环都更新（微秒级），
    ISO 时间串只在跨秒时刷新，避免每 10ms 一次时区换算与格式化。"""
    now = time.monotonic()
    state["heartbeat"] = now
    last_iso = state.get("heartbeat_iso_second")
    if last_iso != int(now):
        state["heartbeat_iso_second"] = int(now)
        state["heartbeat_at"] = datetime.now(UTC).astimezone().isoformat()


def _ui_worker_stall_reason(state, now=None):
    heartbeat = state.get("heartbeat")
    if heartbeat is None:
        return None
    now = time.monotonic() if now is None else now
    listener = state.get("listener")
    ui_status = listener.status if listener is not None else None
    command_active = bool(ui_status and ui_status.command_active)
    recovery_active = bool(ui_status and ui_status.recovery_active)
    media_active = bool(ui_status and ui_status.media_active)
    reconnecting = bool(ui_status and ui_status.reconnecting)
    startup_active = state.get("phase") not in {"running", "failed"}
    # 出站发送在独立 wechat-send-* 线程执行；主 UI 循环仍会继续刷新
    # heartbeat，不能用总心跳掩盖后台发送线程卡死。
    if (
        command_active
        and ui_status
        and ui_status.command_started is not None
        and now - ui_status.command_started > UI_WORKER_BUSY_TIMEOUT_SECONDS
    ):
        return (
            f"微信后台发送任务超过 {UI_WORKER_BUSY_TIMEOUT_SECONDS:g} 秒未完成 "
            f"command_age={now - ui_status.command_started:.1f}s"
        )
    busy = (
        command_active
        or recovery_active
        or media_active
        or reconnecting
        or startup_active
    )
    limit = (
        UI_WORKER_BUSY_TIMEOUT_SECONDS
        if busy
        else UI_WORKER_IDLE_TIMEOUT_SECONDS
    )
    age = now - heartbeat
    if age <= limit:
        return None
    return (
        f"微信 UI worker 心跳超过 {limit:g} 秒未更新 "
        f"phase={state.get('phase') or 'unknown'} "
        f"command_active={command_active} "
        f"recovery_active={recovery_active} "
        f"media_active={media_active} reconnecting={reconnecting} "
        f"heartbeat_age={age:.1f}s"
    )


def _thread_stack(thread):
    if thread is None or thread.ident is None:
        return ""
    frame = sys._current_frames().get(thread.ident)
    if frame is None:
        return ""
    return "".join(traceback.format_stack(frame))[-16000:]


def _raise_if_ui_worker_stalled(state, ui_thread, now=None):
    reason = _ui_worker_stall_reason(state, now=now)
    if reason is None:
        return
    state["ui_thread_stack"] = _thread_stack(ui_thread)
    _runtime["shutdown_reason"] = reason
    stop_event.set()
    logger.critical(
        "%s\n微信 UI worker 当前堆栈:\n%s",
        reason,
        state["ui_thread_stack"] or "<unavailable>",
    )
    log_exit(reason)
    raise UIWorkerStalledError(reason)


def _restart_current_process():
    executable = sys.executable
    script = os.path.abspath(sys.argv[0])
    argv = [executable, script, *sys.argv[1:]]
    logger.critical("正在重启 WeMai 进程 argv=%r", argv)
    _flush_logs()
    os.execv(executable, argv)


async def _wait_for_ui_worker_startup(state, ui_thread, timeout, clock=None):
    """Wait for target initialization without imposing a fixed total deadline."""
    clock = clock or time.monotonic
    timeout = max(float(timeout), 0.0)
    started_at = clock()
    deadline = started_at + timeout if timeout else None
    next_progress_log = started_at + 15.0

    while not state["ready"].is_set():
        # The worker can publish ready between the loop condition and this body.
        if state["ready"].is_set():
            break
        if stop_event.is_set():
            return False
        if not ui_thread.is_alive():
            # Let run_ui_worker publish its error/ready state before diagnosing
            # an otherwise unexplained early thread exit.
            await asyncio.sleep(0)
            if state["ready"].is_set():
                break
            raise RuntimeError("微信 UI worker 在启动完成前退出")

        now = clock()
        if deadline is not None and now >= deadline:
            raise TimeoutError(
                f"微信 UI worker 启动超过配置时限 {timeout:g} 秒"
            )
        _raise_if_ui_worker_stalled(state, ui_thread, now=now)

        wait_for = 0.1
        if deadline is not None:
            wait_for = min(wait_for, max(deadline - now, 0.001))
        # Probe the threading.Event without blocking the Router event loop,
        # then yield for the bounded interval when it is still unset.
        if not state["ready"].wait(0):
            await asyncio.sleep(wait_for)

        now = clock()
        if not state["ready"].is_set() and now >= next_progress_log:
            listener = state.get("listener")
            opened = list(
                getattr(listener, "listening_target_names", ()) if listener else ()
            )
            logger.info(
                "微信 UI worker 仍在初始化 phase=%s elapsed=%.1fs "
                "opened_targets=%s（累计启动超时%s）",
                state.get("phase") or "unknown",
                now - started_at,
                opened,
                f"={timeout:g}s" if timeout else "已关闭",
            )
            next_progress_log = now + 15.0
    return True


def run_ui_worker(target_chats, commands, inbound_enabled, state, stop_event=None):
    """创建 WeMai 微信监听器，并把发送命令分派到各会话窗口。

    ``stop_event`` 默认为模块级 ``main.stop_event``，保留旧调用方的行为。
    :func:`main` 显式传入它持有的本地事件，使整个调用链可被独立测试。
    """
    if stop_event is None:
        stop_event = globals()["stop_event"]
    uia = None
    uia_initialized = False
    listener = None
    try:
        # 4.1.13 兼容探测：主窗口类名不再是 mmui::MainWindow 时，UIA 读屏
        # 自动化不可用，自动切换到无 UIA 的坐标+键盘兼容后端。
        compat_mode = _detect_compat_ui_mode()
        if compat_mode:
            state["phase"] = "compat_backend"
            logger.info("检测到微信 4.1.13+ 主窗口（非 mmui::MainWindow），"
                        "出站使用无 UIA 兼容后端")
        else:
            state["phase"] = "initializing_uia"
            from wx4py.core import uiautomation as uia

            uia.InitializeUIAutomationInCurrentThread()
            uia_initialized = True
        listener_cls = WeChatListenerCompat4113 if compat_mode else WeChatListener
        listener = listener_cls(
            target_chats=target_chats,
            callback=message_callback if inbound_enabled else None,
            command_queue=commands,
            stop_event=stop_event,
            heartbeat=lambda: _update_heartbeat(state),
            outgoing_registry=state.get("outgoing_registry"),
        )
        state["listener"] = listener
        state["phase"] = "restoring_main_window"
        listener.ensure_main_window_visible()
        state["phase"] = "opening_targets"
        listener.start_listening()
        state["listening_targets"] = list(listener.listening_target_names)
        state["phase"] = "running"
        state["ready"].set()
        while not stop_event.is_set():
            listener.process_commands(limit=1)
            _update_heartbeat(state)
            commands.wait(0.01)
        state["ui_exit_reason"] = "UI worker 正常结束"
    except BaseException as exc:
        state["error"] = exc
        state["phase"] = "failed"
        state["ui_exit_reason"] = f"UI worker 异常: {exc}"
        state["ready"].set()
        logger.exception("UI worker 异常")
        log_exit("UI worker 异常结束", exc)
    finally:
        if listener:
            try:
                listener.close()
            except Exception:
                logger.exception("清理微信监听资源失败")
        if uia_initialized:
            try:
                uia.UninitializeUIAutomationInCurrentThread()
            except Exception:
                logger.exception("释放 WeMai UIAutomation 失败")
        stop_event.set()


def _handle_signal(signum, _frame):
    logger.info("收到信号 %s，开始停止", signum)
    _runtime["shutdown_reason"] = f"收到信号 {signum}"
    stop_event.set()


def _register_shutdown_signals(handler):
    """注册跨平台停止信号；Windows CTRL_BREAK 对应 SIGBREAK。"""
    handled = [signal.SIGINT, signal.SIGTERM]
    sigbreak = getattr(signal, "SIGBREAK", None)
    if sigbreak is not None:
        handled.append(sigbreak)
    for current_signal in handled:
        signal.signal(current_signal, handler)


def _ui_worker_required(targets, outbound, ui_inbound, backend):
    """只要启用出站，就必须运行 WeMai 独立窗口线程。"""
    return bool(ui_inbound) or bool(outbound)


async def main(args, *, runtime=None, stop_event=None):
    """运行 WeMai 主事件循环。

    ``runtime`` 和 ``stop_event`` 使用仅关键字参数，便于测试注入全新状态；未传入
    时采用模块级默认对象，并把状态同步回模块全局变量以兼容信号处理和退出日志。
    """
    if runtime is None:
        runtime = {"started": time.monotonic(), "state": None, "processor": None,
                   "ui_thread": None, "shutdown_reason": None}
    else:
        runtime.setdefault("started", time.monotonic())
        runtime.setdefault("state", None)
        runtime.setdefault("processor", None)
        runtime.setdefault("ui_thread", None)
        runtime.setdefault("shutdown_reason", None)
    if stop_event is None:
        stop_event = threading.Event()
    else:
        stop_event.clear()

    # 将本次运行对象单向镜像到模块全局变量，供旧的信号处理和退出日志读取。
    # 测试只应读取该镜像，不应依靠修改全局对象来控制主循环。
    _runtime.clear()
    _runtime.update(runtime)
    globals()["stop_event"] = stop_event

    def _signal_handler(signum, _frame):
        logger.info("收到信号 %s，开始停止", signum)
        _runtime["shutdown_reason"] = f"收到信号 {signum}"
        stop_event.set()

    _register_shutdown_signals(_signal_handler)
    inbound = not args.maibot_to_wx
    outbound = not args.wx_to_maibot
    # 本地数据库读取全部会话；sidecar 在媒体处理前应用可选黑白名单。
    targets = []
    commands = UICommandQueue()
    outgoing_registry = OutgoingMessageRegistry()
    ui_inbound = False
    outbound_ui_gate = OutboundUIGate() if outbound else None
    voice_backend = (
        WeMaiVoiceBackend(
            subwindow_submit=commands.submit,
            outbound_ui_gate=outbound_ui_gate,
            voice_engine=os.getenv("WEMAI_VOICE_ENGINE", "native"),
        )
        if outbound
        else None
    )
    outbound_submit = (
        voice_backend.submit
        if voice_backend is not None
        else commands.submit
    )
    # 文本、图片、文件由 WeMai UI 发送，语音由 VoiceHost 在同一个 HWND 中发送。
    ui_required = _ui_worker_required(
        targets,
        outbound,
        ui_inbound,
        "wemai_voice_host",
    )
    processor = create_message_processor(
        ui_submit=outbound_submit if outbound else None,
        inbound_enabled=inbound,
        outbound_enabled=outbound,
        voice_outbound_enabled=outbound,
    )
    set_global_processor(processor)
    ui_thread = None
    inbound_listener = None
    state = {"ready": threading.Event(), "error": None, "listener": None,
             "inbound_listener": None,
             "outgoing_registry": outgoing_registry,
             "listening_targets": [],
             "heartbeat": time.monotonic(),
             "heartbeat_at": datetime.now(UTC).astimezone().isoformat(),
             "ui_exit_reason": None, "router_warning_at": 0,
             "phase": "pending"}
    state["voice_backend"] = voice_backend
    _runtime.update({"state": state, "processor": processor, "ui_thread": None})
    failure = None
    scheduled_manager = None
    try:
        if voice_backend is not None:
            await asyncio.to_thread(voice_backend.start)
        processor.start(timeout=20)
        logger.info("Router WebSocket 已连接")
        if ui_required:
            ui_thread = threading.Thread(
                target=run_ui_worker,
                args=(targets, commands, ui_inbound, state, stop_event),
                name="wechat-ui",
                daemon=True,
            )
            _runtime["ui_thread"] = ui_thread
            ui_thread.start()
            if not await _wait_for_ui_worker_startup(
                state,
                ui_thread,
                UI_WORKER_STARTUP_TIMEOUT_SECONDS,
            ):
                return
            if state["error"]:
                raise RuntimeError("微信 UI worker 启动失败") from state["error"]
        else:
            state["phase"] = "running_without_ui"

        # 定时任务在出站链路（UI worker + 语音宿主）就绪后启动；
        # 失败只降级为无定时推送，不影响消息转发主链路。
        if outbound:
            try:
                scheduled_manager = ScheduledTaskManager(outbound_submit)
                scheduled_manager.start()
            except Exception:
                scheduled_manager = None
                logger.error("定时任务模块启动失败，本次运行不执行定时推送",
                             exc_info=True)

        if inbound:
            # 把入站真 ID 和最新名称交给窗口层，改名后仍能命中原 HWND。
            def _record_recent_inbound(chat_name, session_id="", chat_type=""):
                listener = state.get("listener")
                recorder = getattr(listener, "record_recent_inbound", None)
                if recorder is not None:
                    recorder(chat_name, session_id, chat_type)

            inbound_listener = LocalWechatListener(
                callback=processor.enqueue_inbound_event,
                stop_event=stop_event,
                credentials_file=LOCAL_INBOUND_CREDENTIALS_FILE,
                node_executable=LOCAL_INBOUND_NODE,
                sidecar_script=LOCAL_INBOUND_SCRIPT,
                media_dir=IMAGE_SAVE_DIR,
                state_file=LOCAL_INBOUND_STATE_FILE,
                native_image_addon=LOCAL_INBOUND_NATIVE_IMAGE_ADDON,
                dispatch_workers=LOCAL_INBOUND_DISPATCH_WORKERS,
                poll_interval_ms=LOCAL_INBOUND_POLL_INTERVAL_MS,
                media_wait_seconds=LOCAL_INBOUND_MEDIA_WAIT_SECONDS,
                allowlist=LOCAL_INBOUND_ALLOWLIST,
                blocklist=LOCAL_INBOUND_BLOCKLIST,
                recency_recorder=_record_recent_inbound,
                account_profile_callback=processor.observe_account_profile,
                event_recorder=processor.record_event,
            )
            state["inbound_listener"] = inbound_listener
            await asyncio.to_thread(
                inbound_listener.start,
                LOCAL_INBOUND_STARTUP_TIMEOUT_SECONDS,
            )
            # 出站回读确认：4113 兼容后端发送后查询本地数据库验证消息已入库。
            # 回调在 UI worker 线程同步调用，等待 sidecar 响应。
            listener = state.get("listener")
            if listener is not None and hasattr(listener, "receipt_check"):
                listener.receipt_check = inbound_listener.request_outgoing_receipt
            # 停机消息补拉：WebUI 经 control_commands 表触发。
            processor.register_command_handler(
                "backfill",
                lambda payload: inbound_listener.request_backfill(
                    str(payload.get("sessionId") or ""),
                    float(payload.get("sinceMs") or 0),
                    count=int(payload.get("count") or 50),
                    timeout=30.0,
                ),
            )
            # 名单热更新：paused 走内存过滤，allow/block 同步给 Node sidecar。
            def _apply_filters(payload):
                from runtime_filters import runtime_filters

                paused = payload.get("paused")
                allowlist = payload.get("allowlist")
                blocklist = payload.get("blocklist")
                runtime_filters.apply(
                    paused=paused,
                    allowlist=allowlist,
                    blocklist=blocklist,
                )
                result = {}
                if allowlist is not None or blocklist is not None:
                    result = inbound_listener.update_filters(
                        allowlist=runtime_filters.snapshot()["allowlist"],
                        blocklist=runtime_filters.snapshot()["blocklist"],
                    )
                upsert_status(
                    processor._db_path,
                    {"filters": runtime_filters.snapshot()},
                )
                return result

            processor.register_command_handler("update_filters", _apply_filters)

        logger.info("服务已就绪 mode=%s inbound_source=%s configured_chats=%s "
                    "listening_chats=%s "
                    "image_auto_download=%s watchdog_idle=%ss "
                    "watchdog_busy=%ss auto_restart=%s",
                    "双向" if inbound and outbound else ("微信到MaiBot" if inbound else "MaiBot到微信"),
                    "local-database" if inbound else ("ui" if ui_inbound else "disabled"),
                    targets, state["listening_targets"],
                    IMAGE_AUTO_DOWNLOAD,
                    UI_WORKER_IDLE_TIMEOUT_SECONDS,
                    UI_WORKER_BUSY_TIMEOUT_SECONDS,
                    UI_WORKER_AUTO_RESTART)
        while not stop_event.is_set():
            if ui_thread is not None and not ui_thread.is_alive():
                stop_event.set()
                if state["error"]:
                    error = RuntimeError("UI worker 异常结束")
                    log_exit("主循环检测到 UI worker 异常结束", state["error"])
                    raise error from state["error"]
                log_exit(state["ui_exit_reason"] or "UI worker 未知原因结束")
                break
            if inbound_listener is not None and not inbound_listener.is_running:
                stop_event.set()
                error = inbound_listener.startup_error
                log_exit("微信入站 worker 异常结束", error)
                raise RuntimeError("微信入站 worker 异常结束") from error
            if (voice_backend is not None and not voice_backend.is_running
                    # native 引擎无子进程, is_running 恒为 False, 不适用本监督
                    and getattr(voice_backend, "voice_engine", "") != "native"):
                    stop_event.set()
                    error = voice_backend.last_error
                    log_exit("WeMai 语音宿主异常结束", error)
                    raise RuntimeError("WeMai 语音宿主异常结束") from error
            # Node sidecar 心跳 watchdog：60 秒未收到心跳按卡死处理，
            # 重启 sidecar 而不是等入站静默中断。
            if inbound_listener is not None and inbound_listener.is_running:
                last_heartbeat = getattr(inbound_listener, "last_heartbeat_at", None)
                if last_heartbeat is not None and \
                        time.monotonic() - last_heartbeat > 60:
                    logger.warning("本地入站 sidecar 心跳超时，重启入站进程")
                    try:
                        ready = await asyncio.to_thread(inbound_listener.restart, 30)
                        if not ready:
                            raise RuntimeError(
                                f"入站 sidecar 重启未就绪: {inbound_listener.startup_error}"
                            )
                    except Exception as exc:
                        stop_event.set()
                        log_exit("微信入站 sidecar 重启失败", exc)
                        raise
                    processor.record_event("warning", "本地入站 sidecar 心跳超时，已重启")
            # 运行时指标发布（供 WebUI 健康面板/托盘监控读取）。
            processor.publish_metric(
                "ui_heartbeat_age",
                round(time.monotonic() - state.get("heartbeat", time.monotonic()), 1),
            )
            if inbound_listener is not None:
                processor.publish_metric(
                    "node_last_heartbeat_ms",
                    int((time.monotonic() - (getattr(inbound_listener, "last_heartbeat_at", None) or time.monotonic())) * 1000),
                )
            processor.publish_metric(
                "voice_running",
                bool(voice_backend is not None and voice_backend.is_running),
            )
            if not processor.router_thread_alive():
                stop_event.set()
                log_exit("主循环检测到 Router worker 异常结束", processor.startup_error)
                raise RuntimeError("Router worker 异常结束") from processor.startup_error
            if ui_thread is not None:
                _raise_if_ui_worker_stalled(state, ui_thread)
                listener = state["listener"]
                ui_processor = getattr(listener, "processor", None)
                if ui_processor is not None and not ui_processor.is_running:
                    stop_event.set()
                    reason = "WeMai 消息监听处理器已停止运行"
                    log_exit(reason)
                    raise RuntimeError(reason)
            router_connected = processor.router_connected()
            if (not router_connected
                    and time.monotonic() - state["router_warning_at"] >= 30):
                state["router_warning_at"] = time.monotonic()
                logger.warning("Router 当前未连接，后台将持续尝试恢复")
            # 50 毫秒只检查状态和心跳，不执行微信 UI 操作。
            await asyncio.sleep(0.05)
        if state["error"] and not _runtime.get("shutdown_reason"):
            log_exit("停止事件由 UI worker 异常触发", state["error"])
            raise RuntimeError("UI worker 异常结束") from state["error"]
    except BaseException as exc:
        failure = exc
        raise
    finally:
        stop_event.set()
        stalled = isinstance(failure, UIWorkerStalledError)
        if scheduled_manager is not None:
            scheduled_manager.stop(timeout=3)
        if inbound_listener is not None:
            inbound_listener.close(timeout=2 if stalled else 10)
        processor.stop(timeout=2 if stalled else 15)
        if voice_backend is not None:
            voice_backend.close(timeout=2 if stalled else 10)
        if ui_thread:
            join_timeout = 1 if stalled else 10
            ui_thread.join(timeout=join_timeout)
            if ui_thread.is_alive():
                logger.error(
                    "UI worker 在 %s 秒内未退出；daemon 线程将随进程结束",
                    join_timeout,
                )
        set_global_processor(None)
        reason = (_runtime.get("shutdown_reason")
                  or (f"main 异常退出: {failure}" if failure else None)
                  or state.get("ui_exit_reason") or "main 正常退出")
        log_exit(reason, failure)


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="WeMai - 微信消息转发服务")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--all", action="store_true", help="启动双向转发（默认）")
    group.add_argument("--wx-to-maibot", action="store_true", help="仅微信到 MaiBot")
    group.add_argument("--maibot-to-wx", action="store_true", help="仅 MaiBot 到微信")
    return parser.parse_args(argv)


def cli_main():
    configure_logging()
    configure_exit_logging()
    print_config_info()
    exit_code = 0
    try:
        asyncio.run(main(parse_args()))
    except KeyboardInterrupt:
        log_exit("KeyboardInterrupt")
    except UIWorkerStalledError as exc:
        logger.critical("检测到微信 UI worker 卡死: %s", exc)
        if UI_WORKER_AUTO_RESTART:
            try:
                _restart_current_process()
            except Exception:
                logger.exception("自动重启 WeMai 进程失败")
        exit_code = 1
    except Exception as exc:
        logger.exception("程序异常退出")
        log_exit("程序异常退出", exc)
        exit_code = 1
    finally:
        _flush_logs()
        logging.shutdown()
    return exit_code


if __name__ == "__main__":
    sys.exit(cli_main())
