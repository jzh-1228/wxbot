# WeMai 1.0.2 AI 维护说明书

本文档面向后续维护 WeMai 的 AI 或开发者。目标是保持出入站低延迟、消息准确、不同会话并发、同会话有序，并在不修改 MaiBot 核心的前提下完成微信 UI 出站。

## 1. 总体架构

WeMai 由1个 Python 监督器、1个 Python 核心进程、1个 Node 本地入站进程和1个 Windows 语音宿主组成。

```text
微信本地数据库（只读）
        │
        ▼
local_inbound/local-inbound.js
  SQLCipher 解密、消息解析、媒体解密、过滤、会话队列
        │ JSON 行 + ACK/NACK
        ▼
local_wechat_listener.py
        │
        ▼
wx_Processor.py 可靠 SQLite 队列
  同会话串行、跨会话最多 8 路、重试/死信
        │ Legacy WebSocket
        ▼
MaiBot

MaiBot 出站 ──► wx_Processor.py ──► wx_Listener.py ──► 微信独立窗口 UI
                                      │
                                      └─► WeMai.VoiceHost.exe + VB-CABLE（语音）
```

`local_inbound/lib/weflow510-content.js` 只是历史消息映射规则的本地实现名称，运行时数据源是微信本地数据库。

## 2. 入站原理

### 2.1 数据库和水位

`local_inbound/lib/wechat-store.js` 使用内置 `better-sqlite3-multiple-ciphers` 只读打开微信 `db_storage` 下的消息、会话、联系人、群成员和媒体数据库。数据库密钥从 `data/local_inbound_credentials.json` 读取；该文件中的密钥字段由 Windows DPAPI 加密。

启动时扫描消息表和联系人表，建立会话、好友、群聊、群成员原生ID、昵称、群名片和头像索引。每张消息表取当前最大 `local_id` 作为启动水位，因此适配器只处理启动后新写入的消息。运行中发现新表时也从当前末尾开始，不回放停机期间的旧消息。

文件系统变更会触发短延迟扫描，250ms 保险轮询只用于防止文件系统事件丢失。`rawid + 消息表 + local_id` 参与去重，状态文件保存已确认水位。媒体尚未落盘时，在 `LOCAL_INBOUND_MEDIA_WAIT_SECONDS` 内等待并重试。

图片 native addon 只负责微信 DAT 解密，输出可能仍是 `wxgf` 包装的 HEVC 静态图。sidecar 必须按真实文件头验证 native 输出；标准 JPEG/PNG/GIF/WebP/BMP 直接落盘，WXGF 由随包 `local_inbound/vendor/ffmpeg.exe` 异步转换为 PNG，其他未知格式降级为文字。FFmpeg 随 WeMai 独立分发，不得依赖外部 WeFlow 安装目录。Python 层再次校验图片头，残留坏图同样降级为文字；确定性的消息构建错误直接进入死信，不能使用网络错误退避阻塞同会话。

### 2.2 黑白名单前置过滤

`local_inbound/lib/inbound-filter.js` 在读取正文和媒体之前决定会话是否允许入站。候选列表只来自微信本地通讯录好友和已加入群聊；公众号、订阅号、服务号、微信支付、文件传输助手、微信团队等系统身份固定排除，不进入解密和 MaiBot 队列。全部会话、白名单和黑名单三选一。被过滤的消息仍确认数据库水位，避免阻塞后续消息。

### 2.3 身份和会话

- 私聊会话 ID 直接作为对方微信会话ID，如`wxid_xxxxxx`（前期微信用户可能修改过原生ID故格式不固定）。
- 群聊会话 ID 形如 `123456@chatroom`，群本身使用 `group` 命名空间。
- 能从消息行、群成员表或引用/合并记录明确取得成员真 ID 时，直接使用微信原生 ID，因此同一成员出现在私聊和多个群聊中会得到同一个 MaiBot 用户 ID，并与 MaiBot 的平台账号、权限和 @ 配置保持一致。
- 群成员真 ID 暂不可得时，使用 `群真 ID + 当前显示名` 的稳定临时命名空间，不会误合并到系统消息用户；后续不自动合并历史临时身份。
- 群聊的 `group_id` 直接使用微信原生 `...@chatroom`；每条入站消息在 `additional_config` 中携带原生 `self_id`、`platform_io_account_id` 和目标用户/群 ID，使 MaiBot 按平台账号隔离聊天流。升级前生成的 MD5 聊天流保留为历史记录，新消息进入原生 ID 聊天流。
- 明确的微信系统事件才标记为 `微信系统消息`，普通消息不会因缺少 sender ID 被误判为系统用户。
- 机器人自身识别与 NapCat 默认逻辑一致：当前账号原生 ID 作为 `self_id`，发送者 ID 与其相等的自身消息只作为平台回显确认，不再次作为普通入站交给 MaiBot。MaiBot 主动发送的内容由原始 `send_api` 记录保留在聊天流中，避免重复消息和回复回环。

