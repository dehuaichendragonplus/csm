'use strict';
const fs = require('node:fs');
const path = require('node:path');
const { Readable } = require('node:stream');
const { pipeline } = require('node:stream/promises');
const { google } = require('googleapis');
const { XLSX_TITLE_MAX, matchTruncatedTitles, withFullTitles } = require('./sheet-titles');

const DEFAULT_CONCURRENCY = 5;

// ---------- 限流 / 临时故障重试 ----------
// Drive 对每个用户有 QPS 限制，表多时并发查询容易遇到 429 或 403 rateLimitExceeded；5xx 也多是临时故障
const RATE_LIMIT_REASONS = new Set(['rateLimitExceeded', 'userRateLimitExceeded', 'backendError', 'internalError']);
const NETWORK_CODES = new Set(['ECONNRESET', 'ETIMEDOUT', 'ECONNREFUSED', 'EAI_AGAIN', 'ENOTFOUND', 'EPIPE']);

function errorStatus(err) {
  if (!err) return null;
  const s = err.code != null ? err.code : (err.response && err.response.status);
  const n = Number(s);
  return Number.isInteger(n) ? n : s;
}

function isRetryable(err) {
  const status = errorStatus(err);
  if (status === 429 || (typeof status === 'number' && status >= 500 && status < 600)) return true;
  if (typeof status === 'string' && NETWORK_CODES.has(status)) return true;
  if (status === 403) {
    const errors = (err.errors || (err.response && err.response.data && err.response.data.error && err.response.data.error.errors)) || [];
    return errors.some(e => RATE_LIMIT_REASONS.has(e && e.reason));
  }
  return false;
}

function headerValue(headers, name) {
  if (!headers) return null;
  if (typeof headers.get === 'function') return headers.get(name);
  const target = name.toLowerCase();
  for (const k of Object.keys(headers)) {
    if (k.toLowerCase() === target) return headers[k];
  }
  return null;
}

function retryAfterMs(err) {
  const raw = headerValue(err && err.response && err.response.headers, 'retry-after');
  if (raw == null) return null;
  const s = String(raw).trim();
  if (!s) return null;
  const sec = Number(s);
  if (Number.isFinite(sec) && sec >= 0) return Math.min(120000, sec * 1000);
  const ts = Date.parse(s);
  if (Number.isFinite(ts)) return Math.min(120000, Math.max(0, ts - Date.now()));
  return null;
}

function isRateLimitError(err) {
  const status = errorStatus(err);
  if (status === 429) return true;
  if (status === 403) {
    const errors = (err.errors || (err.response && err.response.data && err.response.data.error && err.response.data.error.errors)) || [];
    if (errors.some(e => e && (e.reason === 'rateLimitExceeded' || e.reason === 'userRateLimitExceeded'))) return true;
  }
  const msg = String((err && err.message) || '');
  return /quota exceeded|rate.?limit/i.test(msg) && isRetryable(err);
}

const RETRY_DEFAULTS = { retries: 4, baseMs: 1000, maxMs: 16000 };
// Sheets API 每用户每分钟默认仅 60 次写入，触发 429 后需要跨过 60 秒窗口再重试
const SHEET_WRITE_RETRY = { retries: 6, baseMs: 2000, maxMs: 65000, rateLimitBaseMs: 15000, rateLimitMaxMs: 65000 };

// fn 每次重试都会重新调用，带上传内容的请求要在 fn 里重新创建流
async function withRetry(fn, opts = {}) {
  const {
    retries, baseMs, maxMs,
    rateLimitBaseMs, rateLimitMaxMs,
    sleep = ms => new Promise(r => setTimeout(r, ms)),
    shouldRetry = isRetryable,
    onRetry
  } = { ...RETRY_DEFAULTS, ...opts };
  for (let attempt = 0; ; attempt++) {
    try {
      return await fn();
    } catch (err) {
      if (attempt >= retries || !shouldRetry(err)) throw err;
      const rateLimited = isRateLimitError(err);
      const effBase = rateLimited && rateLimitBaseMs ? rateLimitBaseMs : baseMs;
      const effMax = rateLimited && rateLimitMaxMs ? rateLimitMaxMs : maxMs;
      // 指数退避 + 随机抖动，避免并发的几个请求同时重试再次撞上限流
      let waitMs = Math.min(effMax, effBase * 2 ** attempt) * (0.75 + Math.random() * 0.5);
      const raMs = retryAfterMs(err);
      if (raMs != null) waitMs = Math.max(waitMs, raMs);
      if (onRetry) onRetry({ attempt: attempt + 1, waitMs, error: err, rateLimited });
      await sleep(waitMs);
    }
  }
}

// 滑动窗口限流器：Google Sheets 写入配额为每用户每分钟 60 次，主动控制在 45 次 / 62 秒内，大表不再撞墙
const SHEETS_WRITE_MAX_PER_MIN = 45;
const SHEETS_WRITE_WINDOW_MS = 62000;

function createRateLimiter({ maxPerWindow = SHEETS_WRITE_MAX_PER_MIN, windowMs = SHEETS_WRITE_WINDOW_MS, now = () => Date.now(), sleep = ms => new Promise(r => setTimeout(r, ms)) } = {}) {
  const timestamps = [];
  let chain = Promise.resolve();
  return async function acquire(onWait) {
    const prev = chain;
    let release;
    chain = new Promise(r => { release = r; });
    await prev;
    try {
      while (true) {
        const t = now();
        while (timestamps.length && t - timestamps[0] >= windowMs) timestamps.shift();
        if (timestamps.length < maxPerWindow) {
          timestamps.push(t);
          return 0;
        }
        const waitMs = Math.max(50, windowMs - (t - timestamps[0]) + 50);
        if (typeof onWait === 'function') onWait(waitMs);
        await sleep(waitMs);
      }
    } finally {
      release();
    }
  };
}

const defaultSheetsWriteLimiter = createRateLimiter();

