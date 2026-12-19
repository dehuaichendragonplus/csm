# CSM 集成「钉钉私人助手」实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 将 `/Volumes/Work/DingDing` 跨平台改造并收编进 CSM 单一仓库，通过 Electron 独立原生子窗口（Windows & macOS）提供全团队可用、个人数据严格隔离、支持本机项目 AI 自主探索与多仓库（含策划美术/关卡/配置仓）AI 自主执行的钉钉私人助手。

**Architecture:** CSM 仓库新增 `assistant/`（纯标准库 Python，随 `extraResources` 分发到 `asar` 之外），由新增的 Electron 主进程宿主模块 `electron/assistant-host.js` 托管动态端口子进程、单例 `BrowserWindow`、原生系统通知、`dws` 授权引导及 `safeStorage` 加密凭证（Jira PAT / Jenkins Token）。CSM 主窗口顶栏「钉钉助手」改为常驻按钮，点击通过 IPC 弹出/聚焦独立窗口，关闭窗口不停止后台监控；助手通过 HTTP 回调与 CSM 主窗口联动定位项目/配置表。

**Tech Stack:** Electron 45 (Node.js 22+, `node:test`), Express 4, Python 3.10+ (100% 标准库, `unittest`), `dws` CLI (`dingtalk-workspace-cli`), Git / Git LFS, 可选 `claude` CLI。

**Spec:** [2026-12-19-dingtalk-assistant-integration-design.md](../specs/2026-12-19-dingtalk-assistant-integration-design.md)

## Global Constraints

- **单一仓库维护**：所有改造均落在 `SyncManager`（CSM）仓库 `assistant/` 内；不修改 `/Volumes/Work/DingDing` 源码。
- **纯标准库 Python**：`assistant/` 下不得引入任何第三方 pip 依赖，最低兼容 Python `3.10`。
- **零个人硬编码 / 零明文密钥**：不得将 `/Volumes/Work`、`/Users/...`、个人姓名、token 或运行态文件提交进仓库；Jira PAT / Jenkins Token 必须经 Electron `safeStorage` 加密保存于 `DATA_DIR/dingtalk-assistant/secrets.json`。
- **跨平台（Windows & macOS）**：禁止新增 `osascript`、`say`、`launchctl`、`/usr/bin/security` 等 macOS 专属强制调用；所有 Python `subprocess` 显式 `encoding="utf-8", errors="replace"`，子进程注入 `PYTHONUTF8=1`。
- **独立窗口与保活**：助手窗口必须为独立单例 `BrowserWindow`（`contextIsolation: true`、`nodeIntegration: false`）；外链经 `shell.openExternal` 交回系统浏览器；关闭窗口不终止后台监控，退出 CSM 时终止整个子进程树。
- **安全护栏**：项目探索全程只读且必须用户勾选确认后才生效；删除项目/仓库配置绝不删除磁盘文件；`art` / `level` 仓库含二进制改动时强制 L2 人工确认（禁止 L1 自动合并）。
- **暂不递增版本号**：开发验证阶段不修改 `package.json` 的 `version`。
- **Git 提交语言**：所有 `git commit` 信息一律使用中文。

## Review Focus

1. **外部旧版 `127.0.0.1:8787` 已在运行**：用户电脑上若仍开着旧版独立助手，CSM 启动时应检测其 `<title>钉钉私人助手</title>` 并给出「连接现有服务 / 切换独立端口」处理，而不是抢占端口崩溃或双实例重复订阅 `dws`。（Task 6 / Task 7 测试覆盖）
2. **Windows 中文路径 / 非 UTF-8 控制台输出 / `.cmd` 可执行文件**：`git`、`dws`、`claude` 输出中文或安装路径含空格/中文时，不抛 `UnicodeDecodeError` 或 `FileNotFoundError`。（Task 2 测试覆盖）
3. **本机扫描误入敏感目录或深层 `Library`/`node_modules` 或符号链接死循环**：探索器必须跳过 `.ssh`、`.gnupg`、`Keychains`、`node_modules`、`Library`、`Temp` 等并限制深度为 3 且不跟随目录软链。（Task 4 测试覆盖）
4. **美术/关卡仓库含二进制文件被 L1 自动合并覆盖**：即便用户全局把合并设为 L1，只要 `art`/`level` 仓库或 `allow_auto_merge=false` 的仓库本次提交含二进制文件（如 `.png`/`.unity`/`.prefab`/`.fbx`），审批引擎必须降级为 L2 人工确认。（Task 5 测试覆盖）
5. **跨平台 `safeStorage` 不可用或密钥损坏**：`secrets.json` 损毁或 `safeStorage.isEncryptionAvailable()` 返回 `false` 时，不崩溃、不明文落盘，返回清晰的未配置/错误状态供 UI 引导重新授权。（Task 7 测试覆盖）

---

### Task 1: 收编源码至 `assistant/` 并建立团队默认模板

