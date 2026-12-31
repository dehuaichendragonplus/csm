'use strict';
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { execFile } = require('node:child_process');
const { promisify } = require('node:util');
const { readZip, decodeXml } = require('./xlsx-reader');

const XLSX_CACHE_MAX = 5000;
const xlsxAuthorCache = new Map(); // key -> string | null

const execFileAsync = promisify(execFile);
// 仓库可能在网络盘上，单条 git 命令要几秒；全部异步执行，超时只是防止挂死
const GIT_TIMEOUT_MS = 60000;

// 上次解析出的修改人：savePath -> { version, author, source }，列表接口只读它，不等 git
const RESOLVED_CACHE_MAX = 5000;
const resolvedCache = new Map();

const GIT_LOG_CACHE_MAX = 200;
const gitLogCache = new Map(); // `${repoRoot}\0${head}\0${scopeKey}` -> Map<relPath, string>

const IGNORED_AUTHORS = new Set([
  'unknown',
  'user',
  'admin',
  'administrator',
  'openpyxl',
  'google',
  'google sheets',
  'apache poi',
  'poi',
  'sheetjs',
  'closedxml',
  'npoi',
  'wps',
  'wps office',
  'microsoft excel',
  'excel',
  'libreoffice',
  'calc',
  'epplus',
  'xlsxwriter'
]);

function normalizeAuthor(raw) {
  if (!raw) return null;
  const s = String(raw).replace(/\s+/g, ' ').trim();
  if (!s) return null;
  if (IGNORED_AUTHORS.has(s.toLowerCase())) return null;
  return s;
}

function lruGet(cache, key) {
  if (!cache.has(key)) return undefined;
  const val = cache.get(key);
  cache.delete(key);
  cache.set(key, val);
  return val;
}

function lruSet(cache, key, val, max) {
  if (cache.has(key)) cache.delete(key);
  else if (cache.size >= max) cache.delete(cache.keys().next().value);
  cache.set(key, val);
  return val;
}

function extractXmlTagText(xml, tagRegex) {
  const m = xml.match(tagRegex);
  if (!m) return null;
  return decodeXml(m[1]).trim() || null;
}

/**
 * 从 xlsx 的 OOXML docProps/core.xml 提取最后修改人（跳过脚本/工具占位名）。
 * 按 filePath + fileVersion 做 LRU 缓存，避免重复解压大文件。
 */
async function readXlsxAuthor(filePath, version = null) {
  const key = version ? `${filePath}\0${version}` : null;
  if (key) {
    const cached = lruGet(xlsxAuthorCache, key);
    if (cached !== undefined) return cached;
  }

  let author = null;
  try {
    const buf = await fs.promises.readFile(filePath);
    const zip = readZip(buf);
    const coreXml = zip.read('docProps/core.xml');
    if (coreXml) {
      const lastMod = extractXmlTagText(coreXml, /<(?:cp:)?lastModifiedBy(?:\s[^>]*)?>([\s\S]*?)<\/(?:cp:)?lastModifiedBy>/i);
      const creator = extractXmlTagText(coreXml, /<(?:dc:)?creator(?:\s[^>]*)?>([\s\S]*?)<\/(?:dc:)?creator>/i);
      author = normalizeAuthor(lastMod) || normalizeAuthor(creator);
    }
  } catch (_) {
    author = null;
  }

  if (key) lruSet(xlsxAuthorCache, key, author, XLSX_CACHE_MAX);
  return author;
}

function toPosix(p) {
  return p.split(path.sep).join('/');
}

async function realpathSafe(p) {
  try { return await fs.promises.realpath(p); } catch (_) { return path.resolve(p); }
}

/**
 * 向上查找 .git（目录或 worktree/submodule 指针文件），找不到则返回 null 且不启动 git 进程。
 */
async function findGitRoot(startDir) {
  let cur = await realpathSafe(startDir);
  while (true) {
    try {
      await fs.promises.access(path.join(cur, '.git'));
      return cur;
    } catch (_) { /* 继续向上找 */ }
    const parent = path.dirname(cur);
    if (parent === cur) return null;
    cur = parent;
  }
}

