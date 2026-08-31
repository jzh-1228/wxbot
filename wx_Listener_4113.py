"""微信 4.1.13+ 无 UIA 出站兼容后端。

背景：微信 4.1.13 把聊天界面移入 MMUIRenderSubWindowHW GPU 合成表面，
UIA 控件树（mmui::*）不再暴露，wx_Listener 的读屏自动化失效。本模块用
Win32 窗口管理 + 坐标 + 键盘 + 剪贴板 + 系统文件对话框实现同等出站能力：

- 会话打开：主窗口恢复并固定尺寸 → 点击搜索框（逻辑坐标×窗口DPI）→
  剪贴板粘贴会话名 → 双击搜索首条结果 → 按"独立窗口标题==会话名"验证；
- 文本：激活独立窗口（默认焦点即输入框）→ 剪贴板粘贴 → Enter；
- 图片：GDI+ 把文件载入剪贴板（CF_DIB+CF_BITMAP）→ 粘贴 → Enter；
- 文件：点击输入工具栏"文件"按钮 → 系统打开对话框（Win32 控件）→
  WM_SETTEXT 路径 → 发送；
- 语音：实现 resolve_window_handle 命令，VoiceHost 流程不变。

与 wx_Listener.WeChatListener 的接口兼容点（main.py 依赖）：
构造参数、ensure_main_window_visible、start_listening、listening_target_names、
process_commands、close、status、is_running、startup_error，以及命令动作
"send" / "stop" / "resolve_window_handle"。
"""

from __future__ import annotations

import re

_THINK_BLOCK_RE = re.compile(r"<think>[\s\S]*?</think>", re.IGNORECASE)


def _sanitize_outbound_text(text: str) -> str:
    """出站文本兜底净化: 剥离推理模型内嵌的 <think> 区块。

    正常路径 MaiBot 已剥离思考内容; 但插件润色等旁路产物偶发携带,
    一旦发到会话用户就会看到模型的内心独白。适配器做最后一道防御。"""
    if "<" not in text or "think" not in text.lower():
        return text
    cleaned = _THINK_BLOCK_RE.sub("", text).strip()
    idx = cleaned.lower().find("<think>")
    if idx != -1:
        cleaned = cleaned[:idx].rstrip()
    return cleaned


import ctypes
import logging
import ntpath
import os
import threading
import time
from ctypes import wintypes

logger = logging.getLogger(__name__)

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32
gdi32 = ctypes.windll.gdi32

kernel32.GlobalAlloc.restype = ctypes.c_void_p
kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
kernel32.GlobalLock.restype = ctypes.c_void_p
kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
user32.SetClipboardData.restype = ctypes.c_void_p
user32.SetClipboardData.argtypes = [wintypes.UINT, ctypes.c_void_p]
user32.SetWindowPos.argtypes = [
    wintypes.HWND, wintypes.HWND, wintypes.INT, wintypes.INT,
    wintypes.INT, wintypes.INT, wintypes.UINT,
]

try:
    ctypes.windll.shcore.SetProcessDpiAwareness(2)
except Exception:
    pass

HWND_TOPMOST = -1
HWND_NOTOPMOST = -2
SWP_NOMOVE_NOSIZE = 0x0003
SW_RESTORE = 9
CF_UNICODETEXT = 13
CF_DIB = 8
CF_BITMAP = 2
VK_CONTROL = 0x11
VK_MENU = 0x12
VK_RETURN = 0x0D
VK_V = 0x56
WM_CLOSE = 0x0010
WM_SETTEXT = 0x000C
WM_GETTEXT = 0x000D
WM_COMMAND = 0x0111

# 主窗口逻辑布局（@96DPI 逻辑像素，相对窗口客户区左上角）：
# 搜索框中心、搜索结果首行中心、会话列表首行中心（备选路径）。
# 坐标均相对窗口左上角，与窗口尺寸/位置无关——主窗口保持用户自己的
# 位置和大小，不做任何 MoveWindow 归一化。
_MAIN_SEARCH_LOGICAL = (130, 56)
_MAIN_FIRST_RESULT_LOGICAL = (167, 105)
# 独立窗口逻辑布局：输入框（底部中央，按窗口尺寸比例）、工具栏"文件"按钮。
_SUB_INPUT_BOTTOM_LOGICAL = 108
_SUB_FILE_ICON_LOGICAL = (108, 52)

_SUB_WINDOW_OPEN_TIMEOUT = 8.0
# 独立窗口闲置多久后下次发送时换新（4.1.13 输入假死规避）。只关机器人
# 自己开的独立窗口，不触碰主窗口；间隔放长以覆盖连续聊天场景。
_SUB_WINDOW_TTL_SECONDS = float(os.getenv("WEMAI_SUB_WINDOW_TTL", "1800"))
# 主窗口假死兜底（关窗进托盘 -> 重新拉起）默认关闭：该动作对使用者
# 观感等同微信崩溃重启，仅搜索连续失败且显式配置时才允许执行。
_ALLOW_MAIN_RESTART = os.getenv("WEMAI_ALLOW_MAIN_RESTART", "") == "1"
_FOREGROUND_TIMEOUT = 5.0


def _logical_scale(hwnd):
    """返回窗口 DPI 缩放比（96DPI=1.0）。"""
    try:
        dpi = ctypes.windll.user32.GetDpiForWindow(hwnd)
        if dpi:
            return dpi / 96.0
    except Exception:
        pass
    return 1.0


