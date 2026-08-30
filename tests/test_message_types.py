import unittest
from types import SimpleNamespace

from wx_Processor import MessageProcessor


class MessageTypeTests(unittest.TestCase):
    def setUp(self):
        self.processor = object.__new__(MessageProcessor)
        self.processor.platform = "wx"
        self.processor._platform_account_id = ""
        self.processor._remember = lambda *args: None

    def test_unavailable_file_stays_a_file_component(self):
        segment = self.processor._inbound_segment(
            "not-downloaded",
            "file",
            file_name="report.pdf",
            file_size="4096",
        )

        self.assertEqual(segment.type, "file")
        self.assertEqual(segment.data, {"name": "report.pdf", "size": 4096})

    def test_platform_metadata_is_attached_to_message_info(self):
        message = self.processor._build_message(
            "group",
            {
                "chat_type": "group",
                "chat_id": "room@chatroom",
                "self_id": "wxid_bot",
                "sender": "sender",
                "sender_id": "wxid_sender",
                "content": "[link] Docs | https://example.com/docs",
                "type": "text",
                "wx_message_type": "link",
                "timestamp": 1,
                "wx_app": {
                    "kind": "link",
                    "title": "Docs",
                    "url": "https://example.com/docs",
                },
                "wx_location": {
                    "label": "Square",
                    "latitude": "31.23",
                    "longitude": "121.47",
                },
            },
        )

        config = message.message_info.additional_config
        self.assertEqual(message.message_info.user_info.user_id, "wxid_sender")
        self.assertEqual(message.message_info.group_info.group_id, "room@chatroom")
        self.assertEqual(config["self_id"], "wxid_bot")
        self.assertEqual(config["platform_io_account_id"], "wxid_bot")
        self.assertEqual(config["platform_io_target_group_id"], "room@chatroom")
        # 微信扩展字段统一使用 wx_* 命名；link 类型的 app 数据挂载为 wx_link。
        self.assertEqual(config["wx_link"]["url"], "https://example.com/docs")
        self.assertEqual(config["wx_location"]["label"], "Square")

    def test_private_chat_uses_native_wechat_ids(self):
        message = self.processor._build_message(
            "Yuanbao",
            {
                "chat_type": "private",
                "chat_id": "wxid_ev4txoa8f2mm22",
                "self_id": "wxid_vt620cuy5hio22",
                "sender": "Yuanbao",
                "sender_id": "wxid_ev4txoa8f2mm22",
                "content": "hello",
                "type": "text",
                "timestamp": 1,
            },
        )

        info = message.message_info
        self.assertEqual(info.user_info.user_id, "wxid_ev4txoa8f2mm22")
        self.assertIsNone(info.group_info)
        self.assertEqual(
            info.additional_config["platform_io_account_id"],
            "wxid_vt620cuy5hio22",
        )
        self.assertEqual(
            info.additional_config["platform_io_target_user_id"],
            "wxid_ev4txoa8f2mm22",
        )

    def test_outbound_resolves_native_private_target_from_metadata(self):
        self.processor._id_to_name = {
            "wxid_ev4txoa8f2mm22": {
                "name": "Yuanbao",
                "type": "private",
            },
        }
        self.processor._platform_account_id = "wxid_vt620cuy5hio22"
        info = SimpleNamespace(
            receiver_info=None,
            group_info=None,
            user_info=None,
            additional_config={
                "platform_io_target_user_id": "wxid_ev4txoa8f2mm22",
            },
        )

        self.assertEqual(self.processor._resolve_receiver(info), "Yuanbao")

    def test_outbound_resolves_native_group_target_from_metadata(self):
        self.processor._id_to_name = {
            "58327292769@chatroom": {
                "name": "Test group",
                "type": "group",
            },
        }
        self.processor._platform_account_id = "wxid_vt620cuy5hio22"
        info = SimpleNamespace(
            receiver_info=None,
            group_info=None,
            user_info=None,
            additional_config={
                "platform_io_target_group_id": "58327292769@chatroom",
                "platform_io_target_user_id": "wxid_vt620cuy5hio22",
            },
        )

        self.assertEqual(self.processor._resolve_receiver(info), "Test group")

    def test_account_profile_sets_native_bot_id_and_caches_avatar(self):
        cached = []
        self.processor._schedule_avatar_cache = lambda url, user_id: cached.append(
            (url, user_id)
        )

        self.processor.observe_account_profile(
            {
                "userId": "wxid_vt620cuy5hio22",
                "nickname": "菲比",
                "avatarUrl": "https://wx.qlogo.cn/bot-avatar/0",
            }
        )

        self.assertEqual(
            self.processor._platform_account_id,
            "wxid_vt620cuy5hio22",
        )
        self.assertEqual(
            cached,
            [
                (
                    "https://wx.qlogo.cn/bot-avatar/0",
                    "wxid_vt620cuy5hio22",
                )
            ],
        )


if __name__ == "__main__":
    unittest.main()
