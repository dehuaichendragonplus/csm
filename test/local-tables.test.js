'use strict';
const test = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { scanRootOf, scanLocalTables, subDirsUnder, isTableFile } = require('../lib/local-tables');

function makeTree(files) {
  const base = fs.mkdtempSync(path.join(os.tmpdir(), 'csm-local-'));
  for (const f of files) {
    fs.mkdirSync(path.dirname(path.join(base, f)), { recursive: true });
    fs.writeFileSync(path.join(base, f), 'PK');
  }
  return base;
}

test('scanRootOf：配置优先，其次清单最常见首级目录，默认 Datas', () => {
  assert.strictEqual(scanRootOf([{ path: 'Datas/A.xlsx' }], 'Tables/'), 'Tables');
  assert.strictEqual(scanRootOf([{ path: 'X/A.xlsx' }, { path: 'X/B/C.xlsx' }, { path: 'Datas/D.xlsx' }]), 'X');
  assert.strictEqual(scanRootOf([{ path: 'A.xlsx' }]), 'Datas');
  assert.strictEqual(scanRootOf([]), 'Datas');
});

test('isTableFile 排除 Excel 临时文件与隐藏文件', () => {
  assert.ok(isTableFile('A.xlsx'));
  assert.ok(isTableFile('A.XLSX'));
  assert.ok(!isTableFile('~$A.xlsx'));
  assert.ok(!isTableFile('.A.xlsx'));
  assert.ok(!isTableFile('A.xls'));
  // Luban 定义表
  for (const n of ['__beans__.xlsx', '__enums__.xlsx', '__tables__.xlsx', '__template__.xlsx']) assert.ok(!isTableFile(n), n);
  assert.ok(isTableFile('__Draft.xlsx'));
  assert.ok(isTableFile('My__Table__.xlsx'));
});

test('scanLocalTables 只列 localRoot 下、且不在清单里的 xlsx（大小写不敏感）', () => {
  const base = makeTree([
    'Datas/Activity/A.xlsx',
    'Datas/Activity/B.xlsx',
    'Datas/Item/Deep/C.xlsx',
    'Datas/~$A.xlsx',
    'Datas/__beans__.xlsx',
    'Datas/.hidden/D.xlsx',
    'Datas/readme.txt',
    'Other/E.xlsx'
  ]);
  const list = scanLocalTables(base, 'Datas', [{ path: 'datas/activity/a.xlsx' }]);
  assert.deepStrictEqual(list.map(t => t.path), ['Datas/Activity/B.xlsx', 'Datas/Item/Deep/C.xlsx']);
  assert.strictEqual(list[0].name, 'B');
  assert.strictEqual(list[0].size, 2);
  assert.deepStrictEqual(scanLocalTables(base, 'NotExist', []), []);
});

test('subDirsUnder 计算相对 localRoot 的子目录（用于镜像到云端）', () => {
  assert.deepStrictEqual(subDirsUnder('Datas/Activity/A.xlsx', 'Datas'), ['Activity']);
  assert.deepStrictEqual(subDirsUnder('Datas/Item/Deep/C.xlsx', 'Datas'), ['Item', 'Deep']);
  assert.deepStrictEqual(subDirsUnder('Datas/A.xlsx', 'Datas'), []);
  assert.deepStrictEqual(subDirsUnder('datas/A.xlsx', 'Datas'), []);
  assert.strictEqual(subDirsUnder('Other/A.xlsx', 'Datas'), null);
  assert.deepStrictEqual(subDirsUnder('A/B/C.xlsx', 'A/B'), []);
  assert.strictEqual(subDirsUnder('Datas', 'Datas'), null);
});

test('GET /api/p/:pid/tables 返回清单表与仅本地表的合并列表', async () => {
  const { main } = require('../server');
  const dataDir = fs.mkdtempSync(path.join(os.tmpdir(), 'csm-data-localonly-'));
  const projDir = makeTree([
    'Datas/Hero.xlsx',
    'Datas/Activity/LocalOnly.xlsx',
    'Datas/~$LocalOnly.xlsx',
    'Datas/__tables__.xlsx'
  ]);
  fs.writeFileSync(path.join(projDir, 'filelist.json'), JSON.stringify([
    { path: 'Datas/Hero.xlsx', name: 'Hero', spreadsheetId: 'sheet-hero' }
  ]));
  fs.writeFileSync(path.join(projDir, 'syncmanager.config.json'), JSON.stringify({ title: 'LocalTest', filelist: 'filelist.json' }));
  fs.writeFileSync(path.join(dataDir, 'projects.json'), JSON.stringify([{ id: 'proj-local', name: 'LocalTest', dir: projDir }]));
  fs.mkdirSync(path.join(dataDir, 'projects', 'proj-local'), { recursive: true });
  fs.writeFileSync(path.join(dataDir, 'projects', 'proj-local', 'drive-cache.json'), JSON.stringify({
    fetchedAt: new Date().toISOString(),
    items: { 'sheet-hero': { modifiedTime: '2026-12-01T00:00:00.000Z', name: 'Hero', error: null } }
  }));
  fs.mkdirSync(path.join(dataDir, '.tokens'), { recursive: true });
  fs.writeFileSync(path.join(dataDir, '.tokens/token.json'), JSON.stringify({ access_token: 'fake' }));

  const { port, server } = await main({ dataDir, port: 0, openBrowser: false });
  try {
    const resp = await fetch(`http://127.0.0.1:${port}/api/p/proj-local/tables`);
    assert.strictEqual(resp.status, 200);
    const rows = await resp.json();
    assert.deepStrictEqual(rows.map(r => [r.path, r.status]), [
      ['Datas/Hero.xlsx', 'never_synced'],
      ['Datas/Activity/LocalOnly.xlsx', 'local_only']
    ]);
    assert.strictEqual(rows[1].localExists, true);
    assert.strictEqual(rows[1].spreadsheetId, null);
  } finally {
    await new Promise(resolve => server.close(resolve));
    fs.rmSync(dataDir, { recursive: true, force: true });
    fs.rmSync(projDir, { recursive: true, force: true });
  }
});