def _pt(x, y):
    return wintypes.POINT(int(x), int(y))


class BMIH(ctypes.Structure):
    _fields_ = [("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG),
                ("biHeight", wintypes.LONG), ("biPlanes", wintypes.WORD),
                ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
                ("biSizeImage", wintypes.DWORD), ("biXPels", wintypes.LONG),
                ("biYPels", wintypes.LONG), ("biClrUsed", wintypes.DWORD),
                ("biClrImportant", wintypes.DWORD)]


class _Rect(ctypes.Structure):
    _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long),
                ("right", ctypes.c_long), ("bottom", ctypes.c_long)]


def _window_rect(hwnd):
    r = _Rect()
    user32.GetWindowRect(hwnd, ctypes.byref(r))
    return r


def _window_class(hwnd):
    buf = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(hwnd, buf, 256)
    return buf.value


def _window_title(hwnd):
    buf = ctypes.create_unicode_buffer(512)
    user32.GetWindowTextW(hwnd, buf, 512)
    return buf.value


def _enum_top_windows():
    out = []

    @ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
    def cb(h, _l):
        out.append(h)
        return True

    user32.EnumWindows(cb, 0)
    return out


def _weixin_pids():
    pids = set()
    arr = (wintypes.DWORD * 4096)()
    needed = wintypes.DWORD()
    psapi = ctypes.windll.psapi
    if psapi.EnumProcesses(ctypes.byref(arr), ctypes.sizeof(arr), ctypes.byref(needed)):
        for i in range(needed.value // ctypes.sizeof(wintypes.DWORD)):
            if arr[i]:
                pids.add(arr[i])
    return pids


def _window_pid(hwnd):
    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return pid.value


_PID_WEIXIN_CACHE = {}


def _pid_is_weixin(pid):
    """进程映像名是否为 Weixin.exe（ctypes 实现，不依赖 psutil）。"""
    if pid in _PID_WEIXIN_CACHE:
        return _PID_WEIXIN_CACHE[pid]
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        _PID_WEIXIN_CACHE[pid] = False
        return False
    try:
        buf = ctypes.create_unicode_buffer(512)
        size = wintypes.DWORD(512)
        ok = kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size))
        result = bool(ok) and buf.value.lower().endswith("weixin.exe")
    finally:
        kernel32.CloseHandle(handle)
    _PID_WEIXIN_CACHE[pid] = result
    return result


def find_weixin_windows(title=None, min_width=200):
    """枚举所有 Weixin.exe 进程的顶层可见窗口 [(hwnd, pid, title, class)]。"""
    results = []
    for hwnd in _enum_top_windows():
        if not user32.IsWindowVisible(hwnd):
            continue
        r = _window_rect(hwnd)
        if r.right - r.left < min_width:
            continue
        t = _window_title(hwnd)
        if title is not None and t != title:
            continue
        pid = _window_pid(hwnd)
        if not _pid_is_weixin(pid):
            continue
        results.append((hwnd, pid, t, _window_class(hwnd)))
    return results


def _process_image_path(pid):
    handle = kernel32.OpenProcess(0x1000, False, pid)
    if not handle:
        return None
    try:
        buf = ctypes.create_unicode_buffer(512)
        size = wintypes.DWORD(512)
        if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return buf.value
    finally:
        kernel32.CloseHandle(handle)
    return None


def find_main_window(pid=None):
    """找微信主窗口（标题=微信 的最大可见窗口）。

    多开时优先级：显式 pid 参数 > WEMAI_COMPAT_MAIN_PID 环境变量 > 面积最大者。
    """
    if pid is None:
        env_pid = os.getenv("WEMAI_COMPAT_MAIN_PID", "").strip()
        if env_pid.isdigit():
            pid = int(env_pid)
    candidates = [
        (h, p, t, c) for h, p, t, c in find_weixin_windows(title="微信")
        if pid is None or p == pid
    ]
    if not candidates:
        return None
    candidates.sort(key=lambda item: -_window_rect(item[0]).right)
    return candidates[0][0]


class CompatListenerStatus:
    """main.py 期望的最小 status 接口。

    注意：command_started 是看门狗 _ui_worker_stall_reason 的必读字段，
    缺失会在首次 command_active 时抛 AttributeError 并触发核心重启。
    """

    def __init__(self, listener):
        self._listener = listener

    @property
    def is_running(self):
        return self._listener.running

    @property
    def command_active(self):
        return self._listener.command_active

    @property
    def command_started(self):
        return self._listener.command_started

    @property
    def media_started(self):
        return None

    @property
    def recovery_started(self):
        return None

    @property
    def connected(self):
        return self._listener.running

    @property
    def wemai_ui_processor_running(self):
        return self._listener.running

    @property
    def listening_target_names(self):
        return self._listener.listening_target_names

    @property
    def recovery_active(self):
        return False

    @property
    def media_active(self):
        return False

    @property
    def reconnecting(self):
        return False

    def stop(self):
        self._listener.running = False


