# GM 正式服资源审核功能设计方案

**日期**：2026-12-26  
**状态**：待评审  
**归属模块**：`assistant/dashboard/`（SyncManager / CSM 内置钉钉私人助手看板）

---

## 1. 背景与目标

用户需要在 CSM 内置的钉钉私人助手看板中增加 **GM 正式服的动态资源发布审核功能**（对应 `gm-prod` MCP 的「⑨ 动态资源发布」能力），并满足：

- **按项目划分**：沿用看板顶部项目筛选，明确将 GM 正式服项目（`app`）映射到 CSM 项目（`projects.json`），未映射项目也能完整可见。
- **B — 查看与审核操作**：查看提审资源列表、详情、提交时生成的文件差异（新增 / 有变化 / 仅线上有）、上传进度，并在界面上执行 **审批通过 (`approve`) / 审批拒绝 (`reject`) / 回退热更 (`rollback`) / 删除申请 (`delete`)**。
- **C — 提醒与联动**：后台定期轮询待审核与异常失败记录，更新侧栏角标与「今日待办」摘要提示，并对新出现的待审核/失败项发送去重后的桌面提醒。

**非目标（本期不做）**：
- 不接入 `gm-dev` 测试服（仅连 `gm-prod` 正式服）。
- 不在本期开放「提交新发布申请 (`preview_resource_publish_request`)」表单（聚焦审核、差异检查、进度跟踪、回退与删除；后续如需可平滑扩展）。
- 不读取或复用 Claude Code 的私有 OAuth 凭证文件/钥匙串条目。
- 不接入 GM 的其他能力（Campaign、A/B、活动、邮件、存档、BI 导表、Shop 表等）。

---

## 2. 技术方案：直连 Streamable HTTP MCP + 独立 OAuth 2.0 (PKCE)

已核实 `gm-prod` 与 SSO 公开元数据：
- **MCP 端点**：`https://gm-mcp.dragonplus.top/mcp`（Streamable HTTP，JSON-RPC 2.0）
- **授权服务器**：`https://redshift-sso.dragonplus.top/realms/gm-mcp`
  - `authorization_endpoint`：`.../protocol/openid-connect/auth`
  - `token_endpoint`：`.../protocol/openid-connect/token`
  - `registration_endpoint`：`.../clients-registrations/openid-connect`（支持 Dynamic Client Registration）
  - `code_challenge_methods_supported`：`['plain', 'S256']`
  - `scope`：`gm-mcp-prod`（以 `oauth-protected-resource` 与 Keycloak 元数据支持为准；`grant_types_supported` 已包含 `refresh_token`，若返回 `refresh_token` 则自动续期）
- **约束**：仅依赖 Python 3 标准库（与 `assistant/dashboard/server.py` 一致）。

### 2.1 `gm-prod` 真实工具契约

| 工具名 | 用途 | 关键参数 |
|---|---|---|
| `list_my_apps` | 获取当前用户在 GM 正式服有权限的项目列表（返回 `app` 字段） | 无 |
| `list_resource_publishes` | 按项目列出发布申请，支持筛选与分页 | `app`（必填）, `platform` (`iphone`/`android`), `status` (`0/3/7/9/11/13/15/17`), `code_num`, `applicant`, `approver`, `page` (1+), `limit` (1-50) |
| `get_resource_publish` | 获取申请详情、当前允许的操作、文件差异（新增/有变化/仅线上有） | `app`, `id`（24 位十六进制） |
| `check_resource_publish_progress` | 查询「上传中」申请的实时进度与剩余文件数 | `app`, `id` |
| `preview_resource_publish_action` | 预览审批/拒绝/回退/删除（不写入，返回 `changes`、`impact`、`warnings`、`plan_id`，10 分钟有效） | `app`, `id`, `action` (`approve`/`reject`/`rollback`/`delete`), `remark`（仅 `approve`/`reject`，最长 200 字） |
| `apply_resource_publish_change` | 执行已预览计划（后台异步发布/回退，返回成功仅代表已开始，失败禁止自动重试） | `plan_id`（必填） |

