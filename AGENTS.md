# WeMai — 工作区指南（供后续 AI/开发者）

## 项目是什么

WeMai 1.0.2 是 **MaiBot 的 Windows 微信适配器**：入站直接只读微信本地 SQLCipher 数据库（Node 进程），出站通过微信独立窗口 UI 自动化发送（Python）。**仅限 Windows 10/11 x64 + Python 3.12.x**，仅供学习研究。

## 功能与场景

- **双向聊天**：微信私聊/群聊 ↔ MaiBot（Legacy WebSocket，`ws://127.0.0.1:8000/ws`，`platform=wx`）
- **消息类型**：文本、图片、表情、语音、视频、文件、引用、合并记录、位置、名片、链接、小程序、转账、红包、拍一拍、撤回、视频号、系统消息（18 种 `wx_message_type`）
- **语音发送**：VB-CABLE 虚拟声卡 + `bin/WeMai.VoiceHost.exe` 按住右 Alt 录音（60 秒切片），与音乐插件联动（`play_mode="voice"`、`voice_source="local"`）
- **WebUI 管理**：`http://127.0.0.1:8888` 监督器（启动/停止/重启核心、自动获取微信数据库密钥）
- **双微信版本支持**：4.1.9.30（UIA 后端）与 4.1.13+（无 UIA 兼容后端，类名检测自动切换）

## 架构分层

```text
微信本地数据库(只读)
  → local_inbound/local-inbound.js (Node: SQLCipher解密/解析/媒体解密/过滤/队列, JSON行+ACK)
  → local_wechat_listener.py (Python-Node桥)
  → wx_Processor.py (maim_message协议转换 + 可靠SQLite队列: 同会话串行/跨会话8路/死信补发)
  → MaiBot (Legacy WebSocket)

MaiBot 出站 → wx_Processor.py → wx_Listener.py (UIA 4.1.9) 或 wx_Listener_4113.py (兼容 4.1.13+)
  → 微信独立窗口 UI → (语音: WeMai.VoiceHost.exe + VB-CABLE)
```

| 模块 | 职责 |
| --- | --- |
| `main.py` | 组件编排、生命周期、健康检查、心跳 watchdog；`_detect_compat_ui_mode()` 自动选后端 |
| `wx_Processor.py` | MaiBot 协议、`_build_message` 消息段映射、入站队列、出站分发、死信补发、运行时三表与 control_commands 执行器 |
| `wx_Listener.py` | 4.1.9 UIA 读屏出站；`wx_Listener_4113.py` 为 4.1.13+ 无 UIA 兼容后端（**坐标均为逻辑像素，按 DPI 缩放**，含出站回读确认） |
| `local_inbound/` | Node 进程：内置 runtime 与 FFmpeg、better-sqlite3-multiple-ciphers、水位（最大 local_id，不回放历史）、DAT→WXGF→PNG 图片解密链、出站回执/补拉/名单热更新命令 |
| `runtime_store.py` | 跨进程三表：`control_commands`（WebUI→核心命令）/`runtime_events`（事件通知）/`runtime_status`（健康指标），WAL 跨进程读写 |
| `runtime_filters.py` | 运行时暂停/名单热更新的内存过滤（入站 ACK 丢弃、出站投递前拦截） |
| `diagnostics.py` / `tray.py` | 一键诊断检查项；系统托盘（菜单+气泡通知，监督器持有） |
| `voice_host_backend.py` / `audio_segments.py` | 语音宿主后端（UI 独占 gate 带超时）、60 秒切片 |
| `config.py` / `config_webui.py` | `.env` 配置加载 + WebUI（状态面板/死信管理/补拉/诊断/暂停开关） |
| `wemai_supervisor.py` / `bootstrap.py` | 监督器（含托盘）；wheelhouse 离线装依赖 |
| `wechat_key_bootstrap.py` + `bin/wechat_key_helper.exe` | 数据库密钥提取（20s watchdog 超时），DPAPI 加密保存 |
| `data/` | DPAPI 凭据、消息水位、会话状态（运行时文件） |

## 命令

```powershell
# 测试（Python + Node 两套都必须过）
.\scripts\run_tests.ps1          # 一键跑两套
.\.venv\Scripts\python.exe -m pytest -q
.\local_inbound\runtime\node.exe --test .\local_inbound\test\*.test.js

# 静态检查（line-length 100；wx_Listener.py/wx_Processor.py 有 per-file ignores；
# wx_Listener.py/scheduled_tasks.py 存在历史 lint 债，勿混入本次改动）
.\.venv\Scripts\python.exe -m ruff check .

# 启动
.\Start-WeMai.vbs   # 或 python main.py
```

