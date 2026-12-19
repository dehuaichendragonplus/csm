# CSM 集成「钉钉私人助手」设计文档（Windows & macOS）

**日期**：2026-12-19  
**目标仓库**：`dehuaichendragonplus/csm`（SyncManager / CSM）  
**迁移来源**：`/Volumes/Work/DingDing`（约 12,500 行纯标准库 Python + HTML）  
**状态**：待评审  

---

## 1. 背景与目标

现有「钉钉私人助手」是独立运行在本机的网页服务（`http://127.0.0.1:8787`），包含大量个人硬编码路径（`/Volumes/Work`、`~/.claude.json`）、macOS 专属调用（`osascript`、`say`、`launchctl`、`/usr/bin/security` 钥匙串、`axdump`/`dingrows`/`DingWidget.app`），且默认假设单一程序代码仓库与开发者本人身份。

先前在 CSM 顶栏增加的「检测到 127.0.0.1:8787 在线才显示、点击跳转浏览器」只是本机临时入口，无法分发给团队成员。

本次集成目标：
1. **全团队可用、个人隔离**：收编进 CSM 仓库统一维护与分发，每位成员在自己电脑独立运行一套，使用各自的 `dws` 账号、Jira PAT 与本机项目仓库，所有待办与统计严格只关联本人。
2. **独立原生窗口（Windows & macOS）**：CSM 顶栏「钉钉助手」入口始终显示，点击弹出单例 Electron `BrowserWindow` 原生窗口，不再打开系统浏览器；关闭窗口不停止后台监控与通知。
3. **零门槛上手与身份自动识别**：自动检测 Python 3、`dws`、`claude` CLI；引导成员本人完成 `dws` 授权与 Jira PAT 获取（跨平台加密存储）；自动汇总钉钉、Git、Jira 三源身份。
4. **AI 自主探索本机项目 + 完整 CRUD**：通过只读扫描（可选 AI 智能归类）发现成员本机正在开发的项目与多仓库，由用户勾选确认，并支持随时新增、编辑、删除、增量重扫。
5. **通用多仓库 AI 自主执行与权限自适应**：所有成员均可使用同一套通用功能跟进钉钉任务，不设人工角色切换；系统通过 AI 项目探索自动识别仓库内容特征（`code` / `art` / `level` / `config`）及工作画像建议，并按**实际权限探测**自动决定能力（例如无 Jenkins 权限时自动只展示钉钉群内只读构建信息，隐藏日志诊断与重构建操作）。
6. **跨平台兼容**：彻底移除 macOS 强依赖，Windows 与 macOS 行为一致、安全降级。

---

## 2. 总体架构与目录归属

将改造后的助手源码直接收编进 CSM 仓库，**后续只维护 CSM 单一仓库**；原 `/Volumes/Work/DingDing` 在完成迁移与切换验证后即正式停用（仅保留历史快照备份，不再开发或同步维护；切换时停用其旧的 LaunchAgents 自启项，并可按需把本机原有 `state.json` / `events.jsonl` / `promises.json` / `autorun.json` 导入 `DATA_DIR/dingtalk-assistant/` 以保留历史记录）：

