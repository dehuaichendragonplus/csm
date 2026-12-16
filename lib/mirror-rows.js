'use strict';
// 镜像表（IMPORTRANGE）本地增删 / 移动过行时的写回计划：按 key 列把各镜像表与源表对齐，对源表做整行操作，
// 再按对齐后的行写单元格。按行号逐格写会让 key 与其他语言、备注错位。
const crypto = require('crypto');
const { rowIds, isBlankId, mergeTarget, pairRenames, rowOps } = require('./row-align');
const { parseImportRange, a1 } = require('./formula-guard');

const STRUCTURE_SAMPLES = 200;
const text = v => (v == null ? '' : String(v));

function trimBlankTail(list) {
  let n = list.length;
  while (n > 0 && list[n - 1] === '') n--;
  return list.slice(0, n);
}

// 一张镜像表里指向同一源工作表的公式区。local(i, c) / mirror(i, c)：公式锚点往下第 i 行、区域第 c 列的值
function makeMember(plan, items) {
  const first = items.reduce((m, x) => (x.ir.startCol < m.ir.startCol ? x : m));
  const top = first.region.row;
  return {
    plan, items, top,
    keyItem: first,
    consistent: items.every(x => x.region.row === top && x.ir.startRow === first.ir.startRow),
    local: (i, region, c) => text((plan.localRows[top + i] || [])[region.col + c]),
    mirror: (i, region, c) => { const x = plan.cells.get(`${top + i},${region.col + c}`); return x ? x.effective : ''; }
  };
}

function localLength(m) {
  let n = Math.max(0, m.plan.localRows.length - m.top);
  const blank = i => m.items.every(({ region }) => Array.from({ length: region.width }, (_, c) => m.local(i, region, c)).every(v => v === ''));
  while (n > 0 && blank(n - 1)) n--;
  return n;
}

function mirrorLength(m) {
  let last = m.top - 1;
  for (const [key, cell] of m.plan.cells) {
    if (cell.effective === '') continue;
    const [r, c] = key.split(',').map(Number);
    if (r > last && m.items.some(({ region }) => c >= region.col && c < region.col + region.width)) last = r;
  }
  return last - m.top + 1;
}

const keysOf = (n, at) => Array.from({ length: n }, (_, i) => at(i));

/**
 * 找出需要按行对齐的源工作表：任一镜像表的 key 列与云端不同。所有镜像表都只是在末尾追加同样的行时不需要（按行号写即可）。
 * plans = planWorkbook().plans，返回 [{ sourceId, sheet, startRow, members, error? }]
 */
function findRowGroups(plans) {
  const bySource = new Map();
  for (const plan of plans) {
    const local = new Map();
    for (const region of plan.regions) {
      const ir = region.spill ? parseImportRange(region.formula) : null;
      if (!ir) continue;
      const k = JSON.stringify([ir.sourceId, ir.sheet || '']);
      if (!local.has(k)) local.set(k, []);
      local.get(k).push({ region, ir });
    }
    for (const [k, items] of local) {
      if (!bySource.has(k)) bySource.set(k, []);
      bySource.get(k).push(makeMember(plan, items));
    }
  }
  const groups = [];
  for (const [k, members] of bySource) {
    const readable = members.filter(m => !m.keyItem.region.error);
    const pairs = readable.map(m => ({
      local: trimBlankTail(keysOf(localLength(m), i => m.local(i, m.keyItem.region, 0))),
      cloud: trimBlankTail(keysOf(mirrorLength(m), i => m.mirror(i, m.keyItem.region, 0)))
    }));
    const same = (a, b) => a.length === b.length && a.every((x, i) => x === b[i]);
    if (pairs.every(p => same(p.local, p.cloud))) continue;
    if (pairs.every(p => same(p.local, pairs[0].local) && p.cloud.every((x, i) => x === p.local[i]))) continue;
    const [sourceId, sheet] = JSON.parse(k);
    const { startRow, startCol } = members[0].keyItem.ir;
    // key 列或起始行对不上：无法判断哪一行对应哪一行
    const aligned = members.every(m => m.consistent && m.keyItem.ir.startRow === startRow && m.keyItem.ir.startCol === startCol);
    groups.push({ sourceId, sheet, startRow, members, ...(aligned ? {} : { error: 'row_layout' }) });
  }
  return groups;
}