function describeError(err) {
  const status = errorStatus(err);
  return status === 403 ? 'forbidden' : status === 404 ? 'not_found' : status === 429 ? 'rate_limited' : (err && err.message) || 'unknown';
}

const CLOUD_FIELDS = 'id, modifiedTime, name, lastModifyingUser, owners';

function toCloudInfo(data) {
  const u = data.lastModifyingUser || null;
  let modifiedBy = (u && ((u.displayName && u.displayName.trim()) || (u.emailAddress && u.emailAddress.trim()))) || null;
  if (!modifiedBy) {
    if (u) {
      // API 返回了修改人结构但 displayName 与 emailAddress 均为空
      // 对应 Google Workspace 中已注销/删除的账号，对齐 Google 表格网页端的 Deleted account
      modifiedBy = '已删除账号';
    } else {
      // 无任何修改人信息，不回退 owner，直接标记为未知
      modifiedBy = '未知';
    }
  }
  return {
    modifiedTime: data.modifiedTime,
    name: data.name,
    modifiedBy: modifiedBy || null,
    error: null
  };
}

// 查询单个表的当前云端状态（上传前冲突检测、下载前记录基准时间用）；失败抛错
async function getCloudInfo(fileId, oauth2Client) {
  const drive = google.drive({ version: 'v3', auth: oauth2Client });
  const resp = await withRetry(() => drive.files.get({ fileId, fields: CLOUD_FIELDS, supportsAllDrives: true }));
  return toCloudInfo(resp.data);
}

const REQUEST_TIMEOUT_MS = 30000;  // 单个请求超时：网络卡住时不至于让整轮刷新一直挂着

// 逐个查询（批量请求失败或个别条目被限流时的兜底）
async function getModifiedTimesEach(spreadsheetIds, oauth2Client, concurrency = DEFAULT_CONCURRENCY, retryOpts = {}) {
  const drive = google.drive({ version: 'v3', auth: oauth2Client });
  const results = new Map();
  const queue = [...new Set(spreadsheetIds)];
  async function worker() {
    while (queue.length > 0) {
      const id = queue.shift();
      if (!id) return;
      try {
        // supportsAllDrives：放在共享云端硬盘里的表不带这个参数会返回 404
        const resp = await withRetry(() => drive.files.get({ fileId: id, fields: CLOUD_FIELDS, supportsAllDrives: true }, { timeout: REQUEST_TIMEOUT_MS }), retryOpts);
        results.set(id, toCloudInfo(resp.data));
      } catch (err) {
        results.set(id, { modifiedTime: null, name: null, modifiedBy: null, error: describeError(err) });
      }
    }
  }
  const workers = Array.from({ length: Math.min(concurrency, queue.length) }, () => worker());
  await Promise.all(workers);
  return results;
}

// ---------- 批量查询：一个 HTTP 请求查最多 100 个文件（Drive batch API） ----------
// 表多时逐个查询受网络往返时间限制（实测 81 张表约 48 秒），批量只要 1～3 秒
const BATCH_URL = 'https://www.googleapis.com/batch/drive/v3';
const BATCH_SIZE = 100;
// 批量请求正常 1～3 秒；偶尔首个连接会卡住，与其干等 30 秒，不如 10 秒超时后再试一次，仍失败才逐个查询
const BATCH_TIMEOUT_MS = 10000;
const BATCH_ATTEMPTS = 2;

function buildBatchBody(ids, boundary) {
  const fields = CLOUD_FIELDS.replace(/\s+/g, '');
  return ids.map((id, i) => [
    `--${boundary}`,
    'Content-Type: application/http',
    `Content-ID: <item${i}>`,
    '',
    `GET /drive/v3/files/${encodeURIComponent(id)}?fields=${fields}&supportsAllDrives=true HTTP/1.1`,
    '', ''
  ].join('\r\n')).join('') + `--${boundary}--`;
}

/** 解析 multipart/mixed 批量响应：返回 Map(下标 → { status, body }) */
function parseBatchResponse(text, contentType) {
  const m = /boundary="?([^";]+)"?/i.exec(contentType || '');
  if (!m) throw new Error('批量响应缺少 boundary');
  const out = new Map();
  for (const part of String(text).split(`--${m[1]}`)) {
    const idm = /Content-ID:\s*<response-item(\d+)>/i.exec(part);
    const sm = /HTTP\/1\.1 (\d{3})/.exec(part);
    if (!idm || !sm) continue;
    const jsonStart = part.indexOf('{', sm.index);
    let body = null;
    if (jsonStart >= 0) {
      try { body = JSON.parse(part.slice(jsonStart, part.lastIndexOf('}') + 1)); } catch (_) { body = null; }
    }
    out.set(Number(idm[1]), { status: Number(sm[1]), body });
  }
  return out;
}

function batchItemError(status, body) {
  const err = new Error((body && body.error && body.error.message) || `HTTP ${status}`);
  err.code = status;
  err.errors = (body && body.error && body.error.errors) || [];
  return err;
}

/**
 * 查询一批表格的云端修改时间 / 名称 / 最后修改人。返回 Map(id → { modifiedTime, name, modifiedBy, error })
 * 先用批量请求；被限流 / 临时故障的条目、整批失败的分块再逐个查询（带退避重试）
 * request：测试用，替代 oauth2Client.request
 */
// Drive 对「没有权限」和「不存在」都返回 404；Sheets 接口能分开：没权限 403、不存在 404。
// 返回 'no_access' / 'not_found'；判断不了（网络错误、Sheets API 未启用等）返回 null，保持原样
async function probeSheetAccess(spreadsheetId, oauth2Client) {
  const sheets = google.sheets({ version: 'v4', auth: oauth2Client });
  try {
    await sheets.spreadsheets.get({ spreadsheetId, fields: 'spreadsheetId' }, { timeout: REQUEST_TIMEOUT_MS });
    return null;
  } catch (err) {
    const status = errorStatus(err);
    if (status === 404) return 'not_found';
    const reasons = ((err && err.errors) || []).map(e => e && e.reason);
    const text = String((err && err.message) || '');
    // Sheets API 没启用也是 403，但 reason 是 accessNotConfigured / 提示 has not been used，不能当成没权限
    if (status === 403 && !reasons.includes('accessNotConfigured') && !/has not been used|is disabled|SERVICE_DISABLED/i.test(text)) return 'no_access';
    return null;
  }
}