```text
SyncManager/
├── assistant/                    # 新增：收编并跨平台改造后的钉钉私人助手（纯标准库 Python）
│   ├── monitor_dws.py            # dws 实时消息订阅监控（跨平台）
│   ├── dashboard/                # 控制台后端与前端页面（保留纯标准库）
│   │   ├── server.py             # 本机 HTTP 服务（动态端口，由 Electron 传入）
│   │   ├── autorun.py            # AI 自主执行引擎（支持 code/art/level/config 多仓库）
│   │   ├── discovery.py          # 新增：本机项目只读快扫 + 可选 AI 归类
│   │   ├── identity.py           # 新增：个人身份聚合（dws / git / jira）与本人判定
│   │   ├── platform_compat.py    # 新增：Win/Mac 兼容层（路径、编码、进程树、通知桥）
│   │   ├── ...                   # 其余复用并去硬编码的模块（feeds/promises/reopen/refine/reply/rules/weekly/myweekly/health/jenkins/media/extras/cardapprove/releasecheck/compilecheck）
│   │   ├── index.html            # 控制台主界面（含引导页、项目管理、项目探索、多仓库审批卡片改造）
│   │   ├── weekly.html
│   │   └── icon.svg / favicon.png
│   └── templates/                # 团队默认模板（不含任何密钥、个人姓名与绝对路径）
│       ├── projects.default.json # 团队项目列表、别名、Jira Key、jira_base、打包群关键词
│       └── config.default.json   # 默认需求判定关键词（通用钉钉任务跟进关键词）
├── electron/
│   ├── main.js                   # 集成助手子窗口（BrowserWindow）、后台进程管理器、IPC 与原生通知
│   ├── preload.js                # 暴露助手窗口与引导所需的受限 electronBridge
│   └── assistant-host.js         # 新增：Python 助手进程启停、dws 检测/授权、Jira PAT safeStorage 加解密
├── lib/
│   └── dingtalk-assistant.js     # 保留/重构为 CSM 与助手间的数据定位/状态桥接
└── public/
    ├── index.html                # 顶栏「钉钉助手」按钮改为常驻，点击调用助手独立窗口
    └── dingtalk-assistant-ui.js  # 调用 IPC 打开/聚焦助手窗口（纯浏览器模式保留友好提示）
```

**明确剔除的 macOS 专属组件**（不迁入 CSM）：
- `axdump` / `axdump.swift`、`dingrows` / `dingrows.swift`、`monitor.py`（旧版窗口抓取方案）
- `widget/DingWidget.app`（Swift 悬浮窗）
- `autostart/`（`LaunchAgents` plist 脚本，改由 CSM 自身托管启停）

**打包配置（`package.json`）**：
- `build.extraResources` 打包 `assistant/` 目录到资源目录（确保 Python 可直接读取执行，不放在只读 `asar` 包内）。
- `package.json` 的 `version` 不在开发阶段改动，待双端验收后再按发版流程递增。

---

## 3. 独立窗口与进程生命周期

1. **顶栏入口**：
   - CSM 顶栏「钉钉助手」按钮改为**始终显示**（替代先前「仅检测到 8787 在线才显示」的逻辑）。
   - 在 Electron 桌面端点击时，通过 IPC `assistant:open-window` 打开助手独立窗口；若窗口已存在则恢复最小化并 `focus()` 置前（严格单例）。
   - 在纯浏览器开发模式下，若助手服务未启动则提示需在桌面端运行或展示本地启动地址，不弹错误页面。
2. **子窗口 `BrowserWindow` 行为**：
   - 独立标题（如「钉钉私人助手」）、默认尺寸 `1280×840`（最小 `960×640`），记忆上次窗口位置与大小。
   - **安全与导航拦截**：
     - `contextIsolation: true`、`nodeIntegration: false`。
     - 仅允许窗口内部访问本机助手服务 `origin`（动态端口，优先 `8787`，被占用时自动扫描空闲端口并传给 Python）；其余 `http://` / `https://` 外链（如 Jira、Jenkins、钉钉文档、包包下载）一律经 `setWindowOpenHandler` / `will-navigate` 交由 `shell.openExternal` 在系统浏览器打开。
3. **后台生命周期**：
   - **关闭助手窗口 ≠ 停止监控**：点击关闭按钮仅隐藏/销毁窗口，Python 后台监控继续运行并推送通知；仅在用户主动点击「停止监控」或退出 CSM 主应用时，由 `assistant-host.js` 干净终止整个子进程树（Windows 用 `taskkill /T /F`，macOS/POSIX 用进程组 `SIGTERM` + 超时 `SIGKILL`）。
   - 若外部已有用户手动启动的旧版 `127.0.0.1:8787` 钉钉私人助手，首次启动时检测并给出提示，避免双实例重复订阅 `dws` 事件或重复弹通知（支持「连接现有服务」或「接管为 CSM 托管」）。
