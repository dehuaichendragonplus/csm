'use strict';
const { test } = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const path = require('node:path');
const os = require('node:os');
const http = require('node:http');
const { EventEmitter } = require('node:events');
const { createAssistantHost, clampBoundsToWorkArea, summarizePendingFromData } = require('../electron/assistant-host');

function createMockSafeStorage(available = true) {
  return {
    isEncryptionAvailable: () => available,
    encryptString: s => Buffer.from('ENC:' + Buffer.from(s, 'utf8').toString('base64'), 'utf8'),
    decryptString: buf => {
      const text = buf.toString('utf8');
      if (!text.startsWith('ENC:')) throw new Error('bad cipher');
      return Buffer.from(text.slice(4), 'base64').toString('utf8');
    }
  };
}

function createMockWindowFactory() {
  const created = [];
  class MockBrowserWindow extends EventEmitter {
    constructor(opts) {
      super();
      this.opts = opts;
      this.destroyed = false;
      this.minimized = false;
      this.focusCount = 0;
      this.loadedUrl = '';
      this.webContents = Object.assign(new EventEmitter(), {
        setWindowOpenHandler: () => {},
        send: () => {}
      });
      created.push(this);
    }
    isDestroyed() { return this.destroyed; }
    isMinimized() { return this.minimized; }
    restore() { this.minimized = false; }
    show() {}
    focus() { this.focusCount++; }
    loadURL(url) { this.loadedUrl = url; return Promise.resolve(); }
    getBounds() { return { x: 100, y: 100, width: 1280, height: 840 }; }
    destroy() { this.destroyed = true; this.emit('closed'); }
  }
  return { MockBrowserWindow, created };
}

function createMockChild() {
  const proc = new EventEmitter();
  proc.pid = 424242;
  proc.killed = false;
  proc.stdout = new EventEmitter();
  proc.stderr = new EventEmitter();
  proc.kill = () => { proc.killed = true; return true; };
  return proc;
}

test('assistant-host: safeStorage 加密保存且磁盘不含明文，不可用时拒绝明文落盘', () => {
  const dataDir = fs.mkdtempSync(path.join(os.tmpdir(), 'csm-ah-sec-'));
  const { MockBrowserWindow } = createMockWindowFactory();
  const host = createAssistantHost({
    BrowserWindow: MockBrowserWindow,
    safeStorage: createMockSafeStorage(true),
    dataDir,
    assistantDir: path.join(__dirname, '..', 'assistant'),
    shell: { openExternal: () => {} },
    dialog: { showOpenDialog: async () => ({ canceled: true }) },
    Notification: { isSupported: () => false },
    log: () => {}
  });

  const saved = host.saveSecret('jira_token', 'MY_REAL_JIRA_PAT_123');
  assert.strictEqual(saved.ok, true);
  const secretsFile = path.join(dataDir, 'dingtalk-assistant', 'secrets.json');
  const raw = fs.readFileSync(secretsFile, 'utf8');
  assert.strictEqual(raw.includes('MY_REAL_JIRA_PAT_123'), false);
  assert.strictEqual(host.getSecret('jira_token'), 'MY_REAL_JIRA_PAT_123');
  host.clearSecret('jira_token');
  assert.strictEqual(host.getSecret('jira_token'), '');

  const noEncHost = createAssistantHost({
    BrowserWindow: MockBrowserWindow,
    safeStorage: createMockSafeStorage(false),
    dataDir: fs.mkdtempSync(path.join(os.tmpdir(), 'csm-ah-noenc-')),
    assistantDir: path.join(__dirname, '..', 'assistant'),
    shell: { openExternal: () => {} },
    dialog: { showOpenDialog: async () => ({ canceled: true }) },
    Notification: { isSupported: () => false },
    log: () => {}
  });
  const blocked = noEncHost.saveSecret('jira_token', 'SHOULD_NOT_SAVE');
  assert.strictEqual(blocked.ok, false);
  assert.strictEqual(noEncHost.getSecret('jira_token'), '');
});