const ACCESS_PROBE_LIMIT = 50;

// 把 not_found 细分成 no_access（表存在但当前账号没权限）；最多探测 ACCESS_PROBE_LIMIT 张，其余保持 not_found
async function classifyNotFound(results, accessProbe, concurrency = DEFAULT_CONCURRENCY) {
  if (!accessProbe) return;
  const queue = [...results].filter(([, v]) => v && v.error === 'not_found').map(([id]) => id).slice(0, ACCESS_PROBE_LIMIT);
  const worker = async () => {
    while (queue.length) {
      const id = queue.shift();
      let kind = null;
      try { kind = await accessProbe(id); } catch (_) { kind = null; }
      if (kind === 'no_access') results.set(id, { ...results.get(id), error: 'no_access' });
    }
  };
  await Promise.all(Array.from({ length: Math.min(concurrency, queue.length) }, worker));
}

async function getModifiedTimes(spreadsheetIds, oauth2Client, { request, concurrency = DEFAULT_CONCURRENCY, retryOpts = {}, accessProbe } = {}) {
  const ids = [...new Set(spreadsheetIds.filter(Boolean))];
  const results = new Map();
  if (ids.length === 0) return results;
  const send = request || (opts => oauth2Client.request(opts));
  const retry = [];
  const chunks = [];
  for (let i = 0; i < ids.length; i += BATCH_SIZE) chunks.push(ids.slice(i, i + BATCH_SIZE));
  await Promise.all(chunks.map(async chunk => {
    const boundary = `csm_batch_${Date.now()}_${Math.random().toString(36).slice(2)}`;
    let parts = null;
    for (let attempt = 0; attempt < BATCH_ATTEMPTS && !parts; attempt++) {
      try {
        const resp = await send({
          url: BATCH_URL,
          method: 'POST',
          headers: { 'Content-Type': `multipart/mixed; boundary=${boundary}` },
          data: buildBatchBody(chunk, boundary),
          responseType: 'text',
          timeout: BATCH_TIMEOUT_MS
        });
        const ctype = resp.headers && (typeof resp.headers.get === 'function' ? resp.headers.get('content-type') : resp.headers['content-type']);
        parts = parseBatchResponse(resp.data, ctype);
      } catch (_) { /* 再试一次，仍失败就逐个查询 */ }
    }
    if (!parts) {
      retry.push(...chunk);
      return;
    }
    chunk.forEach((id, i) => {
      const r = parts.get(i);
      if (!r) { retry.push(id); return; }
      if (r.status === 200 && r.body) { results.set(id, toCloudInfo(r.body)); return; }
      const err = batchItemError(r.status, r.body);
      if (isRetryable(err)) retry.push(id);
      else results.set(id, { modifiedTime: null, name: null, modifiedBy: null, error: describeError(err) });
    });
  }));
  if (retry.length) {
    const each = await getModifiedTimesEach(retry, oauth2Client, concurrency, retryOpts);
    for (const [id, info] of each) results.set(id, info);
  }
  const probe = accessProbe !== undefined ? accessProbe : (oauth2Client && !request ? id => probeSheetAccess(id, oauth2Client) : null);
  await classifyNotFound(results, probe, concurrency);
  return results;
}

// 当前授权的 Google 账号（写操作历史用）
async function getCurrentUser(oauth2Client) {
  const drive = google.drive({ version: 'v3', auth: oauth2Client });
  const resp = await withRetry(() => drive.about.get({ fields: 'user(displayName, emailAddress)' }));
  const u = resp.data.user || {};
  return { name: u.displayName || null, email: u.emailAddress || null };
}

const XLSX_MIME = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet';
const GOOGLE_SHEET_MIME = 'application/vnd.google-apps.spreadsheet';

// 查询单个云端文件的元信息（用于粘贴链接后自动解析）；失败时抛出带 reason 的错误
async function getFileInfo(fileId, oauth2Client) {
  const drive = google.drive({ version: 'v3', auth: oauth2Client });
  try {
    const resp = await withRetry(() => drive.files.get({
      fileId,
      fields: 'id, name, mimeType, modifiedTime, webViewLink, parents',
      supportsAllDrives: true
    }));
    return { ...resp.data, isGoogleSheet: resp.data.mimeType === GOOGLE_SHEET_MIME };
  } catch (err) {
    const status = err && err.code;
    const e = new Error(status === 404 ? '找不到这个文件（链接错误，或当前 Google 账号没有访问权限）'
      : status === 403 ? '当前 Google 账号没有这个文件的访问权限'
      : `查询云端文件失败：${err.message || err}`);
    e.status = status === 404 ? 404 : status === 403 ? 403 : 502;
    throw e;
  }
}

function fmtBytes(n) {
  const v = Number(n) || 0;
  if (v < 1024) return `${v} B`;
  if (v < 1024 * 1024) return `${(v / 1024).toFixed(1)} KB`;
  return `${(v / 1024 / 1024).toFixed(2)} MB`;
}

function emitProgress(onProgress, info) {
  if (typeof onProgress === 'function') {
    try { onProgress(info); } catch (_) {}
  }
}