4. **桌面通知**：
   - Python 后台不再直接调用 `osascript` / `say`，改为通过本机回调或 stdout 事件协议把通知交给 Electron 主进程，统一走 `Notification` 原生系统通知（macOS 与 Windows 通用），点击通知可聚焦助手窗口或跳转对应条目。
   - 语音播报改为可选设置项（默认关闭；启用后 macOS 可用 `say`，Windows 默认仅弹横幅或使用系统 TTS 降级）。

---

## 4. 运行时依赖检测与授权引导

成员首次打开「钉钉助手」窗口时，若环境未就绪，先展示简洁的**环境检查与一键引导页**（按步骤逐项打勾，已完成的自动跳过）：

1. **Python 3 检测**
   - 自动探测 `python3`、`python`、`py -3`（Windows 常见 Launcher），校验版本 `>= 3.10` 且可运行标准库。
   - 未检测到时展示 Windows / macOS 安装指引与「重新检测」按钮，并支持手动指定 Python 可执行文件路径。
2. **`dws`（钉钉 CLI）检测与安装引导**
   - 自动探测 `PATH` 与常见安装目录（Mac Homebrew `/opt/homebrew/bin`、`/usr/local/bin`；Windows `%APPDATA%\npm` 等）。
   - 未安装时提供安装指引与一键执行按钮（调用 `npm i -g dingtalk-workspace-cli`，若无 `npm` 则提示先装 Node.js 或官网安装）。
3. **钉钉 `dws` 本人授权**
   - 运行 `dws auth status` 检查 `authenticated`、`token_valid`、`refresh_expires_at`。
   - 未登录或过期时，展示「授权钉钉账号」按钮：
     - 默认拉起 `dws auth login --recommend`（本机 OAuth 回环流，浏览器授权后自动回调完成并刷新状态）。
     - 若回环失败或处于受限网络，提供备选按钮「使用设备码登录（`--device`）」，在窗口内展示短链接与 `user_code`。
   - 登录成功后立即读取 `user_name`、`user_id`、`corp_name`、`corp_id` 并写入个人身份档案。
   - 若 `refresh_token` 剩余有效期 ≤ 5 天，在窗口顶部温和提醒重新授权。
4. **Jira Token（PAT）引导获取与跨平台加密存储**（可选，跳过不影响核心功能）
   - 在引导页与设置页提供 **「连接 Jira」** 卡片：
     - 展示可配置的 `jira_base`（默认取团队模板 `https://jira.dragonplus.vip`）。
     - 提供「打开 Jira Token 页面 ↗」按钮，用系统浏览器打开：
       `<jira_base>/secure/ViewProfile.jspa?selectedTab=com.atlassian.pats.pats-plugin:jira-user-personal-access-tokens`
       同时提供「打开个人资料页 ↗」兜底链接与 3 步操作说明（右上角头像 → Personal Access Tokens → Create token → 复制）。
     - 成员粘贴 Token 后，立即调用 `GET <jira_base>/rest/api/2/myself` 实时校验，通过后回显 Jira `displayName`、`name`、`emailAddress`。
     - **加密存储**：Electron 主进程通过 `safeStorage.encryptString` 加密（**macOS 自动走 Keychain，Windows 自动走 DPAPI**），密文写入 `DATA_DIR/dingtalk-assistant/secrets.json`；绝不明文落盘、绝不写入日志或配置导出。运行时由 Electron 解密后通过环境变量 / 受控本机通道注入 Python 子进程（不出现在命令行参数中）。支持随时重新校验、更换、清除。