状态码语义：
- `0` 待审核（提醒重点）
- `3` 审批失败（异常重点）
- `7` 上传中（展示进度查询按钮）
- `9` 上传成功（若 `scene === 'hot'` 可回退）
- `11` 上传失败（异常重点）
- `13` 回退中
- `15` 回退成功
- `17` 回退失败（异常重点）

---

## 3. 模块划分与数据流

```
assistant/dashboard/
├── gm_mcp.py          # 独立 OAuth 2.0 PKCE + DCR 授权管理、Token 存储与刷新、Streamable HTTP MCP 客户端、6 个类型化工具封装
├── gm_review.py       # 项目映射、后台轮询、状态缓存、提醒去重、preview→apply 二次校验与本地审计日志
├── server.py          # 挂载 /api/gm/* 路由、/gm-review.js、后台轮询线程及 /api/data 汇总摘要字段
├── gm-review.js       # 独立的「资源审核」视图、详情与差异弹窗、两步确认审批弹窗、上传进度查询、项目绑定交互
├── index.html         # 侧栏新增「资源审核」导航项与角标、今日待办摘要条、引入 /gm-review.js
└── csm-shell.js       # AUTH_META 与「设置 → 账号授权」新增「GM 正式服」授权卡片与断开/重连操作
```

### 3.1 `gm_mcp.py` — OAuth 与 MCP 客户端

**职责**：只负责授权凭证生命周期与 MCP 协议通信，不包含业务轮询或项目映射。

- **凭证存储**：`DATA_DIR/gm_prod_auth.json`，权限 `0600`（原子写入 `.tmp` 后 `os.replace`）。结构：
  ```json
  {
    "client_id": "...",
    "client_secret": "...",
    "redirect_uri": "http://127.0.0.1:8787/api/gm/oauth/callback",
    "access_token": "...",
    "refresh_token": "...",
    "expires_at": 1766718000,
    "scope": "gm-mcp-prod",
    "token_type": "Bearer",
    "updated_at": "..."
  }
  ```
  - 绝不通过任何 API 或日志返回 `access_token`、`refresh_token`、`client_secret`。
  - 如果实际运行端口变化导致 `redirect_uri` 与已注册客户端不一致，触发重新动态注册。
- **PKCE 登录流程**：
  1. `start_oauth(redirect_uri)`：若无匹配 `redirect_uri` 的 `client_id`，调用 `registration_endpoint` 注册公共客户端（`token_endpoint_auth_method: "none"`, `grant_types: ["authorization_code", "refresh_token"]`, `response_types: ["code"]`）。
  2. 生成随机 `state`、`code_verifier` 及 `S256` `code_challenge`，存入内存 `_pending_oauth`（10 分钟过期）。
  3. 构造并返回授权 URL，前端用系统浏览器打开。
  4. `finish_oauth(code, state)`：校验 `state`（防 CSRF，一次性消费），用 `code_verifier` 调用 `token_endpoint` 换取 token 并落盘。
- **Token 自动刷新**：请求前若 `expires_at - now < 60`，先加锁执行一次 `refresh_token` 换新；若无 `refresh_token` 或刷新失败，标记需重新授权（返回明确 `auth_required` 错误）。
- **Streamable HTTP MCP 协议**：
  - `POST https://gm-mcp.dragonplus.top/mcp`，请求头 `Content-Type: application/json`、`Accept: application/json, text/event-stream`、`Authorization: Bearer <token>`（以及已有 `Mcp-Session-Id`）。
  - 首次调用或收到 `400/404`（session 失效）时自动发 `initialize` + `notifications/initialized` 建立新会话并缓存 `Mcp-Session-Id`。
  - 同时兼容 `application/json` 和 `text/event-stream`（按 SSE `data:` 行提取匹配 `id` 的 JSON-RPC 响应）。
  - 收到 `401` 时最多刷新一次 token 并重试；**例外**：`apply_resource_publish_change` 在收到网络异常、超时或非成功业务结果时**绝不自动重试**（防止正式服重复触发）。
  - 解析 `tools/call` 结果：`isError: true` 时原样透传错误信息；文本内容优先 `json.loads` 解析，也可兼容 `structuredContent`。
- **可注入传输层**：`_http_request` 可在单测中 mock，便于零网络完成协议与异常测试。

### 3.2 `gm_review.py` — 业务协调、映射、轮询与审计

