"""WeMai 一键诊断：逐项检查环境与配置，返回可展示的检查结果。

每项检查独立 try/except，单项失败不阻断其他项；失败项附修复提示
（对照 README 故障排查）。本模块不泄露任何密钥。
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import tempfile
from pathlib import Path

from local_inbound_credentials import CredentialError, load_credentials


def _check_credentials(config) -> dict:
    try:
        load_credentials(config["credentials_path"])
        return {
            "check": "数据库凭据",
            "ok": True,
            "detail": "DPAPI 凭据可读，账号目录有效",
            "hint": "",
        }
    except CredentialError as exc:
        return {
            "check": "数据库凭据",
            "ok": False,
            "detail": str(exc)[:200],
            "hint": "在 WebUI 配置凭据，或点击“自动获取密钥”",
        }


def _check_database_key(config) -> dict:
    node_path = Path(config["node_path"])
    verifier_path = Path(config["verifier_path"])
    try:
        credential = load_credentials(config["credentials_path"])
    except CredentialError as exc:
        return {
            "check": "数据库密钥验证",
            "ok": False,
            "detail": f"凭据不可用：{exc}",
            "hint": "先修复凭据配置",
        }
    if not node_path.is_file() or not verifier_path.is_file():
        return {
            "check": "数据库密钥验证",
            "ok": False,
            "detail": "Node 运行时或验证脚本缺失",
            "hint": "检查 local_inbound/runtime/node.exe 与 verify-database-key.js",
        }
    try:
        payload = json.dumps({
            "accountDir": credential["account_dir"],
            "dbKeyHex": credential["db_key"],
        }).encode("utf-8")
        completed = subprocess.run(
            [str(node_path), str(verifier_path)],
            input=payload,
            capture_output=True,
            timeout=10,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        ok = completed.returncode == 0
        detail = "密钥可通过 SQLCipher 只读验证" if ok else "密钥无法通过数据库验证"
        return {
            "check": "数据库密钥验证",
            "ok": ok,
            "detail": detail,
            "hint": "" if ok else "重新获取密钥，或核对账号目录与密钥是否匹配",
        }
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {
            "check": "数据库密钥验证",
            "ok": False,
            "detail": f"验证进程执行失败：{exc}",
            "hint": "检查 Node 运行时是否可执行",
        }


def _check_node_ffmpeg(config) -> dict:
    missing = []
    for label, path in (
        ("Node 运行时", config["node_path"]),
        ("FFmpeg", config["ffmpeg_path"]),
    ):
        if not Path(path).is_file():
            missing.append(label)
    if missing:
        return {
            "check": "内置运行时",
            "ok": False,
            "detail": "缺失：" + "、".join(missing),
            "hint": "检查 local_inbound/runtime/ 与 local_inbound/vendor/ 是否完整",
        }
    return {
        "check": "内置运行时",
        "ok": True,
        "detail": "Node 与 FFmpeg 均存在",
        "hint": "",
    }


def _check_wechat_process(config) -> dict:
    try:
        from wx_Listener_4113 import find_weixin_windows

        windows = list(find_weixin_windows(title="微信"))
        if not windows:
            return {
                "check": "微信进程与窗口",
                "ok": False,
                "detail": "未找到标题为“微信”的可见窗口",
                "hint": "请先登录电脑版微信并保持主窗口运行",
            }
        hwnd, pid, title, klass = windows[0]
        mode = "UIA" if klass == "mmui::MainWindow" else "兼容(4113)"
        return {
            "check": "微信进程与窗口",
            "ok": True,
            "detail": f"窗口已找到 pid={pid} 类名={klass or '未知'} 出站模式={mode}",
            "hint": "",
        }
    except Exception as exc:
        return {
            "check": "微信进程与窗口",
            "ok": False,
            "detail": f"窗口枚举失败：{exc}",
            "hint": "确认 WeMai 有桌面访问权限",
        }


def _check_maibot(config) -> dict:
    # 核心进程运行时优先用 runtime_status 的 router_connected。
    try:
        from runtime_store import read_status

        status = read_status(config["id_map_path"])
        if "router_connected" in status:
            connected = bool(status["router_connected"])
            return {
                "check": "MaiBot 连接",
                "ok": connected,
                "detail": "核心进程报告 Router 已连接" if connected else "核心进程报告 Router 未连接",
                "hint": "" if connected else "确认 MaiBot 已启动并监听 WebSocket 地址",
            }
    except Exception:
        pass
    url = str(config.get("maibot_api_url") or "")
    host, port = "", 0
    try:
        if url.startswith("ws://"):
            rest = url[len("ws://"):].split("/")[0]
            host, port_text = rest.rsplit(":", 1)
            port = int(port_text)
        elif url.startswith("http://"):
            rest = url[len("http://"):].split("/")[0]
            host, port_text = rest.rsplit(":", 1)
            port = int(port_text)
    except (ValueError, IndexError):
        return {
            "check": "MaiBot 连接",
            "ok": False,
            "detail": f"MAIBOT_API_URL 无法解析：{url}",
            "hint": "检查 .env 中 MAIBOT_API_URL 格式",
        }
    try:
        with socket.create_connection((host, port), timeout=1.5):
            return {
                "check": "MaiBot 连接",
                "ok": True,
                "detail": f"TCP 探测 {host}:{port} 可达",
                "hint": "",
            }
    except OSError as exc:
        return {
            "check": "MaiBot 连接",
            "ok": False,
            "detail": f"{host}:{port} 不可达：{exc}",
            "hint": "确认 MaiBot 已启动，且地址端口与 .env 一致",
        }


def _check_media_dir(config) -> dict:
    media_dir = Path(config["media_dir"])
    try:
        media_dir.mkdir(parents=True, exist_ok=True)
        fd, probe = tempfile.mkstemp(prefix="wemai_probe_", dir=str(media_dir))
        try:
            os.write(fd, b"probe")
        finally:
            os.close(fd)
            os.unlink(probe)
        return {
            "check": "媒体目录",
            "ok": True,
            "detail": f"{media_dir} 可写",
            "hint": "",
        }
    except OSError as exc:
        return {
            "check": "媒体目录",
            "ok": False,
            "detail": f"{media_dir} 不可写：{exc}",
            "hint": "检查磁盘空间与目录权限（WeMai媒体）",
        }


def _check_voice(config) -> dict:
    try:
        from runtime_store import read_status

        status = read_status(config["id_map_path"])
        voice = status.get("voice_running")
        if voice is None:
            return {
                "check": "语音宿主",
                "ok": True,
                "detail": "核心进程未运行，语音状态待定（不影响文本/图片/文件）",
                "hint": "",
            }
        return {
            "check": "语音宿主",
            "ok": bool(voice),
            "detail": "VoiceHost 运行中" if voice else "VoiceHost 已停止",
            "hint": "" if voice else "检查 bin/WeMai.VoiceHost.exe 与 VB-CABLE 虚拟声卡",
        }
    except Exception as exc:
        return {
            "check": "语音宿主",
            "ok": False,
            "detail": f"状态读取失败：{exc}",
            "hint": "",
        }


def run_diagnostics(config) -> list[dict]:
    """执行全部检查项，返回 [{check, ok, detail, hint}, ...]。"""
    return [
        _check_credentials(config),
        _check_database_key(config),
        _check_node_ffmpeg(config),
        _check_wechat_process(config),
        _check_maibot(config),
        _check_media_dir(config),
        _check_voice(config),
    ]