5. **可选能力按本机自动降级**：
   - **`claude` CLI**：未安装或未登录时，AI 深度分析 / AI 自主执行 / AI 智能项目归类 / AI 周报总结展示「需要本机安装并登录 Claude CLI」提示，其他功能完全不受影响。
   - **Jenkins 权限自适应（默认只读，有权限自动解锁）**：不再强依赖 `~/.claude.json`；启动时自动探测本机是否配置了 Jenkins 凭证（设置页用 `safeStorage` 加密保存，或只读检测已有 Jenkins MCP 配置）并做轻量连通性/权限检查。
     - **无凭证 / 无权限**（多数非开发成员常态）：构建看板自动处于**只读模式**，仅展示从钉钉打包群收集的构建结果与包包下载信息，**自动隐藏/禁用**「拉取日志诊断、自主修复、重新构建」等需 Jenkins 权限的操作，不报错、不弹出配置干扰。
     - **有凭证且验证通过**：自动解锁完整的 Jenkins 日志诊断、重新构建与失败自愈功能。
   - **Git**：未安装时仅关闭代码仓检查、项目 Git 特征扫描与 AI 自主执行中的 worktree 功能。

---

## 5. 自动身份识别与全量个人化隔离

### 5.1 「我的身份」三源自动聚合
由 `assistant/dashboard/identity.py` 维护个人身份档案（存本机 `DATA_DIR/dingtalk-assistant/profile.json`），首次启动与每次重连时自动刷新：

| 来源 | 自动获取方式 | 提取字段 |
|---|---|---|
| 钉钉 | `dws auth status` | `user_name`、`user_id`、`corp_id`、`corp_name` |
| Git | `git config --global user.name` / `user.email`（为空时可回退已选项目仓库的本地配置） | `git_name`、`git_email` |
| Jira | `GET <jira_base>/rest/api/2/myself` | `jira_username`（`name`）、`jira_display_name`、`jira_email` |
| 手动补充 | 设置页可编辑 | 常用花名/别名/群里常见 @ 称呼 |

彻底移除原版 `server.py` 中硬编码的个人角色描述（如「Unity 手游项目的程序负责人」），所有 Prompt 与文案均保持通用，仅动态代入当前用户的姓名/身份与实际命中的仓库信息，不区分策划、程序、美术等人工角色。

### 5.2 严格「仅限本人」的数据与统计口径
- **Jira**：所有待办与统计查询一律使用 `currentUser()`（待我处理、我提的、等 QA 验证且曾由我经手、我近期更新），不混入他人单据。
- **钉钉待办 / 日程 / 听记 / 消息监控**：完全来源于成员本人 `dws auth login` 账号。
- **需求归属 / 承诺追踪 / 等别人回复 / Reopen 判定**：统一使用「我的身份」集合（钉钉姓名/ID + 别名 + Jira 姓名/用户名）匹配。
- **AI 自主执行 / Token 消耗 / 效率统计 / 晨报与收工日报**：严格只读本机 `DATA_DIR/dingtalk-assistant/` 内的个人运行记录（`autorun.json`、`autorun_ledger.jsonl`、`agent_runs.json`），不共享、不上传。
- **Git 提交与构建触发归属**：只将匹配本人 `git_name` / `git_email` / `user_name` / `jira_display_name` 的提交与构建标为「我的」。
- **周报分离**：`myweekly`（我的周报）严格只汇总本人数据；若开启团队周报表格只读浏览（`weekly`），界面明确标注「团队共享表格（只读浏览）」，绝不计入个人待办或个人统计。

---

## 6. AI 自主探索本机项目与项目管理（CRUD）

### 6.1 两阶段探索流程

**阶段一：跨平台只读快扫（秒级、零 Token、断网可用）**
- **扫描根目录（用户可控）**：
  - 默认预选：CSM 中已添加的项目目录。
  - 候选工作目录（仅在本机实际存在时展示给用户勾选，不盲扫全盘）：
    - macOS：`~/Work`、`~/Projects`、`~/Documents`、`/Volumes/Work`
    - Windows：`C:\Work`、`D:\Work`、`E:\Work`、`%USERPROFILE%\Projects`、`%USERPROFILE%\Documents`
  - 用户可手动新增/移除扫描目录。
  - 强制排除列表：系统目录、回收站、`.ssh`、`.gnupg`、`Keychains`、浏览器配置目录、`node_modules`、`Library`、`Temp`、`Logs`、`Builds`、`obj`、`bin` 等；目录深度上限 3 层（发现 Git 仓库根或 Unity 工程根后不再深入其子目录）。
