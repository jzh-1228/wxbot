import json
import sqlite3
import tempfile
import time
import urllib.error
import urllib.request
from contextlib import closing
from pathlib import Path
from unittest import TestCase

from config_webui import (
    DEFAULTS,
    ConfigWebUIServer,
    validate_updates,
)
from wemai_supervisor import format_uptime


class ConfigWebUIServerTest(TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.env_path = Path(self.temporary.name) / ".env"
        self.credentials_path = Path(self.temporary.name) / "credentials.json"
        self.id_map_path = Path(self.temporary.name) / "wemai_id_map.sqlite3"
        with closing(sqlite3.connect(self.id_map_path)) as db, db:
            db.execute(
                "CREATE TABLE id_map(identifier TEXT PRIMARY KEY,name TEXT,type TEXT,updated REAL)"
            )
            db.executemany(
                "INSERT INTO id_map VALUES(?,?,?,?)",
                [
                    ("wxid_private", "元宝原宝", "private", 2.0),
                    ("45808329857@chatroom", "测试群", "group", 1.0),
                    ("gh_official", "某公众号", "private", 3.0),
                    ("filehelper", "文件传输助手", "private", 4.0),
                ],
            )
        self.env_path.write_text("WEBUI_PASSWORD=test-password\n", encoding="utf-8")
        class FakeKeyBootstrap:
            def status(inner_self):
                class Status:
                    @staticmethod
                    def to_public_dict():
                        return {
                            "state": "logged_in",
                            "accounts": [{
                                "id": "account-1",
                                "wxid": "wxid_test",
                                "accountDir": str(Path(self.temporary.name) / "wxid_test"),
                            }],
                            "errorCode": "",
                        }
                return Status()

            @staticmethod
            def acquire_and_save(account_id):
                if account_id != "account-1":
                    raise ValueError("请选择当前已登录的微信账号")
                return {
                    "ok": True,
                    "wxid": "wxid_test",
                    "accountDir": str(Path(self.temporary.name) / "wxid_test"),
                    "restartRequired": True,
                }

        self.started = False
        self.server = ConfigWebUIServer(
            self.env_path,
            "127.0.0.1",
            0,
            password="test-password",
            credentials_path=self.credentials_path,
            id_map_path=self.id_map_path,
            status_provider=lambda: {
                "state": "running",
                "label": "运行中",
                "detail": "测试状态",
            },
            start_callback=lambda: setattr(self, "started", True),
            wechat_key_bootstrap=FakeKeyBootstrap(),
        )
        self.server.start()
        port = self.server._httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{port}"

    def tearDown(self):
        self.server.close()
        self.temporary.cleanup()

    def _request(self, path, *, authenticated=False):
        request = urllib.request.Request(self.base_url + path)
        if authenticated:
            self.server._sessions["test-session"] = time.time() + 3600
            request.add_header("Cookie", "wemai_session=test-session")
        return urllib.request.urlopen(request, timeout=3)

    def _post_json(self, path, payload):
        self.server._sessions["test-session"] = time.time() + 3600
        request = urllib.request.Request(
            self.base_url + path,
            data=json.dumps(payload).encode("utf-8"),
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Cookie": "wemai_session=test-session",
            },
        )
        return urllib.request.urlopen(request, timeout=3)

    def test_optimized_page_preserves_config_and_status_surfaces(self):
        with self._request("/", authenticated=True) as response:
            page = response.read().decode("utf-8")
        self.assertIn("控制面板", page)
        self.assertIn("运行日志", page)
        self.assertIn("status-card", page)
        self.assertIn("@media(max-width:780px)", page)
        self.assertIn('name="LOCAL_INBOUND_DISPATCH_WORKERS"', page)
        self.assertIn('name="LOCAL_INBOUND_POLL_INTERVAL_MS"', page)
        self.assertIn('name="INBOUND_ROUTER_CONCURRENCY"', page)
        self.assertIn('name="LOCAL_INBOUND_ALLOWLIST"', page)
        self.assertIn('id="inboundConversationList"', page)
        self.assertIn('class="conversation-list"', page)
        self.assertIn('aria-multiselectable="true"', page)
        self.assertIn("鼠标单击即可勾选，再次单击取消", page)
        self.assertIn("function toggleConversation(id)", page)
        self.assertIn('filterMode()==="allow"?"selected-first"', page)
        self.assertIn('filterMode()==="block"?"unselected-first"', page)
        self.assertNotIn("按 Ctrl 可多选", page)
        self.assertNotIn('<select id="inboundConversationList" multiple', page)
        self.assertIn("当前账号ID（wxid）", page)
        self.assertIn("普通文件上限（MB）", page)
        self.assertIn('id="credentialDatabaseKey"', page)

        with self._request("/api/config", authenticated=True) as response:
            config = json.load(response)
        self.assertIn("LOCAL_INBOUND_DISPATCH_WORKERS", config["values"])
        self.assertNotIn("WEFLOW_API_URL", config["values"])
        self.assertEqual("", config["values"]["WEBUI_PASSWORD"])

        with self._request("/api/status", authenticated=True) as response:
            status = json.load(response)
        self.assertEqual("running", status["state"])

    def test_database_credentials_can_be_configured_without_secret_echo(self):
        account = Path(self.temporary.name) / "wxid_test"
        session = account / "db_storage" / "session" / "session.db"
        session.parent.mkdir(parents=True)
        session.touch()
        key = "ab" * 32
        with self._post_json(
            "/api/credentials",
            {
                "accountDir": str(account),
                "wxid": "wxid_test",
                "databaseKey": key,
                "imageXorKey": "123",
                "imageAesKey": "image-secret",
            },
        ) as response:
            saved = json.load(response)
        self.assertTrue(saved["ok"])

        stored = self.credentials_path.read_text(encoding="utf-8")
        self.assertNotIn(key, stored)
        self.assertNotIn("image-secret", stored)
        with self._request("/api/credentials", authenticated=True) as response:
            status = json.load(response)
        self.assertTrue(status["configured"])
        self.assertEqual("wxid_test", status["wxid"])
        self.assertNotIn("databaseKey", status)

    def test_wechat_key_endpoints_are_authenticated_and_never_echo_key(self):
        with self.assertRaises(urllib.error.HTTPError) as context:
            self._request("/api/wechat-key/status")
        self.assertEqual(401, context.exception.code)
        with self._request("/api/wechat-key/status", authenticated=True) as response:
            status = json.load(response)
        self.assertEqual("logged_in", status["state"])
        self.assertNotIn("processId", json.dumps(status))
        self.assertNotIn("dbKey", json.dumps(status))
        with self._post_json("/api/wechat-key/acquire", {"accountId": "account-1"}) as response:
            result = json.load(response)
        self.assertTrue(result["ok"])
        # acquire 只保存凭据并要求重启；核心进程启动由用户点击“启动”触发。
        self.assertTrue(result["restartRequired"])
        self.assertFalse(self.started)
        self.assertNotIn("dbKey", json.dumps(result))

    def test_page_has_click_only_automatic_acquisition_controls(self):
        with self._request("/", authenticated=True) as response:
            page = response.read().decode("utf-8")
        self.assertIn('id="wechatKeyStatus"', page)
        self.assertIn('id="wechatAccountSelect"', page)
        self.assertIn('id="acquireWechatKey"', page)
        self.assertIn("请先启动并登录电脑版微信", page)
        self.assertIn("/api/wechat-key/acquire", page)
        self.assertIn('id="credentialDatabaseKey"', page)

    def test_inbound_concurrency_defaults_and_validation(self):
        self.assertEqual("8", DEFAULTS["LOCAL_INBOUND_DISPATCH_WORKERS"])
        self.assertEqual("8", DEFAULTS["INBOUND_ROUTER_CONCURRENCY"])
        updates = validate_updates(
            {
                "LOCAL_INBOUND_DISPATCH_WORKERS": "12",
                "INBOUND_ROUTER_CONCURRENCY": 16,
                "LOCAL_INBOUND_ALLOWLIST": "wxid_a\nwxid_a\n测试群",
                "LOCAL_INBOUND_BLOCKLIST": "",
            },
            dict(DEFAULTS),
        )
        self.assertEqual("12", updates["LOCAL_INBOUND_DISPATCH_WORKERS"])
        self.assertEqual("16", updates["INBOUND_ROUTER_CONCURRENCY"])
        self.assertEqual("wxid_a\n测试群", updates["LOCAL_INBOUND_ALLOWLIST"])
        with self.assertRaisesRegex(ValueError, "不能同时启用"):
            validate_updates(
                {
                    "LOCAL_INBOUND_ALLOWLIST": "wxid_a",
                    "LOCAL_INBOUND_BLOCKLIST": "wxid_b",
                },
                dict(DEFAULTS),
            )
        for key, value in (
            ("LOCAL_INBOUND_DISPATCH_WORKERS", "0"),
            ("LOCAL_INBOUND_DISPATCH_WORKERS", "33"),
            ("LOCAL_INBOUND_POLL_INTERVAL_MS", "99"),
            ("INBOUND_ROUTER_CONCURRENCY", "not-a-number"),
        ):
            with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                validate_updates({key: value}, dict(DEFAULTS))

    def test_favicon_is_public_but_logs_require_authentication(self):
        with self._request("/static/favicon.png") as response:
            self.assertEqual("image/png", response.headers.get_content_type())
            self.assertGreater(int(response.headers["Content-Length"]), 0)

        with self.assertRaises(urllib.error.HTTPError) as context:
            self._request("/api/logs?lines=2")
        self.assertEqual(401, context.exception.code)

    def test_conversation_options_do_not_use_local_id_map(self):
        with self._request("/api/conversations", authenticated=True) as response:
            payload = json.load(response)
        self.assertEqual([], payload["conversations"])

    def test_uptime_omits_only_leading_zero_units(self):
        self.assertEqual("0秒", format_uptime(0))
        self.assertEqual("1分钟1秒", format_uptime(61))
        self.assertEqual("1天0小时0分钟2秒", format_uptime(86402))
        self.assertEqual("1月2天3小时4分钟5秒", format_uptime(2775845))

    def test_log_endpoint_is_exact_and_bounded(self):
        with self._request("/api/logs?lines=2", authenticated=True) as response:
            payload = json.load(response)
        self.assertLessEqual(len(payload["log"]["lines"]), 2)
        self.assertLessEqual(payload["log"]["shown"], 2)

        with self._request("/api/logs?lines=100000", authenticated=True) as response:
            payload = json.load(response)
        self.assertLessEqual(len(payload["log"]["lines"]), 1000)

        with self.assertRaises(urllib.error.HTTPError) as context:
            self._request("/api/logs-extra", authenticated=True)
        self.assertEqual(404, context.exception.code)
