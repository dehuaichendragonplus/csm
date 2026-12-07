const { test } = require('node:test');
const assert = require('node:assert');
const { withRetry, isRetryable, isRateLimitError, createRateLimiter } = require('../lib/drive-api');

const err = (code, reason, headers) => Object.assign(new Error(`e${code}`), {
  code,
  errors: reason ? [{ reason }] : undefined,
  response: headers ? { status: code, headers } : undefined
});

test('isRetryable：429 / 5xx / 403 限流 / 网络错误可重试，403 无权限与 404 不重试', () => {
  assert.ok(isRetryable(err(429)));
  assert.ok(isRetryable(err(503)));
  assert.ok(isRetryable(err('500')));
  assert.ok(isRetryable(err(403, 'userRateLimitExceeded')));
  assert.ok(isRetryable(err('ECONNRESET')));
  assert.ok(!isRetryable(err(403, 'insufficientPermissions')));
  assert.ok(!isRetryable(err(404)));
  assert.ok(isRateLimitError(err(429)));
  assert.ok(isRateLimitError(err(403, 'rateLimitExceeded')));
  assert.ok(!isRateLimitError(err(503)));
});

test('withRetry：限流后退避重试直到成功；不可重试的错误立即抛出', async () => {
  const waits = [];
  let n = 0;
  const v = await withRetry(async () => { if (++n < 3) throw err(429); return 'ok'; }, { sleep: async ms => { waits.push(ms); } });
  assert.strictEqual(v, 'ok');
  assert.strictEqual(waits.length, 2);
  assert.ok(waits[1] > waits[0] * 1.2, '指数退避');

  let m = 0;
  await assert.rejects(withRetry(async () => { m++; throw err(404); }, { sleep: async () => {} }), /e404/);
  assert.strictEqual(m, 1);

  let k = 0;
  await assert.rejects(withRetry(async () => { k++; throw err(500); }, { retries: 2, sleep: async () => {} }), /e500/);
  assert.strictEqual(k, 3);
});

test('withRetry：429 限流支持 rateLimitBaseMs 与 Retry-After 响应头', async () => {
  const waits = [];
  let n = 0;
  await withRetry(async () => {
    n++;
    if (n === 1) throw err(429);
    if (n === 2) throw err(429, null, { 'Retry-After': '45' });
    return 'ok';
  }, {
    baseMs: 500,
    maxMs: 65000,
    rateLimitBaseMs: 15000,
    rateLimitMaxMs: 65000,
    sleep: async ms => { waits.push(ms); }
  });
  assert.strictEqual(waits.length, 2);
  assert.ok(waits[0] >= 15000 * 0.75, `第 1 次 429 应按 rateLimitBaseMs 等待，实际 ${waits[0]}`);
  assert.ok(waits[1] >= 45000, `第 2 次 429 应遵守 Retry-After >= 45s，实际 ${waits[1]}`);
});

test('createRateLimiter：窗口内达到上限时自动等待窗口滑出', async () => {
  let t = 1000;
  const sleeps = [];
  const limiter = createRateLimiter({
    maxPerWindow: 3,
    windowMs: 60000,
    now: () => t,
    sleep: async ms => { sleeps.push(ms); t += ms; }
  });
  const waits = [];
  for (const gap of [10000, 10000, 100, 100, 100]) {
    await limiter(ms => waits.push(ms));
    t += gap;
  }
  assert.strictEqual(sleeps.length, 2, '第 4、5 次请求应分别等待最早的错峰请求滑出窗口');
  assert.ok(sleeps[0] >= 39000, `第 4 次应等待约 40s，实际 ${sleeps[0]}`);
  assert.ok(sleeps[1] >= 9000, `第 5 次应等待约 10s，实际 ${sleeps[1]}`);
  assert.strictEqual(waits.length, 2);
});
