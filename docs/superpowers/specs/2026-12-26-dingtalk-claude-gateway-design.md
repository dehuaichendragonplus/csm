# 独立解耦的钉钉 Claude Agent 网关助手设计方案

**日期**：2026-12-26  
**状态**：待评审  
**归属目录**：`assistant/gateway/`（核心完全独立，可随时整目录拆出单独运行）+ `assistant/dashboard/`（可选薄挂载面板）

---

## 1. 背景与目标

用户希望在钉钉助手中增加一个**「Claude Agent 双向网关」**：在钉钉里新建一个专用群，在群里发消息即可联动本机 Claude 处理任务或讨论；Claude 执行完成、遇到问题/需要确认或产生进展时，也能直接发回群里继续讨论。

### 明确约束与原则

1. **零 CSM 耦合、随时可拆出**：核心包 `assistant/gateway/` **不得** import CSM 的 Node/Electron 层、表格同步层或 `assistant/dashboard/` 内的任何模块；只依赖 Python 3.10+ 标准库、本机 `dws` CLI 和 `claude` CLI。将 `assistant/gateway/` 整目录复制到任意机器即可通过 `python3 -m gateway` 独立运行。
2. **零开放平台审批、立即可用**：不强依赖创建企业内部应用机器人与管理员审批；默认采用 **「专用群增量轮询收消息（绕开 `listen-im` 的 self-loop 过滤）+ 群自定义 Webhook 机器人发反馈」**。同时抽象 Transport 接口，未来如需升级为企业内部应用 `STREAM` 机器人，只需替换收发适配器。
3. **人机身份分离、防死循环**：优先通过群自定义 Webhook 机器人回发 Claude 消息（天然区分「我」与「Claude」）；若未配置 Webhook，降级为 `dws chat +messages-send --as user` 并严格记录已发 `message_id` / 指纹以过滤自回环。
4. **安全与默认收紧**：默认发送者白名单仅限本机 `dws auth status` 返回的本人身份；支持显式配置额外白名单成员。Webhook token 与加签密钥绝不回显到 API、日志或群消息中。

### 非目标（本期不做）

- 不创建或发布钉钉开放平台企业内部应用（仅预留 `StreamBotTransport` 抽象接口）。
- 不接入 CSM 的 Google Drive / 配置表 / `filelist.json` 任何逻辑。
- 不自动对群内历史旧消息批量重放（首次绑定专用群时，默认以当前最新消息/当前时间为游标起点）。
- 不绕过 Claude 权限护栏（默认按配置决定只读/可编辑工具集与工作目录边界）。

---

## 2. 架构与目录结构

```text
assistant/
├── gateway/                       # 【完全独立】可整目录拆出的纯标准库 Python 包
│   ├── __init__.py
│   ├── __main__.py                # 独立运行入口：python3 -m gateway --data <dir>
│   ├── compat.py                  # 自包含跨平台辅助（CLI 查找、UTF-8 subprocess、环境变量清理、原子 JSON 写入）
│   ├── config.py                  # 独立配置读写、默认值与敏感字段脱敏
│   ├── store.py                   # 持久化：游标、seen_ids、会话状态、msg_id ↔ session/task 映射、运行日志
│   ├── transport.py               # 收发抽象层：DwsGroupPollInbound、WebhookOutbound（含加签）、DwsUserOutbound、StreamBot 预留
│   ├── executor.py                # Claude CLI 执行器（多轮 --resume、后台任务、超时/取消、env 脱敏）
│   ├── router.py                  # 指令解析（/help /status /new /cwd /model /stop /tasks /task）与引用续聊路由
│   ├── formatter.py               # Markdown 分片（适配钉钉自定义机器人长度限制、保护代码块、20条/分节流）
│   └── service.py                 # GatewayService 主循环：轮询 → 校验 → 路由 → 执行 → 回传（可独立运行或被宿主挂载）
└── dashboard/                     # 【可选薄挂载】不反向污染 gateway/
    ├── gateway_bridge.py          # 薄适配：将 GatewayService 挂载进 dashboard 进程，管理启停与脱敏 API；不改 gateway 核心
    ├── gateway.js                 # 控制台侧栏「AI 网关」设置与实时日志面板
    ├── server.py                  # 仅新增 /api/gateway/* 轻量路由与启动挂载
    └── index.html                 # 仅新增侧栏入口与 <section id="view-gateway">
```