test('assistant-host: secrets.json 损毁时安全降级不崩溃', async () => {
  const dataDir = fs.mkdtempSync(path.join(os.tmpdir(), 'csm-ah-bad-'));
  const dir = path.join(dataDir, 'dingtalk-assistant');
  fs.mkdirSync(dir, { recursive: true });
  fs.writeFileSync(path.join(dir, 'secrets.json'), '{CORRUPTED_JSON');
  const { MockBrowserWindow } = createMockWindowFactory();
  const host = createAssistantHost({
    BrowserWindow: MockBrowserWindow,
    safeStorage: createMockSafeStorage(true),
    dataDir,
    assistantDir: path.join(__dirname, '..', 'assistant'),
    shell: { openExternal: () => {} },
    dialog: { showOpenDialog: async () => ({ canceled: true }) },
    Notification: { isSupported: () => false },
    log: () => {}
  });
  assert.strictEqual(host.getSecret('jira_token'), '');
  const st = await host.getStatus();
  assert.strictEqual(st.secretsCorrupt, true);
  assert.strictEqual(fs.existsSync(path.join(dir, 'secrets.json.bak')), true);
});

test('assistant-host: openWindow 单例聚焦，检测到外部旧实例时不抢端口且 dispose 清理子进程', async () => {
  const stub = http.createServer((req, res) => {
    if (req.url === '/csm-shell.js') {
      res.writeHead(200, { 'Content-Type': 'application/javascript' });
      res.end('// ok');
      return;
    }
    res.writeHead(200, { 'Content-Type': 'text/html; charset=utf-8' });
    res.end('<!DOCTYPE html><html><head><title>钉钉私人助手</title></head></html>');
  });
  await new Promise(r => stub.listen(0, '127.0.0.1', r));
  const stubPort = stub.address().port;
  const stubUrl = `http://127.0.0.1:${stubPort}/`;

  const dataDir = fs.mkdtempSync(path.join(os.tmpdir(), 'csm-ah-win-'));
  const { MockBrowserWindow, created } = createMockWindowFactory();
  const spawned = [];
  const host = createAssistantHost({
    BrowserWindow: MockBrowserWindow,
    safeStorage: createMockSafeStorage(true),
    dataDir,
    assistantDir: path.join(__dirname, '..', 'assistant'),
    preferredPort: stubPort,
    shell: { openExternal: () => {} },
    dialog: { showOpenDialog: async () => ({ canceled: true }) },
    Notification: { isSupported: () => false },
    spawnImpl: () => { const c = createMockChild(); spawned.push(c); return c; },
    killTreeImpl: proc => proc.kill(),
    log: () => {}
  });

  try {
    const first = await host.openWindow();
    assert.strictEqual(first.ok, true);
    assert.strictEqual(first.externalDetected, true);
    assert.strictEqual(first.url, stubUrl);
    assert.strictEqual(created.length, 1);
    assert.strictEqual(spawned.length, 0);

    const second = await host.openWindow();
    assert.strictEqual(second.ok, true);
    assert.strictEqual(created.length, 1);
    assert.ok(created[0].focusCount >= 1);

    host.dispose();
  } finally {
    await new Promise(r => stub.close(r));
  }
});

function assistantStub() {
  return http.createServer((req, res) => {
    const js = req.url === '/csm-shell.js';
    res.writeHead(200, { 'Content-Type': js ? 'application/javascript' : 'text/html; charset=utf-8' });
    res.end(js ? '// ok' : '<!DOCTYPE html><html><head><title>钉钉私人助手</title></head></html>');
  });
}

async function freePort() {
  const s = http.createServer();
  await new Promise(r => s.listen(0, '127.0.0.1', r));
  const { port } = s.address();
  await new Promise(r => s.close(r));
  return port;
}

