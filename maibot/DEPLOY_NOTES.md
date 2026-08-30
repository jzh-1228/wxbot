# maibot/ — MaiBot v1.2.3 部署源码说明

本目录是 [MaiBot](https://github.com/MaiM-with-u/MaiMBot) v1.2.3 的**完整部署源码副本**（上游开源项目，官方 README 见 [README.md](README.md)），即本仓库 WeMai 适配器所连接的"大脑"。WeMai 负责微信消息的收发，MaiBot 负责对话决策、人格、记忆与插件。

## 与 WeMai 的连接关系

```
微信 ⇄ WeMai(本仓库根目录) ⇄ WebSocket(8000/ws) ⇄ maibot/(本目录, bot.py)
```

- 启动：`python bot.py`（本目录），WebSocket 监听 8000，WebUI 8001
- 入站：WeMai 把微信消息经 WS 转成 MaiBot 会话消息
- 出站：MaiBot 决策回复后经 WS 发回 WeMai，由适配器写入微信

## 本副本相对上游的本地改动

| 文件 | 改动 |
|---|---|
| `src/chat/replyer/maisaka_generator_base.py` | 时间注入追加中文星期（`当前时间：… 星期日`），避免推理模型心算日期出错 |
| `src/maisaka/chat_loop_service.py` | 同上，另一处时间提示消息 |
| `config/bot_config.toml` | 人格（橘子/医保行业人设）、说话风格含"讲故事完整讲述+禁老梗+优先语音"例外规则 |
| `plugins/xuqian13_tts-voice-plugin/plugin.py` | LLM 润色结果剥离 `<think>` 区块，防止推理内容念进语音/发给用户 |

## 本地完整镜像与 git 忽略

本地工作区是 `D:\MaiBot` 的**完整镜像**（含运行数据与依赖），但以下内容被 git 忽略（根 `.gitignore` + 本目录上游 `.gitignore` 双层防护），不推送到远程：

- `config/model_config.toml`（大模型 Key）、`plugins/*/config.toml`（TTS Key）
- `data/`（聊天记忆数据库）、`logs/`、`.venv/`（807MB）、`node_modules/`、`__pycache__/`

克隆本仓库后运行前，需自行补齐上述配置与运行数据。

## 本副本未包含（随本地部署存在，不入库）

- `config/model_config.toml` —— **含大模型 API Key**，需自行配置
- `plugins/*/config.toml` —— 插件运行配置（TTS 插件的 MiniMax Key 也在这里），首启自动生成默认配置
- `data/` —— 运行数据库（聊天记忆、好感度、表情包缓存等）
- `logs/`、`.venv/`（Python 3.12 虚拟环境）

克隆后运行：`python -m venv .venv && .venv/Scripts/pip install -e . && python bot.py`（依赖见 `pyproject.toml`），并在 `config/` 下按官方文档配置 `model_config.toml`。
