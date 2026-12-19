'use strict';
const http = require('node:http');

const DEFAULT_URL = 'http://127.0.0.1:8787/';
const EXPECTED_TITLE = '钉钉私人助手';
const DEFAULT_TIMEOUT_MS = 800;
const MAX_READ_BYTES = 16 * 1024;
const LOOPBACK_HOSTS = new Set(['127.0.0.1', 'localhost', '::1', '[::1]']);

function normalizeLoopbackUrl(rawUrl) {
  let parsed;
  try {
    parsed = new URL(String(rawUrl || DEFAULT_URL));
  } catch (_) {
    return null;
  }
  if (parsed.protocol !== 'http:') return null;
  if (!LOOPBACK_HOSTS.has(parsed.hostname)) return null;
  return parsed.toString();
}

function hasExpectedTitle(html) {
  const m = /<title[^>]*>([\s\S]*?)<\/title>/i.exec(html);
  return Boolean(m && m[1].trim() === EXPECTED_TITLE);
}

/**
 * 探测本机「钉钉私人助手」控制台是否在线。
 * 仅允许请求本机回环地址，并通过 <title> 校验目标服务身份，避免误识别其他占用同端口的服务。
 */
function probeDingTalkAssistant({ url = DEFAULT_URL, timeoutMs = DEFAULT_TIMEOUT_MS } = {}) {
  const targetUrl = normalizeLoopbackUrl(url);
  if (!targetUrl) {
    return Promise.resolve({ online: false, url: DEFAULT_URL });
  }

  return new Promise(resolve => {
    let settled = false;
    const finish = online => {
      if (settled) return;
      settled = true;
      resolve({ online: Boolean(online), url: targetUrl });
    };

    let req;
    try {
      req = http.get(targetUrl, { headers: { Accept: 'text/html' } }, res => {
        if (res.statusCode !== 200) {
          res.resume();
          return finish(false);
        }
        const chunks = [];
        let total = 0;
        const done = () => {
          const text = Buffer.concat(chunks).toString('utf8');
          finish(hasExpectedTitle(text));
        };
        res.on('data', chunk => {
          const buf = Buffer.isBuffer(chunk) ? chunk : Buffer.from(chunk);
          const remaining = MAX_READ_BYTES - total;
          if (remaining > 0) {
            const slice = buf.length > remaining ? buf.subarray(0, remaining) : buf;
            chunks.push(slice);
            total += slice.length;
          }
          // 命中 <title> 或读满上限就提前结束，减少探测开销
          const soFar = Buffer.concat(chunks).toString('utf8');
          if (hasExpectedTitle(soFar)) {
            res.destroy();
            return finish(true);
          }
          if (total >= MAX_READ_BYTES || /<\/head>/i.test(soFar)) {
            res.destroy();
            done();
          }
        });
        res.on('end', done);
        res.on('error', () => finish(false));
      });
    } catch (_) {
      return finish(false);
    }

    req.setTimeout(timeoutMs, () => {
      req.destroy();
      finish(false);
    });
    req.on('error', () => finish(false));
  });
}

module.exports = {
  DEFAULT_URL,
  EXPECTED_TITLE,
  normalizeLoopbackUrl,
  hasExpectedTitle,
  probeDingTalkAssistant
};
