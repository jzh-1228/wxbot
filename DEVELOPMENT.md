# WeMai 开发文档

面向二次开发与维护。架构细节见 [AI维护说明书](AI维护说明书.md)。

## 模块职责

| 模块 | 职责 |
|---|---|
| `bootstrap.py` | 入口：初始化环境、拉起 supervisor 与核心 |
| `wemai_supervisor.py` | 监督器：守护核心进程、承载 WebUI（8888）、信号转发 |
| `main.py` | 核心装配：检测 compat 模式、组装入站/出站/Router 线程 |
| `wx_Processor.py` | 出站与入站投递：MaiBot 消息段解析、发送队列（3 次重试+死信）、入站可靠队列 |
| `wx_Listener.py` | 4.1.9 UIA 出站监听器（旧版微信） |
| `wx_Listener_4113.py` | 4.1.13+ 无 UIA 兼容出站（坐标+剪贴板+键盘），`native` 语音的窗口侧 |
| `voice_host_backend.py` | 统一出站入口：`WeMaiVoiceBackend`（native/voicehost 引擎）+ `OutboundUIGate` 语音独占 |
| `audio_segments.py` | 超长语音按 WAV/MP3 边界无损切片（60s 微信限制） |
| `local_inbound/` | Node sidecar：SQLCipher 只读扫描微信消息库（fs.watch + 250ms 定向轮询） |
| `config_webui.py` | WebUI HTTP 服务与配置管理 |
| `scheduled_tasks.py` | 定时任务（config: `data/scheduled_tasks.json`） |

## 关键接口约定

### 出站提交（ui_submit）

```python
submit(action, *args, timeout=None)
# action="send": args=(receiver, kind, data)
#   kind ∈ {"text", "image", "file", "voice"}；voice 的 data 为音频文件路径
# action="resolve_window_handle": args=(receiver,)  -> hwnd
# action="select_session_in_main": args=(receiver,) -> 主窗口 hwnd(语音回退)
```

重试语义：异常携带 `retry_safe=False`（如 `VoiceHostDeliveryUncertainError`）时上层不再重试，防止重复发送。

### 语音引擎

```
WEMAI_VOICE_ENGINE = native (默认) | voicehost
```

- `native`：sounddevice 播 WAV 到 CABLE Input + 右 Alt(0xA5 扩展键)按住/松开。**finally 必然抬键**。MP3 经 `local_inbound/vendor/ffmpeg.exe` 转码。独立窗口打不开时回退 `select_session_in_main`。
- `voicehost`：WeMai.VoiceHost.exe（仅 4.1.9，其 mmui 窗口类白名单不认 4.1.13）。

### 死信与补发

- 出站 3 次重试耗尽 → `dead_letters` 表（direction=outbound）
- `_outbound_replay_loop`：启动 30s 后先补一轮，之后每 5 分钟一轮
- 时效：`WEMAI_OUTBOUND_REPLAY_TTL`（默认 1800s），补发失败继承原始 created，TTL 必然收敛

## 关键设计决策（勿轻易回退）

1. **主窗口只读使用**：不 MoveWindow/不定布局/不重启（托盘重启兜底默认禁用）。搜索坐标相对窗口左上角，与尺寸无关。
2. **独立窗口复用优先**：同名窗口直接用，发送失败才换新重试；复用扫描在 `_ensure_main` 之前。
3. **出站文本净化**：`_sanitize_outbound_text` 剥离 `<think>` 区块（推理模型旁路产物防御）。
4. **适配器不信任上游内容干净**：时间注入带星期（`当前时间：... 星期日`）在 MaiBot 侧，但 think 剥离在两侧都有。

## 测试与验证

```bash
.venv/Scripts/python.exe -m py_compile main.py wx_Processor.py wx_Listener_4113.py voice_host_backend.py
.venv/Scripts/python.exe -m pytest tests/ -x
```

真机冒烟：`/pm` 私聊与群聊各发一条 → wemai.log 确认"收到本地微信消息"与"消息已发送"。

## 改动生效方式

| 改动 | 生效方式 |
|---|---|
| WeMai `.py` | 重启 WeMai（杀 supervisor 进程树 → Start-WeMai.vbs） |
| `local_inbound/*.js` | 随核心重启生效 |
| MaiBot `bot_config.toml` / 插件配置 | 热重载（约 600ms 防抖） |
| MaiBot 源码 / 插件代码 | 重启 `bot.py` |

## 发布注意

仓库不含大体积二进制（Node 运行时、FFmpeg、VoiceHost.exe、wheelhouse），随离线包分发。克隆后需补齐：`local_inbound/runtime/node.exe`、`local_inbound/vendor/ffmpeg.exe`、`bin/WeMai.VoiceHost.exe`、`wheelhouse/`，或在有网环境 `npm install` + `pip install`。
