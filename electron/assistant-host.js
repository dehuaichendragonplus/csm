'use strict';
const fs = require('node:fs');
const path = require('node:path');
const http = require('node:http');
const { spawn, execFileSync } = require('node:child_process');
const { findAvailablePort, isPortAvailable } = require('../lib/port-scanner');
const { probeDingTalkAssistant } = require('../lib/dingtalk-assistant');

const DEFAULT_PORT = 8787;
const READY_TIMEOUT_MS = 12000;
const BUSY_PORT_WAIT_MS = 5000;
const MIN_WIN_WIDTH = 720;
const MIN_WIN_HEIGHT = 480;

function clampBoundsToWorkArea(bounds, workArea, minW = MIN_WIN_WIDTH, minH = MIN_WIN_HEIGHT) {
  if (!workArea || !workArea.width || !workArea.height) {
    return {
      width: Math.max(minW, (bounds && bounds.width) || 1280),
      height: Math.max(minH, (bounds && bounds.height) || 840)
    };
  }
  const wx = Number(workArea.x) || 0;
  const wy = Number(workArea.y) || 0;
  const ww = Number(workArea.width);
  const wh = Number(workArea.height);
  const effMinW = Math.min(minW, ww);
  const effMinH = Math.min(minH, wh);
  const rawW = bounds && Number.isFinite(bounds.width) ? bounds.width : Math.min(1280, Math.round(ww * 0.9));
  const rawH = bounds && Number.isFinite(bounds.height) ? bounds.height : Math.min(840, Math.round(wh * 0.9));
  const width = Math.max(effMinW, Math.min(ww, Math.round(rawW)));
  const height = Math.max(effMinH, Math.min(wh, Math.round(rawH)));
  let x = bounds && Number.isFinite(bounds.x) ? Math.round(bounds.x) : wx + Math.round((ww - width) / 2);
  let y = bounds && Number.isFinite(bounds.y) ? Math.round(bounds.y) : wy + Math.round((wh - height) / 2);
  if (x + width > wx + ww) x = wx + ww - width;
  if (y + height > wy + wh) y = wy + wh - height;
  if (x < wx) x = wx;
  if (y < wy) y = wy;
  return { x, y, width, height };
}

function killProcessTree(proc) {
  if (!proc || proc.killed || !proc.pid) return;
  try {
    if (process.platform === 'win32') {
      spawn('taskkill', ['/PID', String(proc.pid), '/T', '/F'], { stdio: 'ignore', windowsHide: true });
      return;
    }
    try { process.kill(-proc.pid, 'SIGTERM'); } catch (_) { proc.kill('SIGTERM'); }
    setTimeout(() => {
      try { process.kill(-proc.pid, 0); process.kill(-proc.pid, 'SIGKILL'); } catch (_) { /* already exited */ }
    }, 2500).unref();
  } catch (_) { /* ignore */ }
}

function wrapWinCmd(bin, args) {
  if (process.platform === 'win32' && /\.(cmd|bat)$/i.test(bin)) {
    return { bin: process.env.ComSpec || 'cmd.exe', args: ['/d', '/s', '/c', bin, ...args] };
  }
  return { bin, args };
}

function findCommand(candidates, extraArgs = ['--version']) {
  for (const cand of candidates) {
    try {
      const rawArgs = Array.isArray(cand) ? cand.slice(1) : extraArgs;
      const rawBin = Array.isArray(cand) ? cand[0] : cand;
      const { bin, args } = wrapWinCmd(rawBin, rawArgs);
      const out = execFileSync(bin, args, {
        encoding: 'utf8',
        timeout: 4000,
        stdio: ['ignore', 'pipe', 'pipe'],
        windowsHide: true
      });
      return { available: true, bin: rawBin, prefixArgs: Array.isArray(cand) ? cand.slice(1) : [], version: (out || '').trim().split(/\r?\n/)[0] || '' };
    } catch (_) { /* try next */ }
  }
  return { available: false, bin: '', prefixArgs: [], version: '' };
}

function detectPython() {
  const candidates = process.platform === 'win32'
    ? [['py', '-3', '--version'], 'python', 'python3']
    : ['python3', 'python'];
  for (const c of candidates) {
    const bin = Array.isArray(c) ? c[0] : c;
    const prefix = Array.isArray(c) ? [c[1]] : [];
    const args = [...prefix, '-c', 'import sys; print(sys.version.split()[0])'];
    try {
      const ver = execFileSync(bin, args, {
        encoding: 'utf8',
        timeout: 4000,
        stdio: ['ignore', 'pipe', 'pipe'],
        windowsHide: true
      }).trim();
      const parts = ver.split('.').map(n => parseInt(n, 10));
      if (parts[0] > 3 || (parts[0] === 3 && parts[1] >= 10)) {
        return { available: true, bin, prefixArgs: prefix, version: `Python ${ver}` };
      }
    } catch (_) { /* continue */ }
  }
  return { available: false, bin: '', prefixArgs: [], version: '' };
}

function dueMinLocal(dueStr) {
  if (!dueStr) return 99999;
  const d = new Date(String(dueStr).replace(' ', 'T'));
  if (Number.isNaN(d.getTime())) return 99999;
  return (d.getTime() - Date.now()) / 60000;
}

/**
 * 与 assistant/dashboard/index.html 的 #nb-overview / buildDecideItems / groupReqs 保持同一统计口径。
 */
function summarizePendingFromData(payload) {
  const d = payload && typeof payload === 'object' ? payload : {};
  const myProjs = Array.isArray(d.my_projects) ? d.my_projects : [];
  const projSet = new Set(myProjs);
  const isMyProj = p => !projSet.size || projSet.has(p || '');

  let decide = 0;
  const tasks = (d.auto && Array.isArray(d.auto.tasks)) ? d.auto.tasks : [];
  for (const t of tasks) {
    if (!isMyProj(t.project)) continue;
    if (t.status === 'awaiting' || t.status === 'review' || t.status === 'error') decide++;
  }
  const desk = (d.desk && Array.isArray(d.desk.items)) ? d.desk.items : [];
  for (const i of desk) {
    if (i.status === 'confirm' && isMyProj(i.project)) decide++;
  }
  const reopens = (d.reopens && Array.isArray(d.reopens.items)) ? d.reopens.items : [];
  for (const r of reopens) {
    if (r.state === 'pending' && isMyProj(r.project)) decide++;
  }
  const uploads = (d.feeds && Array.isArray(d.feeds.uploads)) ? d.feeds.uploads : [];
  for (const u of uploads) {
    if (isMyProj(u.project) && u.collision) decide++;
  }
  const openPromises = (d.promises && Array.isArray(d.promises.open)) ? d.promises.open : [];
  for (const p of openPromises) {
    if (dueMinLocal(p.due) <= 60) decide++;
  }
  const openWaits = (d.waits && Array.isArray(d.waits.open)) ? d.waits.open : [];
  for (const w of openWaits) {
    if (dueMinLocal(w.due) < 0) decide++;
  }

  // 和控制台「钉钉新需求」默认视图一致：只数指派给我的（某组需求里任一条消息在 mine.req 里）；
  // 旧版助手没有 mine 字段时退回全量统计
  const mineReq = d.mine && Array.isArray(d.mine.req) ? new Set(d.mine.req) : null;
  const reqRoots = new Set();
  for (const r of Array.isArray(d.requirements) ? d.requirements : []) {
    if (r.show && !r.handled && isMyProj(r.project) && (!mineReq || mineReq.has(r.message_id))) {
      reqRoots.add(r.req_root || r.message_id);
    }
  }
  const reqs = reqRoots.size;

  const buildFailures = (Array.isArray(d.build_groups) ? d.build_groups : [])
    .filter(b => isMyProj(b.project) && b.has_recent_failure).length;
  const jiraMine = (d.jira && Array.isArray(d.jira.mine))
    ? d.jira.mine.filter(j => !j || !j.mapped_project || isMyProj(j.mapped_project)).length
    : 0;

  const total = decide + reqs + jiraMine;     // 入口角标 / 小部件大数字 = 待决定 + 新需求 + 待处理 Jira
  const urgent = decide > 0 || buildFailures > 0;
  const parts = [];
  if (decide > 0) parts.push(`${decide} 项待决定`);
  if (reqs > 0) parts.push(`${reqs} 条新需求`);
  if (buildFailures > 0) parts.push(`${buildFailures} 个构建失败`);
  if (jiraMine > 0) parts.push(`${jiraMine} 条待处理 Jira`);
  const summary = parts.length ? parts.join('、') : '暂无待处理问题';

  return { total, urgent, decide, reqs, buildFailures, jiraMine, summary };
}