头像采用本地缓存和原子替换，URL 变化会刷新旧文件；群头像和群成员头像分别缓存。sidecar 在启动和联系人资料刷新时独立上报当前机器人账号的原生 ID、昵称和头像，不需要放行自身消息。头像获取失败不阻塞文本入站。

### 2.4 MaiBot 消息段映射

WeMai 入站协议以手机端 MaiBot Adapter 为唯一字段基准：`platform=wx`、
`platform_io_scope=wx`、`platform_io_account_id=<当前微信 wxid>`。微信扩展字段
统一使用 `wx_*`，不再向 MaiBot 发送 `wechat_*` 扩展字段。`wx_message_type`
只允许以下 18 个值：`text`、`image`、`emoji`、`voice`、`video`、`file`、
`reply`、`chat_record`、`location`、`contact_card`、`link`、`mini_program`、
`transfer`、`red_packet`、`pat`、`recall`、`video_channel`、`system`。
MaiBot Legacy 不支持的富媒体段继续用可读 `text`/`file` 段承载，但真实类型和
完整结构必须保存在与手机端相同的 `wx_*` 字段中。

`wx_Processor.py::_build_message` 生成 `maim_message` 的 `MessageBase`、`BaseMessageInfo` 和 `Seg`：

| 微信内容 | MaiBot 段 | 处理方式 |
| --- | --- | --- |
| 文本 | `text` | 保留原文，不添加系统前缀 |
| 图片 | `image` | 验证格式后使用 Base64；本地文件无效时才退化为文本占位 |
| 表情包 | `emoji` | 动图/图片有效时使用 Base64，否则为 `[表情]` |
| 语音 | `voice` | 解密/转换为 WAV 或 MP3 Base64；无法解密时为 `[语音消息]` |
| 普通文件 | `file` | 使用字典 `{name, size, url}`；文件未下载或路径不受信任时仍保留名称和大小 |
| @ | `at` | 只提取当前消息的 `atuserlist`，同时传递微信原生 ID、昵称和群名片；不提升引用正文内部的 @ |
| 引用 | `reply` | 保留原消息 ID、发送者和原文；找不到原行时保留“原消息无法访问”提示 |
| 系统消息 | `text` + 系统身份 | 不再添加 `[系统消息]` 前缀 |
| 合并聊天记录 | `text` + 可恢复媒体段 | 展开文本、文件、图片、表情、链接和红包；当前 Legacy 转换器不接受原生 `ForwardNode` |
| 视频/视频号 | `text` | 保存可读标题和链接；当前 MaiBot Legacy 不直接展示视频 |
| 链接/音乐/小程序 | `text` + `additional_config` | 正文保留标题、说明和链接，结构化卡片字段存入 `wechat_app` |
| 位置 | `text` + `additional_config` | 正文保留地点和坐标，结构化字段存入 `wechat_location` |

当前 MaiBot 1.1.3 的 Legacy 转换器接受 `text/image/emoji/voice/file/at/reply/dict`，不接受 `ForwardNode`。因此合并记录必须保持可读文本并附带本地可用媒体，不能伪造 ForwardNode。

### 2.5 并发和可靠投递

Node 层按 `sessionId` 建立队列，同一会话严格串行，不同会话默认最多 8 路并发。每个事件在 Python 回调成功落盘并返回 ACK 后才推进数据库水位；NACK 或超时采用指数退避，避免消息丢失和乱序。

Python 层使用 `inbound` SQLite 可靠队列。队列记录包含稳定消息 ID、会话键、原始事件和尝试次数；每次只取每个会话的队首，最多由 `INBOUND_ROUTER_CONCURRENCY=8` 个任务并行调用 MaiBot。失败消息重试，超过策略后进入 `dead_letters`，可人工重放。消息文件不会在 MaiBot 可能异步读取前立即删除，由周期 GC 清理。

## 3. 出站原理

MaiBot 当前适配的是本地 Legacy WebSocket。`wx_Processor.py` 将 receiver 的 `user_id/group_id` 映射为微信私聊真 ID 或群聊真 ID，再交给 `wx_Listener.py`。

### 3.1 独立窗口

微信主窗口登录后，WeMai 按需在用户列表点击目标微信会话ID，列表不可见时使用搜索兜底。搜索结果不可信时会校验标题和聊天类型，必要时在结果区域滚动后再验证；成功后记录目标与 HWND。微信不会自动刷新已打开独立窗口标题，因此窗口重启后才重新绑定。适配器停止时关闭由适配器打开的独立窗口。

