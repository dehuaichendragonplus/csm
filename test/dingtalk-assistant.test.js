'use strict';
const { test } = require('node:test');
const assert = require('node:assert');
const http = require('node:http');
const fs = require('node:fs');
const path = require('node:path');
const os = require('node:os');
const {
  DEFAULT_URL,
  normalizeLoopbackUrl,
  probeDingTalkAssistant
} = require('../lib/dingtalk-assistant');

function startStubServer(handler) {
  return new Promise((resolve, reject) => {
    const server = http.createServer(handler);
    server.once('error', reject);
    server.listen(0, '127.0.0.1', () => {
      const { port } = server.address();
      resolve({
        url: `http://127.0.0.1:${port}/`,
        close: () => new Promise(r => server.close(r))
      });
    });
  });
}

test('dingtalk-assistant: normalizeLoopbackUrl 仅放行本机 HTTP 回环地址', () => {
  assert.strictEqual(normalizeLoopbackUrl('http://127.0.0.1:8787'), 'http://127.0.0.1:8787/');
  assert.strictEqual(normalizeLoopbackUrl('http://localhost:8787/'), 'http://localhost:8787/');
  assert.strictEqual(normalizeLoopbackUrl('http://example.com:8787/'), null);
  assert.strictEqual(normalizeLoopbackUrl('https://127.0.0.1:8787/'), null);
  assert.strictEqual(normalizeLoopbackUrl('javascript:alert(1)'), null);
});

test('dingtalk-assistant: 命中钉钉私人助手标题时返回在线', async () => {
  const stub = await startStubServer((_req, res) => {
    res.writeHead(200, { 'Content-Type': 'text/html; charset=utf-8' });
    res.end('<!DOCTYPE html><html><head><title>钉钉私人助手</title></head><body>ok</body></html>');
  });
  try {
    const res = await probeDingTalkAssistant({ url: stub.url });
    assert.deepStrictEqual(res, { online: true, url: stub.url });
  } finally {
    await stub.close();
  }
});

test('dingtalk-assistant: 同端口其他服务或非 200 状态返回离线', async () => {
  const other = await startStubServer((_req, res) => {
    res.writeHead(200, { 'Content-Type': 'text/html; charset=utf-8' });
    res.end('<html><head><title>Other App</title></head></html>');
  });
  const badStatus = await startStubServer((_req, res) => {
    res.writeHead(503, { 'Content-Type': 'text/html; charset=utf-8' });
    res.end('<html><head><title>钉钉私人助手</title></head></html>');
  });
  try {
    assert.deepStrictEqual(await probeDingTalkAssistant({ url: other.url }), { online: false, url: other.url });
    assert.deepStrictEqual(await probeDingTalkAssistant({ url: badStatus.url }), { online: false, url: badStatus.url });
  } finally {
    await other.close();
    await badStatus.close();
  }
});

test('dingtalk-assistant: 端口未监听或超时返回离线', async () => {
  const closed = await startStubServer((_req, res) => res.end());
  const closedUrl = closed.url;
  await closed.close();
  assert.deepStrictEqual(await probeDingTalkAssistant({ url: closedUrl }), { online: false, url: closedUrl });

  const slow = await startStubServer((_req, _res) => {
    // 故意不响应以触发超时
  });
  try {
    const res = await probeDingTalkAssistant({ url: slow.url, timeoutMs: 80 });
    assert.deepStrictEqual(res, { online: false, url: slow.url });
  } finally {
    await slow.close();
  }
});

test('dingtalk-assistant: 非回环地址直接拒绝探测', async () => {
  const res = await probeDingTalkAssistant({ url: 'http://example.com:8787/' });
  assert.deepStrictEqual(res, { online: false, url: DEFAULT_URL });
});

test('dingtalk-assistant API: GET /api/dingtalk-assistant/status 透传探测结果', async () => {
  const stub = await startStubServer((_req, res) => {
    res.writeHead(200, { 'Content-Type': 'text/html; charset=utf-8' });
    res.end('<!DOCTYPE html><html><head><title>钉钉私人助手</title></head></html>');
  });
  const { main } = require('../server');
  const dataDir = fs.mkdtempSync(path.join(os.tmpdir(), 'csm-dingtalk-'));
  const { port, server } = await main({
    dataDir,
    port: 0,
    openBrowser: false,
    dingtalkAssistantUrl: stub.url
  });
  try {
    let resp = await fetch(`http://localhost:${port}/api/dingtalk-assistant/status`);
    assert.strictEqual(resp.status, 200);
    assert.deepStrictEqual(await resp.json(), { online: true, url: stub.url });

    await stub.close();
    resp = await fetch(`http://localhost:${port}/api/dingtalk-assistant/status`);
    assert.strictEqual(resp.status, 200);
    assert.deepStrictEqual(await resp.json(), { online: false, url: stub.url });
  } finally {
    await new Promise(r => server.close(r));
    try { await stub.close(); } catch (_) {}
  }
});