- **只读特征提取**：
  - Git 元数据：是否存在 `.git`、`remote.origin.url`、当前分支、**最近提交时间**（用于判断「是否正在开发使用」）、最近 5 条提交标题、是否启用 Git LFS（`.gitattributes` 含 `filter=lfs`）。
  - 工程特征：Unity（`Assets/` + `ProjectSettings/ProjectVersion.txt`）、Unreal（`*.uproject`）、配置表（`.xlsx`/`.csv`/Luban 目录特征）。
  - 文件类型分布（采样统计后缀占比）：代码（`.cs`/`.ts`/`.js`/`.py`/`.cpp`/`.go`）、美术资源（`.png`/`.psd`/`.fbx`/`.tga`/`.spine`/`.anim`/`.mat`）、关卡/场景（`.unity`/`.prefab`/`.asset`/`.umap`/`.level`/`.json`）、配置表（`.xlsx`/`.csv`/`.bytes`）。
  - 团队模板匹配：结合内置 `projects.default.json` 的名称、别名与 Jira Key 做初步归属建议。
  - 活跃度排序：近 30 天有提交、已关联 CSM 项目、或近期钉钉消息提及的项目排在最前。

**阶段二：可选 AI 智能归类（本机 `claude` CLI 可用时可勾选启用）**
- 仅向只读 `claude -p` 传递阶段一的**轻量元数据 JSON**（目录名、remote、顶层目录列表、文件后缀分布、近期提交标题，**绝不读取/上传密钥、大文件或业务正文**）。
- AI 输出建议：
  - 将同一业务项目的多个目录（例如代码仓 + 美术仓 + 关卡仓 + 配置仓）聚合为同一项目组；
  - 推荐每个仓库的类型（`code` / `art` / `level` / `config`）、默认分支、LFS 策略；
  - 标记「疑似活跃正在开发」与「疑似备份/归档副本」（如目录名含 `_bak`/`old`/`verify` 或超过 90 天无提交）；
  - 推断用户当前常见工作画像（仅作为参考标签与默认行为建议，如偏代码/偏资源/偏关卡/偏配置/综合，**不锁死功能菜单**，用户可随时修改或忽略）；
  - 结合实际检测到的 Jenkins 权限，给出当前本机可用的操作能力说明（如「构建：仅只读群内通知」或「构建：支持诊断与重构建」）。
- 若未安装 `claude` CLI 或用户取消勾选 AI 归类，阶段一启发式规则仍可独立给出完整的候选结果。

### 6.2 确认导入与完整 CRUD 管理
- **确认清单**：探索完成后展示按项目分组的可勾选列表，默认仅勾选高置信度活跃项目，并标出判定依据（如「近 3 天有提交 · 含 LFS · 疑似美术仓」）。**必须经用户点击「确认导入」后才写入本机配置**，AI 不得静默将任何目录纳入自主执行白名单。
- **项目管理页（随时可用）**：
  - **新增**：手动新建项目，或为现有项目追加多个仓库（调用 Electron 原生目录选择对话框，Mac/Win 通用）。
  - **编辑**：修改项目名、别名、Jira Key、打包群关键词、启用/停用状态，以及每个仓库的本地路径、类型（`code` / `art` / `level` / `config`）、默认分支、LFS 拉取策略、自定义校验规则。
  - **删除 / 移除**：移除项目或单个仓库配置（支持「加入忽略列表」，防止下次重扫再次弹出），**仅删除助手配置，绝不删除磁盘上的任何文件**。
  - **增量重新扫描**：新拉取仓库后可再次探索；只展示新发现或有变化的候选，不覆盖用户已手动编辑或已忽略的项目。

---