**Files:**
- Create: `assistant/monitor_dws.py`、`assistant/dashboard/*.py`、`assistant/dashboard/*.html`、`assistant/dashboard/icon.svg`、`assistant/dashboard/favicon.png`、`assistant/dashboard/apple-touch-icon.png`（从 `/Volumes/Work/DingDing` 迁入，排除 Mac 专属与个人运行态文件）
- Create: `assistant/templates/projects.default.json`
- Create: `assistant/templates/config.default.json`
- Modify: `package.json`（`build.extraResources` 加入 `assistant`）
- Modify: `.gitignore`（确保忽略 `assistant/**/__pycache__/` 与 `*.pyc`）

**Interfaces:**
- Produces:
  - `assistant/templates/projects.default.json`: `{ port, jira_base, build_chat_keywords, projects: [{ name, jira, aliases }], repo_ignore }`
  - `assistant/templates/config.default.json`: `{ interval_seconds, reopen_window, keywords, strong_keywords, role_presets }`

- [ ] **Step 1: 复制纯净源码文件到 `assistant/`（剔除 Mac 专属与个人数据）**

```bash
mkdir -p assistant/dashboard assistant/templates
cp /Volumes/Work/DingDing/monitor_dws.py assistant/monitor_dws.py
cp /Volumes/Work/DingDing/dashboard/*.py assistant/dashboard/
cp /Volumes/Work/DingDing/dashboard/*.html assistant/dashboard/
cp /Volumes/Work/DingDing/dashboard/icon.svg assistant/dashboard/favicon.png assistant/dashboard/apple-touch-icon.png assistant/dashboard/
rm -f assistant/dashboard/test_server.py assistant/dashboard/test_extensions.py
```

确认**没有**复制：`axdump*`、`dingrows*`、`monitor.py`、`widget/`、`autostart/`、`config.json`、`projects.json`、`*.json` 运行态、`*.jsonl`、`*.log`、`*.pid`、`*.out`、`需求记录.md`、`build_logs/`、`autorun_cards/`、`autorun_diffs/`、`compile_cache/`、`handle_prompts/`、`logs/`。

- [ ] **Step 2: 编写团队默认模板（零密钥、零绝对路径、合并程序与策划/关卡/美术关键词）**

写入 `assistant/templates/projects.default.json`（保留 16 个团队项目名、别名、Jira Key、`jira_base: "https://jira.dragonplus.vip"`、`build_chat_keywords: ["打包", "构建", "包包"]`，**不写** `repo_roots`）。
写入 `assistant/templates/config.default.json`：含 `interval_seconds: 15`、`reopen_window: 3600`、合并后的 `keywords` / `strong_keywords`（加入「改表、配置、活动、档期、奖励、数值、掉落、多语言、文案、礼包、定价、关卡、美术、资源、prefab」）以及 `role_presets`（`designer` / `developer` 默认面板展开项与提示语）。

- [ ] **Step 3: 更新 `package.json` 的 `build.extraResources` 与 `.gitignore`**

在 `package.json` `build.extraResources` 中追加：
```json
{
  "from": "assistant",
  "to": "assistant",
  "filter": ["**/*", "!**/__pycache__/**", "!**/*.pyc", "!**/test_*.py"]
}
```
在 `.gitignore` 中确认/追加 `__pycache__/` 与 `*.pyc`。

- [ ] **Step 4: 校验零运行态与零第三方依赖**

Run:
```bash
python3 -c '
import ast, glob, sys
mods = set()
files = glob.glob("assistant/**/*.py", recursive=True)
local = {f.replace("\\","/").split("/")[-1].removesuffix(".py") for f in files}
for f in files:
    tree = ast.parse(open(f, encoding="utf-8").read())
    for n in ast.walk(tree):
        if isinstance(n, ast.Import): mods.update(a.name.split(".")[0] for a in n.names)
        elif isinstance(n, ast.ImportFrom) and n.module and n.level == 0: mods.add(n.module.split(".")[0])
extra = sorted(mods - sys.stdlib_module_names - local)
assert not extra, f"non-stdlib imports: {extra}"
print(f"OK: {len(files)} python files, stdlib only")
'
```
Expected: `OK: ... python files, stdlib only`

- [ ] **Step 5: Commit**

```bash
git add assistant package.json .gitignore
git commit -m "feat(assistant): 收编钉钉私人助手纯标准库源码与团队默认模板"
```

---

### Task 2: 跨平台兼容层 `platform_compat.py`

**Files:**
- Create: `assistant/dashboard/platform_compat.py`
- Create: `assistant/tests/test_platform_compat.py`

