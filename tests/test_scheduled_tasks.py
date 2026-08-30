import json
import tempfile
import urllib.error
from datetime import datetime
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

import scheduled_tasks as st


class _FakeResponse:
    def __init__(self, payload):
        self._payload = json.dumps(payload).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self):
        return self._payload


class _FakeSubmit:
    """记录出站提交参数的假 voice_backend.submit。"""

    def __init__(self):
        self.calls = []

    def __call__(self, action, receiver, kind, data, timeout=None):
        self.calls.append((action, receiver, kind, str(data)))
        return True


class _FakeWeather:
    def __init__(self, info=None):
        self.info = info or st.WeatherInfo(
            city="长沙", description="小雨", temperature="26",
            temp_min="24", temp_max="31", precip_probability="80",
            wind_text="东南风3级", ok=True,
        )
        self.calls = []

    def fetch(self, **kwargs):
        self.calls.append(kwargs)
        return self.info


def _write_config(tmp, tasks):
    config_path = Path(tmp) / "scheduled_tasks.json"
    config_path.write_text(
        json.dumps({"tasks": tasks}, ensure_ascii=False), encoding="utf-8"
    )
    return config_path


def _make_manager(tmp, submit=None, weather=None, tts_config=None):
    return st.ScheduledTaskManager(
        submit or _FakeSubmit(),
        config_path=str(Path(tmp) / "scheduled_tasks.json"),
        state_path=str(Path(tmp) / "state.json"),
        poll_interval=5.0,
        weather_client=weather or _FakeWeather(),
        tts_config=tts_config,
    )


class ParseTaskTimeTest(TestCase):
    def test_accepts_h_and_hh(self):
        self.assertEqual(st.parse_task_time("8:30"), "08:30")
        self.assertEqual(st.parse_task_time("08:30"), "08:30")

    def test_rejects_invalid(self):
        self.assertIsNone(st.parse_task_time("25:00"))
        self.assertIsNone(st.parse_task_time("08:60"))
        self.assertIsNone(st.parse_task_time("早上八点半"))
        self.assertIsNone(st.parse_task_time(""))
        self.assertIsNone(st.parse_task_time(None))


class NormalizeTasksTest(TestCase):
    def test_fills_defaults_and_reports_errors(self):
        tasks, errors = st.normalize_tasks([
            {"name": "A", "time": "8:05", "targets": ["群"], "text": "hi"},
            {"name": "B", "time": "09:00", "targets": [], "text": "hi"},
            {"name": "C", "time": "09:00", "targets": ["群"], "text": ""},
            {"name": "D", "time": "bad", "targets": ["群"], "text": "hi"},
            {"name": "A", "time": "10:00", "targets": ["群"], "text": "hi"},
            "not-a-dict",
        ])
        self.assertEqual([t["name"] for t in tasks], ["A"])
        task = tasks[0]
        self.assertEqual(task["time"], "08:05")
        self.assertTrue(task["enabled"])
        self.assertFalse(task["voice"])
        self.assertFalse(task["weather"]["enabled"])
        self.assertEqual(len(errors), 5)

    def test_weather_coordinates_passthrough(self):
        tasks, _ = st.normalize_tasks([{
            "name": "W", "time": "07:00", "targets": ["群"], "text": "t",
            "voice": True, "voice_text": "v",
            "weather": {"enabled": True, "latitude": 28.2, "longitude": 112.9},
        }])
        self.assertEqual(tasks[0]["weather"]["latitude"], 28.2)
        self.assertTrue(tasks[0]["voice"])
        self.assertEqual(tasks[0]["voice_text"], "v")


class RenderTemplateTest(TestCase):
    NOW = datetime(2026, 8, 30, 8, 30)

    def test_replaces_placeholders(self):
        weather = st.WeatherInfo(
            city="长沙", description="小雨", temp_min="24", temp_max="31",
            precip_probability="80", ok=True,
        )
        rendered = st.render_template(
            "{date} {time} {weekday} {city} {weather}|{weather_brief}|{temperature}",
            now=self.NOW, weather=weather,
        )
        self.assertEqual(
            rendered,
            "2026-08-30 08:30 星期日 长沙 【长沙天气】小雨，24~31°C，降水概率80%"
            "|小雨，气温24到31度，降水概率80%|",
        )

    def test_unavailable_weather_degrades(self):
        rendered = st.render_template("{weather}", now=self.NOW, weather=None)
        self.assertEqual(rendered, "（今日天气获取失败）")

    def test_keeps_unrelated_braces(self):
        rendered = st.render_template('json {"a":1} {date}', now=self.NOW)
        self.assertEqual(rendered, 'json {"a":1} 2026-08-30')


