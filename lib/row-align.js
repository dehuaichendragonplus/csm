'use strict';
// 行对齐（纯逻辑）：把「本地改过行结构的表」与云端源表按 key 对齐，得到目标行顺序和整行的删除 / 移动 / 插入操作。
// 整行操作才能让源表里镜像看不到的列（备注、其他语言、公式）跟着 key 一起走。

const SEP = '\u0000';

/** 每行的身份：key + 第几次出现；空 key 行用「前一个 key 的身份 + 第几个空行」，前面插行时身份不变 */
function rowIds(keys) {
  const seen = new Map();
  let prev = '';
  let blanks = 0;
  return keys.map(raw => {
    const key = raw == null ? '' : String(raw);
    if (key === '') return `${SEP}${prev}${SEP}${++blanks}`;
    const n = (seen.get(key) || 0) + 1;
    seen.set(key, n);
    prev = `${key}${SEP}${n}`;
    blanks = 0;
    return prev;
  });
}

const isBlankId = id => id.startsWith(SEP);
const sameList = (a, b) => a.length === b.length && a.every((x, i) => x === b[i]);

// list 里有而 merged 里没有的行，插到它在 list 里的前一行后面
function insertMissing(merged, list) {
  const have = new Set(merged);
  if (list.every(id => have.has(id))) return merged;
  const after = new Map(); // 前一行（null = 最前面）→ 要插在它后面的行
  let anchor = null;
  for (const id of list) {
    if (have.has(id)) { anchor = id; continue; }
    if (!after.has(anchor)) after.set(anchor, []);
    after.get(anchor).push(id);
  }
  const out = [...(after.get(null) || [])];
  for (const id of merged) { out.push(id); if (after.has(id)) out.push(...after.get(id)); }
  return out;
}

/**
 * 合并各表的行结构。cloud = 源表行身份；sheets = [{ name, ids }]
 * 返回 null（没有表改过行结构）/ { error: 'order_conflict' } /
 * { target, removed, partialDeleted: [{ id, missingIn }], partialAdded: [{ id, missingIn }] }
 * 只有所有表都没有的行才删除；部分表没有的行保留
 */
function mergeTarget(cloud, sheets) {
  const changed = sheets.filter(s => !sameList(s.ids, cloud));
  if (!changed.length) return null;
  const sets = sheets.map(s => new Set(s.ids));
  const cloudSet = new Set(cloud);
  const missingIn = id => sheets.filter((_, i) => !sets[i].has(id)).map(s => s.name);

  let target = changed[0].ids;
  for (const s of changed.slice(1)) {
    const pos = new Map(target.map((id, i) => [id, i]));
    const common = s.ids.filter(id => pos.has(id));
    if (common.some((id, i) => i > 0 && pos.get(id) < pos.get(common[i - 1]))) return { error: 'order_conflict' };
    target = insertMissing(target, s.ids);
  }
  const removed = [];
  const partialDeleted = [];
  for (const id of cloud) {
    const missing = missingIn(id);
    if (missing.length === sheets.length) removed.push(id);
    else if (missing.length) partialDeleted.push({ id, missingIn: missing });
  }
  const removedSet = new Set(removed);
  target = insertMissing(target, cloud.filter(id => !removedSet.has(id)));
  const partialAdded = target.filter(id => !cloudSet.has(id)).map(id => ({ id, missingIn: missingIn(id) })).filter(x => x.missingIn.length);
  return { target, removed, partialDeleted, partialAdded };
}

/**
 * 识别改名：同一个间隙里删掉一行又加了一行，且 same(旧, 新) 认为内容相同 → 沿用原来的行，不丢镜像看不到的列。
 * 返回 Map(新身份 → 旧身份)
 */
function pairRenames(cloud, target, same) {
  const inTarget = new Set(target);
  const inCloud = new Set(cloud);
  const gaps = new Map();
  let anchor = null;
  for (const id of cloud) {
    if (inTarget.has(id)) { anchor = id; continue; }
    if (!gaps.has(anchor)) gaps.set(anchor, []);
    gaps.get(anchor).push(id);
  }
  const pairs = new Map();
  anchor = null;
  for (const id of target) {
    if (inCloud.has(id)) { anchor = id; continue; }
    const pool = gaps.get(anchor) || [];
    const i = pool.findIndex(old => isBlankId(old) === isBlankId(id) && (isBlankId(id) || same(old, id)));
    if (i >= 0) pairs.set(id, pool.splice(i, 1)[0]);
  }
  return pairs;
}

// 最长递增子序列的元素集合：这些行不用动，其余的才移动
function longestIncreasing(list) {
  const tails = [];
  const prev = new Array(list.length).fill(-1);
  list.forEach((v, i) => {
    let lo = 0;
    let hi = tails.length;
    while (lo < hi) { const mid = (lo + hi) >> 1; if (list[tails[mid]] < v) lo = mid + 1; else hi = mid; }
    if (lo > 0) prev[i] = tails[lo - 1];
    tails[lo] = i;
  });
  const keep = new Set();
  for (let i = tails.length ? tails[tails.length - 1] : -1; i >= 0; i = prev[i]) keep.add(list[i]);
  return keep;
}

/**
 * 行操作：count = 原行数；froms[i] = 目标第 i 行来自原来的第几行（null = 新行）。
 * 返回依次执行的 [{ type: 'delete'|'move'|'insert', start, end, dest? }]（行号从 0 起，左闭右开；dest 是移动前的坐标）
 */
function rowOps(count, froms) {
  const want = froms.filter(f => f != null);
  const used = new Set(want);
  const ops = [];
  for (let i = count - 1; i >= 0; i--) {
    if (used.has(i)) continue;
    const last = ops[ops.length - 1];
    if (last && last.start === i + 1) last.start = i;
    else ops.push({ type: 'delete', start: i, end: i + 1 });
  }
  const cur = Array.from({ length: count }, (_, i) => i).filter(i => used.has(i));
  const keep = longestIncreasing(want);
  for (let i = 0; i < want.length; i++) {
    if (keep.has(want[i])) continue;
    const start = cur.indexOf(want[i]);
    let len = 1;
    while (i + len < want.length && !keep.has(want[i + len]) && cur[start + len] === want[i + len]) len++;
    const dest = i === 0 ? 0 : cur.indexOf(want[i - 1]) + 1;
    if (dest !== start) {
      ops.push({ type: 'move', start, end: start + len, dest });
      const seg = cur.splice(start, len);
      cur.splice(dest > start ? dest - len : dest, 0, ...seg);
    }
    i += len - 1;
  }
  for (let i = 0; i < froms.length; i++) {
    if (froms[i] != null) continue;
    let end = i + 1;
    while (end < froms.length && froms[end] == null) end++;
    ops.push({ type: 'insert', start: i, end });
    i = end - 1;
  }
  return ops;
}

/** 行操作 → Sheets batchUpdate 请求 */
function toRowRequests(sheetId, startRow, ops) {
  return ops.map(o => {
    const range = { sheetId, dimension: 'ROWS', startIndex: startRow + o.start, endIndex: startRow + o.end };
    if (o.type === 'delete') return { deleteDimension: { range } };
    if (o.type === 'move') return { moveDimension: { source: range, destinationIndex: startRow + o.dest } };
    return { insertDimension: { range, inheritFromBefore: range.startIndex > 0 } };
  });
}

const rowDelta = ops => ops.reduce((n, o) => n + (o.type === 'insert' ? o.end - o.start : o.type === 'delete' ? o.start - o.end : 0), 0);

module.exports = { rowIds, isBlankId, mergeTarget, pairRenames, rowOps, toRowRequests, rowDelta };