**Interfaces:**
- Produces:
  - `is_windows() -> bool` / `is_macos() -> bool`
  - `find_executable(name: str, extra_dirs: list[str] | None = None) -> str | None`（兼容 Windows `PATHEXT` `.cmd`/`.exe` 及 macOS Homebrew/npm 常见目录）
  - `run_utf8(cmd: list[str], cwd: str | None = None, timeout: int = 30, env: dict | None = None) -> subprocess.CompletedProcess`（强制 UTF-8 + `PYTHONUTF8=1`）
  - `terminate_process_tree(proc: subprocess.Popen, timeout: float = 5.0) -> None`（Windows `taskkill /PID /T /F`；POSIX 进程组 `SIGTERM` + 超时 `SIGKILL`）
  - `popen_kwargs_new_group() -> dict`（Windows `CREATE_NEW_PROCESS_GROUP`；POSIX `start_new_session=True`）
  - `emit_notification(title: str, body: str, category: str = "info", url: str = "", speak: bool = False) -> bool`（优先 HTTP POST 到 `CSM_NOTIFY_URL` 交由 Electron 原生通知，失败时静默返回 `False`）
  - `default_data_dir() -> str`（读取 `CSM_ASSISTANT_DATA`；未设时回退跨平台用户数据目录）
  - `normalize_path(p: str) -> str`（`os.path.normpath` + Windows 盘符大小写归一化用于比较）
  - `detect_cli_status() -> dict`（检测 `python`、`dws`、`git`、`claude` 是否可用及路径/版本）

- [ ] **Step 1: Write the failing test**

编写 `assistant/tests/test_platform_compat.py`，覆盖：
- `find_executable` 在模拟 Windows `PATHEXT=.EXE;.CMD` 环境下能找到 `dws.CMD`
- `run_utf8` 正确解码中文 stdout/stderr 且不抛 `UnicodeDecodeError`
- `normalize_path` 统一斜杠与 Windows 盘符比较
- `emit_notification` 在 `CSM_NOTIFY_URL` 指向本机 stub HTTP 服务时 POST `{title, body, category, url, speak}` JSON；未配置或失败时返回 `False` 不抛异常
- `detect_cli_status` 返回包含 `python`, `dws`, `git`, `claude` 四个键的字典

- [ ] **Step 2: Run test to verify it fails**

Run: `python3 -m unittest discover -s assistant/tests -p "test_platform_compat.py" -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'platform_compat'`

- [ ] **Step 3: Implement `assistant/dashboard/platform_compat.py`**

实现上述全部函数，确保零第三方依赖、全路径 UTF-8、无 `osascript`/`say`/`launchctl`。

- [ ] **Step 4: Run test to verify it passes**

Run: `python3 -m unittest discover -s assistant/tests -p "test_platform_compat.py" -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add assistant/dashboard/platform_compat.py assistant/tests/test_platform_compat.py
git commit -m "feat(assistant): 新增 Windows/macOS 跨平台兼容层"
```

---

### Task 3: 自动身份识别与个人隔离 `identity.py`

**Files:**
- Create: `assistant/dashboard/identity.py`
- Create: `assistant/tests/test_identity.py`

**Interfaces:**
- Consumes: `platform_compat.run_utf8`, `platform_compat.find_executable`
- Produces:
  - `load_profile(path: str) -> dict`
  - `save_profile(path: str, profile: dict) -> dict`
  - `detect_dws_identity(dws_bin: str | None = None) -> dict`（解析 `dws auth status` 返回 `{ authenticated, token_valid, refresh_token_valid, refresh_expires_at, user_name, user_id, corp_id, corp_name }`）
  - `detect_git_identity(repo_dirs: list[str] | None = None) -> dict`（读 `git config --global user.name/email`，为空时回退所给仓库本地配置）
  - `detect_jira_identity(jira_base: str, token: str, timeout: int = 10) -> dict`（调用 `GET <jira_base>/rest/api/2/myself`，返回 `{ ok, name, display_name, email, error }`）
  - `refresh_profile(path: str, jira_base: str = "", jira_token: str = "", repo_dirs: list[str] | None = None) -> dict`（合并三源身份并保留用户手动 `aliases` 与 `role`）
  - `my_names(profile: dict) -> list[str]`（去重后的本人匹配名称集合）
  - `is_me_author(author_text: str, profile: dict) -> bool`（用于 Git 作者 / 构建触发人 / 消息发送人归属判定）

- [ ] **Step 1: Write the failing test**

编写 `assistant/tests/test_identity.py`，覆盖：
- 解析 `dws auth status` JSON（含已登录/未登录/非法输出三种情况）
- `detect_git_identity` 优先全局、为空时回退仓库本地配置
- `detect_jira_identity` 对本机 stub HTTP 200 返回 `{ ok: True, name, display_name, email }`，401 返回 `{ ok: False, error }`
- `refresh_profile` 保留用户手动填写的 `aliases` 和 `role`（`designer` / `developer`），不覆盖丢失
- `is_me_author` 匹配钉钉姓名、Git 用户名/邮箱、Jira 显示名与手动别名，不误匹配他人

- [ ] **Step 2: Run test to verify it fails**

Run: `python3 -m unittest discover -s assistant/tests -p "test_identity.py" -v`
Expected: FAIL

- [ ] **Step 3: Implement `assistant/dashboard/identity.py`**

实现上述全部函数；所有 token 绝不写入 `profile.json` 或日志。

- [ ] **Step 4: Run test to verify it passes**

