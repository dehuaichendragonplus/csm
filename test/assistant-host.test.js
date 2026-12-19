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
  // decide = awaiting(1) + review(1) + reopen(1) + collision(1) + soon promise(1) + overdue wait(1) = 6
  assert.strictEqual(s.decide, 6);
  // reqs grouped by req_root = 1 (r1)
  assert.strictEqual(s.reqs, 1);
  assert.strictEqual(s.buildFailures, 1);
  assert.strictEqual(s.jiraMine, 1);
  assert.strictEqual(s.urgent, true);
  assert.strictEqual(s.total, 6);
  assert.ok(s.summary.includes('6 项待决定'));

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

test('assistant-host: loginJiraWithAccount 通过登录会话自动签发 PAT、加密保存并清理临时会话', async () => {
  let clearedStorage = false;
  let capturedPatBody = null;
  const jiraServer = http.createServer((req, res) => {
    if (req.url === '/rest/api/2/myself') {
      const auth = req.headers.authorization || '';
      const cookie = req.headers.cookie || '';
      if (auth === 'Bearer MINTED_PAT_XYZ' || cookie.includes('JSESSIONID=VALID_SESS')) {
        res.writeHead(200, { 'Content-Type': 'application/json' });
        res.end(JSON.stringify({ name: 'lisi', displayName: '李四', emailAddress: 'lisi@example.com' }));
        return;
      }
      res.writeHead(401);
      res.end('{}');
      return;
    }
    if (req.method === 'POST' && req.url === '/rest/pat/latest/tokens') {
      let body = '';
      req.on('data', c => { body += c; });
      req.on('end', () => {
        capturedPatBody = JSON.parse(body || '{}');
        res.writeHead(201, { 'Content-Type': 'application/json' });
        res.end(JSON.stringify({ id: 9, name: capturedPatBody.name, rawToken: 'MINTED_PAT_XYZ' }));
      });
      return;
    }
    res.writeHead(200, { 'Content-Type': 'text/html; charset=utf-8' });
    res.end('<html><body>login</body></html>');
  });
  await new Promise(r => jiraServer.listen(0, '127.0.0.1', r));
  const jiraBase = `http://127.0.0.1:${jiraServer.address().port}`;

  class FakeLoginWin extends EventEmitter {
    constructor(opts) {
      super();
      this.opts = opts;
      this.destroyed = false;
      this.webContents = Object.assign(new EventEmitter(), {
        session: {
          cookies: {
            get: async () => [{ name: 'JSESSIONID', value: 'VALID_SESS' }]
          },
          clearStorageData: async () => { clearedStorage = true; }
        }
      });
    }
    isDestroyed() { return this.destroyed; }
    loadURL() {
      // 模拟用户登录完成跳转回首页
      setImmediate(() => this.webContents.emit('did-navigate', {}, `${jiraBase}/secure/Dashboard.jspa`));
      return Promise.resolve();
    }
    destroy() { this.destroyed = true; this.emit('closed'); }
  }

  const dataDir = fs.mkdtempSync(path.join(os.tmpdir(), 'csm-ah-jira-'));
  const host = createAssistantHost({
    BrowserWindow: FakeLoginWin,
    safeStorage: createMockSafeStorage(true),
    dataDir,
    assistantDir: path.join(__dirname, '..', 'assistant'),
    shell: { openExternal: () => {} },
    dialog: { showOpenDialog: async () => ({ canceled: true }) },
    Notification: { isSupported: () => false },
    log: () => {}
  });
  try {
    const res = await host.loginJiraWithAccount({ jiraBase });
    assert.strictEqual(res.ok, true);
    assert.strictEqual(res.user.name, 'lisi');
    assert.strictEqual(res.user.displayName, '李四');
    assert.strictEqual(host.getSecret('jira_token'), 'MINTED_PAT_XYZ');
    assert.strictEqual(host.getSecret('jira_base'), jiraBase);
    assert.strictEqual(clearedStorage, true);
    assert.ok(capturedPatBody && String(capturedPatBody.name).startsWith('CSM-Assistant-'));
    // 确认落盘密文不含明文 PAT
    const rawSecrets = fs.readFileSync(path.join(dataDir, 'dingtalk-assistant', 'secrets.json'), 'utf8');
    assert.strictEqual(rawSecrets.includes('MINTED_PAT_XYZ'), false);
  } finally {
    host.dispose();
    await new Promise(r => jiraServer.close(r));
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