class WeatherClientTest(TestCase):
    def test_fetch_parses_open_meteo_payload(self):
        payload = {
            "current": {"temperature_2m": 26.4, "weather_code": 61},
            "daily": {
                "weather_code": [63],
                "temperature_2m_min": [23.6],
                "temperature_2m_max": [30.9],
                "precipitation_probability_max": [80],
                "wind_speed_10m_max": [11.2],
                "wind_direction_10m_dominant": [135],
            },
        }
        client = st.WeatherClient(timeout=1)
        with patch.object(st, "_http_get_json", return_value=payload):
            info = client.fetch(latitude=28.2, longitude=112.9, city="长沙")
        self.assertTrue(info.ok)
        # 当前天气码优先于全天主导码：早间提醒以此刻天气为准。
        self.assertEqual(info.description, "小雨")
        self.assertEqual(info.temp_min, "24")
        self.assertEqual(info.temp_max, "31")
        self.assertEqual(info.precip_probability, "80")
        self.assertEqual(info.wind_text, "东南风2级")

    def test_fetch_failure_returns_unavailable(self):
        client = st.WeatherClient(timeout=1)
        with patch.object(st, "_http_get_json",
                          side_effect=urllib.error.URLError("网络不可达")):
            info = client.fetch(latitude=1, longitude=2)
        self.assertFalse(info.ok)
        self.assertEqual(info.text_block(), "（今日天气获取失败）")
        self.assertEqual(info.brief(), "")

    def test_wmo_code_table_spot_checks(self):
        self.assertEqual(st.WMO_WEATHER_CODES[0], "晴")
        self.assertEqual(st.WMO_WEATHER_CODES[95], "雷阵雨")
        self.assertNotIn(42, st.WMO_WEATHER_CODES)


class TTSConfigDiscoveryTest(TestCase):
    def test_scan_plugins_finds_minimax_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            plugin = Path(tmp) / "xuqian13_tts-voice-plugin"
            plugin.mkdir()
            (plugin / "config.toml").write_text(
                '[minimax]\napi_key = "sk-test"\nmodel = "speech-2.8-hd"\n'
                'default_voice = "female-tianmei"\nsample_rate = 32000\n',
                encoding="utf-8",
            )
            (plugin / "other.toml").write_text('[minimax]\napi_key = ""\n',
                                               encoding="utf-8")
            found = st._scan_maibot_plugins_for_tts(tmp)
        self.assertIsNotNone(found)
        self.assertEqual(found.api_key, "sk-test")
        self.assertEqual(found.model, "speech-2.8-hd")
        self.assertEqual(found.voice_id, "female-tianmei")
        self.assertIn("[minimax]", found.source)

    def test_scan_plugins_skips_missing_or_incomplete(self):
        with tempfile.TemporaryDirectory() as tmp:
            plugin = Path(tmp) / "p"
            plugin.mkdir()
            (plugin / "config.toml").write_text('[minimax]\napi_key = ""\n',
                                               encoding="utf-8")
            self.assertIsNone(st._scan_maibot_plugins_for_tts(tmp))
        self.assertIsNone(st._scan_maibot_plugins_for_tts("Z:/missing_dir"))


class SynthVoiceTest(TestCase):
    def test_synth_parses_hex_audio(self):
        audio_bytes = b"ID3" + b"\x00" * 32
        payload = {
            "data": {"audio": audio_bytes.hex()},
            "base_resp": {"status_code": 0},
        }
        tts = st.TTSConfig(api_key="sk-test")
        with patch.object(st, "urllib") as fake_urllib:
            fake_urllib.request.urlopen.return_value = _FakeResponse(payload)
            result = st.synth_voice_mp3("早上好", tts)
        self.assertEqual(result, audio_bytes)

    def test_synth_business_error_raises(self):
        payload = {"base_resp": {"status_code": 1004, "status_msg": "鉴权失败"}}
        with patch.object(st, "urllib") as fake_urllib:
            fake_urllib.request.urlopen.return_value = _FakeResponse(payload)
            with self.assertRaisesRegex(RuntimeError, "鉴权失败"):
                st.synth_voice_mp3("早上好", st.TTSConfig(api_key="bad"))

    def test_synth_rejects_long_text(self):
        with self.assertRaises(ValueError):
            st.synth_voice_mp3("字" * (st.TTS_MAX_TEXT_CHARS + 1),
                               st.TTSConfig(api_key="k"))
        with self.assertRaises(ValueError):
            st.synth_voice_mp3("  ", st.TTSConfig(api_key="k"))


