import io
import json
import os
import threading

import pytest

from local_inbound_credentials import load_credentials, save_credentials
from local_wechat_listener import LocalWechatListener

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows DPAPI only")


class _WritableProcess:
    def __init__(self):
        self.stdin = io.StringIO()

    @staticmethod
    def poll():
        return None


def _listener(tmp_path, callback):
    return LocalWechatListener(
        callback=callback,
        stop_event=threading.Event(),
        credentials_file=tmp_path / "credentials.json",
        node_executable=tmp_path / "node.exe",
        sidecar_script=tmp_path / "local-inbound.js",
        media_dir=tmp_path / "media",
        state_file=tmp_path / "state.json",
        native_image_addon=tmp_path / "image.node",
    )


def test_dpapi_credentials_round_trip_without_plaintext_key(tmp_path):
    account = tmp_path / "wxid_example_1234"
    database = account / "db_storage" / "session" / "session.db"
    database.parent.mkdir(parents=True)
    database.touch()
    credential_path = tmp_path / "credentials.json"
    key = "ab" * 32

    save_credentials(
        credential_path,
        account_dir=str(account),
        wxid="wxid_example",
        db_key=key,
        image_xor_key="123",
        image_aes_key="image-secret",
    )

    stored = credential_path.read_text(encoding="utf-8")
    assert key not in stored
    assert "image-secret" not in stored
    loaded = load_credentials(credential_path)
    assert loaded["db_key"] == key
    assert loaded["image_xor_key"] == "123"
    assert loaded["image_aes_key"] == "image-secret"


def test_sidecar_config_includes_conversation_filters(tmp_path):
    account = tmp_path / "wxid_example_1234"
    database = account / "db_storage" / "session" / "session.db"
    database.parent.mkdir(parents=True)
    database.touch()
    save_credentials(
        tmp_path / "credentials.json",
        account_dir=str(account),
        wxid="wxid_example",
        db_key="ab" * 32,
    )
    listener = _listener(tmp_path, lambda _event: {"success": True})
    listener.allowlist = ["wxid_friend"]
    listener.blocklist = ["room@chatroom"]

    config = listener._sidecar_config()

    assert config["allowlist"] == ["wxid_friend"]
    assert config["blocklist"] == ["room@chatroom"]


def test_event_is_acknowledged_only_after_durable_callback(tmp_path):
    accepted = []
    listener = _listener(
        tmp_path,
        lambda event: accepted.append(event) or {"success": True},
    )
    process = _WritableProcess()
    listener._handle_event(
        process,
        {
            "type": "event",
            "eventId": "event-1",
            "event": {
                "chatName": "测试群",
                "sessionId": "45808329857@chatroom",
                "chatType": "group",
                "sender": "元宝原宝",
                "senderWxid": "wxid_sender",
                "content": "你好",
                "messageType": "text",
                "timestamp": 1785500000,
                "raw": {"rawid": "123"},
            },
        },
    )

    assert accepted[0].session_id == "45808329857@chatroom"
    assert accepted[0].sender_wxid == "wxid_sender"
    control = json.loads(process.stdin.getvalue())
    assert control == {"type": "ack", "eventId": "event-1"}


def test_failed_durable_callback_sends_nack(tmp_path):
    listener = _listener(
        tmp_path,
        lambda _event: {"success": False, "error": "queue unavailable"},
    )
    process = _WritableProcess()

    with pytest.raises(RuntimeError, match="queue unavailable"):
        listener._handle_event(
            process,
            {
                "type": "event",
                "eventId": "event-2",
                "event": {
                    "chatName": "元宝原宝",
                    "sessionId": "wxid_sender",
                    "chatType": "private",
                    "content": "你好",
                    "raw": {"rawid": "124"},
                },
            },
        )

    control = json.loads(process.stdin.getvalue())
    assert control["type"] == "nack"
    assert control["eventId"] == "event-2"
