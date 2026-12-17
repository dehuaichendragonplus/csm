const { test } = require('node:test');
const assert = require('node:assert/strict');
let Batch;
try { Batch = require('../public/sync-batch'); } catch (err) {
  if (err.code !== 'MODULE_NOT_FOUND') throw err;
}

test('重试只取失败项并合并原批次结果', () => {
  assert.ok(Batch, '缺少批次结果模型');
  const batch = Batch.create('Game', [{ path: 'A', name: '商品' }, { path: 'B', name: '活动' }]);
  Batch.apply(batch, ['A', 'B'], [{ path: 'A', success: true }, { path: 'B', success: false, error: '超时' }]);
  assert.deepEqual(Batch.failedPaths(batch), ['B']);
  assert.equal(Batch.complete(batch), false);
  Batch.apply(batch, ['B'], [{ path: 'B', success: true }]);
  assert.deepEqual(Batch.failedPaths(batch), []);
  assert.equal(Batch.complete(batch), true);
  assert.equal(batch.items.get('A').status, 'success');
});

test('连接提前结束时保留明确结果并标记待重试项，摘要列出变化与动作状态', () => {
  assert.ok(Batch, '缺少批次结果模型');
  const batch = Batch.create('Game', [{ path: 'A', name: '商品' }, { path: 'B' }]);
  Batch.apply(batch, ['A', 'B'], [{ path: 'A', success: true, summary: {
    added: 0, changed: 1, removed: 0, samples: [{ sheet: 'Items', record: '10023', field: 'price', local: '6', cloud: '12' }]
  } }], '连接中断');
  assert.deepEqual(Batch.failedPaths(batch), ['B']);
  assert.match(Batch.format(batch), /10023.*price.*6 → 12/);
  assert.match(Batch.format(batch), /B.*连接中断/);
  assert.match(Batch.format(batch), /导出.*等待/);
});

test('下载范围列出筛选外选中项及自动导出动作', () => {
  const rows = [{ path: 'A' }, { path: 'B' }, { path: 'C' }];
  assert.deepEqual(Batch.describeScope(rows, new Set(['A', 'C']), 'Luban导出'), {
    count: 3, outside: 1, exportText: '全部同步后自动执行「Luban导出」'
  });
  assert.equal(Batch.describeScope(rows, new Set(['A']), '').exportText, '本批仅下载');
});

test('版本变化的跳过项只能重新核对，不能作为普通失败重试', () => {
  const batch = Batch.create('Game', [{ path: 'A' }, { path: 'B' }]);
  Batch.apply(batch, ['A', 'B'], [
    { path: 'A', skipped: true, error: '版本变化' },
    { path: 'B', error: '网络超时' }
  ]);
  assert.deepEqual(Batch.skippedPaths(batch), ['A']);
  assert.deepEqual(Batch.failedPaths(batch), ['B']);
  assert.equal(Batch.complete(batch), false);
});

test('单张表下载成功后立即变为已同步，不再可下载，其他表不受影响', () => {
  const rows = [
    { path: 'A', status: 'missing_local', direction: 'download', localExists: false, localMtime: null, cloudModifiedTime: 'T2', lastSyncedModifiedTime: null },
    { path: 'B', status: 'updated', direction: 'download', cloudModifiedTime: 'T3', lastSyncedModifiedTime: 'T1' }
  ];
  const row = Batch.markDownloaded(rows, 'A', 'NOW');
  assert.equal(row, rows[0]);
  assert.deepEqual(
    [row.status, row.direction, row.localExists, row.localMtime, row.lastSyncedModifiedTime],
    ['synced', null, true, 'NOW', 'T2']
  );
  assert.equal(rows[1].direction, 'download');
  assert.equal(Batch.markDownloaded(rows, '不存在'), null);
  assert.equal(Batch.markDownloaded(null, 'A'), null);
});
