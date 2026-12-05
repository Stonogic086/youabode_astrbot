# 筑由（YouAbode）AstrBot 插件

通过独立运行的 YouAbode Sidecar，为 AstrBot 提供房屋上下文、状态查询、移动工具、睡眠免打扰和房屋控制台。插件在 AstrBot 允许加载它的会话中生效，使用 AstrBot 原生会话标识区分群聊和私聊。

- 发布户型后，机器人在每轮聊天中感知房间、家具、当前位置、活动与作息。当前状态作为临时内容提供给模型。
- 使用精确命令 `/状态` 直接查询当前位置与活动。Sidecar 正常应答时，该命令消耗 0 Token。
- 机器人可使用 `position_move` 移动或切换活动。Sidecar 每轮最多允许成功移动 3 次，并按调用标识去重。
- Sidecar 不可达或请求超时时，聊天继续，当前请求不提供移动工具。

## 安装与设置

先启动 YouAbode Sidecar，用 `--features cmd,move,l2` 启用对应能力。将插件放入 AstrBot 插件目录，配置后从 AstrBot WebUI 加载。插件依赖 `httpx`，已在 AstrBot `v4.29.1` + `qq_official` 上验证。

| 配置键 | 默认值 | 说明 |
| --- | --- | --- |
| enabled | 是 | 启用筑由房屋接入 |
| base_url | 同机回环地址的 18790 端口 | Sidecar 基础地址 |
| api_token | 空 | 填入 Sidecar 的 Bearer 机器凭证 |
| timeout_ms | 500 | 单次 HTTP 请求超时，单位为毫秒，最低为 50 |
| enable_cmd | 是 | 拦截 /状态 并确定性直返 |
| enable_move | 是 | 向模型提供 position_move 工具 |
| `enable_l2` | 是 | 在 `qq_official` 会话启用睡眠代收、唤醒补发和 `/new` 重锚，需 Sidecar 声明 `features.l2` |
| `snapshot_recent_window_hours` | 12 | 近期动态回溯小时数，范围 0–24，设为 0 时关闭近期动态 |
| `snapshot_max_recent_events` | 8 | 每轮最多注入的近期动态条数，范围 0–20，设为 0 时关闭近期动态 |

新版 Sidecar 会在每轮临时上下文中附上近期动态。网页重新发布户型后，已见过旧户型的会话会收到装修变化摘要，默认最多显示 3 轮或 30 分钟，以先到者为准。持续对话会顺延支持延迟进入的作息，直到作息设置的强制进入时间。连接旧版 Sidecar 时，插件会沿用原有的上下文请求格式。

## QQ 睡眠免打扰

- ✅ 在「作息安排」的睡眠时段开启「免打扰」。发给机器人的普通消息会静默代收。自然醒后，机器人尝试把积压合成一轮回复。QQ 拒收或发送结果不明确时，留言留待醒后首条新来信一并处理。
- ✅ 睡眠期间单独发送 `/强制唤醒`，机器人会立即生成一轮回复，有积压时一并处理。聊天沿用 AstrBot 的分段规则。换行是否另发气泡由该会话的「分段回复」设置决定。
- ✅ 使用 AstrBot 的 `/new` 切换对话后，旧对话的待补发留言会撤销，新对话继续使用房屋快照。
- ⚠️ 真机记录覆盖 `qq_official` 私聊。群聊发命令须 `@` 机器人，群聊投递路径已用自动测试验证。`OneBot` 等其他适配器的 L2 未验证。自然醒主动推送走 QQ 主动消息通道。若分段补发中途失败，后续重试时已送达的气泡可能重复。

## 房屋控制台

在 AstrBot WebUI 打开「扩展功能 → 筑由房屋」。首次使用时可选模板并发布户型，之后可直接查看总览、装修和管理作息。侧栏和独立控制台共用 Sidecar 的房屋数据。Sidecar 若设置了 WebUI 口令，打开侧栏后也需要解锁。

侧栏需要支持插件页面的 AstrBot 和带控制台嵌入入口的 Sidecar 构建。若页面提示资源加载失败，先确认 Sidecar 在线并更新到支持嵌入入口的构建。侧栏随 AstrBot WebUI 访问，无需另开 SSH 转发。

## 部署与排查

- **插件白名单**。若 AstrBot 的 `cmd_config.json` 使用 `plugin_set` 限制插件，请把 `astrbot_plugin_youabode` 加入对应白名单。`["*"]` 表示允许所有插件。插件不在生效范围内时，AstrBot 会跳过本插件的事件处理和 `on_llm_request` 发模前钩子，`/状态` 和房屋上下文注入都会失效。
- **唤醒前缀**。`wake_prefix` 匹配到的前缀会从 `event.message_str` 中剥离。配置为 `["/"]` 时，`/状态` 在该字段中会变为 `状态`。`event.get_messages()` 返回的原始消息段保留 `/`，插件据此精确匹配 `/状态` 并判定消息形态（`shape`）。
- **官方 QQ Bot 私聊**。`qq_official` 会在私聊消息前插入合成的 `@qq_official` 段。仅当平台和 `At` 段目标均为 `qq_official` 且消息来自私聊时，插件才在判定 `shape` 时忽略该段。群聊仍校验 `@` 的对象。含图片、引用、语音、文件或视频的消息仍判为 `shape: "other"`，交由宿主处理。

本地单测依赖 Python 和 httpx，可执行 python3 -m unittest discover -s tests -v。