- **项目映射**：
  - `projects.json` 中每个项目支持可选字段 `"gm_app": "<slug>"`。
  - 映射优先级：
    1. 显式 `gm_app` 字段（精确匹配）。
    2. 规范化名称精确匹配：`re.sub(r"[^a-z0-9]", "", s.lower())` 比对项目 `name`、`aliases` 与 GM 返回的 `app` / `name`（不做模糊子串猜测，避免串项目）。
    3. 未匹配到的 GM 项目仍保留展示，标记 `unmapped: true`（`project: ""`），支持用户在界面上手动绑定到本地项目。
- **后台轮询与状态缓存 (`DATA_DIR/gm_review_state.json`)**：
  - 仅在已授权时运行，默认每 **300 秒** 轮询一次（手动刷新可立即触发，带防抖最短 15 秒间隔）。
  - 拉取 `list_my_apps`（缓存 30 分钟，可手动强制刷新）以及每个项目的 `list_resource_publishes`（最近一页 + 强制查 `status=0` 确保待审不漏）。
  - 汇总每项目的 `pending_count`（`0`）、`failed_count`（`3/11/17`）、`in_progress_count`（`7/13`）、`rev`（内容变更版本号，供 `/api/data` 驱动前端按需刷新）。
  - **去重提醒 (`alerted_ids`)**：新出现 `status == 0`（待审核）或 `status in (3, 11, 17)`（异常失败）且 ID 不在 `alerted_ids` 中时，调用 `agent.notify(...)` 触发桌面横幅与语音提醒（标题含 `GM 正式服资源审核`，说明项目、平台、code 与状态）。若单次拉取超过 3 条新增待审，合并成一条汇总提醒避免轰炸。
- **强制两步审批闸门与本地审计 (`DATA_DIR/gm_review_audit.jsonl`)**：
  - `preview_action(app, pub_id, action, remark)`：校验 `action in ("approve", "reject", "rollback", "delete")`、`remark` 长度 ≤ 200（仅 `approve`/`reject` 保留），调用 `gm_mcp.preview_resource_publish_action`。成功后在内存 `_plans` 中记录 `{plan_id, app, id, action, remark, created_at, expires_at: created_at + 600, preview}`。
  - `apply_plan(plan_id, confirm)`：
    1. 校验 `confirm is True`。
    2. 校验 `plan_id` 存在于 `_plans` 且未过期（10 分钟内）且未被消费过。
    3. 先标记消费中（防双击并发），仅调用一次 `gm_mcp.apply_resource_publish_change(plan_id)`，**失败绝不自动重试**。
    4. 将完整操作记录（时间、app、id、action、remark、plan_id、ok、result 摘要）追加写入 `gm_review_audit.jsonl`。
    5. 触发一次异步刷新（若成功）并原样返回结果给前端。
    6. `gm-prod` 若提示「申请人不能审批自己的申请」或「预览后被他人改过」，原样展示后端错误信息。

### 3.3 HTTP API 设计（挂在 `server.py`）

沿用 `server.py` 的 `_origin_ok()` / `_host_ok()` 本机访问校验：

| 方法与路径 | 说明 |
|---|---|
| `GET /api/gm/status` | 返回 `{ok, env: "prod", auth_ok, needs_reauth, apps_count, last_sync, last_error, syncing, pending, failed, in_progress, rev}`（不含任何 token） |
| `POST /api/gm/oauth/start` | 启动 OAuth PKCE 流程，返回 `{ok, auth_url}` |
| `GET /api/gm/oauth/callback` | SSO 回调（允许跨源浏览器重定向，校验一次性 `state` 防止 CSRF），交换 token 并返回中文结果页（提示可关闭标签页） |
| `POST /api/gm/oauth/logout` | 清除本地 OAuth token 与内存计划缓存 |
| `GET /api/gm/apps` | 返回 `[{app, name, project, mapped_by, unmapped, pending, failed, in_progress}]`（`?refresh=1` 强制重拉） |
| `POST /api/gm/apps/map` | 绑定/解绑 `{project, gm_app}`，写入 `projects.json` 并调用 `save_projects_cfg()` |
| `GET /api/gm/publishes` | 查询发布申请；支持 `app` / `project` / `platform` / `status` / `code_num` / `applicant` / `approver` / `page` / `limit`；未传 `app` 时聚合当前权限项目（或顶部选中的项目） |
| `GET /api/gm/publish?app=&id=` | 调用 `get_resource_publish`，返回详情、可做操作与文件差异 |
| `GET /api/gm/publish/progress?app=&id=` | 调用 `check_resource_publish_progress`，返回上传进度 |
| `POST /api/gm/publish/preview` | 调用 `preview_resource_publish_action`，返回预览内容（`changes`/`impact`/`warnings`/`plan_id`/`expires_at`） |
| `POST /api/gm/publish/apply` | 校验 `confirm: true` 与未过期本地 `plan_id` 后执行 `apply_resource_publish_change`；失败不重试，原样返回 |
| `GET /api/gm/audit` | 读取最近 50 条本地审批操作审计记录 |
| `POST /api/gm/refresh` | 手动触发一次后台刷新 |
| `GET /gm-review.js` | 提供前端模块 JS |