test('assistant-host: 端口被占但后台还在启动时先等它，不换端口另起一个', async () => {
  let ready = false;
  const inner = assistantStub();
  const stub = http.createServer((req, res) => (ready ? inner.emit('request', req, res) : undefined)); // 启动中：连得上但不应答
  await new Promise(r => stub.listen(0, '127.0.0.1', r));
  const { MockBrowserWindow } = createMockWindowFactory();
  const spawned = [];
  const host = createAssistantHost({
    BrowserWindow: MockBrowserWindow,
    safeStorage: createMockSafeStorage(true),
    dataDir: fs.mkdtempSync(path.join(os.tmpdir(), 'csm-ah-busy-')),
    assistantDir: path.join(__dirname, '..', 'assistant'),
    preferredPort: stub.address().port,
    shell: { openExternal: () => {} },
    dialog: { showOpenDialog: async () => ({ canceled: true }) },
    Notification: { isSupported: () => false },
    spawnImpl: () => { const c = createMockChild(); spawned.push(c); return c; },
    killTreeImpl: proc => proc.kill(),
    log: () => {}
  });
  setTimeout(() => { ready = true; }, 900);
  try {
    const res = await host.openWindow();
    assert.strictEqual(res.ok, true);
    assert.strictEqual(res.externalDetected, true);
    assert.strictEqual(spawned.length, 0);
  } finally {
    host.dispose();
    stub.closeAllConnections();
    await new Promise(r => stub.close(r));
  }
});

test('assistant-host: 自己拉起的后台没抢到端口退出后，改为接管已有后台并停掉重复的消息监听', async () => {
  const port = await freePort();
  const other = assistantStub();
  const { MockBrowserWindow } = createMockWindowFactory();
  const spawned = [];
  const host = createAssistantHost({
    BrowserWindow: MockBrowserWindow,
    safeStorage: createMockSafeStorage(true),
    dataDir: fs.mkdtempSync(path.join(os.tmpdir(), 'csm-ah-yield-')),
    assistantDir: path.join(__dirname, '..', 'assistant'),
    preferredPort: port,
    shell: { openExternal: () => {} },
    dialog: { showOpenDialog: async () => ({ canceled: true }) },
    Notification: { isSupported: () => false },
    spawnImpl: (_bin, args) => {
      const c = createMockChild();
      c.script = path.basename(args[args.length - 1]);
      spawned.push(c);
      if (c.script === 'server.py') other.listen(port, '127.0.0.1'); // 另一个后台先占到了端口
      return c;
    },
    killTreeImpl: proc => proc.kill(),
    log: () => {}
  });
  try {
    const first = await host.openWindow();
    assert.strictEqual(first.ok, true);
    await host.startMonitor();
    const server = spawned.find(c => c.script === 'server.py');
    const monitor = spawned.find(c => c.script === 'monitor_dws.py');
    assert.ok(monitor);
    server.emit('exit', 0);
    for (let i = 0; i < 100 && !monitor.killed; i++) await new Promise(r => setTimeout(r, 20));
    assert.strictEqual(monitor.killed, true);
    const again = await host.openWindow();
    assert.strictEqual(again.externalDetected, true);
    assert.strictEqual(spawned.filter(c => c.script === 'server.py').length, 1);
  } finally {
    host.dispose();
    other.closeAllConnections();
    await new Promise(r => other.close(r));
  }
});

test('assistant-host: 检测到外部旧版服务(无 csm-shell.js)时自动改用空闲端口启动内置新版', async () => {
  const legacy = http.createServer((req, res) => {
    if (req.url === '/csm-shell.js') {
      res.writeHead(404);
      res.end('not found');
      return;
    }
    res.writeHead(200, { 'Content-Type': 'text/html; charset=utf-8' });
    res.end('<!DOCTYPE html><html><head><title>钉钉私人助手</title></head></html>');
  });
  await new Promise(r => legacy.listen(0, '127.0.0.1', r));
  const legacyPort = legacy.address().port;
  const { MockBrowserWindow } = createMockWindowFactory();
  const spawned = [];
  const host = createAssistantHost({
    BrowserWindow: MockBrowserWindow,
    safeStorage: createMockSafeStorage(true),
    dataDir: fs.mkdtempSync(path.join(os.tmpdir(), 'csm-ah-leg-')),
    assistantDir: path.join(__dirname, '..', 'assistant'),
    preferredPort: legacyPort,
    readyTimeoutMs: 250,
    shell: { openExternal: () => {} },
    dialog: { showOpenDialog: async () => ({ canceled: true }) },
    Notification: { isSupported: () => false },
    spawnImpl: (_bin, _args, opts) => {
      const c = createMockChild();
      c.env = opts.env;
      spawned.push(c);
      return c;
    },
    killTreeImpl: proc => proc.kill(),
    log: () => {}
  });
  try {
    // spawnImpl 是 mock 不会真起端口，等超时后会返回失败，但必须已尝试用 > legacyPort 启动内置新版
    const res = await host.openWindow();
    assert.strictEqual(res.ok, false);
    assert.strictEqual(spawned.length, 1);
    assert.ok(Number(spawned[0].env.CSM_ASSISTANT_PORT) > legacyPort);
  } finally {
    host.dispose();
    await new Promise(r => legacy.close(r));
  }
});

