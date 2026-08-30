# WeMai 使用手册

面向日常使用与运维操作。首次部署请先看 [README](README.md)，架构与原理见 [AI维护说明书](AI维护说明书.md)。

## 日常启停

| 操作 | 方式 |
|---|---|
| 启动 | 双击 `Start-WeMai.vbs`（隐藏控制台） |
| 停止 | WebUI 停止按钮，或结束 `wemai_supervisor.py` 进程树 |
| 完整重启顺序 | 登录微信 → 启动 MaiBot → 启动 WeMai（先 MaiBot 后 WeMai 最稳） |

WebUI 地址：<http://127.0.0.1:8888>（仅本机）。

## WebUI 功能

- 状态卡片：运行状态、Router/微信连接情况
- 日志查看：`/api/logs?lines=N`，默认 200 行，3 秒自动刷新
- 配置：MaiBot WebSocket 地址（默认 `ws://127.0.0.1:8000/ws`）、媒体目录、黑白名单
- 凭据：首次使用在 WebUI "自动获取密钥"（DPAPI 加密保存，1 机 1 密钥）

## 配置速查

### 环境变量（.env 或进程环境）

| 变量 | 默认 | 说明 |
|---|---|---|
| `WEMAI_VOICE_ENGINE` | `native` | 语音引擎：`native`（4.1.13 可用）/ `voicehost`（仅 4.1.9） |
| `WEMAI_SUB_WINDOW_TTL` | `1800` | 独立窗口闲置多久后换新（秒） |
| `WEMAI_ALLOW_MAIN_RESTART` | 关 | 主窗口托盘重启兜底开关，非必要不开启 |
| `WEMAI_OUTBOUND_REPLAY_TTL` | `1800` | 出站死信补发时效（秒），超时放弃 |
| `WEMAI_COMPAT_MAIN_PID` | 自动 | 多开时指定机器人微信进程 PID |

### MaiBot 侧（bot_config.toml，热重载）

- 说话风格含"讲故事/讲笑话时完整讲述、禁老梗、优先用语音"例外规则
- TTS 插件（xuqian13 统一 TTS）：默认 minimax 后端，关键词"一定要用语音"强制触发

## 常用接口

```
GET  /api/status          运行状态
GET  /api/logs?lines=200  日志尾部
POST /api/start | /api/stop
POST /api/credentials     数据库密钥配置
```

## 故障排查

**机器人不回复**：先查微信消息库最新消息时间戳，区分"没收到"和"收到没回"：
- 入站日志无"收到本地微信消息" → 消息没到达（微信掉线/同步断）；重启机器人微信即可
- 有转发记录但无回复 → 查 MaiBot 日志（`D:\MaiBot\logs\app_*.jsonl`）

**微信窗口被弄乱**：当前版本主窗口只读使用、不挪位不重启；若再现，检查是否误开 `WEMAI_ALLOW_MAIN_RESTART`。

**语音发不出去**：确认 VB-CABLE 安装、微信语音输入设备=VB-CABLE Output、`WEMAI_VOICE_ENGINE=native`。

**启动失败**：`wemai_exit.log` 有 EXIT_DIAGNOSTIC；Router 20 秒连不上 MaiBot 会启动失败，先起 MaiBot 再起 WeMai。

## 消息不补发说明

- 启动前的积压消息按水位基线跳过，不补发
- 出站回复发送失败会进死信，30 分钟内自动补发，超时放弃