微信 4.1.13+（`wx_Listener_4113.py`，无 UIA 兼容后端）的窗口管理原则（2026-08-30 重设计）：

1. **主窗口只读使用**：机器人对主窗口只做"置前台 + 点击搜索框 + 粘贴 + 双击结果"，绝不 MoveWindow 挪位/改尺寸，绝不定死布局。搜索框/首行结果坐标相对窗口左上角，与窗口尺寸无关，因此主窗口保持用户自己的位置大小也能正常发送。
2. **复用已有同名独立窗口**：屏幕上已存在目标标题的独立窗口（用户手动打开或上次遗留）直接复用，不再"关闭重开"。
3. **闲置换新**：独立窗口闲置超过 `WEMAI_SUB_WINDOW_TTL`（默认 1800 秒）后，下次发送时换新窗口（4.1.13 闲置窗口输入管线会假死的实测对策）。只关机器人自己开的独立窗口。发送阶段失败时 `send()` 内部也会自动换新窗口重试一次。
4. **搜索失败的兜底**：一轮 2 次、共两轮搜索重试（等待 2.2 秒/次），失败后只重新确认主窗口句柄再试，绝不重启主窗口。托盘重启兜底（关窗进托盘 → 重新拉起 → 恢复原位置尺寸）默认禁用，仅当 `WEMAI_ALLOW_MAIN_RESTART=1` 时才可能执行——该动作观感等同微信崩溃重启，2026-08-30 曾因"搜索失败即触发托盘重启"导致用户微信窗口被反复重启（已修复）。
5. 主窗口整体进托盘（可见窗口消失）时，通过重新启动 Weixin.exe 让已登录实例自行恢复主窗口（`_relaunch_and_wait_main`），这是唯一会拉起微信的动作。

### 3.2 文本、图片和文件

文本使用剪贴板粘贴和 UI 提交；图片使用剪贴板或图片预览；文件通过聊天输入框的文件选择流程发送。每个会话的 UI 任务有序，普通文本、图片、文件拥有比音频更高的插队优先级。普通文件默认上限 200 MiB，可信本地 `file://` 交付根目录由 `LOCAL_FILE_DELIVERY_ROOT` 限制。

### 3.3 语音和音乐

**语音引擎（2026-08-30 新增）**：`WEMAI_VOICE_ENGINE` 选择 `native`（默认）或 `voicehost`。`native` 为 Python 直驱实现（sounddevice 把 WAV 播放到 VB-CABLE + 右 Alt 扩展键按住/松开触发微信录音），不依赖 VoiceHost.exe——4.1.13 的窗口类（Qt51514QWindowIcon）会被 VoiceHost 硬编码的 mmui 白名单拒绝，因此 4.1.13 下必须用 native。native 的会话解析优先独立窗口，打不开时回退"主窗口内联选择会话"；右 Alt 在 finally 中必然抬起防止卡录音。MP3 输入经自带 ffmpeg 转码为 WAV；时长超过单条上限直接报错（切片由上游 audio_segments 负责）。

`bin/WeMai.VoiceHost.exe` 是独立语音宿主（`voicehost` 引擎，仅 4.1.9 可用）。Python 把音频送入 VB-CABLE，聚焦正确微信独立窗口，按住右 Alt 录制/发送，播放完成后松开。微信单条语音按 60 秒限制，超过 60 秒由 `audio_segments.py` 按 WAV 采样边界或 MP3 帧边界无损切片后逐段发送。VoiceHost 要求目标独立窗口取得前台焦点后才注入右 Alt；Windows 默认的前台锁定策略会拒绝后台进程抢焦点，已通过将 `HKCU\Control Panel\Desktop\ForegroundLockTimeout` 设为 0 放宽（2026-08-28），删除该值或恢复 0x30d40 会让语音发送重新出现「未取得前台焦点，未注入右 Alt」失败。

以下是语音出站的设计不变量，后续维护不得把它们误判为锁或公平性缺陷：

