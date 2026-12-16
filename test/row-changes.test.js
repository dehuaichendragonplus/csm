'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const { rowChangeLines } = require('../public/row-changes');

test('rowChangeLines：没有行变动返回空', () => {
  assert.deepEqual(rowChangeLines([{ name: '源表', sheets: [{ title: 'Main', count: 2, samples: [] }] }]), []);
});

test('rowChangeLines：列出增删改移的数量，删除排最前并带 key 与行号，超出部分省略', () => {
  const deleted = Array.from({ length: 12 }, (_, i) => ({ key: `k${i}`, row: i + 2 }));
  const lines = rowChangeLines([{ name: '源表', sheets: [{ title: 'Main', structure: {
    insertedCount: 1, deletedCount: 12, renamedCount: 1, moved: 3,
    inserted: [{ key: 'n', row: 9 }], deleted, renamed: [{ from: 'a', to: 'b', row: 5 }]
  } }] }]);
  assert.equal(lines[0], '「源表」Main 的整行变动：');
  assert.match(lines[1], /^ {2}· ⚠ 删除 12 行（所有语言和备注一起删除）：k0（第 2 行）.*等$/);
  assert.ok(!lines[1].includes('k10'));
  assert.equal(lines[2], '  · 新增 1 行：n（第 9 行）');
  assert.equal(lines[3], '  · 改名 1 行：a → b');
  assert.equal(lines[4], '  · 调整顺序：移动 3 行');
});