Run: `python3 -m unittest discover -s assistant/tests -p "test_identity.py" -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add assistant/dashboard/identity.py assistant/tests/test_identity.py
git commit -m "feat(assistant): 新增钉钉/Git/Jira 三源自动身份识别与本人归属判定"
```

---

### Task 4: AI 自主探索本机项目 `discovery.py`

**Files:**
- Create: `assistant/dashboard/discovery.py`
- Create: `assistant/tests/test_discovery.py`

**Interfaces:**
- Consumes: `platform_compat.run_utf8`, `platform_compat.find_executable`, `platform_compat.normalize_path`
- Produces:
  - `candidate_roots(csm_project_dirs: list[str] | None = None) -> list[dict]`（只返回本机实际存在的候选目录：`[{ path, source: "csm" | "default", selected }]`）
  - `scan_projects(roots: list[str], template_projects: list[dict] | None = None, ignored_paths: list[str] | None = None, existing_paths: list[str] | None = None, max_depth: int = 3) -> list[dict]`（返回按活跃度与匹配度排序的项目分组候选列表）
  - `infer_repo_type(ext_counts: dict, markers: dict) -> tuple[str, list[str]]`（返回 `(type, reasons)`，`type` in `code|art|level|config`）
  - `classify_with_ai(candidates: list[dict], template_projects: list[dict], claude_bin: str | None = None, timeout: int = 60) -> list[dict]`（可选只读 `claude -p` 归类，仅传轻量元数据；失败或无 `claude` 时无损回退启发式结果）
  - `merge_discovered_projects(existing: list[dict], selected_groups: list[dict], ignored_paths: list[str]) -> list[dict]`（增量合并，不覆盖用户已手动编辑的项、不导入已忽略路径）

- [ ] **Step 1: Write the failing test**

编写 `assistant/tests/test_discovery.py`，使用 `tempfile.TemporaryDirectory` 构造真实目录树与 git 仓库，覆盖：
- 跳过敏感与噪声目录（`.ssh`、`.gnupg`、`Keychains`、`node_modules`、`Library`、`Temp`），不跟随目录软链
- 正确识别 `code`（`.cs`/`.ts`）、`art`（`.png`/`.fbx`/`.psd` + `.gitattributes` `filter=lfs`）、`level`（`.unity`/`.prefab`/`.json`）、`config`（`.xlsx`/`.csv`）
- 活跃度排序：近 7 天有提交的仓库排在超过 90 天未提交的 `_backup` 目录之前
- `ignored_paths` 中的目录会被跳过；`existing_paths` 标记 `already_added=True`
- `merge_discovered_projects` 保留已有手动修改的标签/类型/分支，仅新增未添加的仓库
- `classify_with_ai` 在无 `claude` CLI 或返回非 JSON 时安全回退原始启发式结果

- [ ] **Step 2: Run test to verify it fails**

Run: `python3 -m unittest discover -s assistant/tests -p "test_discovery.py" -v`
Expected: FAIL

- [ ] **Step 3: Implement `assistant/dashboard/discovery.py`**

实现阶段一只读扫描 + 启发式归类 + 阶段二可选 AI 只读归类 + 增量合并逻辑；严格 `followlinks=False`、深度上限 `max_depth=3`、不读取任何私钥/env/业务正文。

- [ ] **Step 4: Run test to verify it passes**

Run: `python3 -m unittest discover -s assistant/tests -p "test_discovery.py" -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add assistant/dashboard/discovery.py assistant/tests/test_discovery.py
git commit -m "feat(assistant): 新增本机项目只读自动探索与可选 AI 归类"
```

---

### Task 5: 多仓库模型与「美术 / 关卡 / 配置仓」AI 自主执行适配

**Files:**
- Create: `assistant/dashboard/repo_policy.py`（独立封装仓库类型策略、LFS 模式、二进制文件检测、`.meta` 与 JSON 校验、自动合并守卫，避免继续把 `autorun.py` 写得更臃肿）
- Modify: `assistant/dashboard/autorun.py`（去硬编码 `WT_ROOT`、接入 `repo_policy.py`、支持任务指定 `repo_id`/`repo_type`、用 `platform_compat` 兼容 Windows 进程树与 UTF-8）
- Modify: `assistant/dashboard/agent.py`（移除 `osascript` / macOS 专属 `open`，改走 `platform_compat.emit_notification` 与跨平台深链/降级）
- Create: `assistant/tests/test_repo_policy.py`

