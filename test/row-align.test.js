const { test } = require('node:test');
const assert = require('node:assert');
const { rowIds, mergeTarget, pairRenames, rowOps } = require('../lib/row-align');

// 按 Sheets API 的语义执行行操作（move 的 dest 是移动前的坐标）
function applyOps(rows, ops) {
  const out = [...rows];
  for (const op of ops) {
    assert.ok(op.start < op.end, '区间不能为空');
    if (op.type === 'delete') out.splice(op.start, op.end - op.start);
    else if (op.type === 'insert') out.splice(op.start, 0, ...Array(op.end - op.start).fill(null));
    else {
      assert.ok(op.dest < op.start || op.dest > op.end, 'move 不能是原地移动');
      const seg = out.splice(op.start, op.end - op.start);
      out.splice(op.dest > op.start ? op.dest - seg.length : op.dest, 0, ...seg);
    }
  }
  return out;
}
const merge = (cloud, sheets) => mergeTarget(rowIds(cloud), sheets.map((keys, i) => ({ name: `S${i}`, ids: rowIds(keys) })));
const keysOf = ids => ids.map(id => id.split('\u0000')[0]);

test('rowIds：重复 key 按出现次序区分；空 key 行跟随前一个 key', () => {
  const ids = rowIds(['a', 'b', 'a', '', '']);
  assert.strictEqual(new Set(ids).size, 5);
  // 在前面插入别的行，不影响后面空行的身份
  const after = rowIds(['x', 'a', 'b', 'a', '', '']);
  assert.deepStrictEqual(after.slice(1), ids);
});

test('mergeTarget：所有表与云端一致 → null', () => {
  assert.strictEqual(merge(['a', 'b'], [['a', 'b'], ['a', 'b']]), null);
});

test('mergeTarget：只有一张表在中间新增 → 插到对应位置，并记录哪些表还没有', () => {
  const r = merge(['a', 'b'], [['a', 'n', 'b'], ['a', 'b']]);
  assert.deepStrictEqual(keysOf(r.target), ['a', 'n', 'b']);
  assert.deepStrictEqual(r.partialAdded.map(x => x.missingIn), [['S1']]);
  assert.deepStrictEqual(r.removed, []);
});

test('mergeTarget：两张表各自新增 → 都保留', () => {
  const r = merge(['a', 'b'], [['a', 'x', 'b'], ['a', 'b', 'y']]);
  assert.deepStrictEqual(keysOf(r.target), ['a', 'x', 'b', 'y']);
});

test('mergeTarget：所有表都删了才删；只有部分表删了则保留并报告', () => {
  const all = merge(['a', 'b', 'c'], [['a', 'c'], ['a', 'c']]);
  assert.deepStrictEqual(keysOf(all.target), ['a', 'c']);
  assert.deepStrictEqual(keysOf(all.removed), ['b']);
  const some = merge(['a', 'b', 'c'], [['a', 'c'], ['a', 'b', 'c']]);
  assert.deepStrictEqual(keysOf(some.target), ['a', 'b', 'c']);
  assert.deepStrictEqual(some.removed, []);
  assert.deepStrictEqual(some.partialDeleted.map(x => x.missingIn), [['S0']]);
});

test('mergeTarget：一张表调整顺序 → 按它的顺序；两张表顺序互相矛盾 → 报错', () => {
  assert.deepStrictEqual(keysOf(merge(['a', 'b', 'c'], [['c', 'a', 'b'], ['a', 'b', 'c']]).target), ['c', 'a', 'b']);
  assert.strictEqual(merge(['a', 'b', 'c'], [['c', 'a', 'b'], ['b', 'a', 'c']]).error, 'order_conflict');
});

test('pairRenames：同一位置内容相同的「删一行 + 加一行」视为改名；内容不同不算', () => {
  const cloud = rowIds(['a', 'old', 'c']);
  const target = rowIds(['a', 'new', 'c']);
  const pairs = pairRenames(cloud, target, () => true);
  assert.deepStrictEqual([...pairs], [[target[1], cloud[1]]]);
  assert.strictEqual(pairRenames(cloud, target, () => false).size, 0);
});

test('rowOps：单行移动只产生一次 move', () => {
  assert.deepStrictEqual(rowOps(5, [1, 2, 3, 4, 0]).map(o => o.type), ['move']);
  assert.deepStrictEqual(rowOps(5, [4, 0, 1, 2, 3]).map(o => o.type), ['move']);
  assert.deepStrictEqual(rowOps(3, [0, 1, 2]), []);
});

test('rowOps：随机增删移动 1000 次，执行后的行与目标完全一致', () => {
  let seed = 42;
  const rnd = n => { seed = (seed * 1103515245 + 12345) % 2147483648; return Math.floor(seed / 2147483648 * n); };
  for (let t = 0; t < 1000; t++) {
    const n = rnd(12);
    let want = Array.from({ length: n }, (_, i) => i).filter(() => rnd(4) > 0);
    for (let m = rnd(4); m > 0 && want.length; m--) { const [x] = want.splice(rnd(want.length), 1); want.splice(rnd(want.length + 1), 0, x); }
    for (let a = rnd(4); a > 0; a--) want.splice(rnd(want.length + 1), 0, null);
    assert.deepStrictEqual(applyOps(Array.from({ length: n }, (_, i) => i), rowOps(n, want)), want, `n=${n} want=${JSON.stringify(want)}`);
  }
});
