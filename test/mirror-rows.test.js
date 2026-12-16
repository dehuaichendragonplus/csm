const { test } = require('node:test');
const assert = require('node:assert');
const { google } = require('googleapis');
const { uploadXlsxPreservingFormulas } = require('../lib/drive-api');
const { makeXlsx } = require('./helpers/make-xlsx');

const SRC = 'ssssssssssssssssssssssssssssssssssssssssssss';
const colIdx = c => c.charCodeAt(0) - 65;
const str = v => (v === '' || v == null ? {} : { userEnteredValue: { stringValue: v }, effectiveValue: { stringValue: v } });
const imp = (col, end = 9000) => `=IMPORTRANGE("https://docs.google.com/spreadsheets/d/${SRC}/edit", "Main!${col}2:${col}${end}")`;

// 会真正执行行操作和写值的假云端。源表 Main：A=key B=备注（镜像看不到）C=en D=fr；镜像表的内容由源表实时算出
function liveCloud(rows, { sheets = { EN: 'C', FR: 'D' }, stale = null, end = 9000, broken = [], fail = [] } = {}) {
  const state = { main: rows.map(r => [...r]), calls: [], rowCount: rows.length };
  const mirror = (title, col, i) => {
    const src = stale || state.main;
    const n = Math.max(1, src.length - 1);
    const cell = (c, r) => {
      const v = (src[r + 1] || [])[colIdx(c)] || '';
      const bad = broken.includes(`${title}!${c === 'A' ? 'A' : 'B'}`);
      if (r === 0) return { userEnteredValue: { formulaValue: imp(c, end) }, effectiveValue: bad ? { errorValue: { message: 'no access' } } : { stringValue: v } };
      return v === '' || bad ? {} : { effectiveValue: { stringValue: v } };
    };
    return {
      properties: { sheetId: i + 1, title, gridProperties: { rowCount: 9003, columnCount: 2 } },
      data: [{ rowData: [{ values: [str('key'), str('value')] }, ...Array.from({ length: n }, (_, r) => ({ values: [cell('A', r), cell(col, r)] }))] }]
    };
  };
  const api = {
    get: async ({ spreadsheetId }) => ({ data: { sheets: spreadsheetId === SRC
      ? [{ properties: { sheetId: 0, title: 'Main', gridProperties: { rowCount: state.rowCount, columnCount: 4 } }, data: [{ rowData: state.main.map(r => ({ values: r.map(v => (String(v).startsWith('=') ? { userEnteredValue: { formulaValue: v }, effectiveValue: { stringValue: 'calc' } } : str(v))) })) }] }]
      : Object.entries(sheets).map(([t, c], i) => mirror(t, c, i)) } }),
    batchUpdate: async ({ spreadsheetId, requestBody }) => {
      state.calls.push({ kind: 'batchUpdate', spreadsheetId, requests: requestBody.requests });
      if (fail.length) throw fail.shift();
      for (const q of requestBody.requests) {
        if (q.deleteDimension) { const { startIndex: a, endIndex: b } = q.deleteDimension.range; state.main.splice(a, b - a); state.rowCount -= b - a; }
        else if (q.insertDimension) { const { startIndex: a, endIndex: b } = q.insertDimension.range; state.main.splice(a, 0, ...Array.from({ length: b - a }, () => ['', '', '', ''])); state.rowCount += b - a; }
        else if (q.moveDimension) {
          const { source: { startIndex: a, endIndex: b }, destinationIndex: d } = q.moveDimension;
          const seg = state.main.splice(a, b - a);
          state.main.splice(d > a ? d - seg.length : d, 0, ...seg);
        } else if (q.appendDimension) state.rowCount += q.appendDimension.length;
      }
      return { data: {} };
    },
    values: { batchUpdate: async ({ spreadsheetId, requestBody }) => {
      state.calls.push({ kind: 'values', spreadsheetId });
      assert.strictEqual(spreadsheetId, SRC, '镜像表不应写值');
      for (const { range, values } of requestBody.data) {
        const m = /!([A-Z])(\d+):/.exec(range);
        values.forEach((row, i) => row.forEach((v, j) => {
          const r = Number(m[2]) - 1 + i;
          assert.ok(r < state.rowCount, '写入超出网格');
          while (state.main.length <= r) state.main.push(['', '', '', '']);
          state.main[r][colIdx(m[1]) + j] = v.startsWith("'") ? v.slice(1) : v;
        }));
      }
      return { data: {} };
    } }
  };
  return { state, client: { spreadsheets: api } };
}