## 7. 通用多仓库 AI 自主执行（按仓库内容特征自适应）

### 7.1 数据结构（多仓库模型）
本机 `projects.json` 中每个项目支持挂载多个仓库：

```json
{
  "name": "RoomMatch2",
  "jira": "RM2",
  "aliases": ["roommatch2", "roommatch", "rm2"],
  "enabled": true,
  "repos": [
    {
      "id": "repo_code_1",
      "label": "客户端主工程",
      "path": "...",
      "type": "code",
      "base_branch": "",
      "lfs_mode": "skip",
      "checks": ["compile_cs"],
      "allow_auto_merge": true
    },
    {
      "id": "repo_art_1",
      "label": "美术与关卡仓库",
      "path": "...",
      "type": "art",
      "base_branch": "",
      "lfs_mode": "on_demand",
      "checks": ["unity_meta", "json_valid"],
      "allow_auto_merge": false
    }
  ]
}
```

### 7.2 仓库类型自适应策略

| 仓库类型 | LFS 策略（`lfs_mode`） | 自动校验（`checks`） | 审批合并守卫 | 审批卡片展示 |
|---|---|---|---|---|
| `code`（代码仓） | 默认 `skip`（`GIT_LFS_SKIP_SMUDGE=1`） | 可选 C# 编译检查（`compile_cs`）+ 项目规则 | 支持按授权分级 L1/L2/L3 | 完整文本 `git diff` + 提交列表 + 编译结果 |
| `art`（美术仓） | 默认 `on_demand`（仅按需 `git lfs pull` 任务相关路径）或 `full` | Unity `.meta` 配对校验（`unity_meta`），**跳过 `compile_cs`** | **含二进制改动时强制 L2 人工确认**，禁止自动合并 | 变更文件清单 + 类型统计 + 二进制前后大小 + 编辑器验收提示 |
| `level`（关卡仓） | 默认 `on_demand` | `unity_meta` + JSON/YAML 格式校验（`json_valid`），**跳过 `compile_cs`** | **含二进制改动时强制 L2 人工确认** | 文本 diff（`.json`/`.yaml` 等）+ 二进制变更清单与验收提示 |
| `config`（配置仓） | 默认 `skip` | JSON/CSV/表格结构可读性检查，**跳过 `compile_cs`** | 支持按授权分级 L1/L2/L3 | 文本/文件变更清单 + 联动 CSM 入口 |

- **worktree 目录不再硬编码**：移除 `WT_ROOT = "/Volumes/Work/.claude-auto"`，改为可配置项；默认优先在目标仓库所在磁盘根目录或 `DATA_DIR/dingtalk-assistant/worktrees` 下创建（避免跨盘拷贝慢与权限问题）。
- **多仓库路由**：派活时根据需求关键词（如「关卡/场景/美术/资源/UI/prefab」倾向 `art`/`level`，「改表/配置」倾向 `config`，「代码/bug/报错」倾向 `code`）推荐默认目标仓库，用户可随时切换。
- **保留原有安全护栏**：`Edit`/`Write` 限定在 worktree 内；禁用 `git push`/`git reset --hard`/`dws`/`curl`；支持「等待定稿」「追加需求续改」「打回重做」「每日预算上限」「总暂停/全停」及完整审计流水 `autorun_ledger.jsonl`。
- **关键词模板**：保留通用钉钉任务跟进关键词，不做任何人工角色划分。
- **聚焦核心**：整个功能设计为**通用功能**，不区分策划、程序、美术等角色，仅通过 AI 自主探索用户本机项目与仓库特征自动适配，聚焦于**钉钉相关任务的跟进和处理**。

---

## 8. CSM 集成边界（聚焦钉钉任务跟进）

本阶段仅做轻量集成，不新增策划专属高阶配置表联动：
- **项目与目录复用**：项目自动探索默认将 CSM 已添加的项目目录作为候选扫描源之一（用户勾选决定是否导入）。
- **文档与外链**：助手内各类外链（Jira、Jenkins、钉钉文档、包包下载）统一交由系统浏览器打开。
- *(配置表发版风险自检、同步摘要回群、需求卡片跳 CSM 表定位、角色定制视图等均不在本次实施范围。)*

