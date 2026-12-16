// 差异预览 / 本地备份 / 操作历史 / 新版本提示。依赖 app.js 暴露的 window.CSM。
(function () {
  'use strict';

  const $ = id => document.getElementById(id);
  const CSM = () => window.CSM;
  const fmt = iso => (CSM() ? CSM().formatTime(iso) : iso);
  const fmtSize = n => (n == null ? '—' : n < 1024 ? `${n} B` : n < 1048576 ? `${(n / 1024).toFixed(1)} KB` : `${(n / 1048576).toFixed(2)} MB`);
  const el = (tag, cls, text) => {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text != null) e.textContent = text;
    return e;
  };
  function setMsg(node, text, kind) {
    node.textContent = text || '';
    node.className = `fl-msg${kind ? ` ${kind}` : ''}`;
  }

  // ======================= 差异预览（类似 Fork 的逐行对照） =======================
  const d = {
    modal: $('diff-modal'), title: $('diff-title'), path: $('diff-path'), meta: $('diff-meta'),
    metaSides: $('diff-meta-sides'), metaSummary: $('diff-meta-summary'),
    tree: $('diff-tree'), view: $('diff-view'), ruler: $('diff-ruler'), pos: $('diff-pos'),
    cellDetail: $('diff-cell-detail'),
    seg: $('diff-mode-seg'), swap: $('diff-swap'), onlyCols: $('diff-onlycols'), onlyColsWrap: $('diff-onlycols-wrap'), rowFilter: $('diff-row-filter'),
    prev: $('diff-prev'), next: $('diff-next'),
    find: $('diff-find'), record: $('diff-record'), findSubmit: $('diff-find-submit'),
    findClear: $('diff-find-clear'), findStatus: $('diff-find-status'),
    msg: $('diff-msg'), close: $('diff-close'), cancel: $('diff-cancel'), refresh: $('diff-refresh'),
    progress: $('diff-progress'), progressLabel: $('diff-progress-label'), progressPct: $('diff-progress-pct'),
    progressTrack: $('diff-progress-track'), progressFill: $('diff-progress-fill'),
    direction: $('diff-direction-status'), dl: $('diff-download'), dlHint: $('diff-download-hint'),
    ul: $('diff-upload'), ulHint: $('diff-upload-hint'), ulAction: $('diff-upload-action'), forceUl: $('diff-force-upload'),
    editTools: $('diff-edit-tools'), undo: $('diff-undo'),
    saveActions: $('diff-save-actions'), saveLocal: $('diff-save-local'), saveCloud: $('diff-save-cloud'),
    discard: $('diff-discard'), saveStatus: $('diff-save-status')
  };
  let diffState = null;
  const MODE_TITLE = {
    view: '差异预览',
    upload: '上传前确认差异',
    conflict: '解决冲突：云端和本地都改过',
    review: '确认同步方向：没有同步基准'
  };
  const needsDirectionChoice = mode => mode === 'conflict' || mode === 'review';
  function resolveDiffMode(path, mode) {
    const direction = CSM().tableRow(path)?.direction;
    return !needsDirectionChoice(mode) && needsDirectionChoice(direction) ? direction : mode;
  }
  const SIDE_NAME = { local: '本地', cloud: '云端' };
  const CONTEXT = 3;          // 改动前后保留的相同行数，其余折叠
  const MIN_FOLD = 4;         // 少于这么多行的相同段不折叠

  const PREF = { mode: 'csm.diff.mode', onlyCols: 'csm.diff.onlyCols', rowFilter: 'csm.diff.rowFilter' };
  const getPref = (k, def) => { try { const v = localStorage.getItem(k); return v == null ? def : v; } catch (_) { return def; } };
  const setPref = (k, v) => { try { localStorage.setItem(k, v); } catch (_) {} };
  const VALID_MODES = new Set(['matrix', 'cards', 'pivot', 'inspector']);
  const rawMode = getPref(PREF.mode, 'matrix');
  const rawRowFilter = getPref(PREF.rowFilter, 'diff');
  const prefs = {
    mode: VALID_MODES.has(rawMode) ? rawMode : 'matrix',
    onlyCols: getPref(PREF.onlyCols, '1') === '1',
    rowFilter: ['diff', 'context', 'all'].includes(rawRowFilter) ? rawRowFilter : 'diff'
  };

  const esc = s => String(s).replace(/[&<>"]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));
  const colLetter = c => { let s = ''; for (let n = c + 1; n > 0; n = Math.floor((n - 1) / 26)) s = String.fromCharCode(65 + ((n - 1) % 26)) + s; return s; };

  function finishDiff(result) {
    if (!diffState) return;
    const { resolve, opener } = diffState;
    diffState = null;
    setDiffProgress(null);
    if (d.cellDetail) { d.cellDetail.innerHTML = ''; d.cellDetail.classList.add('hidden'); }
    d.modal.classList.add('hidden');
    if (opener?.isConnected) opener.focus();
    resolve(result);
  }

  function openDiff(path, { mode = 'view' } = {}) {
    if (diffState) finishDiff(null);
    setDiffProgress(null);
    if (d.forceUl) d.forceUl.classList.add('hidden');
    mode = resolveDiffMode(path, mode);
    return new Promise(resolve => {
      diffState = { path, mode, data: null, resolve, opener: document.activeElement };
      d.title.textContent = MODE_TITLE[mode] || MODE_TITLE.view;
      d.path.textContent = path;
      d.modal.classList.remove('hidden');
      loadDiff();
      d.close.focus();
    });
  }

  let diffLoadingTimer = null;
  function showPlaceholder(text, { withSpinner = false } = {}) {
    if (diffLoadingTimer) { clearInterval(diffLoadingTimer); diffLoadingTimer = null; }
    d.tree.innerHTML = '';
    d.ruler.innerHTML = '';
    d.pos.textContent = '';
    d.view.innerHTML = '';
    const box = el('div', 'diff-loading');
    if (withSpinner) {
      box.appendChild(el('div', 'diff-spinner'));
    }
    const txt = el('div', 'diff-loading-text', text);
    box.appendChild(txt);
    d.view.appendChild(box);
    return txt;
  }

  async function loadDiff({ force = false } = {}) {
    const st = diffState;
    const token = Symbol('diff');
    st.token = token;
    st.data = null;
    st.stale = false;
    st.recordSheets = null;
    st.recordToken = null;
    st.models = new Map();   // 编辑模型（按工作表下标）
    st.undo = [];
    st.sel = null;
    d.record.value = '';
    d.findStatus.textContent = '';
    d.findClear.classList.add('hidden');
    if (d.metaSides) d.metaSides.innerHTML = '';
    if (d.metaSummary) d.metaSummary.innerHTML = '';
    const txtNode = showPlaceholder('正在比较表格差异…', { withSpinner: true });
    const startTime = Date.now();
    diffLoadingTimer = setInterval(() => {
      if (diffState !== st || st.token !== token) {
        clearInterval(diffLoadingTimer);
        diffLoadingTimer = null;
        return;
      }
      const sec = Math.floor((Date.now() - startTime) / 1000);
      if (sec >= 1) {
        txtNode.textContent = `正在从云端导出并逐单元格比较…（已用时 ${sec} 秒，首次比较大表需拉取）`;
      }
    }, 1000);
    setMsg(d.msg, '');
    updateButtons();
    try {
      const url = CSM().api(`/diff?path=${encodeURIComponent(st.path)}${force ? '&force=1' : ''}`);
      const resp = await fetch(url);
      const data = await resp.json().catch(() => ({}));
      if (diffLoadingTimer) { clearInterval(diffLoadingTimer); diffLoadingTimer = null; }
      if (diffState !== st || st.token !== token) return;
      if (!resp.ok) { showPlaceholder(resp.status === 401 ? '需要先完成 Google 授权' : `比较失败：${data.error || resp.status}`); return; }
      st.mode = resolveDiffMode(st.path, st.mode);
      d.title.textContent = MODE_TITLE[st.mode] || MODE_TITLE.view;
      st.newSide = incomingSide() || 'cloud';
      st.oldSide = st.newSide === 'cloud' ? 'local' : 'cloud';
      st.expanded = new Map();
      st.pivotCol = null;
      st.pivotExpanded = new Set();
      st.inspIdx = 0;
      st.inspShowAll = false;
      st.showSame = data.diff.identical;
      const first = data.diff.sheets.findIndex(s => s.status !== 'same');
      st.sheet = first >= 0 ? first : 0;
      st.data = data;
      renderAll();
      if (data.downloadVersion?.reviewed !== true) {
        setMsg(d.msg, '未取得可校验的下载版本，请重新比较。', 'error');
      }
    } catch (err) {
      if (diffLoadingTimer) { clearInterval(diffLoadingTimer); diffLoadingTimer = null; }
      if (diffState === st) {
        st.data = null;
        showPlaceholder(`比较失败：${err.message}`);
      }
    } finally {
      if (diffState === st) updateButtons();
    }
  }

  // 建议保留的一侧与差异视图的显示顺序独立。
  function incomingSide() {
    const st = diffState;
    if (st.mode === 'upload') return 'local';
    if (needsDirectionChoice(st.mode)) return null;
    const row = CSM().tableRow(st.path);
    return row && row.direction === 'upload' ? 'local' : 'cloud';
  }

  // ---------- 统计：按 Beyond Compare 的口径，不分方向 —— 差异行 / 仅本地有的行 / 仅云端有的行 ----------
  function sheetCounts(sheet) {
    const i = diffState.data?.diff.sheets.indexOf(sheet);
    const m = i >= 0 ? diffState.models?.get(i) : null;
    if (m) {
      const c = { mod: 0, lo: 0, co: 0 };
      for (const r of modelView(m).rows) { if (r.k === '~') c.mod++; else if (r.k === 'L') c.lo++; else if (r.k === 'C') c.co++; }
      return c.mod || c.lo || c.co || m.dirty.local || m.dirty.cloud ? c : null;
    }
    if (sheet.status === 'same') return null;
    if (sheet.status === 'local_only') return { mod: 0, lo: sheet.localRows, co: 0 };
    if (sheet.status === 'cloud_only') return { mod: 0, lo: 0, co: sheet.cloudRows };
    const s = sheet.stats;
    return { mod: s.modified, lo: s.localOnly, co: s.cloudOnly };
  }

  function renderAll() {
    renderMeta();
    syncToolbar();
    renderTree();
    renderSheet();
  }

  function renderMeta() {
    const { data, mode, oldSide, newSide } = diffState;
    const sideText = side => side === 'local'
      ? (data.local.exists ? `修改于 ${fmt(data.local.mtime)}${data.local.modifiedBy ? ` · ${data.local.modifiedBy}` : ''} · ${fmtSize(data.local.size)}` : '本地还没有这个文件')
      : `修改于 ${fmt(data.cloud.modifiedTime)}${data.cloud.changedVia ? `（源表「${data.cloud.changedVia.name || data.cloud.changedVia.id}」）` : ''}${data.cloud.modifiedBy ? ` · ${data.cloud.modifiedBy}` : ''}${data.cloud.name ? ` · ${data.cloud.name}` : ''}${data.cloud.sourceWarning ? ` · ⚠ ${data.cloud.sourceWarning}` : ''}`;
    if (d.metaSides) d.metaSides.innerHTML = '';
    if (d.metaSummary) d.metaSummary.innerHTML = '';
    const sides = el('div', 'dm-sides');
    const chip = (cls, side) => el('span', `dm-chip ${cls} ${side}`, SIDE_NAME[side]);
    sides.append(chip('old', oldSide), el('span', 'dm-text', sideText(oldSide)), el('span', 'dm-arrow', '⇄'), chip('new', newSide), el('span', 'dm-text', sideText(newSide)));
    const jumps = el('span', 'dm-jumps');
    const cloudJump = paneJumpControl('cloud', diffState);
    const localJump = paneJumpControl('local', diffState);
    if (cloudJump) jumps.appendChild(cloudJump);
    if (localJump) jumps.appendChild(localJump);
    if (jumps.childElementCount) sides.appendChild(jumps);
    (d.metaSides || d.meta).appendChild(sides);

    const diff = data.diff;
    const summary = d.metaSummary || el('div', 'dm-summary');
    summary.innerHTML = '';
    if (diff.identical) {
      summary.appendChild(el('span', 'diff-same', '✓ 两边内容完全一致（只是修改时间不同）。'));
      if ((!needsDirectionChoice(mode) || diff.identical) && data.local.exists) summary.append(' 可用底部的下载操作把状态记为已同步。');
    } else {
      const t = { mod: 0, lo: 0, co: 0 };
      let changed = 0;
      for (const s of diff.sheets) { const c = sheetCounts(s); if (!c) continue; changed++; t.mod += c.mod; t.lo += c.lo; t.co += c.co; }
      summary.append(`${changed} 个工作表有差异：`);
      if (t.mod) summary.appendChild(el('span', 'dm-n mod', `差异 ${t.mod} 行`));
      // 只在一侧有的行（Beyond Compare 叫「孤立行」）：不说新增 / 删除，那取决于往哪边同步
      if (t.lo) summary.appendChild(el('span', 'dm-n orph', `仅本地 ${t.lo} 行`));
      if (t.co) summary.appendChild(el('span', 'dm-n orph', `仅云端 ${t.co} 行`));
      const reordered = diff.sheets.filter(sheet => sheet.orderChanged).length;
      if (reordered) summary.appendChild(el('span', 'dm-n mod', `${reordered} 个工作表行序变化`));
      let colL = 0;
      let colC = 0;
      for (const s of diff.sheets) {
        if (!s.onlyCols) continue;
        colL += s.onlyCols.local.length;
        colC += s.onlyCols.cloud.length;
      }
      if (colL) summary.appendChild(el('span', 'dm-n orph', `仅本地 ${colL} 列`));
      if (colC) summary.appendChild(el('span', 'dm-n orph', `仅云端 ${colC} 列`));
    }
    if (!d.metaSummary) d.meta.appendChild(summary);
  }

  function syncToolbar() {
    for (const b of d.seg.querySelectorAll('button')) b.classList.toggle('on', b.dataset.v === prefs.mode);
    const isMatrix = prefs.mode === 'matrix';
    if (d.onlyColsWrap) d.onlyColsWrap.classList.toggle('hidden', !isMatrix);
    if (d.rowFilter) {
      d.rowFilter.classList.toggle('hidden', !isMatrix);
      for (const b of d.rowFilter.querySelectorAll('button')) b.classList.toggle('on', b.dataset.rf === prefs.rowFilter);
    }
    d.onlyCols.checked = prefs.onlyCols;
  }

  const activeSheets = st => st.recordSheets || st.data.diff.sheets;

  function setRecordResults(st, sheets) {
    if (sheets && !st.recordSheets) st.fullSheet = st.sheet;
    st.recordSheets = sheets;
    st.sheet = sheets ? 0 : st.fullSheet ?? st.sheet;
    st.expanded = new Map();
    d.findClear.classList.toggle('hidden', !sheets);
    renderTree();
    renderSheet();
  }

  d.find.addEventListener('submit', async e => {
    e.preventDefault();
    const st = diffState;
    const record = d.record.value.trim();
    if (!st?.data || !record) return;
    const token = Symbol('record');
    st.recordToken = token;
    d.findStatus.textContent = '查找中…';
    const params = new URLSearchParams({ path: st.path, record, snapshot: st.data.snapshot });
    try {
      const response = await fetch(CSM().api(`/diff?${params}`));
      const data = await response.json();
      if (diffState !== st || st.recordToken !== token) return;
      if (!response.ok) throw new Error(data.error || `HTTP ${response.status}`);
      const sheets = data.sheets;
      if (sheets.length) {
        setRecordResults(st, sheets);
        const count = sheets.reduce((n, sheet) => n + sheet.matches, 0);
        d.findStatus.textContent = `找到 ${count} 条记录 · ${sheets.length} 个工作表`;
      } else {
        if (st.recordSheets) setRecordResults(st, null);
        d.findStatus.textContent = '未找到此 ID';
      }
    } catch (err) {
      if (diffState === st && st.recordToken === token) d.findStatus.textContent = err.message;
    }
  });
  d.findClear.addEventListener('click', () => {
    const st = diffState;
    if (!st?.data) return;
    st.recordToken = null;
    d.record.value = '';
    d.findStatus.textContent = '';
    if (st.recordSheets) setRecordResults(st, null);
    d.record.focus();
  });

  // ---------- 左侧：工作表列表 ----------
  function renderTree() {
    const st = diffState;
    const sheets = activeSheets(st);
    d.tree.innerHTML = '';
    if (st.recordSheets) {
      d.tree.appendChild(el('div', 'dt-head', '匹配的工作表'));
      sheets.forEach((sheet, i) => {
        const item = el('div', `dt-item${i === st.sheet ? ' sel' : ''}`);
        item.append(el('span', 'dt-name', sheet.name), el('span', 'dt-cnt', `${sheet.matches} 条`));
        item.addEventListener('click', () => selectSheet(i));
        d.tree.appendChild(item);
      });
      return;
    }
    const changed = sheets.map((s, i) => [s, i]).filter(([s]) => s.status !== 'same');
    const same = sheets.map((s, i) => [s, i]).filter(([s]) => s.status === 'same');
    d.tree.appendChild(el('div', 'dt-head', changed.length ? `${changed.length} 个工作表有差异` : '工作表'));
    const item = (s, i) => {
      const c = sheetCounts(s);
      const it = el('div', `dt-item${i === st.sheet ? ' sel' : ''}${c ? '' : ' same'}`);
      let badge = ['=', 'same'];
      if (s.orderChanged) badge = ['↕', 'mod'];
      else if (c) badge = c.mod || (c.lo && c.co) ? ['≠', 'mod'] : ['◐', 'orph'];
      if (s.status === 'local_only' || s.status === 'cloud_only') it.title = `只在${SIDE_NAME[s.status === 'local_only' ? 'local' : 'cloud']}有这个工作表`;
      it.appendChild(el('span', `dt-badge ${badge[1]}`, badge[0]));
      it.appendChild(el('span', 'dt-name', s.name));
      const cnt = el('span', 'dt-cnt');
      if (c) {
        if (c.mod) cnt.appendChild(el('b', 'mod', `≠${c.mod}`));
        if (c.lo) cnt.appendChild(el('b', 'orph', `本${c.lo}`));
        if (c.co) cnt.appendChild(el('b', 'orph', `云${c.co}`));
        const m = diffState.models?.get(i);
        if (m && (m.dirty.local || m.dirty.cloud)) cnt.appendChild(el('b', 'ed', '✎'));
      } else cnt.textContent = `${s.localRows} 行`;
      it.appendChild(cnt);
      it.addEventListener('click', () => selectSheet(i));
      return it;
    };
    changed.forEach(([s, i]) => d.tree.appendChild(item(s, i)));
    if (!same.length) return;
    if (changed.length) {
      const t = el('button', 'dt-toggle', `${st.showSame ? '▾' : '▸'} 无差异的工作表（${same.length}）`);
      t.type = 'button';
      t.addEventListener('click', () => { st.showSame = !st.showSame; renderTree(); });
      d.tree.appendChild(t);
    }
    if (st.showSame || !changed.length) same.forEach(([s, i]) => d.tree.appendChild(item(s, i)));
  }

  function selectSheet(i, { jump } = {}) {
    const st = diffState;
    st.sheet = i;
    st.sel = null;
    st.pivotCol = null;
    st.pivotExpanded = new Set();
    st.inspIdx = 0;
    st.inspect = null;
    renderTree();
    renderSheet();
    if (jump === 'first') goTo(0);
    else if (jump === 'last') goTo(st.groups.length - 1);
  }

  // ---------- 编辑（类似 Beyond Compare：两侧都能改，选中范围「复制到另一侧」，两侧各自保存） ----------
  // 只有整表数据都在（视图未折叠、未截断）、两边都有的工作表能编辑；按业务 ID 查找的结果只读。
  // 模型 = { name, L: [行], C: [行], pairs: [{ l, c }], dirty: { local, cloud } }
  //   行 = { src: 原文件行号（1 起）| null（从另一侧复制来的新行）, v: [单元格], ed: Set(改过的列), add: 是否新插入 }
  //   L / C 按文件里的顺序；pairs 按差异视图的顺序，把两侧对应的行配成一对（只在一侧有的行另一侧为 null）
  const sideKey = side => (side === 'local' ? 'l' : 'c');
  const otherSide = side => (side === 'local' ? 'cloud' : 'local');
  const rowsOfSide = (m, side) => (side === 'local' ? m.L : m.C);

  function isEditable(sheet) {
    const st = diffState;
    return !!(sheet && sheet.view && sheet.view.full && !sheet.view.truncated && sheet.status === 'changed' && !st.recordSheets && !st.busy);
  }

  function modelOf(i) {
    const st = diffState;
    let m = st.models.get(i);
    if (m) return m;
    const sheet = st.data.diff.sheets[i];
    const mk = (src, v) => ({ src, v: [...(v || [])], orig: [...(v || [])], ed: new Set(), add: false });
    const L = [];
    const C = [];
    const pairs = [];
    for (const r of sheet.view.rows) {
      let l = null;
      let c = null;
      if (r.k === '=') { l = mk(r.l, r.v); c = mk(r.c, r.v); }
      else if (r.k === '~') { l = mk(r.l, r.lv); c = mk(r.c, r.cv); }
      else if (r.k === 'L') l = mk(r.l, r.v);
      else if (r.k === 'C') c = mk(r.c, r.v);
      else continue;
      if (l) L.push(l);
      if (c) C.push(c);
      pairs.push({ l, c });
    }
    // 按主键配对时视图顺序可能和文件顺序不同（行序变化），保存要按文件原顺序写回
    L.sort((a, b) => a.src - b.src);
    C.sort((a, b) => a.src - b.src);
    m = { name: sheet.name, L, C, pairs, origLen: { local: L.length, cloud: C.length }, dirty: { local: false, cloud: false } };
    st.models.set(i, m);
    return m;
  }

  // 与服务端 sameCell 一致：数字按值比较（1 与 1.0 相同），换行 \r\n / \r / \n 视为相同
  const normNl = s => (typeof s === 'string' && s.includes('\r') ? s.replace(/\r\n?/g, '\n') : s);
  function sameVal(a, b) {
    if (a === b) return true;
    if (a === '' || b === '') return false;
    if (normNl(a) === normNl(b)) return true;
    const x = Number(a);
    const y = Number(b);
    return Number.isFinite(x) && Number.isFinite(y) && Math.abs(x - y) <= 1e-9 * Math.max(1, Math.abs(x), Math.abs(y));
  }

  // 编辑模型 → 与服务端同格式的视图（行号按当前位置重排，差异列重新计算）
  function modelView(m) {
    const li = new Map(m.L.map((r, i) => [r, i + 1]));
    const ci = new Map(m.C.map((r, i) => [r, i + 1]));
    const filledL = new Set();
    const filledC = new Set();
    const rows = [];
    let cols = 0;
    m.pairs.forEach((p, x) => {
      const { l, c } = p;
      if (!l && !c) return;
      if (l) { cols = Math.max(cols, l.v.length); l.v.forEach((v, j) => { if (v !== '') filledL.add(j); }); }
      if (c) { cols = Math.max(cols, c.v.length); c.v.forEach((v, j) => { if (v !== '') filledC.add(j); }); }
      if (l && c) {
        const d = [];
        for (let j = 0, n = Math.max(l.v.length, c.v.length); j < n; j++) if (!sameVal(l.v[j] ?? '', c.v[j] ?? '')) d.push(j);
        rows.push({ k: d.length ? '~' : '=', p: x, l: li.get(l), c: ci.get(c), v: l.v, lv: l.v, cv: c.v, d, le: l, ce: c });
      } else if (l) rows.push({ k: 'L', p: x, l: li.get(l), v: l.v, le: l });
      else rows.push({ k: 'C', p: x, c: ci.get(c), v: c.v, ce: c });
    });
    const only = (a, b) => [...a].filter(j => !b.has(j)).sort((x, y) => x - y);
    return { full: true, truncated: false, cols, rows, onlyCols: { local: only(filledL, filledC), cloud: only(filledC, filledL) } };
  }

  // ---------- 视图行映射与过滤 ----------
  // t：ctx 两边相同 / mod 两边有差异 / del 只在 oldSide 有 / add 只在 newSide 有
  function orientedRows(vs) {
    const oldIsLocal = diffState.oldSide === 'local';
    const out = [];
    for (const r of vs.view.rows) {
      const lo = { n: r.l, v: r.lv ?? r.v, e: r.le };
      const co = { n: r.c, v: r.cv ?? r.v, e: r.ce };
      const O = oldIsLocal ? lo : co;
      const N = oldIsLocal ? co : lo;
      if (r.k === '=') out.push({ t: 'ctx', o: O.n, n: N.n, v: r.v, p: r.p, oe: O.e, ne: N.e, le: r.le, ce: r.ce });
      else if (r.k === '~') out.push({ t: 'mod', o: O.n, n: N.n, ov: O.v, nv: N.v, d: new Set(r.d), p: r.p, oe: O.e, ne: N.e, le: r.le, ce: r.ce });
      else if (diffState.recordSheets && !vs.alignedByKey) {
        const local = r.k === 'L';
        out.push({ t: 'ctx', o: oldIsLocal === local ? r.l ?? r.c : null, n: oldIsLocal !== local ? r.l ?? r.c : null, v: r.v });
      }
      else if (r.k === 'L') out.push(oldIsLocal ? { t: 'del', o: r.l, v: r.v, p: r.p, oe: r.le, le: r.le, ce: r.ce } : { t: 'add', n: r.l, v: r.v, p: r.p, ne: r.le, le: r.le, ce: r.ce });
      else if (r.k === 'C') out.push(oldIsLocal ? { t: 'add', n: r.c, v: r.v, p: r.p, ne: r.ce, le: r.le, ce: r.ce } : { t: 'del', o: r.c, v: r.v, p: r.p, oe: r.ce, le: r.le, ce: r.ce });
      else out.push({ t: 'gap', count: r.n, o: oldIsLocal ? r.l : r.c, n: oldIsLocal ? r.c : r.l, fixed: true });
    }
    return out;
  }

  const isEditedRow = r => !!(r.oe && (r.oe.ed.size || r.oe.add)) || !!(r.ne && (r.ne.ed.size || r.ne.add));

  function adoptedSideOfCell(r, c) {
    if (r.le?.ed?.has(c) || r.le?.add) return 'cloud';
    if (r.ce?.ed?.has(c) || r.ce?.add) return 'local';
    return null;
  }

  function stripHeaderRows(rows, sheet) {
    const metaRows = sheet.headerMeta?.metaRows;
    if (!metaRows || !metaRows.length) return rows;
    const set = new Set(metaRows);
    const out = rows.filter(r => !(r.t === 'ctx' && !isEditedRow(r) && ((r.o != null && set.has(r.o)) || (r.n != null && set.has(r.n)))));
    return out.length ? out : rows;
  }

  // 折叠远离改动的相同行（可点击展开）
  function foldRows(rows) {
    const st = diffState;
    if (prefs.rowFilter === 'all') return rows;
    if (prefs.rowFilter === 'diff') return rows.filter(r => r.t !== 'ctx' || isEditedRow(r));
    const expanded = st.expanded.get(st.sheet) || new Set();
    const out = [];
    let x = 0;
    while (x < rows.length) {
      if (rows[x].t !== 'ctx' || isEditedRow(rows[x])) { out.push(rows[x]); x++; continue; }
      let y = x;
      while (y < rows.length && rows[y].t === 'ctx' && !isEditedRow(rows[y])) y++;
      const keepHead = x === 0 ? 0 : CONTEXT;
      const keepTail = y === rows.length ? 0 : CONTEXT;
      const from = x + keepHead;
      const to = y - keepTail;
      if (to - from >= MIN_FOLD && !expanded.has(from)) {
        for (let k = x; k < from; k++) out.push(rows[k]);
        out.push({ t: 'gap', count: to - from, o: rows[from].o, n: rows[from].n, key: from });
        for (let k = to; k < y; k++) out.push(rows[k]);
      } else for (let k = x; k < y; k++) out.push(rows[k]);
      x = y;
    }
    return out;
  }

  function keyCol(header) { return header && /^##var$/i.test(String(header[0] || '').trim()) && header.length > 1 ? 1 : 0; }

  function labelColOf(sheet, kc) {
    const header = sheet.header || [];
    const cols = Array.from({ length: Math.max(1, sheet.view?.cols || header.length) }, (_, c) => c);
    const prefer = /^(name|title|key|adkey|scene|desc|descname|remark|comment|label)/i;
    for (const c of cols) {
      if (c === kc) continue;
      const h = String(header[c] || '').trim();
      if (h && !/^##/.test(h) && prefer.test(h)) return c;
    }
    for (const c of cols) {
      if (c === kc) continue;
      const h = String(header[c] || '').trim();
      if (h && !/^##/.test(h)) return c;
    }
    return null;
  }

  function visibleCols(sheet, rows) {
    const all = Array.from({ length: Math.max(1, sheet.view.cols) }, (_, c) => c);
    let cols = all;
    if (prefs.onlyCols) {
      const set = new Set();
      rows.forEach(r => {
        if (r.t === 'mod') r.d.forEach(c => set.add(c));
        if (r.oe?.ed.size) r.oe.ed.forEach(c => set.add(c));
        if (r.ne?.ed.size) r.ne.ed.forEach(c => set.add(c));
      });
      const only = sheet.onlyCols;
      if (only) [...only.local, ...only.cloud].forEach(c => { if (c < sheet.view.cols) set.add(c); });
      if (set.size) {
        const kc = keyCol(sheet.header);
        set.add(kc);
        const lc = labelColOf(sheet, kc);
        if (lc != null) set.add(lc);
        cols = all.filter(c => set.has(c));
      }
    }
    // Luban 表第 1 列（##var 标记列）在所有数据行都为空且无差异时自动隐藏，节省横向空间
    if (sheet.headerMeta?.isLuban && cols.includes(0) && cols.length > 1) {
      const only = sheet.onlyCols || { local: [], cloud: [] };
      const col0Used = only.local.includes(0) || only.cloud.includes(0) || rows.some(r => {
        if (r.t === 'gap') return false;
        if (r.t === 'mod' && r.d.has(0)) return true;
        if (r.oe?.ed?.has(0) || r.ne?.ed?.has(0)) return true;
        const val = r.t === 'mod' ? (r.ov?.[0] || r.nv?.[0]) : r.v?.[0];
        return String(val ?? '').trim() !== '';
      });
      if (!col0Used) cols = cols.filter(c => c !== 0);
    }
    return cols;
  }

  // 只在一侧有内容的列：按当前方向换算成「旧侧缺 / 新侧缺」
  function missingCols(sheet) {
    const only = sheet.onlyCols || { local: [], cloud: [] };
    const oldSide = diffState.oldSide;
    const newSide = oldSide === 'local' ? 'cloud' : 'local';
    return { old: new Set(only[newSide]), new: new Set(only[oldSide]) };
  }

  function colTypeOf(sheet, c) {
    const t = String(sheet.headerMeta?.types?.[c] ?? '').trim();
    return t && !/^##/.test(t) ? t : '';
  }

  function colDescOf(sheet, c) {
    const s = String(sheet.headerMeta?.descs?.[c] ?? '').trim();
    return s && !/^##/.test(s) ? s : '';
  }

  function colOnlySide(sheet, c) {
    const only = sheet.onlyCols || { local: [], cloud: [] };
    return only.local.includes(c) ? 'local' : only.cloud.includes(c) ? 'cloud' : '';
  }

  function headLabel(sheet, c) {
    const h = sheet.header && sheet.header[c];
    return h && !/^##/.test(h) ? `${colLetter(c)} · ${h}` : colLetter(c);
  }

  // 单元格文本：换行 / 制表符显示成可见符号（否则单行里看不出来）
  const WS_SIGN = { '\t': '⇥', ' ': '·', '\r': '␍' };
  const escWs = (s, re) => esc(s).replace(re, m => `<i class="ws">${WS_SIGN[m] || '↵'}</i>`);
  const escCell = s => escWs(s, /\r\n|\n|\r|\t/g);
  const escMark = s => escWs(s, /\r\n|\n|\r|\t| /g);

  // 单元格里只标出真正变了的字符（先去公共前后缀，中等长度再用字符级 LCS 精确分段）
  function markDiff(a, b) {
    let p = 0;
    while (p < a.length && p < b.length && a[p] === b[p]) p++;
    let s = 0;
    while (s < a.length - p && s < b.length - p && a[a.length - 1 - s] === b[b.length - 1 - s]) s++;
    const midA = a.slice(p, a.length - s);
    const midB = b.slice(p, b.length - s);
    if (!midA.length) return /^\s|\s$/.test(a) ? escMark(a) : escCell(a);
    const prefix = escCell(a.slice(0, p));
    const suffix = escCell(a.slice(a.length - s));
    if (!midB.length || midA.length * midB.length > 40000) {
      return `${prefix}<mark>${escMark(midA)}</mark>${suffix}`;
    }
    const m = midA.length;
    const n = midB.length;
    const dp = Array.from({ length: m + 1 }, () => new Uint16Array(n + 1));
    for (let i = m - 1; i >= 0; i--) {
      for (let j = n - 1; j >= 0; j--) {
        dp[i][j] = midA[i] === midB[j] ? dp[i + 1][j + 1] + 1 : Math.max(dp[i + 1][j], dp[i][j + 1]);
      }
    }
    const segs = [];
    let i = 0, j = 0;
    const pushSeg = (same, ch) => {
      if (segs.length && segs[segs.length - 1].same === same) segs[segs.length - 1].text += ch;
      else segs.push({ same, text: ch });
    };
    while (i < m && j < n) {
      if (midA[i] === midB[j]) { pushSeg(true, midA[i]); i++; j++; }
      else if (dp[i + 1][j] >= dp[i][j + 1]) { pushSeg(false, midA[i]); i++; }
      else { j++; }
    }
    while (i < m) { pushSeg(false, midA[i]); i++; }
    const midHtml = segs.map(seg => seg.same ? escCell(seg.text) : `<mark>${escMark(seg.text)}</mark>`).join('');
    return `${prefix}${midHtml}${suffix}`;
  }

  function fmtCellHtml(val, other, missing) {
    if (missing) return '（无此列）';
    const s = String(val ?? '');
    if (s === '') return '<span class="diff-detail-empty">（空）</span>';
    if (other !== null && other !== undefined && String(other) !== s) {
      return String(other) === '' ? `<mark>${escMark(s)}</mark>` : markDiff(s, String(other));
    }
    return escCell(s);
  }

  // 改动行分组：按改动类型（修改 / 新增 / 仅旧侧 / 已编辑）的连续段分组，用于上下跳转和右侧标尺
  function groupRows(rows) {
    let g = -1;
    let prevKind = '';
    for (const r of rows) {
      const kind = r.t === 'mod' || r.t === 'add' || r.t === 'del' ? r.t : (isEditedRow(r) ? 'ed' : '');
      if (kind && kind !== prevKind) g++;
      prevKind = kind;
      r.g = kind ? g : -1;
    }
    return g + 1;
  }

  function gapText(r) {
    if (activeSheets(diffState)[diffState.sheet]?.orderChanged) return `⋯ ${r.fixed ? '' : '展开 '}${r.count} 行相同内容`;
    const range = (a, n) => (a == null ? '' : n > 1 ? `${a}–${a + n - 1}` : `${a}`);
    return `⋯ ${r.fixed ? '' : '展开 '}${r.count} 行相同内容（${range(r.o, r.count)} / ${range(r.n, r.count)}）${r.fixed ? '：表太大，未加载' : ''}`;
  }

  function resolveButtonsHtml(act, p, col, activeSide, prefix = '用') {
    const st = diffState;
    const s1 = st.oldSide;
    const s2 = st.newSide;
    const cAttr = col != null ? ` data-c="${col}"` : '';
    const mkBtn = s => `<button type="button" class="diff-btn-sm${activeSide === s ? ' on' : ''}" data-act="${act}" data-p="${p}"${cAttr} data-side="${s}">${activeSide === s ? '✓ ' : ''}${prefix}${SIDE_NAME[s]}</button>`;
    return `${mkBtn(s1)}${mkBtn(s2)}`;
  }

  // ---------- 1. 内联单表矩阵 ----------
  function matrixHtml(sheet, rows, cols, miss, edit) {
    const st = diffState;
    const kc = keyCol(sheet.header);
    const stickyCol = cols[0] === kc ? kc : null;
    const oldName = SIDE_NAME[st.oldSide];
    const newName = SIDE_NAME[st.newSide];

    let th = '<th class="sticky-col-0">#</th>';
    cols.forEach(c => {
      const sticky = c === stickyCol ? ' sticky-col-1' : '';
      const type = colTypeOf(sheet, c);
      const desc = colDescOf(sheet, c);
      const onlySide = colOnlySide(sheet, c);
      const onlyTag = onlySide ? `<span class="dg-th-tag">仅${SIDE_NAME[onlySide]}列</span>` : '';
      th += `<th class="${sticky.trim()}" title="${esc(headLabel(sheet, c))}${desc ? `\n${esc(desc)}` : ''}">
        <div class="dg-th-top">
          <span class="dg-th-name">${esc(headLabel(sheet, c))}${onlyTag}</span>
          ${type ? `<span class="diff-type-pill">${esc(type)}</span>` : ''}
        </div>
        ${desc ? `<div class="dg-th-desc">${esc(desc)}</div>` : ''}
      </th>`;
    });

    const body = rows.map((r, x) => {
      const gAttr = r.g >= 0 ? ` data-g="${r.g}"` : '';
      if (r.t === 'gap') {
        return `<tr class="gap${r.fixed ? ' fixed' : ''}" data-x="${x}"><td class="sticky-col-0">⋯</td><td colspan="${cols.length}"><span class="gap-text">${gapText(r)}</span></td></tr>`;
      }
      const rowNo = r.o != null && r.n != null && r.o !== r.n ? `${r.o}/${r.n}` : (r.o ?? r.n ?? '');

      if (r.t === 'del' || r.t === 'add') {
        const isOld = r.t === 'del';
        const actualSide = isOld ? st.oldSide : st.newSide;
        const rowCls = isOld ? 'orphan-old' : 'orphan-new';
        const badgeCls = isOld ? 'diff-badge-old' : 'diff-badge-new';
        const sideMiss = isOld ? miss.old : miss.new;
        const tds = cols.map(c => {
          const sticky = c === stickyCol ? ' sticky-col-1' : '';
          if (sideMiss.has(c)) return `<td class="dg-plain empty${sticky}" data-c="${c}">（无此列）</td>`;
          const val = String(r.v?.[c] ?? '');
          return `<td class="dg-plain${val === '' ? ' empty' : ''}${sticky}" data-c="${c}" title="${esc(val)}">${val === '' ? '—' : escCell(val)}</td>`;
        }).join('');
        const hoverActions = edit && r.p != null
          ? `<div class="dg-row-actions">${resolveButtonsHtml('resolve-row', r.p, null, null)}</div>`
          : '';
        return `<tr class="orphan-row ${rowCls}"${gAttr} data-r="${x}">
          <td class="sticky-col-0">
            <div>${rowNo}</div>
            <span class="${badgeCls}">仅${SIDE_NAME[actualSide]}</span>
            ${hoverActions}
          </td>
          ${tds}
        </tr>`;
      }

      const editedRow = isEditedRow(r);
      const rowAdded = r.le?.add || r.ce?.add;
      const tds = cols.map(c => {
        const sticky = c === stickyCol ? ' sticky-col-1' : '';
        const adopted = adoptedSideOfCell(r, c);
        const isDiff = r.t === 'mod' && r.d.has(c);

        if (!isDiff && !adopted) {
          const val = String((r.t === 'mod' ? r.ov : r.v)?.[c] ?? '');
          return `<td class="dg-plain${val === '' ? ' empty' : ''}${sticky}" data-c="${c}" title="${esc(val)}">${val === '' ? '—' : escCell(val)}</td>`;
        }

        const hoverActions = edit && r.p != null
          ? `<div class="dg-cell-actions">${resolveButtonsHtml('resolve-cell', r.p, c, adopted)}</div>`
          : '';

        if (!isDiff && adopted) {
          const val = r.v?.[c] ?? '';
          return `<td class="dg-cell-diff has-ed${sticky}" data-c="${c}">
            <div class="dg-cell-stack">
              <div class="dg-line ed-adopted">
                <span class="dg-line-val" title="${esc(val)}">${fmtCellHtml(val, null, false)}</span>
                <span class="dg-line-side">✓ 已用${SIDE_NAME[adopted]}</span>
              </div>
            </div>
            ${hoverActions}
          </td>`;
        }

        const ov = miss.old.has(c) ? null : String(r.ov?.[c] ?? '');
        const nv = miss.new.has(c) ? null : String(r.nv?.[c] ?? '');
        return `<td class="dg-cell-diff${adopted ? ' has-ed' : ''}${sticky}" data-c="${c}">
          <div class="dg-cell-stack">
            <div class="dg-line ${miss.old.has(c) ? 'nocol' : 'old'}">
              <span class="dg-line-val">${fmtCellHtml(ov, nv, miss.old.has(c))}</span>
              <span class="dg-line-side">${oldName}</span>
            </div>
            <div class="dg-line ${miss.new.has(c) ? 'nocol' : 'new'}">
              <span class="dg-line-val">${fmtCellHtml(nv, ov, miss.new.has(c))}</span>
              <span class="dg-line-side">${newName}</span>
            </div>
          </div>
          ${hoverActions}
        </td>`;
      }).join('');

      const adoptedRowSide = r.le?.add ? 'cloud' : r.ce?.add ? 'local' : null;
      return `<tr class="${rowAdded ? 'ed-row' : r.t === 'ctx' && !editedRow ? 'ctx-row' : ''}"${gAttr} data-r="${x}">
        <td class="sticky-col-0">
          <div>${rowNo}</div>
          ${adoptedRowSide ? `<span class="diff-badge-ed">✓ ${SIDE_NAME[adoptedRowSide]}</span>` : ''}
        </td>
        ${tds}
      </tr>`;
    }).join('');

    return `<div class="diff-matrix-wrap" data-scroll-key="matrix"><table class="dg-matrix"><thead><tr>${th}</tr></thead><tbody>${body || `<tr><td colspan="${cols.length + 1}" class="dg-empty-note">${sheet.orderChanged ? '已有记录的行序发生变化，但单元格内容无差异；可点击上方「全部行」查看完整表。' : '当前工作表没有可显示的差异行（可点击上方「全部行」查看原表）。'}</td></tr>`}</tbody></table></div>`;
  }

  // ---------- 2. 策划变更卡片 ----------
  function cardsHtml(sheet, dataRows, allCols, miss, edit) {
    const st = diffState;
    const rows = st.recordSheets ? dataRows : dataRows.filter(r => r.t !== 'ctx' || isEditedRow(r));
    if (!rows.length) {
      return '<div class="diff-loading">当前工作表没有差异记录。</div>';
    }
    const kc = keyCol(sheet.header);
    const lc = labelColOf(sheet, kc);
    const keyTitle = String(sheet.header?.[kc] || colLetter(kc)).replace(/^##/, '');
    const oldName = SIDE_NAME[st.oldSide];
    const newName = SIDE_NAME[st.newSide];

    const cards = rows.map(r => {
      const gAttr = r.g >= 0 ? ` data-g="${r.g}"` : '';
      const baseVals = r.t === 'mod' ? (r.nv || r.ov) : r.v;
      const keyVal = String(baseVals?.[kc] ?? '');
      const lblVal = lc != null ? String(baseVals?.[lc] ?? '') : '';
      const rowNo = r.o != null && r.n != null && r.o !== r.n ? `左 #${r.o} / 右 #${r.n}` : `第 ${r.o ?? r.n ?? '?'} 行`;

      if (r.t === 'del' || r.t === 'add') {
        const isOld = r.t === 'del';
        const actualSide = isOld ? st.oldSide : st.newSide;
        const sideMiss = isOld ? miss.old : miss.new;
        const grid = allCols.filter(c => !sideMiss.has(c) && String(r.v?.[c] ?? '') !== '').map(c => {
          const desc = colDescOf(sheet, c);
          return `<div class="dc-orphan-item">
            <div class="dc-orphan-k" title="${esc(desc || headLabel(sheet, c))}">${esc(desc ? `${desc} (${headLabel(sheet, c)})` : headLabel(sheet, c))}</div>
            <div class="dc-orphan-v">${escCell(String(r.v?.[c] ?? ''))}</div>
          </div>`;
        }).join('');
        const actions = edit && r.p != null ? `<div class="dc-actions">${resolveButtonsHtml('resolve-row', r.p, null, null)}</div>` : '';
        return `<article class="dc-card"${gAttr}>
          <div class="dc-head ${isOld ? 'old' : 'new'}">
            <div class="dc-title">
              <span class="dc-id">${esc(keyTitle)} = ${esc(keyVal || rowNo)}</span>
              ${lblVal ? `<span class="dc-label">${esc(lblVal)}</span>` : ''}
              <span class="${isOld ? 'diff-badge-old' : 'diff-badge-new'}">仅${SIDE_NAME[actualSide]}（${esc(rowNo)}）</span>
            </div>
            ${actions}
          </div>
          <div class="dc-orphan-grid">${grid || '<span class="diff-detail-empty">（整行为空）</span>'}</div>
        </article>`;
      }

      const changedCols = allCols.filter(c => (r.t === 'mod' && r.d.has(c)) || r.le?.ed?.has(c) || r.ce?.ed?.has(c));
      const adoptedRow = r.le?.add ? 'cloud' : r.ce?.add ? 'local' : null;
      const fields = changedCols.map(c => {
        const type = colTypeOf(sheet, c);
        const desc = colDescOf(sheet, c);
        const adopted = adoptedSideOfCell(r, c);
        const isDiff = r.t === 'mod' && r.d.has(c);
        const ov = miss.old.has(c) ? null : String((isDiff ? r.ov : r.v)?.[c] ?? '');
        const nv = miss.new.has(c) ? null : String((isDiff ? r.nv : r.v)?.[c] ?? '');
        const actions = edit && r.p != null ? `<div class="dc-actions">${resolveButtonsHtml('resolve-cell', r.p, c, adopted)}</div>` : '';

        return `<div class="dc-field${adopted ? ' ed' : ''}">
          <div class="dc-fmeta">
            <div class="dc-fname"><span>${esc(headLabel(sheet, c))}</span>${type ? `<span class="diff-type-pill">${esc(type)}</span>` : ''}${adopted ? `<span class="diff-badge-ed">✓ 已用${SIDE_NAME[adopted]}</span>` : ''}</div>
            ${desc ? `<div class="dc-fdesc">${esc(desc)}</div>` : ''}
          </div>
          <div class="dc-vbox ${miss.old.has(c) ? 'nocol' : (adopted && !isDiff ? 'ed' : 'old')}">
            <div class="dc-vbox-side">${oldName}</div>
            <div>${fmtCellHtml(ov, isDiff ? nv : null, miss.old.has(c))}</div>
          </div>
          <div class="dc-vbox ${miss.new.has(c) ? 'nocol' : (adopted && !isDiff ? 'ed' : 'new')}">
            <div class="dc-vbox-side">${newName}</div>
            <div>${fmtCellHtml(nv, isDiff ? ov : null, miss.new.has(c))}</div>
          </div>
          ${actions || '<span></span>'}
        </div>`;
      }).join('');

      const rowActions = edit && r.p != null ? `<div class="dc-actions">${resolveButtonsHtml('resolve-row', r.p, null, adoptedRow, '整条用')}</div>` : '';
      return `<article class="dc-card"${gAttr}>
        <div class="dc-head${adoptedRow || (!changedCols.length && isEditedRow(r)) ? ' ed' : ''}">
          <div class="dc-title">
            <span class="dc-id">${esc(keyTitle)} = ${esc(keyVal || rowNo)}</span>
            ${lblVal ? `<span class="dc-label">${esc(lblVal)}</span>` : ''}
            <span class="dc-sub">${esc(rowNo)}</span>
            ${changedCols.length ? `<span class="diff-badge-mod">${changedCols.length} 个字段</span>` : `<span class="diff-badge-ed">✓ 已编辑</span>`}
          </div>
          ${rowActions}
        </div>
        <div>${fields || '<div class="dc-field"><span class="diff-detail-empty">此行已处理完毕</span></div>'}</div>
      </article>`;
    }).join('');

    return `<div class="diff-cards-scroll" data-scroll-key="cards">${cards}</div>`;
  }

  // ---------- 3. 批改规律聚合 ----------
  function pivotHtml(sheet, dataRows, allCols, miss, edit) {
    const st = diffState;
    const kc = keyCol(sheet.header);
    const lc = labelColOf(sheet, kc);
    const oldIsLocal = st.oldSide === 'local';
    const colCounts = new Map();
    const clusters = new Map();
    const orphans = [];

    for (const r of dataRows) {
      if (r.t === 'del' || r.t === 'add') { orphans.push(r); continue; }
      if (r.t !== 'mod' && !isEditedRow(r)) continue;
      const origO = r.oe?.orig;
      const origN = r.ne?.orig;
      const ov = origO && origO.length ? origO : (r.ov || r.v || []);
      const nv = origN && origN.length ? origN : (r.nv || r.v || []);
      const changedCols = allCols.filter(c => (r.d && r.d.has(c)) || r.oe?.ed?.has(c) || r.ne?.ed?.has(c) || !sameVal(ov[c] ?? '', nv[c] ?? ''));
      if (!changedCols.length) continue;

      changedCols.forEach(c => colCounts.set(c, (colCounts.get(c) || 0) + 1));
      if (st.pivotCol != null && !changedCols.includes(st.pivotCol)) continue;

      const sig = changedCols.map(c => `${c}:${miss.old.has(c) ? '∅' : (ov[c] ?? '')}→${miss.new.has(c) ? '∅' : (nv[c] ?? '')}`).join('\u0001');
      if (!clusters.has(sig)) {
        clusters.set(sig, {
          sig,
          changes: changedCols.map(c => ({ c, ov: miss.old.has(c) ? null : String(ov[c] ?? ''), nv: miss.new.has(c) ? null : String(nv[c] ?? '') })),
          rows: []
        });
      }
      clusters.get(sig).rows.push(r);
    }

    const sorted = [...clusters.values()].sort((a, b) => b.rows.length - a.rows.length);
    st.pivotClusters = sorted;

    const pills = [...colCounts.entries()].map(([c, cnt]) => {
      const on = st.pivotCol === c;
      return `<button type="button" class="dp-col-pill${on ? ' on' : ''}" data-act="pivot-col" data-col="${c}">${esc(headLabel(sheet, c))} · ${cnt}行</button>`;
    }).join('');

    const clusterHtml = sorted.map((cl, idx) => {
      const isBatch = cl.rows.length > 1;
      const expanded = st.pivotExpanded.has(cl.sig);
      const ids = cl.rows.map(r => String((r.ov || r.v)?.[kc] || `#${r.o ?? r.n ?? '?'}`));
      const idSummary = ids.length <= 6 ? ids.join(', ') : `${ids.slice(0, 4).join(', ')} … 共 ${ids.length} 条 (${ids[0]}–${ids[ids.length - 1]})`;
      const allCloud = cl.rows.every(r => cl.changes.every(ch => adoptedSideOfCell(r, ch.c) === 'cloud'));
      const allLocal = cl.rows.every(r => cl.changes.every(ch => adoptedSideOfCell(r, ch.c) === 'local'));
      const doneSide = allCloud ? 'cloud' : allLocal ? 'local' : null;

      const rules = cl.changes.map(ch => {
        const desc = colDescOf(sheet, ch.c);
        return `<div class="dp-rule">
          <div>
            <span class="dg-th-name">${esc(headLabel(sheet, ch.c))}</span>
            ${desc ? `<span class="dc-sub" style="margin-left:8px">${esc(desc)}</span>` : ''}
          </div>
          <div class="dp-rule-vals">
            <span class="dp-val-chip old" title="${esc(ch.ov ?? '')}">${fmtCellHtml(ch.ov, ch.nv, ch.ov == null)}</span>
            <span>→</span>
            <span class="dp-val-chip new" title="${esc(ch.nv ?? '')}">${fmtCellHtml(ch.nv, ch.ov, ch.nv == null)}</span>
          </div>
        </div>`;
      }).join('');

      const members = expanded ? `<div class="dp-members">${cl.rows.map(r => {
        const vals = r.ov || r.v || [];
        const idTxt = String(vals[kc] || `行 ${r.o ?? r.n ?? '?'}`);
        const lblTxt = lc != null ? String(vals[lc] ?? '') : '';
        return `<div class="dp-member"><strong>${esc(idTxt)}</strong><span class="dc-sub">${esc(lblTxt)}</span></div>`;
      }).join('')}</div>` : '';

      const actions = [];
      if (isBatch) actions.push(`<button type="button" class="diff-btn-sm" data-act="pivot-toggle" data-idx="${idx}">${expanded ? '收起明细' : `展开 ${cl.rows.length} 行明细`}</button>`);
      if (edit) {
        const s1 = st.oldSide;
        const s2 = st.newSide;
        actions.push(`<button type="button" class="diff-btn-sm${doneSide === s1 ? ' on' : ''}" data-act="pivot-resolve" data-idx="${idx}" data-side="${s1}">${doneSide === s1 ? '✓ ' : ''}整组用${SIDE_NAME[s1]} (${cl.rows.length})</button>`);
        actions.push(`<button type="button" class="diff-btn-sm${doneSide === s2 ? ' on' : ' primary'}" data-act="pivot-resolve" data-idx="${idx}" data-side="${s2}">${doneSide === s2 ? '✓ ' : ''}整组用${SIDE_NAME[s2]} (${cl.rows.length})</button>`);
      }

      return `<article class="dp-cluster">
        <div class="dp-cluster-head">
          <div class="dp-cluster-meta">
            <span class="dp-cluster-tag${doneSide ? ' done' : isBatch ? '' : ' single'}">${doneSide ? `✓ 已整组用${SIDE_NAME[doneSide]} (${cl.rows.length}行)` : isBatch ? `批量模式 #${idx + 1} · 影响 ${cl.rows.length} 行` : '单行独立改动'}</span>
            <span class="dp-cluster-ids">ID: ${esc(idSummary)}</span>
          </div>
          <div class="dc-actions">${actions.join('')}</div>
        </div>
        <div class="dp-rule-list">${rules}</div>
        ${members}
      </article>`;
    }).join('');

    const orphanBox = orphans.length && st.pivotCol == null ? `<article class="dp-cluster">
      <div class="dp-cluster-head"><strong>整行仅一侧存在（${orphans.length} 行）</strong></div>
      <div class="dp-members" style="border-top:0;padding-top:0">${orphans.map(r => {
        const isOld = r.t === 'del';
        const actualSide = isOld ? st.oldSide : st.newSide;
        const idTxt = String(r.v?.[kc] || `行 ${r.o ?? r.n ?? '?'}`);
        const lblTxt = lc != null ? String(r.v?.[lc] ?? '') : '';
        return `<div class="dp-member">
          <span><strong>${esc(idTxt)}</strong> <span class="dc-sub">${esc(lblTxt)}</span></span>
          <span class="${isOld ? 'diff-badge-old' : 'diff-badge-new'}">仅${SIDE_NAME[actualSide]}</span>
        </div>`;
      }).join('')}</div>
    </article>` : '';

    return `<div class="diff-pivot-scroll" data-scroll-key="pivot">
      <div class="dp-filter-card">
        <div class="dp-filter-head">
          <span>按变动字段筛选（点击聚焦同类批量修改）</span>
          ${st.pivotCol != null ? '<button type="button" class="diff-btn-sm" data-act="pivot-col" data-col="">清除列筛选</button>' : ''}
        </div>
        <div class="dp-pills">${pills || '<span class="diff-detail-empty">当前无字段修改</span>'}</div>
      </div>
      ${clusterHtml || '<div class="diff-loading">当前筛选条件下没有匹配的修改规律</div>'}
      ${orphanBox}
    </div>`;
  }

  // ---------- 4. 主从字段检查器 ----------
  function inspectorHtml(sheet, dataRows, allCols, miss, edit) {
    const st = diffState;
    const rows = st.recordSheets ? dataRows : dataRows.filter(r => r.t !== 'ctx' || isEditedRow(r));
    if (!rows.length) {
      return '<div class="diff-loading">当前工作表没有可检查的差异行。</div>';
    }
    if (st.inspIdx == null || st.inspIdx < 0 || st.inspIdx >= rows.length) st.inspIdx = 0;
    const r = rows[st.inspIdx];
    const kc = keyCol(sheet.header);
    const lc = labelColOf(sheet, kc);
    const keyTitle = String(sheet.header?.[kc] || colLetter(kc)).replace(/^##/, '');
    const oldName = SIDE_NAME[st.oldSide];
    const newName = SIDE_NAME[st.newSide];

    const listRows = rows.map((row, idx) => {
      const sel = idx === st.inspIdx;
      const baseVals = row.t === 'mod' ? (row.nv || row.ov) : row.v;
      const idTxt = String(baseVals?.[kc] || '—');
      const lblTxt = lc != null ? String(baseVals?.[lc] ?? '') : '';
      const rowNo = row.o ?? row.n ?? '?';
      let badge = '';
      if (row.t === 'del' || row.t === 'add') {
        const isOld = row.t === 'del';
        badge = `<span class="${isOld ? 'diff-badge-old' : 'diff-badge-new'}">仅${SIDE_NAME[isOld ? st.oldSide : st.newSide]}</span>`;
      } else if (row.t === 'mod') {
        badge = `<span class="diff-badge-mod">${row.d.size} 列变</span>`;
      } else {
        badge = '<span class="diff-badge-ed">✓ 已改</span>';
      }
      return `<tr class="${sel ? 'sel' : ''}" data-act="insp-select" data-idx="${idx}">
        <td style="font-family:var(--font-mono);color:var(--text-tertiary)">${rowNo}</td>
        <td class="di-id">${esc(idTxt)}</td>
        <td class="di-lbl" title="${esc(lblTxt)}">${esc(lblTxt)}</td>
        <td style="text-align:right">${badge}</td>
      </tr>`;
    }).join('');

    const curVals = r.t === 'mod' ? (r.nv || r.ov) : r.v;
    const curId = String(curVals?.[kc] || `第 ${r.o ?? r.n ?? '?'} 行`);
    const fields = st.inspShowAll
      ? allCols
      : allCols.filter(c => r.t === 'del' || r.t === 'add' || (r.t === 'mod' && r.d.has(c)) || r.le?.ed?.has(c) || r.ce?.ed?.has(c));

    const fieldCards = fields.map(c => {
      const type = colTypeOf(sheet, c);
      const desc = colDescOf(sheet, c);
      const adopted = adoptedSideOfCell(r, c);
      const isDiff = r.t === 'mod' && r.d.has(c);
      const isOrph = r.t === 'del' || r.t === 'add';

      let ov = null;
      let nv = null;
      let oMiss = false;
      let nMiss = false;
      if (r.t === 'del') { ov = miss.old.has(c) ? null : String(r.v?.[c] ?? ''); oMiss = miss.old.has(c); nMiss = true; }
      else if (r.t === 'add') { nv = miss.new.has(c) ? null : String(r.v?.[c] ?? ''); oMiss = true; nMiss = miss.new.has(c); }
      else if (r.t === 'mod') {
        oMiss = miss.old.has(c);
        nMiss = miss.new.has(c);
        ov = oMiss ? null : String(r.ov?.[c] ?? '');
        nv = nMiss ? null : String(r.nv?.[c] ?? '');
      } else {
        oMiss = miss.old.has(c);
        nMiss = miss.new.has(c);
        ov = oMiss ? null : String(r.v?.[c] ?? '');
        nv = nMiss ? null : String(r.v?.[c] ?? '');
      }

      const actions = edit && r.p != null && (isDiff || adopted)
        ? `<div class="dc-actions">${resolveButtonsHtml('resolve-cell', r.p, c, adopted)}</div>`
        : '';

      return `<div class="di-field-card${adopted ? ' ed' : !isDiff && !isOrph ? ' dim' : ''}">
        <div class="di-field-top">
          <div>
            <div class="dc-fname"><span>${esc(headLabel(sheet, c))}</span>${type ? `<span class="diff-type-pill">${esc(type)}</span>` : ''}${adopted ? `<span class="diff-badge-ed">✓ 已用${SIDE_NAME[adopted]}</span>` : ''}</div>
            ${desc ? `<div class="dc-fdesc">${esc(desc)}</div>` : ''}
          </div>
          ${actions}
        </div>
        <div class="di-field-vals">
          <div class="dc-vbox ${oMiss ? 'nocol' : isDiff || r.t === 'del' ? 'old' : adopted ? 'ed' : 'plain'}">
            <div class="dc-vbox-side">${oldName}</div>
            <div>${oMiss ? '（无此列或无此行）' : fmtCellHtml(ov, isDiff ? nv : null, false)}</div>
          </div>
          <div class="dc-vbox ${nMiss ? 'nocol' : isDiff || r.t === 'add' ? 'new' : adopted ? 'ed' : 'plain'}">
            <div class="dc-vbox-side">${newName}</div>
            <div>${nMiss ? '（无此列或无此行）' : fmtCellHtml(nv, isDiff ? ov : null, false)}</div>
          </div>
        </div>
      </div>`;
    }).join('');

    const rowActions = edit && r.p != null
      ? `<div class="dc-actions">${resolveButtonsHtml('resolve-row', r.p, null, r.le?.add ? 'cloud' : r.ce?.add ? 'local' : null, r.t === 'del' || r.t === 'add' ? '用' : '整条用')}</div>`
      : '';

    return `<div class="diff-insp-wrap">
      <div class="diff-insp-list" data-scroll-key="insp-list">
        <table class="di-table">
          <thead><tr><th>#</th><th>${esc(headLabel(sheet, kc))}</th><th>标识</th><th style="text-align:right">差异</th></tr></thead>
          <tbody>${listRows}</tbody>
        </table>
      </div>
      <div class="diff-insp-detail" data-scroll-key="insp-detail">
        <div class="di-detail-head">
          <div class="di-detail-nav">
            <strong>${esc(keyTitle)} = ${esc(curId)}</strong>
            <span class="dc-sub">(${st.inspIdx + 1} / ${rows.length})</span>
            <button type="button" class="diff-btn-sm" data-act="insp-step" data-idx="${st.inspIdx - 1}" ${st.inspIdx <= 0 ? 'disabled' : ''}>↑ 上一条</button>
            <button type="button" class="diff-btn-sm" data-act="insp-step" data-idx="${st.inspIdx + 1}" ${st.inspIdx >= rows.length - 1 ? 'disabled' : ''}>↓ 下一条</button>
          </div>
          <div class="dc-actions">
            ${rowActions}
            <label style="display:inline-flex;align-items:center;gap:4px;font-size:12px;cursor:pointer"><input id="diff-insp-all" type="checkbox"${st.inspShowAll ? ' checked' : ''}> 显示未改动字段</label>
          </div>
        </div>
        ${fieldCards || '<div class="diff-detail-empty">此行已处理完毕，可勾选「显示未改动字段」查看全字段</div>'}
      </div>
    </div>`;
  }

  function paneJumpControl(actualSide, st) {
    if (actualSide === 'local') {
      const btn = el('button', 'diff-pane-jump');
      btn.type = 'button';
      const exists = st.data?.local?.exists !== false;
      btn.title = exists ? '在访达中显示本地文件' : '本地还没有该文件，点击打开所在目录';
      const icon = el('span', 'diff-pane-jump-icon');
      icon.innerHTML = window.CSMIcons?.folder || '📁';
      btn.append(icon, el('span', null, exists ? '在访达中显示' : '打开所在目录'));
      btn.addEventListener('click', async () => {
        const res = await CSM().revealLocal(st.path);
        if (!res) setMsg(d.msg, '打开本地位置失败，请查看底部日志。', 'error');
        else if (!res.exact) setMsg(d.msg, `本地还没有 ${st.path}，已打开所在目录`);
      });
      return btn;
    }
    const spreadsheetId = st.data?.cloud?.spreadsheetId || CSM().tableRow(st.path)?.spreadsheetId;
    if (!spreadsheetId) return null;
    const link = el('a', 'diff-pane-jump');
    link.href = `https://docs.google.com/spreadsheets/d/${encodeURIComponent(spreadsheetId)}/edit`;
    link.target = '_blank';
    link.rel = 'noopener noreferrer';
    link.title = '在新标签页打开云端 Google 表格';
    const icon = el('span', 'diff-pane-jump-icon');
    icon.innerHTML = window.CSMIcons?.external || '↗';
    link.append(icon, el('span', null, '打开云端表'));
    return link;
  }

  let panes = [];
  let lastViewCtx = '';
  function renderSheet({ resetDetailScroll = false, scrollSelectedIntoView = false } = {}) {
    const st = diffState;
    const sheet = activeSheets(st)[st.sheet];
    const ctx = `${prefs.mode}:${st.sheet}:${st.recordSheets ? 'rec' : 'full'}`;
    const savedScroll = new Map();
    if (ctx === lastViewCtx) {
      d.view.querySelectorAll('[data-scroll-key]').forEach(n => savedScroll.set(n.dataset.scrollKey, { top: n.scrollTop, left: n.scrollLeft }));
    }
    lastViewCtx = ctx;

    d.view.innerHTML = '';
    d.ruler.innerHTML = '';
    st.groups = [];
    st.cur = -1;
    panes = [];
    if (!sheet || !sheet.view) {
      d.ruler.classList.add('hidden');
      const box = el('div', 'diff-loading');
      if (st.data.diff.identical) box.appendChild(el('div', 'diff-same-big', '✓ 两边内容完全一致'));
      box.appendChild(el('div', null, sheet ? `工作表「${sheet.name}」两边一致 · ${sheet.localRows} 行` : '没有工作表'));
      d.view.appendChild(box);
      if (d.cellDetail) { d.cellDetail.innerHTML = ''; d.cellDetail.classList.add('hidden'); }
      updatePos();
      return;
    }

    const edit = isEditable(sheet);
    const view = edit ? modelView(modelOf(st.sheet)) : sheet.view;
    const vs = { ...sheet, view, onlyCols: view.onlyCols || sheet.onlyCols };
    st.editing = edit;
    const oriented = stripHeaderRows(orientedRows(vs), vs);
    const allCols = Array.from({ length: Math.max(1, vs.view.cols) }, (_, c) => c);
    const miss = missingCols(vs);

    let rows = oriented;
    let cols = allCols;
    if (prefs.mode === 'matrix') {
      rows = st.recordSheets ? oriented : foldRows(oriented);
      const groupCount = groupRows(rows);
      cols = visibleCols(vs, rows);
      st.groups = Array.from({ length: groupCount }, (_, g) => g);
      d.view.innerHTML = matrixHtml(vs, rows, cols, miss, edit);
    } else if (prefs.mode === 'cards') {
      const cardRows = st.recordSheets ? oriented : oriented.filter(r => r.t !== 'ctx' || isEditedRow(r));
      const groupCount = groupRows(cardRows);
      rows = cardRows;
      st.groups = Array.from({ length: groupCount }, (_, g) => g);
      d.view.innerHTML = cardsHtml(vs, oriented, allCols, miss, edit);
    } else if (prefs.mode === 'pivot') {
      d.view.innerHTML = pivotHtml(vs, oriented, allCols, miss, edit);
    } else {
      const inspRows = st.recordSheets ? oriented : oriented.filter(r => r.t !== 'ctx' || isEditedRow(r));
      rows = inspRows;
      d.view.innerHTML = inspectorHtml(vs, oriented, allCols, miss, edit);
    }

    st.rows = rows;
    st.visibleCols = cols;
    st.activeSheetObj = vs;

    const scrollers = [...d.view.querySelectorAll('[data-scroll-key]')];
    scrollers.forEach(s => {
      if (resetDetailScroll && s.dataset.scrollKey === 'insp-detail') return;
      const pos = savedScroll.get(s.dataset.scrollKey);
      if (pos) { s.scrollTop = pos.top; s.scrollLeft = pos.left; }
    });
    if (scrollSelectedIntoView) {
      const selRow = d.view.querySelector('.di-table tbody tr.sel');
      if (selRow) selRow.scrollIntoView({ block: 'nearest' });
    }

    const mainScroller = d.view.querySelector('.diff-matrix-wrap, .diff-cards-scroll');
    if (mainScroller) {
      panes.push(mainScroller);
      mainScroller.addEventListener('scroll', () => scheduleViewport());
    }

    const showRuler = prefs.mode === 'matrix' || prefs.mode === 'cards';
    d.ruler.classList.toggle('hidden', !showRuler);

    const notes = [];
    if (sheet.orderChanged) notes.push('已有记录的行序发生变化，两侧行号保留原位置。');
    if (st.recordSheets && !sheet.alignedByKey) notes.push('这个工作表无法按唯一主键配对，匹配项按两侧分别列出。');
    if (st.recordSheets && sheet.matches > sheet.view.rows.length) notes.push(`当前显示前 ${sheet.view.rows.length} 条匹配。`);
    if (sheet.view.truncated) notes.push('改动太多，只显示前 2000 处；完整内容请直接打开两边文件比较。不能在这里编辑。');
    if (!sheet.view.full) notes.push('表很大，相同的行只保留改动前后几行，无法展开，也不能在这里编辑。');
    const colNote = (list, what) => {
      if (!list.length) return;
      const blank = list.filter(c => !String(vs.header?.[c] ?? '').trim());
      notes.push(`${what} ${list.length} 列：${list.map(colLetter).join('、')}${blank.length ? `（其中 ${blank.map(colLetter).join('、')} 的表头为空）` : ''}。`);
    };
    const only = vs.onlyCols || { local: [], cloud: [] };
    colNote(only.local, '只有本地有');
    colNote(only.cloud, '只有云端有');
    if (prefs.mode === 'matrix' && prefs.onlyCols && cols.length < view.cols) notes.push(`已隐藏 ${view.cols - cols.length} 个没有改动的列。`);
    if (notes.length) d.view.appendChild(el('div', 'diff-note', notes.join(' ')));

    if (prefs.mode !== 'matrix' && d.cellDetail) {
      d.cellDetail.innerHTML = '';
      d.cellDetail.classList.add('hidden');
    } else {
      if (!st.inspect || st.inspect.sheet !== st.sheet || st.inspect.rIdx >= rows.length) st.inspect = null;
      renderCellDetail();
    }
    if (showRuler) requestAnimationFrame(drawRuler);
    updatePos();
    updateEditBar();
  }

  // ---------- 底部单元格完整差异栏：仅在「内联单表矩阵」点击单元格时展开查看长文本 ----------
  function diffColsOfRow(r, cols) {
    const out = [];
    if (r.t === 'mod' && r.d) {
      for (const c of cols) if (r.d.has(c)) out.push(c);
    }
    for (const ed of [r.oe?.ed, r.ne?.ed]) {
      if (ed) for (const c of ed) if (!out.includes(c) && cols.includes(c)) out.push(c);
    }
    return out;
  }

  function inspectRow(rIdx, preferredCol = null) {
    const st = diffState;
    if (!st || !st.rows || rIdx < 0 || rIdx >= st.rows.length) return;
    const r = st.rows[rIdx];
    if (!r || r.t === 'gap') return;
    const cols = st.visibleCols || [];
    const diffCols = diffColsOfRow(r, cols);
    let c = preferredCol;
    if (c == null || !cols.includes(c)) {
      if (diffCols.length) c = diffCols[0];
      else {
        const vals = r.t === 'mod' ? r.ov : r.v;
        c = cols.find(col => vals && vals[col] !== undefined && vals[col] !== '') ?? cols[0] ?? 0;
      }
    }
    st.inspect = { sheet: st.sheet, rIdx, c };
  }

  function renderCellDetail() {
    if (!d.cellDetail) return;
    const st = diffState;
    const ins = st && st.inspect;
    if (!st || prefs.mode !== 'matrix' || !ins || ins.sheet !== st.sheet || !st.rows || !st.rows[ins.rIdx]) {
      d.cellDetail.innerHTML = '';
      d.cellDetail.classList.add('hidden');
      return;
    }
    const r = st.rows[ins.rIdx];
    if (!r || r.t === 'gap') { d.cellDetail.classList.add('hidden'); return; }
    const sheet = st.activeSheetObj || activeSheets(st)[st.sheet];
    const cols = st.visibleCols || [];
    const c = ins.c;
    const miss = missingCols(sheet);

    let oldVal = null;
    let newVal = null;
    if (r.t === 'ctx') {
      oldVal = r.o != null && !miss.old.has(c) ? String(r.v?.[c] ?? '') : null;
      newVal = r.n != null && !miss.new.has(c) ? String(r.v?.[c] ?? '') : null;
    } else if (r.t === 'mod') {
      oldVal = !miss.old.has(c) ? String(r.ov?.[c] ?? '') : null;
      newVal = !miss.new.has(c) ? String(r.nv?.[c] ?? '') : null;
    } else if (r.t === 'del') {
      oldVal = !miss.old.has(c) ? String(r.v?.[c] ?? '') : null;
      newVal = null;
    } else if (r.t === 'add') {
      oldVal = null;
      newVal = !miss.new.has(c) ? String(r.v?.[c] ?? '') : null;
    }

    const rowTag = r.o != null && r.n != null && r.o !== r.n
      ? `第 ${r.o} / ${r.n} 行`
      : `第 ${r.o ?? r.n ?? '?'} 行`;
    const colText = headLabel(sheet, c);
    const diffCols = diffColsOfRow(r, cols);
    const pills = diffCols.length > 1
      ? `<span class="diff-detail-pills">${diffCols.map(dc => `<button type="button" class="diff-detail-pill${dc === c ? ' active' : ''}" data-col="${dc}">${esc(headLabel(sheet, dc))}</button>`).join('')}</span>`
      : '';
    const sameNote = oldVal != null && newVal != null && oldVal === newVal
      ? '<span class="diff-detail-same">（两侧内容相同）</span>'
      : '';

    const fmtVal = (val, other) => {
      if (val === null) return '<span class="diff-detail-empty">（该侧无此行或无此列）</span>';
      if (val === '') return '<span class="diff-detail-empty">（空）</span>';
      if (other !== null && other !== val) return other === '' ? `<mark>${escMark(val)}</mark>` : markDiff(val, other);
      return escCell(val);
    };

    d.cellDetail.innerHTML = `
      <div class="diff-detail-head">
        <span class="diff-detail-loc">${esc(rowTag)} · <b>${esc(colText)}</b></span>
        ${sameNote}
        ${pills}
        <button type="button" class="diff-btn-sm diff-detail-close" title="收起详情">✕</button>
      </div>
      <div class="diff-detail-body">
        <div class="diff-detail-row old">
          <span class="diff-detail-side">${esc(SIDE_NAME[st.oldSide])}</span>
          <div class="diff-detail-val">${fmtVal(oldVal, newVal)}</div>
        </div>
        <div class="diff-detail-row new">
          <span class="diff-detail-side">${esc(SIDE_NAME[st.newSide])}</span>
          <div class="diff-detail-val">${fmtVal(newVal, oldVal)}</div>
        </div>
      </div>`;
    d.cellDetail.classList.remove('hidden');

    for (const p of panes) {
      p.querySelectorAll('td.inspecting').forEach(td => td.classList.remove('inspecting'));
      p.querySelectorAll(`tr[data-r="${ins.rIdx}"] td[data-c="${c}"]`).forEach(td => td.classList.add('inspecting'));
    }
  }

  if (d.cellDetail) {
    d.cellDetail.addEventListener('click', e => {
      if (e.target.closest('.diff-detail-close')) {
        if (diffState) diffState.inspect = null;
        renderCellDetail();
        return;
      }
      const btn = e.target.closest('button.diff-detail-pill[data-col]');
      if (!btn || !diffState?.inspect) return;
      diffState.inspect.c = Number(btn.dataset.col);
      renderCellDetail();
    });
  }

  d.view.addEventListener('click', e => {
    const st = diffState;
    if (!st) return;

    const actEl = e.target.closest('[data-act]');
    if (actEl) {
      const act = actEl.dataset.act;
      if (act === 'resolve-cell') {
        resolveCells([{ p: Number(actEl.dataset.p), col: Number(actEl.dataset.c) }], actEl.dataset.side);
      } else if (act === 'resolve-row') {
        resolveCells([{ p: Number(actEl.dataset.p), col: null }], actEl.dataset.side);
      } else if (act === 'pivot-col') {
        const colStr = actEl.dataset.col;
        st.pivotCol = colStr === '' ? null : Number(colStr);
        renderSheet();
      } else if (act === 'pivot-toggle') {
        const cl = st.pivotClusters?.[Number(actEl.dataset.idx)];
        if (!cl) return;
        if (st.pivotExpanded.has(cl.sig)) st.pivotExpanded.delete(cl.sig);
        else st.pivotExpanded.add(cl.sig);
        renderSheet();
      } else if (act === 'pivot-resolve') {
        const cl = st.pivotClusters?.[Number(actEl.dataset.idx)];
        if (!cl) return;
        const targets = [];
        for (const r of cl.rows) {
          if (r.p == null) continue;
          for (const ch of cl.changes) targets.push({ p: r.p, col: ch.c });
        }
        resolveCells(targets, actEl.dataset.side, `整组（${cl.rows.length} 行）`);
      } else if (act === 'insp-select') {
        st.inspIdx = Number(actEl.dataset.idx);
        renderSheet({ resetDetailScroll: true });
        updatePos();
      } else if (act === 'insp-step') {
        const idx = Number(actEl.dataset.idx);
        if (idx >= 0 && st.rows && idx < st.rows.length) {
          st.inspIdx = idx;
          renderSheet({ resetDetailScroll: true, scrollSelectedIntoView: true });
          updatePos();
        }
      }
      return;
    }

    const trGap = e.target.closest('tr.gap');
    if (trGap && !trGap.classList.contains('fixed')) {
      const r = st.rows[Number(trGap.dataset.x)];
      if (!r || r.key == null) return;
      if (!st.expanded.has(st.sheet)) st.expanded.set(st.sheet, new Set());
      st.expanded.get(st.sheet).add(r.key);
      renderSheet();
      return;
    }

    if (prefs.mode === 'matrix') {
      const td = e.target.closest('td[data-c]');
      const tr = td && td.closest('tr[data-r]');
      if (td && tr) {
        const isDiffCell = td.classList.contains('dg-cell-diff');
        const isTruncated = td.scrollWidth > td.clientWidth + 2;
        if (isDiffCell || isTruncated) {
          inspectRow(Number(tr.dataset.r), Number(td.dataset.c));
          renderCellDetail();
        }
      }
    }
  });

  d.view.addEventListener('change', e => {
    if (e.target.id === 'diff-insp-all' && diffState) {
      diffState.inspShowAll = e.target.checked;
      renderSheet();
    }
  });

  // ---------- 右侧标尺：整张表的改动分布 + 当前可视范围 ----------
  function drawRuler() {
    const st = diffState;
    d.ruler.innerHTML = '';
    if (!st || !panes.length) return;
    const scroller = panes[0];
    const total = scroller.scrollHeight || 1;
    const H = d.ruler.clientHeight;
    const baseTop = scroller.getBoundingClientRect().top;
    const marks = new Map();
    for (const node of scroller.querySelectorAll('[data-g]')) {
      const g = Number(node.dataset.g);
      const top = node.getBoundingClientRect().top - baseTop + scroller.scrollTop;
      const bottom = top + node.offsetHeight;
      const m = marks.get(g) || { top, bottom };
      m.top = Math.min(m.top, top);
      m.bottom = Math.max(m.bottom, bottom);
      marks.set(g, m);
    }
    const kind = new Map();
    for (const r of st.rows) if (r.g >= 0) { const k = kind.get(r.g) || new Set(); k.add(r.t); kind.set(r.g, k); }
    for (const [g, m] of marks) {
      const k = kind.get(g) || new Set();
      const cls = k.has('mod') ? 'mod' : k.has('add') ? 'add' : k.has('del') ? 'del' : 'ed';
      const mk = el('div', `rk ${cls}`);
      mk.style.top = `${(m.top / total) * H}px`;
      mk.style.height = `${Math.max(3, ((m.bottom - m.top) / total) * H)}px`;
      mk.dataset.g = g;
      d.ruler.appendChild(mk);
    }
    d.ruler.appendChild(el('div', 'rk-view'));
    drawViewport();
  }

  // 滚动时标尺上的可视范围框每帧最多重画一次
  let viewportFrame = 0;
  function scheduleViewport() {
    if (viewportFrame) return;
    viewportFrame = requestAnimationFrame(() => { viewportFrame = 0; drawViewport(); });
  }

  function drawViewport() {
    const vp = d.ruler.querySelector('.rk-view');
    if (!vp || !panes.length) return;
    const p = panes[0];
    const H = d.ruler.clientHeight;
    const total = p.scrollHeight || 1;
    vp.style.top = `${(p.scrollTop / total) * H}px`;
    vp.style.height = `${Math.max(6, (p.clientHeight / total) * H)}px`;
  }

  d.ruler.addEventListener('click', e => {
    if (!panes.length) return;
    const mk = e.target.closest('.rk[data-g]');
    if (mk && mk.offsetHeight <= 24) { goTo(Number(mk.dataset.g)); return; }
    const p = panes[0];
    const frac = (e.clientY - d.ruler.getBoundingClientRect().top) / d.ruler.clientHeight;
    p.scrollTop = frac * p.scrollHeight - p.clientHeight / 2;
  });
  window.addEventListener('resize', () => { if (diffState && diffState.data) drawRuler(); });

  // ---------- 上一处 / 下一处 ----------
  function goTo(g) {
    const st = diffState;
    if (!st || g < 0 || g >= st.groups.length || !panes.length) return;
    st.cur = g;
    for (const p of panes) {
      p.querySelectorAll('.cur').forEach(tr => tr.classList.remove('cur'));
      p.querySelectorAll(`[data-g="${g}"]`).forEach(tr => tr.classList.add('cur'));
    }
    const first = panes[0].querySelector(`[data-g="${g}"]`);
    if (first) {
      const top = first.getBoundingClientRect().top - panes[0].getBoundingClientRect().top + panes[0].scrollTop;
      panes[0].scrollTop = Math.max(0, top - panes[0].clientHeight / 3);
    }
    if (prefs.mode === 'matrix' && d.cellDetail && !d.cellDetail.classList.contains('hidden')) {
      const rIdx = st.rows ? st.rows.findIndex(r => r.g === g) : -1;
      if (rIdx >= 0) {
        inspectRow(rIdx);
        renderCellDetail();
      }
    }
    updatePos();
  }

  function step(dir) {
    const st = diffState;
    if (!st || !st.data) return;
    if (prefs.mode === 'inspector') {
      const n = st.rows ? st.rows.length : 0;
      const target = (st.inspIdx ?? 0) + dir;
      if (target >= 0 && target < n) {
        st.inspIdx = target;
        renderSheet({ resetDetailScroll: true, scrollSelectedIntoView: true });
        updatePos();
        return;
      }
    } else if (prefs.mode === 'matrix' || prefs.mode === 'cards') {
      const target = st.cur + dir;
      if (target >= 0 && target < st.groups.length) { goTo(target); return; }
    }
    // 跨到上 / 下一个有差异的工作表
    const sheets = activeSheets(st);
    for (let i = st.sheet + dir; i >= 0 && i < sheets.length; i += dir) {
      if (sheets[i].status === 'same') continue;
      selectSheet(i, { jump: dir > 0 ? 'first' : 'last' });
      return;
    }
  }

  function updatePos() {
    const st = diffState;
    const sheets = st && st.data ? activeSheets(st) : [];
    const hasPrevSheet = sheets.slice(0, st ? st.sheet : 0).some(s => s.status !== 'same');
    const hasNextSheet = sheets.slice(st ? st.sheet + 1 : 0).some(s => s.status !== 'same');
    if (prefs.mode === 'inspector') {
      const n = st && st.rows ? st.rows.length : 0;
      d.pos.textContent = n ? `第 ${(st.inspIdx ?? 0) + 1} / ${n} 条` : '';
      d.prev.disabled = !(st && ((st.inspIdx ?? 0) > 0 || hasPrevSheet));
      d.next.disabled = !(st && ((st.inspIdx ?? 0) < n - 1 || hasNextSheet));
      return;
    }
    if (prefs.mode === 'pivot') {
      const n = st && st.pivotClusters ? st.pivotClusters.length : 0;
      d.pos.textContent = n ? `${n} 个模式` : '';
      d.prev.disabled = !hasPrevSheet;
      d.next.disabled = !hasNextSheet;
      return;
    }
    const n = st && st.groups ? st.groups.length : 0;
    d.pos.textContent = n ? (st.cur >= 0 ? `第 ${st.cur + 1} / ${n} 处` : `共 ${n} 处改动`) : '';
    d.prev.disabled = !(st && (st.cur > 0 || hasPrevSheet));
    d.next.disabled = !(st && (st.cur < n - 1 || hasNextSheet));
  }

  d.prev.addEventListener('click', () => step(-1));
  d.next.addEventListener('click', () => step(1));
  d.seg.addEventListener('click', e => {
    const b = e.target.closest('button[data-v]');
    if (!b || !diffState || !diffState.data) return;
    prefs.mode = b.dataset.v;
    setPref(PREF.mode, prefs.mode);
    syncToolbar();
    renderSheet();
  });
  d.onlyCols.addEventListener('change', () => {
    prefs.onlyCols = d.onlyCols.checked;
    setPref(PREF.onlyCols, prefs.onlyCols ? '1' : '0');
    if (diffState && diffState.data) renderSheet();
  });
  if (d.rowFilter) {
    d.rowFilter.addEventListener('click', e => {
      const b = e.target.closest('button[data-rf]');
      if (!b || !diffState || !diffState.data) return;
      prefs.rowFilter = b.dataset.rf;
      setPref(PREF.rowFilter, prefs.rowFilter);
      syncToolbar();
      renderSheet();
    });
  }
  d.swap.addEventListener('click', () => {
    const st = diffState;
    if (!st || !st.data) return;
    [st.oldSide, st.newSide] = [st.newSide, st.oldSide];
    st.expanded = new Map();
    renderAll();
  });

  function updateButtons() {
    const st = diffState;
    const { data, busy, stale, mode } = st;
    const choice = needsDirectionChoice(mode);
    const allowUpload = CSM().allowUpload();
    const createLocal = data && !data.local.exists;
    const reviewedDownload = data?.downloadVersion?.reviewed === true;
    const choiceReason = mode === 'review' ? '没有同步基准' : '两边都改过';
    const choicePrompt = allowUpload ? '请选择保留哪一侧' : '请核对内容后确认下载';
    d.direction.textContent = data?.diff?.identical
      ? '两边内容完全一致，请点击「云端 → 覆盖本地」记录同步状态。'
      : (choice ? `${choiceReason}，${choicePrompt}。` : '选择同步方向');
    d.dl.textContent = createLocal ? '云端 → 创建本地文件' : '云端 → 覆盖本地';
    d.dlHint.textContent = createLocal ? '当前没有本地文件' : '覆盖前自动备份，可在列表的「本地备份」恢复';
    d.dl.disabled = !!busy || !!stale || !reviewedDownload;
    d.record.disabled = d.findSubmit.disabled = d.findClear.disabled = !!busy || !data;
    d.ul.disabled = !!busy || !!stale || !allowUpload || !data?.local.exists;
    d.ulAction.classList.toggle('hidden', !allowUpload);
    d.refresh.classList.toggle('hidden', !stale && !(data && !reviewedDownload));
    const incoming = data ? incomingSide() : null;
    d.dl.classList.toggle('diff-primary', !!data && (!choice || data.diff.identical) && (incoming === 'cloud' || data.diff.identical));
    d.ul.classList.toggle('diff-primary', !!data && !choice && incoming === 'local' && !data.diff.identical);
    d.close.disabled = d.cancel.disabled = !!busy;
    const rfBtns = d.rowFilter ? [...d.rowFilter.querySelectorAll('button')] : [];
    for (const b of [d.swap, d.prev, d.next, d.onlyCols, ...rfBtns]) if (!data) b.disabled = true; else if (b !== d.prev && b !== d.next) b.disabled = false;
    if (data) updatePos();
    updateEditBar();
  }

  function confirmOverwrite(st, button, hint) {
    if (!needsDirectionChoice(st.mode) || ((st.mode === 'conflict' || st.mode === 'review') && st.data.diff.identical)) return true;
    return confirm(`${button.textContent}？\n\n${st.path}\n\n${hint.textContent}。`);
  }

  function setDiffProgress(info) {
    if (!d.progress) return;
    if (!info) {
      d.progress.classList.add('hidden');
      d.progress.removeAttribute('data-kind');
      if (d.progressFill) d.progressFill.style.width = '0%';
      if (d.progressTrack) d.progressTrack.setAttribute('aria-valuenow', '0');
      if (d.progressLabel) d.progressLabel.textContent = '';
      if (d.progressPct) d.progressPct.textContent = '';
      return;
    }
    const pct = Math.max(0, Math.min(100, Math.round(Number(info.percent) || 0)));
    d.progress.classList.remove('hidden');
    d.progress.dataset.kind = info.kind || 'upload';
    if (d.progressLabel) d.progressLabel.textContent = info.detail || (info.kind === 'download' ? '下载中…' : '上传中…');
    if (d.progressPct) d.progressPct.textContent = `${pct}%`;
    if (d.progressFill) d.progressFill.style.width = `${pct}%`;
    if (d.progressTrack) d.progressTrack.setAttribute('aria-valuenow', String(pct));
  }

  function startDiffOperation(st, message, progressInfo = null) {
    st.busy = true;
    d.modal.focus();
    updateButtons();
    setMsg(d.msg, message);
    setDiffProgress(progressInfo);
  }

  async function doDownload() {
    const st = diffState;
    if (!st?.data || d.dl.disabled || !confirmLoseEdits('整表覆盖') || !confirmOverwrite(st, d.dl, d.dlHint)) return;
    startDiffOperation(st, '', { kind: 'download', percent: 5, detail: '准备下载云端表格…' });
    try {
      const summary = await CSM().downloadPaths([st.path], {
        expected: st.data.downloadVersion,
        onProgress: info => { if (diffState === st) setDiffProgress({ kind: 'download', ...info }); }
      });
      if (diffState !== st) return;
      if (summary?.successCount) { setDiffProgress(null); finishDiff('downloaded'); return; }
      const result = summary?.results?.[0];
      st.stale = !!result?.skipped;
      const detail = result?.error || summary?.error || (st.stale ? '预览版本已变更' : '详情见日志');
      setDiffProgress(null);
      setMsg(d.msg, `${st.stale ? '已跳过下载' : '下载失败'}：${detail}`, 'error');
    } catch (err) {
      if (diffState === st) {
        setDiffProgress(null);
        setMsg(d.msg, `下载失败：${err.message}`, 'error');
      }
    } finally {
      if (diffState === st) {
        st.busy = false;
        updateButtons();
        if (st.stale) d.refresh.focus();
      }
    }
  }

  async function doUpload(opts = {}) {
    const st = diffState;
    if (!st?.data || d.ul.disabled || !CSM().allowUpload() || !confirmLoseEdits('整表覆盖') || (!opts.overwriteFormulas && !confirmOverwrite(st, d.ul, d.ulHint))) return;
    startDiffOperation(st, '', { kind: 'upload', percent: 3, detail: '准备上传本地表格…' });
    // expect：以这次差异预览看到的云端版本为准；之后云端若又被改，服务端会拒绝（409）
    const r = await CSM().uploadRequest(st.path, {
      expect: st.data.cloud.modifiedTime,
      ...opts,
      onProgress: info => { if (diffState === st) setDiffProgress({ kind: 'upload', ...info }); }
    });
    if (diffState !== st) return;
    st.busy = false;
    setDiffProgress(null);
    if (r.ok) {
      if (r.data?.formulaProtected && r.data?.blockedCount > 0) {
        const forceable = r.data.forceableCount > 0;
        setMsg(d.msg, forceable ? `上传未完全生效：${r.data.blockedCount} 个单元格未写入（源表是公式）。` : `上传未完全生效：${r.data.blockedCount} 处未写入，原因见日志。`, 'error');
        if (d.forceUl) d.forceUl.classList.toggle('hidden', !forceable);
        updateButtons();
        return;
      }
      if (d.forceUl) d.forceUl.classList.add('hidden');
      finishDiff('uploaded');
      return;
    }
    if (r.status === 409 && r.data.error === 'CLOUD_CHANGED') {
      st.stale = true;
      const who = r.data.cloudModifiedBy ? `「${r.data.cloudModifiedBy}」` : '其他人';
      setMsg(d.msg, `云端在 ${fmt(r.data.cloudModifiedTime)} 被${who}修改过（晚于这次差异预览），已取消上传`, 'error');
      if (confirm(`你查看差异之后，云端又被${who}修改了（${fmt(r.data.cloudModifiedTime)}）。\n\n直接上传会覆盖这次修改，已取消上传。\n现在重新比较差异吗？`)) {
        await loadDiff({ force: true });
        return;
      }
    } else if (r.status === 409 && r.data.error === 'NEEDS_WRITE_THROUGH') {
      setMsg(d.msg, '已取消：该表是公式镜像，全部覆盖需要写回源表，未写入任何内容', 'error');
    } else {
      setMsg(d.msg, `上传失败：${r.data.error || r.status}`, 'error');
    }
    updateButtons();
    if (st.stale) d.refresh.focus();
  }

  // ======================= 编辑：按单元格 / 整行 / 整组采纳「云端」或「本地」 · 撤销 · 保存 =======================
  const anyDirty = st => !!st?.models && [...st.models.values()].some(m => m.dirty.local || m.dirty.cloud);
  const dirtySides = st => ({
    local: !!st?.models && [...st.models.values()].some(m => m.dirty.local),
    cloud: !!st?.models && [...st.models.values()].some(m => m.dirty.cloud)
  });

  function cloneModel(m) {
    const map = new Map();
    const cr = r => {
      if (!r) return null;
      if (!map.has(r)) map.set(r, { src: r.src, v: [...r.v], orig: [...r.orig], ed: new Set(r.ed), add: r.add });
      return map.get(r);
    };
    return {
      name: m.name,
      L: m.L.map(cr),
      C: m.C.map(cr),
      pairs: m.pairs.map(p => ({ l: cr(p.l), c: cr(p.c) })),
      origLen: { ...m.origLen },
      dirty: { ...m.dirty }
    };
  }

  const trimRow = r => { while (r.v.length && r.v[r.v.length - 1] === '') r.v.pop(); };

  function recomputeDirty(m) {
    m.dirty.local = m.L.length !== m.origLen.local || m.L.some(r => r.add || r.ed.size > 0);
    m.dirty.cloud = m.C.length !== m.origLen.cloud || m.C.some(r => r.add || r.ed.size > 0);
  }

  // 把某一行对（或某列）设为采用 targetSide（'cloud' | 'local'）的值
  function resolvePair(m, x, colOrNull, targetSide) {
    const pair = m.pairs[x];
    if (!pair) return false;
    const from = targetSide;
    const to = otherSide(targetSide);
    const S = pair[sideKey(from)];
    const D = pair[sideKey(to)];
    if (!S && !D) return false;
    const target = rowsOfSide(m, to);

    if (S && D) {
      const n = Math.max(S.v.length, D.v.length, S.orig.length, D.orig.length);
      const colList = colOrNull != null ? [colOrNull] : Array.from({ length: n }, (_, j) => j);
      let changed = false;
      for (const j of colList) {
        if (S.ed.has(j)) {
          while (S.v.length <= j) S.v.push('');
          S.v[j] = S.orig[j] ?? '';
          S.ed.delete(j);
          trimRow(S);
          changed = true;
        }
        const v = S.v[j] ?? '';
        if ((D.v[j] ?? '') !== v) {
          while (D.v.length <= j) D.v.push('');
          D.v[j] = v;
          trimRow(D);
          if (sameVal(D.v[j] ?? '', D.orig[j] ?? '')) D.ed.delete(j);
          else D.ed.add(j);
          changed = true;
        } else if (D.ed.has(j) && sameVal(D.v[j] ?? '', D.orig[j] ?? '')) {
          D.ed.delete(j);
          changed = true;
        }
      }
      if (changed) recomputeDirty(m);
      return changed;
    }

    if (S) {
      let at = 0;
      for (let y = x - 1; y >= 0; y--) {
        const prev = m.pairs[y][sideKey(to)];
        if (prev) { at = target.indexOf(prev) + 1; break; }
      }
      const row = { src: null, v: [...S.v], orig: [], ed: new Set(S.v.map((_, j) => j)), add: true };
      target.splice(at, 0, row);
      pair[sideKey(to)] = row;
      recomputeDirty(m);
      return true;
    }

    const idx = target.indexOf(D);
    if (idx >= 0) target.splice(idx, 1);
    pair[sideKey(to)] = null;
    recomputeDirty(m);
    return true;
  }

  function resolveCells(targets, targetSide, scopeLabel) {
    const st = diffState;
    if (!st?.editing || st.busy || !targets.length) return;
    const m = modelOf(st.sheet);
    const before = cloneModel(m);
    let changed = false;
    for (const { p, col } of targets) {
      changed = resolvePair(m, p, col, targetSide) || changed;
    }
    if (!changed) {
      setMsg(d.msg, `当前已与${SIDE_NAME[targetSide]}一致，无需更改`);
      return;
    }
    st.undo.push({ sheet: st.sheet, model: before });
    const to = otherSide(targetSide);
    setMsg(d.msg, `已${scopeLabel ? `把${scopeLabel}` : ''}设为采用${SIDE_NAME[targetSide]}（将写入${SIDE_NAME[to]}，未保存）`);
    rerenderKeepScroll();
  }

  function undoEdit() {
    const st = diffState;
    if (!st?.undo?.length || st.busy) return;
    const last = st.undo.pop();
    st.models.set(last.sheet, last.model);
    if (st.sheet !== last.sheet) { st.sheet = last.sheet; renderTree(); }
    setMsg(d.msg, '已撤销');
    rerenderKeepScroll();
  }

  function rerenderKeepScroll() {
    renderMeta();
    renderTree();
    renderSheet();
    updateButtons();
  }

  // ---------- 工具栏 / 底部按钮状态 ----------
  function updateEditBar() {
    const st = diffState;
    const hasUndo = !!(st?.undo?.length);
    d.editTools.classList.toggle('hidden', !hasUndo);
    if (hasUndo) {
      d.undo.disabled = !!st?.busy;
    }
    const sides = dirtySides(st);
    const dirty = sides.local || sides.cloud;
    d.saveActions.classList.toggle('hidden', !dirty);
    d.saveLocal.disabled = !sides.local || !!st?.busy;
    d.saveCloud.disabled = !sides.cloud || !!st?.busy || !CSM().allowUpload();
    d.saveLocal.classList.toggle('diff-primary', sides.local);
    d.saveCloud.classList.toggle('diff-primary', sides.cloud);
    d.discard.disabled = !!st?.busy;
    d.saveStatus.textContent = dirty ? `有未保存的编辑：${[sides.local && '本地', sides.cloud && '云端'].filter(Boolean).join('、')}` : '';
  }

  // ---------- 保存 ----------
  async function saveSide(side, extra = {}) {
    const st = diffState;
    if (!st?.data || st.busy) return;
    const models = [...st.models.values()].filter(m => m.dirty[side]);
    if (!models.length) return;
    if (side === 'cloud' && !extra.confirmed) {
      if (!confirm(`把编辑后的内容写入云端表格？\n\n${st.path}\n\n只写入有改动的单元格（有公式的表保留公式）；可在 Google 表格的「文件 → 版本历史」恢复。`)) return;
      extra = { ...extra, confirmed: true };
    }
    const sheets = models.map(m => ({ name: m.name, rows: rowsOfSide(m, side).map(r => ({ src: r.src, v: r.v })) }));
    startDiffOperation(
      st,
      side === 'local' ? '正在保存本地文件…' : '',
      side === 'cloud' ? { kind: 'upload', percent: 5, detail: '准备写入云端…' } : null
    );
    let resp;
    let data;
    try {
      const url = side === 'cloud' ? CSM().api('/merge/save?stream=1') : CSM().api('/merge/save');
      const rawResp = await fetch(url, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          path: st.path, side, sheets,
          expect: { localVersion: st.data.downloadVersion?.localVersion, cloudModifiedTime: st.data.cloud.modifiedTime },
          ignoreLock: !!extra.ignoreLock, writeThrough: !!extra.writeThrough, rowPlan: extra.rowPlan
        })
      });
      if (side === 'cloud' && typeof CSM().readSseResult === 'function') {
        const parsed = await CSM().readSseResult(rawResp, info => {
          if (diffState === st) setDiffProgress({ kind: 'upload', ...info });
        });
        resp = { ok: parsed.ok, status: parsed.status };
        data = parsed.data;
      } else {
        resp = rawResp;
        data = await rawResp.json().catch(() => ({}));
      }
    } catch (err) {
      resp = { ok: false, status: 0 };
      data = { error: err.message };
    }
    if (diffState !== st) return;
    st.busy = false;
    setDiffProgress(null);
    if (resp.status === 423 && data.error === 'FILE_LOCKED') {
      updateButtons();
      if (confirm(`${data.message}\n\n仍然保存吗？`)) return saveSide(side, { ...extra, ignoreLock: true });
      setMsg(d.msg, '已取消保存', 'error');
      return;
    }
    if (resp.status === 409 && data.error === 'NEEDS_WRITE_THROUGH') {
      updateButtons();
      const rowLines = window.RowChanges.rowChangeLines(data.sources);
      if (confirm(`这张表是公式镜像（IMPORTRANGE），有 ${data.sourceWriteCount ?? '若干'} 处改动要写回源表。\n\n${rowLines.length ? `${rowLines.join('\n')}\n\n` : ''}继续写入吗？（此时还没有写入任何内容）`)) return saveSide(side, { ...extra, writeThrough: true, rowPlan: data.rowPlan });
      setMsg(d.msg, '已取消：没有写入任何内容', 'error');
      return;
    }
    if (resp.status === 403 && data.error === 'NEED_UPLOAD_SCOPE') {
      updateButtons();
      setMsg(d.msg, '当前 Google 授权只有只读权限，不能写入云端', 'error');
      if (confirm('当前 Google 授权只有只读权限，需要重新授权才能写入云端。现在去授权吗？（未保存的编辑会丢失）')) location.href = '/auth/start';
      return;
    }
    if (!resp.ok) {
      if (resp.status === 409) st.stale = true;
      updateButtons();
      setMsg(d.msg, `保存失败：${data.message || data.error || resp.status}`, 'error');
      return;
    }
    const warn = (data.warnings || []).length ? `；注意：${data.warnings.slice(0, 3).join('；')}` : '';
    const done = side === 'local'
      ? `已保存本地${data.backup ? `（保存前已备份，可在「本地备份」恢复）` : ''}`
      : `已写入云端${data.partial ? '（部分单元格因公式未写入，详见日志）' : ''}`;
    const syncedText = data.synced ? '；两边内容已一致，已记为已同步' : '';
    CSM().appendLog(`✓ 差异窗口：${done} ${st.path}${syncedText}${warn}\n`);
    CSM().reloadTables?.();
    const other = otherSide(side);
    const otherDirty = models.length && [...st.models.values()].some(m => m.dirty[other]);
    if (!otherDirty) {
      await loadDiff({ force: side === 'cloud' });
      if (diffState === st) setMsg(d.msg, `${done}${syncedText}${warn}`, 'ok');
      return;
    }
    // 另一侧还有没保存的编辑：保留，只把这一侧当作新的基准（行号按写入后的位置重排）
    for (const m of st.models.values()) {
      if (!m.dirty[side]) continue;
      rowsOfSide(m, side).forEach((r, i) => { r.src = i + 1; r.orig = [...r.v]; r.ed.clear(); r.add = false; });
      m.origLen[side] = rowsOfSide(m, side).length;
      m.dirty[side] = false;
    }
    if (side === 'local' && data.localVersion) st.data.downloadVersion.localVersion = data.localVersion;
    if (side === 'cloud' && data.modifiedTime) st.data.cloud.modifiedTime = data.modifiedTime;
    st.undo = [];
    setMsg(d.msg, `${done}${warn}；${SIDE_NAME[other]}还有未保存的编辑`, 'ok');
    rerenderKeepScroll();
  }

  function discardEdits() {
    const st = diffState;
    if (!st || !anyDirty(st) || st.busy) return;
    if (!confirm('放弃所有未保存的编辑？')) return;
    st.models = new Map();
    st.undo = [];
    st.sel = null;
    setMsg(d.msg, '已放弃编辑');
    rerenderKeepScroll();
  }

  // 有未保存的编辑时，关闭 / 覆盖前先确认
  function confirmLoseEdits(action) {
    const st = diffState;
    if (!anyDirty(st)) return true;
    return confirm(`有未保存的编辑，${action}会丢失这些编辑。继续吗？`);
  }

  d.undo.addEventListener('click', undoEdit);
  d.saveLocal.addEventListener('click', () => saveSide('local'));
  d.saveCloud.addEventListener('click', () => saveSide('cloud'));
  d.discard.addEventListener('click', discardEdits);

  d.close.addEventListener('click', () => { if (confirmLoseEdits('关闭')) finishDiff(null); });
  d.cancel.addEventListener('click', () => { if (confirmLoseEdits('关闭')) finishDiff(null); });
  d.dl.addEventListener('click', doDownload);
  d.ul.addEventListener('click', () => doUpload());
  if (d.forceUl) {
    d.forceUl.addEventListener('click', () => {
      if (confirm('确定要强制上传覆盖吗？\n\n将用本地内容覆盖云端受阻的公式单元格（如机翻公式），各分表联动结构保持有效。')) {
        doUpload({ writeThrough: true, overwriteFormulas: true, force: true });
      }
    });
  }
  d.refresh.addEventListener('click', () => {
    d.close.focus();
    loadDiff({ force: true });
  });

  // ======================= 本地备份 =======================
  const b = { modal: $('bk-modal'), path: $('bk-path'), tbody: $('bk-tbody'), msg: $('bk-msg'), close: $('bk-close') };
  let bkRow = null;

  async function openBackups(row) {
    bkRow = row;
    b.path.textContent = `${row.name} · ${row.path}`;
    setMsg(b.msg, '');
    b.modal.classList.remove('hidden');
    await loadBackups();
  }

  async function loadBackups() {
    b.tbody.innerHTML = '';
    const resp = await fetch(CSM().api(`/backups?path=${encodeURIComponent(bkRow.path)}`));
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) { setMsg(b.msg, data.error || `读取失败（${resp.status}）`, 'error'); return; }
    if (!data.backups.length) {
      const tr = el('tr'); const td = el('td', 'fl-empty', '还没有备份：第一次「下载覆盖本地」时会自动备份'); td.colSpan = 4; tr.appendChild(td); b.tbody.appendChild(tr);
      return;
    }
    for (const bk of data.backups) {
      const tr = el('tr');
      tr.appendChild(el('td', 'hist-time', fmt(bk.createdAt)));
      tr.appendChild(el('td', null, bk.reason || '—'));
      tr.appendChild(el('td', null, fmtSize(bk.size)));
      const ops = el('td', 'fl-col-ops');
      const restore = el('button', null, '恢复');
      restore.type = 'button';
      restore.addEventListener('click', () => restoreBackup(bk));
      const show = el('button', null, '在访达中显示');
      show.type = 'button';
      show.addEventListener('click', () => revealBackup(bk));
      ops.append(restore, show);
      tr.appendChild(ops);
      b.tbody.appendChild(tr);
    }
  }

  async function restoreBackup(bk) {
    if (!confirm(`用 ${fmt(bk.createdAt)} 的备份覆盖本地「${bkRow.name}」？\n\n${bkRow.path}\n\n当前本地文件会先自动备份一份。`)) return;
    const resp = await fetch(CSM().api('/backups/restore'), {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ path: bkRow.path, id: bk.id })
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) { setMsg(b.msg, `恢复失败：${data.error || resp.status}`, 'error'); return; }
    setMsg(b.msg, `已恢复 ${fmt(bk.createdAt)} 的备份`, 'ok');
    CSM().appendLog(`✓ 已用备份 ${bk.id} 恢复本地 ${bkRow.path}\n`);
    await loadBackups();
    CSM().reloadTables();
  }

  async function revealBackup(bk) {
    const resp = await fetch(CSM().api('/backups/reveal'), {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ path: bkRow.path, id: bk.id })
    });
    if (!resp.ok) setMsg(b.msg, `打开失败：${(await resp.json().catch(() => ({}))).error || resp.status}`, 'error');
  }

  b.close.addEventListener('click', () => b.modal.classList.add('hidden'));

  // ======================= 操作历史 =======================
  const h = { modal: $('hist-modal'), tbody: $('hist-tbody'), filter: $('hist-filter'), count: $('hist-count'), close: $('hist-close') };
  let histRows = [];
  const OP_LABEL = { download: '⬇ 下载', upload: '⬆ 上传', create: '＋ 新建云端表', link: '🔗 关联云端表', restore: '↺ 恢复备份', action: '▶ 执行动作', verify: '≡ 内容核对' };

  function histDetail(r) {
    if (!r.ok) return r.error ? `失败：${r.error}` : '失败';
    switch (r.op) {
      case 'download': return `云端版本 ${fmt(r.cloudModifiedTime)}${r.cloudModifiedBy ? `（${r.cloudModifiedBy}）` : ''}${r.backup ? ` · 覆盖前已备份 ${r.backup}` : ''}`;
      case 'upload': return `覆盖了云端 ${fmt(r.replacedCloudModifiedTime)}${r.replacedCloudModifiedBy ? `（${r.replacedCloudModifiedBy}）` : ''} 的版本${r.forced ? ' · 强制覆盖' : ''}`;
      case 'create': case 'link': return r.cloudDir || '';
      case 'restore': return `恢复到备份 ${r.backup}${r.backupBefore ? ` · 恢复前已备份 ${r.backupBefore}` : ''}`;
      case 'verify': return r.previousStatus === 'local_changed'
        ? '本地文件被重新保存过，内容与云端一致，已标为已同步'
        : `云端 ${fmt(r.cloudModifiedTime)}${r.cloudModifiedBy ? `（${r.cloudModifiedBy}）` : ''} 只改了时间，内容与本地一致，已标为已同步`;
      case 'action': return `退出码 ${r.exitCode}${r.durationMs != null ? ` · 耗时 ${(r.durationMs / 1000).toFixed(1)}s` : ''}`;
      default: return '';
    }
  }

  function renderHistory() {
    const q = h.filter.value.trim().toLowerCase();
    const rows = q ? histRows.filter(r => [r.name, r.path, r.account, r.osUser, r.action].some(v => v && String(v).toLowerCase().includes(q))) : histRows;
    h.count.textContent = `${rows.length} 条${q ? `（共 ${histRows.length}）` : ''}`;
    h.tbody.innerHTML = '';
    if (!rows.length) {
      const tr = el('tr'); const td = el('td', 'fl-empty', histRows.length ? '没有匹配的记录' : '还没有操作记录'); td.colSpan = 5; tr.appendChild(td); h.tbody.appendChild(tr);
      return;
    }
    for (const r of rows) {
      const tr = el('tr');
      tr.appendChild(el('td', 'hist-time', fmt(r.time)));
      tr.appendChild(el('td', `hist-op${r.ok ? '' : ' hist-fail'}`, OP_LABEL[r.op] || r.op));
      const t = el('td');
      t.appendChild(el('div', 'fl-col-name', r.name || '—'));
      if (r.path) t.appendChild(el('div', 'fl-col-path', r.path));
      tr.appendChild(t);
      tr.appendChild(el('td', 'hist-who', [r.account, r.osUser && `（${r.osUser}）`].filter(Boolean).join(' ') || '—'));
      tr.appendChild(el('td', `hist-detail${r.ok ? '' : ' hist-fail'}`, histDetail(r)));
      h.tbody.appendChild(tr);
    }
  }

  async function openHistory() {
    h.modal.classList.remove('hidden');
    h.tbody.innerHTML = '';
    h.count.textContent = '加载中…';
    const resp = await fetch(CSM().api('/history?limit=1000'));
    histRows = resp.ok ? await resp.json() : [];
    renderHistory();
    h.filter.focus();
  }

  h.filter.addEventListener('input', renderHistory);
  h.close.addEventListener('click', () => h.modal.classList.add('hidden'));

  d.modal.addEventListener('keydown', e => {
    if (e.key === 'Escape') {
      // 全局 Esc 会直接隐藏弹窗，差异预览还需要结束等待中的调用。
      e.preventDefault();
      e.stopPropagation();
      if (!diffState?.busy && confirmLoseEdits('关闭')) finishDiff(null);
      return;
    }
    // 编辑快捷键：⌘Z / Ctrl+Z 撤销
    if (diffState?.editing && !/^(INPUT|TEXTAREA|SELECT)$/.test(e.target.tagName)) {
      if ((e.metaKey || e.ctrlKey) && !e.shiftKey && e.key.toLowerCase() === 'z') { e.preventDefault(); undoEdit(); return; }
    }
    if (e.key === 'Tab') {
      const controls = [...d.modal.querySelectorAll('button:not(:disabled), input:not(:disabled)')]
        .filter(control => control.getClientRects().length);
      const first = controls[0];
      const last = controls.at(-1);
      if (document.activeElement === d.modal || document.activeElement === (e.shiftKey ? first : last)) {
        e.preventDefault();
        (e.shiftKey ? last : first)?.focus();
      }
      return;
    }
    // J / K 或 ⌥↓ / ⌥↑ 跳到下一处 / 上一处改动
    if (/^(INPUT|TEXTAREA|SELECT)$/.test(e.target.tagName) || e.metaKey || e.ctrlKey) return;
    const k = e.key.toLowerCase();
    if (k === 'j' || (e.altKey && e.key === 'ArrowDown')) { e.preventDefault(); step(1); }
    else if (k === 'k' || (e.altKey && e.key === 'ArrowUp')) { e.preventDefault(); step(-1); }
  });

  document.addEventListener('keydown', e => {
    if (e.key !== 'Escape') return;
    if (!b.modal.classList.contains('hidden')) b.modal.classList.add('hidden');
    else if (!h.modal.classList.contains('hidden')) h.modal.classList.add('hidden');
  });

  // 新版本检测与提示统一由 updater-ui.js 驱动（顶栏更新按钮 + 全局偏好设置「关于 CSM」）

  window.CSMPanels = { openDiff, openBackups, openHistory };
})();
