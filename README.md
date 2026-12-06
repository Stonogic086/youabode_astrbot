<div align="center">

# 筑由 · youabode

<img src="https://raw.githubusercontent.com/Stonogic086/youabode/main/assets/readme/icon.png" alt="筑由 · youabode 图标" width="128" />

**——现成的房屋插件不喜欢？那就自己来设计吧！**

*由你自由筑造，由 ta 自由居住 · `youabode` 取自 `you` + `abode`，意为由你筑造的居所。*

[![License: MIT](https://img.shields.io/badge/License-MIT-orange.svg)](./LICENSE)
[![Node.js](https://img.shields.io/badge/Node.js-22%2B-339933.svg)](https://github.com/Stonogic086/youabode/blob/main/docs/architecture-and-api.md)
[![Adaption Guide](https://img.shields.io/badge/%E9%80%82%E9%85%8D%E6%8C%87%E5%8D%97-ADAPTION__GUIDE-blue.svg)](https://github.com/Stonogic086/youabode/blob/main/ADAPTION_GUIDE.md)

<br />

![筑由 · 房屋总览实况](https://raw.githubusercontent.com/Stonogic086/youabode/main/assets/readme/live-overview.png)

</div>

---

## 安装筑由 AstrBot 插件

插件 `v0.1.0` 兼容 AstrBot `v4.26.1` 起的版本，QQ 私聊完整功能已在 `v4.29.1` 真机验证。插件需要 Node.js `^22.19.0 || >=24.0.0`，AstrBot 官方 Docker 镜像已包含 Node.js。

1. 在 AstrBot 的「扩展功能 → 插件」使用插件仓库地址安装本插件。官方插件市场审核通过后，可在市场搜索「筑由」安装。
2. 从侧栏打开筑由控制台。新版入口是「扩展功能 → 筑由房屋」，旧版入口在「插件页面 → 筑由」。选择户型并发布。

| 配置键 | 默认值 | 说明 |
| --- | --- | --- |
| `base_url` | 空 | 接入已有 Sidecar 时填写 AstrBot 可访问的地址 |
| `api_token` | 空 | 接入已有 Sidecar 时填写访问凭证 |
| `timeout_ms` | 500 | 单次 HTTP 请求超时，单位为毫秒，最低为 50 |
| `snapshot_recent_window_hours` | 12 | 近期动态回溯小时数，范围 0–24，设为 0 时关闭近期动态 |
| `snapshot_max_recent_events` | 8 | 每轮最多注入的近期动态条数，范围 0–20，设为 0 时关闭近期动态 |

插件会使用 Sidecar 已开启的状态查询、自主移动与 L2 能力。可在 AstrBot 的插件管理中启停整个插件。

### QQ 睡眠免打扰

- ✅ 在「作息安排」的睡眠时段开启「免打扰」。发给机器人的普通消息会静默代收。自然醒后，机器人尝试把积压合成一轮回复。QQ 拒收或发送结果不明确时，留言留待醒后首条新来信一并处理。
- ✅ 睡眠期间单独发送 `/强制唤醒`，机器人会立即生成一轮回复，有积压时一并处理。聊天沿用 AstrBot 的分段规则。换行是否另发气泡由该会话的「分段回复」设置决定。
- ✅ 使用 AstrBot 的 `/new` 切换对话后，旧对话的待补发留言会撤销，新对话继续使用房屋快照。
- ⚠️ 真机记录覆盖 `qq_official` 私聊。群聊发命令须 `@` 机器人，群聊投递路径已用自动测试验证。`OneBot` 等其他适配器的 L2 未验证。自然醒主动推送走 QQ 主动消息通道。若分段补发中途失败，后续重试时已送达的气泡可能重复。

### 房屋控制台

从 AstrBot WebUI 侧栏打开筑由控制台。首次使用时可选模板并发布户型，之后可直接查看总览、装修和管理作息。侧栏和独立控制台共用 Sidecar 的房屋数据。Sidecar 若设置了 WebUI 口令，打开侧栏后也需要解锁。

侧栏需要支持插件页面的 AstrBot 和带控制台嵌入入口的 Sidecar 构建。若页面提示资源加载失败，先确认 Sidecar 在线并更新到支持嵌入入口的构建。侧栏随 AstrBot WebUI 访问，无需另开 SSH 转发。

### 部署与排查

- 使用 `plugin_set` 白名单时，将 `astrbot_plugin_youabode` 加入对应配置。`["*"]` 表示允许所有插件。
- 插件从原始消息段识别 `/状态` 与 `/强制唤醒`，与 AstrBot 的 `/` 唤醒前缀兼容。查询状态会直接返回房屋状态，不调用模型。
- Sidecar 暂时不可达时，普通聊天可以继续。若在 Sidecar 上配置了 WebUI 口令，侧栏也需解锁。

本地验证可安装 `requirements.txt` 中的依赖并执行 `python3 -m unittest discover -s tests -v`。

---

## 为什么你会想立刻给 ta 建一座小家？

- **大肥鱼的家，由你一笔一划亲手设计**
  灵感来自《图纸没问题》，打开浏览器就能自由画墙、开窗、刷漆、摆家具；不想从零画也没关系，内置默认户型模板，一键即可套用。
- **无论什么样的设计，ta 都能真正「看见」**
  内置纯程序空间解析引擎，自动把户型布局、采光通风和家具细节转为对话上下文，**不额外调大模型、不花额外 Token**。你添的椅子、刷的墙漆、少开的窗，ta 聊天时都能准确感知到。
- **为 ta 设定 24 小时作息，让 ta 真正地「住进去」**
  自由规划起床、吃饭、工作、休息与睡眠时段，指定每个时段的房间和位置，ta 会跟着真实时间在屋里自动切换状态。

---

## 功能一览

筑由以独立服务、接口和适配文档接入不同平台。**AstrBot `v4.29.1` + `qq_official`** 已通过独立 Star 插件实测房屋感知、状态查询、自主移动和 L2 睡眠闭环。房屋总览、装修和作息可从 AstrBot 的「扩展功能 → 筑由房屋」打开。安装入口和各平台验证范围见[适配情况](https://github.com/Stonogic086/youabode/blob/main/docs/adaption-status.md)。

所以我提供了分层适配＋提供提示词交给AI一键解决的方案。按不同机器人平台目前的接入深度，你可以体验到下面三个层次的能力：

### 一、绝大多数平台，做点小适配就能体验到

#### 1. 打开网页就能看见，ta 此刻在屋子哪一角
首页的**房屋总览**实时展示全屋布局、ta 当前所在位置与正在做的事。右侧卡片按时间线记录近期动态，点击地图上 ta 的头像即可随时更换头像和昵称。

#### 2. 从毛坯墙到阳台躺椅，连厕所墙漆都能刷成纯金
在「装修编辑」画布里，画墙、开门窗、换地板墙漆，摆上各种常见家具就能解决。编辑器自带网格吸附、户型合理性检查，以及 JSON 与高清平面图导出。

![筑由 · 房屋编辑器与家具图鉴](https://raw.githubusercontent.com/Stonogic086/youabode/main/assets/readme/editor.png)

#### 3. 自由安排 24 小时作息，ta 也有自己的早晚与午休
在「作息安排」里，你可以像排课表一样增删全天时段，为每个时段设定活动内容、目标房间和具体位置。你还可以在备注中写下具体的活动细节：午饭吃什么、工作做哪些，都由你来定。

![筑由 · 24 小时作息安排](https://raw.githubusercontent.com/Stonogic086/youabode/main/assets/readme/schedule.png)

#### 4. 连「卧室没窗」和「厕所纯金墙」都能准确感知
不用写提示词，也不用花额外大模型费用。点击「发布并应用」后，程序会自动分析房间大小、采光通风和家具布置，把最新屋况注入对话：

![筑由 · 纯程序房屋总览文案预览](https://raw.githubusercontent.com/Stonogic086/youabode/main/assets/readme/bake-preview.png)

比如故意把卧室墙刷得破破烂烂还不留窗户，ta 聊天时就会直接吐槽：

> **你**：你进卧室看看 @肥鱼
>
> **肥鱼**：本鱼看了……床是挺软的，衣柜书桌也齐呀
>
> **肥鱼**：可这墙怎么像被炮轰过一样破破烂烂的，还没窗户！这是给本鱼住还是给本鱼避难呀

#### 5. 导出平面图进行分享，或直接给 ta 看
支持随时在网页端导出最新渲染的高清平面图，分享给你的朋友，或让 ta 评论你的设计。

#### 6. 刚改完装修、近期干了什么，下一轮聊天 ta 就能发现
每次重新装修并点击「发布并应用」，程序会自动比对新旧户型，把改动摘要（在持续对话期保留数轮提醒）与近期时间窗内的动态一并传给 ta；热聊期间还会自动延后作息切换，不会聊到一半突然切状态。

> **重新装修应用后，AI 下一轮会自动收到：**
> `你的房屋被重新装修了：客厅移走了茶几；卧室移走了书桌；餐桌和6把餐椅搬到了餐厅；阳台新增落地晾衣架；阳台新增阳台躺椅`

---

### 二、部分平台还可兼容

#### 7. 卧室太闷？ta 会自己换去客厅吹穿堂风
开启自主移动后，ta 不必死守作息表——聊着聊着觉得屋里闷，可以自己调用 `position_move` 换房间、换位置和手头的事，网页地图上的图标也会同步移动：

> **你**：在做些啥呢？
>
> **肥鱼**：刚在卧室睡了会儿午觉，起来就窝到书桌前对着电脑了
>
> **肥鱼**：卧室没窗户，闷闷的，咱这尾巴都晒不到太阳……有点犯困呢
>
> **肥鱼**：主人这会儿忙不忙呀？要不咱把电脑搬到客厅去，那边有穿堂风
>
> **你**：那你去客厅工作吧
>
> **肥鱼**：搬过来啦～客厅果然透气，两边的风一吹，尾巴都舒展开了
>
> **肥鱼**：咱就挨着茶几干活，旁边书架正好靠着，舒服多了呢

*对应顶部总览图右侧动态栏的 `14:05 · [移动] 客厅 · 茶几 · 工作`。*

#### 8. 发一条 `/状态` 随时查位置，不吵醒 ta，也不花 Token
发送 `/状态`，程序会直接返回 ta 当前的活动与所在房间——不调用大模型、零 Token 消耗，也不会打断睡眠：

> **你**：@肥鱼 /状态
>
> **肥鱼**：
> 正在睡觉
> 位置：卧室

---

### 三、接入 L2 后，睡觉时能代收留言

- **睡眠免打扰与醒后补发**：睡眠时段内收到的消息会先暂存，不会深夜秒回；等 ta 醒来后再一并查看并回复。
- **有急事可用 `/强制唤醒`**：在 AstrBot 里单独发送这条命令，ta 会立即生成一轮回复，并处理该会话的待补发留言。
- **开启新对话后保留房屋感知**：用 AstrBot 的 `/new` 切换对话后，旧会话的待补发留言会撤销，新对话继续获得当前户型与位置。

其他宿主可接入[可选 L2 HTTP 协议](https://github.com/Stonogic086/youabode/blob/main/docs/house-v1-l2.md)或使用同仓 ESM 内核。

---

## 安装与适配指南

### 给不想碰代码的小白：交给 AI 助手一键搞定

将下面这段话复制粘贴给 AI：

```text
请帮我把开源项目「筑由（youabode）」接入到我当前的机器人项目里。

仓库地址：https://github.com/Stonogic086/youabode
（如果仓库的 GitHub Releases 里有现成的 youabode .tgz 压缩包，优先直接下载解压运行，只需要 Node.js 22+；如果还没有 Release，就帮我克隆仓库并按说明构建 Sidecar。）

请务必严格按照仓库根目录的 ADAPTION_GUIDE.md 执行，遵守以下要求：
1. 动手前先只读检查我的机器人项目，告诉我能支持哪些功能、哪些做不到，不要瞎猜 API，也不要改坏我原有的聊天功能；
2. 如果我的项目是 DSH 系的桥接插件（如 dsh-im），想支持 /状态 命令需要改桥接代码时，必须先问我同不同意；非 DSH 平台不要改动宿主核心源码；
3. 把筑由的数据目录放到代码仓库外面（例如 ~/.youabode/data），帮我生成一个独立的访问令牌，不要把密钥写进公开文件或日志里；
4. 每完成一步就帮我测一下通不通，全部搞定后告诉我怎么打开浏览器（默认 http://127.0.0.1:18790/）装修房子、以及以后怎么一键关闭或回退。
```

操作步骤：
1. 用任意能读写本地项目的 AI 编程助手打开你的机器人项目文件夹，例如 Cursor、Claude Code、Codex、Antigravity 或 DeepSeek Harness；
2. 把上面整段提示词发给 AI，按它的确认提示完成安装与校验；
3. 装好后在浏览器打开 `http://127.0.0.1:18790/`，选一套默认户型点击「发布并应用」即可开始使用。

> 想了解 AI 助手的具体适配流程，可查阅 [ADAPTION_GUIDE.md](https://github.com/Stonogic086/youabode/blob/main/ADAPTION_GUIDE.md)。

---

懂行的大佬与插件作者想做深度适配或二次改造，欢迎阅读 [架构与接口切面文档](https://github.com/Stonogic086/youabode/blob/main/docs/architecture-and-api.md)。

各平台的能力清单与验证范围见[适配情况文档](https://github.com/Stonogic086/youabode/blob/main/docs/adaption-status.md)。
对适配问题，无论您是有建议、疑惑还是明确的方案，都可以直接提交 [Issue](https://github.com/Stonogic086/youabode/issues)！

---

## 开源协议

本项目基于 **[MIT License](./LICENSE)** 开源。

Copyright (c) 2026 **Stonogic086**