// 用 xlsx 内容覆盖云端 Google Sheet（Drive 会自动把 xlsx 转换为原生表格并替换全部内容）
async function uploadXlsxToSheet(spreadsheetId, buffer, oauth2Client, { onProgress } = {}) {
  const drive = google.drive({ version: 'v3', auth: oauth2Client });
  const total = buffer.length || 1;
  const CHUNK = 64 * 1024;
  const resp = await withRetry(() => {
    let offset = 0;
    let lastEmit = 0;
    const body = new Readable({
      read() {
        if (offset >= buffer.length) {
          emitProgress(onProgress, { stage: 'converting', percent: 88, detail: '正在等待云端转换为 Google 表格…' });
          this.push(null);
          return;
        }
        const end = Math.min(offset + CHUNK, buffer.length);
        const slice = buffer.subarray(offset, end);
        offset = end;
        const now = Date.now();
        if (offset === buffer.length || now - lastEmit >= 100) {
          lastEmit = now;
          const pct = 25 + Math.round((offset / total) * 60);
          emitProgress(onProgress, {
            stage: 'uploading',
            percent: pct,
            detail: `正在上传文件（${fmtBytes(offset)} / ${fmtBytes(buffer.length)}）…`
          });
        }
        this.push(slice);
      }
    });
    return drive.files.update({
      fileId: spreadsheetId,
      media: { mimeType: XLSX_MIME, body },
      fields: 'id, modifiedTime, name',
      supportsAllDrives: true
    });
  });
  return { modifiedTime: resp.data.modifiedTime, name: resp.data.name };
}

// 整表替换，并把云端因 xlsx 31 字符限制被截断的工作表名改回替换前的完整名。
// cloudTitles：替换前的云端表名（不传则自己查）；replace：实际执行整表替换的函数
async function replaceKeepingTitles(spreadsheetId, buffer, oauth2Client, { cloudTitles, sheetsClient, replace, onProgress, writeLimiter = defaultSheetsWriteLimiter, retryOpts } = {}) {
  const { readWorkbook } = require('./xlsx-reader');
  const sheets = sheetsClient || google.sheets({ version: 'v4', auth: oauth2Client });
  const listSheets = async () => {
    const resp = await withRetry(() => sheets.spreadsheets.get({ spreadsheetId, fields: 'sheets(properties(sheetId,title))' }, { timeout: REQUEST_TIMEOUT_MS }), retryOpts);
    return (resp.data.sheets || []).map(s => s.properties);
  };
  const doReplace = replace || (opts => uploadXlsxToSheet(spreadsheetId, buffer, oauth2Client, opts));
  const before = cloudTitles || (await listSheets()).map(p => p.title);
  // 云端没有长表名时不必解析本地文件
  const full = before.some(t => t.length > XLSX_TITLE_MAX)
    ? matchTruncatedTitles(readWorkbook(buffer).map(s => s.name), before)
    : new Map();
  const info = await doReplace({ onProgress });
  if (!full.size) return info;

  emitProgress(onProgress, { stage: 'renaming_sheets', percent: 92, detail: `正在恢复 ${full.size} 个工作表的完整名称…` });
  try {
    // 刚替换完可能还读到旧的表名，等截断名全部出现再改
    const sleep = (retryOpts && retryOpts.sleep) || (ms => new Promise(done => setTimeout(done, ms)));
    let current = await listSheets();
    for (let i = 0; i < 5 && ![...full.keys()].every(t => current.some(p => p.title === t)); i++) {
      await sleep(1000);
      current = await listSheets();
    }
    const requests = current.filter(p => full.has(p.title))
      .map(p => ({ updateSheetProperties: { properties: { sheetId: p.sheetId, title: full.get(p.title) }, fields: 'title' } }));
    if (requests.length) {
      await runSheetWrite(() => sheets.spreadsheets.batchUpdate({ spreadsheetId, requestBody: { requests } }), { writeLimiter, retryOpts });
    }
    const after = new Set((await listSheets()).map(p => p.title));
    const missing = [...full.values()].filter(t => !after.has(t));
    if (missing.length) throw new Error(`仍缺少 ${missing.join('、')}`);
  } catch (err) {
    const names = [...full].map(([from, to]) => `${from} → ${to}`).join('；');
    throw new Error(`内容已上传，但云端工作表名被截断后未能恢复（${err.message}），请在云端手动改名：${names}`);
  }
  const latest = await getCloudInfo(spreadsheetId, oauth2Client);
  return { ...info, modifiedTime: latest.modifiedTime, name: latest.name };
}

// ---------- 保留云端公式的上传 ----------
// Drive 的 xlsx 整表替换会把云端公式（如 IMPORTRANGE 镜像主表）换成本地的「值」，且无法撤销。
// 所以上传前先探测云端有没有公式：
//   没有 → 走原来的整表替换；
//   有   → 用 Sheets API 按单元格写：非公式区直接写；IMPORTRANGE 镜像区的差异按映射写回源表（镜像随之更新），
//          其他公式（VLOOKUP 等）算出来的格不写，源数据改了会自动跟着变。
// 写回源表会改另一张表，必须用户确认：未传 writeThrough 时只返回预览（needsWriteThrough），什么都不写。
const BATCH_VALUES_CHUNK = 1000;
const BATCH_CELLS_CHUNK = 15000;
const BATCH_BYTES_CHUNK = 1024 * 1024;
const PREVIEW_SAMPLES = 10;
const PROBE_FIELDS = 'sheets(properties(sheetId,title),data(startRow,startColumn,rowData(values(userEnteredValue(formulaValue)))))';
const GRID_FIELDS = 'sheets(properties(sheetId,title,gridProperties(rowCount,columnCount)),data(startRow,startColumn,rowData(values(userEnteredValue,effectiveValue))))';

function valueRangeStats(vr) {
  let cells = 0;
  let bytes = (vr.range ? vr.range.length : 0) + 32;
  for (const row of vr.values || []) {
    cells += row.length;
    for (const v of row) bytes += (v == null ? 0 : String(v).length) + 4;
  }
  return { cells, bytes };
}

function chunkValueRanges(data, { maxRanges = BATCH_VALUES_CHUNK, maxCells = BATCH_CELLS_CHUNK, maxBytes = BATCH_BYTES_CHUNK } = {}) {
  const chunks = [];
  let cur = [];
  let curCells = 0;
  let curBytes = 0;
  for (const vr of data) {
    const { cells, bytes } = valueRangeStats(vr);
    if (cur.length > 0 && (cur.length >= maxRanges || curCells + cells > maxCells || curBytes + bytes > maxBytes)) {
      chunks.push(cur);
      cur = [];
      curCells = 0;
      curBytes = 0;
    }
    cur.push(vr);
    curCells += cells;
    curBytes += bytes;
  }
  if (cur.length > 0) chunks.push(cur);
  return chunks;
}

