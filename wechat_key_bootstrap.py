"""首次配置时按用户请求获取并安全保存微信数据库密钥。"""

from __future__ import annotations

import json
import os
import re
import struct
import subprocess
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from local_inbound_credentials import CredentialError, load_credentials, save_credentials

_HEX_KEY = re.compile(r"^[0-9a-fA-F]{64}$")
_VERIFIED_DATABASES = {"contact.db", "session.db"}


class WechatKeyError(RuntimeError):
    """自动获取失败，异常文本不得包含秘密。"""


class WechatKeyProtocolError(WechatKeyError):
    pass


class WechatKeyVerificationError(WechatKeyError):
    pass


class WechatKeyCancelled(WechatKeyError):
    def __init__(self):
        super().__init__("已取消管理员授权")


class WechatKeyTimeout(WechatKeyError):
    pass


@dataclass(frozen=True)
class WechatAccount:
    id: str
    wxid: str
    account_dir: Path
    process_id: int = field(repr=False)


@dataclass(frozen=True)
class WechatKeyStatus:
    state: Literal["not_running", "not_logged_in", "logged_in", "error"]
    accounts: tuple[WechatAccount, ...] = ()
    error_code: str = ""

    def to_public_dict(self) -> dict:
        return {
            "state": self.state,
            "accounts": [
                {
                    "id": item.id,
                    "wxid": item.wxid,
                    "accountDir": str(item.account_dir),
                }
                for item in self.accounts
            ],
            "errorCode": self.error_code,
        }


@dataclass(frozen=True)
class AcquiredCredential:
    account_dir: Path
    wxid: str
    db_key: str = field(repr=False)
    verified_database: str = "contact.db"