test('assistant-host: clampBoundsToWorkArea 将越界与超大窗口钳制到屏幕可见工作区', () => {
  const laptop = { x: 0, y: 25, width: 1280, height: 775 };
  const def = clampBoundsToWorkArea(null, laptop);
  assert.ok(def.width <= laptop.width && def.height <= laptop.height);
  assert.ok(def.x >= laptop.x && def.y >= laptop.y);

  const offscreen = clampBoundsToWorkArea({ x: 3000, y: 2000, width: 1600, height: 1000 }, laptop);
  assert.strictEqual(offscreen.width, 1280);
  assert.strictEqual(offscreen.height, 775);
  assert.strictEqual(offscreen.x, 0);
  assert.strictEqual(offscreen.y, 25);

  const tiny = clampBoundsToWorkArea({ x: -50, y: -10, width: 600, height: 400 }, { x: 0, y: 0, width: 800, height: 600 });
  assert.strictEqual(tiny.width, 720);
  assert.strictEqual(tiny.height, 480);
  assert.strictEqual(tiny.x, 0);
  assert.strictEqual(tiny.y, 0);
});

test('assistant-host: summarizePendingFromData 按待办总览口径统计并区分紧急状态', () => {
  const fmtLocal = ms => {
    const d = new Date(ms);
    const pad = n => String(n).padStart(2, '0');
    return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
  };
  const soon = fmtLocal(Date.now() + 20 * 60 * 1000);
  const overdue = fmtLocal(Date.now() - 20 * 60 * 1000);
  const later = fmtLocal(Date.now() + 5 * 3600 * 1000);
  const s = summarizePendingFromData({
    my_projects: ['RoomMatch2', 'MergeX11'],
    auto: {
      tasks: [
        { project: 'RoomMatch2', status: 'awaiting' },
        { project: 'MergeX11', status: 'review' },
        { project: 'OtherProj', status: 'review' },
        { project: 'RoomMatch2', status: 'done' }
      ]
    },
    desk: { items: [{ project: 'MergeX11', status: 'confirm' }, { project: 'MergeX11', status: 'working' }, { project: 'OtherProj', status: 'confirm' }] },
    reopens: { items: [{ project: 'RoomMatch2', state: 'pending' }, { project: 'RoomMatch2', state: 'done' }] },
    feeds: { uploads: [{ project: 'RoomMatch2', collision: true }, { project: 'OtherProj', collision: true }] },
    promises: { open: [{ due: soon }, { due: later }] },
    waits: { open: [{ due: overdue }, { due: later }] },
    requirements: [
      { message_id: 'm1', req_root: 'r1', project: 'RoomMatch2', show: true, handled: false },
      { message_id: 'm2', req_root: 'r1', project: 'RoomMatch2', show: true, handled: false },
      { message_id: 'm3', req_root: 'r2', project: 'MergeX11', show: true, handled: true },
      { message_id: 'm4', req_root: 'r3', project: 'OtherProj', show: true, handled: false }
    ],
    build_groups: [
      { project: 'RoomMatch2', has_recent_failure: true },
      { project: 'OtherProj', has_recent_failure: true }
    ],
    jira: { mine: [{ key: 'RM2-1' }] }
  });
  // 有 mine 字段时只数指派给我的需求，和控制台默认视图一致
  const mineOnly = summarizePendingFromData({
    requirements: [
      { message_id: 'm1', req_root: 'r1', project: 'A', show: true, handled: false },
      { message_id: 'm5', req_root: 'r5', project: 'A', show: true, handled: false }
    ],
    mine: { req: ['m1'] }
  });
  assert.strictEqual(mineOnly.reqs, 1);
  // decide = awaiting(1) + review(1) + reopen(1) + collision(1) + soon promise(1) + overdue wait(1) + 桌面待确认(1) = 7
  assert.strictEqual(s.decide, 7);
  // reqs grouped by req_root = 1 (r1)
  assert.strictEqual(s.reqs, 1);
  assert.strictEqual(s.buildFailures, 1);
  assert.strictEqual(s.jiraMine, 1);
  assert.strictEqual(s.urgent, true);
  assert.strictEqual(s.total, 9);   // 待决定 7 + 新需求 1 + Jira 1
  assert.ok(s.summary.includes('7 项待决定'));

  const calm = summarizePendingFromData({
    my_projects: ['RoomMatch2'],
    requirements: [{ message_id: 'm1', project: 'RoomMatch2', show: true, handled: false }],
    build_groups: []
  });
  assert.strictEqual(calm.decide, 0);
  assert.strictEqual(calm.reqs, 1);
  assert.strictEqual(calm.urgent, false);
  assert.strictEqual(calm.total, 1);
});