// 只拉公式（返回量很小）：上传前判断有没有公式，以及识别 IMPORTRANGE 镜像表的源表（见 mirror-sources.js）
async function probeFormulas(spreadsheetId, oauth2Client, { sheetsClient } = {}) {
  const sheets = sheetsClient || google.sheets({ version: 'v4', auth: oauth2Client });
  const resp = await withRetry(() => sheets.spreadsheets.get({ spreadsheetId, includeGridData: true, fields: PROBE_FIELDS }, { timeout: REQUEST_TIMEOUT_MS }));
  return resp.data.sheets || [];
}

async function runSheetWrite(fn, { writeLimiter, retryOpts, onWait } = {}) {
  if (writeLimiter) await writeLimiter(waitMs => { if (typeof onWait === 'function') onWait({ kind: 'pace', waitMs }); });
  return withRetry(fn, {
    ...SHEET_WRITE_RETRY,
    ...retryOpts,
    onRetry: info => { if (typeof onWait === 'function') onWait({ kind: 'retry', ...info }); }
  });
}

// 往一张表里写：先按需扩行列（超出网格的写入会失败），再分批写值。targets = [{ title, sheetId, grid, writes }]
async function applyCellWrites(sheets, spreadsheetId, targets, { onChunk, onWait, writeLimiter, retryOpts } = {}) {
  const guard = require('./formula-guard');
  const grow = [];
  for (const t of targets) {
    if (!t.writes.length) continue;
    const needRows = Math.max(...t.writes.map(w => w.row)) + 1;
    const needCols = Math.max(...t.writes.map(w => w.col)) + 1;
    if (t.grid.rowCount != null && needRows > t.grid.rowCount) grow.push({ appendDimension: { sheetId: t.sheetId, dimension: 'ROWS', length: needRows - t.grid.rowCount } });
    if (t.grid.columnCount != null && needCols > t.grid.columnCount) grow.push({ appendDimension: { sheetId: t.sheetId, dimension: 'COLUMNS', length: needCols - t.grid.columnCount } });
  }
  if (grow.length) {
    await runSheetWrite(() => sheets.spreadsheets.batchUpdate({ spreadsheetId, requestBody: { requests: grow } }), { writeLimiter, retryOpts, onWait });
  }
  const data = targets.flatMap(t => guard.toValueRanges(t.title, t.writes));
  const chunks = chunkValueRanges(data);
  const total = chunks.length;
  for (let chunkIdx = 0; chunkIdx < chunks.length; chunkIdx++) {
    const chunk = chunks[chunkIdx];
    const firstRange = chunk[0] && chunk[0].range ? String(chunk[0].range) : '';
    const sheetTitle = firstRange.split('!')[0].replace(/^'|'$/g, '');
    await runSheetWrite(
      () => sheets.spreadsheets.values.batchUpdate({ spreadsheetId, requestBody: { valueInputOption: 'USER_ENTERED', data: chunk } }),
      { writeLimiter, retryOpts, onWait }
    );
    if (typeof onChunk === 'function') onChunk({ index: chunkIdx + 1, total, sheetTitle });
  }
}

// 整行删除 / 移动 / 插入。一次 batchUpdate 是原子的，但不是幂等的：结果不明的网络错误不能重试，否则会重复插入或误删；
// 限流（请求没有被执行）才重试
async function applyRowRequests(sheets, spreadsheetId, targets, { onWait, writeLimiter, retryOpts, label } = {}) {
  const requests = targets.flatMap(t => t.rowRequests || []);
  if (!requests.length) return;
  try {
    await runSheetWrite(() => sheets.spreadsheets.batchUpdate({ spreadsheetId, requestBody: { requests } }),
      { writeLimiter, onWait, retryOpts: { ...retryOpts, shouldRetry: isRateLimitError } });
  } catch (err) {
    throw Object.assign(new Error(`调整「${label}」的行时出错：${err.message}。行变动可能已生效，请刷新后重新比较再上传`), { cause: err });
  }
}