1. 微信数据库入站和微信 UI 出站是两套独立处理链；入站消息不会与语音出站争抢 `OutboundUIGate`。
2. 全局语音独占只覆盖一个分段的实际录制期：解析并验证目标独立窗口后、右 Alt 按下前取得，右 Alt 松开且确认微信退出录音状态后释放。会话解析、音频检查和分段准备不占用语音门。
3. 文本、图片、文件的优先级高于语音分段。一个语音分段发送完成后必须释放门；已经排队的普通消息可以先快速完成，再开始下一语音分段。这是主动降低普通消息延迟的产品逻辑。
4. `acquire_voice()` 已在等待时，只要当前没有分段处于录制状态，普通发送仍允许从 `acquire_send()` 进入。不要因为存在 voice waiter 就阻塞普通发送，也不要把多段语音扩大成一次连续全局独占。
5. 实际录制期间任何普通 UI 发送都必须等待；不同独立窗口也不能并行激活、粘贴或按键，因为 Windows 只有一个前台焦点和一套全局右 Alt 状态。
6. 每段发送完成后才增加已发送计数。若后续分段失败，`PartialVoiceDeliveryError.retry_safe=False`，不得重放整个原音频，否则会重复已发送分段。
7. 目标 HWND 未取得前台焦点、微信未进入录音状态或录音停止无法确认时必须失败关闭；尤其是无法确认右 Alt 已释放和录音已停止时，应保持全局 UI 独占并要求重启，不能冒险继续发送到其他窗口。

相关回归测试必须同时覆盖：超过 60 秒切片、分段边界普通消息优先、录制期普通消息阻塞、不同会话窗口不会抢焦点、部分分段成功后不可整体重试，以及停止/超时时右 Alt 一定释放。

微信 UI 发送通常无法直接取得平台真实消息 ID，因此不要伪造 `message_id_echo`。若未来能从本地数据库以会话、时间和正文唯一反查，可增加可验证回声；无法唯一匹配时应保持空值。

### 3.4 音乐插件段适配

音乐插件（github.pan-ice.music）为 NapCat/QQ 生态设计，通过 `send.custom` 发两种自定义段。MaiBot 把未知 custom 类型包装成 `{"type": "dict", "data": {"type": <自定义类型>, "data": <内容>}}` 传输，`_process_segments` 的 dict 解包分支对 `voiceurl` 和 `music` 递归处理：

- `voiceurl` 段（`play_mode = "voice"` 时）：`data.url` 是插件本地缓存路径（`cache_napcat_dir` 必须与 `cache_storage_dir` 配成同一个 Windows 正斜杠路径，如 `D:/MaiBot/data/music_cache`，插件用 `PurePosixPath` 拼接）或音乐平台直链。本地路径直接复用 `_send_voice_segment`；http(s) URL 先由 `_download_music_audio` 下载到临时文件（aiohttp，限 `MAX_MEDIA_BYTES`，60 秒超时）再走语音出站，临时文件发送后自动清理。音频格式由既有 MP3/WAV 文件头校验兜底，插件 `voice_source = "local"` 时固定下载 MP3 320kbps，与校验匹配。
- `music` 段（`play_mode = "card"` 时）：`data` 形如 `{"type": "163", "id": "<歌曲ID>"}`。微信 UI 无法发送音乐卡片，`_music_card_text` 将其降级为可点击的网易云歌曲链接文本；QQ 音乐单曲页需要 mid 而非数字 id，故仅回显 id。

注意：网易云 CDN 直链的 `vuutv` 签名与获取接口绑定，标准 Web 接口（`/api/song/enhance/player/url`）返回的直链 GET 会 403，只有插件 eapi 加密接口（`interface.music.163.com/eapi`）返回的直链可下载。`remote` 语音来源模式下 WeMai 收到的 URL 已由插件经 eapi 取得，可直接下载；自行排障时不要用 Web 接口的直链验证下载。


## 4. 监督器和 WebUI

`wemai_supervisor.py` 运行隐藏的 WebUI 监督器，负责启动、停止、重启核心进程、检测 UI/入站/语音宿主心跳，并展示运行时间、日志和候选会话。`config_webui.py` 只使用 Python 标准库，配置保存在 `.env`；WebUI 密码不回显，远程监听必须设置密码。

首次数据库配置可使用 WebUI，也可运行 `local_inbound_setup.py` 交互式填写。凭据只在当前 Windows 用户和当前电脑可用，不要复制 DPAPI 文件到其他电脑。

### 4.1 停止与完全退出

WebUI 的“停止”只设置 `child_stop_requested`，由监督器主循环调用 `stop_core_from_webui()` 停止 `main.py --all`；WebUI 和监督器保持运行，用户可以再次启动。“完全退出”调用 `/api/shutdown`，用于终止整个 WeMai 进程树。

完整退出链路必须保持以下顺序：

1. HTTP 处理线程先返回 `202 Accepted`，再调用 `shutdown_callback`；回调只能设置监督器的 `stop_requested`，不能在请求线程直接执行 `webui.close()`。
2. 监督器主循环观察到退出事件后进入 `finally`，先执行 `stop_child()`，等待核心安全停止；核心负责结束入站、发送任务、语音宿主并关闭由适配器打开的微信独立窗口。
3. 核心退出后执行 `webui.close()`，停止 HTTP 服务并清理登录会话；`wemai_supervisor.py` 返回后，`bootstrap.py` 随之退出。
4. 页面在确认“完全退出”后断开是预期行为。再次运行必须重新双击 `Start-WeMai.vbs`；不要让 bootstrap 自动拉起由用户明确完全退出的实例。

