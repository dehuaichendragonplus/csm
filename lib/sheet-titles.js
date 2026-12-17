'use strict';
// xlsx 的工作表名最多 31 个字符，Google 表格没有这个限制：云端导出到本地时长表名会被截断。
// 上传时要把截断名对应回云端的完整表名，否则整表替换会把云端改成截断名，按格写入则会多建一张重复的工作表。
const XLSX_TITLE_MAX = 31;

/** 本地表名 → 云端完整表名，只含被截断的项；多张云端表截断后同名时无法判断对应关系，抛错（此时还没写入任何内容） */
function matchTruncatedTitles(localNames, cloudTitles) {
  const exact = new Set(cloudTitles);
  const out = new Map();
  for (const name of localNames) {
    if (name.length !== XLSX_TITLE_MAX || exact.has(name)) continue;
    const hits = cloudTitles.filter(t => t.length > XLSX_TITLE_MAX && t.slice(0, XLSX_TITLE_MAX) === name);
    if (hits.length > 1) {
      throw new Error(`云端工作表「${hits.join('」「')}」的前 ${XLSX_TITLE_MAX} 个字符相同，无法与本地工作表「${name}」对应，未上传。请先在云端改短表名并重新下载`);
    }
    if (hits.length) out.set(name, hits[0]);
  }
  return out;
}

/** 把读出的本地工作表名换成云端完整表名（不改原对象） */
function withFullTitles(localSheets, cloudTitles) {
  const full = matchTruncatedTitles(localSheets.map(s => s.name), cloudTitles);
  return localSheets.map(s => (full.has(s.name) ? { ...s, name: full.get(s.name) } : s));
}

module.exports = { XLSX_TITLE_MAX, matchTruncatedTitles, withFullTitles };