此外：
- `GET /api/data` 返回值中增加轻量字段 `"gm_review": gm_review.summary()`（包含 `auth_ok`, `pending`, `failed`, `in_progress`, `rev`, `last_sync`），供侧栏角标与「今日待办」摘要零额外请求实时更新。
- `GET /api/env/status` 增加 `"gm_prod": gm_mcp.auth_status()`，供「设置 → 账号授权」展示状态。

### 3.4 前端 UI（`gm-review.js` + `index.html` + `csm-shell.js`）

1. **左侧栏入口**（`index.html`）：
   - 在 `构建与出包` 后新增 `资源审核`（`data-view="gm-review"`），带徽标 `#nb-gm-review`：有异常失败用红色，有待审核用琥珀色，均为 0 则隐藏。
2. **「GM 正式服」醒目环境提示条**：
   - 视图顶部常驻警告条：**「GM 正式服 — 审批通过将立即发布资源并清 CDN 缓存，回退将覆盖线上资源」**。
   - 若未授权：显示引导卡片 + 一键「SSO 登录授权 GM 正式服」按钮（调用 `/api/gm/oauth/start` 后用系统浏览器打开授权页，并轮询 `/api/gm/status` 直到授权完成自动加载数据）。
3. **项目与筛选栏**：
   - 联动看板顶部全局项目标签（同时允许在本页直接切换「全部 / 指定 GM 项目」）。
   - 未绑定本地 CSM 项目的 GM `app` 在项目旁显示「未绑定」标签，并提供轻量下拉绑定弹窗。
   - 快捷状态页签：`待审核 (N)`、`异常失败 (N)`、`进行中 (N)`、`全部`。
   - 二级筛选：平台（`全部` / `iphone` / `android`）、`code_num` 输入框、申请人搜索、手动「刷新」按钮。
4. **申请列表表格**：
   - 展示：项目（CSM 名 / GM `app`）、平台、Code、场景（`hot` 热更标蓝 / `normal` 普通标灰）、状态标签、申请人、审批人、时间、操作（「查看 / 审核」）。
5. **详情与文件差异弹窗**：
   - 基本信息 + 备注 + 状态说明（若为 `7` 上传中，提供「查上传进度」按钮并展示剩余文件数）。
   - 文件差异面板：分「新增」「有变化」「仅线上有」三个 Tab 显示数量与文件路径列表，支持关键词过滤（避免几百上千个文件卡顿，超量时前端分段显示）。
   - 操作按钮区：根据后端返回的允许操作（若字段名不定则按状态安全兜底展示）显示：`审批通过`（主按钮）、`审批拒绝`（危险描边）、`回退热更`（仅 `hot` 且 `status === 9`）、`删除申请`（仅 `status in (0, 3)`）。
6. **强制两步确认弹窗**：
   - 点击任一操作先弹输入备注（仅 `approve`/`reject`，可选，最多 200 字）并调用 `/api/gm/publish/preview`；
   - 收到预览后**原样展示** `changes`、`impact`、`warnings`、`plan_id` 剩余有效期倒计时；
   - 对高风险操作（`approve` / `rollback`）额外要求勾选「我已核对以上影响，确认操作 **GM 正式服**」才激活「确认执行」按钮；
   - 点击确认后禁用按钮防双击，调用 `/api/gm/publish/apply`，原样展示返回结果（失败时不提供「自动重试」，明确提示用户检查后端状态后再重新预览），并刷新列表/详情。