维护时必须分别测试“停止后可再次启动”和“完全退出后端口释放、监督器/核心/Node/语音宿主均不残留”。如果新增托盘、服务或其他启动器，也必须把完整退出意图向上传递，不能只终止核心子进程。

## 5. 目录结构

- `main.py`：组件编排、生命周期和健康检查
- `wx_Processor.py`：MaiBot 协议、入站队列、消息段和出站分发
- `wx_Listener.py`：微信窗口搜索、读屏和 UI 发送
- `local_wechat_listener.py`：Python 与 Node 入站进程桥接
- `local_inbound/`：数据库读取、解密、消息映射、过滤和内置 Node 运行时
- `voice_host_backend.py`、`audio_segments.py`：语音宿主和 60 秒切片
- `config.py`、`config_webui.py`：环境配置和 WebUI
- `data/`：DPAPI 凭据、消息水位和会话状态
- `WeMai媒体/`：入站媒体与发送临时文件，按保留期清理
- `wheelhouse/`：Python 离线 wheel 依赖

## 6. 重要配置

`LOCAL_INBOUND_DISPATCH_WORKERS` 和 `INBOUND_ROUTER_CONCURRENCY` 默认均为 8；它们控制跨会话并发，不改变同会话顺序。`LOCAL_INBOUND_POLL_INTERVAL_MS` 默认 250，文件变更通常会更快触发扫描。`FILE_MAX_BYTES` 默认 209715200。`IMAGE_TEMP_RETENTION_DAYS` 默认 30，`IMAGE_PERSISTED_RETENTION_DAYS` 默认 180。

文本入站使用长期 SQLCipher 连接，并缓存每张消息表的增量查询 statement 与 `Name2Id` 发送者查询。`contact.db` 和 `session.db` 同样使用长期只读连接与缓存 statement，尤其不能在首次遇到每个群时重新打开并解密 `contact.db`。`fs.watch` 能识别 `message_N.db`、`message_N.db-wal` 和 `message_N.db-shm`，命中时仅扫描对应分库；250ms 周期只比较各分库/WAL 的大小和修改时间，发现变化后定向扫描，5 秒低频全量扫描负责最终兜底和结构刷新。不应在没有埋点证据时直接调低 250ms。

4113 兼容后端窗口策略：`WEMAI_SUB_WINDOW_TTL`（独立窗口闲置换新阈值，默认 1800 秒）和 `WEMAI_ALLOW_MAIN_RESTART`（主窗口托盘重启兜底开关，默认关闭）均可用环境变量覆盖。除非明确诊断主窗口输入管线假死，不要开启 `WEMAI_ALLOW_MAIN_RESTART`。

**出站死信自动补发（2026-08-30 新增）**：MaiBot 回复出站最终失败（重试 3 次耗尽）时持久化到 `dead_letters` 表（direction=outbound），核心进程内的 `_outbound_replay_loop` 启动 30 秒后先补一轮、之后每 5 分钟一轮自动补发。时效保护：超过 `WEMAI_OUTBOUND_REPLAY_TTL`（默认 1800 秒）的回复视为过期直接放弃（聊天回复有时效性，过期条目在每轮开始时批量标记，不占用补发名额），防止把陈旧回答补进新对话。语音分段不补发（重放源不安全）。

`收到本地微信消息` 日志中的 `source_lag` 由微信整数秒 `create_time` 计算，天然包含 0-999ms 时间戳量化误差，不能当作纯解密耗时。精确诊断应查看同一行的 `trigger_wait`、`structure`、`query`、`content_parse`、`identity`、`parse_total`、`scan`、`media`、`dispatch_queue`、`node_python` 和 `python_callback`；其中 `query` 包含 SQLCipher 查询/页面解密，`identity` 包含联系人和群成员身份补全，`scan` 是本轮扫描总耗时。

### 6.1 2026-08-01 入站性能优化记录

本次版本已部署并通过真实 `/pm` 私聊、群聊链路测试。改动边界如下：

