"""WeMai 定时任务模块。

按每日固定时间向指定微信会话推送文本与可选语音提醒，文本可模板化插入
当日天气。任务在 ``data/scheduled_tasks.json`` 中声明，支持多个任务、
多个目标会话；运行状态记录在 ``data/scheduled_tasks_state.json``，
按"任务名 -> 最近触发日期"持久化，进程重启或崩溃后同一天不会重复发送。

发送复用主进程出站链路（``voice_backend.submit``）：文本走独立窗口粘贴，
语音由 VoiceHost 宿主按"按住说话"方式注入（MP3/WAV，上限 60 秒）。
本模块只负责调度与内容生成，不触碰微信窗口和剪贴板。

语音合成使用 MiniMax T2A v2：优先读 WeMai ``.env`` 的 ``TTS_*`` 配置，
未配置时自动在 MaiBot 插件目录中查找已配置 ``[minimax]`` 段的
TTS 插件 ``config.toml`` 并复用其密钥与音色，两处都找不到则该任务的
语音段跳过并记录告警（文本照常发送）。

天气数据来自 Open-Meteo 免费接口（无需密钥）：城市名经 geocoding 解析
经纬度后缓存；天气获取失败不阻塞发送，模板中的天气占位符降级为提示文案。
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
import tomllib
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import config

logger = logging.getLogger("wemai.schedule")

WEEKDAY_NAMES = ("星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日")

# WMO weather code -> 中文描述。Open-Meteo 文档全表 0..99，未列出时回退原文代码。
WMO_WEATHER_CODES = {
    0: "晴", 1: "基本晴", 2: "局部多云", 3: "阴",
    45: "雾", 48: "雾凇",
    51: "轻毛毛雨", 53: "毛毛雨", 55: "浓毛毛雨",
    56: "冻毛毛雨", 57: "强冻毛毛雨",
    61: "小雨", 63: "中雨", 65: "大雨",
    66: "冻雨", 67: "强冻雨",
    71: "小雪", 73: "中雪", 75: "大雪", 77: "雪粒",
    80: "小阵雨", 81: "阵雨", 82: "强阵雨",
    85: "小阵雪", 86: "阵雪",
    95: "雷阵雨", 96: "雷阵雨伴冰雹", 99: "强雷阵雨伴冰雹",
}

# 风向角度 -> 八方位中文。区间按 45 度均分，中心对齐正北。
_WIND_DIRS = ("北", "东北", "东", "东南", "南", "西南", "西", "西北")

_WEATHER_UNAVAILABLE_TEXT = "（今日天气获取失败）"

# VoiceHost 按秒截断语音（_VOICE_MAX_SECONDS=60），中文 TTS 语速下约 4 字/秒，
# 控制在 200 字内可稳定落在 60 秒内；超长直接拒绝以免生成必然失败的音频。
TTS_MAX_TEXT_CHARS = 200

DEFAULT_TTS_API_URL = "https://api-bj.minimaxi.com/v1/t2a_v2"
DEFAULT_TTS_MODEL = "speech-2.8-hd"
DEFAULT_TTS_VOICE_ID = "female-tianmei"
DEFAULT_TTS_SAMPLE_RATE = 32000

# MiniBot TTS 插件的常见部署位置；自动发现按顺序探测，命中即停。
_DEFAULT_PLUGIN_DIR_CANDIDATES = (
    r"D:\MaiBot\plugins",
    r"C:\MaiBot\plugins",
    os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "MaiBot", "plugins"),
)


# ---------------------------------------------------------------------------
# 天气


@dataclass
class WeatherInfo:
    """一次天气查询结果，供模板渲染使用。"""

    city: str = ""
    description: str = ""
    temperature: str = ""  # 当前气温，如 "26"
    temp_min: str = ""
    temp_max: str = ""
    precip_probability: str = ""  # 当日最大降水概率百分比，如 "80"
    wind_text: str = ""  # 如 "东南风 3 级"（仅风速时为 "风速 12 km/h"）
    ok: bool = False

    def text_block(self) -> str:
        """群文本模板 ``{weather}`` 占位符的单行天气块。"""
        if not self.ok:
            return _WEATHER_UNAVAILABLE_TEXT
        parts = []
        if self.description:
            parts.append(self.description)
        if self.temp_min and self.temp_max:
            parts.append(f"{self.temp_min}~{self.temp_max}°C")
        elif self.temperature:
            parts.append(f"{self.temperature}°C")
        if self.precip_probability:
            parts.append(f"降水概率{self.precip_probability}%")
        if self.wind_text:
            parts.append(self.wind_text)
        body = "，".join(parts) if parts else "暂无数据"
        if self.city:
            return f"【{self.city}天气】{body}"
        return f"【今日天气】{body}"

    def brief(self) -> str:
        """语音模板 ``{weather_brief}`` 占位符；面向 TTS，避免特殊符号。"""
        if not self.ok:
            return ""
        parts = []
        if self.description:
            parts.append(self.description)
        if self.temp_min and self.temp_max:
            parts.append(f"气温{self.temp_min}到{self.temp_max}度")
        if self.precip_probability:
            parts.append(f"降水概率{self.precip_probability}%")
        return "，".join(parts)


def _wind_dir_text(degrees) -> str:
    try:
        index = int((float(degrees) + 22.5) // 45) % 8
    except (TypeError, ValueError):
        return ""
    return _WIND_DIRS[index]


def _http_get_json(url, timeout):
    request = urllib.request.Request(url, headers={"User-Agent": "WeMai/1.0 scheduled_tasks"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


class WeatherClient:
    """Open-Meteo 天气查询；城市名经纬度解析结果进程内缓存。"""

    def __init__(self, timeout=None,
                 geocoding_url=None, forecast_url=None):
        self.timeout = float(
            timeout if timeout is not None else config.WEATHER_TIMEOUT_SECONDS
        )
        self.geocoding_url = geocoding_url or config.WEATHER_GEOCODING_URL
        self.forecast_url = forecast_url or config.WEATHER_FORECAST_URL
        self._geo_cache = {}

    def resolve_city(self, city):
        """城市名 -> (latitude, longitude, 规范化名称)；失败返回 None。"""
        if not city:
            return None
        cached = self._geo_cache.get(city)
        if cached is not None:
            return cached
        query = urllib.parse.urlencode({"name": city, "count": 1, "language": "zh", "format": "json"})
        payload = _http_get_json(f"{self.geocoding_url}?{query}", self.timeout)
        results = payload.get("results") or []
        if not results:
            logger.warning("天气城市未解析到坐标 city=%s", city)
            return None
        first = results[0]
        resolved = (float(first["latitude"]), float(first["longitude"]), str(first.get("name") or city))
        self._geo_cache[city] = resolved
        return resolved

    def fetch(self, *, city="", latitude=None, longitude=None):
        """查询今日天气。经纬度缺省时用 city 做地理编码。"""
        info = WeatherInfo(city=city or "")
        try:
            if latitude is None or longitude is None:
                resolved = self.resolve_city(city)
                if not resolved:
                    return info
                latitude, longitude, canonical = resolved
                info.city = canonical
            params = {
                "latitude": latitude,
                "longitude": longitude,
                "current": "temperature_2m,weather_code",
                "daily": ("weather_code,temperature_2m_max,temperature_2m_min,"
                          "precipitation_probability_max,wind_speed_10m_max,"
                          "wind_direction_10m_dominant"),
                "timezone": "auto",
                "forecast_days": 1,
            }
            payload = _http_get_json(f"{self.forecast_url}?{urllib.parse.urlencode(params)}", self.timeout)
            daily = payload.get("daily") or {}
            current = payload.get("current") or {}
            info.temperature = str(current.get("temperature_2m", "") or "")
            code_now = current.get("weather_code")
            code_daily = (daily.get("weather_code") or [None])[0]
            code = code_daily if code_now is None else code_now
            info.description = WMO_WEATHER_CODES.get(code, f"天气代码{code}" if code is not None else "")
            if daily.get("temperature_2m_min"):
                info.temp_min = str(int(round(float(daily["temperature_2m_min"][0]))))
            if daily.get("temperature_2m_max"):
                info.temp_max = str(int(round(float(daily["temperature_2m_max"][0]))))
            precip = (daily.get("precipitation_probability_max") or [None])[0]
            if precip is not None:
                info.precip_probability = str(int(precip))
            speed = (daily.get("wind_speed_10m_max") or [None])[0]
            direction = (daily.get("wind_direction_10m_dominant") or [None])[0]
            if speed is not None:
                wind_name = _wind_dir_text(direction) if direction is not None else ""
                try:
                    beaufort = min(12, max(0, int(round((float(speed) / 3.01) ** (2.0 / 3.0)))))
                except (TypeError, ValueError):
                    beaufort = None
                if wind_name and beaufort is not None:
                    info.wind_text = f"{wind_name}风{beaufort}级"
                else:
                    info.wind_text = f"风速{float(speed):.0f}km/h"
            info.ok = True
        except Exception:
            logger.warning("天气查询失败 city=%s lat=%s lon=%s", city, latitude, longitude, exc_info=True)
        return info


# ---------------------------------------------------------------------------
# 模板渲染


def render_template(template, *, now, weather=None):
    """渲染任务模板。逐个替换占位符，模板中的其他花括号原样保留。"""
    weather = weather or WeatherInfo()
    replacements = {
        "{date}": now.strftime("%Y-%m-%d"),
        "{time}": now.strftime("%H:%M"),
        "{weekday}": WEEKDAY_NAMES[now.weekday()],
        "{city}": weather.city,
        "{weather}": weather.text_block(),
        "{weather_brief}": weather.brief(),
        "{temperature}": weather.temperature,
        "{weather_desc}": weather.description,
    }
    result = template
    for placeholder, value in replacements.items():
        result = result.replace(placeholder, value)
    return result


# ---------------------------------------------------------------------------
# TTS（MiniMax T2A v2）


@dataclass
class TTSConfig:
    api_url: str = DEFAULT_TTS_API_URL
    api_key: str = ""
    model: str = DEFAULT_TTS_MODEL
    voice_id: str = DEFAULT_TTS_VOICE_ID
    sample_rate: int = DEFAULT_TTS_SAMPLE_RATE
    speed: float = 1.0
    volume: float = 1.0
    pitch: int = 0
    bitrate: int = 128000
    channel: int = 1
    source: str = ""


def _tts_config_from_minimax_section(section, source):
    if not isinstance(section, dict) or not str(section.get("api_key") or "").strip():
        return None
    return TTSConfig(
        api_url=str(section.get("api_url") or DEFAULT_TTS_API_URL).strip(),
        api_key=str(section["api_key"]).strip(),
        model=str(section.get("model") or DEFAULT_TTS_MODEL).strip(),
        voice_id=str(section.get("default_voice") or DEFAULT_TTS_VOICE_ID).strip(),
        sample_rate=int(section.get("sample_rate") or DEFAULT_TTS_SAMPLE_RATE),
        speed=float(section.get("speed") or 1.0),
        volume=float(section.get("volume") or 1.0),
        pitch=int(section.get("pitch") or 0),
        bitrate=int(section.get("bitrate") or 128000),
        channel=int(section.get("channel") or 1),
        source=source,
    )


def _scan_maibot_plugins_for_tts(plugin_dir):
    """在插件目录的 ``*/config.toml`` 中找第一个配置了 MiniMax 密钥的 TTS 插件。"""
    try:
        entries = sorted(Path(plugin_dir).glob("*/config.toml"))
    except OSError:
        return None
    for config_path in entries:
        try:
            with open(config_path, "rb") as stream:
                data = tomllib.load(stream)
        except (OSError, tomllib.TOMLDecodeError):
            continue
        section = data.get("minimax")
        found = _tts_config_from_minimax_section(
            section, f"{config_path} [minimax]"
        )
        if found:
            return found
    return None


def discover_tts_config(plugin_dir_candidates=None):
    """解析 TTS 配置：WeMai ``.env`` 的 ``TTS_API_KEY`` 优先，其次 MaiBot 插件自动发现。"""
    if config.TTS_API_KEY:
        return TTSConfig(
            api_url=config.TTS_API_URL,
            api_key=config.TTS_API_KEY,
            model=config.TTS_MODEL or DEFAULT_TTS_MODEL,
            voice_id=config.TTS_VOICE_ID or DEFAULT_TTS_VOICE_ID,
            sample_rate=config.TTS_SAMPLE_RATE,
            source=".env TTS_*",
        )
    candidates = list(plugin_dir_candidates or [])
    if config.MAIBOT_PLUGINS_DIR:
        candidates.append(config.MAIBOT_PLUGINS_DIR)
    candidates.extend(_DEFAULT_PLUGIN_DIR_CANDIDATES)
    for plugin_dir in candidates:
        if not plugin_dir:
            continue
        found = _scan_maibot_plugins_for_tts(plugin_dir)
        if found:
            return found
    return None


def synth_voice_mp3(text, tts_config, *, timeout=None):
    """调用 MiniMax T2A v2 合成 MP3；返回音频字节，失败抛异常。"""
    if timeout is None:
        timeout = config.TTS_TIMEOUT_SECONDS
    text = (text or "").strip()
    if not text:
        raise ValueError("待合成的语音文本为空")
    if len(text) > TTS_MAX_TEXT_CHARS:
        raise ValueError(
            f"待合成的语音文本过长（{len(text)} > {TTS_MAX_TEXT_CHARS} 字），"
            "请精简 voice_text 模板"
        )
    request_data = {
        "model": tts_config.model,
        "text": text,
        "stream": False,
        "output_format": "hex",
        "voice_setting": {
            "voice_id": tts_config.voice_id,
            "speed": tts_config.speed,
            "vol": tts_config.volume,
            "pitch": tts_config.pitch,
        },
        "audio_setting": {
            "sample_rate": tts_config.sample_rate,
            "bitrate": tts_config.bitrate,
            "format": "mp3",
            "channel": tts_config.channel,
        },
    }
    request = urllib.request.Request(
        tts_config.api_url,
        data=json.dumps(request_data, ensure_ascii=False).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {tts_config.api_key}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        payload = json.loads(response.read().decode("utf-8"))
    base_resp = payload.get("base_resp") or {}
    if base_resp.get("status_code", -1) != 0:
        raise RuntimeError(
            f"MiniMax TTS 业务错误[{base_resp.get('status_code')}]: "
            f"{base_resp.get('status_msg') or '未知错误'}"
        )
    audio_hex = str((payload.get("data") or {}).get("audio") or "")
    if not audio_hex:
        raise RuntimeError("MiniMax TTS 响应缺少音频数据")
    return bytes.fromhex(audio_hex)


# ---------------------------------------------------------------------------
# 调度


def parse_task_time(value):
    """解析 ``HH:MM``（容忍 ``H:MM``）；非法时返回 None。"""
    text = str(value or "").strip()
    try:
        parsed = datetime.strptime(text, "%H:%M")
    except ValueError:
        return None
    return parsed.strftime("%H:%M")


def normalize_tasks(raw_tasks):
    """校验并规范化任务列表，返回 (有效任务, 错误信息列表)。"""
    valid = []
    errors = []
    seen_names = set()
    for index, raw in enumerate(raw_tasks or []):
        label = f"任务#{index + 1}"
        if not isinstance(raw, dict):
            errors.append(f"{label}: 必须是对象")
            continue
        name = str(raw.get("name") or "").strip() or f"{label}"
        if name in seen_names:
            errors.append(f"{label}: 任务名重复 {name!r}")
            continue
        seen_names.add(name)
        task_time = parse_task_time(raw.get("time"))
        if not task_time:
            errors.append(f"{name}: time 必须是 HH:MM 格式，当前为 {raw.get('time')!r}")
            continue
        targets = [
            str(target).strip()
            for target in (raw.get("targets") or [])
            if str(target).strip()
        ]
        text = str(raw.get("text") or "").strip()
        if not targets:
            errors.append(f"{name}: targets 为空，任务不会发送（保留但不调度）")
            continue
        if not text:
            errors.append(f"{name}: text 模板为空，任务不会发送（保留但不调度）")
            continue
        weather_cfg = raw.get("weather") if isinstance(raw.get("weather"), dict) else {}
        valid.append({
            "name": name,
            "enabled": raw.get("enabled", True) is not False,
            "time": task_time,
            "targets": targets,
            "text": text,
            "voice": bool(raw.get("voice")),
            "voice_text": str(raw.get("voice_text") or "").strip(),
            "weather": {
                "enabled": weather_cfg.get("enabled", bool(weather_cfg)) is not False and bool(weather_cfg),
                "city": str(weather_cfg.get("city") or "").strip(),
                "latitude": weather_cfg.get("latitude"),
                "longitude": weather_cfg.get("longitude"),
            },
        })
    return valid, errors


DEFAULT_SCHEDULED_TASKS_CONFIG = {
    "_说明": (
        "WeMai 定时任务配置。tasks 内每项: name(唯一)、enabled、time(HH:MM)、"
        "targets(微信会话名或ID数组)、text(文本模板，支持 {date} {time} {weekday} "
        "{city} {weather} {weather_brief} {temperature} {weather_desc}，需@全体时"
        "直接在文本里写 @所有人)、voice(是否发语音)、voice_text(语音模板，缺省用 text)、"
        "weather{enabled,city} 或直接给 latitude/longitude。语音合成自动复用 MaiBot "
        "TTS 插件的 MiniMax 密钥，也可在 .env 配 TTS_API_KEY 覆盖。"
    ),
    "tasks": [
        {
            "name": "每日打卡提醒",
            "enabled": False,
            "time": "08:30",
            "targets": [],
            "text": "@所有人 早上好！今天是 {date} {weekday}，别忘了打卡哦～\n{weather}",
            "voice": True,
            "voice_text": "大家早上好，今天是{weekday}，{weather_brief}。别忘了按时打卡哦！",
            "weather": {"enabled": True, "city": "长沙"},
        },
    ],
}


class ScheduledTaskManager:
    """后台线程调度器：每 poll_interval 秒检查一次到期任务并投递。"""

    # tts_config 的三态：未传 -> 启动后自动发现；TTSConfig -> 固定使用；
    # None -> 显式禁用语音（测试与纯文本部署），绝不触发配置扫描。
    _TTS_UNSET = object()

    def __init__(self, outbound_submit, *, config_path=None, state_path=None,
                 media_dir=None, poll_interval=20.0,
                 weather_client=None, tts_config=_TTS_UNSET):
        self._outbound_submit = outbound_submit
        self.config_path = os.path.abspath(config_path or config.SCHEDULED_TASKS_FILE)
        self.state_path = os.path.abspath(state_path or config.SCHEDULED_TASKS_STATE_FILE)
        self.media_dir = os.path.abspath(media_dir or os.path.join(
            os.path.dirname(self.state_path), "scheduled_media"
        ))
        self.poll_interval = max(5.0, float(poll_interval))
        self._weather = weather_client or WeatherClient()
        self._tts_config = tts_config
        self._tts_lookup_done = tts_config is not self._TTS_UNSET
        self._stop_event = threading.Event()
        self._thread = None
        self._state_lock = threading.Lock()
        self._tasks = []
        self._config_errors = []

    # ---- 生命周期 ----

    def start(self):
        self.reload_config()
        self._thread = threading.Thread(
            target=self._run, name="scheduled-tasks", daemon=True
        )
        self._thread.start()
        enabled = [task["name"] for task in self._tasks if task["enabled"]]
        logger.info(
            "定时任务模块已启动 tasks=%d enabled=%s interval=%.0fs config=%s",
            len(self._tasks), enabled, self.poll_interval, self.config_path,
        )
        for error in self._config_errors:
            logger.warning("定时任务配置问题: %s", error)

    def stop(self, timeout=3.0):
        self._stop_event.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=timeout)

    # ---- 配置与状态 ----

    def reload_config(self):
        """重新读取任务配置；文件缺失时写出带说明的示例配置。"""
        path = Path(self.config_path)
        if not path.is_file():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                json.dumps(DEFAULT_SCHEDULED_TASKS_CONFIG, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            logger.warning(
                "定时任务配置不存在，已生成示例 %s；编辑 targets 后把任务 enabled 置 true",
                self.config_path,
            )
        try:
            with open(self.config_path, "r", encoding="utf-8") as stream:
                payload = json.load(stream)
        except (OSError, json.JSONDecodeError):
            logger.error("定时任务配置读取失败 config=%s", self.config_path, exc_info=True)
            payload = {}
        tasks, errors = normalize_tasks(payload.get("tasks") if isinstance(payload, dict) else None)
        self._tasks = tasks
        self._config_errors = errors

    def _load_state(self):
        try:
            with open(self.state_path, "r", encoding="utf-8") as stream:
                state = json.load(stream)
            return state if isinstance(state, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}

    def _save_state(self, state):
        path = Path(self.state_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp_fd, tmp_path = tempfile.mkstemp(
            prefix="scheduled_state_", dir=str(path.parent), suffix=".json"
        )
        try:
            with os.fdopen(tmp_fd, "w", encoding="utf-8") as stream:
                json.dump(state, stream, ensure_ascii=False, indent=2)
            os.replace(tmp_path, self.state_path)
        except BaseException:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise

    def _mark_run(self, task_name, date_text):
        with self._state_lock:
            state = self._load_state()
            state[task_name] = date_text
            # 只保留最近 60 天记录，避免状态文件无限增长。
            if len(state) > 512:
                state = dict(sorted(state.items(), key=lambda kv: str(kv[1]))[-512:])
            self._save_state(state)

    def _has_run(self, task_name, date_text):
        with self._state_lock:
            return self._load_state().get(task_name) == date_text

    # ---- 调度循环 ----

    def _run(self):
        while not self._stop_event.wait(self.poll_interval):
            try:
                self._tick(datetime.now())
            except Exception:
                logger.exception("定时任务轮询异常（不影响下一轮）")

    def _tick(self, now):
        # 配置支持运行中改：每个轮询周期重读，文件保存即生效。
        self.reload_config()
        date_text = now.strftime("%Y-%m-%d")
        minute_text = now.strftime("%H:%M")
        for task in self._tasks:
            if not task["enabled"] or task["time"] != minute_text:
                continue
            if self._has_run(task["name"], date_text):
                continue
            # 触发即落盘，防止执行中途崩溃后同一天重复轰炸。
            self._mark_run(task["name"], date_text)
            logger.info("定时任务触发 name=%s time=%s targets=%s",
                        task["name"], task["time"], task["targets"])
            try:
                self.execute_task(task, now)
            except Exception:
                logger.exception("定时任务执行失败 name=%s", task["name"])

    # ---- 任务执行 ----

    def execute_task(self, task, now=None):
        """同步执行单个任务：天气 -> 文本 -> （可选）语音。测试可直接调用。"""
        now = now or datetime.now()
        weather = None
        weather_cfg = task["weather"]
        if weather_cfg["enabled"]:
            weather = self._weather.fetch(
                city=weather_cfg["city"],
                latitude=weather_cfg["latitude"],
                longitude=weather_cfg["longitude"],
            )
        text = render_template(task["text"], now=now, weather=weather)
        for target in task["targets"]:
            self._send(target, "text", text)
        if not task["voice"]:
            return
        voice_template = task["voice_text"] or task["text"]
        # 语音不能读出 {weather} 文本块的方括号等符号，默认换 brief。
        voice_template = voice_template.replace("{weather}", "{weather_brief}")
        voice_text = render_template(voice_template, now=now, weather=weather)
        tts_config = self._ensure_tts_config()
        if tts_config is None:
            logger.warning(
                "定时任务 %s 跳过语音段：未找到可用的 MiniMax TTS 配置"
                "（.env TTS_API_KEY 或 MaiBot TTS 插件）",
                task["name"],
            )
            return
        audio = synth_voice_mp3(voice_text, tts_config)
        for target in task["targets"]:
            self._send(target, "voice", self._write_voice_file(task["name"], audio))

    def _ensure_tts_config(self):
        if not self._tts_lookup_done:
            self._tts_lookup_done = True
            self._tts_config = discover_tts_config()
            if self._tts_config:
                logger.info("TTS 配置已加载 source=%s model=%s voice=%s",
                            self._tts_config.source, self._tts_config.model,
                            self._tts_config.voice_id)
        return self._tts_config

    def _write_voice_file(self, task_name, audio):
        Path(self.media_dir).mkdir(parents=True, exist_ok=True)
        fd, path = tempfile.mkstemp(
            prefix=f"tts_{task_name}_", suffix=".mp3", dir=self.media_dir
        )
        with os.fdopen(fd, "wb") as stream:
            stream.write(audio)
        return path

    def _send(self, target, kind, data):
        """经主进程出站链路发送；调用阻塞至 UI 命令完成。"""
        try:
            result = self._outbound_submit("send", target, kind, data)
        finally:
            if kind == "voice" and os.path.isfile(data):
                try:
                    os.unlink(data)
                except OSError:
                    pass
        if result is not True:
            raise RuntimeError(f"出站提交未确认 success target={target} kind={kind}")
        logger.info("定时任务消息已投递 target=%s kind=%s", target, kind)