const HEAD = ['', '备注', 'en', 'fr'];
const BASE = [HEAD, ['a', '备注a', 'A', 'Aa'], ['b', '备注b', 'B', 'Bb'], ['c', '备注c', 'C', 'Cc']];
const book = sheets => makeXlsx(Object.fromEntries(Object.entries(sheets).map(([n, rows]) => [n, [['key', 'value'], ...rows]])));

async function upload(cloud, local, opts = {}) {
  const orig = google.drive;
  google.drive = () => ({ files: { get: async () => ({ data: { modifiedTime: 'T1', name: '源表' } }) } });
  try {
    return await uploadXlsxPreservingFormulas('MIRROR', book(local), {}, {
      sheetsClient: cloud.client, retryOpts: { sleep: async () => {} }, uploadReplace: async () => assert.fail('不能整表替换'), ...opts
    });
  } finally { google.drive = orig; }
}
// 走完「预览 → 确认」两步
async function confirmed(cloud, local, opts = {}) {
  const preview = await upload(cloud, local, opts);
  assert.strictEqual(preview.needsWriteThrough, true);
  assert.strictEqual(cloud.state.calls.length, 0, '确认前什么都不写');
  return { preview, done: await upload(cloud, local, { ...opts, writeThrough: true, rowPlan: preview.rowPlan }) };
}

test('所有语言页在中间插入一行 → 源表整行插入，备注不错位', async () => {
  const cloud = liveCloud(BASE);
  const { preview, done } = await confirmed(cloud, {
    EN: [['a', 'A'], ['n', '+1 New'], ['b', 'B'], ['c', 'C']], FR: [['a', 'Aa'], ['n', 'Neuf'], ['b', 'Bb'], ['c', 'Cc']]
  });
  assert.deepStrictEqual(preview.sources[0].sheets[0].structure.inserted, [{ key: 'n', row: 3 }]);
  assert.deepStrictEqual(cloud.state.main, [HEAD, BASE[1], ['n', '', '+1 New', 'Neuf'], BASE[2], BASE[3]]);
  assert.strictEqual(done.blockedCount, 0);
  assert.strictEqual(done.pendingPullCount, 0);
  assert.strictEqual(done.sourceWriteCount, 3);
});

test('只有一个语言页插入新行 → 其他语言不错位，并提示其他页需要下载补齐', async () => {
  const cloud = liveCloud(BASE);
  const { done } = await confirmed(cloud, {
    EN: [['a', 'A'], ['n', 'New'], ['b', 'B'], ['c', 'C']], FR: [['a', 'Aa'], ['b', 'Bb2'], ['c', 'Cc']]
  });
  assert.deepStrictEqual(cloud.state.main, [HEAD, BASE[1], ['n', '', 'New', ''], ['b', '备注b', 'B', 'Bb2'], BASE[3]]);
  assert.strictEqual(done.blockedCount, 0);
  assert.strictEqual(done.pendingPullCount, 1);
});

test('所有语言页都删除 → 源表整行删除；即使没有单元格要写也先确认', async () => {
  const cloud = liveCloud(BASE);
  const { preview } = await confirmed(cloud, { EN: [['a', 'A'], ['c', 'C']], FR: [['a', 'Aa'], ['c', 'Cc']] });
  assert.strictEqual(preview.sourceWriteCount, 0);
  assert.deepStrictEqual(preview.sources[0].sheets[0].structure.deleted, [{ key: 'b', row: 3 }]);
  assert.deepStrictEqual(cloud.state.main, [HEAD, BASE[1], BASE[3]]);
});