| 文件 | 改动 | 维护约束 |
| --- | --- | --- |
| `local_inbound/lib/wechat-store.js` | 缓存消息表增量查询、`Name2Id` 发送者查询、`contact.db`/`session.db` 长期 SQLCipher 连接及群昵称查询 | 不要在每条消息或每个新群上重新打开并设密钥 |
| `local_inbound/local-inbound.js` | `fs.watch`、WAL/SHM 和轮询按 `message_N.db` 定向扫描；5 秒全量扫描兜底 | 不要删除全量兜底；新增/替换消息库必须标记结构脏 |
| `local_wechat_listener.py` | 记录扫描触发、等待、SQL 查询、正文解析、身份补全、媒体、Node→Python 等阶段 | `source_lag` 不能单独当作解密耗时 |
| `local_inbound/test/wechat-store-change-detection.test.js` | 验证 DB、WAL、SHM 变化能映射到所属消息库 | 修改文件监听逻辑后必须运行 |

实测结果（本机微信 4.1.9.30，17 个会话、12 张消息表）：消息表 SQLCipher 查询 `0.117-0.361ms`，定向扫描总耗时通常 `1.6-7.9ms`；群身份补全从旧版冷缓存约 `393ms` 降至 `0.069-1.779ms`。热窗微信 UI 文本出站约 `0.16-0.25s`；独立窗口冷启动仍可能约 `1.9-2.4s`，该段属于微信窗口查找/UIA 初始化，不是数据库解密。

排查时按以下顺序判断瓶颈：

1. `trigger_wait` 高：先检查文件事件、WAL 更新和轮询周期。
2. `query` 高：检查 SQLCipher 数据库、磁盘 I/O 或消息表索引；不要先调低轮询。
3. `content_parse` 高：检查 XML/JSON 或媒体正文解析。
4. `identity` 高：检查联系人/群成员缓存是否被频繁清空，禁止每条消息重新打开 `contact.db`。
5. `lookup` 高：检查微信独立窗口冷启动、搜索和 UIA 结构等待。

回滚只针对本次改动文件：停止 WeMai，恢复部署前备份的 `wechat-store.js`、`local-inbound.js`、`local_wechat_listener.py` 和本说明书，再通过 `Start-WeMai.vbs` 启动。不要回滚或删除 `data/` 下的 DPAPI 凭据、水位和状态文件；恢复后应确认 sidecar `ready` 日志、Router 连接和一条授权 `/pm` 测试消息。

修改配置后通过 WebUI 重启核心进程。不要在运行时手工编辑数据库、状态文件或正在发送的媒体。

## 7. 测试和维护要求

提交前至少运行：

```powershell
.\.venv\Scripts\python.exe -m pytest -q
.\local_inbound\runtime\node.exe --test .\local_inbound\test\wechat-store-change-detection.test.js
```

需要覆盖文本、图片、表情、语音、文件、引用、@、系统消息、合并记录、过滤、启动水位、同会话串行和跨会话并发。真实微信测试只使用用户明确提供的私聊或群聊，不发送未授权消息。

更新微信版本时重点检查数据库表结构、密钥格式、图片/语音解密和 UI 控件；更新 MaiBot 时重点检查 Legacy WebSocket、`Seg` 数据结构、文件 URL 读取和 receiver ID。任何协议变化先加离线测试，再做人工链路测试。

## 8. 已知边界

1. 微信视频和视频号目前只能提供可读文本，MaiBot Legacy 不直接查看视频。
2. 合并记录通过展开文本和可恢复媒体适配 Legacy，不保证保留微信原生转发卡片样式。
3. `file://` 文件段是本机同机部署方案，不应暴露给不可信远端 MaiBot。
4. 微信 UI 出站没有稳定的平台消息 ID 回执。
5. 群聊成员真 ID 只有数据库或消息元数据明确提供时才能准确取得；没有真 ID 时使用隔离的临时身份，不自动改写历史 MaiBot 用户。

## 9. WeFlow 源码基线与日期限制

WeMai 的本地数据库读取、消息字段和媒体映射参考并改造自 WeFlow 5.1.0 源码；`local_inbound/lib/weflow510-content.js` 是随包保留的本地实现，不代表运行时仍需安装或启动外部 WeFlow。

当前离线包自带 Node.js、Python 依赖、图片 native addon、FFmpeg 和语音宿主，启动链不读取外部 WeFlow 安装目录或其运行授权状态。对上游 WeFlow 的版本/日期限制（例如 2026-09-01）不能直接推断 WeMai 是否到期；遇到日期相关问题时，先检查本包代码是否出现明确的日期判断，再用本机 `/pm` 私聊和群聊做冒烟测试，并记录结果。

不要为了绕过上游限制直接替换本包的数据库解密、图片 native addon 或 Node 运行时。更换 WeFlow 上游代码时，必须重新核对微信数据库表结构、媒体格式、WeFlow-LICENSE.txt 许可要求和 MaiBot Legacy 消息段兼容性。

## 10. 首次数据库密钥自举