// 读源表、核对每个要写的格：源格是公式 / 源格当前值与镜像看到的不一致（别人刚改过、镜像还没刷新）→ 不写
// groups：本地改过行结构的源工作表，按 key 对齐（见 mirror-rows.js），target 里带 rowRequests（先整行操作，再写值）
async function resolveSourceWrites(sheets, oauth2Client, wt, { overwriteFormulas = false, groups = [] } = {}) {
  const guard = require('./formula-guard');
  const rows = require('./mirror-rows');
  const { toRowRequests, rowDelta } = require('./row-align');
  const out = [];
  const blocked = [];
  const pendingPull = [];
  for (const g of groups) {
    const resp = await withRetry(() => sheets.spreadsheets.get({
      spreadsheetId: g.sourceId, includeGridData: true, fields: GRID_FIELDS,
      ...(g.sheet ? { ranges: [guard.quoteSheet(g.sheet)] } : {})
    }));
    const sh = (resp.data.sheets || [])[0];
    if (!sh) { blocked.push({ sheet: g.members[0].plan.title, cell: 'A1', local: '', cloud: '', reason: 'source_missing' }); continue; }
    const p = rows.planGroup(g, guard.sheetCells(sh), { overwriteFormulas });
    blocked.push(...p.blocked);
    pendingPull.push(...p.pendingPull);
    const grid = { ...(sh.properties.gridProperties || {}) };
    if (grid.rowCount != null) grid.rowCount += rowDelta(p.ops);
    let entry = out.find(x => x.sourceId === g.sourceId);
    if (!entry) {
      const info = await getCloudInfo(g.sourceId, oauth2Client).catch(() => ({ name: null }));
      entry = { sourceId: g.sourceId, name: info.name, targets: [] };
      out.push(entry);
    }
    entry.targets.push({
      title: sh.properties.title, sheetId: sh.properties.sheetId, grid, writes: p.writes,
      structure: p.structure, rowRequests: toRowRequests(sh.properties.sheetId, g.startRow, p.ops)
    });
  }
  for (const [sourceId, bySheet] of wt.sources) {
    const info = await getCloudInfo(sourceId, oauth2Client).catch(() => ({ name: null }));
    const targets = [];
    for (const [sheetKey, cells] of bySheet) {
      if (!cells.size) continue;
      const resp = await withRetry(() => sheets.spreadsheets.get({
        spreadsheetId: sourceId, includeGridData: true, fields: GRID_FIELDS,
        ...(sheetKey ? { ranges: [guard.quoteSheet(sheetKey)] } : {})
      }));
      const sh = (resp.data.sheets || [])[0];
      if (!sh) { for (const c of cells.values()) blocked.push({ sheet: c.from[0].split('!')[0], cell: c.from[0].split('!')[1], local: c.value, cloud: c.expect, reason: 'source_missing' }); continue; }
      const src = guard.sheetCells(sh);
      const writes = [];
      for (const c of cells.values()) {
        const cur = src.get(`${c.row},${c.col}`);
        const [mSheet, mCell] = c.from[0].split('!');
        if (cur && cur.formula && !overwriteFormulas) { blocked.push({ sheet: mSheet, cell: mCell, local: c.value, cloud: c.expect, reason: 'source_formula' }); continue; }
        if ((cur ? cur.effective : '') !== c.expect && !overwriteFormulas) { blocked.push({ sheet: mSheet, cell: mCell, local: c.value, cloud: c.expect, source: cur ? cur.effective : '', reason: 'source_changed' }); continue; }
        writes.push({ row: c.row, col: c.col, value: c.value, from: c.from });
      }
      targets.push({ title: sh.properties.title, sheetId: sh.properties.sheetId, grid: sh.properties.gridProperties || {}, writes });
    }
    const entry = out.find(x => x.sourceId === sourceId);
    if (entry) entry.targets.push(...targets);
    else out.push({ sourceId, name: info.name, targets });
  }
  return { sources: out, blocked, pendingPull };
}

function sourcePreview(sources) {
  const guard = require('./formula-guard');
  const { structurePreview } = require('./mirror-rows');
  return sources.map(s => ({
    sourceId: s.sourceId,
    name: s.name,
    sheets: s.targets.filter(t => t.writes.length || t.structure).map(t => ({
      title: t.title,
      count: t.writes.length,
      structure: structurePreview(t.structure),
      samples: t.writes.slice(0, PREVIEW_SAMPLES).map(w => ({ cell: guard.a1(w.row, w.col), value: w.value, from: w.from[0] }))
    }))
  })).filter(s => s.sheets.length);
}

function buildNewSheetWrites(rows) {
  let maxCol = 0;
  let lastRow = -1;
  let nonEmptyCount = 0;
  rows.forEach((row, r) => {
    row.forEach((v, c) => {
      if (v != null && String(v) !== '') {
        nonEmptyCount++;
        if (c + 1 > maxCol) maxCol = c + 1;
        if (r > lastRow) lastRow = r;
      }
    });
  });
  if (nonEmptyCount === 0) return { writes: [], nonEmptyCount: 0 };
  // 新建工作表本身为空，把空白格也按矩形宽填充为 ''，即可整表合并成少量二维 ValueRange 一次写入
  const writes = [];
  for (let r = 0; r <= lastRow; r++) {
    const row = rows[r] || [];
    for (let c = 0; c < maxCol; c++) {
      const v = row[c];
      writes.push({ row: r, col: c, value: v == null ? '' : String(v) });
    }
  }
  return { writes, nonEmptyCount };
}

// 适合引导用户「强制覆盖」的未写入原因。源表刚被改过（source_changed）不算：应刷新后重新比较，强制会冲掉别人的改动
const FORCEABLE_REASONS = new Set(['source_formula']);

