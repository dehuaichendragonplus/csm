'use strict';
const { test } = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { execFileSync } = require('node:child_process');
const { zip } = require('./helpers/make-xlsx');
const { readXlsxAuthor, resolveLocalModifiers, cachedLocalModifiers, parseGitStatusPorcelainZ } = require('../lib/local-author');
const { fileVersion } = require('../lib/sync-state');
const { aggregateTables } = require('../lib/table-aggregator');

function makeXlsxWithCore(coreXml) {
  const files = {
    'xl/workbook.xml': '<workbook/>'
  };
  if (coreXml != null) files['docProps/core.xml'] = coreXml;
  return zip(files);
}

test('readXlsxAuthor 提取 lastModifiedBy，并跳过工具占位名回退到 creator', async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'la-xlsx-'));
  const f1 = path.join(dir, 'a.xlsx');
  fs.writeFileSync(f1, makeXlsxWithCore(
    '<?xml version="1.0"?><cp:coreProperties xmlns:cp="cp" xmlns:dc="dc"><dc:creator>openpyxl</dc:creator><cp:lastModifiedBy>Alice &amp; Bob</cp:lastModifiedBy></cp:coreProperties>'
  ));
  assert.strictEqual(await readXlsxAuthor(f1, 'v1'), 'Alice & Bob');

  const f2 = path.join(dir, 'b.xlsx');
  fs.writeFileSync(f2, makeXlsxWithCore(
    '<cp:coreProperties><dc:creator>Dehuai Chen</dc:creator><cp:lastModifiedBy>Unknown</cp:lastModifiedBy></cp:coreProperties>'
  ));
  assert.strictEqual(await readXlsxAuthor(f2, 'v1'), 'Dehuai Chen');

  const f3 = path.join(dir, 'c.xlsx');
  fs.writeFileSync(f3, makeXlsxWithCore(
    '<cp:coreProperties><dc:creator>Google</dc:creator><cp:lastModifiedBy>openpyxl</cp:lastModifiedBy></cp:coreProperties>'
  ));
  assert.strictEqual(await readXlsxAuthor(f3, 'v1'), null);

  const bad = path.join(dir, 'bad.xlsx');
  fs.writeFileSync(bad, 'not a zip');
  assert.strictEqual(await readXlsxAuthor(bad, 'v1'), null);
});

test('parseGitStatusPorcelainZ 正确解析修改、未跟踪与重命名条目', () => {
  const out = ' M Datas/Shop.xlsx\0?? Datas/New.xlsx\0R  Datas/Renamed.xlsx\0Datas/Old.xlsx\0';
  const dirty = parseGitStatusPorcelainZ(out);
  assert.deepStrictEqual([...dirty].sort(), ['Datas/New.xlsx', 'Datas/Renamed.xlsx', 'Datas/Shop.xlsx']);
});

test('resolveLocalModifiers 在 Git 仓库中区分已提交与未提交改动', async () => {
  const repo = fs.mkdtempSync(path.join(os.tmpdir(), 'la-git-'));
  const git = (args, env = {}) => execFileSync('git', ['-C', repo, ...args], {
    encoding: 'utf8',
    env: { ...process.env, ...env }
  });

  git(['init']);
  git(['config', 'user.name', 'Local Config User']);
  git(['config', 'user.email', 'local@example.com']);

  const sub = path.join(repo, 'Datas');
  fs.mkdirSync(sub, { recursive: true });

  const cleanFile = path.join(sub, 'Committed.xlsx');
  fs.writeFileSync(cleanFile, makeXlsxWithCore(
    '<cp:coreProperties><dc:creator>openpyxl</dc:creator><cp:lastModifiedBy>c14379</cp:lastModifiedBy></cp:coreProperties>'
  ));
  const placeholderCommitted = path.join(sub, 'FromScript.xlsx');
  fs.writeFileSync(placeholderCommitted, makeXlsxWithCore(
    '<cp:coreProperties><cp:lastModifiedBy>Unknown</cp:lastModifiedBy></cp:coreProperties>'
  ));

  git(['add', '.']);
  git(['commit', '-m', 'init'], {
    GIT_AUTHOR_NAME: 'Commit Author',
    GIT_AUTHOR_EMAIL: 'commit@example.com',
    GIT_COMMITTER_NAME: 'Commit Author',
    GIT_COMMITTER_EMAIL: 'commit@example.com'
  });

  // 未提交且 core.xml 有真人名 -> 用 core.xml
  const dirtyExcel = path.join(sub, 'DirtyExcel.xlsx');
  fs.writeFileSync(dirtyExcel, makeXlsxWithCore(
    '<cp:coreProperties><cp:lastModifiedBy>wei.liu</cp:lastModifiedBy></cp:coreProperties>'
  ));

  // 修改已提交文件但 core.xml 仍是 Unknown -> 回退 git user.name
  fs.writeFileSync(placeholderCommitted, makeXlsxWithCore(
    '<cp:coreProperties><dc:title>edited</dc:title><cp:lastModifiedBy>Unknown</cp:lastModifiedBy></cp:coreProperties>'
  ));

  const res = await resolveLocalModifiers([
    { savePath: cleanFile, version: '1' },
    { savePath: placeholderCommitted, version: '2' },
    { savePath: dirtyExcel, version: '3' }
  ]);

  assert.deepStrictEqual(res.get(cleanFile), { author: 'Commit Author', source: 'git' });
  assert.deepStrictEqual(res.get(placeholderCommitted), { author: 'Local Config User', source: 'git-local' });
  assert.deepStrictEqual(res.get(dirtyExcel), { author: 'wei.liu', source: 'xlsx' });
});