async function runGit(repoRoot, args) {
  // --no-optional-locks：只读查询不去写 index，避免和用户的 git 操作抢锁、被中断时留下 index.lock
  const { stdout } = await execFileAsync('git', ['--no-optional-locks', '-C', repoRoot, ...args], {
    encoding: 'utf8',
    timeout: GIT_TIMEOUT_MS,
    maxBuffer: 16 * 1024 * 1024
  });
  return stdout;
}

async function gitHead(repoRoot) {
  try { return (await runGit(repoRoot, ['rev-parse', 'HEAD'])).trim() || null; } catch (_) { return null; }
}

async function gitConfigUserName(repoRoot) {
  try { return normalizeAuthor(await runGit(repoRoot, ['config', 'user.name'])); } catch (_) { return null; }
}

/**
 * 解析 `git status --porcelain -z -uall` 输出，返回存在本地未提交改动的仓库相对路径集合。
 */
function parseGitStatusPorcelainZ(out) {
  const dirty = new Set();
  const tokens = out.split('\0');
  for (let i = 0; i < tokens.length; i++) {
    const entry = tokens[i];
    if (!entry || entry.length < 4) continue;
    const x = entry[0];
    const y = entry[1];
    const rel = entry.slice(3);
    dirty.add(rel);
    // 重命名/复制在 -z 下会紧跟原路径 token
    if ((x === 'R' || x === 'C' || y === 'R' || y === 'C') && i + 1 < tokens.length) i += 1;
  }
  return dirty;
}

function parseGitLogAuthorsZ(out, authorMap) {
  const tokens = out.split('\0');
  let currentAuthor = null;
  for (const tok of tokens) {
    if (!tok) continue;
    if (tok.startsWith('__C__')) {
      currentAuthor = tok.slice(5).trim() || null;
      continue;
    }
    const rel = tok.replace(/^[\r\n]+/, '');
    if (!rel || !currentAuthor) continue;
    if (!authorMap.has(rel)) authorMap.set(rel, currentAuthor);
  }
}

function commonParentDir(relPaths) {
  if (!relPaths.length) return '';
  const partsList = relPaths.map(p => {
    const dir = path.posix.dirname(p);
    return dir === '.' ? [] : dir.split('/').filter(Boolean);
  });
  const first = partsList[0];
  let len = first.length;
  for (let i = 1; i < partsList.length; i++) {
    const cur = partsList[i];
    len = Math.min(len, cur.length);
    for (let j = 0; j < len; j++) {
      if (cur[j] !== first[j]) { len = j; break; }
    }
  }
  return first.slice(0, len).join('/');
}

async function resolveGitRepoBatch(repoRoot, relPaths) {
  const result = {
    dirty: new Set(),
    commitAuthors: new Map(),
    userName: await gitConfigUserName(repoRoot)
  };
  if (!relPaths.length) return result;

  const commonDir = commonParentDir(relPaths);
  const statusArgs = ['status', '--porcelain', '-z', '-uall'];
  if (commonDir) statusArgs.push('--', commonDir);
  try {
    result.dirty = parseGitStatusPorcelainZ(await runGit(repoRoot, statusArgs));
  } catch (_) {
    result.dirty = new Set();
  }

  const cleanRelPaths = relPaths.filter(p => !result.dirty.has(p));
  if (!cleanRelPaths.length) return result;

  const head = await gitHead(repoRoot);
  if (!head) return result;

  const pathspecs = cleanRelPaths.length <= 120 ? cleanRelPaths : (commonDir ? [commonDir] : ['.']);
  const cacheKey = `${repoRoot}\0${head}\0${pathspecs.join('|')}`;
  let authorMap = lruGet(gitLogCache, cacheKey);
  if (!authorMap) {
    authorMap = new Map();
    let complete = true;
    try {
      const logArgs = ['log', '--no-renames', '-n', '300', '--format=__C__%an', '--name-only', '-z', '--', ...pathspecs];
      parseGitLogAuthorsZ(await runGit(repoRoot, logArgs), authorMap);
    } catch (_) { complete = false; }
    for (const rel of cleanRelPaths) {
      if (authorMap.has(rel)) continue;
      try {
        const one = (await runGit(repoRoot, ['log', '-1', '--format=%an', '--', rel])).trim();
        if (one) authorMap.set(rel, one);
      } catch (_) { complete = false; }
    }
    // 有命令失败（如网络盘断开）就不缓存，下次重查
    if (complete) lruSet(gitLogCache, cacheKey, authorMap, GIT_LOG_CACHE_MAX);
  }
  result.commitAuthors = authorMap;
  return result;
}