test('assistant-host: getPendingSummary 请求在线助手 /api/data，离线时返回 0', async () => {
  const stub = http.createServer((req, res) => {
    if (req.url === '/api/data') {
      res.writeHead(200, { 'Content-Type': 'application/json' });
      res.end(JSON.stringify({
        my_projects: ['RoomMatch2'],
        auto: { tasks: [{ project: 'RoomMatch2', status: 'review' }] },
        requirements: []
      }));
      return;
    }
    res.writeHead(200, { 'Content-Type': 'text/html; charset=utf-8' });
    res.end('<!DOCTYPE html><html><head><title>钉钉私人助手</title></head></html>');
  });
  await new Promise(r => stub.listen(0, '127.0.0.1', r));
  const port = stub.address().port;
  const { MockBrowserWindow } = createMockWindowFactory();
  const host = createAssistantHost({
    BrowserWindow: MockBrowserWindow,
    safeStorage: createMockSafeStorage(true),
    dataDir: fs.mkdtempSync(path.join(os.tmpdir(), 'csm-ah-pend-')),
    assistantDir: path.join(__dirname, '..', 'assistant'),
    preferredPort: port,
    shell: { openExternal: () => {} },
    dialog: { showOpenDialog: async () => ({ canceled: true }) },
    Notification: { isSupported: () => false },
    log: () => {}
  });
  try {
    const res = await host.getPendingSummary();
    assert.strictEqual(res.online, true);
    assert.strictEqual(res.decide, 1);
    assert.strictEqual(res.total, 1);
    assert.strictEqual(res.urgent, true);
    await new Promise(r => stub.close(r));
    const offline = await host.getPendingSummary();
    assert.strictEqual(offline.online, false);
    assert.strictEqual(offline.total, 0);
  } finally {
    host.dispose();
    try { await new Promise(r => stub.close(r)); } catch (_) {}
  }
});

test('assistant-host: runDwsLogin 去掉 --recommend 并在已知报错时提示回退设备码登录', async () => {
  const captured = [];
  const { MockBrowserWindow } = createMockWindowFactory();
  const host = createAssistantHost({
    BrowserWindow: MockBrowserWindow,
    safeStorage: createMockSafeStorage(true),
    dataDir: fs.mkdtempSync(path.join(os.tmpdir(), 'csm-ah-login-')),
    assistantDir: path.join(__dirname, '..', 'assistant'),
    shell: { openExternal: () => {} },
    dialog: { showOpenDialog: async () => ({ canceled: true }) },
    Notification: { isSupported: () => false },
    spawnImpl: (bin, args) => {
      captured.push({ bin, args });
      const proc = createMockChild();
      setImmediate(() => {
        proc.stderr.emit('data', Buffer.from('{"error":{"message":"PAT batch plan result missing data.selectedScopes"}}'));
        proc.emit('close', 5);
      });
      return proc;
    },
    killTreeImpl: proc => proc.kill(),
    log: () => {}
  });

  const res = await host.runDwsLogin({ device: false });
  assert.strictEqual(captured.length, 1);
  assert.strictEqual(captured[0].args.includes('--recommend'), false);
  assert.strictEqual(res.ok, false);
  assert.strictEqual(res.fallbackDevice, true);
  assert.ok(res.error.includes('设备码登录'));
});