---

## 9. 团队默认模板与个人数据隔离

### 9.1 团队默认模板（随 CSM 分发，无密钥、无个人数据）
- `assistant/templates/projects.default.json`：
  - `jira_base`: `"https://jira.dragonplus.vip"`
  - `build_chat_keywords`: `["打包", "构建", "包包"]`
  - 16 个默认项目名称、别名与 Jira Key（`BubbleWord3`/`BUB3`、`FoodFlow1`/`FOODF1`、`RoomMatch2`/`RM2`、`MergeX11`/`MX11`、`MergeCooking3`/`MC3`、`MergeTM2`/`MTM2`、`SmashBlast1`、`ProjectASMR2`、`FindTM2`、`MergeX5`、`JigsawPuzzle1`、`ArrowPuzzle10`、`TripleMatch`、`FlowBlast3`、`SyncManager`、`device-qa`），**不包含任何本地路径或个人忽略项**。
- `assistant/templates/config.default.json`：默认监听周期与通用需求关键词模板。

### 9.2 成员本机数据目录（不进 Git、不打包）
统一存放在 CSM 用户数据目录 `DATA_DIR/dingtalk-assistant/` 下：

```text
DATA_DIR/dingtalk-assistant/
├── profile.json             # 个人身份档案（自动汇聚的钉钉/Git/Jira 信息 + 手动别名）
├── config.json              # 个人关键词、忽略群/人、通知开关
├── projects.json            # 成员自己的项目与多仓库配置（探索导入 + 手动 CRUD）
├── ignored_paths.json       # 探索时用户标记忽略的目录
├── secrets.json             # safeStorage 加密的 Jira PAT / Jenkins 凭证（仅密文）
├── state.json               # 个人已处理状态、UI 偏好
├── ai_reqs.json             # 个人需求提炼记录
├── autorun.json             # 个人 AI 自主执行任务与授权规则
├── autorun_ledger.jsonl     # 个人执行审计流水
├── autorun_diffs/           # 任务 diff 文件
├── autorun_rules/           # 仓库/项目级自定义规则
├── builds_backfill.json     # 构建通知缓存
├── promises.json            # 个人承诺追踪
├── events.jsonl             # dws 实时消息日志
├── logs/                    # 运行日志
└── worktrees/               # 默认 worktree 目录（可改到其他盘符）
```

---

## 10. 跨平台兼容性设计（Windows & macOS）

集中封装在 `assistant/dashboard/platform_compat.py` 与 `electron/assistant-host.js`：

| 维度 | macOS | Windows |
|---|---|---|
| Python 探测 | `python3` / `python` | `py -3` / `python` / `python3` |
| CLI 查找（`dws`/`claude`/`git`） | 合并登录 shell `PATH` 与 Homebrew 路径 | 解析 `PATHEXT`（支持 `.cmd`/`.exe`），合并 `%APPDATA%\npm` |
| 编码处理 | UTF-8 | 所有 `subprocess` 显式 `encoding="utf-8", errors="replace"`，子进程注入 `PYTHONUTF8=1` |
| 进程终止 | 进程组 `SIGTERM` → 超时 `SIGKILL` | `taskkill /PID <pid> /T /F` |
| 密钥加密 | Electron `safeStorage`（Keychain） | Electron `safeStorage`（DPAPI） |
| 桌面通知 | Electron `Notification`（可选 `say` 语音） | Electron `Notification`（默认无语音） |
| 路径比较与展示 | POSIX 路径 | 统一用 `pathlib` / `os.path.normpath` 处理盘符、大小写与反斜杠 |
| worktree 创建 | 同盘默认路径 | 支持选定与目标仓库同盘符的目录（避免跨盘及长路径问题，建议开 `core.longpaths` 提示） |
| `claude://` 深链 | `shell.openExternal` | `shell.openExternal`（不可用时提示并降级为复制命令/提示词） |