function osUsername() {
  try { return normalizeAuthor(os.userInfo().username); } catch (_) { return null; }
}

/**
 * 批量解析本地配置文件的最后修改人（异步，不阻塞主进程），结果写入缓存供 cachedLocalModifiers 读取。
 * 规则：
 * - Git 仓库内已提交（clean）文件：优先使用该文件最近一次 Git commit 作者（避免 xlsx 属性停留在旧人名或 openpyxl/Unknown）
 * - Git 仓库内未提交/未跟踪（dirty）文件：优先读取 xlsx docProps/core.xml 修改人，其次 git user.name，再次系统用户名
 * - 非 Git 仓库：仅读取 xlsx docProps/core.xml 修改人（跳过工具占位名）
 *
 * @param {Array<{ savePath: string, version?: string|null }>} items
 * @returns {Promise<Map<string, { author: string|null, source: 'git'|'xlsx'|'git-local'|'os'|null }>>}
 */
async function resolveLocalModifiers(items) {
  const out = new Map();
  if (!Array.isArray(items) || !items.length) return out;

  const rootCache = new Map(); // dir -> repoRoot | null
  const repoGroups = new Map(); // repoRoot -> [{ savePath, version, relPath }]
  const nonGitItems = [];

  for (const item of items) {
    if (!item || !item.savePath) continue;
    const dir = path.dirname(item.savePath);
    let repoRoot = rootCache.get(dir);
    if (repoRoot === undefined) {
      repoRoot = await findGitRoot(dir);
      rootCache.set(dir, repoRoot);
    }
    if (repoRoot) {
      const realFile = await realpathSafe(item.savePath);
      const relPath = toPosix(path.relative(repoRoot, realFile));
      if (relPath && !relPath.startsWith('..') && !path.isAbsolute(relPath)) {
        let arr = repoGroups.get(repoRoot);
        if (!arr) { arr = []; repoGroups.set(repoRoot, arr); }
        arr.push({ savePath: item.savePath, version: item.version || null, relPath });
        continue;
      }
    }
    nonGitItems.push(item);
  }

  for (const [repoRoot, group] of repoGroups) {
    const batch = await resolveGitRepoBatch(repoRoot, group.map(g => g.relPath));
    for (const g of group) {
      const isDirty = batch.dirty.has(g.relPath);
      if (!isDirty) {
        const gitAuthor = batch.commitAuthors.get(g.relPath) || null;
        if (gitAuthor) {
          out.set(g.savePath, { author: gitAuthor, source: 'git' });
          continue;
        }
        const xlsxAuthor = await readXlsxAuthor(g.savePath, g.version);
        out.set(g.savePath, { author: xlsxAuthor, source: xlsxAuthor ? 'xlsx' : null });
      } else {
        const xlsxAuthor = await readXlsxAuthor(g.savePath, g.version);
        if (xlsxAuthor) {
          out.set(g.savePath, { author: xlsxAuthor, source: 'xlsx' });
        } else if (batch.userName) {
          out.set(g.savePath, { author: batch.userName, source: 'git-local' });
        } else {
          const user = osUsername();
          out.set(g.savePath, { author: user, source: user ? 'os' : null });
        }
      }
    }
  }

  for (const item of nonGitItems) {
    const xlsxAuthor = await readXlsxAuthor(item.savePath, item.version || null);
    out.set(item.savePath, { author: xlsxAuthor, source: xlsxAuthor ? 'xlsx' : null });
  }

  for (const item of items) {
    const info = item && out.get(item.savePath);
    if (info) lruSet(resolvedCache, item.savePath, { version: item.version || null, ...info }, RESOLVED_CACHE_MAX);
  }
  return out;
}

/** 只读缓存、立即返回；文件版本变了或还没解析过的条目不在结果里。 */
function cachedLocalModifiers(items) {
  const out = new Map();
  for (const item of items || []) {
    const hit = item && resolvedCache.get(item.savePath);
    if (hit && hit.version === (item.version || null)) out.set(item.savePath, { author: hit.author, source: hit.source });
  }
  return out;
}

module.exports = {
  readXlsxAuthor,
  resolveLocalModifiers,
  cachedLocalModifiers,
  parseGitStatusPorcelainZ,
  IGNORED_AUTHORS
};