test('aggregateTables 返回 localModifiedBy 与缺失文件空值', async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'la-agg-'));
  const savePath = path.join(dir, 'Shop.xlsx');
  fs.writeFileSync(savePath, makeXlsxWithCore(
    '<cp:coreProperties><cp:lastModifiedBy>PlannerA</cp:lastModifiedBy></cp:coreProperties>'
  ));
  await resolveLocalModifiers([{ savePath, version: fileVersion(fs.statSync(savePath)) }]);
  const rows = aggregateTables(
    [
      { path: 'Datas/Shop.xlsx', name: 'Shop', description: '', spreadsheetId: 'id1', savePath },
      { path: 'Datas/Missing.xlsx', name: 'Missing', description: '', spreadsheetId: 'id2', savePath: path.join(dir, 'Missing.xlsx') }
    ],
    new Map(),
    {}
  );
  assert.strictEqual(rows[0].localModifiedBy, 'PlannerA');
  assert.strictEqual(rows[0].localModifiedBySource, 'xlsx');
  assert.strictEqual(rows[1].localModifiedBy, null);
  assert.strictEqual(rows[1].localModifiedBySource, null);
});

test('git 很慢时不阻塞主线程：列表立即返回，解析完成后才带上作者', { skip: process.platform === 'win32' }, async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'la-slow-'));
  fs.mkdirSync(path.join(dir, '.git'));
  const savePath = path.join(dir, 'Shop.xlsx');
  fs.writeFileSync(savePath, makeXlsxWithCore('<cp:coreProperties><cp:lastModifiedBy>PlannerB</cp:lastModifiedBy></cp:coreProperties>'));
  const bin = path.join(dir, 'bin');
  fs.mkdirSync(bin);
  fs.writeFileSync(path.join(bin, 'git'), '#!/bin/sh\nsleep 0.3\nexit 1\n', { mode: 0o755 });
  const oldPath = process.env.PATH;
  process.env.PATH = `${bin}:${oldPath}`;
  try {
    const list = () => aggregateTables([{ path: 'Shop.xlsx', name: 'Shop', spreadsheetId: 'id', savePath }], new Map(), {})[0];
    const item = { savePath, version: fileVersion(fs.statSync(savePath)) };
    let maxGap = 0;
    let last = Date.now();
    const timer = setInterval(() => { maxGap = Math.max(maxGap, Date.now() - last); last = Date.now(); }, 10);
    const run = resolveLocalModifiers([item]);
    const t0 = Date.now();
    assert.strictEqual(list().localModifiedBy, null);
    assert.ok(Date.now() - t0 < 200, '列表不应等待 git');
    await run;
    clearInterval(timer);
    assert.ok(maxGap < 250, `事件循环被阻塞 ${maxGap}ms`);
    assert.strictEqual(list().localModifiedBy, 'PlannerB');
    assert.strictEqual(cachedLocalModifiers([{ ...item, version: 'changed' }]).size, 0);
  } finally {
    process.env.PATH = oldPath;
  }
});