class ManagerTickTest(TestCase):
    NOW = datetime(2026, 8, 30, 8, 30, 0)

    def test_config_file_autocreated(self):
        with tempfile.TemporaryDirectory() as tmp:
            _make_manager(tmp).reload_config()
            config_path = Path(tmp) / "scheduled_tasks.json"
            self.assertTrue(config_path.is_file())
            payload = json.loads(config_path.read_text(encoding="utf-8"))
            self.assertIn("tasks", payload)

    def test_tick_triggers_once_per_day(self):
        with tempfile.TemporaryDirectory() as tmp:
            submit = _FakeSubmit()
            _write_config(tmp, [{
                "name": "打卡", "time": "08:30", "targets": ["测试群"],
                "text": "{weekday}打卡",
            }])
            manager = _make_manager(tmp, submit=submit)
            manager._tick(self.NOW)
            manager._tick(self.NOW)  # 同一分钟内再次轮询
            manager._tick(datetime(2026, 8, 30, 8, 31, 0))  # 同日过了触发分钟
            self.assertEqual(len(submit.calls), 1)
            action, receiver, kind, data = submit.calls[0]
            self.assertEqual((action, receiver, kind), ("send", "测试群", "text"))
            self.assertEqual(data, "星期日打卡")

    def test_disabled_task_not_triggered(self):
        with tempfile.TemporaryDirectory() as tmp:
            submit = _FakeSubmit()
            _write_config(tmp, [{
                "name": "打卡", "enabled": False, "time": "08:30",
                "targets": ["测试群"], "text": "hi",
            }])
            manager = _make_manager(tmp, submit=submit)
            manager._tick(self.NOW)
            self.assertEqual(submit.calls, [])

    def test_config_edit_takes_effect_between_ticks(self):
        with tempfile.TemporaryDirectory() as tmp:
            submit = _FakeSubmit()
            _write_config(tmp, [{
                "name": "打卡", "enabled": False, "time": "08:30",
                "targets": ["测试群"], "text": "hi",
            }])
            manager = _make_manager(tmp, submit=submit)
            manager._tick(self.NOW)
            _write_config(tmp, [{
                "name": "打卡", "enabled": True, "time": "08:30",
                "targets": ["测试群"], "text": "hi",
            }])
            manager._tick(datetime(2026, 8, 30, 8, 30, 30))
            self.assertEqual(len(submit.calls), 1)

    def test_voice_skipped_without_tts_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            submit = _FakeSubmit()
            _write_config(tmp, [{
                "name": "打卡", "time": "08:30", "targets": ["测试群"],
                "text": "hi", "voice": True, "voice_text": "语音内容",
            }])
            manager = _make_manager(tmp, submit=submit, tts_config=None)
            manager._tick(self.NOW)
            kinds = [kind for _, _, kind, _ in submit.calls]
            self.assertEqual(kinds, ["text"])

    def test_execute_task_sends_text_then_voice(self):
        with tempfile.TemporaryDirectory() as tmp:
            submit = _FakeSubmit()
            manager = _make_manager(
                tmp, submit=submit,
                weather=_FakeWeather(),
                tts_config=st.TTSConfig(api_key="sk-test"),
            )
            task = {
                "name": "打卡", "enabled": True, "time": "08:30",
                "targets": ["群一", "群二"],
                "text": "{weather}",
                "voice": True,
                "voice_text": "{weather_brief}记得打卡",
                "weather": {"enabled": True, "city": "长沙",
                            "latitude": None, "longitude": None},
            }
            with patch.object(
                st, "synth_voice_mp3", return_value=b"ID3fake-mp3"
            ) as fake_synth:
                manager.execute_task(task, self.NOW)
            self.assertEqual(fake_synth.call_count, 1)
            kinds = [(receiver, kind) for _, receiver, kind, _ in submit.calls]
            self.assertEqual(kinds, [
                ("群一", "text"), ("群二", "text"),
                ("群一", "voice"), ("群二", "voice"),
            ])
            voice_call = submit.calls[2]
            self.assertTrue(voice_call[3].endswith(".mp3"))
            # 语音文本走 brief 渲染，不包含文本块方括号。
            self.assertEqual(fake_synth.call_args[0][0], "小雨，气温24到31度，降水概率80%记得打卡")

    def test_failed_send_cleans_voice_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            def failing_submit(action, receiver, kind, data, timeout=None):
                raise RuntimeError("窗口打不开")

            manager = _make_manager(
                tmp, submit=failing_submit,
                tts_config=st.TTSConfig(api_key="sk-test"),
            )
            task = {
                "name": "打卡", "enabled": True, "time": "08:30",
                "targets": ["测试群"], "text": "hi", "voice": True,
                "voice_text": "语音",
                "weather": {"enabled": False, "city": "", "latitude": None,
                            "longitude": None},
            }
            with patch.object(st, "synth_voice_mp3", return_value=b"ID3fake"):
                with self.assertRaises(RuntimeError):
                    manager.execute_task(task, self.NOW)
            # 语音临时文件已被清理，media 目录不留残留。
            media_files = list((Path(tmp) / "scheduled_media").glob("*"))
            self.assertEqual(media_files, [])


class StatePersistenceTest(TestCase):
    def test_mark_and_has_run_survives_reload(self):
        with tempfile.TemporaryDirectory() as tmp:
            manager = _make_manager(tmp)
            self.assertFalse(manager._has_run("打卡", "2026-08-30"))
            manager._mark_run("打卡", "2026-08-30")
            self.assertTrue(manager._has_run("打卡", "2026-08-30"))
            self.assertFalse(manager._has_run("打卡", "2026-08-31"))
            # 状态落盘后新实例仍可读取（等价于进程重启）。
            reopened = _make_manager(tmp)
            self.assertTrue(reopened._has_run("打卡", "2026-08-30"))
