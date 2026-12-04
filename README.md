# 筑由（YouAbode）AstrBot 插件

通过独立运行的 YouAbode Sidecar 为 AstrBot 提供房屋上下文、状态查询和移动工具。插件全局生效，使用 AstrBot 原生会话标识区分群聊和私聊的请求。

- 发布户型后，机器人在每轮聊天中感知房间、家具、当前位置、活动与作息。当前状态作为临时内容提供给模型。
- 使用精确命令 /状态 直接查询当前位置与活动。Sidecar 正常应答时，该命令消耗 0 Token。
- 机器人可使用 position_move 移动或切换活动。Sidecar 按轮限制成功移动最多 3 次，并按调用标识去重。
- Sidecar 不可达或请求超时时，聊天继续，当前请求不提供移动工具。

先启动 YouAbode Sidecar，启用 cmd 和 move 能力，并在其 WebUI 选模板发布户型。将插件放入 AstrBot 插件目录，配置后从 AstrBot WebUI 加载。运行环境需要安装 httpx，本插件在 AstrBot 4.29.1 上校验。

| 配置键 | 默认值 | 说明 |
| --- | --- | --- |
| enabled | 是 | 启用筑由房屋接入 |
| base_url | 同机回环地址的 18790 端口 | Sidecar 基础地址 |
| api_token | 空 | 填入 Sidecar 的 Bearer 机器凭证 |
| timeout_ms | 500 | 单次 HTTP 请求超时，单位为毫秒，最低为 50 |
| enable_cmd | 是 | 拦截 /状态 并确定性直返 |
| enable_move | 是 | 向模型提供 position_move 工具 |

## 部署与排查

- **插件白名单**。若 AstrBot 宿主的 `cmd_config.json` 启用了 `plugin_set` 插件白名单，必须将 `astrbot_plugin_youabode` 加入其中，或将 `plugin_set` 设为 `["*"]` 以允许所有插件。否则，AstrBot 的 `WakingCheckStage` 会跳过本插件的全部命令和 `on_llm_request` 钩子。
- **唤醒前缀**。宿主启用 `wake_prefix` 时，匹配到的前缀会从 `event.message_str` 中剥离。例如，配置为 `["/"]` 时，`/状态` 在该字段中会变为 `状态`。插件通过 `event.get_messages()` 读取原始消息段，精确匹配 `/状态` 并判定消息形态（`shape`）。
- **官方 QQ Bot 私聊**。`qq_official` 会在私聊消息前自动插入一个合成的 `@qq_official` 消息段。插件判定消息形态时会忽略这个合成段。含图片、引用、语音、文件或视频的消息仍判为 `shape: "other"`，即使其中包含 `/状态`，也会继续交由宿主处理。

本地单测依赖 Python 和 httpx，可执行 python3 -m unittest discover -s tests -v。