**Interfaces:**
- Produces (`repo_policy.py`):
  - `REPO_TYPES = ("code", "art", "level", "config")`
  - `BINARY_EXTS`: `.png`, `.jpg`, `.jpeg`, `.tga`, `.psd`, `.fbx`, `.blend`, `.prefab`, `.unity`, `.asset`, `.mat`, `.anim`, `.controller`, `.mp3`, `.wav`, `.ogg`, `.dll`, `.so`, `.dylib`, `.aar`, `.zip`, `.bytes` 等（注：纯文本 YAML `.unity`/`.prefab`/`.asset` 仍视场景提示编辑器验收，图片/模型/音频等真二进制强制人工确认）
  - `normalize_repo(raw: dict, default_type: str = "code") -> dict`（兼容旧单路径 string 与新多仓库 dict）
  - `effective_lfs_env(repo: dict) -> dict`（`skip` 返回 `{"GIT_LFS_SKIP_SMUDGE": "1"}`；`on_demand` / `full` 返回 `{}`）
  - `should_run_compile_check(repo: dict, global_enabled: bool) -> bool`（仅 `type == "code"` 且 `compile_cs` 在 `checks` 中时返回 `True`）
  - `can_auto_merge(repo: dict, changed_files: list[str], global_level: str) -> tuple[bool, str]`（非 `L1`、`allow_auto_merge=False` 或 `art`/`level` 仓库存在二进制改动时返回 `(False, reason)`）
  - `run_repo_checks(repo: dict, worktree: str, changed_files: list[str]) -> list[dict]`（支持 `unity_meta` 配对校验与 `json_valid` 格式校验）
  - `summarize_changes(worktree: str, base_sha: str, changed_files: list[str]) -> dict`（输出文本 diff 摘要 + 二进制变更列表含前后文件大小与类型分布）
  - `route_repo_for_request(repos: list[dict], text: str) -> dict | None`（按需求关键词推荐 `art`/`level`/`config`/`code` 仓库）

- [ ] **Step 1: Write the failing test**

编写 `assistant/tests/test_repo_policy.py`，覆盖：
- `normalize_repo` 兼容旧字符串路径并补全 `type`/`lfs_mode`/`checks`/`allow_auto_merge`
- `should_run_compile_check` 对 `art` / `level` / `config` 一律返回 `False`
- `can_auto_merge`：即便 `global_level="L1"`，`art` 仓库改了 `.png` 或 `.fbx`、或 `allow_auto_merge=False`，必须返回 `(False, ...)` 强制人工确认
- `run_repo_checks` 的 `unity_meta` 检查能捕获「新增资源缺少 `.meta`」，`json_valid` 能捕获语法错误的 `.json`
- `route_repo_for_request`：含「关卡/prefab」优先选 `level`，含「美术/图标/动画」优先选 `art`，含「改表/配置」优先选 `config`，含「报错/崩溃」优先选 `code`
- `effective_lfs_env`：`code` 默认 `skip`，`art`/`level` 默认 `on_demand`

- [ ] **Step 2: Run test to verify it fails**

Run: `python3 -m unittest discover -s assistant/tests -p "test_repo_policy.py" -v`
Expected: FAIL

- [ ] **Step 3: Implement `repo_policy.py` and integrate into `autorun.py` / `agent.py`**

将 `autorun.py` 中硬编码的 `WT_ROOT` 改为从初始化配置注入（默认 `DATA_DIR/worktrees`）；创建 worktree 时使用 `repo_policy.effective_lfs_env(repo)`；编译检查前走 `should_run_compile_check` 并附加 `run_repo_checks` 结果；L1 自动合并前走 `can_auto_merge`；审阅卡片数据附加 `change_summary`；`agent.py` 通知改走 `platform_compat.emit_notification`。

- [ ] **Step 4: Run test to verify it passes**

Run: `python3 -m unittest discover -s assistant/tests -p "test_repo_policy.py" -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add assistant/dashboard/repo_policy.py assistant/dashboard/autorun.py assistant/dashboard/agent.py assistant/tests/test_repo_policy.py
git commit -m "feat(assistant): 支持多仓库模型及美术/关卡/配置仓 AI 自主执行守卫"
```

---

### Task 6: 后端服务 `server.py` 与 `monitor_dws.py` 跨平台与个人化改造

**Files:**
- Modify: `assistant/dashboard/server.py`
- Modify: `assistant/monitor_dws.py`
- Modify: `assistant/dashboard/health.py`、`assistant/dashboard/jenkins.py`、`assistant/dashboard/extras.py`、`assistant/dashboard/reply.py`、`assistant/dashboard/weekly.py`、`assistant/dashboard/cardapprove.py`（仅去硬编码路径/macOS 调用、统一走 `platform_compat.run_utf8` 与注入的数据目录/凭证）
- Create: `assistant/tests/test_server_integration.py`

**Interfaces:**
- 环境变量约定（由 Electron `assistant-host.js` 注入，命令行无密钥）：
  - `CSM_ASSISTANT_DATA`: 本机个人数据目录（`DATA_DIR/dingtalk-assistant`）
  - `CSM_ASSISTANT_PORT`: 监听端口（默认 `8787`）
  - `CSM_NOTIFY_URL`: Electron 主进程通知回调 URL（`http://127.0.0.1:<ipcPort>/notify`）
  - `CSM_FOCUS_URL`: Electron 唤醒 CSM 主窗口定位项目/表回调 URL（`http://127.0.0.1:<ipcPort>/csm/focus`）
  - `JIRA_API_TOKEN` / `JENKINS_TOKEN` / `JENKINS_USER` / `JENKINS_URL`: 运行时内存中注入
