"""WeMai 系统托盘：右键菜单（打开 WebUI / 重启核心 / 完全退出）与事件气泡通知。

由监督器进程持有（核心进程会被重启，监督器常驻）。事件通知节流为
每分钟最多一条气泡，防止刷屏。
"""

from __future__ import annotations

import contextlib
import logging
import threading
import time

import win32api
import win32con
import win32gui

logger = logging.getLogger(__name__)

_WM_TRAYICON = win32con.WM_USER + 20
_WM_TASKBAR_CREATED = win32con.WM_USER + 21
_MENU_OPEN = 1001
_MENU_RESTART = 1002
_MENU_SHUTDOWN = 1003
_MENU_EXIT_TRAY = 1004
_NOTIFY_MIN_INTERVAL_SECONDS = 60.0


class WeMaiTray:
    """托盘图标与气泡通知；start() 在独立线程运行 Windows 消息循环。"""

    def __init__(
        self,
        *,
        title="WeMai",
        on_open=None,
        on_restart=None,
        on_shutdown=None,
        tooltip="WeMai 微信适配器",
    ):
        self.title = title
        self.on_open = on_open
        self.on_restart = on_restart
        self.on_shutdown = on_shutdown
        self.tooltip = tooltip
        self._hwnd = None
        self._thread = None
        self._stopping = threading.Event()
        self._last_notify_at = 0.0

    # ---------- 生命周期 ----------

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stopping.clear()
        self._thread = threading.Thread(
            target=self._message_loop,
            name="wemai-tray",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        self._stopping.set()
        hwnd = self._hwnd
        if hwnd:
            with contextlib.suppress(Exception):
                win32gui.PostMessage(hwnd, win32con.WM_CLOSE, 0, 0)
        if self._thread and self._thread is not threading.current_thread():
            self._thread.join(timeout=2)

    # ---------- 消息循环 ----------

    def _message_loop(self) -> None:
        try:
            module = win32api.GetModuleHandle(None)
            class_name = "WeMaiTrayWindow"
            if not win32gui.FindWindow(class_name, self.title):
                win32gui.RegisterClass(
                    win32gui.WNDCLASS(
                        lpfnWndProc=self._wnd_proc,
                        lpszClassName=class_name,
                        hInstance=module,
                    )
                )
            self._hwnd = win32gui.CreateWindow(
                class_name,
                self.title,
                win32con.WS_OVERLAPPED,
                0, 0, 0, 0,
                0, 0, module, None,
            )
            self._add_icon()
        except Exception:
            logger.exception("托盘初始化失败")
            return
        while not self._stopping.is_set():
            try:
                message = win32gui.GetMessage(None, 0, 0)
                if message and message[0] == win32con.WM_QUIT:
                    break
                win32gui.TranslateMessage(message)
                win32gui.DispatchMessage(message)
            except Exception:
                logger.debug("托盘消息循环异常", exc_info=True)
                time.sleep(0.2)
        self._remove_icon()
        if self._hwnd:
            with contextlib.suppress(Exception):
                win32gui.DestroyWindow(self._hwnd)
            self._hwnd = None

    def _wnd_proc(self, hwnd, message, wparam, lparam):
        if message == _WM_TRAYICON:
            if lparam == win32con.WM_LBUTTONDBLCLK:
                self._invoke(self.on_open)
            elif lparam == win32con.WM_RBUTTONUP:
                self._show_menu(hwnd)
            return 0
        if message == _WM_TASKBAR_CREATED:
            self._add_icon()
            return 0
        if message == win32con.WM_COMMAND:
            command = win32api.LOWORD(wparam)
            if command == _MENU_OPEN:
                self._invoke(self.on_open)
            elif command == _MENU_RESTART:
                self._invoke(self.on_restart)
            elif command == _MENU_SHUTDOWN:
                self._invoke(self.on_shutdown)
            elif command == _MENU_EXIT_TRAY:
                win32gui.PostMessage(hwnd, win32con.WM_CLOSE, 0, 0)
            return 0
        if message == win32con.WM_DESTROY:
            self._remove_icon()
            win32gui.PostQuitMessage(0)
            return 0
        return win32gui.DefWindowProc(hwnd, message, wparam, lparam)

    @staticmethod
    def _invoke(callback):
        if callback is None:
            return
        try:
            callback()
        except Exception:
            logger.exception("托盘回调执行失败")

    # ---------- 图标与菜单 ----------

    def _add_icon(self) -> None:
        if not self._hwnd:
            return
        try:
            icon = win32gui.LoadIcon(0, win32con.IDI_APPLICATION)
            flags = win32gui.NIF_ICON | win32gui.NIF_MESSAGE | win32gui.NIF_TIP
            nid = (
                self._hwnd,
                0,
                flags,
                _WM_TRAYICON,
                icon,
                self.tooltip,
            )
            win32gui.Shell_NotifyIcon(win32gui.NIM_ADD, nid)
        except Exception:
            logger.exception("托盘图标添加失败")

    def _remove_icon(self) -> None:
        if not self._hwnd:
            return
        try:
            nid = (self._hwnd, 0)
            win32gui.Shell_NotifyIcon(win32gui.NIM_DELETE, nid)
        except Exception:
            pass

    def _show_menu(self, hwnd) -> None:
        try:
            menu = win32gui.CreatePopupMenu()
            win32gui.AppendMenu(menu, win32con.MF_STRING, _MENU_OPEN, "打开 WebUI")
            win32gui.AppendMenu(menu, win32con.MF_SEPARATOR, 0, "")
            win32gui.AppendMenu(menu, win32con.MF_STRING, _MENU_RESTART, "重启核心")
            win32gui.AppendMenu(menu, win32con.MF_STRING, _MENU_SHUTDOWN, "完全退出")
            win32gui.AppendMenu(menu, win32con.MF_SEPARATOR, 0, "")
            win32gui.AppendMenu(menu, win32con.MF_STRING, _MENU_EXIT_TRAY, "仅退出托盘")
            win32gui.SetForegroundWindow(hwnd)
            win32gui.TrackPopupMenu(
                menu,
                win32con.TPM_LEFTALIGN | win32con.TPM_RIGHTBUTTON,
                *win32gui.GetCursorPos(),
                0,
                hwnd,
                None,
            )
            win32gui.PostMessage(hwnd, win32con.WM_NULL, 0, 0)
            win32gui.DestroyMenu(menu)
        except Exception:
            logger.exception("托盘菜单显示失败")

    # ---------- 气泡通知 ----------

    def notify(self, title: str, message: str) -> None:
        """气泡通知；每分钟最多一条，防止刷屏。"""
        now = time.monotonic()
        if now - self._last_notify_at < _NOTIFY_MIN_INTERVAL_SECONDS:
            return
        self._last_notify_at = now
        if not self._hwnd:
            return
        try:
            icon = win32gui.LoadIcon(0, win32con.IDI_APPLICATION)
            flags = (
                win32gui.NIF_ICON
                | win32gui.NIF_MESSAGE
                | win32gui.NIF_INFO
                | win32gui.NIF_TIP
            )
            nid = (
                self._hwnd,
                0,
                flags,
                _WM_TRAYICON,
                icon,
                self.tooltip,
                (title or "WeMai")[:63],
                (message or "")[:255],
                getattr(win32gui, "NIIF_WARNING", 1),
            )
            win32gui.Shell_NotifyIcon(win32gui.NIM_MODIFY, nid)
        except Exception:
            logger.debug("托盘气泡通知失败", exc_info=True)