**依赖方向（严格单向）**：
- `assistant/gateway/*` → **只依赖 Python 标准库**（+ 运行时调用外部 `dws` / `claude` CLI）。
- `assistant/dashboard/gateway_bridge.py` → 依赖 `assistant/gateway`（挂载、启停、可选注入 `task_hook`）。
- 拆出独立使用时：直接复制 `assistant/gateway/` 即可，`python3 -m gateway --data ~/.dingtalk-claude-gateway` 零改动运行。

---

## 3. 数据目录与配置（独立自包含）

数据目录优先级：
1. `--data <path>` 或环境变量 `DINGTALK_GATEWAY_DATA`；
2. 若在 `assistant/` 宿主内挂载且未单独指定，使用 `<assistant_data_dir>/gateway/`；
3. 独立运行兜底：`~/.dingtalk-claude-gateway/`。

### 3.1 `config.json`

```json
{
  "enabled": false,
  "group_id": "",
  "group_name": "",
  "poll_interval_sec": 4,
  "sender_mode": "webhook",
  "webhook_url": "",
  "webhook_secret": "",
  "webhook_keyword": "",
  "allowed_sender_ids": [],
  "allowed_sender_names": [],
  "allow_self": true,
  "default_cwd": "",
  "default_model": "sonnet",
  "task_model": "opus",
  "chat_tools": "readonly",
  "task_tools": "edit",
  "permission_mode": "acceptEdits",
  "max_concurrent_tasks": 1,
  "chat_timeout_sec": 300,
  "task_timeout_sec": 1200,
  "require_prefix": "",
  "reply_with_prefix": true,
  "max_msg_bytes": 18000,
  "rate_limit_per_min": 18,
  "dws_bin": "",
  "claude_bin": ""
}
```

关键字段说明：
- `sender_mode`: `"webhook"`（推荐，使用群自定义机器人发消息，支持完整 Webhook URL 或 `token`）或 `"dws_user"`（降级用当前登录用户身份发消息，依赖 `sent_ids` 去重防自回环）。
- `webhook_secret`: 可选，钉钉自定义机器人「加签」密钥（`SEC...`），按官方文档用 HMAC-SHA256 + Base64 计算 `timestamp` & `sign` 拼入请求 URL。
- `webhook_keyword`: 可选，如果机器人安全设置选了「自定义关键词」，自动确保每条发出消息（包括分片）包含该关键词。
- `allowed_sender_ids`: 额外允许触发网关的 `openDingTalkId` / `userId` 白名单；`allow_self=true` 时自动把本机 `dws auth status` 的当前用户纳入白名单。
- `require_prefix`: 可选触发前缀（例如空字符串 = 群内白名单成员每条消息都触发；设成 `"/"` 或 `"@ai"` 则只有带前缀的消息触发，适合未来拉入其他同事讨论的群）。
- `chat_tools`: `"readonly"`（默认，仅允许 Read/Grep/Glob/LS 及只读 git 命令）或 `"none"`（纯对话无工具）或 `"edit"`。
- `task_tools`: `"edit"`（显式 `/task` 时允许在 `default_cwd` 内读写和跑命令）或 `"readonly"`。
- 脱敏规则：任何 HTTP API 或日志输出中，`webhook_url`（保留主机与掩码 token）、`webhook_secret` 一律脱敏显示（`has_webhook_secret: bool`）。

### 3.2 `state.json` & `history.jsonl`