7. **今日待办联动**（`index.html`）：
   - 当 `D.gm_review.pending > 0` 或 `D.gm_review.failed > 0` 时，在 `今日待办` 顶部显示一条紧凑提示条（如「GM 正式服有 X 条资源待审核 / Y 条异常」），点击跳转至 `资源审核` 对应页签。
8. **设置页授权卡片**（`csm-shell.js`）：
   - `AUTH_META` 增加 `gm_prod` 条目，并在「账号授权」页签提供「授权 / 重新授权 / 退出登录」按钮及上次同步时间、权限项目数量。

---

## 4. 错误处理与安全约束

- **密钥保护**：`gm_prod_auth.json` 权限设为 `0600`；任何 API 响应、前端状态、审计日志与异常消息中都不得输出 token / `client_secret`。
- **CSRF 防护**：OAuth 回调校验一次性随机 `state` 并限制 10 分钟过期；其余 `/api/gm/*` POST/GET 均走 `_origin_ok()` 本机校验。
- **回调安全**：`/api/gm/oauth/callback` 是 SSO 重定向回来的 GET，不要求 `Origin`（且 `Host` 必须为 `127.0.0.1` / `localhost`）。
- **幂等与防误触**：
  - `apply` 接口强校验 `confirm: true` 与内存中有效 `plan_id`；执行期间加锁防并发双击；失败后销毁该 `plan_id` 的可执行态且绝不自动重试。
  - 若 `gm_mcp` 在后端返回未知字段格式（例如真实返回字段名与示例略有差异），保留原始 JSON 摘要显示在界面中，确保不静默吞掉关键信息。
- **网络异常降级**：轮询失败时保留上次成功缓存，只更新 `last_error` 并在界面显示明确错误条，不清空既有列表也不影响看板其他模块。
- **环境变量覆盖**：允许通过 `GM_PROD_MCP_URL` / `GM_PROD_OAUTH_ISSUER` 覆盖默认地址（便于测试环境或域名变更），默认固定为 `gm-prod` 正式服地址。

---

## 5. 测试计划

在 `assistant/tests/` 下新增纯离线 `unittest` 测试（不触网、不碰真实 token）：

1. `test_gm_mcp.py`：
   - PKCE `code_verifier` / `code_challenge` (S256) 生成校验
   - 动态客户端注册（DCR）+ 授权码换 token + `0600` 文件权限与零泄露检查
   - 过期前自动 refresh token；无 refresh token / 刷新失败标记 `needs_reauth`
   - Streamable HTTP 解析：`application/json` 响应与 `text/event-stream` SSE 响应
   - `400/404` session 失效自动重建；`401` 最多刷新重试一次
   - `apply_resource_publish_change` 失败/超时时**严格只调用 1 次**，绝不重试
   - 参数校验（如 `remark` 超长、非法 `action`、非法 `id`）
2. `test_gm_review.py`：
   - 项目映射优先级：显式 `gm_app` > 规范化精确匹配 > 未绑定原样保留（拒绝模糊子串误匹配）
   - 状态统计与 `alerted_ids` 提醒去重（单条提醒 / 多条合并提醒 / 重启持久化）
   - 两步审批门禁：未传 `confirm` 拒绝、未知/过期/已消费 `plan_id` 拒绝、正常执行写入 `gm_review_audit.jsonl`
   - HTTP 集成测试：`/api/gm/status`、`/api/gm/oauth/callback`（state 校验）、`/api/gm/publish/preview`、`/api/gm/publish/apply`、`/api/gm/apps/map`

**人工验收步骤（上线后由用户执行）**：
1. 打开 CSM 助手看板 → 点击「资源审核」→ 点击「SSO 登录授权 GM 正式服」并在浏览器完成登录。
2. 核对项目列表与映射关系、切换顶部项目芯片确认过滤生效。
3. 打开一条待审核记录，确认详情与文件差异展示完整。
4. （选一条安全测试记录或由有权限同事确认）验证「预览 → 展示影响与警告 → 勾选确认 → 执行」完整闭环与审计记录落盘。