test('只有部分语言页删除 → 不删源表的行，记为未写入', async () => {
  const cloud = liveCloud(BASE);
  const r = await upload(cloud, { EN: [['a', 'A'], ['c', 'C']], FR: [['a', 'Aa'], ['b', 'Bb'], ['c', 'Cc']] }, { writeThrough: true });
  assert.deepStrictEqual(cloud.state.main, BASE);
  assert.strictEqual(r.blockedCount, 1);
  assert.strictEqual(r.blockedSamples[0].reason, 'partial_delete');
  assert.strictEqual(r.forceableCount, 0, '强制覆盖也解决不了，不应引导用户强制');
});

test('调整顺序 → 源表整行移动，备注跟着走', async () => {
  const cloud = liveCloud(BASE);
  await confirmed(cloud, { EN: [['c', 'C'], ['a', 'A'], ['b', 'B']], FR: [['c', 'Cc'], ['a', 'Aa'], ['b', 'Bb']] });
  assert.deepStrictEqual(cloud.state.main, [HEAD, BASE[3], BASE[1], BASE[2]]);
});

test('改 key 名 → 沿用原来的行，备注保留', async () => {
  const cloud = liveCloud(BASE);
  const { preview } = await confirmed(cloud, { EN: [['a', 'A'], ['b2', 'B'], ['c', 'C']], FR: [['a', 'Aa'], ['b2', 'Bb'], ['c', 'Cc']] });
  assert.deepStrictEqual(preview.sources[0].sheets[0].structure.renamed, [{ from: 'b', to: 'b2', row: 3 }]);
  assert.deepStrictEqual(cloud.state.main[2], ['b2', '备注b', 'B', 'Bb']);
});

test('增删移动混合 + 重复 key + 空 key 行 → 镜像列与本地一致，备注跟着 key', async () => {
  const rows = [HEAD, ['a', 'na', '1', '1f'], ['', '', '', ''], ['d', 'nd1', '2', '2f'], ['d', 'nd2', '3', '3f'], ['x', 'nx', '4', '4f'], ['y', 'ny', '5', '5f'], ['z', 'nz', '6', '6f']];
  const cloud = liveCloud(rows);
  const keep = [['z', '6'], ['a', '1'], [], ['d', '2'], ['d', '3x'], ['n1', '7'], ['n2', '8'], ['y', '5']];
  const fr = keep.map(r => (r.length ? [r[0], `${r[1]}f`] : []));
  await confirmed(cloud, { EN: keep, FR: fr });
  const main = cloud.state.main.slice(1);
  assert.deepStrictEqual(main.map(r => [r[0], r[2], r[3]]), keep.map((r, i) => (r.length ? [r[0], r[1], fr[i][1]] : ['', '', ''])));
  assert.deepStrictEqual(main.map(r => r[1]), ['nz', 'na', '', 'nd1', 'nd2', '', '', 'ny']);
});

test('强制覆盖时，没确认过的行变动仍先返回预览；确认后行变动有变化也要重新确认', async () => {
  const cloud = liveCloud(BASE);
  const local = { EN: [['a', 'A'], ['c', 'C']], FR: [['a', 'Aa'], ['c', 'Cc']] };
  const force = { writeThrough: true, overwriteFormulas: true };
  const first = await upload(cloud, local, force);
  assert.strictEqual(first.needsWriteThrough, true);
  cloud.state.main.push(['others', '', 'O', 'Of']); // 确认期间别人加了一行
  cloud.state.rowCount++;
  const second = await upload(cloud, local, { ...force, rowPlan: first.rowPlan });
  assert.strictEqual(second.needsWriteThrough, true);
  assert.strictEqual(cloud.state.calls.length, 0);
});