/**
 * 单个源工作表的计划。srcCells = formula-guard.sheetCells(源工作表)
 * 返回 { writes, ops, structure, blocked, pendingPull }；writes 的行号是行操作执行之后的坐标
 */
function planGroup(group, srcCells, { overwriteFormulas = false } = {}) {
  const { members, startRow } = group;
  const blocked = [];
  const result = { writes: [], ops: [], structure: null, blocked, pendingPull: [] };
  const anchorOf = m => ({ sheet: m.plan.title, cell: a1(m.top, m.keyItem.region.col) });
  const refuse = reason => { blocked.push({ ...anchorOf(members[0]), local: '', cloud: '', reason }); return result; };
  if (group.error) return refuse(group.error);

  const keyCol = members[0].keyItem.ir.startCol;
  const limits = members.flatMap(m => m.items.map(x => x.ir.endRow)).filter(r => r != null);
  const endRow = limits.length ? Math.min(...limits) : Infinity;
  const srcAt = (r, c) => srcCells.get(`${startRow + r},${c}`);
  const srcVal = (r, c) => { const x = srcAt(r, c); return x ? x.effective : ''; };

  // 源表行数：镜像能看到的列里最后一个非空行
  const inMirror = c => members.some(m => m.items.some(({ region, ir }) => c >= ir.startCol && c < ir.startCol + region.width));
  let count = 0;
  for (const [key, cell] of srcCells) {
    const [r, c] = key.split(',').map(Number);
    if (cell.effective !== '' && r >= startRow && r <= endRow && inMirror(c)) count = Math.max(count, r - startRow + 1);
  }
  const srcKeys = keysOf(count, i => srcVal(i, keyCol));

  // 镜像看到的 key 列必须与源表一致，否则是源表刚被改过行、镜像还没刷新
  if (!overwriteFormulas) {
    for (const m of members) {
      if (m.keyItem.region.error) continue;
      const seen = trimBlankTail(keysOf(mirrorLength(m), i => m.mirror(i, m.keyItem.region, 0)));
      const now = trimBlankTail(srcKeys);
      if (seen.length !== now.length || seen.some((x, i) => x !== now[i])) return refuse('source_changed');
    }
  }

  const cloudIds = rowIds(srcKeys);
  const cloudPos = new Map(cloudIds.map((id, i) => [id, i]));
  const lastKeyed = list => { for (let i = list.length - 1; i >= 0; i--) if (!isBlankId(list[i])) return i; return -1; };
  const cloudTail = lastKeyed(cloudIds);
  for (const m of members) {
    m.ids = rowIds(keysOf(localLength(m), i => m.local(i, m.keyItem.region, 0)));
    // 末尾的空 key 行只在部分语言有内容：本地读出来更短，不算删行
    const at = lastKeyed(m.ids);
    if (cloudTail >= 0 && at >= 0 && m.ids[at] === cloudIds[cloudTail]) m.ids.push(...cloudIds.slice(cloudTail + 1 + (m.ids.length - at - 1)));
    m.pos = new Map(m.ids.map((id, i) => [id, i]));
  }

  const merged = mergeTarget(cloudIds, members.map(m => ({ name: m.plan.title, ids: m.ids })));
  if (merged && merged.error) return refuse(merged.error);
  const target = merged ? merged.target : cloudIds;
  if (count > 0 && !target.some(id => cloudPos.has(id))) return refuse('all_removed');
  if (startRow + target.length - 1 > endRow) return refuse('outside_range');

  const renames = merged ? pairRenames(cloudIds, target, (oldId, newId) => members.some(m => {
    const i = m.pos.get(newId);
    return i != null && m.items.some(({ region, ir }) => !region.error && Array.from({ length: region.width }, (_, c) => c)
      .some(c => ir.startCol + c !== keyCol && m.local(i, region, c) !== '' && m.local(i, region, c) === srcVal(cloudPos.get(oldId), ir.startCol + c)));
  })) : new Map();
  const froms = target.map(id => (cloudPos.has(id) ? cloudPos.get(id) : renames.has(id) ? cloudPos.get(renames.get(id)) : null));
  result.ops = rowOps(count, froms);

  // 单元格写入
  const cells = new Map();
  const targetPos = new Map(target.map((id, i) => [id, i]));
  for (const m of members) {
    for (const { region, ir } of m.items) {
      if (region.error) {
        blocked.push({ sheet: m.plan.title, cell: a1(m.top, region.col), local: m.local(0, region, 0), cloud: m.mirror(0, region, 0), reason: 'mirror_error' });
        continue;
      }
      m.ids.forEach((id, i) => {
        const t = targetPos.get(id);
        const from = froms[t];
        for (let c = 0; c < region.width; c++) {
          const col = ir.startCol + c;
          const local = m.local(i, region, c);
          const cur = from == null ? null : srcAt(from, col);
          const value = cur ? cur.effective : '';
          if (local === value) continue;
          const where = { sheet: m.plan.title, cell: a1(m.top + i, region.col + c), local, cloud: value };
          if (cur && cur.formula && !overwriteFormulas) { blocked.push({ ...where, reason: 'source_formula' }); continue; }
          if (from != null && m.mirror(from, region, c) !== value && !overwriteFormulas) { blocked.push({ ...where, source: value, reason: 'source_changed' }); continue; }
          const key = `${t},${col}`;
          const prev = cells.get(key);
          const at = `${m.plan.title}!${where.cell}`;
          if (!prev) cells.set(key, { row: startRow + t, col, value: local, from: [at], where });
          else if (prev.value === local) prev.from.push(at);
          else { prev.conflict = true; blocked.push({ ...where, reason: 'conflict', other: prev.from[0] }); }
        }
      });
    }
  }
  for (const c of cells.values()) {
    if (c.conflict) blocked.push({ ...c.where, reason: 'conflict' });
    else result.writes.push({ row: c.row, col: c.col, value: c.value, from: c.from });
  }
  if (!merged) return result;

  const keyOf = id => (isBlankId(id) ? '' : id.split('\u0000')[0]);
  for (const x of merged.partialDeleted) {
    if (isBlankId(x.id)) continue;
    const i = cloudPos.get(x.id);
    blocked.push({ sheet: x.missingIn.join('、'), cell: a1(members[0].top + i, members[0].keyItem.region.col), local: '', cloud: keyOf(x.id), reason: 'partial_delete' });
  }
  result.pendingPull = merged.partialAdded.filter(x => !isBlankId(x.id)).map(x => ({ key: keyOf(x.id), missingIn: x.missingIn }));

  const renamedOld = new Set(renames.values());
  const inserted = target.map((id, i) => ({ id, row: startRow + i + 1 })).filter((x, i) => froms[i] == null).map(x => ({ key: keyOf(x.id), row: x.row }));
  const deleted = merged.removed.filter(id => !renamedOld.has(id)).map(id => ({ key: keyOf(id), row: startRow + cloudPos.get(id) + 1 }));
  const renamed = [...renames].filter(([id]) => !isBlankId(id)).map(([id, old]) => ({ from: keyOf(old), to: keyOf(id), row: startRow + targetPos.get(id) + 1 }));
  const moved = result.ops.filter(o => o.type === 'move').reduce((n, o) => n + o.end - o.start, 0);
  if (inserted.length || deleted.length || renamed.length || moved) result.structure = { inserted, deleted, renamed, moved };
  return result;
}

/** 行变动的指纹：用户确认的是哪一份行变动；没有行变动返回 null */
function rowPlanToken(items) {
  const changed = items.filter(x => x.structure);
  if (!changed.length) return null;
  return crypto.createHash('sha1').update(JSON.stringify(changed)).digest('hex');
}

/** 给界面看的行变动：条数是全部，明细最多 STRUCTURE_SAMPLES 条 */
function structurePreview(s) {
  if (!s) return undefined;
  const cut = list => list.slice(0, STRUCTURE_SAMPLES);
  return {
    insertedCount: s.inserted.length, deletedCount: s.deleted.length, renamedCount: s.renamed.length, moved: s.moved,
    inserted: cut(s.inserted), deleted: cut(s.deleted), renamed: cut(s.renamed)
  };
}

module.exports = { findRowGroups, planGroup, rowPlanToken, structurePreview };
