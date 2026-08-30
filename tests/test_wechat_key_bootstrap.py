import json
from pathlib import Path

import pytest

from local_inbound_credentials import load_credentials, save_credentials
from wechat_key_bootstrap import (
    AcquiredCredential,
    WechatAccount,
    WechatKeyBootstrap,
    WechatKeyCancelled,
    WechatKeyProtocolError,
    WechatKeyVerificationError,
    save_verified_credential,
    validate_acquired_payload,
)


def make_account(root: Path, name: str) -> Path:
    account = root / name
    session = account / "db_storage" / "session" / "session.db"
    session.parent.mkdir(parents=True)
    session.touch()
    return account


class FakeRunner:
    def __init__(self, payload):
        self.payload = payload

    def status(self, _helper_path):
        return self.payload


def test_status_does_not_expose_process_id_or_secrets(tmp_path):
    account = make_account(tmp_path, "wxid_test")
    runner = FakeRunner({
        "version": 1,
        "state": "logged_in",
        "accounts": [{
            "id": "account-1",
            "wxid": "wxid_test",
            "accountDir": str(account),
            "processId": 42,
        }],
    })
    result = WechatKeyBootstrap(helper_path=tmp_path / "helper.exe", runner=runner).status()
    public = result.to_public_dict()
    assert public["state"] == "logged_in"
    assert public["accounts"] == [{
        "id": "account-1",
        "wxid": "wxid_test",
        "accountDir": str(account.resolve()),
    }]
    encoded = json.dumps(public)
    assert "processId" not in encoded
    assert "dbKey" not in encoded


def test_acquired_payload_must_match_selected_account(tmp_path):
    selected = WechatAccount("account-1", "wxid_a", make_account(tmp_path, "wxid_a"), 42)
    with pytest.raises(WechatKeyProtocolError, match="账号不匹配"):
        validate_acquired_payload({
            "version": 1,
            "accountDir": str(make_account(tmp_path, "wxid_b")),
            "wxid": "wxid_b",
            "dbKeyHex": "ab" * 32,
            "verifiedDatabase": "contact.db",
        }, selected)


@pytest.mark.parametrize("key", ["", "ab", "gg" * 32, "ab" * 33])
def test_acquired_payload_rejects_invalid_key_shape(tmp_path, key):
    account = make_account(tmp_path, "wxid_a")
    selected = WechatAccount("account-1", "wxid_a", account, 42)
    with pytest.raises(WechatKeyProtocolError, match="密钥格式"):
        validate_acquired_payload({
            "version": 1,
            "accountDir": str(account),
            "wxid": "wxid_a",
            "dbKeyHex": key,
            "verifiedDatabase": "contact.db",
        }, selected)


def test_failed_second_verification_restores_previous_credentials(tmp_path):
    path = tmp_path / "credentials.json"
    old_account = make_account(tmp_path, "wxid_old")
    save_credentials(path, account_dir=old_account, wxid="wxid_old", db_key="11" * 32,
                     image_xor_key="7", image_aes_key="old-image")
    before = path.read_bytes()
    acquired = AcquiredCredential(make_account(tmp_path, "wxid_new"), "wxid_new",
                                  "22" * 32, "contact.db")

    def reject(_credential):
        raise ValueError("bad db")

    with pytest.raises(WechatKeyVerificationError, match="二次验证失败"):
        save_verified_credential(path, acquired, verifier=reject)
    assert path.read_bytes() == before
    restored = load_credentials(path)
    assert restored["image_xor_key"] == "7"
    assert restored["image_aes_key"] == "old-image"


def test_first_save_failure_removes_unverified_credentials(tmp_path):
    path = tmp_path / "credentials.json"
    acquired = AcquiredCredential(make_account(tmp_path, "wxid_new"), "wxid_new",
                                  "22" * 32, "contact.db")

    with pytest.raises(WechatKeyVerificationError):
        save_verified_credential(path, acquired, verifier=lambda _: False)
    assert not path.exists()


def test_successful_save_preserves_existing_image_keys(tmp_path):
    path = tmp_path / "credentials.json"
    old_account = make_account(tmp_path, "wxid_old")
    save_credentials(path, account_dir=old_account, wxid="wxid_old", db_key="11" * 32,
                     image_xor_key="9", image_aes_key="image-value")
    acquired = AcquiredCredential(make_account(tmp_path, "wxid_new"), "wxid_new",
                                  "22" * 32, "contact.db")
    save_verified_credential(path, acquired, verifier=lambda item: item.db_key == "22" * 32)
    loaded = load_credentials(path)
    assert loaded["wxid"] == "wxid_new"
    assert loaded["db_key"] == "22" * 32
    assert loaded["image_xor_key"] == "9"
    assert loaded["image_aes_key"] == "image-value"


def test_public_acquire_result_never_contains_key(tmp_path):
    account = make_account(tmp_path, "wxid_test")
    bootstrap = WechatKeyBootstrap(helper_path=tmp_path / "helper.exe")
    bootstrap._last_accounts = {
        "account-1": WechatAccount("account-1", "wxid_test", account, 42)
    }
    bootstrap._acquire = lambda selected: AcquiredCredential(
        selected.account_dir, selected.wxid, "ab" * 32, "contact.db"
    )
    bootstrap._save = lambda _credential: None
    result = bootstrap.acquire_and_save("account-1")
    assert result == {
        "ok": True,
        "wxid": "wxid_test",
        "accountDir": str(account.resolve()),
        "restartRequired": True,
    }
    assert "ab" * 32 not in json.dumps(result)


def test_cancelled_acquire_is_a_stable_error():
    assert str(WechatKeyCancelled()) == "已取消管理员授权"