- `state.json`（原子写入）：
  - `cursor_ts` / `cursor_time`：上次轮询到的最新消息时间。
  - `seen_ids`：已处理消息 ID 集合（滑动窗口保留最近 2000 条）。
  - `sent_ids` / `sent_fingerprints`：网关自身发出的消息 ID 与 `(norm_text_hash, ts)` 短期指纹（防 `dws_user` 模式与延迟轮询自回环）。
  - `active_session`：当前群默认对话的 Claude `session_id`、`cwd`、`model`、`updated_at`。
  - `tasks`：进行中与最近 100 条后台任务记录（`id` / `title` / `status` / `cwd` / `model` / `session_id` / `prompt` / `result_summary` / `cost_usd` / `started_at` / `finished_at` / `error` / `questions`）。
  - `msg_map`：最近 1000 条消息关联（`short_tag` 如 `gw-a1b2` 和/或 `message_id` → `{kind: "chat"|"task", id, session_id, cwd}`），支持通过引用消息或带 `#gw-xxxx` 精准续聊/追问。
  - `owner`：缓存的本机 `dws auth status`（`user_id`、`user_name`、`corp_id`）。
- `history.jsonl`：收发事件与任务状态审计流水（仅记摘要与元数据，不记密钥）。

---

## 4. 收发层设计（Transport）

### 4.1 入站：`DwsGroupPollInbound`
- 每次轮询调用：
  ```text
  dws chat +chat-messages --group <group_id> --limit 30 --no-reactions -f json
  ```
- **防首次重放**：服务启动且 `cursor_ts` 为空时，拉取一次最新消息仅用于初始化 `seen_ids` 与 `cursor_ts`，**不触发**历史消息处理。
- **增量解析**：兼容 `dws` 常见返回字段（`messages[]` 或 `data.messages[]`；字段兼容 `messageId`/`openMessageId`、`senderId`/`senderOpenDingTalkId`、`sender`、`text`/`content`、`createTime`/`eventTime`、`quotedMessage`/`referenceMessage`）。
- **过滤链（按序）**：
  1. `message_id` 在 `seen_ids` 或 `sent_ids` 中 → 跳过；
  2. Webhook 机器人自己发出的消息（匹配 `sender` 为机器人、或正文含网关固定角标/匹配近期 `sent_fingerprints`）→ 跳过；
  3. 仅表情/系统通知/空正文 → 跳过；
  4. 白名单校验：不在 `allowed_sender_ids` / `allowed_sender_names` 且非 `allow_self` 本人 → 记录为 `ignored_unauthorized` 并跳过；
  5. 前缀校验（若配置了 `require_prefix`）→ 不匹配则跳过。
- **退避策略**：单次 `dws` 调用失败时按 `4s → 10s → 30s → 60s` 指数退避，恢复后立即回归 `poll_interval_sec`；不会因网络抖动刷屏或崩溃。

### 4.2 出站：`WebhookOutbound`（主）& `DwsUserOutbound`（备）
- **`WebhookOutbound`**：
  - 使用标准库 `urllib.request` 直接 POST 钉钉自定义机器人 Webhook（支持填完整 URL 或纯 `access_token` 拼接 `https://oapi.dingtalk.com/robot/send?access_token=...`）。
  - 配置了 `webhook_secret` 时自动生成 HMAC-SHA256 签名（`timestamp` 毫秒 + `sign` URL-encoded Base64）。
  - 发送 `msgtype: "markdown"`（自动带 `title` 与 `text`）；若 `webhook_keyword` 非空且正文未含该词，自动前置/附加关键词。
  - **限流队列**：钉钉自定义机器人官方限频 20 条/分钟；内置令牌桶（默认 18 条/分钟）与发送队列，保证分片消息按序发送、不触发 `errcode: 660026` 限流。
  - 返回 `errcode == 0` 视为成功；失败记入日志与 `last_error`。
- **`DwsUserOutbound`**（未配 Webhook 或显式选择时）：
  - 调用 `dws chat +messages-send --as user --group <group_id> --markdown <text>`，若需引用则用 `+messages-reply`。
  - 记录返回的 `messageId` 至 `sent_ids` 与正文指纹至 `sent_fingerprints`，彻底杜绝自回环。