test('assistant-host: 清除授权后不继承宿主机 env 中的 JIRA/JENKINS Token，且同步清理 profile.json', async () => {
  const prevJira = process.env.JIRA_API_TOKEN;
  const prevJenkins = process.env.JENKINS_TOKEN;
  const prevMcpJenkins = process.env.MCP_JENKINS_API_TOKEN;
  process.env.JIRA_API_TOKEN = 'INHERITED_SHELL_JIRA_TOKEN';
  process.env.JENKINS_TOKEN = 'INHERITED_SHELL_JENKINS_TOKEN';
  process.env.MCP_JENKINS_API_TOKEN = 'INHERITED_MCP_JENKINS_TOKEN';

  const dataDir = fs.mkdtempSync(path.join(os.tmpdir(), 'csm-ah-envclr-'));
  const assistantDataDir = path.join(dataDir, 'dingtalk-assistant');
  fs.mkdirSync(assistantDataDir, { recursive: true });
  const profileFile = path.join(assistantDataDir, 'profile.json');
  fs.writeFileSync(profileFile, JSON.stringify({
    user_name: '张三',
    user_id: 'u1',
    corp_id: 'c1',
    corp_name: '测试公司',
    dws_authenticated: true,
    dws_refresh_expires_at: '2027-01-01T00:00:00Z',
    jira_username: 'zhang.san',
    jira_display_name: '张三',
    jira_email: 'zhang.san@example.com'
  }, null, 2));

  const spawnedEnvs = [];
  const { MockBrowserWindow } = createMockWindowFactory();
  const host = createAssistantHost({
    BrowserWindow: MockBrowserWindow,
    safeStorage: createMockSafeStorage(true),
    dataDir,
    assistantDir: path.join(__dirname, '..', 'assistant'),
    preferredPort: 59990,
    readyTimeoutMs: 250,
    shell: { openExternal: () => {} },
    dialog: { showOpenDialog: async () => ({ canceled: true }) },
    Notification: { isSupported: () => false },
    spawnImpl: (_bin, args, opts) => {
      spawnedEnvs.push({ args, env: opts && opts.env });
      const proc = createMockChild();
      if (args && args.includes('logout')) {
        setImmediate(() => proc.emit('close', 0));
      }
      return proc;
    },
    killTreeImpl: proc => proc.kill(),
    log: () => {}
  });

  try {
    host.saveSecret('jira_token', 'SAVED_PAT');
    await host.clearJiraAuth();
    // openWindow 会调用 spawnImpl 启动 server.py，检查其 env 不含继承的 JIRA/JENKINS Token
    await host.openWindow({ forceIsolated: true });
    const srvSpawn = spawnedEnvs.find(s => s.env && s.env.CSM_ASSISTANT_PORT);
    assert.ok(srvSpawn, '应当尝试启动 server.py');
    assert.strictEqual(srvSpawn.env.JIRA_API_TOKEN, undefined);
    assert.strictEqual(srvSpawn.env.JENKINS_TOKEN, undefined);
    assert.strictEqual(srvSpawn.env.MCP_JENKINS_API_TOKEN, undefined);

    const profAfterJira = JSON.parse(fs.readFileSync(profileFile, 'utf8'));
    assert.strictEqual(profAfterJira.jira_username, '');
    assert.strictEqual(profAfterJira.jira_display_name, '');
    assert.strictEqual(profAfterJira.jira_email, '');
    assert.strictEqual(profAfterJira.dws_authenticated, true);
    assert.strictEqual(profAfterJira.user_name, '张三');

    const out = await host.logoutDws();
    assert.strictEqual(out.ok, true);
    const profAfterDws = JSON.parse(fs.readFileSync(profileFile, 'utf8'));
    assert.strictEqual(profAfterDws.dws_authenticated, false);
    assert.strictEqual(profAfterDws.user_name, '');
    assert.strictEqual(profAfterDws.user_id, '');
  } finally {
    host.dispose();
    if (prevJira === undefined) delete process.env.JIRA_API_TOKEN; else process.env.JIRA_API_TOKEN = prevJira;
    if (prevJenkins === undefined) delete process.env.JENKINS_TOKEN; else process.env.JENKINS_TOKEN = prevJenkins;
    if (prevMcpJenkins === undefined) delete process.env.MCP_JENKINS_API_TOKEN; else process.env.MCP_JENKINS_API_TOKEN = prevMcpJenkins;
  }
});

