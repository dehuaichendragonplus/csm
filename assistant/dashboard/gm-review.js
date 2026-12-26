// GM 正式服资源审核页：KPI 总览、仅可访问项目、按项目/按时间双视图、干净无截断条目与强制两步审批。
// 依赖 index.html 提供的 $, $$, esc, api, post, toast, openModal, replaceModal, closeModal, shortTime, switchView, D, CUR_VIEW, PROJ_FILTER
(() => {
  "use strict";

  let ST = null;          // /api/gm/status
  let APPS = [];          // 仅可访问的 GM 项目
  let HIDDEN_APPS = 0;    // 自动隐藏的不可访问项目数
  let ALL_ITEMS = [];     // 全量缓存记录（切换页签/项目/模式全部前端即时过滤，零等待且字段完全一致）
  let ITEMS = [];         // 当前筛选后的列表
  let LAST_REV = "";
  let STATUS_TAB = localStorage.getItem("gm_status_tab") || "all"; // 默认 all 或按用户上次选择
  let GROUP_MODE = localStorage.getItem("gm_group_mode") || "project"; // project | time
  let SEL_APP = localStorage.getItem("gm_sel_app") || ""; // "" = 自动选首个项目, "__ALL__" = 全部项目, 或具体 app slug
  let F_PLAT = "";
  let F_CODE = "";
  let F_APPLICANT = "";
  let LOADING = false;
  let LAST_ERR = "";
  const COLLAPSED_GROUPS = new Set();
  const EXPANDED_MORE = new Set();
  let _authPoll = null;
  let _cdTimer = null;
  let _progTimer = null;
  let _lastGlobalProj = null;
  let _detailSeq = 0;
  const _progSamples = {}; // "app:id" -> { atMs, remaining }

  const GROUP_PREVIEW_LIMIT = 5;

  const STATUS_MAP = {
    0: ["待审核", "amber"],
    3: ["审批失败", "red"],
    7: ["上传中", "accent"],
    9: ["上传成功", "green"],
    11: ["上传失败", "red"],
    13: ["回退中", "accent"],
    15: ["回退成功", "green"],
    17: ["回退失败", "red"],
  };

  const ACTION_META = {
    approve: { label: "审批通过", btnCls: "primary", danger: true, needRemark: true, warn: "审批通过会立即把资源发布到正式资源桶并清 CDN 缓存，直接影响线上玩家。" },
    reject: { label: "审批拒绝", btnCls: "subtle-danger", danger: false, needRemark: true, warn: "将把该条动态资源发布申请标记为拒绝。" },
    rollback: { label: "回退热更", btnCls: "subtle-danger", danger: true, needRemark: false, warn: "回退会用备份覆盖线上正式资源，直接影响线上玩家。" },
    delete: { label: "删除申请", btnCls: "subtle-danger", danger: true, needRemark: false, warn: "仅可删除待审核或审批失败的申请，删除后无法恢复。" },
  };

  function injectStyles() {
    if (document.getElementById("gm-review-styles")) return;
    const s = document.createElement("style");
    s.id = "gm-review-styles";
    s.textContent = `
      .gm-page { display:flex; flex-direction:column; gap:14px; min-width:0; }

      /* 顶部环境与操作条 */
      .gm-env-bar { display:flex; align-items:center; justify-content:space-between; gap:12px; flex-wrap:wrap; padding:8px 14px; border-radius:10px; border:1px solid var(--amber-bd); background:var(--amber-bg); font-size:12px; }
      .gm-env-left { display:flex; align-items:center; gap:9px; flex-wrap:wrap; min-width:0; }
      .gm-env-pill { display:inline-flex; align-items:center; gap:4px; padding:1px 8px; border-radius:999px; font-size:11px; font-weight:600; color:var(--amber); background:var(--amber-bg); border:1px solid var(--amber-bd); white-space:nowrap; }
      .gm-env-note { color:var(--ink-2); }
      .gm-env-acts { display:flex; align-items:center; gap:6px; flex-wrap:wrap; }
      .gm-sync-time { font-size:11px; color:var(--ink-3); margin-right:4px; }

      /* KPI 总览卡片 */
      .gm-kpi-row { display:grid; grid-template-columns:repeat(4, minmax(0, 1fr)); gap:12px; }
      @media (max-width: 820px) { .gm-kpi-row { grid-template-columns:repeat(2, minmax(0, 1fr)); } }
      .gm-kpi { text-align:left; background:var(--surface); border:1px solid var(--border); border-radius:11px; padding:12px 15px; cursor:pointer; transition:border-color .15s ease, background .15s ease; color:var(--ink); display:flex; flex-direction:column; gap:4px; }
      .gm-kpi:hover { border-color:var(--border-strong); background:var(--surface-hover); }
      .gm-kpi.active { border-color:var(--accent-bd); background:linear-gradient(180deg, var(--accent-bg), var(--surface)); }
      .gm-kpi-lbl { font-size:11.5px; color:var(--ink-3); display:flex; align-items:center; justify-content:space-between; }
      .gm-kpi-num { font-size:24px; font-weight:700; line-height:1.15; font-variant-numeric:tabular-nums; letter-spacing:-.02em; }
      .gm-kpi-num.amber { color:var(--amber); }
      .gm-kpi-num.red { color:var(--red); }
      .gm-kpi-num.accent { color:var(--accent); }
      .gm-kpi-sub { font-size:11px; color:var(--ink-3); white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }

      /* 工具栏面板 */
      .gm-toolbar-panel { background:var(--surface); border:1px solid var(--border); border-radius:11px; padding:12px 14px; display:flex; flex-direction:column; gap:10px; }
      .gm-hd-row { display:flex; align-items:center; justify-content:space-between; gap:10px; flex-wrap:wrap; }
      .gm-hd-left { display:flex; align-items:center; gap:8px; flex-wrap:wrap; }
      .gm-filters { display:flex; align-items:center; gap:6px; flex-wrap:wrap; }
      .gm-filters .select, .gm-filters .input { height:28px; font-size:12px; }
      .gm-apps-row { display:flex; align-items:center; gap:6px; flex-wrap:wrap; padding-top:8px; border-top:1px solid var(--border); }
      .gm-app-chip { flex:0 0 auto; display:inline-flex; align-items:center; gap:5px; padding:3px 10px; border-radius:999px; font-size:12px; border:1px solid var(--border); background:var(--surface-2); color:var(--ink-2); cursor:pointer; transition:all .14s ease; white-space:nowrap; }
      .gm-app-chip:hover { color:var(--ink); border-color:var(--border-strong); }
      .gm-app-chip.active { border-color:var(--accent-bd); color:var(--ink); background:var(--accent-bg); font-weight:600; }
      .gm-app-chip.unmapped { border-style:dashed; }
      .gm-app-chip .cnt { font-size:10.5px; padding:0 5px; border-radius:999px; background:var(--amber-bg); color:var(--amber); font-variant-numeric:tabular-nums; }
      .gm-app-chip .cnt.red { background:var(--red-bg); color:var(--red); }
      .gm-apps-end { flex:0 0 auto; margin-left:auto; }

      /* 左右分栏布局（按项目浏览） */
      .gm-split { display:grid; grid-template-columns:240px minmax(0, 1fr); background:var(--surface); border:1px solid var(--border); border-radius:11px; overflow:hidden; min-height:420px; }
      .gm-split-left { border-right:1px solid var(--border); background:var(--rail); display:flex; flex-direction:column; min-width:0; max-height:calc(100vh - 280px); min-height:360px; overflow-y:auto; }
      .gm-split-lhd { display:flex; align-items:center; justify-content:space-between; gap:8px; padding:10px 12px; font-size:11.5px; font-weight:600; color:var(--ink-3); border-bottom:1px solid var(--border); position:sticky; top:0; background:var(--rail); z-index:2; }
      .gm-proj-nav { display:flex; flex-direction:column; padding:6px; gap:2px; }
      .gm-proj-row { text-align:left; border:none; background:transparent; border-left:3px solid transparent; border-radius:7px; padding:9px 10px 9px 9px; cursor:pointer; display:flex; flex-direction:column; gap:3px; color:var(--ink-2); transition:background .12s ease, color .12s ease; min-width:0; }
      .gm-proj-row:hover { background:var(--surface-hover); color:var(--ink); }
      .gm-proj-row.active { background:var(--accent-bg); color:var(--ink); border-left-color:var(--accent); }
      .gm-proj-row-top { display:flex; align-items:center; justify-content:space-between; gap:8px; min-width:0; }
      .gm-proj-row-name { font-size:12.5px; font-weight:600; color:inherit; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
      .gm-proj-row-sub { display:flex; align-items:center; justify-content:space-between; gap:6px; font-size:11px; color:var(--ink-3); min-width:0; }
      .gm-proj-row-slug { overflow:hidden; text-overflow:ellipsis; white-space:nowrap; font-family:ui-monospace,monospace; }
      .gm-proj-cnt { flex:0 0 auto; font-size:10.5px; font-weight:600; padding:0 6px; border-radius:999px; font-variant-numeric:tabular-nums; background:var(--surface-2); color:var(--ink-3); }
      .gm-proj-cnt.amber { background:var(--amber-bg); color:var(--amber); }
      .gm-proj-cnt.red { background:var(--red-bg); color:var(--red); }
      .gm-proj-cnt.accent { background:var(--accent-bg); color:var(--accent); }

      .gm-split-right { display:flex; flex-direction:column; min-width:0; max-height:calc(100vh - 280px); min-height:360px; overflow-y:auto; background:var(--surface); }
      .gm-split-rhd { display:flex; align-items:center; justify-content:space-between; gap:10px; flex-wrap:wrap; padding:11px 16px; border-bottom:1px solid var(--border); position:sticky; top:0; background:var(--surface); z-index:2; }
      .gm-split-rtitle { display:flex; align-items:center; gap:8px; flex-wrap:wrap; min-width:0; }
      .gm-split-rname { font-size:14px; font-weight:650; color:var(--ink); }
      .gm-split-rslug { font-size:11px; color:var(--ink-3); font-family:ui-monospace,monospace; }
      .gm-split-rmeta { display:flex; align-items:center; gap:6px; flex-wrap:wrap; }

      @media (max-width: 760px) {
        .gm-split { grid-template-columns:1fr; min-height:0; }
        .gm-split-left { border-right:none; border-bottom:1px solid var(--border); max-height:220px; min-height:0; }
        .gm-split-right { max-height:none; min-height:200px; }
      }

      /* 通用分组卡片（按时间模式） */
      .gm-group { background:var(--surface); border:1px solid var(--border); border-radius:11px; overflow:hidden; }

      /* 精致三段式条目行（零堆砌、不截断、整行可点） */
      .gm-list { display:flex; flex-direction:column; }
      .gm-item { display:grid; grid-template-columns:124px minmax(0, 1fr) auto; align-items:center; gap:14px; padding:12px 15px 12px 14px; border-bottom:1px solid var(--border); border-left:3px solid transparent; cursor:pointer; transition:background .12s ease, border-left-color .12s ease; min-width:0; }
      .gm-item:last-child { border-bottom:none; }
      .gm-item.st-pending { border-left-color:var(--amber); background:linear-gradient(90deg, var(--amber-bg), transparent 28%); }
      .gm-item.st-failed { border-left-color:var(--red); }
      .gm-item.st-in_progress { border-left-color:var(--accent); }
      .gm-item:hover { background:var(--surface-hover); }
      .gm-item:hover .gm-item-arrow { color:var(--accent); transform:translateX(2px); }
      .gm-item:focus-visible { outline:2px solid var(--accent); outline-offset:-2px; }

      .gm-col-id { display:flex; flex-direction:column; gap:2px; min-width:0; }
      .gm-id-main { display:flex; align-items:baseline; gap:6px; font-family:ui-monospace,monospace; white-space:nowrap; }
      .gm-plat-lbl { font-size:11.5px; color:var(--ink-2); }
      .gm-code-num { font-size:13.5px; font-weight:700; color:var(--ink); }
      .gm-scene-lbl { font-size:11px; color:var(--ink-3); }
      .gm-scene-lbl.hot { color:var(--accent); font-weight:500; }

      .gm-col-main { display:flex; flex-direction:column; gap:4px; min-width:0; }
      .gm-main-line { display:flex; align-items:baseline; gap:8px; flex-wrap:wrap; min-width:0; }
      .gm-proj-inline { font-size:12px; font-weight:600; color:var(--ink); padding:1px 7px; border-radius:5px; background:var(--surface-2); border:1px solid var(--border); white-space:nowrap; }
      .gm-remark { font-size:13px; line-height:1.5; color:var(--ink); white-space:pre-wrap; word-break:break-word; }
      .gm-remark.empty { color:var(--ink-3); font-size:12px; }
      .gm-meta { display:flex; align-items:center; gap:5px 10px; flex-wrap:wrap; font-size:11.5px; color:var(--ink-3); }
      .gm-meta strong { color:var(--ink-2); font-weight:500; }
      .gm-arrow-sep { color:var(--ink-3); opacity:.65; margin:0 2px; }
      .gm-dot-sep { color:var(--ink-3); opacity:.45; }
      .gm-diff-link { color:var(--accent); font-weight:500; }

      .gm-col-side { display:flex; align-items:center; gap:12px; white-space:nowrap; }
      .gm-status-stack { display:flex; flex-direction:column; align-items:flex-end; gap:4px; }
      .gm-item-time { font-size:11px; color:var(--ink-3); font-variant-numeric:tabular-nums; }
      .gm-item-arrow { font-size:16px; line-height:1; color:var(--ink-3); transition:transform .14s ease, color .14s ease; width:14px; text-align:center; }

      @media (max-width: 680px) {
        .gm-item { grid-template-columns:minmax(0, 1fr) auto; gap:8px 12px; }
        .gm-col-id { flex-direction:row; align-items:center; gap:8px; grid-column:1 / 2; }
        .gm-col-side { grid-column:2 / 3; grid-row:1 / 2; }
        .gm-col-main { grid-column:1 / 3; }
      }

      /* 通用状态标签 */
      .gm-pill { display:inline-flex; align-items:center; padding:2px 8px; border-radius:999px; font-size:11px; font-weight:600; line-height:1.35; border:1px solid var(--border); background:var(--surface-2); color:var(--ink-2); white-space:nowrap; }
      .gm-pill.amber { color:var(--amber); background:var(--amber-bg); border-color:var(--amber-bd); }
      .gm-pill.red { color:var(--red); background:var(--red-bg); border-color:var(--red-bd); }
      .gm-pill.green { color:var(--green); background:var(--green-bg); border-color:var(--green-bd); }
      .gm-pill.accent { color:var(--accent); background:var(--accent-bg); border-color:var(--accent-bd); }

      .gm-empty-card { background:var(--surface); border:1px solid var(--border); border-radius:11px; padding:42px 20px; text-align:center; color:var(--ink-2); font-size:13px; }
      .gm-empty-card .sub { display:block; margin-top:6px; font-size:12px; color:var(--ink-3); }

      /* 今日待办联动条 */
      .gm-overview-bar { display:flex; align-items:center; justify-content:space-between; gap:10px; padding:9px 14px; border-radius:10px; border:1px solid var(--amber-bd); background:var(--amber-bg); margin-bottom:14px; font-size:12.5px; cursor:pointer; }
      .gm-overview-bar.alert { border-color:var(--red-bd); background:var(--red-bg); }

      /* 弹窗与差异 */
      .gm-diff-stats { display:grid; grid-template-columns:repeat(5, minmax(0, 1fr)); gap:8px; margin:12px 0 10px; }
      @media (max-width: 600px) { .gm-diff-stats { grid-template-columns:repeat(3, minmax(0, 1fr)); } }
      .gm-dstat { background:var(--surface-2); border:1px solid var(--border); border-radius:8px; padding:8px 10px; display:flex; flex-direction:column; gap:2px; }
      .gm-dstat .l { font-size:11px; color:var(--ink-3); }
      .gm-dstat .v { font-size:16px; font-weight:700; font-variant-numeric:tabular-nums; color:var(--ink); }
      .gm-dstat .v.green { color:var(--green); }
      .gm-dstat .v.amber { color:var(--amber); }
      .gm-dstat .v.red { color:var(--red); }
      .gm-diff-box { border:1px solid var(--border); border-radius:8px; background:var(--bg); max-height:280px; overflow:auto; font-family:ui-monospace,monospace; font-size:11.5px; padding:4px 0; margin-top:8px; }
      .gm-diff-line { display:flex; align-items:flex-start; gap:8px; padding:4px 10px; word-break:break-all; border-bottom:1px solid var(--border); }
      .gm-diff-line:last-child { border-bottom:none; }
      .gm-diff-tag { flex:0 0 auto; font-size:10px; font-weight:600; padding:1px 6px; border-radius:4px; line-height:1.4; }
      .gm-diff-tag.add { color:var(--green); background:var(--green-bg); }
      .gm-diff-tag.mod { color:var(--amber); background:var(--amber-bg); }
      .gm-diff-tag.del { color:var(--red); background:var(--red-bg); }
      .gm-diff-path { min-width:0; flex:1; color:var(--ink-2); }
      .gm-kv-grid { display:grid; grid-template-columns:repeat(2, minmax(0, 1fr)); gap:8px 18px; background:var(--surface-2); border:1px solid var(--border); border-radius:9px; padding:12px 14px; font-size:12.5px; }
      @media (max-width: 600px) { .gm-kv-grid { grid-template-columns:1fr; } }
      .gm-kv-item { display:flex; flex-direction:column; gap:2px; min-width:0; }
      .gm-kv-item.full { grid-column:1 / -1; }
      .gm-kv-item .k { font-size:11px; color:var(--ink-3); }
      .gm-kv-item .v { color:var(--ink); word-break:break-word; }
      .gm-note-box { padding:8px 12px; border-radius:8px; border:1px solid var(--accent-bd); background:var(--accent-bg); color:var(--ink); font-size:12px; margin:10px 0; line-height:1.55; }
      .gm-item-fail { font-size:11.5px; line-height:1.45; color:var(--red); background:var(--red-bg); border:1px solid var(--red-bd); border-radius:6px; padding:4px 8px; word-break:break-word; white-space:pre-wrap; }
      .gm-pre { background:var(--bg); color:var(--ink-2); border:1px solid var(--border); border-radius:8px; padding:10px 12px; font-family:ui-monospace,monospace; font-size:11.5px; white-space:pre-wrap; word-break:break-word; max-height:240px; overflow:auto; margin:6px 0; }
      .gm-warn-box { padding:9px 12px; border-radius:8px; border:1px solid var(--red-bd); background:var(--red-bg); color:var(--red); font-size:12px; margin:8px 0; line-height:1.55; white-space:pre-wrap; word-break:break-word; }
      .gm-confirm-row { display:flex; align-items:flex-start; gap:8px; font-size:12.5px; margin-top:10px; padding:9px 11px; border-radius:8px; background:var(--surface-2); border:1px solid var(--border); cursor:pointer; }
      .gm-countdown { font-variant-numeric:tabular-nums; color:var(--amber); font-weight:600; }

      /* 上传进度条 */
      .gm-prog-card { margin-top:12px; padding:11px 14px; border-radius:9px; border:1px solid var(--accent-bd); background:var(--accent-bg); display:flex; flex-direction:column; gap:7px; }
      .gm-prog-hd { display:flex; align-items:center; justify-content:space-between; gap:8px; font-size:12.5px; flex-wrap:wrap; }
      .gm-prog-track { height:7px; border-radius:999px; background:var(--surface-2); border:1px solid var(--border); overflow:hidden; position:relative; }
      .gm-prog-fill { height:100%; background:var(--accent); border-radius:999px; transition:width .35s ease; }
      .gm-prog-fill.indeterminate { width:35%; position:absolute; animation:gm-indet 1.4s ease-in-out infinite; }
      @keyframes gm-indet { 0% { left:-35%; } 100% { left:100%; } }
      .gm-prog-sub { display:flex; align-items:center; justify-content:space-between; gap:8px; font-size:11.5px; color:var(--ink-2); flex-wrap:wrap; }
      .gm-mini-prog { display:inline-flex; align-items:center; gap:6px; font-size:11px; color:var(--accent); }
      .gm-mini-track { width:56px; height:4px; border-radius:999px; background:var(--surface-2); overflow:hidden; }
      .gm-mini-fill { height:100%; background:var(--accent); border-radius:999px; }
    `;
    document.head.appendChild(s);
  }

  function clearTimers() {
    if (_authPoll) { clearInterval(_authPoll); _authPoll = null; }
    if (_cdTimer) { clearInterval(_cdTimer); _cdTimer = null; }
    if (_progTimer) { clearInterval(_progTimer); _progTimer = null; }
  }

  function parseProgress(raw, hintTotal) {
    if (!raw || typeof raw !== "object") {
      return { raw, remaining: null, total: hintTotal || null, uploaded: null, pct: null, text: raw ? String(raw) : "", active: null };
    }
    const pickNum = (...keys) => {
      for (const k of keys) {
        if (raw[k] !== undefined && raw[k] !== null && raw[k] !== "" && !isNaN(Number(raw[k]))) return Number(raw[k]);
      }
      return null;
    };
    const remaining = pickNum("remaining", "remaining_files", "left", "left_files", "remain", "pending", "pending_files", "todo_files");
    const totalRaw = pickNum("total", "total_files", "need_upload", "upload_total", "count");
    const uploadedRaw = pickNum("uploaded", "uploaded_files", "done", "completed", "success_count");
    const pctRaw = pickNum("percent", "progress", "percentage");
    const total = totalRaw != null ? totalRaw : (hintTotal && hintTotal > 0 ? hintTotal : (uploadedRaw != null && remaining != null ? uploadedRaw + remaining : null));
    const uploaded = uploadedRaw != null ? uploadedRaw : (total != null && remaining != null ? Math.max(0, total - remaining) : null);
    let pct = pctRaw != null ? (pctRaw <= 1 && totalRaw == null && pctRaw > 0 ? Math.round(pctRaw * 100) : Math.round(pctRaw)) : null;
    if (pct == null && total != null && total > 0 && uploaded != null) {
      pct = Math.max(0, Math.min(100, Math.round((uploaded / total) * 100)));
    }
    const active = typeof raw.uploading === "boolean" ? raw.uploading
      : typeof raw.is_uploading === "boolean" ? raw.is_uploading
      : typeof raw.active === "boolean" ? raw.active : null;
    const text = String(raw.message || raw.msg || raw.status_text || raw.summary || "").trim();
    return { raw, remaining, total, uploaded, pct, text, active };
  }

  function safeHttpUrl(raw) {
    try {
      const u = new URL(String(raw || ""));
      return (u.protocol === "http:" || u.protocol === "https:") ? u.toString() : "";
    } catch (_) { return ""; }
  }

  function fmtTime(raw) {
    const s = String(raw || "").trim();
    if (!s) return "—";
    const d = new Date(s);
    if (!isNaN(d.getTime()) && /T.*(Z|[+-]\d{2}:?\d{2})$/.test(s)) {
      const pad = n => String(n).padStart(2, "0");
      return `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
    }
    const m = s.match(/^\d{4}-(\d{2}-\d{2})[ T](\d{2}:\d{2})/);
    if (m) return `${m[1]} ${m[2]}`;
    return typeof shortTime === "function" ? shortTime(s) : s;
  }

  function fmtFullTime(raw) {
    const s = String(raw || "").trim();
    if (!s) return "—";
    const d = new Date(s);
    if (!isNaN(d.getTime()) && /T.*(Z|[+-]\d{2}:?\d{2})$/.test(s)) {
      const pad = n => String(n).padStart(2, "0");
      return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
    }
    return s;
  }

  function fmtSec(totalSec) {
    const sec = Math.max(0, Math.round(Number(totalSec) || 0));
    if (sec < 60) return `${sec} 秒`;
    const h = Math.floor(sec / 3600);
    const m = Math.floor((sec % 3600) / 60);
    const s = sec % 60;
    if (h > 0) return s ? `${h} 小时 ${m} 分 ${s} 秒` : `${h} 小时 ${m} 分`;
    return s ? `${m} 分 ${s} 秒` : `${m} 分`;
  }

  function fmtDuration(startRaw, endRaw) {
    const parse = v => {
      const s = String(v || "").trim();
      if (!s) return NaN;
      const iso = /^\d{4}-\d{2}-\d{2} \d{2}:\d{2}/.test(s) ? s.replace(" ", "T") : s;
      return new Date(iso).getTime();
    };
    const a = parse(startRaw);
    const b = parse(endRaw);
    if (isNaN(a) || isNaN(b) || b < a) return "";
    return fmtSec((b - a) / 1000);
  }

  function platDisplay(p) {
    const low = String(p || "").toLowerCase();
    if (low === "iphone" || low === "ios") return "iOS";
    if (low === "android") return "Android";
    return p || "—";
  }

  function statusPill(code, label) {
    const [fallback, cls] = STATUS_MAP[code] || [label || `状态 ${code}`, ""];
    return `<span class="gm-pill ${cls}">${esc(label || fallback)}</span>`;
  }

  function statusKind(code) {
    const c = Number(code);
    if (c === 0) return "pending";
    if ([3, 11, 17].includes(c)) return "failed";
    if ([7, 13].includes(c)) return "in_progress";
    return "done";
  }

  function formatJson(v) {
    if (v == null) return "";
    if (typeof v === "string") return v;
    try { return JSON.stringify(v, null, 2); } catch (_) { return String(v); }
  }

  function syncOverviewBanner(g) {
    const box = document.getElementById("gmOverviewBar");
    if (!box) return;
    if (!g || !g.auth_ok || (!g.pending && !g.failed)) {
      box.hidden = true;
      return;
    }
    box.hidden = false;
    box.className = "gm-overview-bar" + (g.failed ? " alert" : "");
    const parts = [];
    if (g.pending) parts.push(`${g.pending} 条待审核`);
    if (g.failed) parts.push(`${g.failed} 条异常失败`);
    box.innerHTML = `<span><strong>GM 正式服资源审核：</strong>${esc(parts.join("，"))}</span><span class="gm-pill ${g.failed ? "red" : "amber"}">去处理 →</span>`;
    box.onclick = () => {
      STATUS_TAB = g.pending ? "pending" : "failed";
      localStorage.setItem("gm_status_tab", STATUS_TAB);
      switchView("gm-review");
    };
  }

  function syncGmReview() {
    injectStyles();
    const g = (D && D.gm_review) || {};
    const nb = document.getElementById("nb-gm-review");
    if (nb) {
      const total = (g.pending || 0) + (g.failed || 0);
      nb.hidden = !total;
      nb.textContent = total || 0;
      nb.className = "nav-badge" + (g.failed ? " red" : g.pending ? " amber" : "");
    }
    syncOverviewBanner(g);
    const gp = (typeof PROJ_FILTER === "string" ? PROJ_FILTER : "");
    if (CUR_VIEW === "gm-review") {
      if (g.rev && g.rev !== LAST_REV) {
        LAST_REV = g.rev;
        ST = g;
        api("/api/gm/apps").then(ar => { if (ar && ar.apps) APPS = ar.apps; }).catch(() => {}).finally(() => loadList(true));
      } else if (gp !== _lastGlobalProj) {
        _lastGlobalProj = gp;
        SEL_APP = "";
        localStorage.removeItem("gm_sel_app");
        applyLocalFilters();
        render();
      }
    }
  }

  async function loadGmReview(forceApps) {
    injectStyles();
    _lastGlobalProj = (typeof PROJ_FILTER === "string" ? PROJ_FILTER : "");
    renderSkeleton();
    try {
      ST = await api("/api/gm/status");
    } catch (e) {
      LAST_ERR = e.message;
      render();
      return;
    }
    if (!ST.auth_ok) {
      APPS = [];
      HIDDEN_APPS = 0;
      ITEMS = [];
      render();
      return;
    }
    if (_authPoll) { clearInterval(_authPoll); _authPoll = null; }
    try {
      const ar = await api("/api/gm/apps" + (forceApps ? "?refresh=1" : ""));
      APPS = ar.apps || [];
      HIDDEN_APPS = Number(ar.hidden_apps_count || ST.hidden_apps_count || 0);
      if (SEL_APP && SEL_APP !== "__ALL__" && !APPS.some(a => a.app === SEL_APP)) {
        SEL_APP = "";
        localStorage.removeItem("gm_sel_app");
      }
    } catch (e) {
      LAST_ERR = e.message;
    }
    render();
    await loadList(true);
  }

  function applyLocalFilters() {
    const gp = (typeof PROJ_FILTER === "string" ? PROJ_FILTER : "");
    const codeQ = F_CODE.trim();
    const appQ = F_APPLICANT.trim().toLowerCase();
    const platQ = F_PLAT.trim().toLowerCase();
    ITEMS = ALL_ITEMS.filter(it => {
      if (gp && gp !== "ALL" && it.project !== gp) return false;
      if (GROUP_MODE === "time" && SEL_APP && SEL_APP !== "__ALL__" && it.app !== SEL_APP) return false;
      const st = Number(it.status);
      if (STATUS_TAB === "pending" && st !== 0) return false;
      if (STATUS_TAB === "failed" && ![3, 11, 17].includes(st)) return false;
      if (STATUS_TAB === "in_progress" && ![7, 13].includes(st)) return false;
      if (platQ && String(it.platform || "").toLowerCase() !== platQ) return false;
      if (codeQ && String(it.code_num ?? "") !== codeQ) return false;
      if (appQ && !String(it.applicant || "").toLowerCase().startsWith(appQ)) return false;
      return true;
    }).sort((a, b) => tsMs(b.updated_at || b.created_at) - tsMs(a.updated_at || a.created_at));
  }

  async function loadList(quiet) {
    if (!ST || !ST.auth_ok) return;
    LOADING = !quiet && !ALL_ITEMS.length;
    LAST_ERR = "";
    if (!quiet) renderListOnly();
    try {
      // 一次拉取全部缓存记录，所有页签 / 模式 / 项目切换 0ms 本地过滤，字段 100% 一致
      const r = await api("/api/gm/publishes?limit=50");
      ALL_ITEMS = r.items || [];
      if (r.errors && r.errors.length) {
        LAST_ERR = r.errors.map(e => `${e.app}: ${e.error}`).slice(0, 2).join("；");
      }
      applyLocalFilters();
    } catch (e) {
      LAST_ERR = e.message;
      if (/重新授权|尚未授权/.test(e.message)) {
        ST.auth_ok = false;
      }
    } finally {
      LOADING = false;
      render();
    }
  }

  function renderSkeleton() {
    const root = document.getElementById("view-gm-review");
    if (root && !root.innerHTML.trim()) {
      root.innerHTML = `<div class="gm-empty-card">正在读取 GM 正式服资源审核状态…</div>`;
    }
  }

  async function startOAuth() {
    try {
      const r = await post("/api/gm/oauth/start", {});
      const safeUrl = safeHttpUrl(r.auth_url);
      if (!safeUrl) throw new Error("未获取到有效的 SSO 授权地址");
      window.open(safeUrl, "_blank", "noopener");
      toast("已在浏览器打开 GM 正式服 SSO 登录页，完成后自动刷新");
      const msg = document.getElementById("gmAuthMsg");
      if (msg) msg.innerHTML = `已打开登录页；若未自动弹出，请点 <a href="${esc(safeUrl)}" target="_blank" rel="noopener">这里打开 SSO 授权 ↗</a>`;
      if (_authPoll) clearInterval(_authPoll);
      const started = Date.now();
      _authPoll = setInterval(async () => {
        if (Date.now() - started > 180000) { clearInterval(_authPoll); _authPoll = null; return; }
        try {
          const s = await api("/api/gm/status");
          if (s.auth_ok) {
            clearInterval(_authPoll);
            _authPoll = null;
            toast("GM 正式服授权成功");
            loadGmReview(true);
          }
        } catch (_) {}
      }, 2500);
    } catch (e) {
      toast("发起授权失败：" + e.message, 5000);
      const msg = document.getElementById("gmAuthMsg");
      if (msg) msg.textContent = "发起授权失败：" + e.message;
    }
  }

  async function logoutGm() {
    if (!confirm("确定退出 GM 正式服授权？退出后将停止待审核提醒轮询。")) return;
    await post("/api/gm/oauth/logout", {});
    ST = await api("/api/gm/status");
    APPS = [];
    HIDDEN_APPS = 0;
    ALL_ITEMS = [];
    ITEMS = [];
    toast("已退出 GM 正式服授权");
    render();
  }

  async function triggerManualRefresh() {
    toast("正在重新同步 GM 正式服（含重探不可访问项目）…");
    try {
      await post("/api/gm/refresh", { force_apps: true });
    } catch (_) {}
    setTimeout(() => loadGmReview(false), 600);
  }

  function renderItemHtml(it, showProject) {
    const kind = statusKind(it.status);
    const plat = platDisplay(it.platform);
    const code = it.code_num !== "" && it.code_num != null ? `#${it.code_num}` : "—";
    const scene = String(it.scene || "").toLowerCase();
    const sceneText = it.scene_text || (it.raw && it.raw.scene_text) || "";
    const sceneLbl = scene === "hot" ? "热更" : scene === "normal" ? "普通" : (scene || "");
    const remark = String(it.remark || (it.raw && it.raw.apply_remark) || "").trim();
    const approveRemark = String(it.approve_remark || (it.raw && it.raw.approve_remark) || "").trim();
    const failReason = String(it.fail_reason || (it.raw && it.raw.fail_reason) || "").trim();
    const shortFail = failReason.split("\n")[0].slice(0, 140);
    const diffUrl = safeHttpUrl(it.diff_url || (it.raw && it.raw.diff_url) || "");
    const tRaw = it.updated_at || it.created_at || "";
    const cdnDur = it.upload_duration_sec != null ? fmtSec(it.upload_duration_sec) : "";
    const appEsc = esc(it.app);
    const idEsc = esc(it.id);
    const projName = appDisplayName(it.app, it.project, "");

    const meta = [];
    meta.push(`<span><strong>${esc(it.applicant || "未知")}</strong>${it.approver ? `<span class="gm-arrow-sep">→</span><strong>${esc(it.approver)}</strong>${approveRemark ? `（${esc(approveRemark)}）` : ""}` : ""}</span>`);
    if (cdnDur) {
      meta.push(`<span class="gm-dot-sep">·</span><span style="color:var(--green)">CDN 上传 <strong>${esc(cdnDur)}</strong></span>`);
    }
    if (Number(it.status) === 7) {
      const startRef = (it.upload_timing && it.upload_timing.approved_at) ? new Date(it.upload_timing.approved_at * 1000).toISOString() : it.updated_at;
      const elapsed = fmtDuration(startRef, new Date().toISOString());
      const pp = (it.progress && it.progress.data) ? parseProgress(it.progress.data, null) : null;
      const progLbl = pp && pp.remaining != null ? `剩 ${pp.remaining} 个` : (pp && pp.pct != null ? `${pp.pct}%` : "上传中");
      const bar = pp && pp.pct != null ? `<span class="gm-mini-track"><span class="gm-mini-fill" style="width:${pp.pct}%"></span></span>` : "";
      meta.push(`<span class="gm-dot-sep">·</span><span class="gm-mini-prog">${bar}<span>${esc(progLbl)}${elapsed ? ` · 已用 ${esc(elapsed)}` : ""}</span></span>`);
    }
    if (diffUrl) {
      meta.push(`<span class="gm-dot-sep">·</span><a class="gm-diff-link" href="${esc(diffUrl)}" target="_blank" rel="noopener" onclick="event.stopPropagation()">差异 CSV ↗</a>`);
    }

    const actionEl = Number(it.status) === 0
      ? `<button class="btn sm primary" onclick="event.stopPropagation();gmOpenDetail('${appEsc}','${idEsc}')">去审核</button>`
      : `<span class="gm-item-arrow" aria-hidden="true">›</span>`;

    return `<div class="gm-item st-${kind}" role="button" tabindex="0" onclick="gmOpenDetail('${appEsc}','${idEsc}')" onkeydown="if(event.key==='Enter'||event.key===' '){event.preventDefault();gmOpenDetail('${appEsc}','${idEsc}')}">
      <div class="gm-col-id">
        <div class="gm-id-main"><span class="gm-plat-lbl">${esc(plat)}</span><span class="gm-code-num">${esc(code)}</span></div>
        ${sceneLbl ? `<span class="gm-scene-lbl ${scene === "hot" ? "hot" : ""}" title="${esc(sceneText)}">${esc(sceneLbl)}</span>` : ""}
      </div>
      <div class="gm-col-main">
        <div class="gm-main-line">
          ${showProject ? `<span class="gm-proj-inline">${esc(projName)}</span>` : ""}
          <span class="gm-remark ${remark ? "" : "empty"}">${remark ? esc(remark) : "（无申请说明）"}</span>
        </div>
        ${shortFail ? `<div class="gm-item-fail">${esc(shortFail)}</div>` : ""}
        <div class="gm-meta">${meta.join("")}</div>
      </div>
      <div class="gm-col-side">
        <div class="gm-status-stack">
          ${statusPill(Number(it.status), it.status_label)}
          <span class="mono gm-item-time" title="${esc(fmtFullTime(tRaw))}">${esc(fmtTime(tRaw))}</span>
        </div>
        ${actionEl}
      </div>
    </div>`;
  }

  function tsMs(raw) {
    const s = String(raw || "").trim();
    if (!s) return 0;
    const iso = /^\d{4}-\d{2}-\d{2} \d{2}:\d{2}/.test(s) ? s.replace(" ", "T") : s;
    const t = new Date(iso).getTime();
    return isNaN(t) ? 0 : t;
  }

  function buildProjectList() {
    const byApp = new Map();
    for (const a of APPS) {
      byApp.set(a.app, {
        app: a.app,
        project: a.project || "",
        name: a.name || "",
        unmapped: Boolean(a.unmapped),
        pending: 0,
        failed: 0,
        inProg: 0,
        items: [],
        latest: a.latest_updated_at || "",
        latestMs: tsMs(a.latest_updated_at || ""),
      });
    }
    for (const it of ITEMS) {
      if (!byApp.has(it.app)) {
        byApp.set(it.app, {
          app: it.app,
          project: it.project || "",
          name: "",
          unmapped: !it.project,
          pending: 0,
          failed: 0,
          inProg: 0,
          items: [],
          latest: "",
          latestMs: 0,
        });
      }
      const g = byApp.get(it.app);
      g.items.push(it);
      const st = Number(it.status);
      if (st === 0) g.pending += 1;
      else if ([3, 11, 17].includes(st)) g.failed += 1;
      else if ([7, 13].includes(st)) g.inProg += 1;
    }
    const list = Array.from(byApp.values()).map(g => {
      g.items.sort((a, b) => tsMs(b.updated_at || b.created_at) - tsMs(a.updated_at || a.created_at));
      if (g.items[0]) {
        const t = g.items[0].updated_at || g.items[0].created_at || "";
        const m = tsMs(t);
        if (m >= g.latestMs) {
          g.latest = t;
          g.latestMs = m;
        }
      }
      return g;
    });
    // 严格按最近更新时间降序排列（每次渲染重新排序，无时间的排最后）
    list.sort((a, b) => {
      if (b.latestMs !== a.latestMs) return b.latestMs - a.latestMs;
      return (a.project || a.app).localeCompare(b.project || b.app);
    });
    return list;
  }

  function appDisplayName(appSlug, fallbackProj, fallbackName) {
    const meta = APPS.find(a => a.app === appSlug);
    if (meta && meta.label) return meta.label;
    if (meta && meta.display_name) return meta.display_name;
    return fallbackProj || fallbackName || appSlug;
  }

  function renderSplitByProject(box) {
    const groups = buildProjectList();
    if (!groups.length) {
      box.innerHTML = `<div class="gm-empty-card">暂无可访问的 GM 项目</div>`;
      return;
    }
    let activeKey = SEL_APP;
    if (!activeKey || (activeKey !== "__ALL__" && !groups.some(g => g.app === activeKey))) {
      activeKey = groups[0].app;
    }
    const curGroup = activeKey === "__ALL__" ? null : groups.find(g => g.app === activeKey);
    const curItems = curGroup ? curGroup.items : ITEMS.slice().sort((a, b) => String(b.updated_at || b.created_at || "").localeCompare(String(a.updated_at || a.created_at || "")));

    const badgeFor = g => {
      if (g.pending) return `<span class="gm-proj-cnt amber">${g.pending}</span>`;
      if (g.failed) return `<span class="gm-proj-cnt red">${g.failed}</span>`;
      if (g.inProg) return `<span class="gm-proj-cnt accent">${g.inProg}</span>`;
      return `<span class="gm-proj-cnt">${g.items.length}</span>`;
    };

    const leftRows = `
      <button class="gm-proj-row ${activeKey === "__ALL__" ? "active" : ""}" onclick="gmPickApp('__ALL__')">
        <div class="gm-proj-row-top">
          <span class="gm-proj-row-name">全部项目</span>
          <span class="gm-proj-cnt">${ITEMS.length}</span>
        </div>
        <div class="gm-proj-row-sub"><span>共 ${groups.length} 个可访问项目</span></div>
      </button>` + groups.map(g => {
        const title = appDisplayName(g.app, g.project, g.name);
        const showSlug = title.toLowerCase().replace(/[^a-z0-9]/gi, "") !== g.app.replace(/[^a-z0-9]/gi, "").toLowerCase();
        const subLeft = showSlug ? g.app : "";
        const subRight = g.latest ? fmtTime(g.latest).slice(0, 5) : "";
        return `<button class="gm-proj-row ${activeKey === g.app ? "active" : ""}" title="${esc((g.name || g.app) + " (" + g.app + ")")}" onclick="gmPickApp('${esc(g.app)}')">
          <div class="gm-proj-row-top">
            <span class="gm-proj-row-name">${esc(title)}</span>
            ${badgeFor(g)}
          </div>
          <div class="gm-proj-row-sub">
            <span class="gm-proj-row-slug">${esc(subLeft)}</span>
            <span>${esc(subRight)}</span>
          </div>
        </button>`;
      }).join("");

    const rightTitle = curGroup ? appDisplayName(curGroup.app, curGroup.project, curGroup.name) : "全部项目";
    const rightSlug = curGroup ? curGroup.app : `${groups.length} 个项目汇总`;
    const rPending = curGroup ? curGroup.pending : curItems.filter(x => Number(x.status) === 0).length;
    const rFailed = curGroup ? curGroup.failed : curItems.filter(x => [3, 11, 17].includes(Number(x.status))).length;
    const rInProg = curGroup ? curGroup.inProg : curItems.filter(x => [7, 13].includes(Number(x.status))).length;

    const emptyHint = STATUS_TAB === "pending"
      ? `✓ 当前项目没有待审核的提审资源<span class="sub">可切换到「全部」查看该项目历史发布记录</span>`
      : STATUS_TAB === "in_progress"
      ? `当前项目没有上传中或回退中的任务`
      : STATUS_TAB === "failed"
      ? `当前项目没有异常失败记录`
      : `当前筛选条件下暂无发布记录`;

    box.innerHTML = `<div class="gm-split">
      <aside class="gm-split-left">
        <div class="gm-split-lhd">
          <span>可访问项目 (${groups.length})</span>
          <button class="btn sm ghost" style="height:22px;padding:0 7px;font-size:11px" onclick="gmMapModal()" title="管理已授权的 GM 项目">项目管理</button>
        </div>
        <div class="gm-proj-nav">${leftRows}</div>
      </aside>
      <section class="gm-split-right">
        <div class="gm-split-rhd">
          <div class="gm-split-rtitle">
            <span class="gm-split-rname">${esc(rightTitle)}</span>
            <span class="gm-split-rslug">${esc(rightSlug)}</span>
          </div>
          <div class="gm-split-rmeta">
            ${rPending ? `<span class="gm-pill amber">${rPending} 待审核</span>` : ""}
            ${rFailed ? `<span class="gm-pill red">${rFailed} 异常</span>` : ""}
            ${rInProg ? `<span class="gm-pill accent">${rInProg} 进行中</span>` : ""}
            <span class="gm-pill">共 ${curItems.length} 条</span>
          </div>
        </div>
        ${curItems.length
          ? `<div class="gm-list">${curItems.map(it => renderItemHtml(it, !curGroup)).join("")}</div>`
          : `<div class="gm-empty-card" style="border:none;border-radius:0">${emptyHint}</div>`}
      </section>
    </div>`;
  }

  function render() {
    const root = document.getElementById("view-gm-review");
    if (!root) return;

    const topBar = `
      <div class="gm-env-bar">
        <div class="gm-env-left">
          <span class="gm-env-pill">⚠ GM 正式服</span>
          <span class="gm-env-note">审批通过会立即发布资源并清 CDN 缓存；所有写操作均需预览确认</span>
        </div>
        <div class="gm-env-acts">
          ${ST && ST.last_sync ? `<span class="mono gm-sync-time" title="最近同步：${esc(ST.last_sync)}">同步 ${esc(fmtTime(ST.last_sync))}</span>` : ""}
          ${ST && ST.auth_ok ? `<button class="btn sm ghost" onclick="gmAuditModal()">审计日志</button><button class="btn sm" onclick="gmManualRefresh()">${ST.syncing ? "同步中…" : "刷新"}</button><button class="btn sm ghost" onclick="gmLogout()">退出授权</button>` : ""}
        </div>
      </div>`;

    if (!ST || !ST.auth_ok) {
      const reauth = ST && ST.needs_reauth;
      root.innerHTML = `<div class="gm-page">${topBar}
        <div class="panel">
          <div class="panel-bd" style="padding:36px 24px;text-align:center">
            <div style="font-size:15.5px;font-weight:600;margin-bottom:8px">${reauth ? "GM 正式服登录已过期" : "尚未授权 GM 正式服"}</div>
            <div style="font-size:12.5px;color:var(--ink-2);max-width:520px;margin:0 auto 18px;line-height:1.65">
              CSM 通过独立 OAuth 2.0 (PKCE) 直连 <code>gm-prod</code> MCP，凭证仅保存在本机数据目录（权限 0600），不与 Claude Code 共享。仅 <code>super / dev / qa</code> 角色可使用动态资源发布审核。
            </div>
            <button class="btn primary" onclick="gmStartOAuth()">${reauth ? "重新 SSO 登录授权" : "SSO 登录授权 GM 正式服"}</button>
            <div id="gmAuthMsg" style="margin-top:12px;font-size:12px;color:var(--ink-2)"></div>
            ${LAST_ERR ? `<div class="gm-warn-box" style="max-width:560px;margin:14px auto 0;text-align:left">${esc(LAST_ERR)}</div>` : ""}
          </div>
        </div></div>`;
      return;
    }

    const totalPending = APPS.reduce((s, a) => s + (a.pending || 0), 0);
    const totalFailed = APPS.reduce((s, a) => s + (a.failed || 0), 0);
    const totalInProg = APPS.reduce((s, a) => s + (a.in_progress || 0), 0);
    const totalRecords = APPS.reduce((s, a) => s + (a.total || 0), 0);
    const sysErr = LAST_ERR || (ST && ST.last_error) || "";

    const kpiRow = `
      <div class="gm-kpi-row">
        <button class="gm-kpi ${STATUS_TAB === "pending" ? "active" : ""}" onclick="gmSetTab('pending')">
          <div class="gm-kpi-lbl"><span>待审核</span><span>${totalPending ? "需处理" : "已清空"}</span></div>
          <div class="gm-kpi-num ${totalPending ? "amber" : ""}">${totalPending}</div>
          <div class="gm-kpi-sub">等待审批的提审资源</div>
        </button>
        <button class="gm-kpi ${STATUS_TAB === "in_progress" ? "active" : ""}" onclick="gmSetTab('in_progress')">
          <div class="gm-kpi-lbl"><span>进行中</span><span>上传 / 回退</span></div>
          <div class="gm-kpi-num ${totalInProg ? "accent" : ""}">${totalInProg}</div>
          <div class="gm-kpi-sub">后台执行中的任务</div>
        </button>
        <button class="gm-kpi ${STATUS_TAB === "failed" ? "active" : ""}" onclick="gmSetTab('failed')">
          <div class="gm-kpi-lbl"><span>异常失败</span><span>最近缓存</span></div>
          <div class="gm-kpi-num ${totalFailed ? "red" : ""}">${totalFailed}</div>
          <div class="gm-kpi-sub">审批 / 上传 / 回退失败</div>
        </button>
        <button class="gm-kpi ${STATUS_TAB === "all" ? "active" : ""}" onclick="gmSetTab('all')">
          <div class="gm-kpi-lbl"><span>可访问项目</span><span>共 ${totalRecords} 条</span></div>
          <div class="gm-kpi-num">${APPS.length}</div>
          <div class="gm-kpi-sub">${HIDDEN_APPS ? `已自动隐藏 ${HIDDEN_APPS} 个不可访问项目` : "点击查看全部发布记录"}</div>
        </button>
      </div>`;

    const sortedApps = APPS.slice().sort((a, b) => {
      const ta = tsMs(a.latest_updated_at || "");
      const tb = tsMs(b.latest_updated_at || "");
      if (tb !== ta) return tb - ta;
      return (a.project || a.app).localeCompare(b.project || b.app);
    });
    const appsHtml = (GROUP_MODE === "time" && sortedApps.length)
      ? `<div class="gm-apps-row">
          <button class="gm-app-chip ${!SEL_APP || SEL_APP === "__ALL__" ? "active" : ""}" onclick="gmPickApp('')">全部 (${sortedApps.length})</button>
          ${sortedApps.map(a => {
            const label = appDisplayName(a.app, a.project, a.name);
            const cnt = (a.pending || 0) + (a.failed || 0);
            const cntCls = a.failed ? "cnt red" : "cnt";
            const tip = `${a.name || a.app} (${a.app})`;
            return `<button class="gm-app-chip ${SEL_APP === a.app ? "active" : ""}" title="${esc(tip)}" onclick="gmPickApp('${esc(a.app)}')">
              <span>${esc(label)}</span>${cnt ? `<span class="${cntCls}">${cnt}</span>` : ""}
            </button>`;
          }).join("")}
          <span class="gm-apps-end">
            <button class="btn sm ghost" onclick="gmMapModal()" title="管理已授权的 GM 项目">项目管理</button>
          </span>
        </div>`
      : "";

    const hasFilter = Boolean(F_PLAT || F_CODE.trim() || F_APPLICANT.trim());

    root.innerHTML = `<div class="gm-page">
      ${topBar}
      ${kpiRow}
      <div class="gm-toolbar-panel">
        <div class="gm-hd-row">
          <div class="gm-hd-left">
            <div class="seg" id="gmGroupSeg" title="切换列表排版方式">
              <button class="${GROUP_MODE === "project" ? "active" : ""}" onclick="gmSetGroupMode('project')">按项目</button>
              <button class="${GROUP_MODE === "time" ? "active" : ""}" onclick="gmSetGroupMode('time')">按时间</button>
            </div>
            <span style="font-size:12px;color:var(--ink-3)">${{ pending: "筛选：待审核", in_progress: "筛选：进行中", failed: "筛选：异常失败", all: "筛选：全部记录" }[STATUS_TAB] || ""}</span>
          </div>
          <div class="gm-filters">
            <select class="select" style="width:104px" onchange="gmSetPlat(this.value)">
              <option value="" ${!F_PLAT ? "selected" : ""}>全部平台</option>
              <option value="iphone" ${F_PLAT === "iphone" ? "selected" : ""}>iOS</option>
              <option value="android" ${F_PLAT === "android" ? "selected" : ""}>Android</option>
            </select>
            <input class="input" style="width:84px" placeholder="Code 号" value="${esc(F_CODE)}" oninput="gmSetCode(this.value)" onkeydown="if(event.key==='Enter')gmReloadList()">
            <input class="input" style="width:106px" placeholder="申请人" value="${esc(F_APPLICANT)}" oninput="gmSetApplicant(this.value)" onkeydown="if(event.key==='Enter')gmReloadList()">
            <button class="btn sm" onclick="gmReloadList()">筛选</button>
            ${hasFilter ? `<button class="btn sm ghost" onclick="gmResetFilters()">重置</button>` : ""}
          </div>
        </div>
        ${appsHtml}
      </div>
      ${sysErr ? `<div class="gm-warn-box">${esc(sysErr)}</div>` : ""}
      <div id="gmListBody"></div>
    </div>`;
    renderListOnly();
  }

  function renderListOnly() {
    const box = document.getElementById("gmListBody");
    if (!box) return;
    if (LOADING) {
      box.innerHTML = `<div class="gm-empty-card">正在读取列表…</div>`;
      return;
    }
    if (GROUP_MODE === "project") {
      renderSplitByProject(box);
      return;
    }
    if (!ITEMS.length) {
      const hint = STATUS_TAB === "pending"
        ? `✓ 当前没有待审核的提审资源<span class="sub">可切换到「全部」查看各项目近期发布记录，或点右上角「刷新」重新拉取</span>`
        : STATUS_TAB === "in_progress"
        ? `当前没有上传中或回退中的任务`
        : STATUS_TAB === "failed"
        ? `当前筛选范围内没有异常失败记录`
        : `当前筛选条件下暂无发布记录`;
      box.innerHTML = `<div class="gm-empty-card">${hint}</div>`;
      return;
    }
    box.innerHTML = `<section class="gm-group"><div class="gm-list">${ITEMS.map(it => renderItemHtml(it, !SEL_APP || SEL_APP === "__ALL__")).join("")}</div></section>`;
  }

  function parseChangedFiles(diff) {
    const raw = (diff && Array.isArray(diff.changed_files)) ? diff.changed_files : [];
    const out = [];
    for (const line of raw) {
      const s = String(line || "").trim();
      if (!s) continue;
      if (s.startsWith("新增 ")) {
        out.push({ kind: "add", tag: "新增", path: s.slice(3).trim() });
      } else if (s.startsWith("修改 ") || s.startsWith("变更 ") || s.startsWith("有变化 ")) {
        const idx = s.indexOf(" ");
        out.push({ kind: "mod", tag: "有变化", path: s.slice(idx + 1).trim() });
      } else if (s.startsWith("仅线上有 ") || s.startsWith("仅目标有 ") || s.startsWith("删除 ")) {
        const idx = s.indexOf(" ");
        out.push({ kind: "del", tag: s.slice(0, idx), path: s.slice(idx + 1).trim() });
      } else {
        out.push({ kind: "mod", tag: "变更", path: s });
      }
    }
    return out;
  }

  function inferAllowedActions(rootDetail, pub, fallbackStatus, fallbackScene) {
    const rawAllow = (rootDetail && (rootDetail.allowed_actions || rootDetail.available_actions || rootDetail.actions))
      || (pub && (pub.allowed_actions || pub.available_actions || pub.actions));
    if (Array.isArray(rawAllow) && rawAllow.length) {
      return rawAllow.map(x => String(x).toLowerCase()).filter(x => ACTION_META[x]);
    }
    const st = Number(pub && pub.status !== undefined ? pub.status : fallbackStatus);
    const sc = String((pub && pub.scene) || fallbackScene || "").toLowerCase();
    const out = [];
    if (st === 0) out.push("approve", "reject", "delete");
    else if (st === 3) out.push("delete");
    else if (st === 9 && sc === "hot") out.push("rollback");
    return out;
  }

  function buildDetailBody(appSlug, pubId, rootD, pub, diff, notes, uploadTiming, diffLoading, diffError) {
    const st = Number(pub.status !== undefined ? pub.status : -1);
    const scene = String(pub.scene || pub.type || "").toLowerCase();
    const diffUrl = safeHttpUrl(pub.diff_url || (rootD && rootD.diff_url));
    const failReason = String(pub.fail_reason || (rootD && rootD.fail_reason) || "").trim();
    const appMeta = APPS.find(a => a.app === appSlug) || {};
    const projTitle = appDisplayName(appSlug, appMeta.project, appMeta.name);

    const hasCdnDur = uploadTiming && uploadTiming.upload_duration_sec != null;
    const isDingTalk = uploadTiming && uploadTiming.source === "dingtalk_cdn";
    const cycleDur = st !== 0 ? fmtDuration(pub.created_at || pub.create_time, pub.updated_at || pub.update_time) : "";
    const durHtml = hasCdnDur
      ? `<span style="color:var(--green)"><strong>${esc(fmtSec(uploadTiming.upload_duration_sec))}</strong></span> <span style="font-size:11px;color:var(--ink-3)">${isDingTalk ? `（审批通过 → 钉钉 CDN 清缓存通知 ${esc(uploadTiming.cdn_done_at || "")}）` : "（由 CSM 实测审批 → 完成）"}</span>`
      : st === 0
      ? `<span style="color:var(--ink-3)">待审核中</span>`
      : `<span style="color:var(--ink-2)">${esc(cycleDur || "—")}</span> <span style="font-size:11px;color:var(--ink-3)">（提交 → 审批；未匹配到钉钉 CDN 清缓存通知）</span>`;

    const changedEntries = parseChangedFiles(diff);
    const hasDiffObj = Boolean(diff && diff.available !== false);
    const dTotal = diff && diff.total_files != null ? Number(diff.total_files) : null;
    const dAdd = diff && diff.add != null ? Number(diff.add) : 0;
    const dMod = diff && diff.modified != null ? Number(diff.modified) : 0;
    const dOnly = diff && diff.only_on_target != null ? Number(diff.only_on_target) : 0;
    const dUnch = diff && diff.unchanged != null ? Number(diff.unchanged) : 0;
    const dChangedTotal = dAdd + dMod + dOnly;
    const isTruncated = Boolean(diff && (diff.changed_files_truncated || dChangedTotal > changedEntries.length));

    let diffSection = "";
    if (diffLoading) {
      diffSection = `<div style="margin-top:12px;padding:14px;border-radius:8px;border:1px solid var(--border);background:var(--surface-2);font-size:12px;color:var(--ink-2)">正在从 GM 正式服读取文件差异统计…（终态记录首次读取后将本地缓存，下次秒开）</div>`;
    } else if (diffError) {
      diffSection = `<div class="gm-warn-box" style="margin-top:12px">文件差异读取失败：${esc(diffError)}${diffUrl ? `\n你仍可直接下载完整 CSV 差异报告查看。` : ""}</div>`;
    } else if (hasDiffObj) {
      const statsHtml = `<div class="gm-diff-stats">
        <div class="gm-dstat"><span class="l">总文件数</span><span class="v mono">${dTotal != null ? dTotal.toLocaleString() : "—"}</span></div>
        <div class="gm-dstat"><span class="l">新增</span><span class="v mono ${dAdd > 0 ? "green" : ""}">${dAdd.toLocaleString()}</span></div>
        <div class="gm-dstat"><span class="l">有变化</span><span class="v mono ${dMod > 0 ? "amber" : ""}">${dMod.toLocaleString()}</span></div>
        <div class="gm-dstat"><span class="l">仅线上有</span><span class="v mono ${dOnly > 0 ? "red" : ""}">${dOnly.toLocaleString()}</span></div>
        <div class="gm-dstat"><span class="l">无变化</span><span class="v mono">${dUnch.toLocaleString()}</span></div>
      </div>`;
      const tabCount = (realCount, loadedCount) => (isTruncated && realCount > loadedCount) ? `${loadedCount} / ${realCount.toLocaleString()}` : (realCount || loadedCount).toLocaleString();
      const addLoaded = changedEntries.filter(x => x.kind === "add").length;
      const modLoaded = changedEntries.filter(x => x.kind === "mod").length;
      const delLoaded = changedEntries.filter(x => x.kind === "del").length;
      const listHtml = changedEntries.length
        ? `<div>
            ${isTruncated ? `<div style="margin-bottom:8px;padding:7px 10px;border-radius:7px;background:var(--surface-2);border:1px solid var(--border);font-size:11.5px;color:var(--ink-2);display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap">
              <span>接口仅返回前 <strong>${changedEntries.length}</strong> 条变更文件预览（实际共 <strong>${dChangedTotal.toLocaleString()}</strong> 条）</span>
              ${diffUrl ? `<a href="${esc(diffUrl)}" target="_blank" rel="noopener">下载完整 CSV ↗</a>` : ""}
            </div>` : ""}
            <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap">
              <div class="seg" id="gmDiffSeg">
                <button class="active" data-dk="all">全部 (${tabCount(dChangedTotal, changedEntries.length)})</button>
                <button data-dk="add">新增 (${tabCount(dAdd, addLoaded)})</button>
                <button data-dk="mod">有变化 (${tabCount(dMod, modLoaded)})</button>
                <button data-dk="del">仅线上有 (${tabCount(dOnly, delLoaded)})</button>
              </div>
              <input class="input" id="gmDiffFilter" style="height:26px;width:210px" placeholder="在当前预览中搜索路径…">
            </div>
            <div class="gm-diff-box" id="gmDiffList"></div>
          </div>`
        : (dTotal != null && dAdd === 0 && dMod === 0 && dOnly === 0)
        ? `<div style="padding:10px 12px;border-radius:8px;border:1px solid var(--green-bd);background:var(--green-bg);color:var(--green);font-size:12px">✓ 全部 ${dTotal.toLocaleString()} 个文件与正式服一致，无差异。</div>`
        : "";
      diffSection = statsHtml + listHtml;
    } else if (diff) {
      diffSection = `<div class="gm-note-box" style="margin-top:12px">${esc(diff.note || "该记录暂无可用的在线文件差异统计。")}</div>`;
    }

    const body = `
      <div class="gm-env-bar" style="margin-bottom:12px">
        <div class="gm-env-left">
          <span class="gm-env-pill">⚠ GM 正式服</span>
          <strong style="font-size:13px">${esc(projTitle)}</strong>
          <code style="font-size:11.5px;color:var(--ink-3)">${esc(appSlug)}</code>
          <span style="color:var(--ink-3)">·</span>
          <code style="font-size:11px;color:var(--ink-3)" title="完整申请 ID：${esc(pubId)}">${esc(pubId)}</code>
        </div>
        ${statusPill(st, pub.status_text || pub.status_label)}
      </div>
      ${failReason ? `<div class="gm-warn-box"><strong>失败原因：</strong>\n${esc(failReason)}</div>` : ""}
      ${notes.length ? `<div class="gm-note-box">${notes.map(n => `<div>• ${esc(n)}</div>`).join("")}</div>` : ""}
      <div class="gm-kv-grid">
        <div class="gm-kv-item"><span class="k">平台 / Code</span><span class="v mono"><strong>${esc(platDisplay(pub.platform))} #${esc(pub.code_num ?? pub.code ?? "—")}</strong></span></div>
        <div class="gm-kv-item"><span class="k">发布场景</span><span class="v">${scene === "hot" ? `<span class="gm-pill accent">热更</span>` : `<span class="gm-pill">普通</span>`} ${pub.scene_text ? `<span style="font-size:12px;color:var(--ink-3);margin-left:4px">${esc(pub.scene_text)}</span>` : ""}</span></div>
        <div class="gm-kv-item"><span class="k">申请人</span><span class="v">${esc(pub.applicant || pub.creator || pub.submitter || "—")}${pub.applicant_email ? ` <span style="color:var(--ink-3);font-size:11.5px">&lt;${esc(pub.applicant_email)}&gt;</span>` : ""}</span></div>
        <div class="gm-kv-item"><span class="k">审批人 / 意见</span><span class="v">${esc(pub.approver || pub.reviewer || "—")}${pub.approve_remark ? ` · ${esc(pub.approve_remark)}` : ""}</span></div>
        <div class="gm-kv-item"><span class="k">提交时间</span><span class="v mono">${esc(fmtFullTime(pub.created_at || pub.create_time))}</span></div>
        <div class="gm-kv-item"><span class="k">${hasCdnDur ? "审批触发时间" : "更新时间"}</span><span class="v mono">${esc(fmtFullTime(pub.updated_at || pub.update_time))}</span></div>
        ${hasCdnDur && uploadTiming.cdn_done_at ? `<div class="gm-kv-item full"><span class="k">CDN 清理完成</span><span class="v mono">${esc(uploadTiming.cdn_done_at)}${uploadTiming.cdn_chat ? ` <span style="font-size:11px;color:var(--ink-3)">· 来自「${esc(uploadTiming.cdn_chat)}」</span>` : ""}</span></div>` : ""}
        <div class="gm-kv-item full"><span class="k">${hasCdnDur ? "CDN 上传总耗时" : "审批等待周期（提交 → 审批）"}</span><span class="v mono">${durHtml}</span></div>
        <div class="gm-kv-item full"><span class="k">申请说明</span><span class="v" style="white-space:pre-wrap">${esc(pub.apply_remark || pub.remark || pub.note || "—")}</span></div>
        ${diffUrl ? `<div class="gm-kv-item full"><span class="k">完整差异报告</span><span class="v"><a href="${esc(diffUrl)}" target="_blank" rel="noopener">下载完整 CSV 差异报告 ↗</a></span></div>` : ""}
      </div>
      ${st === 7 ? `<div class="gm-prog-card" id="gmProgCard">
        <div class="gm-prog-hd">
          <strong style="color:var(--accent)">正在上传到正式资源桶 · 已用时 <span class="mono" id="gmProgElapsed">—</span></strong>
          <button class="btn sm" onclick="gmCheckProgress('${esc(appSlug)}','${esc(pubId)}',${Number(dChangedTotal || 0)})">立即检测</button>
        </div>
        <div class="gm-prog-track"><div class="gm-prog-fill indeterminate" id="gmProgFill"></div></div>
        <div class="gm-prog-sub"><span id="gmProgText">正在检测上传进度（打开期间每 10 秒自动刷新）…</span><span class="mono" id="gmProgTime"></span></div>
      </div>` : ""}
      ${diffSection}
      ${rootD ? `<details class="fold" style="margin-top:10px"><summary>查看原始 JSON</summary><pre class="gm-pre">${esc(formatJson(rootD))}</pre></details>` : ""}`;
    return { body, changedEntries, st, scene, dChangedTotal };
  }

  function wireDiffEvents(changedEntries) {
    if (!changedEntries.length) return;
    let curKey = "all";
    let cap = 200;
    const drawDiff = () => {
      const q = (document.getElementById("gmDiffFilter")?.value || "").trim().toLowerCase();
      const filt = changedEntries.filter(x => (curKey === "all" || x.kind === curKey) && (!q || x.path.toLowerCase().includes(q)));
      const box = document.getElementById("gmDiffList");
      if (!box) return;
      if (!filt.length) { box.innerHTML = `<div style="color:var(--ink-3);padding:12px;text-align:center">无匹配文件</div>`; return; }
      box.innerHTML = filt.slice(0, cap).map(x => `<div class="gm-diff-line"><span class="gm-diff-tag ${x.kind}">${esc(x.tag)}</span><span class="gm-diff-path">${esc(x.path)}</span></div>`).join("")
        + (filt.length > cap ? `<div style="padding:8px;text-align:center"><button class="btn sm" id="gmDiffMore">显示更多（剩余 ${filt.length - cap}）</button></div>` : "");
      const moreBtn = document.getElementById("gmDiffMore");
      if (moreBtn) moreBtn.onclick = () => { cap += 200; drawDiff(); };
    };
    document.querySelectorAll("#gmDiffSeg button").forEach(b => {
      b.onclick = () => {
        curKey = b.dataset.dk;
        cap = 200;
        document.querySelectorAll("#gmDiffSeg button").forEach(x => x.classList.toggle("active", x === b));
        drawDiff();
      };
    });
    const fi = document.getElementById("gmDiffFilter");
    if (fi) fi.oninput = () => { cap = 200; drawDiff(); };
    drawDiff();
  }

  async function openDetail(appSlug, pubId, forceRefresh) {
    clearTimers();
    const mySeq = ++_detailSeq;
    const cachedItem = ITEMS.find(x => x.app === appSlug && x.id === pubId);
    if (cachedItem && !forceRefresh) {
      // 0ms 秒开基本信息，后台静默补齐文件差异
      const pub0 = cachedItem.raw || cachedItem;
      const init = buildDetailBody(appSlug, pubId, null, pub0, null, [], cachedItem.upload_timing || null, true, "");
      const actions0 = inferAllowedActions(null, pub0, init.st, init.scene);
      const foot0 = `<button class="btn" onclick="closeModal()">关闭</button>${actions0.map(act => `<button class="btn ${ACTION_META[act].btnCls}" onclick="gmOpenPreviewForm('${esc(appSlug)}','${esc(pubId)}','${act}')">${ACTION_META[act].label}</button>`).join("")}`;
      openModal("GM 正式服 · 资源发布详情", init.body, foot0, "wide");
    } else {
      openModal("GM 正式服 · 资源发布详情", `<div class="gm-empty-card" style="border:none">正在读取详情与文件差异…</div>`, "", "wide");
    }

    let res;
    try {
      res = await api(`/api/gm/publish?app=${encodeURIComponent(appSlug)}&id=${encodeURIComponent(pubId)}${forceRefresh ? "&refresh=1" : ""}`);
    } catch (e) {
      if (mySeq !== _detailSeq) return;
      if (cachedItem) {
        const pub0 = cachedItem.raw || cachedItem;
        const failView = buildDetailBody(appSlug, pubId, null, pub0, null, [], cachedItem.upload_timing || null, false, e.message);
        replaceModal("GM 正式服 · 资源发布详情", failView.body, `<button class="btn" onclick="closeModal()">关闭</button><button class="btn" onclick="gmOpenDetail('${esc(appSlug)}','${esc(pubId)}',true)">重试读取差异</button>`, "wide");
      } else {
        replaceModal("GM 正式服 · 资源发布详情", `<div class="gm-warn-box">读取失败：${esc(e.message)}</div>`, `<button class="btn" onclick="closeModal()">关闭</button>`, "wide");
      }
      return;
    }
    if (mySeq !== _detailSeq) return;
    const rootD = res.detail || {};
    const pub = (rootD.publish && typeof rootD.publish === "object") ? rootD.publish : rootD;
    const diff = (rootD.diff && typeof rootD.diff === "object") ? rootD.diff : null;
    const notes = Array.isArray(rootD.notes) ? rootD.notes.filter(Boolean) : [];
    const view = buildDetailBody(appSlug, pubId, rootD, pub, diff, notes, res.upload_timing || null, false, "");
    const actions = inferAllowedActions(rootD, pub, view.st, view.scene);
    const foot = `
      <button class="btn ghost" onclick="gmOpenDetail('${esc(appSlug)}','${esc(pubId)}',true)" title="忽略本地缓存重新拉取">重新拉取</button>
      <button class="btn" onclick="closeModal()">关闭</button>
      ${actions.map(act => `<button class="btn ${ACTION_META[act].btnCls}" onclick="gmOpenPreviewForm('${esc(appSlug)}','${esc(pubId)}','${act}')">${ACTION_META[act].label}</button>`).join("")}`;
    replaceModal("GM 正式服 · 资源发布详情", view.body, foot, "wide");
    wireDiffEvents(view.changedEntries);
    if (view.st === 7) {
      const hintTotal = view.dChangedTotal || 0;
      const startRef = (res.upload_timing && res.upload_timing.approved_at)
        ? new Date(res.upload_timing.approved_at * 1000).toISOString()
        : (pub.updated_at || pub.update_time || pub.created_at);
      const tickElapsed = () => {
        const el = document.getElementById("gmProgElapsed");
        if (!el) return;
        const d = fmtDuration(startRef, new Date().toISOString());
        if (d) el.textContent = d;
      };
      tickElapsed();
      checkProgress(appSlug, pubId, hintTotal, startRef);
      let ticks = 0;
      _progTimer = setInterval(() => {
        if (!document.getElementById("gmProgCard") || mySeq !== _detailSeq) {
          if (_progTimer) { clearInterval(_progTimer); _progTimer = null; }
          return;
        }
        ticks += 1;
        tickElapsed();
        if (ticks % 10 === 0) checkProgress(appSlug, pubId, hintTotal, startRef);
      }, 1000);
    }
  }

  async function checkProgress(appSlug, pubId, hintTotal, startRef) {
    const txtEl = document.getElementById("gmProgText");
    const fillEl = document.getElementById("gmProgFill");
    const timeEl = document.getElementById("gmProgTime");
    if (!txtEl || !fillEl) return;
    try {
      const r = await api(`/api/gm/publish/progress?app=${encodeURIComponent(appSlug)}&id=${encodeURIComponent(pubId)}`);
      const pp = parseProgress(r.progress, hintTotal);
      if (pp.pct != null) {
        fillEl.className = "gm-prog-fill";
        fillEl.style.width = `${pp.pct}%`;
      } else {
        fillEl.className = "gm-prog-fill indeterminate";
        fillEl.style.width = "";
      }

      // 计算上传速率与预计剩余时间（ETA）
      const nowMs = Date.now();
      const startMs = tsMs(startRef || "");
      const elapsedSec = startMs > 0 ? Math.max(0, (nowMs - startMs) / 1000) : 0;
      const sampleKey = `${appSlug}:${pubId}`;
      const prev = _progSamples[sampleKey];
      let rate = 0;
      if (pp.remaining != null && prev && prev.remaining > pp.remaining && nowMs - prev.atMs >= 2000) {
        rate = (prev.remaining - pp.remaining) / ((nowMs - prev.atMs) / 1000);
      } else if (pp.uploaded != null && pp.uploaded > 0 && elapsedSec >= 5) {
        rate = pp.uploaded / elapsedSec;
      }
      if (pp.remaining != null) {
        _progSamples[sampleKey] = { atMs: nowMs, remaining: pp.remaining };
      }
      const etaSec = (rate > 0 && pp.remaining != null && pp.remaining > 0) ? Math.round(pp.remaining / rate) : null;

      const parts = [];
      if (pp.pct != null) parts.push(`<strong>${pp.pct}%</strong>`);
      if (pp.uploaded != null && pp.total != null) parts.push(`已完成 ${pp.uploaded.toLocaleString()} / ${pp.total.toLocaleString()} 个文件`);
      if (pp.remaining != null) parts.push(`剩余 <strong>${pp.remaining.toLocaleString()}</strong> 个`);
      if (etaSec != null) parts.push(`预计剩余约 <strong>${esc(fmtSec(etaSec))}</strong>`);
      else if (pp.remaining != null && pp.remaining > 0) parts.push(`正在估算剩余时间…`);
      if (rate > 0) parts.push(`${rate >= 1 ? rate.toFixed(1) : rate.toFixed(2)} 个/秒`);
      if (pp.active === false) parts.push(`当前未检测到活跃上传进程`);
      if (pp.text) parts.push(esc(pp.text));
      txtEl.innerHTML = parts.length ? parts.join(" · ") : esc(formatJson(r.progress));
      const d = new Date();
      const pad = n => String(n).padStart(2, "0");
      if (timeEl) timeEl.textContent = `检测于 ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
    } catch (e) {
      // 如果后端提示「非上传中状态」，说明刚传完或状态已变，自动刷新详情与列表
      if (/非上传中/.test(e.message)) {
        if (_progTimer) { clearInterval(_progTimer); _progTimer = null; }
        loadGmReview(false);
        openDetail(appSlug, pubId, true);
        return;
      }
      txtEl.textContent = "检测失败：" + e.message;
    }
  }

  function openPreviewForm(appSlug, pubId, action) {
    clearTimers();
    const meta = ACTION_META[action];
    const body = `
      <div class="gm-warn-box"><strong>⚠ GM 正式服 · ${meta.label}</strong><br>${esc(meta.warn)}<br>下一步会先调用 <code>preview</code> 做只读校验，确认影响与警告后再正式执行。</div>
      ${meta.needRemark ? `<label style="display:block;font-size:12px;color:var(--ink-2);margin-top:8px">审批备注（可选，最多 200 字）</label>
        <textarea class="textarea" id="gmActionRemark" maxlength="200" placeholder="填写审核意见…" style="min-height:76px;margin-top:6px"></textarea>` : ""}`;
    const foot = `
      <button class="btn" onclick="gmOpenDetail('${esc(appSlug)}','${esc(pubId)}')">返回详情</button>
      <button class="btn primary" id="gmDoPreviewBtn" onclick="gmRunPreview('${esc(appSlug)}','${esc(pubId)}','${action}')">生成预览</button>`;
    replaceModal(`GM 正式服 · ${meta.label}（第 1 步：预览）`, body, foot, "narrow");
  }

  async function runPreview(appSlug, pubId, action) {
    const btn = document.getElementById("gmDoPreviewBtn");
    const remark = (document.getElementById("gmActionRemark")?.value || "").trim();
    if (btn) { btn.disabled = true; btn.textContent = "正在生成预览…"; }
    let pv;
    try {
      pv = await post("/api/gm/publish/preview", { app: appSlug, id: pubId, action, remark });
    } catch (e) {
      replaceModal(`GM 正式服 · 预览失败`, `<div class="gm-warn-box">${esc(e.message)}</div>`,
        `<button class="btn" onclick="gmOpenDetail('${esc(appSlug)}','${esc(pubId)}')">返回详情</button>`, "narrow");
      return;
    }
    const meta = ACTION_META[action];
    const warningsTxt = formatJson(pv.warnings);
    const changesTxt = formatJson(pv.changes);
    const impactTxt = formatJson(pv.impact);
    const needCheck = Boolean(meta.danger);
    const body = `
      <div class="gm-env-bar" style="margin-bottom:8px">
        <div class="gm-env-left"><span class="gm-env-pill">⚠ GM 正式服</span><span>${meta.label} · Plan <code>${esc(pv.plan_id)}</code></span></div>
        <div>有效期 <span class="gm-countdown" id="gmPlanCd">10:00</span></div>
      </div>
      ${impactTxt ? `<div style="font-size:12px;color:var(--ink-2);margin-top:6px">影响范围（原样展示）：</div><pre class="gm-pre">${esc(impactTxt)}</pre>` : ""}
      ${changesTxt ? `<div style="font-size:12px;color:var(--ink-2);margin-top:6px">变更内容（原样展示）：</div><pre class="gm-pre">${esc(changesTxt)}</pre>` : ""}
      ${warningsTxt ? `<div class="gm-warn-box"><strong>警告（原样展示）：</strong><pre class="gm-pre" style="margin:4px 0 0">${esc(warningsTxt)}</pre></div>` : ""}
      ${!impactTxt && !changesTxt && !warningsTxt ? `<pre class="gm-pre">${esc(formatJson(pv.preview))}</pre>` : ""}
      ${needCheck ? `<label class="gm-confirm-row"><input type="checkbox" id="gmConfirmChk" onchange="document.getElementById('gmApplyBtn').disabled=!this.checked"><span>我已核对以上影响和警告，确认在 <strong>GM 正式服</strong> 执行「${meta.label}」</span></label>` : ""}`;
    const foot = `
      <button class="btn" onclick="gmOpenDetail('${esc(appSlug)}','${esc(pubId)}')">取消</button>
      <button class="btn ${meta.btnCls}" id="gmApplyBtn" ${needCheck ? "disabled" : ""} onclick="gmRunApply('${esc(pv.plan_id)}','${esc(appSlug)}','${esc(pubId)}','${action}')">确认执行</button>`;
    replaceModal(`GM 正式服 · ${meta.label}（第 2 步：确认执行）`, body, foot, "wide");

    const expMs = (pv.expires_at || (Date.now() / 1000 + 600)) * 1000;
    const tick = () => {
      const left = Math.max(0, Math.floor((expMs - Date.now()) / 1000));
      const el = document.getElementById("gmPlanCd");
      if (el) el.textContent = `${String(Math.floor(left / 60)).padStart(2, "0")}:${String(left % 60).padStart(2, "0")}`;
      if (left <= 0) {
        clearTimers();
        const ab = document.getElementById("gmApplyBtn");
        if (ab) ab.disabled = true;
      }
    };
    tick();
    _cdTimer = setInterval(tick, 1000);
  }

  async function runApply(planId, appSlug, pubId, action) {
    clearTimers();
    const btn = document.getElementById("gmApplyBtn");
    if (btn) { btn.disabled = true; btn.textContent = "执行中（不自动重试）…"; }
    let r;
    try {
      const resp = await fetch("/api/gm/publish/apply", {
        method: "POST",
        cache: "no-store",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ plan_id: planId, confirm: true }),
      });
      r = await resp.json().catch(() => ({ ok: false, error: `HTTP ${resp.status}` }));
    } catch (e) {
      r = { ok: false, error: e.message };
    }
    if (r.ok) {
      replaceModal(
        `GM 正式服 · ${ACTION_META[action].label}已提交`,
        `<div style="font-size:13px;color:var(--green);margin-bottom:8px">✓ 已提交执行（发布/回退在后台进行，返回成功仅表示已开始，请稍后刷新详情核对最终结果）。</div><pre class="gm-pre">${esc(formatJson(r.result))}</pre>`,
        `<button class="btn primary" onclick="gmOpenDetail('${esc(appSlug)}','${esc(pubId)}')">查看详情</button>`,
        "wide"
      );
      toast(`GM 正式服：${ACTION_META[action].label}已提交`);
    } else {
      replaceModal(
        `GM 正式服 · 执行未成功`,
        `<div class="gm-warn-box"><strong>操作未成功，且不会自动重试。</strong><br>${esc(r.error || r.msg || "未知错误")}</div><div style="font-size:12px;color:var(--ink-2)">请先查看申请当前状态确认线上情况，如需再次操作请重新生成预览。</div>`,
        `<button class="btn" onclick="gmOpenDetail('${esc(appSlug)}','${esc(pubId)}')">查看详情</button>`,
        "narrow"
      );
    }
    loadGmReview(false);
  }

  let _mapApps = [];
  let _hiddenFoldOpen = false;

  function renderMapModal() {
    const visibleApps = _mapApps.filter(a => !a.user_hidden);
    const hiddenApps = _mapApps.filter(a => a.user_hidden);

    const rows = visibleApps.map(a => {
      const appEsc = esc(a.app);
      const shown = a.label || a.display_name || a.name || a.app;
      const latestTxt = a.latest_updated_at ? fmtTime(a.latest_updated_at) : "—";
      return `<tr>
        <td>
          <div style="font-weight:600;color:var(--ink)">${esc(shown)}</div>
          <div class="mono" style="font-size:11px;color:var(--ink-3)">${appEsc}${a.label && a.name && a.name !== a.label ? ` · 原名 ${esc(a.name)}` : ""}</div>
        </td>
        <td class="mono" style="color:var(--ink-2)">${Number(a.total || 0)} 条</td>
        <td class="mono" style="color:var(--ink-3)">${esc(latestTxt)}</td>
        <td style="white-space:nowrap;text-align:right">
          <button class="btn sm ghost" onclick="gmEditProjectModal('${appEsc}')">编辑</button>
          <button class="btn sm subtle-danger" onclick="gmSetAppHidden('${appEsc}', true)">移除</button>
        </td>
      </tr>`;
    }).join("");

    const hiddenHtml = hiddenApps.length
      ? `<details class="fold" id="gmHiddenFold" style="margin-top:12px" ${_hiddenFoldOpen ? "open" : ""}>
          <summary>已移除的项目（${hiddenApps.length}）</summary>
          <table class="tbl" style="margin-top:6px"><tbody>${hiddenApps.map(a => `<tr>
            <td>
              <div style="font-weight:500">${esc(a.label || a.display_name || a.name || a.app)}</div>
              <div class="mono" style="font-size:11px;color:var(--ink-3)">${esc(a.app)}</div>
            </td>
            <td style="text-align:right"><button class="btn sm" onclick="gmSetAppHidden('${esc(a.app)}', false)">恢复显示</button></td>
          </tr>`).join("")}</tbody></table>
        </details>`
      : "";

    replaceModal(
      "GM 项目管理",
      `<div style="font-size:12px;color:var(--ink-2);margin-bottom:10px;display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap">
        <span>当前显示 ${visibleApps.length} 个已授权的 GM 正式服项目${HIDDEN_APPS ? `（已自动过滤 ${HIDDEN_APPS} 个不可访问项目）` : ""}。</span>
        <button class="btn sm" onclick="gmRefreshAuthApps()">刷新授权目录</button>
      </div>
      <table class="tbl"><thead><tr><th>项目 / app 标识</th><th>记录数</th><th>最近更新</th><th style="text-align:right">操作</th></tr></thead><tbody>${rows || `<tr><td colspan="4" style="text-align:center;color:var(--ink-3);padding:18px">暂无显示中的项目</td></tr>`}</tbody></table>
      ${hiddenHtml}`,
      `<button class="btn primary" onclick="closeModal()">完成</button>`,
      "wide"
    );
    const fold = document.getElementById("gmHiddenFold");
    if (fold) fold.addEventListener("toggle", () => { _hiddenFoldOpen = fold.open; });
  }

  function showMapOrReplace(title, body, foot, size) {
    const root = document.getElementById("modalRoot");
    if (root && !root.hidden && root.firstElementChild) {
      replaceModal(title, body, foot, size);
    } else {
      openModal(title, body, foot, size);
    }
  }

  async function openMapModal(useCached) {
    if (useCached && _mapApps.length) {
      renderMapModal();
      return;
    }
    showMapOrReplace("GM 项目管理", `<div class="gm-empty-card" style="border:none">读取中…</div>`, "", "wide");
    try {
      const ar = await api("/api/gm/apps?include_hidden=1");
      _mapApps = ar.apps || [];
    } catch (e) {
      replaceModal("GM 项目管理", `<div class="gm-warn-box">${esc(e.message)}</div>`, `<button class="btn" onclick="closeModal()">关闭</button>`, "wide");
      return;
    }
    renderMapModal();
  }

  async function refreshAuthApps() {
    showMapOrReplace("GM 项目管理", `<div class="gm-empty-card" style="border:none">正在重新拉取已授权的 GM 项目目录…</div>`, "", "wide");
    try {
      const ar = await api("/api/gm/apps?include_hidden=1&refresh=1");
      _mapApps = ar.apps || [];
      APPS = _mapApps.filter(a => !a.user_hidden);
      renderMapModal();
      render();
      toast("已刷新授权目录");
    } catch (e) {
      replaceModal("GM 项目管理", `<div class="gm-warn-box">${esc(e.message)}</div>`, `<button class="btn" onclick="gmMapModal(true)">返回</button>`, "wide");
    }
  }

  function openEditProjectModal(appSlug) {
    const item = _mapApps.find(a => a.app === appSlug) || { app: appSlug, name: appSlug, label: "" };
    const body = `
      <div style="display:flex;flex-direction:column;gap:10px;font-size:12.5px">
        <div style="color:var(--ink-3);font-size:12px">GM app 标识：<code style="color:var(--ink)">${esc(item.app)}</code>（后台原名：${esc(item.name || item.app)}）</div>
        <label style="display:flex;flex-direction:column;gap:4px"><span style="color:var(--ink-2)">自定义显示名称（留空恢复默认）</span>
          <input class="input" id="gmProjLabel" value="${esc(item.label || "")}" placeholder="${esc(item.name || item.app)}"></label>
      </div>`;
    const foot = `
      <button class="btn" onclick="gmMapModal(true)">取消</button>
      <button class="btn primary" id="gmProjSaveBtn" onclick="gmSaveProjectForm('${esc(appSlug)}')">保存</button>`;
    replaceModal(`编辑项目显示名称`, body, foot, "narrow");
  }

  async function saveProjectForm(appSlug) {
    const label = (document.getElementById("gmProjLabel")?.value || "").trim();
    const btn = document.getElementById("gmProjSaveBtn");
    if (btn) btn.disabled = true;
    try {
      const r = await post("/api/gm/apps/label", { app: appSlug, label });
      _mapApps = r.apps || _mapApps.map(a => a.app === appSlug ? { ...a, label, display_name: label || a.project || a.name || a.app } : a);
      APPS = _mapApps.filter(a => !a.user_hidden);
      renderMapModal();
      render();
      toast(label ? `已将显示名称改为「${label}」` : `已恢复默认显示名称`);
    } catch (e) {
      toast("保存失败：" + e.message, 4500);
      if (btn) btn.disabled = false;
    }
  }

  async function setAppHidden(appSlug, hidden) {
    try {
      const r = await post("/api/gm/apps/hide", { app: appSlug, hidden: Boolean(hidden) });
      // 直接用接口返回的最新列表即时重绘，零额外等待
      _mapApps = r.apps || _mapApps.map(a => a.app === appSlug ? { ...a, user_hidden: Boolean(hidden) } : a);
      APPS = _mapApps.filter(a => !a.user_hidden);
      if (hidden) _hiddenFoldOpen = true;
      if (hidden && SEL_APP === appSlug) {
        SEL_APP = "";
        localStorage.removeItem("gm_sel_app");
      }
      renderMapModal();
      applyLocalFilters();
      render();
      toast(hidden ? `已移除 ${appSlug}` : `已恢复显示 ${appSlug}`);
      loadList(true);
    } catch (e) {
      toast("操作失败：" + e.message, 4000);
    }
  }

  async function openAuditModal() {
    openModal("GM 正式服 · 本地审批审计日志", `<div class="gm-empty-card" style="border:none">读取中…</div>`, "", "wide");
    try {
      const r = await api("/api/gm/audit?limit=50");
      const items = r.items || [];
      if (!items.length) {
        replaceModal("GM 正式服 · 本地审批审计日志", `<div class="gm-empty-card" style="border:none">暂无本地操作记录</div>`, `<button class="btn" onclick="closeModal()">关闭</button>`, "wide");
        return;
      }
      replaceModal("GM 正式服 · 本地审批审计日志",
        `<table class="tbl"><thead><tr><th>时间</th><th>项目</th><th>ID</th><th>操作</th><th>结果</th><th>备注 / 错误</th></tr></thead><tbody>${items.map(x => `<tr>
          <td class="mono">${esc(fmtTime(x.time))}</td>
          <td class="mono">${esc(x.app)}</td>
          <td class="mono" style="font-size:11px">${esc(String(x.id || "").slice(-8))}</td>
          <td>${esc((ACTION_META[x.action] && ACTION_META[x.action].label) || x.action)}</td>
          <td><span class="gm-pill ${x.ok ? "green" : "red"}">${x.ok ? "已提交" : "失败"}</span></td>
          <td style="font-size:11.5px;color:var(--ink-2)">${esc(x.ok ? (x.remark || "—") : (x.error || "失败"))}</td>
        </tr>`).join("")}</tbody></table>`,
        `<button class="btn" onclick="closeModal()">关闭</button>`, "wide");
    } catch (e) {
      replaceModal("GM 正式服 · 本地审批审计日志", `<div class="gm-warn-box">${esc(e.message)}</div>`, `<button class="btn" onclick="closeModal()">关闭</button>`, "wide");
    }
  }

  // Expose handlers
  window.loadGmReview = loadGmReview;
  window.syncGmReview = syncGmReview;
  window.gmStartOAuth = startOAuth;
  window.gmLogout = logoutGm;
  window.gmManualRefresh = triggerManualRefresh;
  window.gmPickApp = slug => {
    SEL_APP = slug;
    localStorage.setItem("gm_sel_app", slug);
    applyLocalFilters();
    if (GROUP_MODE === "project") {
      renderListOnly();
    } else {
      render();
    }
  };
  window.gmSetTab = t => { STATUS_TAB = t; localStorage.setItem("gm_status_tab", t); applyLocalFilters(); render(); };
  window.gmSetGroupMode = m => { GROUP_MODE = m; localStorage.setItem("gm_group_mode", m); applyLocalFilters(); render(); };
  window.gmToggleGroup = appSlug => {
    if (COLLAPSED_GROUPS.has(appSlug)) COLLAPSED_GROUPS.delete(appSlug);
    else COLLAPSED_GROUPS.add(appSlug);
    renderListOnly();
  };
  window.gmExpandMore = appSlug => { EXPANDED_MORE.add(appSlug); renderListOnly(); };
  window.gmCollapseMore = appSlug => { EXPANDED_MORE.delete(appSlug); renderListOnly(); };
  window.gmSetPlat = v => { F_PLAT = v; applyLocalFilters(); render(); };
  window.gmSetCode = v => { F_CODE = v; };
  window.gmSetApplicant = v => { F_APPLICANT = v; };
  window.gmResetFilters = () => { F_PLAT = ""; F_CODE = ""; F_APPLICANT = ""; applyLocalFilters(); render(); };
  window.gmReloadList = () => { applyLocalFilters(); render(); };
  window.gmOpenDetail = openDetail;
  window.gmCheckProgress = checkProgress;
  window.gmOpenPreviewForm = openPreviewForm;
  window.gmRunPreview = runPreview;
  window.gmRunApply = runApply;
  window.gmMapModal = openMapModal;
  window.gmRefreshAuthApps = refreshAuthApps;
  window.gmEditProjectModal = openEditProjectModal;
  window.gmSaveProjectForm = saveProjectForm;
  window.gmSetAppHidden = setAppHidden;
  window.gmAuditModal = openAuditModal;
})();
