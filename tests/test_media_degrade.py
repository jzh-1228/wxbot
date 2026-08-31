"""入站媒体降级语义测试：语音超限降级、record 与 voice 一致。"""

import os
import tempfile
import unittest

from wx_Processor import MessageProcessor


def _processor():
    processor = object.__new__(MessageProcessor)
    processor.platform = "wx"
    processor._platform_account_id = ""
    processor._remember = lambda *args: None
    return processor


class MediaDegradeTests(unittest.TestCase):
    def setUp(self):
        self.processor = _processor()
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    def _voice_file(self, size=1024):
        path = os.path.join(self.tmp.name, "voice.wav")
        with open(path, "wb") as stream:
            stream.write(b"\x00" * size)
        return path

    def test_voice_within_limit_stays_voice_segment(self):
        path = self._voice_file(1024)
        segment = self.processor._inbound_segment(path, "voice")
        self.assertEqual("voice", segment.type)
        self.assertIsInstance(segment.data, str)
        self.assertTrue(segment.data)

    def test_oversized_voice_degrades_to_text(self):
        # 超限语音不能整体读入内存，应降级为可读文本。
        from wx_Processor import MAX_MEDIA_BYTES

        path = self._voice_file(MAX_MEDIA_BYTES + 1)
        segment = self.processor._inbound_segment(path, "voice")
        self.assertEqual("text", segment.type)
        self.assertEqual("[语音消息]", segment.data)

    def test_missing_voice_file_degrades_to_text(self):
        segment = self.processor._inbound_segment(
            os.path.join(self.tmp.name, "missing.wav"), "voice"
        )
        self.assertEqual("text", segment.type)
        self.assertEqual("[语音消息]", segment.data)


if __name__ == "__main__":
    unittest.main()