---

## 11. 安全边界与错误处理

- **只听本机**：Python 助手 HTTP 服务仅绑定 `127.0.0.1` + 动态端口，校验请求 `Origin` / `Host`，防止跨站调用。
- **凭据安全**：Jira PAT 与 Jenkins Token 全程走 `safeStorage` 密文落盘；禁止通过命令行参数传递密钥；任何 API 返回与日志均做脱敏。
- **探索只读**：项目自动探索严禁写入或修改被扫描目录，跳过敏感系统目录；未获用户勾选确认不得加入自主执行白名单。
- **删除安全**：项目管理「删除/移除」只修改助手配置，绝不删除磁盘目录或仓库。
- **二进制安全**：`art` / `level` 仓库发生二进制改动时，自动禁用无条件 L1 自动合并，避免不可逆覆盖。
- **优雅降级**：`dws` 未登录、Jira PAT 失效、`claude` CLI 缺失、网络超时或单模块异常均仅在对应区域展示可操作提示，绝不阻塞控制台整体启动。

---

## 12. 分期范围与验证策略

### 12.1 一期（本次 spec 覆盖范围）
1. 收编改造源码至 `assistant/`，剔除 Mac 专属组件，完成 `platform_compat.py` 跨平台层。
2. Electron 独立单例窗口（`BrowserWindow`）、后台进程托管、关闭窗口保活、原生通知与顶栏常驻入口。
3. 运行时检测与首次引导（Python 3、`dws` 安装与授权、Jira PAT 引导与 `safeStorage` 加密、可选组件降级）。
4. 自动身份识别（钉钉/Git/Jira）与全量数据/统计严格本人化隔离。
5. **AI 自主探索本机项目**（两阶段只读快扫 + 可选 AI 归类）+ **完整增删改 CRUD 项目管理页**。
6. **多仓库 + `code`/`art`/`level`/`config` AI 自主执行**（LFS 策略、`.meta`/JSON 校验、二进制守卫、审批卡片适配、可配 worktree 目录）。

### 12.2 明确暂不做（后续如有实际需要再评估）
- 人工角色分类/角色预设切换（不区分策划、程序、美术，保持通用）。
- 高阶配置表联动（需求跳 CSM 表定位、同步变更摘要回群、配置表发版风险自检）。
- 美术仓库图片类二进制资源的缩略图/尺寸前后可视化对比。
- 针对 Windows 的更深度编译检查与 `device-qa` 适配。

### 12.3 验证策略
- **Python 单元测试**：覆盖 `identity.py`、`discovery.py`（扫描、排除敏感目录、活跃度排序、启发式归类）、`platform_compat.py`、`autorun.py` 多仓库策略（LFS 选项、跳过 `compile_cs`、`.meta` 校验、二进制强制人工确认）与既有 `test_server.py` / `test_extensions.py`。
- **Node / Electron 测试**：覆盖 `assistant-host.js`（端口分配、进程生命周期、状态机）、`safeStorage` 加密存取接口、IPC 单例窗口控制及既有 CSM 全部 294 条测试回归通过。
- **Mac 端实机验收**：打包 `mac-arm64` 目录包，验证独立窗口弹出/聚焦/关闭保活、首次引导与 `dws` 状态检测、Jira PAT 校验回显、本机项目探索与增删改、多仓库任务展示、以及 CSM 主窗口定位联动。
- **Windows 端验收清单**（需在 Windows 实机配合验证）：
  - `python` / `py -3`、`dws` 安装与 `dws auth login` 授权；
  - `safeStorage`（DPAPI）Jira PAT 保存与重启恢复；
  - 中文路径与 `UTF-8` 输出无乱码；
  - 独立窗口、原生系统通知、退出 CSM 时 `taskkill /T /F` 无残留子进程；
  - 本机盘符目录扫描与多仓库 worktree 创建/清理。