test('assistant-host: logoutDws / clearJiraAuth / clearJenkinsAuth 清理对应账号凭证', async () => {
  const cmds = [];
  const { MockBrowserWindow } = createMockWindowFactory();
  const host = createAssistantHost({
    BrowserWindow: MockBrowserWindow,
    safeStorage: createMockSafeStorage(true),
    dataDir: fs.mkdtempSync(path.join(os.tmpdir(), 'csm-ah-clr-')),
    assistantDir: path.join(__dirname, '..', 'assistant'),
    shell: { openExternal: () => {} },
    dialog: { showOpenDialog: async () => ({ canceled: true }) },
    Notification: { isSupported: () => false },
    spawnImpl: (bin, args) => {
      cmds.push({ bin, args });
      const proc = createMockChild();
      setImmediate(() => proc.emit('close', 0));
      return proc;
    },
    killTreeImpl: proc => proc.kill(),
    log: () => {}
  });
  host.saveSecret('jira_token', 'JT');
  host.saveSecret('jira_base', 'https://jira.example.com');
  host.saveSecret('jenkins_token', 'KT');
  host.saveSecret('jenkins_url', 'https://jk.example.com');
  host.saveSecret('jenkins_user', 'u');

  await host.clearJiraAuth();
  assert.strictEqual(host.getSecret('jira_token'), '');
  assert.strictEqual(host.getSecret('jira_base'), '');
  assert.strictEqual(host.getSecret('jenkins_token'), 'KT');

  await host.clearJenkinsAuth();
  assert.strictEqual(host.getSecret('jenkins_token'), '');
  assert.strictEqual(host.getSecret('jenkins_url'), '');
  assert.strictEqual(host.getSecret('jenkins_user'), '');

  const out = await host.logoutDws();
  assert.strictEqual(out.ok, true);
  assert.ok(cmds.some(c => c.args[0] === 'auth' && c.args[1] === 'logout'));
});

test('assistant-host: verifyAndSaveJenkinsToken 使用 Basic Auth 校验并加密保存', async () => {
  const expectedAuth = 'Basic ' + Buffer.from('alice:JK_TOK_999', 'utf8').toString('base64');
  const jkServer = http.createServer((req, res) => {
    if (req.url === '/me/api/json') {
      if (req.headers.authorization === expectedAuth) {
        res.writeHead(200, { 'Content-Type': 'application/json' });
        res.end(JSON.stringify({ id: 'alice', fullName: 'Alice Zhang' }));
        return;
      }
      res.writeHead(401);
      res.end('unauthorized');
      return;
    }
    res.writeHead(404);
    res.end();
  });
  await new Promise(r => jkServer.listen(0, '127.0.0.1', r));
  const jenkinsUrl = `http://127.0.0.1:${jkServer.address().port}`;
  const dataDir = fs.mkdtempSync(path.join(os.tmpdir(), 'csm-ah-jk-'));
  const { MockBrowserWindow } = createMockWindowFactory();
  const host = createAssistantHost({
    BrowserWindow: MockBrowserWindow,
    safeStorage: createMockSafeStorage(true),
    dataDir,
    assistantDir: path.join(__dirname, '..', 'assistant'),
    shell: { openExternal: () => {} },
    dialog: { showOpenDialog: async () => ({ canceled: true }) },
    Notification: { isSupported: () => false },
    log: () => {}
  });
  try {
    const bad = await host.verifyAndSaveJenkinsToken({ jenkinsUrl, username: 'alice', token: 'WRONG' });
    assert.strictEqual(bad.ok, false);
    assert.strictEqual(host.getSecret('jenkins_token'), '');

    const ok = await host.verifyAndSaveJenkinsToken({ jenkinsUrl, username: 'alice', token: 'JK_TOK_999' });
    assert.strictEqual(ok.ok, true);
    assert.strictEqual(ok.user.id, 'alice');
    assert.strictEqual(ok.user.fullName, 'Alice Zhang');
    assert.strictEqual(host.getSecret('jenkins_token'), 'JK_TOK_999');
    assert.strictEqual(host.getSecret('jenkins_user'), 'alice');
    assert.strictEqual(host.getSecret('jenkins_url'), jenkinsUrl);
    const raw = fs.readFileSync(path.join(dataDir, 'dingtalk-assistant', 'secrets.json'), 'utf8');
    assert.strictEqual(raw.includes('JK_TOK_999'), false);
  } finally {
    host.dispose();
    await new Promise(r => jkServer.close(r));
  }
});