class WeChatListenerCompat4113:
    """wx_Listener.WeChatListener 的 4.1.13 无 UIA 兼容实现。"""

    def __init__(self, target_chats=None, callback=None, command_queue=None,
                 stop_event=None, heartbeat=None, outgoing_registry=None,
                 main_window_hwnd=None, receipt_check=None):
        self.target_specs = self._normalize_targets(target_chats)
        self.target_names = [item["name"] for item in self.target_specs]
        self.listening_target_names = []
        self.callback = callback
        self.commands = command_queue
        self.stop_event = stop_event
        self.heartbeat = heartbeat
        self.outgoing_registry = outgoing_registry
        # 出站回读确认：发送后查询本地数据库验证消息已入库。
        # 由 main.py 在入站 sidecar 就绪后注入；None 时跳过确认。
        self.receipt_check = receipt_check
        self.running = False
        self.startup_error = None
        self.command_active = False
        self.command_started = None
        self._closed = False
        # 会话名 -> (独立窗口 hwnd, 是否由机器人打开)。用户手动打开的
        # 窗口在 close/TTL 换新时不能关闭。
        self._sessions = {}
        self._session_opened_at = {}
        self._session_locks = {}
        self._session_locks_guard = threading.Lock()
        self._main_lock = threading.RLock()
        self._main_hwnd = main_window_hwnd
        self._main_pid = None
        self._clipboard_sequence = None

    # ---------- 构造辅助 ----------

    @staticmethod
    def _normalize_targets(target_chats):
        if not target_chats:
            return []
        specs = []
        for item in target_chats:
            if isinstance(item, str):
                specs.append({"name": item})
            elif isinstance(item, dict) and item.get("name"):
                specs.append({"name": str(item["name"]), "type": item.get("type")})
        return specs

    # ---------- 生命周期 ----------

    def ensure_main_window_visible(self):
        """找到微信主窗口并确保其可见。

        主窗口的位置和大小完全保持用户自己的布局，不做 MoveWindow——
        搜索框/首行结果坐标均相对窗口左上角，与窗口尺寸无关。
        主窗口整体进托盘（可见窗口消失）时，重新启动 Weixin.exe 让
        已登录实例自行恢复主窗口，这是唯一需要的"恢复"动作。
        """
        with self._main_lock:
            hwnd = self._main_hwnd or find_main_window()
            if hwnd and user32.IsWindow(hwnd) and user32.IsWindowVisible(hwnd):
                if user32.IsIconic(hwnd):
                    user32.ShowWindow(hwnd, SW_RESTORE)
                self._main_hwnd = hwnd
                self._main_pid = _window_pid(hwnd)
                logger.info("微信主窗口已就绪 hwnd=%s", hwnd)
                return hwnd
            logger.warning("主窗口不可见（可能被收进托盘），尝试重新拉起微信")
            return self._relaunch_and_wait_main()

    def _relaunch_and_wait_main(self, timeout=12.0):
        """主窗口进托盘后的温和恢复：启动 Weixin.exe 让已登录实例恢复主窗口。"""
        exe = None
        if self._main_hwnd and user32.IsWindow(self._main_hwnd):
            exe = _process_image_path(_window_pid(self._main_hwnd))
        if not exe:
            for _h, _p, _t, _c in find_weixin_windows(min_width=0):
                exe = _process_image_path(_window_pid(_h))
                if exe:
                    break
        if exe:
            try:
                import subprocess
                subprocess.Popen([exe])
            except Exception:
                logger.exception("重新拉起微信失败")
        deadline = time.time() + timeout
        hwnd = None
        while time.time() < deadline:
            time.sleep(0.8)
            # 多开时必须钉住原实例：主窗口句柄失效后无 PID 的“面积最大”
            # 选择可能落到另一个微信实例，消息会发到错误账号。
            hwnd = find_main_window(pid=self._main_pid)
            if hwnd:
                break
        if not hwnd:
            raise RuntimeError(
                "未找到微信主窗口（标题=微信 的可见窗口）。"
                "请先登录微信；多开时可用 WEMAI_COMPAT_MAIN_PID 指定进程。"
            )
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, SW_RESTORE)
        self._main_hwnd = hwnd
        self._main_pid = _window_pid(hwnd)
        # 托盘拉起后的窗口渲染需要时间，立刻点击搜索框会全部落空
        # （2026-08-30 21:09 实测 4 连败），等它稳定后再返回。
        time.sleep(2.5)
        logger.info("微信主窗口已恢复 hwnd=%s", hwnd)
        return hwnd

    def start_listening(self):
        self.running = True

    def start(self):
        self.start_listening()

    @property
    def is_running(self):
        return self.running

    def close(self):
        if self._closed:
            return
        self._closed = True
        self.running = False
        # 只关闭由机器人打开的独立窗口；用户手动打开的窗口保持不动。
        for hwnd, opened_by_bot in list(self._sessions.values()):
            if not opened_by_bot:
                continue
            try:
                user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
            except Exception:
                pass
        self._sessions.clear()

    @property
    def status(self):
        return CompatListenerStatus(self)

    # ---------- 命令循环 ----------

    def process_commands(self, limit=1):
        if self.stop_event is not None and self.stop_event.is_set():
            return
        executed = 0
        while executed < max(limit, 1) or limit <= 0:
            try:
                command = self.commands.get_nowait()
            except Exception:
                break
            if command is None:
                break
            self.command_active = True
            self.command_started = time.monotonic()
            try:
                if command.action == "send":
                    receiver, kind, data = command.args[0], command.args[1], command.args[2]
                    try:
                        result = self.send(receiver, kind, data)
                        command.future.set_result(result)
                    except BaseException as exc:
                        logger.exception("兼容后端发送异常 receiver=%r kind=%r", receiver, kind)
                        if not command.future.done():
                            command.future.set_exception(exc)
                    finally:
                        self.commands.task_done()
                elif command.action == "stop":
                    self.running = False
                    command.future.set_result(True)
                    self.commands.task_done()
                elif command.action == "select_session_in_main":
                    receiver = str(command.args[0]).strip()
                    try:
                        main_hwnd = self._ensure_main()
                        hwnd = self._select_session_in_main(main_hwnd, receiver)
                        command.future.set_result(int(hwnd))
                    except BaseException as exc:
                        if not command.future.done():
                            command.future.set_exception(exc)
                    finally:
                        self.commands.task_done()
                elif command.action == "resolve_window_handle":
                    receiver = str(command.args[0]).strip()
                    try:
                        hwnd = self._get_or_open_session(receiver)
                        command.future.set_result(int(hwnd))
                    except BaseException as exc:
                        if not command.future.done():
                            command.future.set_exception(exc)
                    finally:
                        self.commands.task_done()
                else:
                    command.future.set_exception(
                        RuntimeError(f"兼容后端不支持命令: {command.action}")
                    )
                    self.commands.task_done()
            finally:
                self.command_active = False
                self.command_started = None
            executed += 1
            if limit > 0 and executed >= limit:
                break
        if self.heartbeat is not None:
            try:
                self.heartbeat()
            except Exception:
                pass

    # ---------- 会话管理 ----------

    def _get_or_open_session(self, chat_name):
        name = str(chat_name).strip()
        entry = self._sessions.get(name)
        hwnd = entry[0] if entry else None
        if hwnd and user32.IsWindow(hwnd) and _window_title(hwnd) == name:
            # 4.1.13 独立窗口闲置很久后输入管线会假死（实测渲染正常但
            # 鼠标键盘全部无效）。超过 TTL 后下次发送换新窗口：只关机器人
            # 自己开的这个独立窗口，不触碰主窗口。发送失败时的换新重试
            # 在 send() 内，TTL 只是兜底。
            opened_at = self._session_opened_at.get(name, 0)
            if time.monotonic() - opened_at > _SUB_WINDOW_TTL_SECONDS:
                logger.info("独立窗口超过 %gs，换新 chat=%s",
                            _SUB_WINDOW_TTL_SECONDS, name)
                if entry[1]:
                    try:
                        user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
                    except Exception:
                        pass
                self._sessions.pop(name, None)
                time.sleep(0.6)
            else:
                return hwnd
        if hwnd:
            self._sessions.pop(name, None)
        # 复用扫描必须在 _ensure_main 之前: 屏幕上已有同名独立窗口时直接
        # 用它, 主窗口哪怕收进托盘也不需要拉起——发送零打扰。
        for h, _p, t, _c in find_weixin_windows():
            if t == name:
                logger.info("复用已存在的独立窗口 chat=%s hwnd=%s", name, h)
                # 用户手动打开的窗口标记 opened_by_bot=False，close/TTL 不关闭。
                self._sessions[name] = (h, False)
                self._session_opened_at[name] = time.monotonic()
                return h
        with self._main_lock:
            main_hwnd = self._ensure_main()
            hwnd = self._open_subwindow_via_search(main_hwnd, name)
            self._sessions[name] = (hwnd, True)
            self._session_opened_at[name] = time.monotonic()
            logger.info("独立窗口已打开 chat=%s hwnd=%s", name, hwnd)
            return hwnd

    def _ensure_main(self):
        if self._main_hwnd and user32.IsWindow(self._main_hwnd) \
                and _window_title(self._main_hwnd) == "微信":
            user32.ShowWindow(self._main_hwnd, SW_RESTORE)
            return self._main_hwnd
        return self.ensure_main_window_visible()

    def _open_subwindow_via_search(self, main_hwnd, chat_name):
        """搜索打开独立窗口。

        搜索框粘贴会话名后，列表会先就地过滤（可双击弹出独立窗口），
        约 1 秒后自动升级为搜一搜整页（此时双击无效）。因此粘贴后
        立即快速双击首行，并用窗口标题作为最终判据；失败则 Esc 复位重试。

        失败处理原则：主窗口只读使用——只重新发现窗口句柄再做一轮搜索，
        绝不重启/挪动主窗口。托盘重启兜底仅在 WEMAI_ALLOW_MAIN_RESTART=1
        时启用（默认关闭）。
        """
        last_error = None
        for phase in (1, 2):
            if phase == 2:
                # 第一轮全败：重新确认主窗口句柄（可能已变化）后再试一轮
                logger.warning("搜索打开独立窗口第一轮失败，重新确认主窗口后重试 chat=%s",
                               chat_name)
                main_hwnd = self._ensure_main()
            for attempt in range(2):
                hwnd = self._search_open_once(main_hwnd, chat_name)
                if hwnd:
                    return hwnd
                last_error = (
                    f"搜索打开独立窗口失败(第{phase}轮第{attempt + 1}次): "
                    f"未出现标题为 {chat_name!r} 的新窗口"
                )
        if _ALLOW_MAIN_RESTART:
            logger.warning("搜索连续失败，执行主窗口托盘重启兜底（WEMAI_ALLOW_MAIN_RESTART=1）")
            main_hwnd = self._recover_main_by_tray_restart()
            for attempt in range(2):
                hwnd = self._search_open_once(main_hwnd, chat_name)
                if hwnd:
                    return hwnd
            raise RuntimeError(
                f"搜索打开独立窗口失败(托盘重启后仍失败): {chat_name!r}"
            )
        raise RuntimeError(f"{last_error}; 主窗口重启兜底未启用")

    def _select_session_in_main(self, main_hwnd, chat_name):
        """在主窗口内选中目标会话(搜索粘贴后单击首行, 不弹独立窗口)。

        语音回退路径: 右 Alt 录音只需要目标会话位于前台窗口, 独立窗口
        打不开(搜索竞态/窗口被占用)时, 主窗口内联选择同样可用。"""
        scale = _logical_scale(main_hwnd)
        r = _window_rect(main_hwnd)
        sx = r.left + int(_MAIN_SEARCH_LOGICAL[0] * scale)
        sy = r.top + int(_MAIN_SEARCH_LOGICAL[1] * scale)
        fx = r.left + int(_MAIN_FIRST_RESULT_LOGICAL[0] * scale)
        fy = r.top + int(_MAIN_FIRST_RESULT_LOGICAL[1] * scale)
        self._force_foreground(main_hwnd)
        self._click(sx, sy)
        time.sleep(0.25)
        self._key_combo(VK_CONTROL, ord("A"))
        time.sleep(0.05)
        self._set_clipboard_text(chat_name)
        self._key_combo(VK_CONTROL, VK_V)
        time.sleep(0.4)
        self._click(fx, fy)          # 单击首行: 主窗口内打开会话
        time.sleep(1.2)
        # Esc 收起搜索浮层, 确保回到聊天界面且输入区可用
        user32.keybd_event(0x1B, 0, 0, 0)
        user32.keybd_event(0x1B, 0, 2, 0)
        time.sleep(0.4)
        logger.info("已在主窗口内联选择会话 chat=%s", chat_name)
        return main_hwnd

    def _search_open_once(self, main_hwnd, chat_name, wait=2.2):
        """执行一轮搜索打开，成功返回新独立窗口 hwnd，失败返回 None。"""
        if self.stop_event is not None and self.stop_event.is_set():
            raise RuntimeError("停止中，取消打开会话")
        scale = _logical_scale(main_hwnd)
        r = _window_rect(main_hwnd)
        main_pid = _window_pid(main_hwnd)
        sx = r.left + int(_MAIN_SEARCH_LOGICAL[0] * scale)
        sy = r.top + int(_MAIN_SEARCH_LOGICAL[1] * scale)
        fx = r.left + int(_MAIN_FIRST_RESULT_LOGICAL[0] * scale)
        fy = r.top + int(_MAIN_FIRST_RESULT_LOGICAL[1] * scale)
        self._force_foreground(main_hwnd)
        self._click(sx, sy)
        time.sleep(0.25)
        self._key_combo(VK_CONTROL, ord("A"))
        time.sleep(0.05)
        self._set_clipboard_text(chat_name)
        self._key_combo(VK_CONTROL, VK_V)
        time.sleep(0.3)
        before = self._snapshot_subwindows()
        self._double_click(fx, fy)
        hwnd = self._wait_subwindow(chat_name, before, main_pid, timeout=wait)
        if hwnd:
            return hwnd
        logger.warning("搜索打开独立窗口失败: 未出现标题为 %r 的新窗口", chat_name)
        # Esc 关闭可能打开的搜一搜整页，复位到会话列表
        self._force_foreground(main_hwnd)
        user32.keybd_event(0x1B, 0, 0, 0)
        user32.keybd_event(0x1B, 0, 2, 0)
        time.sleep(0.5)
        return None

    def _recover_main_by_tray_restart(self):
        """主窗口输入管线假死时的最后手段（默认禁用）: 关窗进托盘 -> 重新拉起。

        微信 4.1.13 多开下壳窗口可能出现"渲染正常但输入全忽略"的死状态
        （实测鼠标键盘均无效、IsHungAppWindow 为假）。关闭主窗口只会隐藏
        到托盘（不登出），再次启动 Weixin.exe 会恢复主窗口。

        该动作对正在使用微信的人观感等同崩溃重启，因此仅在显式配置
        WEMAI_ALLOW_MAIN_RESTART=1 时才会执行；恢复时把主窗口放回重启前
        的原位置原尺寸，不套用任何预设布局。
        """
        if not _ALLOW_MAIN_RESTART:
            raise RuntimeError("主窗口托盘重启兜底未启用（WEMAI_ALLOW_MAIN_RESTART!=1）")
        main_hwnd = self._ensure_main()
        pid = _window_pid(main_hwnd)
        exe = _process_image_path(pid)
        original_rect = _window_rect(main_hwnd)
        logger.warning(
            "主窗口托盘重启兜底开始 pid=%s hwnd=%s（完成后恢复原位置）",
            pid, main_hwnd)
        user32.PostMessageW(main_hwnd, WM_CLOSE, 0, 0)
        time.sleep(2.0)
        deadline = time.time() + 15.0
        new_main = None
        launched = False
        while time.time() < deadline:
            time.sleep(0.8)
            for h, p, t, c in find_weixin_windows(title="微信", min_width=800):
                if h != main_hwnd and _window_pid(h) == pid:
                    new_main = h
                    break
            if new_main:
                break
            if exe and not launched:
                launched = True
                try:
                    import subprocess
                    subprocess.Popen([exe])
                except Exception:
                    logger.exception("重新拉起微信失败")
        if not new_main:
            for h, p, t, c in find_weixin_windows(title="微信", min_width=800):
                if _window_pid(h) == pid:
                    new_main = h
                    break
        if not new_main:
            raise RuntimeError("托盘重启兜底失败: 主窗口未恢复")
        time.sleep(0.8)
        user32.MoveWindow(
            new_main,
            original_rect.left, original_rect.top,
            original_rect.right - original_rect.left,
            original_rect.bottom - original_rect.top,
            True,
        )
        self._main_hwnd = new_main
        self._sessions.clear()
        logger.info("主窗口托盘重启完成 hwnd=%s（已恢复原位置）", new_main)
        return new_main

    def _snapshot_subwindows(self):
        return {h for h, _p, t, _c in find_weixin_windows() if t}

    def _wait_subwindow(self, chat_name, before, pid=None, timeout=None):
        deadline = time.time() + (timeout or _SUB_WINDOW_OPEN_TIMEOUT)
        while time.time() < deadline:
            time.sleep(0.3)
            for h, p, t, _c in find_weixin_windows():
                if p == pid and h not in before and t == chat_name:
                    return h
        return None

    # ---------- 发送 ----------

    def send(self, receiver, kind, data):
        if kind not in {"text", "image", "file"}:
            raise ValueError(f"不支持发送类型: {kind}")
        name = str(receiver).strip()
        lock = self._lock_for(name)
        with lock:
            self.command_active = True
            try:
                hwnd = self._get_or_open_session(name)
                if _window_title(hwnd) != name:
                    self._sessions.pop(name, None)
                    hwnd = self._get_or_open_session(name)
                started_ms = int(time.time() * 1000)
                try:
                    self._dispatch_send(hwnd, kind, data, name)
                except Exception:
                    # 窗口在手但发送失败（4.1.13 输入管线可能已假死）：
                    # 关掉这个独立窗口换新重试一次。只换独立窗口，不动
                    # 主窗口；新窗口输入框为空，不存在内容拼接风险。
                    logger.warning("发送失败，换新独立窗口重试 chat=%s kind=%s",
                                   name, kind)
                    self._sessions.pop(name, None)
                    try:
                        user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
                    except Exception:
                        pass
                    time.sleep(0.6)
                    hwnd = self._get_or_open_session(name)
                    self._dispatch_send(hwnd, kind, data, name)
                # 出站回读确认：查询本地数据库验证消息已入库。确认失败只记
                # 日志（结果未知，绝不重试——retry_safe=False 语义）。
                self._confirm_outgoing_receipt(name, started_ms)
                return True
            finally:
                self.command_active = False

    def _confirm_outgoing_receipt(self, name, started_ms):
        check = self.receipt_check
        if check is None:
            return
        try:
            found, matched = check(name, started_ms, timeout=5.0)
            logger.info(
                "出站回读确认 target=%s found=%s matched_create_time=%s",
                name, found, matched)
        except Exception as exc:
            logger.warning(
                "出站回读确认失败（结果未知，不重试） target=%s: %s",
                name, exc)

    def _dispatch_send(self, hwnd, kind, data, name):
        if kind == "text":
            self._send_text(hwnd, str(data))
        elif kind == "image":
            self._send_image(hwnd, str(data))
        else:
            paths = list(data) if isinstance(data, (list, tuple)) else [str(data)]
            self._send_files(hwnd, paths)
        if self.outgoing_registry is not None:
            try:
                if kind == "text":
                    self.outgoing_registry.record(name, str(data))
                else:
                    file_names = [ntpath.basename(str(p)) for p in (
                        list(data) if isinstance(data, (list, tuple)) else [data])]
                    if kind == "image":
                        for n in file_names:
                            self.outgoing_registry.record(name, "图片")
                    else:
                        for n in file_names:
                            self.outgoing_registry.record(name, n)
            except Exception:
                logger.debug("outgoing_registry 记录失败", exc_info=True)

    def _lock_for(self, name):
        with self._session_locks_guard:
            return self._session_locks.setdefault(name, threading.RLock())

    def _send_text(self, hwnd, text):
        text = _sanitize_outbound_text(text)
        if not text:
            raise ValueError("净化后文本为空(仅含 think 区块)，拒绝发送")
        self._focus_subwindow_input(hwnd)
        self._set_clipboard_text(text)
        self._key_combo(VK_CONTROL, VK_V)
        time.sleep(0.5)
        self._press_enter(hwnd)
        time.sleep(0.4)

    def _send_image(self, hwnd, path):
        if not os.path.isfile(path):
            raise FileNotFoundError(path)
        self._focus_subwindow_input(hwnd)
        if not self._clipboard_set_image(path):
            raise RuntimeError(f"图片载入剪贴板失败: {path}")
        self._key_combo(VK_CONTROL, VK_V)
        time.sleep(0.9)
        self._press_enter(hwnd)
        time.sleep(0.6)

    def _send_files(self, hwnd, paths):
        for path in paths:
            if not os.path.isfile(path):
                raise FileNotFoundError(path)
        self._focus_subwindow_input(hwnd)
        r = _window_rect(hwnd)
        scale = _logical_scale(hwnd)
        fx = r.left + int(_SUB_FILE_ICON_LOGICAL[0] * scale)
        fy = r.bottom - int(_SUB_FILE_ICON_LOGICAL[1] * scale)
        self._click(fx, fy)
        # 对话框必须属于微信进程；标题含警示/确认类关键词的一律拒绝，
        # 防止把文件路径写进无关对话框并代点“确定”。
        dlg = self._wait_file_dialog(pid=_window_pid(hwnd))
        if not dlg:
            raise RuntimeError("文件对话框未出现")
        edit = self._find_dialog_edit(dlg)
        if len(paths) == 1:
            text = paths[0]
        else:
            text = " ".join(f'"{p}"' for p in paths)
        if edit:
            user32.SendMessageW(edit, WM_SETTEXT, 0, text)
        else:
            self._set_clipboard_text(text)
            self._key_combo(VK_CONTROL, VK_V)
        time.sleep(0.4)
        if edit and self._dialog_edit_text(edit) != text:
            raise RuntimeError("文件对话框文件名写入验证失败，拒绝确认")
        user32.SendMessageW(dlg, WM_COMMAND, 1, 0)  # IDOK
        time.sleep(0.8)
        self._press_enter(hwnd)
        time.sleep(0.6)

    def _focus_subwindow_input(self, hwnd):
        if not self._force_foreground(hwnd):
            raise RuntimeError(f"独立窗口无法取得前台焦点 hwnd={hwnd}")
        time.sleep(0.15)

    def _press_enter(self, hwnd):
        if user32.GetForegroundWindow() != hwnd:
            if not self._force_foreground(hwnd):
                raise RuntimeError("回车前失去前台焦点")
        user32.keybd_event(VK_RETURN, 0, 0, 0)
        user32.keybd_event(VK_RETURN, 0, 2, 0)

    # ---------- 基础原语 ----------

    def _force_foreground(self, hwnd, timeout=_FOREGROUND_TIMEOUT):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.stop_event is not None and self.stop_event.is_set():
                return False
            user32.ShowWindow(hwnd, SW_RESTORE)
            user32.SetWindowPos(hwnd, HWND_TOPMOST, 0, 0, 0, 0, SWP_NOMOVE_NOSIZE)
            user32.keybd_event(VK_MENU, 0, 0, 0)
            user32.SetForegroundWindow(hwnd)
            user32.keybd_event(VK_MENU, 0, 2, 0)
            if user32.GetForegroundWindow() == hwnd:
                # 立即撤销置顶，避免微信窗口永久盖住用户的其他窗口。
                user32.SetWindowPos(hwnd, HWND_NOTOPMOST, 0, 0, 0, 0, SWP_NOMOVE_NOSIZE)
                return True
            time.sleep(0.35)
        return user32.GetForegroundWindow() == hwnd

    def _click(self, x, y):
        user32.SetCursorPos(int(x), int(y))
        time.sleep(0.12)
        user32.mouse_event(2, 0, 0, 0, 0)
        user32.mouse_event(4, 0, 0, 0, 0)

    def _double_click(self, x, y):
        user32.SetCursorPos(int(x), int(y))
        time.sleep(0.15)
        for _ in range(2):
            user32.mouse_event(2, 0, 0, 0, 0)
            user32.mouse_event(4, 0, 0, 0, 0)
            time.sleep(0.08)

    def _key_combo(self, *vks):
        for vk in vks:
            user32.keybd_event(vk, 0, 0, 0)
        for vk in reversed(vks):
            user32.keybd_event(vk, 0, 2, 0)

    def _set_clipboard_text(self, text):
        for attempt in range(10):
            if user32.OpenClipboard(None):
                break
            time.sleep(0.1)
        else:
            raise RuntimeError("剪贴板打开失败")
        handle = None
        try:
            user32.EmptyClipboard()
            data = text.encode("utf-16-le") + b"\x00\x00"
            handle = kernel32.GlobalAlloc(0x0002, len(data))
            ptr = kernel32.GlobalLock(handle)
            ctypes.memmove(ptr, data, len(data))
            kernel32.GlobalUnlock(handle)
            if not user32.SetClipboardData(CF_UNICODETEXT, handle):
                raise RuntimeError("剪贴板写入失败")
            handle = None  # 成功时句柄所有权转移给系统
        finally:
            if handle is not None:
                kernel32.GlobalFree(handle)
            user32.CloseClipboard()

    def _clipboard_set_image(self, path):
        """GDI+ 载入图片 -> CF_BITMAP + CF_DIB 到剪贴板。"""
        try:
            gdiplus = ctypes.windll.gdiplus
            token = wintypes.ULONG()
            class _GdiplusSI(ctypes.Structure):
                _fields_ = [("GdiplusVersion", wintypes.UINT),
                            ("DebugEventCallback", ctypes.c_void_p),
                            ("SuppressBackgroundThread", wintypes.BOOL),
                            ("SuppressExternalCodecs", wintypes.BOOL)]
            si = _GdiplusSI(1, None, False, False)
            if gdiplus.GdiplusStartup(ctypes.byref(token), ctypes.byref(si), None) != 0:
                return False
            bitmap = ctypes.c_void_p()
            wpath = ctypes.c_wchar_p(os.path.abspath(path))
            status = gdiplus.GdipCreateBitmapFromFile(wpath, ctypes.byref(bitmap))
            if status != 0 or not bitmap.value:
                gdiplus.GdiplusShutdown(token)
                return False
            hbmp = wintypes.HBITMAP()
            if gdiplus.GdipCreateHBITMAPFromBitmap(
                    bitmap, ctypes.byref(hbmp), 0xFF000000) != 0:
                gdiplus.GdipDisposeImage(bitmap)
                gdiplus.GdiplusShutdown(token)
                return False
            # 微信 4.1.13 粘贴要求 CF_DIB（裸 CF_BITMAP 会被静默忽略）
            class BITMAP(ctypes.Structure):
                _fields_ = [("bmType", wintypes.LONG), ("bmWidth", wintypes.LONG),
                            ("bmHeight", wintypes.LONG), ("bmWidthBytes", wintypes.LONG),
                            ("bmPlanes", wintypes.WORD), ("bmBitsPixel", wintypes.WORD),
                            ("bmBits", ctypes.c_void_p)]
            bm = BITMAP()
            if not gdi32.GetObjectW(hbmp, ctypes.sizeof(BITMAP), ctypes.byref(bm)):
                gdiplus.GdipDisposeImage(bitmap)
                gdiplus.GdiplusShutdown(token)
                return False
            w_px, h_px = bm.bmWidth, bm.bmHeight
            hdc_screen = user32.GetDC(None)
            mem_dc = gdi32.CreateCompatibleDC(hdc_screen)
            gdi32.SelectObject(mem_dc, hbmp)
            # 24bpp DIB: 无 alpha 字节，避免 32bpp 预乘 alpha 花屏
            stride = ((w_px * 3 + 3) // 4) * 4
            bmi = BMIH(ctypes.sizeof(BMIH), w_px, h_px, 1, 24, 0, 0, 0, 0, 0, 0)
            pixels = ctypes.create_string_buffer(stride * h_px)
            if not gdi32.GetDIBits(mem_dc, hbmp, 0, h_px, pixels, ctypes.byref(bmi), 0):
                # GetDIBits 失败时 pixels 全零，直接入剪贴板会让用户粘贴全黑图。
                gdi32.DeleteDC(mem_dc)
                user32.ReleaseDC(None, hdc_screen)
                gdiplus.GdipDisposeImage(bitmap)
                gdiplus.GdiplusShutdown(token)
                return False
            gdi32.DeleteDC(mem_dc)
            user32.ReleaseDC(None, hdc_screen)
            opened = False
            for _ in range(10):
                if user32.OpenClipboard(None):
                    opened = True
                    break
                time.sleep(0.1)
            if not opened:
                gdiplus.GdipDisposeImage(bitmap)
                gdiplus.GdiplusShutdown(token)
                return False
            try:
                user32.EmptyClipboard()
                # 实测 4.1.13 粘贴只认 CF_DIB（裸 CF_BITMAP 被忽略）；
                # 用 24bpp 避免 32bpp 预乘 alpha 花屏。
                dib_size = ctypes.sizeof(BMIH) + stride * h_px
                dib_handle = kernel32.GlobalAlloc(0x0002, dib_size)
                dib_ptr = kernel32.GlobalLock(dib_handle)
                ctypes.memmove(dib_ptr, ctypes.byref(bmi), ctypes.sizeof(BMIH))
                ctypes.memmove(dib_ptr + ctypes.sizeof(BMIH), pixels, stride * h_px)
                kernel32.GlobalUnlock(dib_handle)
                if not user32.SetClipboardData(CF_DIB, dib_handle):
                    kernel32.GlobalFree(dib_handle)
                    return False
            finally:
                user32.CloseClipboard()
            gdiplus.GdipDisposeImage(bitmap)
            gdiplus.GdiplusShutdown(token)
            return True
        except Exception:
            logger.exception("剪贴板图片载入异常")
            return False

    def _wait_file_dialog(self, timeout=6.0, pid=None):
        deadline = time.time() + timeout
        while time.time() < deadline:
            for hwnd in _enum_top_windows():
                if _window_class(hwnd) != "#32770" or not user32.IsWindowVisible(hwnd):
                    continue
                if pid is not None and _window_pid(hwnd) != pid:
                    continue
                if self._rejects_dialog_title(_window_title(hwnd)):
                    continue
                return hwnd
            time.sleep(0.25)
        return None

    @staticmethod
    def _rejects_dialog_title(title):
        """标题含警示/确认类关键词的对话框绝不能写入路径并代点确定。"""
        lowered = (title or "").strip().casefold()
        if not lowered:
            return False
        return any(
            token in lowered
            for token in (
                "错误", "警告", "确认", "删除", "提示", "失败",
                "error", "warning", "confirm", "delete", "fail",
            )
        )

    @staticmethod
    def _dialog_edit_text(edit):
        """读取对话框 Edit 控件文本，用于 IDOK 前验证文件名写入成功。"""
        length = user32.SendMessageW(edit, WM_GETTEXT, 0, 0)
        if length <= 0 or length > 65536:
            return ""
        buffer = ctypes.create_unicode_buffer(length + 1)
        user32.SendMessageW(edit, WM_GETTEXT, length + 1, ctypes.cast(buffer, ctypes.c_void_p))
        return buffer.value

    def _find_dialog_edit(self, dlg):
        edit = user32.FindWindowExW(dlg, None, "Edit", None)
        if edit:
            return edit
        combo = user32.FindWindowExW(dlg, None, "ComboBoxEx32", None)
        if combo:
            combo2 = user32.FindWindowExW(combo, None, "ComboBox", None)
            if combo2:
                edit = user32.FindWindowExW(combo2, None, "Edit", None)
                if edit:
                    return edit
        return None