function createAssistantHost({
  BrowserWindow,
  dialog,
  shell,
  screen,
  Notification,
  safeStorage,
  appImpl = null,
  dataDir,
  assistantDir,
  preferredPort = DEFAULT_PORT,
  readyTimeoutMs = READY_TIMEOUT_MS,
  getCsmProjects = () => [],
  spawnImpl = spawn,
  killTreeImpl = killProcessTree,
  log = () => {}
}) {
  const assistantDataDir = path.join(dataDir, 'dingtalk-assistant');
  const secretsFile = path.join(assistantDataDir, 'secrets.json');
  const profileFile = path.join(assistantDataDir, 'profile.json');
  const boundsFile = path.join(assistantDataDir, 'window-bounds.json');
  const widgetSettingsFile = path.join(assistantDataDir, 'widget-settings.json');
  const serverScript = path.join(assistantDir, 'dashboard', 'server.py');
  const monitorScript = path.join(assistantDir, 'monitor_dws.py');

  let childWindow = null;
  let widgetWindow = null;
  let widgetPollTimer = null;
  let widgetBoundsTimer = null;
  let serverProc = null;
  let monitorProc = null;
  let notifyServer = null;
  let notifyUrl = '';
  let activeUrl = '';
  let activePort = 0;
  let externalDetected = false;
  let dwsLoginProc = null;
  let claudeLoginProc = null;
  let openingPromise = null;
  let secretsCorrupt = false;
  let userStoppedMonitor = false;
  let boundsTimer = null;

  function ensureDataDir() {
    fs.mkdirSync(assistantDataDir, { recursive: true });
  }

  function loadSecretsMap() {
    try {
      if (!fs.existsSync(secretsFile)) {
        secretsCorrupt = false;
        return {};
      }
      const parsed = JSON.parse(fs.readFileSync(secretsFile, 'utf8'));
      secretsCorrupt = false;
      return parsed && typeof parsed === 'object' ? parsed : {};
    } catch (_) {
      secretsCorrupt = true;
      try { fs.copyFileSync(secretsFile, `${secretsFile}.bak`); } catch (__) { /* ignore */ }
      return {};
    }
  }

  function saveSecretsMap(map) {
    ensureDataDir();
    const tmp = `${secretsFile}.tmp`;
    fs.writeFileSync(tmp, JSON.stringify(map, null, 2) + '\n', { encoding: 'utf8', mode: 0o600 });
    fs.renameSync(tmp, secretsFile);
  }

  function saveSecret(key, value) {
    if (!key) return { ok: false, error: '缺少密钥名称' };
    if (!safeStorage || typeof safeStorage.isEncryptionAvailable !== 'function' || !safeStorage.isEncryptionAvailable()) {
      return { ok: false, error: '系统加密存储不可用，已拒绝明文保存' };
    }
    try {
      const map = loadSecretsMap();
      const enc = safeStorage.encryptString(String(value || ''));
      map[key] = enc.toString('base64');
      saveSecretsMap(map);
      return { ok: true };
    } catch (err) {
      return { ok: false, error: err && err.message || '加密保存失败' };
    }
  }

  function getSecret(key) {
    if (!key || !safeStorage || typeof safeStorage.isEncryptionAvailable !== 'function' || !safeStorage.isEncryptionAvailable()) {
      return '';
    }
    try {
      const map = loadSecretsMap();
      const b64 = map[key];
      if (!b64 || typeof b64 !== 'string') return '';
      return safeStorage.decryptString(Buffer.from(b64, 'base64'));
    } catch (_) {
      return '';
    }
  }

  function clearSecret(key) {
    try {
      const map = loadSecretsMap();
      delete map[key];
      saveSecretsMap(map);
      return { ok: true };
    } catch (err) {
      return { ok: false, error: err && err.message || '清除失败' };
    }
  }

  function patchProfileFile(mutator) {
    try {
      let prof = {};
      if (fs.existsSync(profileFile)) {
        const parsed = JSON.parse(fs.readFileSync(profileFile, 'utf8'));
        if (parsed && typeof parsed === 'object') prof = parsed;
      }
      mutator(prof);
      ensureDataDir();
      const tmp = `${profileFile}.tmp`;
      fs.writeFileSync(tmp, JSON.stringify(prof, null, 2) + '\n', 'utf8');
      fs.renameSync(tmp, profileFile);
      return true;
    } catch (_) {
      return false;
    }
  }

  function loadBounds() {
    let saved = null;
    try {
      const b = JSON.parse(fs.readFileSync(boundsFile, 'utf8'));
      if (b && Number.isFinite(b.width) && Number.isFinite(b.height)) saved = b;
    } catch (_) { /* ignore */ }
    let workArea = null;
    if (screen && typeof screen.getDisplayMatching === 'function' && saved) {
      try { workArea = screen.getDisplayMatching(saved).workArea; } catch (_) { /* ignore */ }
    }
    if (!workArea && screen && typeof screen.getPrimaryDisplay === 'function') {
      try { workArea = screen.getPrimaryDisplay().workArea; } catch (_) { /* ignore */ }
    }
    return clampBoundsToWorkArea(saved, workArea);
  }

  function saveBounds(win, immediate = false) {
    if (!win || win.isDestroyed()) return;
    const write = () => {
      try {
        if (win.isDestroyed()) return;
        ensureDataDir();
        fs.writeFileSync(boundsFile, JSON.stringify(win.getBounds()), 'utf8');
      } catch (_) { /* ignore */ }
    };
    if (boundsTimer) { clearTimeout(boundsTimer); boundsTimer = null; }
    if (immediate) return write();
    boundsTimer = setTimeout(() => { boundsTimer = null; write(); }, 250);
    if (typeof boundsTimer.unref === 'function') boundsTimer.unref();
  }

  function showNativeNotification({ title, body }) {
    if (!Notification || !Notification.isSupported || !Notification.isSupported()) return false;
    try {
      const n = new Notification({ title: title || '钉钉私人助手', body: body || '' });
      if (typeof n.on === 'function') {
        n.on('click', () => openWindow().catch(() => {}));
      }
      n.show();
      return true;
    } catch (err) {
      log(`[assistant] notification failed: ${err && err.message}`);
      return false;
    }
  }

  async function ensureNotifyServer() {
    if (notifyServer && notifyUrl) return notifyUrl;
    notifyServer = http.createServer((req, res) => {
      if (req.method === 'POST' && req.url === '/notify') {
        let raw = '';
        req.on('data', chunk => { raw += chunk; if (raw.length > 64 * 1024) req.destroy(); });
        req.on('end', () => {
          try { showNativeNotification(JSON.parse(raw || '{}')); } catch (_) { /* ignore */ }
          res.writeHead(200, { 'Content-Type': 'application/json' });
          res.end('{"ok":true}');
        });
        return;
      }
      res.writeHead(404);
      res.end();
    });
    await new Promise(resolve => notifyServer.listen(0, '127.0.0.1', resolve));
    const addr = notifyServer.address();
    notifyUrl = `http://127.0.0.1:${addr.port}/notify`;
    return notifyUrl;
  }

  function buildChildEnv(port) {
    const env = {
      ...process.env,
      PYTHONUTF8: '1',
      PYTHONIOENCODING: 'utf-8',
      CSM_ASSISTANT_DATA: assistantDataDir,
      CSM_ASSISTANT_PORT: String(port),
      CSM_NOTIFY_URL: notifyUrl
    };
    const jiraTok = getSecret('jira_token');
    if (jiraTok) env.JIRA_API_TOKEN = jiraTok;
    else delete env.JIRA_API_TOKEN;
    const jiraBase = getSecret('jira_base');
    if (jiraBase) env.JIRA_BASE = jiraBase;
    else delete env.JIRA_BASE;
    const jenkinsTok = getSecret('jenkins_token');
    if (jenkinsTok) env.JENKINS_TOKEN = jenkinsTok;
    else { delete env.JENKINS_TOKEN; delete env.MCP_JENKINS_API_TOKEN; }
    const jenkinsUrl = getSecret('jenkins_url');
    if (jenkinsUrl) env.JENKINS_URL = jenkinsUrl;
    else { delete env.JENKINS_URL; delete env.MCP_JENKINS_URL; }
    const jenkinsUser = getSecret('jenkins_user');
    if (jenkinsUser) env.JENKINS_USER = jenkinsUser;
    else { delete env.JENKINS_USER; delete env.MCP_JENKINS_USER; }
    return env;
  }

  // 复用「后台服务开机自启」拉起的后台时，把 safeStorage 解密后的凭证与本 App 的通知地址补交过去。
  // 只写不读、仅白名单字段、需数据目录里的本机密钥（0600）；凭证不落盘、不进钥匙串。
  async function attachExternal() {
    if (!activeUrl) return { ok: false };
    let key = '';
    try {
      key = fs.readFileSync(path.join(assistantDataDir, 'host_key'), 'utf8').trim();
    } catch (_) {
      return { ok: false, error: 'no host key' };
    }
    if (!/^[0-9a-f]{64}$/.test(key)) return { ok: false, error: 'bad host key' };
    try { await ensureNotifyServer(); } catch (_) { /* ignore */ }
    const env = {
      JIRA_API_TOKEN: getSecret('jira_token'),
      JIRA_BASE: getSecret('jira_base'),
      JENKINS_TOKEN: getSecret('jenkins_token'),
      JENKINS_URL: getSecret('jenkins_url'),
      JENKINS_USER: getSecret('jenkins_user'),
      CSM_NOTIFY_URL: notifyUrl || ''
    };
    let resp = null;
    try {
      resp = await fetch(`${activeUrl.replace(/\/+$/, '')}/api/host/attach`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-CSM-Host-Key': key },
        body: JSON.stringify({ env }),
        signal: AbortSignal.timeout(3000)
      });
      const js = await resp.json().catch(() => ({}));
      log(`[assistant] attach external backend: status=${resp.status} changed=${(js.changed || []).join(',')}`);
      return { ok: resp.ok };
    } catch (err) {
      log(`[assistant] attach external backend failed: ${err && err.message}`);
      return { ok: false };
    }
  }

  async function waitForServer(url, timeoutMs = readyTimeoutMs) {
    const deadline = Date.now() + timeoutMs;
    while (Date.now() < deadline) {
      const probe = await probeDingTalkAssistant({ url, timeoutMs: 500 });
      if (probe.online) return true;
      await new Promise(r => setTimeout(r, 250));
    }
    return false;
  }

  async function drainResp(resp) {
    try {
      if (resp && resp.body && !resp.bodyUsed) await resp.body.cancel();
    } catch (_) { /* ignore */ }
  }

  async function hasCsmShell(baseUrl) {
    let resp = null;
    try {
      resp = await fetch(`${baseUrl.replace(/\/+$/, '')}/csm-shell.js`, {
        cache: 'no-store',
        signal: AbortSignal.timeout(600)
      });
      return resp.ok;
    } catch (_) {
      return false;
    } finally {
      await drainResp(resp);
    }
  }

  async function ensureBackend({ forceIsolated = false } = {}) {
    if (!forceIsolated && activeUrl) {
      const alive = await probeDingTalkAssistant({ url: activeUrl, timeoutMs: 500 });
      if (alive.online) return { ok: true, url: activeUrl, externalDetected };
    }
    let legacyOnPreferred = false;
    if (!forceIsolated) {
      const preferredUrl = `http://127.0.0.1:${preferredPort}/`;
      let existing = await probeDingTalkAssistant({ url: preferredUrl, timeoutMs: 600 });
      // 端口被占但没应答：多半是开机自启服务的后台正在启动。等它一下，别急着换端口再起一个（两个后台会同时收消息）
      if (!existing.online && !(await isPortAvailable(preferredPort)) && await waitForServer(preferredUrl, Math.min(BUSY_PORT_WAIT_MS, readyTimeoutMs))) {
        existing = { online: true, url: preferredUrl };
      }
      if (existing.online) {
        const integrated = await hasCsmShell(existing.url);
        if (integrated) {
          activeUrl = existing.url;
          activePort = preferredPort;
          externalDetected = true;
          log(`[assistant] detected integrated external instance at ${activeUrl}`);
          await attachExternal();
          return { ok: true, url: activeUrl, externalDetected: true };
        }
        // 旧版独立服务缺少 /csm-shell.js：自动在下一个空闲端口拉起 CSM 内置的新版后台，避免一直看到老界面
        legacyOnPreferred = true;
        log(`[assistant] legacy instance detected at ${existing.url}, starting bundled assistant on isolated port`);
      }
    }
    const py = detectPython();
    if (!py.available) {
      return { ok: false, error: '未检测到 Python 3.10+，请先安装 Python 后再打开钉钉私人助手。' };
    }
    ensureDataDir();
    await ensureNotifyServer();
    const startPort = (forceIsolated || legacyOnPreferred) ? preferredPort + 1 : preferredPort;
    const port = await findAvailablePort(startPort);
    const url = `http://127.0.0.1:${port}/`;
    const proc = spawnImpl(py.bin, [...py.prefixArgs, serverScript], {
      cwd: path.dirname(serverScript),
      env: buildChildEnv(port),
      stdio: ['ignore', 'pipe', 'pipe'],
      detached: process.platform !== 'win32',
      windowsHide: true
    });
    serverProc = proc;
    proc.stdout && proc.stdout.on('data', d => log(`[assistant:srv] ${String(d).trim()}`));
    proc.stderr && proc.stderr.on('data', d => log(`[assistant:srv:err] ${String(d).trim()}`));
    proc.on('exit', code => {
      log(`[assistant] server exited code=${code}`);
      if (serverProc !== proc) return;      // 主动停掉 / 换掉的不算
      serverProc = null;
      if (activeUrl === url) yieldToExternal(url).catch(() => {});
    });
    const ready = await waitForServer(url);
    if (!ready) {
      killTreeImpl(proc);
      if (serverProc === proc) serverProc = null;
      return { ok: false, error: '钉钉私人助手后台启动超时，请查看日志。' };
    }
    activeUrl = url;
    activePort = port;
    externalDetected = false;
    if (!serverProc && await yieldToExternal(url)) return { ok: true, url, externalDetected: true };
    return { ok: true, url, externalDetected: false, legacyDetected: legacyOnPreferred };
  }

  // 自己拉起的后台退出了，但端口上还有后台在应答：说明开机自启服务的那个先占到了端口，改为接管它
  async function yieldToExternal(url) {
    if (!(await probeDingTalkAssistant({ url, timeoutMs: 600 })).online || !(await hasCsmShell(url))) return false;
    if (serverProc || activeUrl !== url) return false;
    if (externalDetected) return true;
    externalDetected = true;
    log(`[assistant] another backend already owns ${url}, attach to it`);
    if (monitorProc) {      // 消息监听由对方负责，避免两份同时跑
      killTreeImpl(monitorProc);
      monitorProc = null;
    }
    await attachExternal();
    return true;
  }

  function isDwsAuthenticated() {
    try {
      const wrapped = wrapWinCmd(process.platform === 'win32' ? 'dws.cmd' : 'dws', ['auth', 'status']);
      const out = execFileSync(wrapped.bin, wrapped.args, {
        encoding: 'utf8', timeout: 5000, stdio: ['ignore', 'pipe', 'ignore'], windowsHide: true
      });
      const idx = out.indexOf('{');
      if (idx < 0) return false;
      return Boolean(JSON.parse(out.slice(idx)).authenticated);
    } catch (_) {
      return false;
    }
  }

  async function restartBackend() {
    if (externalDetected) return { ok: true, externalDetected: true };
    if (serverProc) {
      killTreeImpl(serverProc);
      serverProc = null;
      activeUrl = '';
      await new Promise(r => setTimeout(r, 400));
    }
    const res = await ensureBackend({ forceIsolated: true });
    if (res.ok && childWindow && !childWindow.isDestroyed()) {
      await childWindow.loadURL(res.url);
    }
    return res;
  }

  async function startMonitor() {
    if (monitorProc) return { ok: true, running: true };
    if (externalDetected) return { ok: true, running: true, externalDetected: true };
    const py = detectPython();
    if (!py.available) return { ok: false, error: '未检测到 Python 3.10+' };
    ensureDataDir();
    await ensureNotifyServer();
    const proc = spawnImpl(py.bin, [...py.prefixArgs, monitorScript], {
      cwd: assistantDir,
      env: buildChildEnv(activePort || preferredPort),
      stdio: ['ignore', 'pipe', 'pipe'],
      detached: process.platform !== 'win32',
      windowsHide: true
    });
    monitorProc = proc;
    proc.stdout && proc.stdout.on('data', d => log(`[assistant:mon] ${String(d).trim()}`));
    proc.stderr && proc.stderr.on('data', d => log(`[assistant:mon:err] ${String(d).trim()}`));
    proc.on('exit', () => { if (monitorProc === proc) monitorProc = null; });
    return { ok: true, running: true };
  }

  function stopMonitor() {
    userStoppedMonitor = true;
    if (monitorProc) {
      killTreeImpl(monitorProc);
      monitorProc = null;
    }
    return { ok: true, running: false };
  }

  function isAppOrigin(url) {
    if (!activeUrl) return false;
    try { return new URL(url).origin === new URL(activeUrl).origin; } catch (_) { return false; }
  }

  async function openWindow(opts = {}) {
    if (openingPromise) return openingPromise;
    openingPromise = (async () => {
      if (childWindow && !childWindow.isDestroyed() && !opts.forceIsolated) {
        if (childWindow.isMinimized()) childWindow.restore();
        childWindow.show();
        childWindow.focus();
        return { ok: true, url: activeUrl, externalDetected };
      }
      const backend = await ensureBackend({ forceIsolated: Boolean(opts.forceIsolated) });
      if (!backend.ok) return backend;

      if (!backend.externalDetected && !userStoppedMonitor && !monitorProc && isDwsAuthenticated()) {
        startMonitor().catch(() => {});
      }
      if (getWidgetSettings().enabled && (!widgetWindow || widgetWindow.isDestroyed())) {
        setWidgetVisible(true);
      }

      if (childWindow && !childWindow.isDestroyed()) {
        await childWindow.loadURL(backend.url);
        childWindow.focus();
        return { ok: true, url: backend.url, externalDetected: backend.externalDetected };
      }

      const bounds = loadBounds();
      const win = new BrowserWindow({
        ...bounds,
        minWidth: MIN_WIN_WIDTH,
        minHeight: MIN_WIN_HEIGHT,
        title: '钉钉私人助手',
        backgroundColor: '#0a0d12',
        show: false,
        webPreferences: {
          contextIsolation: true,
          nodeIntegration: false,
          sandbox: false,
          preload: path.join(__dirname, 'assistant-preload.js')
        }
      });
      childWindow = win;
      if (typeof win.once === 'function') {
        win.once('ready-to-show', () => {
          if (!win.isDestroyed()) { win.show(); win.focus(); }
        });
      }
      win.on('resize', () => saveBounds(win));
      win.on('move', () => saveBounds(win));
      win.on('close', () => saveBounds(win, true));
      win.on('closed', () => {
        if (boundsTimer) { clearTimeout(boundsTimer); boundsTimer = null; }
        childWindow = null;
      });
      win.webContents.on('will-navigate', (event, url) => {
        if (isAppOrigin(url)) return;
        event.preventDefault();
        if (/^https?:\/\//i.test(url)) shell.openExternal(url);
      });
      win.webContents.setWindowOpenHandler(({ url }) => {
        if (isAppOrigin(url)) return { action: 'allow' };
        if (/^https?:\/\//i.test(url)) shell.openExternal(url);
        return { action: 'deny' };
      });
      await win.loadURL(backend.url);
      win.show();
      win.focus();
      return { ok: true, url: backend.url, externalDetected: backend.externalDetected };
    })();
    try {
      return await openingPromise;
    } finally {
      openingPromise = null;
    }
  }

  function sendProgress(channel, payload) {
    if (childWindow && !childWindow.isDestroyed()) {
      childWindow.webContents.send(channel, payload);
    }
  }

  function getDwsAuthProfile() {
    try {
      const wrapped = wrapWinCmd(process.platform === 'win32' ? 'dws.cmd' : 'dws', ['auth', 'status']);
      const out = execFileSync(wrapped.bin, wrapped.args, {
        encoding: 'utf8', timeout: 5000, stdio: ['ignore', 'pipe', 'ignore'], windowsHide: true
      });
      const idx = out.indexOf('{');
      if (idx < 0) return null;
      return JSON.parse(out.slice(idx));
    } catch (_) {
      return null;
    }
  }

  function cancelDwsLogin() {
    if (!dwsLoginProc) return { ok: true, cancelled: false };
    killTreeImpl(dwsLoginProc);
    dwsLoginProc = null;
    return { ok: true, cancelled: true };
  }

  async function runDwsLogin({ device = false, timeoutMs = 180000 } = {}) {
    if (dwsLoginProc) return { ok: false, error: '已有正在进行的授权流程，可点击「取消」后重试' };
    // 注意：dws v1.0.73 的 --recommend 在浏览器授权成功后会报 "PAT batch plan result missing data.selectedScopes"
    // 这里去掉 --recommend，并在已存在账号 profile 时尽量附带 --profile 以避免 UID-less 覆盖冲突
    const rawArgs = ['auth', 'login'];
    if (device) {
      rawArgs.push('--device');
    } else {
      const st = getDwsAuthProfile();
      if (st && st.corp_id && st.user_id) {
        rawArgs.push('--profile', `${st.corp_id}:${st.user_id}`);
      }
    }
    const wrapped = wrapWinCmd(process.platform === 'win32' ? 'dws.cmd' : 'dws', rawArgs);
    const curNoProxy = (process.env.NO_PROXY || process.env.no_proxy || '').trim();
    const noProxy = curNoProxy ? `${curNoProxy},127.0.0.1,localhost` : '127.0.0.1,localhost';
    return new Promise(resolve => {
      let output = '';
      let settled = false;
      let timer = null;
      const done = payload => {
        if (settled) return;
        settled = true;
        if (timer) clearTimeout(timer);
        dwsLoginProc = null;
        resolve(payload);
      };
      let proc;
      try {
        proc = spawnImpl(wrapped.bin, wrapped.args, {
          env: { ...process.env, PYTHONUTF8: '1', NO_PROXY: noProxy, no_proxy: noProxy },
          stdio: ['ignore', 'pipe', 'pipe'],
          windowsHide: true
        });
      } catch (err) {
        return done({ ok: false, error: err && err.message || '无法启动 dws' });
      }
      dwsLoginProc = proc;
      timer = setTimeout(() => {
        killTreeImpl(proc);
        done({ ok: false, timeout: true, fallbackDevice: !device, error: '授权等待超时，请重试或改用设备码登录', output });
      }, timeoutMs);
      if (typeof timer.unref === 'function') timer.unref();

      const onData = chunk => {
        const text = String(chunk);
        output += text;
        sendProgress('assistant:dws-login-output', { text });
      };
      proc.stdout && proc.stdout.on('data', onData);
      proc.stderr && proc.stderr.on('data', onData);
      proc.on('error', err => {
        done({ ok: false, fallbackDevice: !device, error: err && err.message || '启动 dws 失败', output });
      });
      proc.on('close', code => {
        if (code === 0) {
          return done({ ok: true, code, output });
        }
        const needDevice = !device && /selectedScopes|UID-less|unresolved profile|callback|127\.0\.0\.1/i.test(output);
        let hint = '';
        if (needDevice && /selectedScopes/i.test(output)) {
          hint = 'dws 浏览器授权后的推荐权限拉取接口异常，请改用「设备码登录」完成授权。';
        } else if (needDevice && /UID-less|unresolved profile/i.test(output)) {
          hint = '本机已有同名组织账号记录，浏览器回调授权因缺少 UID 无法安全覆盖，请改用「设备码登录」。';
        }
        done({
          ok: false,
          code,
          fallbackDevice: needDevice,
          error: hint || `dws 登录退出（code=${code}）`,
          output
        });
      });
    });
  }

  async function logoutDws() {
    cancelDwsLogin();
    stopMonitor();
    const st = getDwsAuthProfile();
    const rawArgs = ['auth', 'logout'];
    if (st && st.corp_id && st.user_id) {
      rawArgs.push('--profile', `${st.corp_id}:${st.user_id}`);
    }
    const wrapped = wrapWinCmd(process.platform === 'win32' ? 'dws.cmd' : 'dws', rawArgs);
    return new Promise(resolve => {
      let output = '';
      let proc;
      try {
        proc = spawnImpl(wrapped.bin, wrapped.args, {
          env: { ...process.env, PYTHONUTF8: '1' },
          stdio: ['ignore', 'pipe', 'pipe'],
          windowsHide: true
        });
      } catch (err) {
        return resolve({ ok: false, error: err && err.message || '无法执行 dws auth logout' });
      }
      proc.stdout && proc.stdout.on('data', d => { output += String(d); });
      proc.stderr && proc.stderr.on('data', d => { output += String(d); });
      proc.on('error', err => resolve({ ok: false, error: err && err.message || 'dws 退出登录失败', output }));
      proc.on('close', code => {
        if (code === 0) {
          patchProfileFile(prof => {
            for (const k of ['user_name', 'user_id', 'corp_id', 'corp_name', 'dws_refresh_expires_at']) prof[k] = '';
            prof.dws_authenticated = false;
          });
        }
        resolve({ ok: code === 0, code, output });
      });
    });
  }

  async function clearJiraAuth() {
    clearSecret('jira_token');
    clearSecret('jira_base');
    patchProfileFile(prof => {
      for (const k of ['jira_username', 'jira_display_name', 'jira_email']) prof[k] = '';
    });
    if (serverProc) await restartBackend();
    else if (externalDetected) await attachExternal();
    return { ok: true };
  }

  async function clearJenkinsAuth() {
    clearSecret('jenkins_token');
    clearSecret('jenkins_url');
    clearSecret('jenkins_user');
    if (serverProc) await restartBackend();
    else if (externalDetected) await attachExternal();
    return { ok: true };
  }

  async function installDws() {
    return new Promise(resolve => {
      const wrapped = wrapWinCmd(process.platform === 'win32' ? 'npm.cmd' : 'npm', ['i', '-g', 'dingtalk-workspace-cli']);
      let output = '';
      let proc;
      try {
        proc = spawnImpl(wrapped.bin, wrapped.args, {
          stdio: ['ignore', 'pipe', 'pipe'],
          windowsHide: true
        });
      } catch (err) {
        return resolve({ ok: false, output: err && err.message || '无法执行 npm，请先安装 Node.js' });
      }
      proc.stdout && proc.stdout.on('data', d => { output += String(d); });
      proc.stderr && proc.stderr.on('data', d => { output += String(d); });
      proc.on('error', err => resolve({ ok: false, output: err && err.message || 'npm 执行失败' }));
      proc.on('close', code => resolve({ ok: code === 0, code, output }));
    });
  }

  function parseClaudeAuthJson(raw) {
    const text = String(raw || '');
    const start = text.indexOf('{');
    const end = text.lastIndexOf('}');
    if (start < 0 || end <= start) return { loggedIn: false };
    try {
      const d = JSON.parse(text.slice(start, end + 1));
      return {
        loggedIn: Boolean(d && d.loggedIn),
        authMethod: (d && d.authMethod) || '',
        email: (d && d.email) || '',
        orgName: (d && d.orgName) || '',
        subscriptionType: (d && d.subscriptionType) || '',
        loginExpiresAt: (d && d.loginExpiresAt) || ''
      };
    } catch (_) {
      return { loggedIn: false };
    }
  }

  function getClaudeAuthStatus() {
    try {
      const wrapped = wrapWinCmd(process.platform === 'win32' ? 'claude.cmd' : 'claude', ['auth', 'status']);
      const out = execFileSync(wrapped.bin, wrapped.args, {
        encoding: 'utf8', timeout: 5000, stdio: ['ignore', 'pipe', 'ignore'], windowsHide: true
      });
      return parseClaudeAuthJson(out);
    } catch (err) {
      if (err && err.stdout) return parseClaudeAuthJson(err.stdout);
      return { loggedIn: false };
    }
  }

  function cancelClaudeLogin() {
    if (!claudeLoginProc) return { ok: true, cancelled: false };
    killTreeImpl(claudeLoginProc);
    claudeLoginProc = null;
    return { ok: true, cancelled: true };
  }

  async function runClaudeLogin({ timeoutMs = 180000 } = {}) {
    if (claudeLoginProc) return { ok: false, error: '已有正在进行的 Claude 登录流程，可点击「取消」后重试' };
    const wrapped = wrapWinCmd(process.platform === 'win32' ? 'claude.cmd' : 'claude', ['auth', 'login']);
    return new Promise(resolve => {
      let output = '';
      let settled = false;
      let timer = null;
      const done = payload => {
        if (settled) return;
        settled = true;
        if (timer) clearTimeout(timer);
        claudeLoginProc = null;
        resolve(payload);
      };
      let proc;
      try {
        proc = spawnImpl(wrapped.bin, wrapped.args, {
          env: { ...process.env, PYTHONUTF8: '1' },
          stdio: ['ignore', 'pipe', 'pipe'],
          windowsHide: true
        });
      } catch (err) {
        return done({ ok: false, error: err && err.message || '无法启动 claude CLI' });
      }
      claudeLoginProc = proc;
      timer = setTimeout(() => {
        killTreeImpl(proc);
        done({ ok: false, timeout: true, error: 'Claude 登录等待超时，请重试', output });
      }, timeoutMs);
      if (typeof timer.unref === 'function') timer.unref();
      const onData = chunk => {
        const text = String(chunk);
        output += text;
        sendProgress('assistant:claude-login-output', { text });
      };
      proc.stdout && proc.stdout.on('data', onData);
      proc.stderr && proc.stderr.on('data', onData);
      proc.on('error', err => done({ ok: false, error: err && err.message || '启动 claude 失败', output }));
      proc.on('close', code => done({ ok: code === 0, code, error: code === 0 ? '' : `claude 登录退出（code=${code}）`, output }));
    });
  }

  async function logoutClaude() {
    cancelClaudeLogin();
    const wrapped = wrapWinCmd(process.platform === 'win32' ? 'claude.cmd' : 'claude', ['auth', 'logout']);
    return new Promise(resolve => {
      let output = '';
      let proc;
      try {
        proc = spawnImpl(wrapped.bin, wrapped.args, {
          env: { ...process.env, PYTHONUTF8: '1' },
          stdio: ['ignore', 'pipe', 'pipe'],
          windowsHide: true
        });
      } catch (err) {
        return resolve({ ok: false, error: err && err.message || '无法执行 claude auth logout' });
      }
      proc.stdout && proc.stdout.on('data', d => { output += String(d); });
      proc.stderr && proc.stderr.on('data', d => { output += String(d); });
      proc.on('error', err => resolve({ ok: false, error: err && err.message || 'claude 退出登录失败', output }));
      proc.on('close', code => resolve({ ok: code === 0, code, output }));
    });
  }

  async function installClaude() {
    return new Promise(resolve => {
      const wrapped = wrapWinCmd(process.platform === 'win32' ? 'npm.cmd' : 'npm', ['i', '-g', '@anthropic-ai/claude-code']);
      let output = '';
      let proc;
      try {
        proc = spawnImpl(wrapped.bin, wrapped.args, {
          stdio: ['ignore', 'pipe', 'pipe'],
          windowsHide: true
        });
      } catch (err) {
        return resolve({ ok: false, output: err && err.message || '无法执行 npm，请先安装 Node.js' });
      }
      proc.stdout && proc.stdout.on('data', d => { output += String(d); });
      proc.stderr && proc.stderr.on('data', d => { output += String(d); });
      proc.on('error', err => resolve({ ok: false, output: err && err.message || 'npm 执行失败' }));
      proc.on('close', code => resolve({ ok: code === 0, code, output }));
    });
  }

  async function verifyAndSaveJiraToken({ jiraBase, token }) {
    const cleanBase = String(jiraBase || '').trim().replace(/\/+$/, '');
    const cleanTok = String(token || '').trim();
    if (!/^https?:\/\//i.test(cleanBase) || !cleanTok) {
      return { ok: false, error: '请输入有效的 Jira 地址和 Token' };
    }
    try {
      const resp = await fetch(`${cleanBase}/rest/api/2/myself`, {
        headers: { Authorization: `Bearer ${cleanTok}`, Accept: 'application/json' },
        signal: AbortSignal.timeout(10000)
      });
      if (!resp.ok) {
        await drainResp(resp);
        return { ok: false, error: `Jira 校验失败（HTTP ${resp.status}）` };
      }
      const user = await resp.json();
      const saved = saveSecret('jira_token', cleanTok);
      if (!saved.ok) return saved;
      saveSecret('jira_base', cleanBase);
      patchProfileFile(prof => {
        prof.jira_username = user.name || '';
        prof.jira_display_name = user.displayName || '';
        prof.jira_email = user.emailAddress || '';
      });
      if (serverProc) await restartBackend();
      else if (externalDetected) await attachExternal();
      return {
        ok: true,
        user: {
          name: user.name || '',
          displayName: user.displayName || '',
          emailAddress: user.emailAddress || ''
        }
      };
    } catch (err) {
      return { ok: false, error: `连接 Jira 失败：${err && err.message || '网络错误'}` };
    }
  }

  async function verifyAndSaveJenkinsToken({ jenkinsUrl, username, token }) {
    const cleanUrl = String(jenkinsUrl || '').trim().replace(/\/+$/, '');
    const cleanUser = String(username || '').trim();
    const cleanTok = String(token || '').trim();
    if (!/^https?:\/\//i.test(cleanUrl) || !cleanUser || !cleanTok) {
      return { ok: false, error: '请输入有效的 Jenkins 地址、用户名和 API Token' };
    }
    try {
      const auth = 'Basic ' + Buffer.from(`${cleanUser}:${cleanTok}`, 'utf8').toString('base64');
      const resp = await fetch(`${cleanUrl}/me/api/json`, {
        headers: { Authorization: auth, Accept: 'application/json' },
        signal: AbortSignal.timeout(10000)
      });
      if (!resp.ok) {
        await drainResp(resp);
        return { ok: false, error: `Jenkins 校验失败（HTTP ${resp.status}）` };
      }
      const me = await resp.json();
      if (!me || (!me.id && !me.fullName)) {
        return { ok: false, error: 'Jenkins 未返回有效用户身份，请检查用户名与 API Token' };
      }
      const saved = saveSecret('jenkins_token', cleanTok);
      if (!saved.ok) return saved;
      saveSecret('jenkins_url', cleanUrl);
      saveSecret('jenkins_user', cleanUser);
      if (serverProc) await restartBackend();
      else if (externalDetected) await attachExternal();
      return {
        ok: true,
        user: {
          id: me.id || '',
          fullName: me.fullName || ''
        }
      };
    } catch (err) {
      return { ok: false, error: `连接 Jenkins 失败：${err && err.message || '网络错误'}` };
    }
  }

  async function pickFolder(startDir) {
    const opts = { title: '选择项目或仓库目录', properties: ['openDirectory'] };
    if (startDir && fs.existsSync(startDir)) opts.defaultPath = startDir;
    const parent = childWindow && !childWindow.isDestroyed() ? childWindow : undefined;
    const result = parent ? await dialog.showOpenDialog(parent, opts) : await dialog.showOpenDialog(opts);
    if (result.canceled || !result.filePaths || !result.filePaths[0]) return { cancelled: true };
    return { path: result.filePaths[0] };
  }

  async function getStatus() {
    return {
      running: Boolean(serverProc || externalDetected),
      monitorRunning: Boolean(monitorProc),
      url: activeUrl,
      externalDetected,
      secretsCorrupt,
      jiraConfigured: Boolean(getSecret('jira_token')),
      jenkinsConfigured: Boolean(getSecret('jenkins_token')),
      claudeAuth: getClaudeAuthStatus(),
      cli: {
        python: detectPython(),
        dws: findCommand(process.platform === 'win32' ? ['dws.cmd', 'dws'] : ['dws']),
        git: findCommand(['git']),
        claude: findCommand(process.platform === 'win32' ? ['claude.cmd', 'claude'] : ['claude'])
      },
      csmProjects: getCsmProjects()
    };
  }

  function loadWidgetSettingsRaw() {
    const def = { enabled: false, alwaysOnTop: true, opacity: 0.92, autoStart: false, bounds: null };
    try {
      if (!fs.existsSync(widgetSettingsFile)) return def;
      const parsed = JSON.parse(fs.readFileSync(widgetSettingsFile, 'utf8'));
      if (!parsed || typeof parsed !== 'object') return def;
      const opacity = Number(parsed.opacity);
      return {
        enabled: Boolean(parsed.enabled),
        alwaysOnTop: parsed.alwaysOnTop !== false,
        opacity: Number.isFinite(opacity) ? Math.max(0.5, Math.min(1, opacity)) : 0.92,
        autoStart: Boolean(parsed.autoStart),
        bounds: (parsed.bounds && Number.isFinite(parsed.bounds.x) && Number.isFinite(parsed.bounds.y))
          ? { x: Math.round(parsed.bounds.x), y: Math.round(parsed.bounds.y), width: 260, height: 126 }
          : null
      };
    } catch (_) {
      return def;
    }
  }

  function applyAutoStartSetting(enabled) {
    if (!appImpl || typeof appImpl.setLoginItemSettings !== 'function') return false;
    try {
      const opts = { openAtLogin: Boolean(enabled) };
      if (process.platform === 'win32') {
        opts.args = ['--assistant-widget'];
      }
      appImpl.setLoginItemSettings(opts);
      return true;
    } catch (err) {
      log(`[assistant] setLoginItemSettings failed: ${err && err.message}`);
      return false;
    }
  }

  function readAutoStartState(fallback) {
    if (appImpl && typeof appImpl.getLoginItemSettings === 'function') {
      try {
        const res = appImpl.getLoginItemSettings(process.platform === 'win32' ? { args: ['--assistant-widget'] } : undefined);
        if (res && typeof res.openAtLogin === 'boolean') return res.openAtLogin;
      } catch (_) { /* ignore */ }
    }
    return Boolean(fallback);
  }

  function saveWidgetSettingsRaw(settings) {
    ensureDataDir();
    const tmp = `${widgetSettingsFile}.tmp`;
    fs.writeFileSync(tmp, JSON.stringify(settings, null, 2) + '\n', 'utf8');
    fs.renameSync(tmp, widgetSettingsFile);
  }

  function getWidgetSettings() {
    const s = loadWidgetSettingsRaw();
    const autoStartSupported = Boolean(appImpl && typeof appImpl.setLoginItemSettings === 'function');
    return {
      ...s,
      autoStart: readAutoStartState(s.autoStart),
      autoStartSupported,
      visible: Boolean(widgetWindow && !widgetWindow.isDestroyed())
    };
  }

  // App 启动后静默拉起助手服务（不开窗口）：钉钉已授权就同时启动消息监听，
  // 不用等点开助手窗口才开始收消息；点开窗口时数据已就绪。失败时隔一会儿重试几次。
  async function prewarm(attempt = 1) {
    let backend = { ok: false };
    try {
      backend = await ensureBackend();
      if (backend.ok && !backend.externalDetected && !userStoppedMonitor && !monitorProc && isDwsAuthenticated()) {
        await startMonitor();
      }
    } catch (err) {
      log(`[assistant] prewarm failed (${attempt}): ${err && err.message}`);
      backend = { ok: false };
    }
    if (!backend.ok && attempt < 4) {
      const t = setTimeout(() => { prewarm(attempt + 1).catch(() => {}); }, attempt * 30000);
      if (t && typeof t.unref === 'function') t.unref();
    }
    return backend;
  }

  function restoreWidgetIfEnabled() {
    const s = loadWidgetSettingsRaw();
    if (s.enabled) {
      setWidgetVisible(true);
    }
  }

  function saveWidgetBounds(win, immediate = false) {
    if (!win || win.isDestroyed()) return;
    const write = () => {
      try {
        if (win.isDestroyed()) return;
        const cur = loadWidgetSettingsRaw();
        const b = win.getBounds();
        cur.bounds = { x: Math.round(b.x), y: Math.round(b.y), width: 260, height: 126 };
        saveWidgetSettingsRaw(cur);
      } catch (_) { /* ignore */ }
    };
    if (widgetBoundsTimer) { clearTimeout(widgetBoundsTimer); widgetBoundsTimer = null; }
    if (immediate) return write();
    widgetBoundsTimer = setTimeout(() => { widgetBoundsTimer = null; write(); }, 250);
    if (typeof widgetBoundsTimer.unref === 'function') widgetBoundsTimer.unref();
  }

  async function refreshWidgetNow() {
    const summary = await getPendingSummary();
    if (widgetWindow && !widgetWindow.isDestroyed() && widgetWindow.webContents && typeof widgetWindow.webContents.send === 'function') {
      widgetWindow.webContents.send('assistant-widget:data', summary);
    }
    return summary;
  }

  function stopWidgetPoll() {
    if (widgetPollTimer) { clearInterval(widgetPollTimer); widgetPollTimer = null; }
  }

  function startWidgetPoll() {
    stopWidgetPoll();
    refreshWidgetNow().catch(() => {});
    widgetPollTimer = setInterval(() => {
      refreshWidgetNow().catch(() => {});
    }, 15000);
    if (typeof widgetPollTimer.unref === 'function') widgetPollTimer.unref();
  }

  function applyWidgetWindowLevel(win, alwaysOnTop) {
    if (!win || win.isDestroyed()) return;
    if (typeof win.setAlwaysOnTop === 'function') {
      if (process.platform === 'darwin' && alwaysOnTop) {
        win.setAlwaysOnTop(true, 'floating');
      } else {
        win.setAlwaysOnTop(Boolean(alwaysOnTop));
      }
    }
    if (process.platform === 'darwin' && typeof win.setVisibleOnAllWorkspaces === 'function') {
      try {
        win.setVisibleOnAllWorkspaces(true, { visibleOnFullScreen: true, skipTransformProcessType: true });
      } catch (_) { /* ignore */ }
    }
  }

  function setWidgetVisible(show) {
    if (!show) {
      stopWidgetPoll();
      if (widgetWindow && !widgetWindow.isDestroyed()) {
        saveWidgetBounds(widgetWindow, true);
        try { widgetWindow.destroy(); } catch (_) { /* ignore */ }
      }
      widgetWindow = null;
      return;
    }
    const s = loadWidgetSettingsRaw();
    if (widgetWindow && !widgetWindow.isDestroyed()) {
      applyWidgetWindowLevel(widgetWindow, s.alwaysOnTop);
      if (typeof widgetWindow.setOpacity === 'function') widgetWindow.setOpacity(s.opacity);
      if (typeof widgetWindow.show === 'function') {
        if (typeof widgetWindow.showInactive === 'function') widgetWindow.showInactive();
        else widgetWindow.show();
      }
      refreshWidgetNow().catch(() => {});
      return;
    }
    let workArea = null;
    if (screen && typeof screen.getPrimaryDisplay === 'function') {
      try { workArea = screen.getPrimaryDisplay().workArea; } catch (_) { /* ignore */ }
    }
    const width = 260;
    const height = 126;
    let initBounds = s.bounds
      ? clampBoundsToWorkArea({ ...s.bounds, width, height }, workArea, width, height)
      : (workArea
        ? { x: workArea.x + workArea.width - width - 20, y: workArea.y + 40, width, height }
        : { width, height });
    const win = new BrowserWindow({
      ...initBounds,
      ...(process.platform === 'darwin' ? { type: 'panel' } : {}),
      frame: false,
      transparent: true,
      backgroundColor: '#00000000',
      resizable: false,
      minimizable: false,
      maximizable: false,
      fullscreenable: false,
      skipTaskbar: true,
      alwaysOnTop: s.alwaysOnTop,
      opacity: s.opacity,
      show: false,
      title: '钉钉助手小部件',
      webPreferences: {
        contextIsolation: true,
        nodeIntegration: false,
        sandbox: false,
        preload: path.join(__dirname, 'assistant-widget-preload.js')
      }
    });
    widgetWindow = win;
    applyWidgetWindowLevel(win, s.alwaysOnTop);
    if (typeof win.showInactive === 'function') win.showInactive();
    else if (typeof win.show === 'function') win.show();
    win.on('move', () => saveWidgetBounds(win));
    win.on('close', () => saveWidgetBounds(win, true));
    win.on('closed', () => {
      stopWidgetPoll();
      if (widgetBoundsTimer) { clearTimeout(widgetBoundsTimer); widgetBoundsTimer = null; }
      widgetWindow = null;
    });
    const widgetHtml = path.join(__dirname, 'assistant-widget.html');
    if (typeof win.loadFile === 'function') {
      win.loadFile(widgetHtml).catch(() => {});
    }
    startWidgetPoll();
  }

  function updateWidgetSettings(patch = {}) {
    const cur = loadWidgetSettingsRaw();
    if (typeof patch.enabled === 'boolean') cur.enabled = patch.enabled;
    if (typeof patch.alwaysOnTop === 'boolean') cur.alwaysOnTop = patch.alwaysOnTop;
    if (typeof patch.autoStart === 'boolean') {
      cur.autoStart = patch.autoStart;
      applyAutoStartSetting(patch.autoStart);
    }
    if (patch.opacity !== undefined) {
      const op = Number(patch.opacity);
      if (Number.isFinite(op)) cur.opacity = Math.max(0.5, Math.min(1, op));
    }
    saveWidgetSettingsRaw(cur);
    if (cur.enabled) {
      setWidgetVisible(true);
    } else {
      setWidgetVisible(false);
    }
    return getWidgetSettings();
  }

  function dispose() {
    stopWidgetPoll();
    if (widgetBoundsTimer) { clearTimeout(widgetBoundsTimer); widgetBoundsTimer = null; }
    if (widgetWindow && !widgetWindow.isDestroyed()) {
      try { widgetWindow.destroy(); } catch (_) { /* ignore */ }
      widgetWindow = null;
    }
    if (dwsLoginProc) { killTreeImpl(dwsLoginProc); dwsLoginProc = null; }
    if (claudeLoginProc) { killTreeImpl(claudeLoginProc); claudeLoginProc = null; }
    if (monitorProc) { killTreeImpl(monitorProc); monitorProc = null; }
    if (serverProc) { killTreeImpl(serverProc); serverProc = null; }
    if (notifyServer) {
      try {
        if (typeof notifyServer.closeAllConnections === 'function') notifyServer.closeAllConnections();
        notifyServer.close();
      } catch (_) { /* ignore */ }
      notifyServer = null;
    }
    if (childWindow && !childWindow.isDestroyed()) {
      try { childWindow.destroy(); } catch (_) { /* ignore */ }
      childWindow = null;
    }
  }

  async function getPendingSummary() {
    const empty = { online: false, total: 0, urgent: false, decide: 0, reqs: 0, buildFailures: 0, jiraMine: 0, summary: '' };
    let targetUrl = activeUrl;
    if (!targetUrl) {
      const probe = await probeDingTalkAssistant({ url: `http://127.0.0.1:${preferredPort}/`, timeoutMs: 400 });
      if (!probe.online) return empty;
      targetUrl = probe.url;
    }
    try {
      const resp = await fetch(`${targetUrl.replace(/\/+$/, '')}/api/data`, {
        cache: 'no-store',
        signal: AbortSignal.timeout(2500)
      });
      if (!resp.ok) {
        await drainResp(resp);
        return empty;
      }
      const data = await resp.json();
      return { online: true, url: targetUrl, ...summarizePendingFromData(data) };
    } catch (_) {
      return empty;
    }
  }

  return {
    openWindow,
    getStatus,
    getPendingSummary,
    getWidgetSettings,
    updateWidgetSettings,
    restoreWidgetIfEnabled,
    prewarm,
    refreshWidgetNow,
    startMonitor,
    stopMonitor,
    runDwsLogin,
    cancelDwsLogin,
    logoutDws,
    clearJiraAuth,
    clearJenkinsAuth,
    installDws,
    installClaude,
    runClaudeLogin,
    cancelClaudeLogin,
    logoutClaude,
    getClaudeAuthStatus,
    saveSecret,
    getSecret,
    clearSecret,
    verifyAndSaveJiraToken,
    verifyAndSaveJenkinsToken,
    pickFolder,
    dispose
  };
}

module.exports = { createAssistantHost, killProcessTree, detectPython, clampBoundsToWorkArea, summarizePendingFromData };