async function uploadXlsxPreservingFormulas(spreadsheetId, buffer, oauth2Client, { sheetsClient, uploadReplace, writeThrough = false, overwriteFormulas = false, rowPlan = null, onProgress, writeLimiter, retryOpts } = {}) {
  const { readWorkbook } = require('./xlsx-reader');
  const guard = require('./formula-guard');
  const rows = require('./mirror-rows');
  const sheets = sheetsClient || google.sheets({ version: 'v4', auth: oauth2Client });
  const limiter = writeLimiter !== undefined ? writeLimiter : (sheetsClient ? null : defaultSheetsWriteLimiter);

  // 1) 只拉公式，判断云端有没有公式（返回量很小）
  emitProgress(onProgress, { stage: 'probing', percent: 12, detail: '正在探测云端公式结构…' });
  const probe = await probeFormulas(spreadsheetId, oauth2Client, { sheetsClient: sheets });
  const hasFormula = probe.some(s => guard.findFormulas(s).length > 0);
  if (!hasFormula) {
    const info = await replaceKeepingTitles(spreadsheetId, buffer, oauth2Client, {
      cloudTitles: probe.map(s => s.properties.title), sheetsClient: sheets, replace: uploadReplace, onProgress, writeLimiter: limiter, retryOpts
    });
    return { ...info, formulaProtected: false };
  }

  // 2) 有公式：拉完整网格，按单元格生成计划；公式区差异映射到源表并逐格核对
  emitProgress(onProgress, { stage: 'reading', percent: 18, detail: '正在读取云端工作表内容…' });
  const grid = await withRetry(() => sheets.spreadsheets.get({ spreadsheetId, includeGridData: true, fields: GRID_FIELDS }));
  emitProgress(onProgress, { stage: 'planning', percent: 30, detail: '正在计算差异并核对源表…' });
  // 本地被截断的表名先对应回云端完整名，避免当成「本地独有」而重复新建
  const localBook = withFullTitles(readWorkbook(buffer), (grid.data.sheets || []).map(s => s.properties.title));
  const plan = guard.planWorkbook(localBook, grid.data.sheets || [], { overwriteFormulas });
  const groups = rows.findRowGroups(plan.plans);
  const wt = guard.planWriteThrough(plan.plans, { rowAligned: (id, sheet) => groups.some(g => g.sourceId === id && g.sheet === sheet) });
  const src = await resolveSourceWrites(sheets, oauth2Client, wt, { overwriteFormulas, groups });
  const blocked = [...wt.blocked, ...src.blocked];
  const sourceWriteCount = src.sources.reduce((n, s) => n + s.targets.reduce((m, t) => m + t.writes.length, 0), 0);
  const rowPlanNow = rows.rowPlanToken(src.sources.flatMap(s => s.targets.map(t => ({ sourceId: s.sourceId, title: t.title, structure: t.structure }))));
  const summary = {
    formulaProtected: true,
    written: plan.written,
    sourceWriteCount,
    sources: sourcePreview(src.sources),
    derivedCount: wt.derived.length,
    derivedSamples: wt.derived.slice(0, PREVIEW_SAMPLES),
    blockedCount: blocked.length,
    blockedSamples: blocked.slice(0, PREVIEW_SAMPLES * 2),
    forceableCount: blocked.filter(b => FORCEABLE_REASONS.has(b.reason)).length,
    pendingPullCount: src.pendingPull.length,
    pendingPullSamples: src.pendingPull.slice(0, PREVIEW_SAMPLES),
    rowPlan: rowPlanNow,
    formulaSheets: plan.formulaSheets,
    rowAlignedSheets: plan.plans.filter(p => p.rowRequests.length).map(p => p.title),
    localOnlySheets: plan.localOnly,
    cloudOnlySheets: plan.cloudOnly
  };

  // 3) 要改源表但用户还没确认：只返回预览，一个格都不写
  // 行变动会影响源表里镜像看不到的列，强制覆盖时也必须确认过同一份行变动（rowPlan）才执行
  if ((sourceWriteCount > 0 || rowPlanNow) && !writeThrough) return { ...summary, needsWriteThrough: true };
  if (rowPlanNow && rowPlan !== rowPlanNow) return { ...summary, needsWriteThrough: true };

  // 4) 本地有而云端没有的工作表：新建并整表写入（云端本来就没有这些表，不存在覆盖公式的风险）
  const toCreate = localBook.filter(ls => plan.localOnly.includes(ls.name));
  const newSheetPlans = toCreate.map(ls => ({ ls, ...buildNewSheetWrites(ls.rows) }));
  const mirrorTargets = plan.plans.map(p => ({ title: p.title, sheetId: p.sheetId, grid: p.grid, writes: p.writes, rowRequests: p.rowRequests }));
  const countChunks = ts => chunkValueRanges(ts.flatMap(t => guard.toValueRanges(t.title, t.writes))).length;
  const newSheetEstChunks = countChunks(newSheetPlans.map(p => ({ title: p.ls.name, writes: p.writes })));
  const totalWriteChunks = Math.max(1, newSheetEstChunks + countChunks(mirrorTargets) + src.sources.reduce((n, s) => n + countChunks(s.targets), 0));
  let doneWriteChunks = 0;
  let lastPercent = 35;
  const emitWriteChunk = (prefix, { sheetTitle }) => {
    doneWriteChunks++;
    const pct = Math.min(92, 38 + Math.round((Math.min(doneWriteChunks, totalWriteChunks) / totalWriteChunks) * 54));
    lastPercent = Math.max(lastPercent, pct);
    const where = sheetTitle ? `「${sheetTitle}」` : '';
    emitProgress(onProgress, {
      stage: 'writing',
      percent: lastPercent,
      detail: `${prefix}${where}（${Math.min(doneWriteChunks, totalWriteChunks)}/${totalWriteChunks} 批）…`
    });
  };
  const emitWriteWait = info => {
    const sec = Math.max(1, Math.ceil((info.waitMs || 0) / 1000));
    const detail = info.kind === 'pace'
      ? `已接近云端每分钟写入限额，暂停 ${sec} 秒后继续写入…`
      : info.rateLimited
        ? `触发云端写入限额，${sec} 秒后自动重试（第 ${info.attempt} 次）…`
        : `云端写入临时波动，${sec} 秒后重试（第 ${info.attempt} 次）…`;
    emitProgress(onProgress, { stage: 'writing', percent: lastPercent, detail });
  };
  const writeOpts = { writeLimiter: limiter, retryOpts, onWait: emitWriteWait };

  const created = [];
  if (toCreate.length) {
    emitProgress(onProgress, { stage: 'creating_sheets', percent: lastPercent, detail: `正在新建 ${toCreate.length} 个云端工作表…` });
    const resp = await runSheetWrite(() => sheets.spreadsheets.batchUpdate({
      spreadsheetId,
      requestBody: { requests: toCreate.map(ls => ({ addSheet: { properties: {
        title: ls.name,
        gridProperties: { rowCount: Math.max(ls.rows.length, 1), columnCount: Math.max(1, ...ls.rows.map(r => r.length)) }
      } } })) }
    }), writeOpts);
    const replies = (resp && resp.data && resp.data.replies) || [];
    const newWrites = [];
    let newNonEmptyTotal = 0;
    newSheetPlans.forEach(({ ls, writes, nonEmptyCount }, i) => {
      const prop = replies[i] && replies[i].addSheet && replies[i].addSheet.properties;
      created.push(ls.name);
      newNonEmptyTotal += nonEmptyCount;
      newWrites.push({ title: ls.name, sheetId: prop && prop.sheetId, grid: {}, writes });
    });
    await applyCellWrites(sheets, spreadsheetId, newWrites, { ...writeOpts, onChunk: info => emitWriteChunk('正在写入新建工作表', info) });
    summary.createdSheets = created;
    summary.written += newNonEmptyTotal;
    summary.localOnlySheets = plan.localOnly.filter(n => !created.includes(n));
  }

  // 5) 先写镜像表的非公式区，再写源表；各自都是先整行操作、再写值
  await applyRowRequests(sheets, spreadsheetId, mirrorTargets, { ...writeOpts, label: '云端表' });
  await applyCellWrites(sheets, spreadsheetId, mirrorTargets, { ...writeOpts, onChunk: info => emitWriteChunk('正在写入', info) });
  for (const s of src.sources) {
    const label = s.name || s.sourceId;
    await applyRowRequests(sheets, s.sourceId, s.targets, { ...writeOpts, label });
    await applyCellWrites(sheets, s.sourceId, s.targets, { ...writeOpts, onChunk: info => emitWriteChunk(`正在回写源表「${label}」`, info) });
  }

  emitProgress(onProgress, { stage: 'finishing', percent: 95, detail: '正在刷新云端修改时间…' });
  const info = await getCloudInfo(spreadsheetId, oauth2Client);
  return { ...summary, modifiedTime: info.modifiedTime, name: info.name };
}

