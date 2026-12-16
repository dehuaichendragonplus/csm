// 上传镜像表时，源表整行变动（增 / 删 / 改名 / 移动）的确认文案
// 浏览器环境挂载到 window.RowChanges，Node 测试环境 require。
(function (root, factory) {
  if (typeof module === 'object' && module.exports) module.exports = factory();
  else root.RowChanges = factory();
})(typeof self !== 'undefined' ? self : this, function () {
  'use strict';

  const SHOWN = 10;

  function listText(items, count, fmt) {
    return items.slice(0, SHOWN).map(fmt).join('、') + (count > SHOWN ? ' 等' : '');
  }

  /** sources = 上传接口返回的 sources；返回逐行文案，没有行变动时为空数组 */
  function rowChangeLines(sources) {
    const lines = [];
    const at = x => `${x.key || '（空 key）'}（第 ${x.row} 行）`;
    for (const s of sources || []) {
      for (const t of s.sheets || []) {
        const c = t.structure;
        if (!c) continue;
        lines.push(`「${s.name || s.sourceId}」${t.title} 的整行变动：`);
        if (c.deletedCount) lines.push(`  · ⚠ 删除 ${c.deletedCount} 行（所有语言和备注一起删除）：${listText(c.deleted, c.deletedCount, at)}`);
        if (c.insertedCount) lines.push(`  · 新增 ${c.insertedCount} 行：${listText(c.inserted, c.insertedCount, at)}`);
        if (c.renamedCount) lines.push(`  · 改名 ${c.renamedCount} 行：${listText(c.renamed, c.renamedCount, x => `${x.from} → ${x.to}`)}`);
        if (c.moved) lines.push(`  · 调整顺序：移动 ${c.moved} 行`);
      }
    }
    return lines;
  }

  return { rowChangeLines };
});