- **预留 `StreamBotTransport`**：定义统一的 `InboundTransport.poll()` / `OutboundTransport.send()` 协议，未来新增企业内部应用机器人时无需修改 `router.py` / `executor.py` / `service.py`。

---

## 5. 路由、会话与 Claude 执行联动

### 5.1 快捷指令（`router.py`）

| 指令 | 行为 |
|---|---|
| `/help` | 返回全部指令与当前模式说明 |
| `/status` | 返回网关状态、当前工作目录 `cwd`、模型、活跃对话会话、运行中任务与近期完成数 |
| `/new`（或 `/reset`） | 清空群当前默认对话 `session_id`，下次发消息开启全新多轮会话 |
| `/cwd` / `/cwd <路径>` | 查看或切换默认工作目录（校验目录存在） |
| `/model` / `/model <名称>` | 查看或切换默认对话/任务模型（如 `sonnet` / `opus` / `haiku`） |
| `/tasks` | 列出运行中与最近 5 条任务（带短 ID，如 `gw-a1b2`） |
| `/stop [短ID]` | 终止指定运行中任务（省略时终止最近/唯一运行中任务） |
| `/task <内容>` | 显式派发后台任务（使用 `task_tools` 与 `task_model`，完成后自动把摘要/改动/疑问发回群） |

### 5.2 普通消息与引用续聊路由

1. **命中引用或显式任务标签（`#gw-xxxx`）**：
   - 在 `msg_map` 找到对应 `task_id` / `session_id`：
     - 若是已结束或等待确认（`need_info` / `done` / `error`）的任务 → 复用该任务的 `session_id` 与 `cwd` **继续执行新一轮**，完成后继续回群讨论；
     - 若是运行中的任务 → 提示「该任务正在执行中，可等本轮完成或发 `/stop gw-xxxx`」，并记录补充说明，本轮结束后可一键/自动续接；
     - 若是历史对话消息 → 使用其 `session_id` 续聊。
2. **普通消息（无指令、无引用）**：
   - 若群有 `active_session`，使用 `claude -p <msg> --resume <session_id> --output-format json` **多轮连续对话**；
   - 否则开启新会话并把返回的 `session_id` 存为 `active_session`。
3. **可选宿主钩子（`task_hook`）**：
   - `GatewayService` 构造函数接受可选回调 `task_hook(text, ctx)`；独立运行时为 `None`（100% 走内置 `executor.py`）。
   - 挂载在 `assistant/dashboard/` 时，用户可按需开启「`/task` 联动现有 `autorun` 队列」，仅在 `gateway_bridge.py` 中注入薄适配器，不让 `gateway/` 感知 `autorun`。

### 5.3 执行反馈闭环（Claude → 群）

- 收到耗时请求或 `/task` 时，先发一条轻量回执（例如：`已接单 #gw-a1b2 · 目录：... · 模型：...`），让用户在手机上立刻知道已收到。
- 执行完成：回传简洁 Markdown 摘要（结果、关键改动/结论、消耗与耗时、后续提示「直接引用或带 `#gw-a1b2` 回复即可继续讨论」）。
- 执行需确认 / 有疑问：将 Claude 提问清晰列出并标注 `#gw-a1b2`，用户回群即可继续下一轮。
- 超时 / 报错 / 未登录 `claude` CLI：回传可读错误原因（绝不包含敏感环境变量或密钥）。
- 提供公共方法 `service.push(title, markdown, tag=None, meta=None)`，任何外部进程/脚本也可以把 Claude 的完成或异常消息主动推进这个群并建立 `msg_map` 以便在群里继续讨论。

### 5.4 Claude CLI 调用安全（`executor.py`）