// 使用当前授权账号通过 Drive API 导出 Google Sheet 为 xlsx，单表导出上限 10 MB。
async function downloadViaDrive(spreadsheetId, savePath, oauth2Client, { onProgress } = {}) {
  const drive = google.drive({ version: 'v3', auth: oauth2Client });
  fs.mkdirSync(path.dirname(savePath), { recursive: true });
  const tmpPath = `${savePath}.tmp.${process.pid}.${Date.now()}`;
  // 整个导出（含写临时文件）一起重试：流中途断开时也能从头再来
  await withRetry(async () => {
    try {
      const resp = await drive.files.export({ fileId: spreadsheetId, mimeType: XLSX_MIME }, { responseType: 'stream' });
      const total = Number(resp.headers && resp.headers['content-length']) || 0;
      let received = 0;
      let lastEmit = 0;
      resp.data.on('data', chunk => {
        received += chunk.length;
        const now = Date.now();
        if (now - lastEmit < 100) return;
        lastEmit = now;
        const pct = total > 0
          ? 20 + Math.min(60, Math.round((received / total) * 60))
          : Math.min(78, 22 + Math.round(56 * (1 - Math.exp(-received / (512 * 1024)))));
        emitProgress(onProgress, {
          stage: 'downloading',
          percent: pct,
          detail: total > 0
            ? `正在下载云端表格（${fmtBytes(received)} / ${fmtBytes(total)}）…`
            : `正在下载云端表格（已接收 ${fmtBytes(received)}）…`
        });
      });
      await pipeline(resp.data, fs.createWriteStream(tmpPath));
      emitProgress(onProgress, {
        stage: 'downloaded',
        percent: 82,
        detail: `云端导出完成（${fmtBytes(received)}），正在处理本地文件…`
      });
    } catch (err) {
      fs.rmSync(tmpPath, { force: true });
      throw err;
    }
  });
  fs.renameSync(tmpPath, savePath);
  return fs.statSync(savePath).size;
}

const FOLDER_MIME = 'application/vnd.google-apps.folder';
const qstr = s => `'${String(s).replace(/\\/g, '\\\\').replace(/'/g, "\\'")}'`;

// 在 parentId 下按名字查子项（文件夹或 Google 表格）；返回第一个匹配或 null
async function findChild(drive, parentId, name, mimeType) {
  const resp = await withRetry(() => drive.files.list({
    q: `${qstr(parentId)} in parents and name = ${qstr(name)} and mimeType = ${qstr(mimeType)} and trashed = false`,
    fields: 'files(id, name, modifiedTime, webViewLink)',
    pageSize: 5,
    supportsAllDrives: true,
    includeItemsFromAllDrives: true
  }));
  return (resp.data.files || [])[0] || null;
}

// 逐级查找 rootId 下的子目录；create=true 时缺的自动创建。
// 返回 { folderId, missing: [还不存在的目录名], created: [本次创建的目录名] }；create=false 且有缺失时 folderId 为 null
async function resolveFolderPath(rootId, segments, oauth2Client, { create = false } = {}) {
  const drive = google.drive({ version: 'v3', auth: oauth2Client });
  let parent = rootId;
  const created = [];
  for (let i = 0; i < segments.length; i++) {
    const name = segments[i];
    const found = await findChild(drive, parent, name, FOLDER_MIME);
    if (found) { parent = found.id; continue; }
    if (!create) return { folderId: null, missing: segments.slice(i), created };
    const resp = await drive.files.create({
      requestBody: { name, mimeType: FOLDER_MIME, parents: [parent] },
      fields: 'id',
      supportsAllDrives: true
    });
    parent = resp.data.id;
    created.push(name);
  }
  return { folderId: parent, missing: [], created };
}

async function findSheetInFolder(folderId, name, oauth2Client) {
  const drive = google.drive({ version: 'v3', auth: oauth2Client });
  return findChild(drive, folderId, name, GOOGLE_SHEET_MIME);
}

// 用本地 xlsx 在云端目录里新建 Google 表格（Drive 自动把 xlsx 转成原生表格）
async function createSheetFromXlsx(folderId, name, buffer, oauth2Client) {
  const drive = google.drive({ version: 'v3', auth: oauth2Client });
  const resp = await drive.files.create({
    requestBody: { name, mimeType: GOOGLE_SHEET_MIME, parents: [folderId] },
    media: { mimeType: XLSX_MIME, body: Readable.from(buffer) },
    fields: 'id, name, modifiedTime, webViewLink',
    supportsAllDrives: true
  });
  return resp.data;
}

module.exports = {
  withRetry, isRetryable, isRateLimitError, createRateLimiter, chunkValueRanges, applyCellWrites,
  getCloudInfo, getCurrentUser, toCloudInfo, CLOUD_FIELDS,
  getModifiedTimes, getModifiedTimesEach, buildBatchBody, parseBatchResponse, probeFormulas, PROBE_FIELDS, uploadXlsxToSheet, replaceKeepingTitles, uploadXlsxPreservingFormulas, downloadViaDrive, getFileInfo,
  resolveFolderPath, findSheetInFolder, createSheetFromXlsx,
  XLSX_MIME, GOOGLE_SHEET_MIME, FOLDER_MIME
};