test('源表的行已被别人改过、镜像还没刷新 → 整张源表都不写', async () => {
  const cloud = liveCloud([HEAD, ['new', '', 'N', 'Nn'], ...BASE.slice(1)], { stale: BASE });
  const r = await upload(cloud, { EN: [['a', 'A'], ['c', 'C']], FR: [['a', 'Aa'], ['c', 'Cc']] }, { writeThrough: true });
  assert.strictEqual(cloud.state.calls.length, 0);
  assert.strictEqual(r.blockedSamples[0].reason, 'source_changed');
  assert.strictEqual(r.forceableCount, 0, '应刷新后重新比较，不引导强制覆盖别人的改动');
});

test('本地整页被清空 → 不删除源表全部行', async () => {
  const cloud = liveCloud(BASE);
  const r = await upload(cloud, { EN: [], FR: [] }, { writeThrough: true, overwriteFormulas: true });
  assert.deepStrictEqual(cloud.state.main, BASE);
  assert.strictEqual(r.blockedSamples[0].reason, 'all_removed');
});

test('插入后超出公式引用范围 → 不写', async () => {
  const cloud = liveCloud(BASE, { end: 4 });
  const r = await upload(cloud, { EN: [['n', 'N'], ['a', 'A'], ['b', 'B'], ['c', 'C']], FR: [['a', 'Aa'], ['b', 'Bb'], ['c', 'Cc']] }, { writeThrough: true });
  assert.deepStrictEqual(cloud.state.main, BASE);
  assert.strictEqual(r.blockedSamples[0].reason, 'outside_range');
});

test('某个语言列的公式报错 → 其余列照常对齐写入，报错的列不碰', async () => {
  const cloud = liveCloud(BASE, { broken: ['FR!B'] });
  const { done } = await confirmed(cloud, { EN: [['a', 'A'], ['n', 'N'], ['b', 'B'], ['c', 'C']], FR: [['a'], ['n'], ['b'], ['c']] });
  assert.deepStrictEqual(cloud.state.main, [HEAD, BASE[1], ['n', '', 'N', ''], BASE[2], BASE[3]]);
  assert.deepStrictEqual(done.blockedSamples.map(b => b.reason), ['mirror_error']);
});

test('源表格本身是公式 → 行照常移动，该格不覆盖', async () => {
  const rows = [HEAD, ['a', '', 'A', '=GOOGLETRANSLATE(C2)'], ['b', '', 'B', 'Bb']];
  const cloud = liveCloud(rows, { stale: [HEAD, ['a', '', 'A', 'calc'], ['b', '', 'B', 'Bb']] });
  const { done } = await confirmed(cloud, { EN: [['n', 'N'], ['a', 'A'], ['b', 'B']], FR: [['n', 'Nn'], ['a', '人工'], ['b', 'Bb']] });
  assert.strictEqual(cloud.state.main[2][3], '=GOOGLETRANSLATE(C2)');
  assert.deepStrictEqual(done.blockedSamples.map(b => b.reason), ['source_formula']);
  assert.strictEqual(done.forceableCount, 1);
});

test('行操作遇到网络错误不自动重试（避免重复插入 / 误删）；限流则重试', async () => {
  const local = { EN: [['a', 'A'], ['n', 'N'], ['b', 'B'], ['c', 'C']], FR: [['a', 'Aa'], ['n', 'Nn'], ['b', 'Bb'], ['c', 'Cc']] };
  const net = liveCloud(BASE, { fail: [Object.assign(new Error('socket'), { code: 'ECONNRESET' })] });
  await assert.rejects(confirmed(net, local), /刷新/);
  assert.strictEqual(net.state.calls.length, 1);

  const limited = liveCloud(BASE, { fail: [Object.assign(new Error('Quota exceeded'), { code: 429 })] });
  await confirmed(limited, local);
  assert.strictEqual(limited.state.main[2][0], 'n');
  assert.strictEqual(limited.state.main.length, 5);
});

