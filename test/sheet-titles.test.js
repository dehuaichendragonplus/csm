const { test } = require('node:test');
const assert = require('node:assert/strict');
const { google } = require('googleapis');
const { matchTruncatedTitles, withFullTitles } = require('../lib/sheet-titles');
const { replaceKeepingTitles, uploadXlsxPreservingFormulas } = require('../lib/drive-api');
const { makeXlsx } = require('./helpers/make-xlsx');

const FULL = 'ChristmasTreasureMergeLineRewardConfig';
const SHORT = FULL.slice(0, 31);

test('只把被截断的表名对应回云端完整名；31 字符的原名、本地新表不动', () => {
  const exact = 'A'.repeat(31);
  assert.deepEqual([...matchTruncatedTitles([SHORT, exact, 'New'], [FULL, exact, `${exact}B`])], [[SHORT, FULL]]);
  const local = [{ name: SHORT, rows: [] }];
  assert.equal(withFullTitles(local, [FULL])[0].name, FULL);
  assert.equal(local[0].name, SHORT);
});

test('多张云端表截断后同名：抛错，不猜', () => {
  assert.throws(() => matchTruncatedTitles([SHORT], [`${SHORT}A`, `${SHORT}B`]), /前 31 个字符相同/);
});

// 模拟云端：整表替换后表名变成 xlsx 里的截断名
function fakeCloud(titles, { renameWorks = true, staleReads = 0 } = {}) {
  let sheets = titles.map((title, i) => ({ sheetId: i, title }));
  let old = null;
  const calls = { replace: 0, rename: [] };
  return {
    calls,
    titles: () => sheets.map(s => s.title),
    replace: async () => {
      calls.replace++;
      old = sheets;
      sheets = sheets.map((s, i) => ({ sheetId: 100 + i, title: s.title.slice(0, 31) }));
      return { modifiedTime: 'T1', name: 'n' };
    },
    client: { spreadsheets: {
      get: async () => ({ data: { sheets: (old && staleReads-- > 0 ? old : sheets).map(s => ({ properties: { ...s }, data: [] })) } }),
      batchUpdate: async req => {
        for (const { updateSheetProperties: u } of req.requestBody.requests) {
          calls.rename.push(u.properties);
          if (renameWorks) sheets.find(s => s.sheetId === u.properties.sheetId).title = u.properties.title;
        }
        return { data: {} };
      }
    } }
  };
}

async function withDrive(fn) {
  const orig = google.drive;
  google.drive = () => ({ files: { get: async () => ({ data: { modifiedTime: 'T2', name: 'n' } }) } });
  try { return await fn(); } finally { google.drive = orig; }
}
const retryOpts = { sleep: async () => {} };
const local = makeXlsx({ Global: [['a']], [SHORT]: [['b']] });

test('整表替换后恢复完整表名，并返回改名后的修改时间', () => withDrive(async () => {
  for (const staleReads of [0, 2]) {
    const cloud = fakeCloud(['Global', FULL], { staleReads });
    const r = await uploadXlsxPreservingFormulas('id', local, {}, { sheetsClient: cloud.client, uploadReplace: cloud.replace, retryOpts });
    assert.deepEqual(cloud.titles(), ['Global', FULL]);
    assert.deepEqual(cloud.calls.rename, [{ sheetId: 101, title: FULL }]);
    assert.equal(r.modifiedTime, 'T2');
  }
}));

test('关闭公式保护的整表替换同样恢复表名；无长表名时不多发请求', () => withDrive(async () => {
  const cloud = fakeCloud(['Global', FULL]);
  await replaceKeepingTitles('id', local, {}, { sheetsClient: cloud.client, replace: cloud.replace, writeLimiter: null, retryOpts });
  assert.deepEqual(cloud.titles(), ['Global', FULL]);
  const plain = fakeCloud(['Global']);
  const r = await replaceKeepingTitles('id', local, {}, { sheetsClient: plain.client, replace: plain.replace, writeLimiter: null, retryOpts });
  assert.equal(r.modifiedTime, 'T1');
  assert.equal(plain.calls.rename.length, 0);
}));

test('改名失败时报错并列出对应关系；无法对应时根本不上传', () => withDrive(async () => {
  const bad = fakeCloud([FULL], { renameWorks: false });
  await assert.rejects(replaceKeepingTitles('id', local, {}, { sheetsClient: bad.client, replace: bad.replace, writeLimiter: null, retryOpts }), new RegExp(`${SHORT} → ${FULL}`));
  const dup = fakeCloud([`${SHORT}A`, `${SHORT}B`]);
  await assert.rejects(replaceKeepingTitles('id', local, {}, { sheetsClient: dup.client, replace: dup.replace, writeLimiter: null, retryOpts }), /未上传/);
  assert.equal(dup.calls.replace, 0);
}));

test('云端有公式时按完整表名写入，不会多建一张截断名的表', () => withDrive(async () => {
  const s = v => ({ userEnteredValue: { stringValue: v }, effectiveValue: { stringValue: v } });
  const values = [];
  const structural = [];
  const client = { spreadsheets: {
    get: async () => ({ data: { sheets: [{
      properties: { sheetId: 1, title: FULL, gridProperties: { rowCount: 5, columnCount: 2 } },
      data: [{ rowData: [{ values: [s('old'), { userEnteredValue: { formulaValue: '=1' }, effectiveValue: { numberValue: 1 } }] }] }]
    }] } }),
    batchUpdate: async req => { structural.push(req); return { data: {} }; },
    values: { batchUpdate: async req => { values.push(...req.requestBody.data); return {}; } }
  } };
  const r = await uploadXlsxPreservingFormulas('id', makeXlsx({ [SHORT]: [['new', '1']] }), {}, { sheetsClient: client });
  assert.deepEqual(values, [{ range: `'${FULL}'!A1:A1`, values: [['new']] }]);
  assert.equal(structural.length, 0);
  assert.deepEqual([r.localOnlySheets, r.cloudOnlySheets], [[], []]);
}));