- 新增/增强 HTTP API（均只绑 `127.0.0.1` + `Origin` 校验）：
  - `GET /api/identity` / `POST /api/identity`（读取/刷新/更新个人别名与角色预设）
  - `POST /api/jira/verify`（使用传入或当前内存 token 实时调 `/rest/api/2/myself` 并回显身份，不落盘明文）
  - `GET /api/projects` / `POST /api/projects` / `PUT /api/projects/:name` / `DELETE /api/projects/:name`（完整多仓库 CRUD，绝不删磁盘文件）
  - `POST /api/projects/discover/roots`（返回本机存在的候选扫描目录）
  - `POST /api/projects/discover/scan`（执行只读快扫 + 可选 AI 归类）
  - `POST /api/projects/discover/apply`（确认导入勾选项目与更新忽略列表）
  - `POST /api/csm/focus`（转发 `{ project, query }` 给 `CSM_FOCUS_URL` 唤醒主窗口定位表）
  - `GET /api/env/status`（返回 `platform_compat.detect_cli_status()` 与 `dws` 授权状态摘要）
  - `GET /api/health`（兼容既有字段，补充个人隔离状态与跨平台项）
- 改造要点：
  - 移除 `jira_token()` 中的 `/usr/bin/security` 调用，改为仅读运行时注入环境变量
  - 移除 `WIDGET_PLIST` / `launchctl` 相关调用与 `server.py:1458` 写死的「Unity 手游项目的程序负责人」文案，改用 `identity.py` 角色预设
  - `server.py` 与 `monitor_dws.py` 所有数据文件统一读写 `CSM_ASSISTANT_DATA`，首次启动从 `assistant/templates/` 拷贝初始化（不含密钥/绝对路径）
  - Jira / 承诺 / 需求 / 周报 / Token 统计全部使用 `identity.my_names` 与 `currentUser()`，团队 `weekly` 显式标记 `readonly_shared: true`

- [ ] **Step 1: Write the failing test**

编写 `assistant/tests/test_server_integration.py`，使用临时 `CSM_ASSISTANT_DATA` 目录启动 `server.py` 于随机端口，覆盖：
- `GET /api/projects` 初始读取团队模板且不含任何本机绝对路径
- `POST /api/projects` → `PUT /api/projects/:name` → `DELETE /api/projects/:name`（确认删除仅移除配置，临时目录本身仍在磁盘上）
- `POST /api/projects/discover/scan` + `apply` 完成扫描与勾选导入，重扫不会重复导入已忽略路径
- `GET /api/identity` / `POST /api/identity` 正常保存 `role` 与 `aliases`
- 任何接口返回的响应体中均不出现注入的 `JIRA_API_TOKEN` 明文

- [ ] **Step 2: Run test to verify it fails**

Run: `python3 -m unittest discover -s assistant/tests -p "test_server_integration.py" -v`
Expected: FAIL

- [ ] **Step 3: 改造 `server.py`、`monitor_dws.py` 及相关模块**

按上述接口与约束逐一完成改造，并把跨模块 `subprocess.run` 统一替换/兼容 UTF-8。

- [ ] **Step 4: Run all Python tests**

Run: `python3 -m unittest discover -s assistant/tests -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add assistant/
git commit -m "feat(assistant): 改造后端支持个人隔离、项目管理 CRUD 与项目探索 API"
```

---

### Task 7: Electron 托管宿主与跨平台安全存储 `electron/assistant-host.js`

**Files:**
- Create: `electron/assistant-host.js`
- Create: `electron/assistant-preload.js`
- Modify: `electron/main.js`
- Modify: `electron/preload.js`
- Create: `test/assistant-host.test.js`

**Interfaces:**
- Produces (`electron/assistant-host.js`):
  - `createAssistantHost({ app, BrowserWindow, dialog, shell, Notification, safeStorage, dataDir, assistantDir, getCsmProjects, onFocusCsmProject, log })`:
    - `openWindow() -> Promise<{ ok, url, mode }>`（单例 `BrowserWindow`，最小化时恢复并聚焦；自动按需启动托管服务或连接外部旧版 8787 提示用户选择）
    - `getStatus() -> Promise<object>`（返回运行态、端口、Python/`dws`/`git`/`claude` 检测结果、`dws` 授权状态、Jira 配置状态、是否检测到外部旧实例）
    - `startMonitor() -> Promise<object>` / `stopMonitor() -> Promise<object>`
    - `runDwsLogin({ device?: boolean }) -> Promise<object>`（拉起 `dws auth login --recommend` 或 `--device`，实时转发进度/设备码事件到窗口）
    - `saveSecret(key: 'jira_token' | 'jenkins_token', value: string) -> { ok, error? }` / `getSecret(key)` / `clearSecret(key)`（`safeStorage` 加密存 `DATA_DIR/dingtalk-assistant/secrets.json`）
    - `verifyAndSaveJiraToken({ jiraBase, token }) -> Promise<{ ok, user?, error? }>`
    - `pickFolder(startDir?: string) -> Promise<{ path?: string, cancelled?: boolean }>`
    - `installDws() -> Promise<{ ok, output }>`（引导安装 `npm i -g dingtalk-workspace-cli`）
    - `dispose() -> void`（退出 CSM 时调用，关闭回调服务并终止 `server.py` 与 `monitor_dws.py` 进程树）