// ---------- 手填值与单格公式混排的工作表（如 Locale_Loading_*：部分行 VLOOKUP、部分行手填） ----------
const guard = require('../lib/formula-guard');
const calc = (formula, v) => ({ userEnteredValue: { formulaValue: formula }, effectiveValue: { stringValue: v } });
const mixedSheet = () => ({
  properties: { sheetId: 5, title: 'Loading', gridProperties: { rowCount: 10, columnCount: 2 } },
  data: [{ rowData: [
    { values: [str('key'), str('value')] },
    { values: [str('t1'), calc('=VLOOKUP(A2,EN!A:B,2,false)', 'T1')] },
    { values: [str('ok'), str('OK')] },
    { values: [str('t2'), calc('=VLOOKUP(A4,EN!A:B,2,false)', 'T2')] }
  ] }]
});
const planMixed = rows => guard.planWorkbook([{ name: 'Loading', rows: [['key', 'value'], ...rows] }], [mixedSheet()]).plans[0];
const cellsOf = p => p.writes.map(w => [w.row, w.col, w.value]);

test('混排工作表中间插行 → 整行插入让公式跟着行走，手填值不会落到公式行上丢掉', () => {
  const p = planMixed([['new', 'N'], ['t1', 'T1'], ['ok', 'OK'], ['t2', 'T2']]);
  assert.deepStrictEqual(p.rowRequests, [{ insertDimension: { range: { sheetId: 5, dimension: 'ROWS', startIndex: 1, endIndex: 2 }, inheritFromBefore: true } }]);
  assert.deepStrictEqual(cellsOf(p), [[1, 0, 'new'], [1, 1, 'N']]);
  assert.strictEqual(p.skipped.count, 0);
  assert.strictEqual(p.grid.rowCount, 11);
});

test('混排工作表删行 / 移动 → 整行操作，不逐格改写', () => {
  const del = planMixed([['t1', 'T1'], ['t2', 'T2']]);
  assert.deepStrictEqual(del.rowRequests.map(r => Object.keys(r)[0]), ['deleteDimension']);
  assert.deepStrictEqual(cellsOf(del), []);
  const move = planMixed([['t2', 'T2'], ['t1', 'T1'], ['ok', 'OK']]);
  assert.deepStrictEqual(move.rowRequests.map(r => Object.keys(r)[0]), ['moveDimension']);
  assert.deepStrictEqual(cellsOf(move), []);
});

test('混排工作表只改首列内容或只在末尾追加 → 不做行操作，原公式保留', () => {
  const edit = planMixed([['t1x', 'T1'], ['ok', 'OK'], ['t2', 'T2']]);
  assert.deepStrictEqual(edit.rowRequests, []);
  assert.deepStrictEqual(cellsOf(edit), [[1, 0, 't1x']]);
  const tail = planMixed([['t1', 'T1'], ['ok', 'OK'], ['t2', 'T2'], ['z', 'Z']]);
  assert.deepStrictEqual(tail.rowRequests, []);
  assert.deepStrictEqual(cellsOf(tail), [[4, 0, 'z'], [4, 1, 'Z']]);
});

test('混排工作表上传：先执行行操作再写值', async () => {
  const calls = [];
  const client = { spreadsheets: {
    get: async () => ({ data: { sheets: [mixedSheet()] } }),
    batchUpdate: async q => { calls.push(Object.keys(q.requestBody.requests[0])[0]); return { data: {} }; },
    values: { batchUpdate: async q => { calls.push(q.requestBody.data[0].range); return { data: {} }; } }
  } };
  const orig = google.drive;
  google.drive = () => ({ files: { get: async () => ({ data: { modifiedTime: 'T1', name: 'x' } }) } });
  try {
    const buf = makeXlsx({ Loading: [['key', 'value'], ['t1', 'T1'], ['new', 'N'], ['ok', 'OK'], ['t2', 'T2']] });
    const r = await uploadXlsxPreservingFormulas('M', buf, {}, { sheetsClient: client });
    assert.deepStrictEqual(calls, ['insertDimension', "'Loading'!A3:B3"]);
    assert.deepStrictEqual(r.rowAlignedSheets, ['Loading']);
  } finally { google.drive = orig; }
});