test('assistant-host: runClaudeLogin / logoutClaude 调用 claude auth 子命令', async () => {
  const cmds = [];
  const { MockBrowserWindow } = createMockWindowFactory();
  const host = createAssistantHost({
    BrowserWindow: MockBrowserWindow,
    safeStorage: createMockSafeStorage(true),
    dataDir: fs.mkdtempSync(path.join(os.tmpdir(), 'csm-ah-claude-')),
    assistantDir: path.join(__dirname, '..', 'assistant'),
    shell: { openExternal: () => {} },
    dialog: { showOpenDialog: async () => ({ canceled: true }) },
    Notification: { isSupported: () => false },
    spawnImpl: (bin, args) => {
      cmds.push({ bin, args });
      const proc = createMockChild();
      setImmediate(() => proc.emit('close', 0));
      return proc;
    },
    killTreeImpl: proc => proc.kill(),
    log: () => {}
  });
  const login = await host.runClaudeLogin();
  assert.strictEqual(login.ok, true);
  assert.deepStrictEqual(cmds[0].args, ['auth', 'login']);

  const logout = await host.logoutClaude();
  assert.strictEqual(logout.ok, true);
  assert.deepStrictEqual(cmds[1].args, ['auth', 'logout']);
});

test('assistant-host: widget 设置持久化、透明度钳制、开机自启与开关控制', () => {
  const dataDir = fs.mkdtempSync(path.join(os.tmpdir(), 'csm-ah-wid-'));
  const { MockBrowserWindow, created } = createMockWindowFactory();
  let loginItemState = { openAtLogin: false };
  const mockApp = {
    getLoginItemSettings: () => ({ openAtLogin: loginItemState.openAtLogin }),
    setLoginItemSettings: opts => { loginItemState = { ...opts }; }
  };
  const host = createAssistantHost({
    BrowserWindow: MockBrowserWindow,
    safeStorage: createMockSafeStorage(true),
    appImpl: mockApp,
    dataDir,
    assistantDir: path.join(__dirname, '..', 'assistant'),
    preferredPort: 59991,
    shell: { openExternal: () => {} },
    dialog: { showOpenDialog: async () => ({ canceled: true }) },
    Notification: { isSupported: () => false },
    log: () => {}
  });
  try {
    const def = host.getWidgetSettings();
    assert.strictEqual(def.enabled, false);
    assert.strictEqual(def.alwaysOnTop, true);
    assert.strictEqual(def.autoStart, false);
    assert.strictEqual(def.autoStartSupported, true);

    const on = host.updateWidgetSettings({ enabled: true, alwaysOnTop: false, autoStart: true, opacity: 0.2 });
    assert.strictEqual(on.enabled, true);
    assert.strictEqual(on.alwaysOnTop, false);
    assert.strictEqual(on.autoStart, true);
    assert.strictEqual(loginItemState.openAtLogin, true);
    assert.strictEqual(on.opacity, 0.5);
    assert.strictEqual(on.visible, true);
    assert.strictEqual(created.length, 1);

    const off = host.updateWidgetSettings({ enabled: false, autoStart: false });
    assert.strictEqual(off.enabled, false);
    assert.strictEqual(off.autoStart, false);
    assert.strictEqual(loginItemState.openAtLogin, false);
    assert.strictEqual(off.visible, false);
  } finally {
    host.dispose();
  }
});