- IPC 通道（`electron/main.js` 注册，`preload.js` & `assistant-preload.js` 最小暴露）：
  - `assistant:open-window`、`assistant:get-status`、`assistant:start`、`assistant:stop`
  - `assistant:dws-login`、`assistant:dws-install`、`assistant:pick-folder`
  - `assistant:jira-save`、`assistant:jira-clear`、`assistant:csm-projects`、`assistant:focus-csm`

- [ ] **Step 1: Write the failing test**

编写 `test/assistant-host.test.js`，注入 mock `safeStorage`、`BrowserWindow`、`spawn`，覆盖：
- `safeStorage` 加密读写：磁盘 `secrets.json` 中绝不包含明文 token
- `safeStorage.isEncryptionAvailable() === false` 时返回 `{ ok: false }` 且不写入明文
- `secrets.json` 损毁时安全降级为空对象不崩溃
- 检测到外部旧版 `127.0.0.1:8787` 在线（含 `<title>钉钉私人助手</title>`）时，状态报告 `externalDetected: true`，不冲突抢端口
- `openWindow()` 两次调用仅创建一个 `BrowserWindow`，第二次只调用 `focus()`
- `dispose()` 终止所有受管子进程且关闭本机回调 HTTP 服务

- [ ] **Step 2: Run test to verify it fails**

Run: `node --test test/assistant-host.test.js`
Expected: FAIL

- [ ] **Step 3: Implement `assistant-host.js`, `assistant-preload.js`, and wire into `main.js` / `preload.js`**

实现宿主管理器、本机通知/CSM 聚焦回调 HTTP 服务（仅绑 `127.0.0.1:0`）、`before-quit` 清理逻辑，以及子窗口 `setWindowOpenHandler` / `will-navigate` 拦截（外链一律交 `shell.openExternal`）。

- [ ] **Step 4: Run test to verify it passes**

Run: `node --test test/assistant-host.test.js`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add electron/assistant-host.js electron/assistant-preload.js electron/main.js electron/preload.js test/assistant-host.test.js
git commit -m "feat(electron): 新增钉钉私人助手独立子窗口宿主与安全凭证管理"
```

---

### Task 8: CSM 主界面入口与定位联动

**Files:**
- Modify: `public/index.html`（将 `#btn-dingtalk-console` 改为常驻，移除 `hidden`）
- Modify: `public/dingtalk-assistant-ui.js`（Electron 下点击调用 `window.electronBridge.assistant.openWindow()`；纯浏览器模式提示或回退检测本机服务）
- Modify: `public/style.css`（确认常驻按钮视觉协调）
- Modify: `public/app.js`（在 `window.CSM` 上新增 `focusProjectAndSearch({ project, query })` 并监听来自主进程的 `assistant:focus-csm`）
- Test: `test/dingtalk-assistant.test.js`（保留对旧探测工具的兼容测试并更新接口断言）

**Interfaces:**
- Consumes: `window.electronBridge.assistant.openWindow()`, `window.electronBridge.onFocusCsm`
- Produces: `window.CSM.focusProjectAndSearch({ project, query })`

- [ ] **Step 1: Write test for `focusProjectAndSearch` match helper**

在 `lib/dingtalk-assistant.js` 抽一个纯函数 `findMatchingCsmProject(projects, targetName)`（按名称/目录 basename/不区分大小写匹配），并在 `test/dingtalk-assistant.test.js` 补充单元测试。

- [ ] **Step 2: Run test to verify it fails**

Run: `node --test test/dingtalk-assistant.test.js`
Expected: FAIL

- [ ] **Step 3: Implement changes in `lib/dingtalk-assistant.js`, `public/index.html`, `public/dingtalk-assistant-ui.js`, `public/app.js`**

- `#btn-dingtalk-console` 改为常驻可见，点击调用 Electron 独立窗口；不再依赖 8787 探测才显示。
- `app.js` 接收主进程转发的 `{ project, query }` 后切换标签到匹配项目并填入搜索框触发过滤。

- [ ] **Step 4: Run test to verify it passes**