- `bin/wechat_key_helper.exe status` 只枚举微信进程和本地账号目录，不申请读取进程内存权限，也不触发管理员授权。
- 只有用户在 WebUI 点击“自动获取密钥”后才允许使用 UAC；WeMai 主进程保持普通权限。
- 提权助手只使用查询和只读内存权限，禁止注入、写内存、暂停进程或建立常驻服务。
- 结构特征只生成候选，最终密钥必须通过 SQLCipher4 HMAC 和 Node只读查询双重验证。
- 密钥只经本机一次性命名管道返回并通过 DPAPI保存；命令行、临时文件、日志、API响应和页面不得包含密钥。
- 已有有效凭据时禁止运行助手或弹 UAC；失败时保留手工配置入口。

## 11. 2026-08-30 修复与功能扩展记录

### 11.1 出站死信链路修复（wx_Processor.py）

- **created 透传去竞态**：删除 `_replay_orig_created` 实例属性（多行重放时协程并发读会串线），
  改为 `_handle_maibot_response(message, _orig_created)` 参数按行传递；补发失败的新死信
  沿用原始失败时间，TTL（`WEMAI_OUTBOUND_REPLAY_TTL`）判断不再被刷新绕过。
- **retry_safe 持久化**：`_store_dead_letter` 对 `retry_safe=False`（已开始发送、结果未知）的
  异常在 error 列加 `[not-retry-safe]` 前缀；`replay_dead_letters` 读取并跳过这类死信
  （标记 replayed=1 防每轮重复检查），杜绝自动补发造成重复消息。
- **outbound_partial 不再悬挂**：部分投递死信既不重发也不标记的悬挂行为已修复
  （标记 replayed=1）。
- **inbound 重放防重复**：重放前检查原记录是否已 `sent`，已投递则只标记放弃。
- **manual 手动重发**：`dead_letters` 新增 `manual` 列（幂等迁移），WebUI 手动重发置
  `manual=1`，该行不受 TTL 自动放弃影响；重放条件 `manual=1 OR created>=now-TTL`。
- 补发每轮限额 20→50，按 created 升序优先处理；`dead_letters(replayed,manual,created)` 索引；
  GC 改 `_run_blocking` 异步执行。
- 多段消息 partial_delivery 泛化：`seglist` 已有成功段时抛 `PartialDeliveryError`，
  图片/文本/文件与语音同语义，补发跳过。

### 11.2 桥接协议修复（local_wechat_listener.py + local-inbound.js）

- **NACK 不 raise**：单条消息处理失败只 NACK 交回 sidecar 会话级退避重试（1s→30s），
  不再杀掉进程重启（旧行为会导致"重启→水位回退→重投→再重启"的 1 秒循环风暴）。
- **ACK 超时改会话内重试**：waitForAck 30s 超时抛 `InboundRejectedError` 而非 fatal 退出；
  重复投递由 Python 侧按 message_id 幂等吸收。
- **重启退避存活复位**：sidecar 存活满 5 分钟才把退避间隔复位为 1s。
- **心跳 watchdog**：Python 侧记录 `last_heartbeat_at`，main 主循环 60s 无心跳自动
  `inbound_listener.restart()`（内部停止事件与共享 stop_event 隔离，restart 不再 clear 主事件）。
- Node 心跳/WAL：水位落盘 10ms 防抖 + fsync 后再 rename；元数据刷新周期 5000→300000ms；
  media_*.db 长期连接复用；image/file 媒体分支补 try/catch 降级（单条 I/O 错误不再杀进程）。

### 11.3 微信 UI 后端修复（wx_Listener.py + wx_Listener_4113.py）

- **4113 文件对话框安全**：`_wait_file_dialog` 按微信进程 PID 过滤 + 拒绝警示/确认类标题
  （错误/警告/删除等），IDOK 前回读 Edit 内容验证等于期望路径。
- **UIA 串窗防护**：`_activate_session_window` 后激活安全网改为无条件原生快速核对
  （IsWindow + GetWindowText，微秒级），不再被预激活 TTL 跳过。
- **4113 置顶恢复**：`_force_foreground` 拿到前台后立即 NOTOPMOST 撤销，不再永久置顶。
- **4113 多开钉 PID**：主窗口重绑（托盘恢复/重新拉起）用原窗口 PID 过滤。
- **4113 窗口来源跟踪**：`_sessions[name]=(hwnd, opened_by_bot)`，close/TTL 换新只关闭
  机器人打开的窗口，用户手动打开的保留。
- **剪贴板保护**：UIA 自动下载图片路径先暂存剪贴板（文本/文件列表）完成后恢复；
  `_clear_chat_input` 发现用户草稿非空拒绝清空（跳过发送）；4113 SetClipboardData 失败
  释放句柄、GetDIBits 失败拒绝入剪贴板（防全黑图）。

