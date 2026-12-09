'use strict';
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { execFileSync } = require('node:child_process');
const { readZip, decodeXml } = require('./xlsx-reader');

const XLSX_CACHE_MAX = 5000;
const xlsxAuthorCache = new Map(); // key -> string | null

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
function readXlsxAuthor(filePath, version = null) {
  const key = version ? `${filePath}\0${version}` : null;
  if (key) {
    const cached = lruGet(xlsxAuthorCache, key);
    if (cached !== undefined) return cached;
  }

  let author = null;
  try {
    const buf = fs.readFileSync(filePath);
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

function realpathSafe(p) {
  try { return fs.realpathSync(p); } catch (_) { return path.resolve(p); }
}

/**
 * 向上查找 .git（目录或 worktree/submodule 指针文件），找不到则返回 null 且不启动 git 进程。
 */
function findGitRoot(startDir) {
  let cur = realpathSafe(startDir);
  while (true) {
    if (fs.existsSync(path.join(cur, '.git'))) return cur;
    const parent = path.dirname(cur);
    if (parent === cur) return null;
    cur = parent;
  }
}

function runGit(repoRoot, args) {
  return execFileSync('git', ['-C', repoRoot, ...args], {
    encoding: 'utf8',
    timeout: 5000,
    maxBuffer: 16 * 1024 * 1024,
    stdio: ['ignore', 'pipe', 'ignore']
  });
}

function gitHead(repoRoot) {
  try { return runGit(repoRoot, ['rev-parse', 'HEAD']).trim() || null; } catch (_) { return null; }
}

function gitConfigUserName(repoRoot) {
  try { return normalizeAuthor(runGit(repoRoot, ['config', 'user.name'])); } catch (_) { return null; }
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

function resolveGitRepoBatch(repoRoot, relPaths) {
  const result = {
    dirty: new Set(),
    commitAuthors: new Map(),
    userName: gitConfigUserName(repoRoot)
  };
  if (!relPaths.length) return result;

  const commonDir = commonParentDir(relPaths);
  const statusArgs = ['status', '--porcelain', '-z', '-uall'];
  if (commonDir) statusArgs.push('--', commonDir);
  try {
    result.dirty = parseGitStatusPorcelainZ(runGit(repoRoot, statusArgs));
  } catch (_) {
    result.dirty = new Set();
  }

  const cleanRelPaths = relPaths.filter(p => !result.dirty.has(p));
  if (!cleanRelPaths.length) return result;

  const head = gitHead(repoRoot);
  if (!head) return result;

  const pathspecs = cleanRelPaths.length <= 120 ? cleanRelPaths : (commonDir ? [commonDir] : ['.']);
  const cacheKey = `${repoRoot}\0${head}\0${pathspecs.join('|')}`;
  let authorMap = lruGet(gitLogCache, cacheKey);
  if (!authorMap) {
    authorMap = new Map();
    try {
      const logArgs = ['log', '--no-renames', '-n', '300', '--format=__C__%an', '--name-only', '-z', '--', ...pathspecs];
      parseGitLogAuthorsZ(runGit(repoRoot, logArgs), authorMap);
    } catch (_) { /* ignore */ }
    for (const rel of cleanRelPaths) {
      if (authorMap.has(rel)) continue;
      try {
        const one = runGit(repoRoot, ['log', '-1', '--format=%an', '--', rel]).trim();
        if (one) authorMap.set(rel, one);
      } catch (_) { /* ignore */ }
    }
    lruSet(gitLogCache, cacheKey, authorMap, GIT_LOG_CACHE_MAX);
  }
  result.commitAuthors = authorMap;
  return result;
}

function osUsername() {
  try { return normalizeAuthor(os.userInfo().username); } catch (_) { return null; }
}

/**
 * 批量解析本地配置文件的最后修改人。
 * 规则：
 * - Git 仓库内已提交（clean）文件：优先使用该文件最近一次 Git commit 作者（避免 xlsx 属性停留在旧人名或 openpyxl/Unknown）
 * - Git 仓库内未提交/未跟踪（dirty）文件：优先读取 xlsx docProps/core.xml 修改人，其次 git user.name，再次系统用户名
 * - 非 Git 仓库：仅读取 xlsx docProps/core.xml 修改人（跳过工具占位名）
 *
 * @param {Array<{ savePath: string, version?: string|null }>} items
 * @returns {Map<string, { author: string|null, source: 'git'|'xlsx'|'git-local'|'os'|null }>}
 */
function resolveLocalModifiers(items) {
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
      repoRoot = findGitRoot(dir);
      rootCache.set(dir, repoRoot);
    }
    if (repoRoot) {
      const realFile = realpathSafe(item.savePath);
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
    const batch = resolveGitRepoBatch(repoRoot, group.map(g => g.relPath));
    for (const g of group) {
      const isDirty = batch.dirty.has(g.relPath);
      if (!isDirty) {
        const gitAuthor = batch.commitAuthors.get(g.relPath) || null;
        if (gitAuthor) {
          out.set(g.savePath, { author: gitAuthor, source: 'git' });
          continue;
        }
        const xlsxAuthor = readXlsxAuthor(g.savePath, g.version);
        out.set(g.savePath, { author: xlsxAuthor, source: xlsxAuthor ? 'xlsx' : null });
      } else {
        const xlsxAuthor = readXlsxAuthor(g.savePath, g.version);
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
    const xlsxAuthor = readXlsxAuthor(item.savePath, item.version || null);
    out.set(item.savePath, { author: xlsxAuthor, source: xlsxAuthor ? 'xlsx' : null });
  }

  return out;
}

function resolveLocalModifier(savePath, version = null) {
  if (!savePath) return { author: null, source: null };
  return resolveLocalModifiers([{ savePath, version }]).get(savePath) || { author: null, source: null };
}

module.exports = {
  readXlsxAuthor,
  resolveLocalModifiers,
  resolveLocalModifier,
  parseGitStatusPorcelainZ,
  IGNORED_AUTHORS
};