## 关键约束与坑

- **入站不动、出站按微信版本走**：4.1.13+ 主窗口类名变为 `Qt51514QWindowIcon`，UIA 树不可读，必须走 4113 兼容后端。`WEMAI_OUTBOUND_UI_MODE=auto|uia|compat`；多开微信用 `WEMAI_COMPAT_MAIN_PID` 钉住目标实例。回退 4.1.9 时自动用 UIA。
- **数据库密钥**：旧库每库独立 raw key（PRAGMA `x''` 语法，17/17 全破解）；只有**新建的库**用 passphrase+PBKDF2-SHA512/256000 派生。密钥只经一次性命名管道 + DPAPI 保存，**严禁出现在日志、命令行、API 响应或页面**。已有凭据时禁止弹 UAC 重提。
- **同会话严格串行、跨会话并发**（`LOCAL_INBOUND_DISPATCH_WORKERS`/`INBOUND_ROUTER_CONCURRENCY` 默认 8）；消息构建错误直接进死信，不得用网络退避阻塞同会话。出站死信由 `_outbound_replay_loop` 补发，`WEMAI_OUTBOUND_REPLAY_TTL`（默认 1800s）过期放弃；`[not-retry-safe]` 标记的死信（结果未知）绝不自动补发；`manual=1` 的手动重发不受 TTL 限制。
- **桥接协议**：Python 侧消息处理失败只 NACK 不 raise（Node 会话级退避重试）；Node ACK 30s 超时走会话内重试而非自杀；Python 侧 60s 无 Node 心跳自动重启 sidecar。**改这两边协议时必须保持语义对称**。
- **跨进程三表**（`wemai_id_map.sqlite3`）：`control_commands` 由 WebUI 写入、核心进程 `_health_monitor` 每 15s 认领执行（handler 用 `register_command_handler` 注册）；`runtime_events` 驱动托盘气泡；`runtime_status` 每 30s upsert 供 WebUI 面板。**建表必须在内层连接内执行**，嵌套打开第二个写连接会因 WAL 写锁互等 10s。
- **入站过滤**：allowlist/blocklist 权威过滤在 Node（inbound-filter.js，可 `update_filter` 命令热更新）；paused 运行时暂停在 Python（`runtime_filters.py`，入站 ACK 丢弃、出站投递前拦截）；公众号/支付/文件传输助手等系统身份固定排除；被过滤消息仍确认水位。
- **出站回读确认**：4113 后端发送后经 `query_outgoing_receipt` 查本地库（`IsSend=1 AND create_time>=since`）；确认失败=结果未知，绝不重试。
- **身份规则**：私聊 ID 即对方 wxid；群聊 `xxx@chatroom` 用 `group` 命名空间；成员真 ID 可得时直接用原生 ID（与 MaiBot 权限/@ 一致），不可得时用隔离临时命名空间。`self_id`=当前账号原生 ID，自身消息只作回显确认不入站。
- **微信版本升级时**：重点检查数据库表结构、密钥格式、图片/语音解密、UI 控件（先离线测试再人工链路）；MaiBot 升级时重点检查 Legacy WebSocket、`Seg` 结构、receiver ID。
- **WeFlow 上游日期限制（2026-09-01）不能直接推断 WeMai 到期**：先查本包代码有无日期判断，再实测。不得替换内置 Node 运行时 / 图片 native addon / 数据库解密实现。
- **日志**：`wemai.log`（轮转）+ `wemai_exit.log`（退出原因）。`source_lag` 含 0-999ms 时间戳量化误差，诊断看 `trigger_wait/query/identity/scan/media` 等细分项。
- **启动顺序**：先登录微信并保持主窗口 → MaiBot → WeMai（WeMai 从最大 local_id 建水位，不转发积压）。
- **环境**：代理 `127.0.0.1:7892`；pip 走阿里源；GitHub 直连失败时走代理或 ghfast.top；落盘物放 D 盘目录，不用 %TEMP%。

## 必读文档

- `AI维护说明书.md` — 权威维护文档：架构图、出入站原理、并发与可靠投递、配置项、测试要求、已知边界、§11 修复与扩展记录（改动敏感区域前必读）
- `适配4113-技术说明.md` — 4.1.13+ 兼容后端设计说明（窗口查找、坐标、竞态处理）
- `代码审查报告-2026-08-30.md` — 全量深度审查结论与修复依据
- `README.md` — 部署、启动顺序、故障排查、新增能力