Run: `node --test test/dingtalk-assistant.test.js`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add lib/dingtalk-assistant.js public/index.html public/style.css public/dingtalk-assistant-ui.js public/app.js server.js test/dingtalk-assistant.test.js
git commit -m "feat(ui): 将 CSM 顶栏钉钉助手改为常驻独立窗口入口并支持项目定位联动"
```

---

### Task 9: 助手控制台前端改造（引导、身份、探索、CRUD、多仓库审批）

**Files:**
- Modify: `assistant/dashboard/index.html`

**Interfaces:**
- Consumes: Task 6 的 `/api/env/status`、`/api/identity`、`/api/jira/verify`、`/api/projects*`、`/api/projects/discover/*`、`/api/csm/focus` 与 Task 7 的 `window.assistantBridge`（`getStatus`, `runDwsLogin`, `installDws`, `saveJira`, `clearJira`, `pickFolder`, `focusCsm`）

- [ ] **Step 1: 新增「环境检查与授权引导」弹层 / 首屏视图**
  - 按步骤展示：Python 3 → `dws` CLI 安装与一键安装 → 钉钉 `dws auth login`（支持 `--device` 设备码备选）→ Jira PAT 连接（含「打开 Jira Token 页面 ↗」、兜底资料页链接、粘贴校验与身份回显）→ 角色预设选择（策划/关卡 或 程序）→ 一键进入项目探索。
  - 已完成项自动打勾跳过；后续可在「⚙ 设置」中随时重新打开。

- [ ] **Step 2: 新增「我的身份」与「项目管理 + AI 自主探索」页面**
  - 展示自动获取的钉钉/Git/Jira 身份、编辑常用别名与角色预设、配置 worktree 默认根目录。
  - 项目列表支持新增项目、追加/编辑多仓库（原生选目录、选 `code`/`art`/`level`/`config`、分支、`lfs_mode`、规则、自动合并开关）、移除/忽略项目（明确提示绝不删磁盘文件）。
  - 「探索本机项目」弹层：勾选扫描目录、可选「使用 AI 智能归类」开关、展示按项目分组的候选清单及判定依据、勾选确认导入。

- [ ] **Step 3: 适配多仓库 AI 自主执行与 CSM 联动**
  - 派活弹窗支持选择目标仓库（按关键词自动预选推荐仓库），展示该仓库类型与 LFS/校验策略。
  - 审批卡片对 `art`/`level` 仓库展示变更文件清单、类型分布、二进制前后大小与「需在编辑器中验收 / 已自动降级为人工确认合并」提示；文本文件仍支持 diff 预览。
  - 需求卡片增加「在 CSM 中打开 ↗」按钮，调用 `/api/csm/focus`。
  - 角色预设为 `designer` 时保留 AI 自主执行，默认折叠偏运维的 Jenkins 日志诊断与 `device-qa` 区域。

- [ ] **Step 4: 静态语法检查（JS 语法与必需元素 ID）**

Run:
```bash
python3 -c '
import re, subprocess, tempfile
html = open("assistant/dashboard/index.html", encoding="utf-8").read()
scripts = re.findall(r"<script[^>]*>([\s\S]*?)</script>", html)
for i, s in enumerate(scripts):
    if not s.strip(): continue
    with tempfile.NamedTemporaryFile("w", suffix=".js", encoding="utf-8") as f:
        f.write(s); f.flush()
        subprocess.run(["node", "--check", f.name], check=True)
print(f"OK: {len(scripts)} inline scripts syntax verified")
'
```
Expected: `OK: ... inline scripts syntax verified`

- [ ] **Step 5: Commit**

```bash
git add assistant/dashboard/index.html
git commit -m "feat(assistant-ui): 增加授权引导、项目管理 CRUD、本机项目探索与多仓库审批界面"
```

---

### Task 10: 全量回归、mac-arm64 打包验证与切换说明

**Files:**
- Modify: `docs/superpowers/specs/2026-12-19-dingtalk-assistant-integration-design.md`（仅在验证发现实现细节微调时同步记录）
- Modify: `README.md`（补充钉钉私人助手集成说明、Windows/Mac 成员首次使用指引与停用旧 `/Volumes/Work/DingDing` 切换步骤）

- [ ] **Step 1: 运行全部 Node 与 Python 自动化测试**

Run:
```bash
npm test && python3 -m unittest discover -s assistant/tests -v
```
Expected: 全部测试 PASS（0 失败）

- [ ] **Step 2: 执行 mac-arm64 打包验证并确认 `assistant/` 已打进包外资源目录**

Run:
```bash
npx electron-builder --mac --arm64 --dir --publish never && ls -la dist/mac-arm64/CSM.app/Contents/Resources/assistant/
```
Expected: 目录存在且包含 `monitor_dws.py`、`dashboard/`、`templates/`，不含 `__pycache__`、密钥或个人运行态文件。

- [ ] **Step 3: 重启 `dist/mac-arm64/CSM.app` 实机冒烟验证**
  - 检查 CSM 顶栏常驻「钉钉助手」按钮；
  - 点击弹出独立原生窗口（无系统浏览器打开），验证外部链接仍走系统浏览器；
  - 验证环境检测显示 `Python 3`、`dws` 登录态、Git 用户名；
  - 验证项目探索扫描本机目录与 CRUD（确认后可编辑/移除）；
  - 验证关闭助手窗口后监控进程仍在后台；退出 CSM 后无残留 Python 子进程。

- [ ] **Step 4: 更新 `README.md` 并提交**

```bash
git add README.md
git commit -m "docs: 补充 CSM 内置钉钉私人助手使用与迁移说明"
```