### 11.4 WebUI/安全修复（config_webui.py + wechat_key_bootstrap.py）

- 会话管理：7 天过期 + 定期清理 + 64 上限 + `/logout` + 改密清空 + cookie Max-Age。
- acquire 前置检查：已有有效凭据返回 409，不再反复弹 UAC。
- Content-Length 统一校验（负数拒绝）；`/login` 的 int() 入 try。
- DNS rebinding：无密码时校验 Host 必须为 127.0.0.1/localhost/::1。
- do_GET 异常兜底；supervisor 对 WebUI 启动失败（端口占用）降级为配置模式不崩溃。
- 凭据写锁：手工保存与自动获取串行化；密钥获取 20s watchdog 超时（线程化避免请求线程
  被 UAC 弹窗挂起）；提权 account.id 字符集白名单。
- 登录失败计数 + 60s 锁定；`clearPassword` 显式清除密码开关。

### 11.5 扩展功能

- **出站发送确认**：Node 新增 `query_outgoing_receipt`（查 `IsSend=1 AND create_time>=since`，
  按原生 ID 或显示名匹配）；Python 桥 `request_outgoing_receipt()`（stdout `type:"response"`
  分发）；4113 send 后回读确认（5s 超时=结果未知，绝不重试），日志标注 found/matched。
- **运行时三表**（`wemai_id_map.sqlite3` 内，跨进程 WAL 读写）：
  - `control_commands`：WebUI→核心进程命令队列（backfill/update_filters），核心进程
    `_health_monitor` 每 15s 认领执行，`register_command_handler` 注册。
  - `runtime_events`：核心进程写关键事件（出站失败/sidecar 重启/死信补发失败），
    监督器轮询弹托盘气泡（1 条/分钟节流）。
  - `runtime_status`：核心进程每 30s upsert 指标（router/inbound/dead_letters/media/
    ui_heartbeat_age/node_last_heartbeat_ms/voice_running/uptime/filters），WebUI 读取。
- **健康面板 + 死信管理**（WebUI）：状态卡片（进程/队列/死信/媒体/心跳/语音）、死信列表
  勾选重发/放弃、命令历史。
- **停机消息补拉**：Node `backfill_messages` 按时间窗口重放指定会话历史（复用 deliverEvent
  管线，事件 ACK 不推进水位，`_backfill=true` 标记）；WebUI 表单（会话+小时+条数）经
  control_commands 触发。
- **会话级暂停 + 名单热更新**：`runtime_filters.py` 内存过滤（paused 入站 ACK 丢弃、
  出站投递前拦截）；allow/block 热同步到 Node（`update_filter` 命令）并写 .env 持久化。
- **媒体清理**：Node 入站中间产物（wxgf/png/wav）统一输出到 `WeMai媒体/.inbound/`，
  Python GC 按 24 小时清理。
- **诊断向导**：`/api/diagnose` 一键检查（凭据/数据库密钥/Node+FFmpeg/微信窗口/MaiBot
  连通/媒体目录/语音宿主），失败项附修复提示，不泄露密钥。
- **系统托盘**（`tray.py`，监督器持有）：右键菜单（打开 WebUI/重启核心/完全退出/仅退出
  托盘）+ 关键事件气泡通知。

### 11.6 P2 优化

- main.py 心跳 ISO 时间按秒更新（原每 10ms 时区换算+格式化）。
- `_run_blocking` 兜底轮询改递增间隔（1ms→10ms→100ms），长任务不再空唤醒事件循环数万次。
- `_run_id_map_gc` 同步裁剪内存 `_id_to_name`；头像下载复用 `_AUX_EXECUTOR` 限流。
- 私有属性访问改公开 API（`router_thread_alive()` / `router_connected()`）。
- 媒体下载白名单仅 https；死代码清理（BOOL_KEYS/wechat_pids 等）；FILE_MAX_BYTES 错误
  消息单位修正；dependency_check 改主版本匹配。

### 11.7 测试

新增：`test_dead_letters.py`（TTL 透传/retry_safe/manual/partial/inbound 去重）、
`test_sidecar_requests.py`（响应分发/超时/失败）、`test_runtime_store.py`（三表 CRUD）、
`test_filters.py`（暂停语义）、`test_media_degrade.py`（语音超限降级）。
一键运行：`scripts\run_tests.ps1`（pytest + node --test）。

> 已知遗留：`wx_Listener.py`/`scheduled_tasks.py` 存在历史 lint 债（E402/SIM105 等约 84 项），
> 与本次改动无关，后续可单独清理；`sqlite connect` 复用与 XML 解析器替换因回归风险
> 未纳入本次改动，见 §11.6 记录。