class _SubprocessRunner:
    def status(self, helper_path: Path) -> object:
        completed = subprocess.run(
            [str(helper_path), "status"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=10,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if len(completed.stdout) > 256 * 1024:
            raise WechatKeyProtocolError("助手状态输出过大")
        try:
            return json.loads(completed.stdout.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise WechatKeyProtocolError("助手状态输出无效") from exc


def _same_path(left: Path, right: Path) -> bool:
    return os.path.normcase(str(left.expanduser().resolve())) == os.path.normcase(
        str(right.expanduser().resolve())
    )


def validate_acquired_payload(payload: object, selected: WechatAccount) -> AcquiredCredential:
    if not isinstance(payload, dict) or payload.get("version") != 1:
        raise WechatKeyProtocolError("不支持的助手协议")
    account = Path(str(payload.get("accountDir") or ""))
    wxid = str(payload.get("wxid") or "").strip()
    if wxid != selected.wxid or not _same_path(account, selected.account_dir):
        raise WechatKeyProtocolError("助手返回的账号不匹配")
    raw_key = str(payload.get("dbKeyHex") or "").strip()
    if not _HEX_KEY.fullmatch(raw_key):
        raise WechatKeyProtocolError("助手返回的密钥格式无效")
    verified_database = str(payload.get("verifiedDatabase") or "")
    if verified_database not in _VERIFIED_DATABASES:
        raise WechatKeyProtocolError("助手返回的验真数据库无效")
    return AcquiredCredential(account.resolve(), wxid, raw_key.lower(), verified_database)


def save_verified_credential(path, credential: AcquiredCredential, verifier) -> None:
    target = Path(path).expanduser().resolve()
    previous = target.read_bytes() if target.exists() else None
    image_xor_key = ""
    image_aes_key = ""
    if previous is not None:
        with_previous = load_credentials(target)
        image_xor_key = with_previous["image_xor_key"]
        image_aes_key = with_previous["image_aes_key"]
    try:
        save_credentials(
            target,
            account_dir=credential.account_dir,
            wxid=credential.wxid,
            db_key=credential.db_key,
            image_xor_key=image_xor_key,
            image_aes_key=image_aes_key,
        )
        loaded = load_credentials(target)
        round_trip = AcquiredCredential(
            Path(loaded["account_dir"]), loaded["wxid"], loaded["db_key"],
            credential.verified_database,
        )
        if verifier(round_trip) is False:
            raise ValueError("database rejected key")
    except Exception as exc:
        if previous is None:
            target.unlink(missing_ok=True)
        else:
            temporary = target.with_suffix(target.suffix + ".rollback")
            temporary.write_bytes(previous)
            os.replace(temporary, target)
        if isinstance(exc, (KeyboardInterrupt, SystemExit)):
            raise
        raise WechatKeyVerificationError("数据库密钥二次验证失败，未保存") from exc


class WechatKeyBootstrap:
    def __init__(
        self,
        *,
        helper_path,
        credentials_path=None,
        verifier=None,
        runner=None,
        node_path=None,
        verifier_path=None,
    ):
        self.helper_path = Path(helper_path)
        self.credentials_path = Path(credentials_path) if credentials_path else None
        self.verifier = verifier or (lambda _credential: True)
        if verifier is None and node_path and verifier_path:
            self.verifier = lambda credential: verify_database_credential(
                Path(node_path), Path(verifier_path), credential
            )
        self.runner = runner or _SubprocessRunner()
        self._last_accounts: dict[str, WechatAccount] = {}
        self._acquire = self._acquire_elevated
        self._save = self._save_credential

    def status(self) -> WechatKeyStatus:
        payload = self.runner.status(self.helper_path)
        if not isinstance(payload, dict) or payload.get("version") != 1:
            raise WechatKeyProtocolError("助手状态协议无效")
        state = str(payload.get("state") or "error")
        if state not in {"not_running", "not_logged_in", "logged_in", "error"}:
            raise WechatKeyProtocolError("助手状态值无效")
        accounts = []
        for item in payload.get("accounts") or []:
            if not isinstance(item, dict):
                raise WechatKeyProtocolError("助手账号列表无效")
            account = WechatAccount(
                id=str(item.get("id") or ""),
                wxid=str(item.get("wxid") or ""),
                account_dir=Path(str(item.get("accountDir") or "")).resolve(),
                process_id=int(item.get("processId") or 0),
            )
            if not account.id or not account.wxid or account.process_id <= 0:
                raise WechatKeyProtocolError("助手账号条目无效")
            # id 会拼进提权命令行参数，限制字符集防止注入额外参数。
            if not re.fullmatch(r"[A-Za-z0-9_-]+", account.id):
                raise WechatKeyProtocolError("助手账号 ID 格式无效")
            accounts.append(account)
        result = WechatKeyStatus(state, tuple(accounts), str(payload.get("errorCode") or ""))
        self._last_accounts = {item.id: item for item in result.accounts}
        return result

    def acquire_and_save(self, selected_id: str) -> dict:
        selected = self._last_accounts.get(str(selected_id))
        if selected is None:
            raise WechatKeyProtocolError("请选择当前已登录的微信账号")
        credential = self._acquire(selected)
        self._save(credential)
        return {
            "ok": True,
            "wxid": credential.wxid,
            "accountDir": str(credential.account_dir),
            "restartRequired": True,
        }

    def _save_credential(self, credential: AcquiredCredential) -> None:
        if self.credentials_path is None:
            raise CredentialError("凭据保存路径未配置")
        save_verified_credential(self.credentials_path, credential, self.verifier)

    def _acquire_elevated(self, selected, timeout=20.0):
        """在 watchdog 线程中执行提权获取，避免 UAC 弹窗不处理时无限阻塞。

        超时后线程继续以 daemon 运行（管道句柄随进程退出释放），请求线程
        不再等待，避免 WebUI 请求线程永久挂起。
        """
        result = {}
        error = {}

        def _run():
            try:
                result["value"] = _run_elevated_helper(self.helper_path, selected)
            except BaseException as exc:
                error["value"] = exc

        thread = threading.Thread(target=_run, name="wemai-key-acquire", daemon=True)
        thread.start()
        thread.join(float(timeout))
        if thread.is_alive():
            raise WechatKeyTimeout("等待管理员授权超时，请重试")
        if "value" in error:
            raise error["value"]
        return validate_acquired_payload(result["value"], selected)


def verify_database_credential(
    node_path: Path,
    verifier_path: Path,
    credential: AcquiredCredential,
    timeout: float = 10,
) -> bool:
    payload = json.dumps({
        "accountDir": str(credential.account_dir),
        "dbKeyHex": credential.db_key,
    }).encode("utf-8")
    completed = subprocess.run(
        [str(node_path), str(verifier_path)],
        input=payload,
        capture_output=True,
        timeout=timeout,
        check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if len(completed.stdout) > 4096:
        return False
    try:
        result = json.loads(completed.stdout.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return False
    return completed.returncode == 0 and result == {"ok": True}


def _run_elevated_helper(helper_path: Path, selected: WechatAccount) -> object:
    if os.name != "nt":
        raise WechatKeyError("自动获取密钥仅支持 Windows")
    import ctypes
    import secrets
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    kernel32.CreateNamedPipeW.restype = wintypes.HANDLE
    # 注意: 必须用 c_void_p + 手动 UTF-16LE 字节串传管道名(本机实测
    # wintypes.LPCWSTR 传 str 会得到 ERROR_INVALID_NAME)。同时 dwOpenMode
    # 不能使用 FILE_FLAG_OVERLAPPED/FILE_FLAG_FIRST_PIPE_INSTANCE 组合
    # (0x40000009 在本机实测返回 ERROR_INVALID_PARAMETER 87),
    # 使用 PIPE_ACCESS_DUPLEX + 同步 ConnectNamedPipe 稳定可用。
    kernel32.CreateNamedPipeW.argtypes = [
        ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
        wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
    ]
    kernel32.ConnectNamedPipe.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
    kernel32.ReadFile.argtypes = [
        wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p,
    ]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    pipe_name = rf"\\.\pipe\WeMaiKey-{secrets.token_hex(16)}"
    pipe = kernel32.CreateNamedPipeW(
        ctypes.c_char_p(pipe_name.encode("utf-16-le")),
        0x00000003,
        0x00000000,
        1,
        0,
        16 * 1024,
        120_000,
        None,
    )
    invalid = wintypes.HANDLE(-1).value
    if pipe == invalid:
        raise WechatKeyError("无法创建安全通信通道")

    class ShellExecuteInfo(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD), ("fMask", wintypes.ULONG),
            ("hwnd", wintypes.HWND), ("lpVerb", wintypes.LPCWSTR),
            ("lpFile", wintypes.LPCWSTR), ("lpParameters", wintypes.LPCWSTR),
            ("lpDirectory", wintypes.LPCWSTR), ("nShow", ctypes.c_int),
            ("hInstApp", wintypes.HINSTANCE), ("lpIDList", ctypes.c_void_p),
            ("lpClass", wintypes.LPCWSTR), ("hkeyClass", wintypes.HKEY),
            ("dwHotKey", wintypes.DWORD), ("hIconOrMonitor", wintypes.HANDLE),
            ("hProcess", wintypes.HANDLE),
        ]

    process = None
    try:
        parameters = (
            f'acquire --account-id {selected.id} --pid {selected.process_id} '
            f'--pipe "{pipe_name}"'
        )
        info = ShellExecuteInfo()
        info.cbSize = ctypes.sizeof(info)
        info.fMask = 0x00000040 | 0x00000100 | 0x00000400
        info.lpVerb = "runas"
        info.lpFile = str(helper_path)
        info.lpParameters = parameters
        info.lpDirectory = str(helper_path.parent)
        info.nShow = 0
        if not shell32.ShellExecuteExW(ctypes.byref(info)):
            if ctypes.get_last_error() == 1223:
                raise WechatKeyCancelled()
            raise WechatKeyError("无法启动管理员助手")
        process = info.hProcess
        connected = kernel32.ConnectNamedPipe(pipe, None)
        if not connected and ctypes.get_last_error() != 535:
            code = kernel32.WaitForSingleObject(process, 0)
            if code == 0:
                exit_code = wintypes.DWORD()
                kernel32.GetExitCodeProcess(process, ctypes.byref(exit_code))
                raise WechatKeyError(_helper_exit_message(exit_code.value))
            raise WechatKeyError("管理员助手通信失败")
        header = ctypes.create_string_buffer(4)
        read = wintypes.DWORD()
        if not kernel32.ReadFile(pipe, header, 4, ctypes.byref(read), None) or read.value != 4:
            raise WechatKeyError("管理员助手未返回结果")
        size = struct.unpack("<I", header.raw)[0]
        if size <= 0 or size > 16 * 1024:
            raise WechatKeyProtocolError("管理员助手结果长度无效")
        body = ctypes.create_string_buffer(size)
        if not kernel32.ReadFile(pipe, body, size, ctypes.byref(read), None) or read.value != size:
            raise WechatKeyError("管理员助手结果不完整")
        try:
            result = json.loads(body.raw.decode("utf-8"))
            error_code = str(result.get("errorCode") or "") if isinstance(result, dict) else ""
            if error_code:
                messages = {
                    "SELECTION_CHANGED": "微信登录账号已变化，请刷新后重试",
                    "NO_VALID_KEY": "未找到可通过数据库验证的密钥",
                    "MULTIPLE_VALID_KEYS": "发现多个有效密钥，已拒绝保存",
                }
                raise WechatKeyError(messages.get(error_code, "管理员助手执行失败"))
            return result
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise WechatKeyProtocolError("管理员助手结果格式无效") from exc
    finally:
        if process:
            kernel32.CloseHandle(process)
        kernel32.DisconnectNamedPipe(pipe)
        kernel32.CloseHandle(pipe)


def _helper_exit_message(code: int) -> str:
    return {
        30: "微信登录账号已变化，请刷新后重试",
        31: "未找到可通过数据库验证的密钥",
        32: "发现多个有效密钥，已拒绝保存",
        33: "微信进程已退出，请重新登录",
        34: "扫描微信进程超时",
        35: "管理员助手通信失败",
    }.get(code, "管理员助手执行失败")