- 继承过滤后的环境：剥离 `CLAUDE*`、`AI_AGENT`、`__CFBundleIdentifier` 及已知敏感凭证环境变量（Jira / Jenkins / Webhook secret）。
- 强制 UTF-8（Windows 兼容 `PYTHONUTF8=1`、`errors="replace"`、`.cmd` 包装）。
- 进程组管理：支持 `/stop` 干净终止整个子进程树（macOS `SIGTERM` → `SIGKILL`，Windows `taskkill /T /F`）。
- 独立并发锁：同一时间默认最多 `max_concurrent_tasks` 个后台任务（默认 1，避免并发写坏同一目录）；纯对话独立排队避免同一 `session_id` 并发冲突。

---

## 6. 控制台薄挂载（`assistant/dashboard/`）

为了方便直接在 CSM 的钉钉助手窗口里使用，同时不产生任何反向依赖：

- **`assistant/dashboard/gateway_bridge.py`**：
  - 懒初始化并托管 `GatewayService` 单例（数据目录默认 `<DATA_DIR>/gateway`）。
  - 暴露只读脱敏配置、保存配置、测试 Webhook 连通性、列出可选钉钉群（调 `dws chat +chat-list --types group`）、启动/停止、清空当前会话、查看运行日志与任务列表、手动发一条测试/通知消息。
- **`server.py` 轻量路由**：
  - `GET /gateway.js`
  - `GET /api/gateway/status`（状态 + 脱敏配置 + 活跃会话 + 任务 + 近期历史）
  - `GET /api/gateway/groups`（拉取当前账号加入的群，供下拉选择绑定）
  - `POST /api/gateway/config`（保存配置；秘密字段留空表示保持原值不覆盖）
  - `POST /api/gateway/toggle`（启动 / 停止网关）
  - `POST /api/gateway/test-webhook`（发送一条测试消息验证群机器人）
  - `POST /api/gateway/send`（手动向网关群发消息）
  - `POST /api/gateway/reset-session`（重置当前会话）
- **`index.html` + `gateway.js`**：
  - 侧栏新增「AI 网关」入口，展示运行状态角标。
  - 配置页支持：一键选择目标群、填写 Webhook URL / 加签密钥 / 安全关键词（均做掩码输入）、选择默认工作目录 / 模型 / 触发前缀、管理白名单、一键测试机器人、开关启停。
  - 实时区域展示：当前会话、任务列表、最近收发与执行日志。

---

## 7. 独立运行方式（拆出验证标准）

不依赖 CSM、不启动 `server.py` 时：

```bash
python3 -m gateway --data ~/.dingtalk-claude-gateway --init   # 生成示例 config.json
python3 -m gateway --data ~/.dingtalk-claude-gateway          # 前台运行网关守护进程
```

只要机器上装有 Python 3.10+、`dws`（已登录）和 `claude`（已登录），整套网关即可独立工作。

---

## 8. 测试策略（纯本地单元测试，零线上副作用）

在 `assistant/tests/test_gateway.py` 中用 fake transport / fake runner 覆盖：
1. **零 CSM 耦合验证**：确认 `assistant/gateway/` 下所有模块不 import `server`、`autorun`、`agent`、`platform_compat` 或任何 CSM Node/JS 模块。
2. **Webhook 加签与关键词**：HMAC-SHA256 签名格式正确、自定义关键词自动补齐、限流令牌桶节流、超长 Markdown 分片不断开代码块。
3. **轮询与防重/防自回环**：首次启动只建游标不重放历史消息；`seen_ids` 去重；`sent_ids` 与 `sent_fingerprints` 过滤自发消息；未授权发送者被拒绝；`require_prefix` 过滤。
4. **指令与引用续聊路由**：`/help`、`/status`、`/new`、`/cwd`、`/model`、`/tasks`、`/stop`、`/task`；引用消息 / `#gw-xxxx` 正确续接对应 `session_id` 或任务。
5. **脱敏与配置合并**：API 返回不包含明文 `webhook_secret` 与完整 `webhook_url` token；更新其他配置时留空秘密字段不清空旧值。
6. **独立 CLI 入口**：`--init` 创建默认配置，`--data` 隔离目录生效。
7. **`gateway_bridge.py` 集成检查**：与 `server.py` 路由正常衔接、不污染 `gateway/` 核心。
