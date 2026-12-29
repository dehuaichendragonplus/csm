// AI 网关：极简全铺满聊天框（上：消息区，下：输入区），右上角小图标按钮独立弹出设置窗口
// 依赖 index.html 提供的 $, esc, api, post, toast, D, CUR_VIEW
(() => {
  "use strict";

  let ST = null;
  let MSGS = [];
  let TASKS = [];
  let SESS = null;
  let ACTIVE_TURN = null;
  let USAGE = null;
  let GROUPS = [];
  let QUOTE_TAG = "";
  let SYNC_GROUP = true;
  let SENDING = false;
  let PENDING_IMGS = []; // [{file, url}] 粘贴/拖拽待发送截图
  let MODAL_OPEN = false;
  let SET_TAB = "model"; // "conn" | "model" | "auth" | "usage" | "adv"
  let DRAFT = null;      // 弹窗内未保存的草稿，切 Tab 不丢数据
  let _msgSig = "";
  let _sideSig = "";
  let _rendered = false;
  // 多项目会话：侧边栏选中的会话（"" = 全部，"__general__" = 通用助手，其余为项目目录）
  let SCOPE = (() => { try { return localStorage.getItem("gw-scope") || ""; } catch (_) { return ""; } })();
  let SIDE_OPEN = (() => { try { return localStorage.getItem("gw-side") !== "0"; } catch (_) { return true; } })();
  let OVERVIEW = [];
  let APPROVALS = [];   // 待审批的高风险操作
  let ROUTE_TODAY = {}; // 今日分诊统计
  let TURNS = [];
  let _pollTimer = null;

  const ICON = {
    term: `<svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="4" width="18" height="16" rx="2"/><path d="m7 9 3 3-3 3M13 15h4"/></svg>`,
    bot: `<svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><rect x="4" y="7" width="16" height="12" rx="4"/><path d="M12 3v4M9 12.5h.01M15 12.5h.01M9.5 16c.8.6 1.6.9 2.5.9s1.7-.3 2.5-.9"/></svg>`,
    send: `<svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M22 2 11 13"/><path d="M22 2 15 22l-4-9-9-4 20-7z"/></svg>`,
    gear: `<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.85" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 1 1-4 0v-.09a1.65 1.65 0 0 0-1-1.51 1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 1 1 0-4h.09a1.65 1.65 0 0 0 1.51-1 1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06a1.65 1.65 0 0 0 1.82.33h.01a1.65 1.65 0 0 0 1-1.51V3a2 2 0 1 1 4 0v.09a1.65 1.65 0 0 0 1 1.51h.01a1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82v.01a1.65 1.65 0 0 0 1.51 1H21a2 2 0 1 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1z"/></svg>`,
    plus: `<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round"><path d="M12 5v14M5 12h14"/></svg>`,
    trash: `<svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="1.85" stroke-linecap="round" stroke-linejoin="round"><path d="M3 6h18"/><path d="M8 6V4a1 1 0 0 1 1-1h6a1 1 0 0 1 1 1v2"/><path d="M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6"/><path d="M10 11v6M14 11v6"/></svg>`,
    close: `<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M18 6 6 18M6 6l12 12"/></svg>`,
    reply: `<svg viewBox="0 0 24 24" width="12" height="12" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="9 17 4 12 9 7"/><path d="M20 18v-2a4 4 0 0 0-4-4H4"/></svg>`,
    copy: `<svg viewBox="0 0 24 24" width="12" height="12" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg>`,
    down: `<svg viewBox="0 0 24 24" width="13" height="13" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="m6 9 6 6 6-6"/></svg>`,
    side: `<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.85" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="4" width="18" height="16" rx="2"/><path d="M9 4v16"/></svg>`,
    stop: `<svg viewBox="0 0 24 24" width="12" height="12" fill="currentColor"><rect x="6" y="6" width="12" height="12" rx="2"/></svg>`,
    renew: `<svg viewBox="0 0 24 24" width="12" height="12" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 12a9 9 0 1 1-3-6.7L21 8"/><path d="M21 3v5h-5"/></svg>`,
    pin: `<svg viewBox="0 0 24 24" width="11" height="11" fill="currentColor"><path d="M16 3l5 5-3 1-4 4 1 5-2 2-4-5-5 5-1-1 5-5-5-4 2-2 5 1 4-4z"/></svg>`,
  };

  function injectStyles() {
    if (document.getElementById("gateway-styles")) return;
    const s = document.createElement("style");
    s.id = "gateway-styles";
    s.textContent = `
      body[data-view="gateway"] .content {
        padding: 0 !important;
        max-width: none !important;
        gap: 0 !important;
        height: calc(100vh - 52px);
        overflow: hidden;
      }
      body[data-view="gateway"] #view-gateway {
        height: 100%;
        gap: 0;
        min-height: 0;
      }

      /* 多项目会话：左侧会话栏 + 右侧聊天框 */
      .gw-shell { display: flex; height: 100%; width: 100%; min-height: 0; }
      .gw-side {
        width: 252px; flex-shrink: 0; display: flex; flex-direction: column; min-height: 0;
        border-right: 1px solid var(--border); background: var(--surface); transition: width .16s;
      }
      .gw-side.collapsed { width: 0; border-right: none; overflow: hidden; }
      .gw-side-hd {
        height: 44px; flex-shrink: 0; padding: 0 12px 0 16px; display: flex; align-items: center; justify-content: space-between;
        border-bottom: 1px solid var(--border); font-size: 13px; font-weight: 600; color: var(--ink); white-space: nowrap;
      }
      .gw-side-hd small { font-weight: 400; font-size: 11.5px; color: var(--ink-3); }
      .gw-side-list { flex: 1; min-height: 0; overflow-y: auto; padding: 6px; }
      .gw-side-list::-webkit-scrollbar { width: 5px; }
      .gw-side-list::-webkit-scrollbar-thumb { background: var(--border-strong); border-radius: 999px; }
      .gw-side-sec { font-size: 11px; color: var(--ink-3); padding: 10px 10px 4px; letter-spacing: .02em; }
      .gw-si {
        position: relative; display: block; width: 100%; text-align: left; border: none; background: transparent;
        padding: 8px 10px; border-radius: 8px; cursor: pointer; color: var(--ink); margin-bottom: 1px;
      }
      .gw-si:hover { background: var(--surface-hover); }
      .gw-si.on { background: rgba(0, 127, 255, 0.13); }
      [data-theme="light"] .gw-si.on { background: #e8f3ff; }
      .gw-si-top { display: flex; align-items: center; gap: 6px; min-width: 0; }
      .gw-si-dot { width: 7px; height: 7px; border-radius: 999px; background: var(--ink-3); opacity: .55; flex-shrink: 0; }
      .gw-si-dot.alive { background: #22c55e; opacity: 1; }
      .gw-si-dot.run { background: #007FFF; opacity: 1; animation: gwPulse 1.2s ease-in-out infinite; }
      @keyframes gwPulse { 0%,100% { box-shadow: 0 0 0 0 rgba(0,127,255,.55); } 50% { box-shadow: 0 0 0 4px rgba(0,127,255,0); } }
      .gw-si-name { font-size: 13px; font-weight: 600; flex: 1; min-width: 0; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
      .gw-si-pin { color: var(--amber); display: inline-flex; }
      .gw-si-badge { font-size: 10.5px; padding: 0 6px; border-radius: 999px; background: #007FFF; color: #fff; line-height: 16px; }
      .gw-si-time { font-size: 10.5px; color: var(--ink-3); font-variant-numeric: tabular-nums; flex-shrink: 0; }
      .gw-si-sub { font-size: 11.5px; color: var(--ink-3); margin-top: 3px; padding-left: 13px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
      .gw-si-sub.run { color: #3b9bff; }
      .gw-si-ops { position: absolute; right: 6px; top: 5px; display: none; gap: 3px; }
      .gw-si:hover .gw-si-ops, .gw-si:focus-within .gw-si-ops { display: inline-flex; }
      /* 操作按钮出现时，右侧的角标 / 固定图标 / 时间整体让位，避免叠在一起 */
      .gw-si:hover .gw-si-time, .gw-si:hover .gw-si-badge, .gw-si:hover .gw-si-pin,
      .gw-si:focus-within .gw-si-time, .gw-si:focus-within .gw-si-badge, .gw-si:focus-within .gw-si-pin { display: none; }
      .gw-si:hover .gw-si-name, .gw-si:focus-within .gw-si-name { padding-right: 78px; }
      .gw-si-op {
        width: 22px; height: 22px; border-radius: 6px; border: none; background: var(--surface); color: var(--ink-2);
        display: inline-flex; align-items: center; justify-content: center; cursor: pointer;
      }
      .gw-si-op:hover { color: var(--ink); background: var(--surface-hover); }
      .gw-si-op.danger:hover { color: var(--red); }
      .gw-si-task { display: flex; align-items: center; gap: 6px; font-size: 12px; color: var(--ink-2); padding: 6px 10px; border-radius: 7px; cursor: pointer; border: none; background: transparent; width: 100%; text-align: left; }
      .gw-si-task:hover { background: var(--surface-hover); }
      .gw-si-task span:last-child { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
      .gw-proj-chip { display: inline-block; margin-left: 6px; padding: 0 6px; border-radius: 5px; font-size: 10.5px; line-height: 16px; background: rgba(0,127,255,.13); color: #3b9bff; cursor: pointer; }
      .gw-think-proj { font-weight: 600; color: #3b9bff; margin-right: 6px; }
      @media (max-width: 760px) { .gw-side { position: absolute; z-index: 20; height: 100%; box-shadow: 4px 0 18px rgba(0,0,0,.25); } }

      /* 整体单一聊天框 */
      .gw-win {
        --dt-blue: #007FFF;
        --dt-blue-hover: #006EE0;
        --dt-blue-soft: rgba(0, 127, 255, 0.13);
        --dt-blue-bd: rgba(0, 127, 255, 0.30);
        --dt-user-bg: #1677ff;
        --dt-user-ink: #ffffff;
        --dt-canvas: #0b0f16;
        --dt-bot-bg: #161c27;
        --dt-comp: #10151e;
        display: flex;
        flex-direction: column;
        height: 100%;
        width: 100%;
        min-width: 0;
        flex: 1;
        min-height: 0;
        background: var(--dt-canvas);
        color: var(--ink);
        position: relative;
      }
      [data-theme="light"] .gw-win {
        --dt-blue-soft: #e8f3ff;
        --dt-blue-bd: rgba(0, 127, 255, 0.25);
        --dt-user-bg: #c9e2ff;
        --dt-user-ink: #0f172a;
        --dt-canvas: #f5f6f8;
        --dt-bot-bg: #ffffff;
        --dt-comp: #ffffff;
      }

      /* 极简顶栏（仅标题 + 状态小点 + 两个小图标按钮） */
      .gw-hd {
        height: 44px;
        padding: 0 14px 0 18px;
        display: flex;
        align-items: center;
        justify-content: space-between;
        border-bottom: 1px solid var(--border);
        background: var(--surface);
        flex-shrink: 0;
      }
      .gw-hd-l { display: flex; align-items: center; gap: 8px; min-width: 0; }
      .gw-dot { width: 7px; height: 7px; border-radius: 999px; background: var(--ink-3); flex-shrink: 0; }
      .gw-dot.on { background: #22c55e; }
      .gw-hd-name { font-size: 13.5px; font-weight: 600; color: var(--ink); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
      .gw-hd-sub { font-size: 11.5px; color: var(--ink-3); white-space: nowrap; }
      .gw-hd-r { display: flex; align-items: center; gap: 4px; flex-shrink: 0; }
      .gw-ibtn {
        width: 30px; height: 30px; border-radius: 7px;
        border: none; background: transparent; color: var(--ink-2);
        display: inline-flex; align-items: center; justify-content: center;
        cursor: pointer; position: relative; transition: background .12s, color .12s;
      }
      .gw-ibtn:hover { background: var(--surface-hover); color: var(--ink); }
      .gw-ibtn .wdot { position: absolute; top: 5px; right: 5px; width: 6px; height: 6px; border-radius: 999px; background: var(--amber); }
      .gw-stop-pill {
        height: 24px; padding: 0 10px; border-radius: 999px;
        border: 1px solid var(--red-bd); background: var(--red-bg); color: var(--red);
        font-size: 11.5px; cursor: pointer; margin-right: 4px;
      }

      /* 上半部分：聊天消息显示区 */
      .gw-msgs {
        flex: 1;
        min-height: 0;
        overflow-y: auto;
        padding: 20px 24px;
        display: flex;
        flex-direction: column;
        gap: 14px;
        background: var(--dt-canvas);
      }
      .gw-msgs::-webkit-scrollbar { width: 6px; }
      .gw-msgs::-webkit-scrollbar-thumb { background: var(--border-strong); border-radius: 999px; }

      .gw-empty { margin: auto; text-align: center; font-size: 13px; color: var(--ink-3); user-select: none; line-height: 1.8; }
      .gw-time { align-self: center; font-size: 11px; color: var(--ink-3); padding: 2px 8px; border-radius: 6px; font-variant-numeric: tabular-nums; }

      .gw-row { display: flex; align-items: flex-start; gap: 10px; max-width: 100%; }
      .gw-row.user { flex-direction: row-reverse; }
      .gw-av {
        width: 34px; height: 34px; border-radius: 8px; flex-shrink: 0;
        display: inline-flex; align-items: center; justify-content: center;
        font-size: 12px; font-weight: 600; color: #fff; user-select: none;
      }
      .gw-av.bot { background: linear-gradient(145deg, #1b8dff, #0057e7); }
      .gw-av.user { background: linear-gradient(145deg, #0ea5a4, #0284c7); }

      .gw-col { display: flex; flex-direction: column; gap: 3px; max-width: min(74%, 760px); min-width: 0; }
      .gw-row.user .gw-col { align-items: flex-end; }
      .gw-row.assistant .gw-col { align-items: flex-start; }
      .gw-name { font-size: 11px; color: var(--ink-3); padding: 0 2px; }
      .gw-bwrap { display: flex; align-items: flex-end; gap: 6px; max-width: 100%; }
      .gw-row.user .gw-bwrap { flex-direction: row-reverse; }

      .gw-bubble {
        padding: 9px 13px;
        border-radius: 4px 12px 12px 12px;
        background: var(--dt-bot-bg);
        border: 1px solid var(--border);
        color: var(--ink);
        font-size: 13.5px;
        line-height: 1.58;
        word-break: break-word;
      }
      .gw-row.user .gw-bubble {
        border-radius: 12px 4px 12px 12px;
        background: var(--dt-user-bg);
        color: var(--dt-user-ink);
        border-color: transparent;
      }
      .gw-bubble.done { border-left: 3px solid var(--green); }
      .gw-bubble.warn { border-left: 3px solid var(--amber); }
      .gw-bubble.err { border-left: 3px solid var(--red); }

      .gw-bubble p { margin: 0 0 5px; }
      .gw-bubble p:last-child { margin-bottom: 0; }
      .gw-bubble h3, .gw-bubble h4 { margin: 2px 0 6px; font-size: 13.5px; font-weight: 650; }
      .gw-bubble ul { margin: 4px 0 6px; padding-left: 18px; }
      .gw-bubble li { margin: 2px 0; }
      .gw-bubble blockquote { margin: 5px 0; padding: 4px 10px; border-left: 3px solid var(--dt-blue-bd); background: var(--dt-blue-soft); border-radius: 0 6px 6px 0; color: var(--ink-2); }
      .gw-bubble hr { border: none; border-top: 1px solid var(--border); margin: 7px 0; }
      .gw-bubble code { font-family: "IBM Plex Mono", ui-monospace, monospace; font-size: 12px; padding: 1px 4px; border-radius: 4px; background: var(--surface-2); }
      .gw-row.user .gw-bubble code { background: rgba(255,255,255,.18); color: inherit; }
      [data-theme="light"] .gw-row.user .gw-bubble code { background: rgba(0,82,180,.09); }

      .gw-code { margin: 6px 0; border-radius: 8px; border: 1px solid var(--border); background: var(--bg); overflow: hidden; }
      .gw-code-hd { display: flex; justify-content: space-between; align-items: center; padding: 4px 9px; border-bottom: 1px solid var(--border); background: var(--surface); font-size: 11px; color: var(--ink-3); font-family: "IBM Plex Mono", ui-monospace, monospace; }
      .gw-code-hd button { border: none; background: none; color: var(--ink-2); font-size: 11px; cursor: pointer; }
      .gw-code-hd button:hover { color: var(--ink); }
      .gw-code pre { margin: 0; padding: 9px 11px; overflow-x: auto; font-size: 12px; line-height: 1.5; }
      .gw-code pre code { background: none; padding: 0; color: var(--ink); }

      .gw-ops { display: flex; gap: 2px; opacity: 0; pointer-events: none; transition: opacity .12s; flex-shrink: 0; }
      .gw-row:hover .gw-ops { opacity: 1; pointer-events: auto; }
      .gw-op { width: 24px; height: 24px; border-radius: 6px; border: 1px solid var(--border); background: var(--surface); color: var(--ink-2); display: inline-flex; align-items: center; justify-content: center; cursor: pointer; }
      .gw-op:hover { color: var(--dt-blue); border-color: var(--dt-blue-bd); }

      .gw-foot-meta { font-size: 10.5px; color: var(--ink-3); display: flex; gap: 6px; padding: 0 2px; }
      .gw-tag { font-family: "IBM Plex Mono", ui-monospace, monospace; color: var(--dt-blue); cursor: pointer; border: none; background: none; padding: 0; font-size: 10.5px; }
      .gw-err { color: var(--red); }
      .gw-listen-err { align-self: center; font-size: 11px; color: var(--red); padding: 2px 8px; text-align: center; }

      .gw-thinking {
        align-self: flex-start; display: flex; flex-direction: column; gap: 5px;
        min-width: 240px; max-width: min(74%, 520px);
        padding: 10px 14px; border-radius: 12px;
        background: var(--dt-bot-bg); border: 1px solid var(--dt-blue-bd);
        font-size: 12.5px; color: var(--ink);
        box-shadow: 0 2px 10px rgba(0, 127, 255, 0.08);
      }
      .gw-think-top { display: flex; align-items: center; justify-content: space-between; gap: 12px; }
      .gw-think-l { display: inline-flex; align-items: center; gap: 8px; font-weight: 550; }
      .gw-think-time { font-family: "IBM Plex Mono", ui-monospace, monospace; font-size: 11px; color: var(--dt-blue); font-variant-numeric: tabular-nums; }
      .gw-think-sub { font-size: 11.5px; color: var(--ink-3); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
      .gw-think-bar { height: 2px; border-radius: 999px; background: var(--border); overflow: hidden; margin-top: 2px; }
      .gw-think-bar i { display: block; height: 100%; width: 38%; background: linear-gradient(90deg, transparent, #007FFF, transparent); animation: gwSlide 1.3s infinite ease-in-out; }
      .gw-think-stop { border: none; background: none; color: var(--red); font-size: 11.5px; cursor: pointer; padding: 0 2px; font-weight: 500; }
      @keyframes gwSlide { 0% { transform: translateX(-120%); } 100% { transform: translateX(300%); } }
      .gw-dots { display: inline-flex; gap: 3px; }
      .gw-dots i { width: 5px; height: 5px; border-radius: 999px; background: var(--dt-blue); display: block; animation: gwB 1.2s infinite ease-in-out; }
      .gw-dots i:nth-child(2) { animation-delay: .16s; }
      .gw-dots i:nth-child(3) { animation-delay: .32s; }

      .gw-to-bot {
        position: absolute; right: 20px; bottom: 184px; z-index: 4;
        display: inline-flex; align-items: center; gap: 4px; padding: 5px 11px;
        border-radius: 999px; border: 1px solid var(--border-strong);
        background: var(--surface); color: var(--dt-blue); font-size: 11.5px;
        box-shadow: 0 4px 14px rgba(0,0,0,.22); cursor: pointer;
      }

      /* 下半部分：宽敞独立的聊天输入框 */
      .gw-input-pane {
        height: 168px;
        min-height: 132px;
        flex-shrink: 0;
        border-top: 1px solid var(--border);
        background: var(--dt-comp);
        display: flex;
        flex-direction: column;
        padding: 8px 18px 12px;
      }
      .gw-input-bar {
        display: flex;
        align-items: center;
        justify-content: space-between;
        gap: 8px;
        margin-bottom: 4px;
        flex-shrink: 0;
      }
      .gw-chips { display: flex; align-items: center; gap: 4px; }
      .gw-chip {
        padding: 2px 8px; border-radius: 5px; border: none;
        background: transparent; color: var(--ink-2); font-size: 11.5px; cursor: pointer;
      }
      .gw-chip:hover { background: var(--surface-hover); color: var(--ink); }
      .gw-sync { display: inline-flex; align-items: center; gap: 5px; font-size: 11.5px; color: var(--ink-3); cursor: pointer; user-select: none; }
      .gw-sync input { margin: 0; accent-color: var(--dt-blue); }
      .gw-sync.off { opacity: .45; cursor: not-allowed; }

      .gw-quote {
        display: flex; align-items: center; justify-content: space-between; gap: 8px;
        padding: 3px 9px; margin-bottom: 4px; border-radius: 5px;
        background: var(--dt-blue-soft); border-left: 2px solid var(--dt-blue);
        font-size: 11.5px; color: var(--ink-2); flex-shrink: 0;
      }
      .gw-quote button { border: none; background: none; color: var(--ink-2); cursor: pointer; font-size: 14px; padding: 0 2px; }

      .gw-ta {
        flex: 1;
        min-height: 0;
        width: 100%;
        border: none;
        outline: none;
        resize: none;
        background: transparent;
        color: var(--ink);
        font-size: 14px;
        font-family: inherit;
        line-height: 1.55;
        padding: 4px 2px;
      }
      .gw-ta::placeholder { color: var(--ink-3); }

      .gw-send-row { display: flex; align-items: center; justify-content: flex-end; gap: 10px; padding-top: 4px; flex-shrink: 0; }
      .gw-kbd { font-size: 11px; color: var(--ink-3); }
      .gw-send {
        height: 30px; padding: 0 18px; border-radius: 7px; border: none;
        background: var(--dt-blue); color: #fff; font-size: 12.5px; font-weight: 550;
        display: inline-flex; align-items: center; gap: 5px; cursor: pointer;
      }
      .gw-send:hover { background: var(--dt-blue-hover); }
      .gw-send:disabled { opacity: .5; cursor: not-allowed; }

      /* 现代美学独立设置弹窗 */
      .gw-modal-mask {
        position: fixed; inset: 0; z-index: 900;
        background: rgba(5, 8, 14, 0.62);
        backdrop-filter: blur(8px);
        -webkit-backdrop-filter: blur(8px);
        display: flex; align-items: center; justify-content: center;
        padding: 20px;
        animation: gwMaskIn .14s ease-out;
      }
      .gw-modal {
        width: 100%; max-width: 580px; max-height: 86vh;
        background: var(--surface);
        border: 1px solid var(--border-strong);
        border-radius: 16px;
        box-shadow: 0 28px 80px rgba(0, 0, 0, 0.52), 0 0 0 1px rgba(255, 255, 255, 0.04) inset;
        display: flex; flex-direction: column; overflow: hidden;
        animation: gwModalIn .18s cubic-bezier(.22, 1, .36, 1);
      }
      [data-theme="light"] .gw-modal {
        box-shadow: 0 24px 64px rgba(15, 23, 42, 0.18), 0 0 0 1px rgba(15, 23, 42, 0.04);
      }
      .gw-modal-hd {
        display: flex; align-items: center; justify-content: space-between; gap: 12px;
        padding: 16px 20px 12px; flex-shrink: 0;
      }
      .gw-modal-title { display: flex; align-items: center; gap: 10px; min-width: 0; }
      .gw-modal-ico {
        width: 32px; height: 32px; border-radius: 9px; flex-shrink: 0;
        background: rgba(0, 127, 255, 0.12); border: 1px solid rgba(0, 127, 255, 0.28);
        color: #007FFF; display: inline-flex; align-items: center; justify-content: center;
      }
      .gw-modal-title h3 { margin: 0; font-size: 15px; font-weight: 650; color: var(--ink); letter-spacing: -0.01em; line-height: 1.2; }
      .gw-modal-title p { margin: 2px 0 0; font-size: 11.5px; color: var(--ink-3); }
      .gw-pill-st {
        display: inline-flex; align-items: center; gap: 5px;
        font-size: 11px; padding: 2px 8px; border-radius: 999px;
        border: 1px solid var(--border); background: var(--surface-2); color: var(--ink-2); font-weight: 500;
      }
      .gw-pill-st::before { content: ""; width: 6px; height: 6px; border-radius: 999px; background: var(--ink-3); }
      .gw-pill-st.on { color: var(--green); border-color: var(--green-bd); background: var(--green-bg); }
      .gw-pill-st.on::before { background: var(--green); }

      /* 分段导航 Tab */
      .gw-tabs-wrap { padding: 0 20px 14px; border-bottom: 1px solid var(--border); flex-shrink: 0; }
      .gw-tabs {
        display: grid; grid-auto-flow: column; grid-auto-columns: minmax(0, 1fr); gap: 3px;
        padding: 3px; border-radius: 10px;
        background: var(--bg); border: 1px solid var(--border);
      }
      .gw-tab {
        height: 30px; border-radius: 7px; border: none; background: transparent;
        color: var(--ink-2); font-size: 12.5px; font-weight: 550; cursor: pointer;
        white-space: nowrap; overflow: hidden; text-overflow: ellipsis; padding: 0 6px;
        transition: all .15s ease;
      }
      .gw-tab:hover { color: var(--ink); }
      .gw-tab.active {
        background: var(--surface-2); color: var(--ink);
        box-shadow: 0 1px 3px rgba(0, 0, 0, 0.18), 0 0 0 1px var(--border-strong);
      }
      [data-theme="light"] .gw-tab.active {
        background: #ffffff;
        box-shadow: 0 1px 3px rgba(15, 23, 42, 0.08), 0 0 0 1px var(--border);
      }

      .gw-modal-bd {
        flex: 1; overflow-y: auto; padding: 18px 20px;
        display: flex; flex-direction: column; gap: 14px;
        background: color-mix(in srgb, var(--bg) 55%, var(--surface));
      }
      .gw-modal-bd::-webkit-scrollbar { width: 6px; }
      .gw-modal-bd::-webkit-scrollbar-thumb { background: var(--border-strong); border-radius: 999px; }

      /* 分组卡片 */
      .gw-card {
        border: 1px solid var(--border); border-radius: 12px;
        background: var(--surface); padding: 14px 16px;
        display: flex; flex-direction: column; gap: 13px;
      }
      .gw-card-hd { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
      .gw-card-title { font-size: 13px; font-weight: 650; color: var(--ink); display: flex; align-items: center; gap: 7px; }
      .gw-card-sub { font-size: 11px; color: var(--ink-3); }
      .gw-card-div { height: 1px; background: var(--border); margin: -2px 0; }

      /* 字段行 */
      .gw-field { display: flex; flex-direction: column; gap: 6px; }
      .gw-field-hd { display: flex; align-items: baseline; justify-content: space-between; gap: 8px; }
      .gw-field-lbl { font-size: 12px; font-weight: 550; color: var(--ink-2); }
      .gw-field-hint { font-size: 11px; color: var(--ink-3); }
      .gw-desc { font-size: 11.5px; color: var(--ink-3); line-height: 1.5; margin: 0; }

      /* 现代输入框与自定义下拉 */
      .gw-inp, .gw-sel {
        width: 100%; height: 36px; padding: 0 11px; border-radius: 9px;
        border: 1px solid var(--border-strong); background: var(--bg);
        color: var(--ink); font-size: 12.5px; font-family: inherit;
        transition: border-color .14s, box-shadow .14s;
      }
      .gw-inp::placeholder { color: var(--ink-3); }
      .gw-inp:focus, .gw-sel:focus {
        outline: none; border-color: #007FFF;
        box-shadow: 0 0 0 3px rgba(0, 127, 255, 0.16);
      }
      .gw-sel {
        appearance: none; -webkit-appearance: none; padding-right: 32px; cursor: pointer;
        background-image: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='12' height='12' viewBox='0 0 24 24' fill='none' stroke='%238b98a9' stroke-width='2.2' stroke-linecap='round' stroke-linejoin='round'%3E%3Cpath d='m6 9 6 6 6-6'/%3E%3C/svg%3E");
        background-repeat: no-repeat; background-position: right 10px center;
      }
      .gw-inline { display: flex; gap: 8px; align-items: center; }
      .gw-inline > *:first-child { flex: 1; min-width: 0; }
      .gw-grid2 { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; }
      @media (max-width: 520px) { .gw-grid2 { grid-template-columns: 1fr; } }

      /* 现代分段选择器（模型 / 思考度 / 权限） */
      .gw-seg {
        display: grid; gap: 3px; padding: 3px;
        border-radius: 9px; background: var(--bg); border: 1px solid var(--border);
      }
      .gw-seg.c3 { grid-template-columns: repeat(3, 1fr); }
      .gw-seg.c2 { grid-template-columns: repeat(2, 1fr); }
      .gw-seg.c4 { grid-template-columns: repeat(4, 1fr); }
      .gw-seg.c5 { grid-template-columns: repeat(5, 1fr); }
      .gw-seg-btn {
        border: none; background: transparent; border-radius: 7px;
        padding: 6px 6px; cursor: pointer; color: var(--ink-2);
        display: flex; flex-direction: column; align-items: center; gap: 1px;
        transition: all .14s ease; font-family: inherit;
      }
      .gw-seg-btn strong { font-size: 12px; font-weight: 600; line-height: 1.2; color: inherit; }
      .gw-seg-btn span { font-size: 10px; color: var(--ink-3); line-height: 1.2; }
      .gw-seg-btn:hover { color: var(--ink); background: var(--surface-hover); }
      .gw-seg-btn.active {
        background: rgba(0, 127, 255, 0.14);
        color: #2b95ff;
        box-shadow: 0 0 0 1px rgba(0, 127, 255, 0.42) inset;
      }
      [data-theme="light"] .gw-seg-btn.active {
        background: #ffffff; color: #006EE0;
        box-shadow: 0 1px 3px rgba(15, 23, 42, 0.09), 0 0 0 1px rgba(0, 127, 255, 0.35) inset;
      }
      .gw-seg-btn.active span { color: currentColor; opacity: .78; }

      /* 单选卡片（回复方式） */
      .gw-modes { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; }
      @media (max-width: 520px) { .gw-modes { grid-template-columns: 1fr; } }
      .gw-mode {
        position: relative; display: flex; flex-direction: column; gap: 3px;
        padding: 11px 13px; border-radius: 10px;
        border: 1px solid var(--border); background: var(--bg);
        cursor: pointer; transition: all .15s ease;
      }
      .gw-mode:hover { border-color: var(--border-strong); }
      .gw-mode.on {
        border-color: rgba(0, 127, 255, 0.5);
        background: rgba(0, 127, 255, 0.08);
        box-shadow: 0 0 0 1px rgba(0, 127, 255, 0.16);
      }
      .gw-mode-top { display: flex; align-items: center; justify-content: space-between; gap: 6px; }
      .gw-mode strong { font-size: 12.5px; color: var(--ink); font-weight: 600; }
      .gw-mode span { font-size: 11px; color: var(--ink-3); line-height: 1.4; }
      .gw-radio {
        width: 15px; height: 15px; border-radius: 999px;
        border: 1.6px solid var(--border-strong); flex-shrink: 0;
        display: inline-flex; align-items: center; justify-content: center;
      }
      .gw-mode.on .gw-radio { border-color: #007FFF; }
      .gw-mode.on .gw-radio::after { content: ""; width: 7px; height: 7px; border-radius: 999px; background: #007FFF; }

      /* 现代滑动开关 */
      .gw-switch-row { display: flex; align-items: center; justify-content: space-between; gap: 12px; }
      .gw-switch-info { display: flex; flex-direction: column; gap: 2px; min-width: 0; }
      .gw-switch-info strong { font-size: 12.5px; color: var(--ink); font-weight: 550; }
      .gw-switch-info span { font-size: 11px; color: var(--ink-3); }
      .gw-switch {
        position: relative; width: 36px; height: 20px; border-radius: 999px;
        border: none; background: var(--border-strong); padding: 0;
        cursor: pointer; flex-shrink: 0; transition: background .16s ease;
      }
      .gw-switch::after {
        content: ""; position: absolute; top: 2px; left: 2px;
        width: 16px; height: 16px; border-radius: 999px; background: #fff;
        box-shadow: 0 1px 3px rgba(0,0,0,.28); transition: transform .16s cubic-bezier(.22,1,.36,1);
      }
      .gw-switch.on { background: #007FFF; }
      .gw-switch.on::after { transform: translateX(16px); }

      /* 弹窗底部 */
      .gw-modal-ft {
        display: flex; align-items: center; justify-content: space-between; gap: 10px;
        padding: 12px 20px; border-top: 1px solid var(--border); background: var(--surface); flex-shrink: 0;
      }
      .gw-ft-btn {
        height: 32px; padding: 0 14px; border-radius: 8px;
        border: 1px solid var(--border-strong); background: var(--surface-2);
        color: var(--ink); font-size: 12.5px; font-weight: 550; cursor: pointer;
        transition: all .14s; white-space: nowrap;
      }
      .gw-ft-btn:hover { background: var(--surface-hover); }
      .gw-ft-btn.primary {
        background: #007FFF; border-color: #007FFF; color: #fff;
        box-shadow: 0 2px 8px rgba(0, 127, 255, 0.28);
      }
      .gw-ft-btn.primary:hover { background: #006EE0; border-color: #006EE0; }
      .gw-ft-btn.danger { color: var(--red); border-color: var(--red-bd); background: var(--red-bg); }
      .gw-ft-btn.ghost { background: transparent; border-color: transparent; color: var(--ink-2); }
      .gw-ft-btn.ghost:hover { background: var(--surface-hover); color: var(--ink); }

      .gw-code-line {
        font-family: "IBM Plex Mono", ui-monospace, monospace; font-size: 11px;
        padding: 7px 10px; border-radius: 8px; background: var(--bg);
        border: 1px solid var(--border); color: var(--ink-2); word-break: break-all;
      }

      /* 用量统计样式 */
      .gw-usage-pill {
        height: 24px; padding: 0 9px; border-radius: 999px;
        border: 1px solid var(--border); background: var(--surface-2);
        color: var(--ink-2); font-size: 11px; font-family: "IBM Plex Mono", ui-monospace, monospace;
        font-variant-numeric: tabular-nums; cursor: pointer; white-space: nowrap;
        display: inline-flex; align-items: center; gap: 4px; transition: all .12s;
      }
      .gw-usage-pill:hover { border-color: var(--dt-blue-bd); color: var(--dt-blue); background: var(--dt-blue-soft); }
      .gw-kpis { display: grid; grid-template-columns: repeat(3, 1fr); gap: 10px; }
      @media (max-width: 520px) { .gw-kpis { grid-template-columns: 1fr; } }
      .gw-kpi {
        border: 1px solid var(--border); border-radius: 11px; background: var(--surface);
        padding: 12px 13px; display: flex; flex-direction: column; gap: 3px;
      }
      .gw-kpi-lbl { font-size: 11px; color: var(--ink-3); font-weight: 550; }
      .gw-kpi-val { font-size: 20px; font-weight: 700; color: var(--ink); font-family: "IBM Plex Mono", ui-monospace, monospace; font-variant-numeric: tabular-nums; letter-spacing: -0.02em; line-height: 1.2; }
      .gw-kpi-sub { font-size: 11px; color: var(--ink-2); font-variant-numeric: tabular-nums; }
      .gw-stat-row { display: grid; grid-template-columns: 72px 1fr 74px; align-items: center; gap: 10px; font-size: 12px; }
      .gw-stat-track { height: 7px; border-radius: 999px; background: var(--bg); overflow: hidden; border: 1px solid var(--border); }
      .gw-stat-fill { height: 100%; border-radius: 999px; background: #007FFF; }
      .gw-stat-num { text-align: right; font-family: "IBM Plex Mono", ui-monospace, monospace; font-size: 11.5px; color: var(--ink-2); font-variant-numeric: tabular-nums; }
      .gw-days { display: grid; grid-template-columns: repeat(7, 1fr); gap: 6px; align-items: end; height: 76px; padding-top: 6px; }
      .gw-day { display: flex; flex-direction: column; align-items: center; gap: 4px; height: 100%; justify-content: flex-end; }
      .gw-day-bar { width: 100%; max-width: 28px; min-height: 3px; border-radius: 5px 5px 2px 2px; background: linear-gradient(180deg, #1b8dff, #0057e7); opacity: .88; }
      .gw-day-lbl { font-size: 10px; color: var(--ink-3); font-variant-numeric: tabular-nums; }

      /* 图片内联预览与全屏灯箱 */
      .gw-img-grid { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 4px; }
      .gw-img-grid:first-child { margin-top: 0; }
      .gw-img-thumb {
        display: block; max-width: 280px; max-height: 280px; min-width: 64px; min-height: 48px;
        border-radius: 9px; object-fit: cover; cursor: zoom-in;
        border: 1px solid var(--border); background: var(--bg);
        transition: transform .14s ease, filter .14s ease;
      }
      .gw-img-thumb:hover { transform: scale(1.015); filter: brightness(1.04); }
      .gw-lightbox {
        position: fixed; inset: 0; z-index: 1100;
        background: rgba(5, 8, 14, 0.86); backdrop-filter: blur(8px);
        display: flex; align-items: center; justify-content: center; padding: 28px;
        cursor: zoom-out; animation: gwMaskIn .14s ease-out;
      }
      .gw-lightbox img {
        max-width: 92vw; max-height: 90vh; border-radius: 10px;
        box-shadow: 0 24px 72px rgba(0, 0, 0, 0.65); cursor: default;
        background: var(--surface);
      }
      .gw-lightbox-close {
        position: fixed; top: 18px; right: 22px;
        width: 36px; height: 36px; border-radius: 999px;
        border: 1px solid rgba(255, 255, 255, 0.24);
        background: rgba(20, 24, 32, 0.72); color: #fff;
        font-size: 20px; line-height: 1; cursor: pointer;
        display: inline-flex; align-items: center; justify-content: center;
      }
      .gw-lightbox-close:hover { background: rgba(40, 48, 62, 0.9); }

      /* 粘贴/拖拽待发送图片条 & 文件附件胶囊 & 进度节点 */
      .gw-win.drag-over { outline: 2px dashed #007FFF; outline-offset: -4px; }
      .gw-pending-imgs { display: flex; gap: 8px; flex-wrap: wrap; padding: 4px 0 6px; flex-shrink: 0; }
      .gw-pimg { position: relative; width: 58px; height: 58px; border-radius: 8px; overflow: hidden; border: 1px solid var(--border-strong); background: var(--bg); }
      .gw-pimg img { width: 100%; height: 100%; object-fit: cover; display: block; }
      .gw-pimg button { position: absolute; top: 2px; right: 2px; width: 18px; height: 18px; border-radius: 999px; border: none; background: rgba(0,0,0,.68); color: #fff; font-size: 12px; line-height: 1; cursor: pointer; padding: 0; }
      .gw-file-chip { display: inline-flex; align-items: center; gap: 5px; margin-top: 4px; padding: 4px 9px; border-radius: 7px; border: 1px solid var(--border-strong); background: var(--surface); font-size: 11.5px; color: var(--ink-2); }
      .gw-notes { display: flex; flex-direction: column; gap: 7px; margin-top: 4px; padding-top: 8px; border-top: 1px dashed var(--border); max-height: 180px; overflow-y: auto; overscroll-behavior: contain; }
      .gw-jd { display: flex; flex-direction: column; gap: 14px; }
      .gw-jd-top { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; font-size: 11.5px; color: var(--ink-3); }
      .gw-jd-stage { font-size: 12.5px; color: var(--ink-2); }
      .gw-jd-sec h4 { margin: 0 0 6px; font-size: 12px; font-weight: 600; color: var(--ink-2); }
      .gw-jd-box { font-size: 13px; line-height: 1.6; padding: 9px 12px; border-radius: 9px; background: var(--surface-2); overflow-wrap: anywhere; max-height: 200px; overflow-y: auto; }
      .gw-jd .gw-jd-res { max-width: none; width: auto; }
      .gw-jd .gw-notes { max-height: 300px; margin-top: 0; }
      .gw-note { flex-shrink: 0; font-size: 13px; line-height: 1.6; color: var(--ink); overflow-wrap: anywhere; }
      .gw-note p { margin: 0; }
      .gw-acts { flex-shrink: 0; font-size: 11.5px; line-height: 1.5; color: var(--ink-3); }

      /* 斜杠命令补全浮层 */
      .gw-input-pane { position: relative; }
      .gw-cmd-menu {
        position: absolute; left: 14px; right: 14px; bottom: calc(100% + 6px); z-index: 20;
        max-height: 280px; overflow-y: auto; padding: 5px;
        border-radius: 12px; border: 1px solid var(--border-strong);
        background: var(--surface); box-shadow: 0 14px 36px rgba(0, 0, 0, 0.36);
        display: flex; flex-direction: column; gap: 2px;
      }
      .gw-cmd-item {
        display: flex; align-items: center; justify-content: space-between; gap: 12px;
        padding: 7px 10px; border-radius: 8px; border: none; background: transparent;
        color: var(--ink); font-size: 12.5px; cursor: pointer; text-align: left;
      }
      .gw-cmd-item:hover, .gw-cmd-item.active { background: var(--dt-blue-soft); color: var(--dt-blue); }
      .gw-cmd-item code { font-family: "IBM Plex Mono", ui-monospace, monospace; font-size: 12px; font-weight: 600; color: inherit; }
      .gw-cmd-item span { font-size: 11.5px; color: var(--ink-3); white-space: nowrap; }
      .gw-cmd-item.active span { color: var(--ink-2); }
      @keyframes gwMaskIn { from { opacity: 0; } to { opacity: 1; } }
      @keyframes gwModalIn { from { opacity: 0; transform: scale(.97) translateY(6px); } to { opacity: 1; transform: scale(1) translateY(0); } }

      @keyframes gwB { 0%, 80%, 100% { transform: scale(.7); opacity: .45; } 40% { transform: scale(1); opacity: 1; } }
    `;
    document.head.appendChild(s);
  }

  function updateBadge(sm) {
    const el = $("#nb-gateway");
    if (!el) return;
    if (sm && sm.running) {
      el.hidden = false;
      el.textContent = sm.running_tasks > 0 ? `${sm.running_tasks}` : "ON";
    } else {
      el.hidden = true;
    }
  }

  function isGroupBound(cfg) {
    if (!cfg || !cfg.group_id) return false;
    return cfg.sender_mode === "dws_user" || !!cfg.has_webhook_url;
  }

  function ownerInitial() {
    const n = ((ST && ST.owner && ST.owner.user_name) || "我").trim();
    return n.length > 2 ? n.slice(-2) : n;
  }

  function encodeJsArg(text) {
    return encodeURIComponent(text || "").replace(/'/g, "%27");
  }

  function formatDivider(ts) {
    if (!ts) return "";
    const d = ts.slice(0, 10);
    const hm = ts.slice(11, 16);
    const now = new Date();
    const pad = n => String(n).padStart(2, "0");
    const today = `${now.getFullYear()}-${pad(now.getMonth() + 1)}-${pad(now.getDate())}`;
    return d === today ? `今天 ${hm}` : `${d.slice(5)} ${hm}`;
  }

  function parseTsMs(ts) {
    if (!ts) return 0;
    const t = Date.parse(ts.replace(" ", "T"));
    return isNaN(t) ? 0 : t;
  }

  function inlineMd(text) {
    return esc(text)
      .replace(/!\[([^\]]*)\]\(((?:https?:\/\/|\/api\/)[^)\s]+)\)/g, (_, alt, url) =>
        `<img class="gw-img-thumb" src="${url}" alt="${alt || "图片"}" loading="lazy" onclick="window._gwOpenLightbox(decodeURIComponent('${encodeJsArg(url)}'))" />`
      )
      .replace(/`([^`\n]+)`/g, "<code>$1</code>")
      .replace(/\*\*([^*\n]+)\*\*/g, "<strong>$1</strong>");
  }

  function messageImageUrls(m) {
    const urls = [];
    const seen = new Set();
    const pushUrl = u => {
      if (u && !seen.has(u)) {
        seen.add(u);
        urls.push(u);
      }
    };
    const cid = ((ST && ST.config && ST.config.group_id) || "");
    for (const att of (m.attachments || [])) {
      if (!att || att.kind !== "image") continue;
      if (att.url) {
        pushUrl(att.url);
      } else if (att.media_id && (att.message_id || m.id)) {
        const qs = new URLSearchParams({
          media_id: att.media_id,
          message_id: att.message_id || m.id,
          conversation_id: att.conversation_id || cid,
        });
        pushUrl("/api/gateway/media?" + qs.toString());
      }
    }
    // 兼容历史 messages.jsonl 里仅有 [图片消息](mediaId=...) 正文的老消息
    const re = /\[([^\]]+)\]\(mediaId=([^)\s]+)\)/g;
    let match;
    while ((match = re.exec(m.text || "")) !== null) {
      const label = match[1] || "";
      const rid = match[2] || "";
      if (!rid || (!label.includes("图片") && !/image/i.test(label))) continue;
      if ((m.attachments || []).some(a => a && a.media_id === rid)) continue;
      const qs = new URLSearchParams({
        media_id: rid,
        message_id: m.id || "",
        conversation_id: cid,
      });
      pushUrl("/api/gateway/media?" + qs.toString());
    }
    return urls;
  }

  function stripMediaText(raw) {
    return String(raw || "")
      .replace(/\[([^\]]*图片[^\]]*)\]\(mediaId=[^)\s]+\)/g, "")
      .replace(/^\s*\[图片\]\s*$/gm, "")
      .trim();
  }

  function renderMd(raw) {
    const src = String(raw || "").trim();
    if (!src) return "";
    return src.split(/(```[\s\S]*?```)/g).map(part => {
      if (part.startsWith("```") && part.endsWith("```") && part.length >= 6) {
        const body = part.slice(3, -3);
        const nl = body.indexOf("\n");
        const lang = nl >= 0 && /^[a-zA-Z0-9_-]{1,20}$/.test(body.slice(0, nl).trim()) ? body.slice(0, nl).trim() : "code";
        const code = (lang !== "code" || (nl >= 0 && body.slice(0, nl).trim() === "") ? body.slice(nl + 1) : body).replace(/\n$/, "");
        return `<div class="gw-code"><div class="gw-code-hd"><span>${esc(lang)}</span><button type="button" onclick="window._gwCopyRaw(decodeURIComponent('${encodeJsArg(code)}'))">复制</button></div><pre><code>${esc(code)}</code></pre></div>`;
      }
      let html = "";
      let inList = false;
      const close = () => { if (inList) { html += "</ul>"; inList = false; } };
      for (const line of part.split("\n")) {
        const t = line.trim();
        if (!t) { close(); continue; }
        if (t === "---") { close(); html += "<hr>"; continue; }
        if (t.startsWith("### ")) { close(); html += `<h3>${inlineMd(t.slice(4))}</h3>`; continue; }
        if (t.startsWith("#### ")) { close(); html += `<h4>${inlineMd(t.slice(5))}</h4>`; continue; }
        if (t.startsWith("> ")) { close(); html += `<blockquote>${inlineMd(t.slice(2))}</blockquote>`; continue; }
        if (/^[-*]\s+/.test(t)) {
          if (!inList) { html += "<ul>"; inList = true; }
          html += `<li>${inlineMd(t.replace(/^[-*]\s+/, ""))}</li>`;
          continue;
        }
        close();
        html += `<p>${inlineMd(t)}</p>`;
      }
      close();
      return html;
    }).join("");
  }

  function bubbleKind(m) {
    if (m.role !== "assistant") return "";
    const txt = m.text || "";
    if (txt.includes("### 任务完成")) return "done";
    if (txt.includes("### 需要确认")) return "warn";
    if (txt.includes("### 任务失败") || (m.title || "").includes("出错")) return "err";
    return "";
  }

  function fmtTok(n) {
    const v = Number(n || 0);
    if (v >= 1_000_000) return (v / 1_000_000).toFixed(2) + "M";
    if (v >= 1_000) return (v / 1_000).toFixed(1) + "k";
    return String(Math.round(v));
  }

  function usagePillText() {
    const td = (USAGE && USAGE.today) || {};
    const tot = Number(td.total || 0);
    const cost = Number(td.cost_usd || 0);
    if (!tot && !cost) return "用量";
    return `今日 ${fmtTok(tot)} · $${cost.toFixed(cost >= 1 ? 2 : 3)}`;
  }

  function fmtElapsed(startedTs) {
    if (!startedTs) return "00:00";
    const sec = Math.max(0, Math.floor(Date.now() / 1000 - Number(startedTs)));
    const m = String(Math.floor(sec / 60)).padStart(2, "0");
    const s = String(sec % 60).padStart(2, "0");
    return `${m}:${s}`;
  }

  function generalCwd() {
    const g = OVERVIEW.find(x => x.kind === "general");
    return g ? g.cwd : "";
  }

  function scopeOfCwd(cwd) {
    if (!cwd || cwd === generalCwd()) return "__general__";
    return OVERVIEW.some(x => x.key === cwd) ? cwd : "__general__";
  }

  function scopeName(key) {
    if (!key) return "全部会话";
    const it = OVERVIEW.find(x => x.key === key);
    return it ? it.name : (key === "__general__" ? "通用助手" : key.split(/[\\/]/).filter(Boolean).pop() || key);
  }

  // 当前视图下所有进行中的处理（每个项目一张卡片）+ 后台 /task 任务
  function runningJobs() {
    const out = [];
    const turns = TURNS.length ? TURNS : (ACTIVE_TURN && ACTIVE_TURN.status === "running" ? [ACTIVE_TURN] : []);
    for (const t of turns) {
      const key = scopeOfCwd(t.cwd || "");
      if (SCOPE && key !== SCOPE) continue;
      out.push({ ...t, _scope: key });
    }
    if (!SCOPE) {
      for (const rt of TASKS.filter(t => t.status === "running")) {
        out.push({ id: rt.id, title: rt.title || rt.id, stage: `正在执行任务 #${rt.id}…`, started_ts: rt.created_ts || 0, model: rt.model || "", effort: rt.effort || "", _task: true });
      }
    }
    return out;
  }

  function currentRunningJob() {
    const jobs = runningJobs();
    if (jobs.length) return jobs[0];
    if (ACTIVE_TURN && ACTIVE_TURN.status === "running") return ACTIVE_TURN;
    const rt = TASKS.find(t => t.status === "running");
    if (rt) {
      return {
        id: rt.id,
        title: rt.title || rt.id,
        stage: `正在执行任务 #${rt.id}…`,
        started_ts: rt.created_ts || 0,
        model: rt.model || "",
        effort: rt.effort || "",
      };
    }
    return null;
  }

  function shortTime(ts) {
    if (!ts) return "";
    const today = new Date().toISOString().slice(0, 10);
    const d = String(ts).slice(0, 10);
    return d === today ? String(ts).slice(11, 16) : String(ts).slice(5, 10);
  }

  function renderApprovals() {
    if (!APPROVALS.length) return "";
    let html = `<div class="gw-side-sec" style="color:#d97706">待你审批（${APPROVALS.length}）</div>`;
    for (const a of APPROVALS) {
      const id = encodeJsArg(a.id);
      html += `
        <div class="gw-si" style="cursor:default;border-left:3px solid #d97706" title="${esc(a.detail || "")}">
          <div class="gw-si-top"><span class="gw-si-name">🔐 ${esc(a.project || "")}：${esc(a.reason || "")}</span></div>
          <div class="gw-si-sub" style="font-family:ui-monospace,monospace">${esc(String(a.detail || "").slice(0, 80))}</div>
          <div style="display:flex;gap:6px;margin-top:6px">
            <button class="gw-ft-btn" type="button" onclick="window._gwApprove(decodeURIComponent('${id}'), true)">允许</button>
            <button class="gw-ft-btn ghost" type="button" onclick="window._gwApprove(decodeURIComponent('${id}'), false)">拒绝</button>
          </div>
        </div>`;
    }
    return html;
  }

  function routeTodayText() {
    const t = ROUTE_TODAY || {};
    if (!t.total) return "";
    return `今日分诊 ${t.total} · 追问 ${t.asked || 0} · 改派 ${t.reassigned || 0}`;
  }

  function renderSideItems() {
    const total = OVERVIEW.reduce((n, x) => n + (x.msg_count || 0), 0);
    const busyAll = OVERVIEW.reduce((n, x) => n + (x.in_flight > 0 ? 1 : 0), 0);
    let html = renderApprovals() + `
      <button class="gw-si ${SCOPE === "" ? "on" : ""}" type="button" onclick="window._gwSelectScope('')">
        <div class="gw-si-top">
          <span class="gw-si-dot ${busyAll ? "run" : "alive"}"></span>
          <span class="gw-si-name">全部会话</span>
          ${busyAll ? `<span class="gw-si-badge">${busyAll}</span>` : ""}
        </div>
        <div class="gw-si-sub">自动分配到项目 · ${total} 条消息</div>
      </button>
      <div class="gw-side-sec">会话</div>`;
    for (const it of OVERVIEW) {
      const run = it.in_flight > 0;
      const sub = run
        ? (it.stage ? stageLabel(it.stage) : `处理中（${it.in_flight} 条）`)
        : it.background ? `后台还有 ${it.background} 个任务在跑`
        : (it.last_text ? `${it.last_role === "user" ? "我：" : ""}${it.last_text}` : (it.kind === "general" ? "天气、闲聊等与项目无关的问题" : "暂无消息"));
      const subQ = it.queued ? `${sub} · 排队 ${it.queued} 条` : sub;
      const k = encodeJsArg(it.key);
      html += `
        <div class="gw-si ${SCOPE === it.key ? "on" : ""}" role="button" tabindex="0" title="${esc(it.cwd || "")}${it.turns ? ` · ${it.turns} 轮` : ""}" onclick="window._gwSelectScope(decodeURIComponent('${k}'))">
          <div class="gw-si-top">
            <span class="gw-si-dot ${run ? "run" : (it.alive ? "alive" : "")}"></span>
            <span class="gw-si-name">${esc(it.name)}</span>
            ${it.pinned ? `<span class="gw-si-pin" title="已固定">${ICON.pin}</span>` : ""}
            ${run ? `<span class="gw-si-badge">${it.in_flight}</span>` : ""}
            <span class="gw-si-time">${esc(shortTime(it.last_ts))}</span>
          </div>
          <div class="gw-si-sub ${run ? "run" : ""}">${esc(subQ)}</div>
          <span class="gw-si-ops" onclick="event.stopPropagation()">
            ${run ? `<button class="gw-si-op danger" type="button" title="中止" onclick="window._gwSessionAction('stop', decodeURIComponent('${k}'))">${ICON.stop}</button>` : ""}
            ${it.has_session ? `<button class="gw-si-op" type="button" title="在电脑终端里接着这个会话聊（claude --resume）" onclick="window._gwSessionAction('terminal', decodeURIComponent('${k}'))">${ICON.term}</button>` : ""}
            <button class="gw-si-op" type="button" title="开启新会话（清空该会话上下文）" onclick="window._gwSessionAction('reset', decodeURIComponent('${k}'))">${ICON.renew}</button>
            ${it.kind === "project" ? `<button class="gw-si-op" type="button" title="${it.pinned ? "取消固定" : "固定为当前项目"}" onclick="window._gwSessionAction('${it.pinned ? "unpin" : "pin"}', decodeURIComponent('${k}'))">${ICON.pin}</button>` : ""}
          </span>
        </div>`;
    }
    const tasks = TASKS.slice(0, 8);
    if (tasks.length) {
      const icons = { running: "⏳", done: "✅", need_info: "❓", cannot: "⚠️", error: "❌", cancelled: "🛑" };
      html += `<div class="gw-side-sec">后台任务</div>`;
      for (const t of tasks) {
        html += `<button class="gw-si-task" type="button" title="点击引用该任务继续追问" onclick="window._gwQuote('${esc(t.id)}')"><span>${icons[t.status] || "•"}</span><span>${esc((t.title || t.id).slice(0, 40))}</span></button>`;
      }
    }
    return html;
  }

  function renderSideHtml() {
    const n = OVERVIEW.length;
    return `
      <aside class="gw-side ${SIDE_OPEN ? "" : "collapsed"}" id="gw-side">
        <div class="gw-side-hd"><span>会话列表 <small>共 ${n} 个</small></span><small class="gw-side-stat" style="opacity:.7;margin-left:auto">${esc(routeTodayText())}</small></div>
        <div class="gw-side-list" id="gw-side-list">${renderSideItems()}</div>
      </aside>`;
  }

  function calcSideSig() {
    return JSON.stringify([SCOPE, OVERVIEW.map(x => [x.key, x.in_flight, x.background, x.alive, x.stage, x.last_ts, x.last_text, x.pinned, x.msg_count, x.queued, x.has_session]), TASKS.slice(0, 8).map(t => t.id + t.status), APPROVALS.map(a => a.id)]);
  }

  function patchSide() {
    const list = $("#gw-side-list");
    if (!list) return;
    const sig = calcSideSig();
    if (sig === _sideSig) return;
    _sideSig = sig;
    const top = list.scrollTop;
    list.innerHTML = renderSideItems();
    list.scrollTop = top;
    const hd = document.querySelector(".gw-side-hd small");
    if (hd) hd.textContent = `共 ${OVERVIEW.length} 个`;
    const st = document.querySelector(".gw-side-stat");
    if (st) st.textContent = routeTodayText();
  }

  function renderMsgsHtml() {
    if (!MSGS.length && SCOPE) {
      return `<div class="gw-empty">「${esc(scopeName(SCOPE))}」还没有消息。<br>在下方输入的内容会直接发给这个会话。</div>`;
    }
    if (!MSGS.length) {
      return `<div class="gw-empty">直接告诉 Claude 你想做什么，它会自动判断是讨论还是执行任务。<br>右上角 ⚙ 可绑定钉钉群实现双向同步。</div>`;
    }
    let html = "";
    let prevMs = 0;
    let prevDay = "";
    for (const m of MSGS) {
      const ms = parseTsMs(m.ts);
      const day = (m.ts || "").slice(0, 10);
      if (day && (day !== prevDay || (prevMs && ms - prevMs > 10 * 60 * 1000))) {
        html += `<div class="gw-time">${esc(formatDivider(m.ts))}</div>`;
      }
      prevMs = ms || prevMs;
      prevDay = day || prevDay;

      const isUser = m.role === "user";
      const av = isUser
        ? `<div class="gw-av user">${esc(ownerInitial())}</div>`
        : `<div class="gw-av bot">${ICON.bot}</div>`;
      const src = m.source === "dingtalk" ? " · 钉钉" : "";
      const imgUrls = messageImageUrls(m);
      const cleanText = imgUrls.length ? stripMediaText(m.text || "") : (m.text || "");
      const imgsHtml = imgUrls.length
        ? `<div class="gw-img-grid">${imgUrls.map(u => `<img class="gw-img-thumb" src="${esc(u)}" alt="图片" loading="lazy" onclick="window._gwOpenLightbox(decodeURIComponent('${encodeJsArg(u)}'))" onerror="this.alt='图片加载失败';this.style.opacity='0.5'" />`).join("")}</div>`
        : "";
      const textHtml = cleanText
        ? (isUser ? `<p style="white-space:pre-wrap">${esc(cleanText)}</p>` : renderMd(cleanText))
        : "";
      const fileAtts = (m.attachments || []).filter(a => a && a.kind === "file");
      const filesHtml = fileAtts.length
        ? `<div>${fileAtts.map(f => `<span class="gw-file-chip">📄 ${esc(f.label || "文件")}</span>`).join(" ")}</div>`
        : "";
      const body = imgsHtml + filesHtml + textHtml || `<p>${esc(m.text || "")}</p>`;
      html += `
        <div class="gw-row ${isUser ? "user" : "assistant"}">
          ${av}
          <div class="gw-col">
            <div class="gw-name">${esc(m.sender || (isUser ? "我" : "Claude"))}${src}${(!SCOPE && m.project) ? `<span class="gw-proj-chip" title="只看这个项目" onclick="window._gwSelectScope(decodeURIComponent('${encodeJsArg(m.cwd || "")}'))">${esc(m.project)}</span>` : ""}</div>
            <div class="gw-bwrap">
              <div class="gw-bubble ${bubbleKind(m)}">${body}</div>
              <div class="gw-ops">
                ${m.tag ? `<button class="gw-op" type="button" title="引用" onclick="window._gwQuote('${esc(m.tag)}')">${ICON.reply}</button>` : ""}
                <button class="gw-op" type="button" title="复制" onclick="window._gwCopyRaw(decodeURIComponent('${encodeJsArg(m.text || "")}'))">${ICON.copy}</button>
              </div>
            </div>
            ${(m.tag || m.sync_error) ? `
              <div class="gw-foot-meta">
                ${m.tag ? `<button class="gw-tag" type="button" onclick="window._gwQuote('${esc(m.tag)}')">#${esc(m.tag)}</button>` : ""}
                ${m.sync_error ? `<span class="gw-err">同步钉钉失败：${esc(m.sync_error)}</span>` : ""}
              </div>` : ""}
          </div>
        </div>
      `;
    }

    for (const job of runningJobs()) {
      const meta = [job.model, job.effort].filter(Boolean).join(" · ");
      const notesHtml = renderJobNotes(job);
      const stopJs = job._task
        ? `window._gwStopTask('${esc(job.id)}')`
        : `window._gwSessionAction('stop', decodeURIComponent('${encodeJsArg(job._scope || "__general__")}'))`;
      const projLabel = !job._task && (job.project || job._scope === "__general__") ? `<span class="gw-think-proj">${esc(job.project || "通用助手")}</span>` : "";
      html += `
        <div class="gw-thinking">
          <div class="gw-think-top">
            <span class="gw-think-l"><span class="gw-dots"><i></i><i></i><i></i></span>${projLabel}${esc(stageLabel(job.stage))}</span>
            <span style="display:inline-flex;align-items:center;gap:8px">
              <span class="gw-think-time" data-started="${esc(String(job.started_ts || ""))}">${esc(fmtElapsed(job.started_ts))}</span>
              <button class="gw-think-stop" type="button" onclick="${stopJs}">中止</button>
            </span>
          </div>
          ${(job.title || meta) ? `<div class="gw-think-sub">${esc(job.title || "")}${meta ? ` · ${esc(meta)}` : ""}</div>` : ""}
          ${notesHtml}
          <div class="gw-think-bar"><i></i></div>
        </div>
      `;
    }
    const le = listenErrText();
    if (le) html += `<div class="gw-listen-err">${esc(le)}</div>`;
    return html;
  }

  function renderChat() {
    injectStyles();
    const root = $("#view-gateway");
    if (!root) return;
    const cfg = (ST && ST.config) || {};
    const on = !!(ST && ST.running);
    const bound = isGroupBound(cfg);
    const name = SCOPE ? scopeName(SCOPE) : (cfg.group_name || "Claude 助手");
    const ph = SCOPE
      ? `发给「${scopeName(SCOPE)}」…（支持粘贴/拖拽截图，输入 / 可执行命令）`
      : "直接说需求，自动分配到对应项目…（支持粘贴/拖拽截图，输入 / 可执行命令）";

    root.innerHTML = `
      <div class="gw-shell">
      ${renderSideHtml()}
      <div class="gw-win">
        <header class="gw-hd">
          <div class="gw-hd-l">
            <button class="gw-ibtn" type="button" title="${SIDE_OPEN ? "收起" : "展开"}会话栏" onclick="window._gwToggleSide()">${ICON.side}</button>
            <span class="gw-dot ${on ? "on" : ""}" id="gw-dot"></span>
            <span class="gw-hd-name" id="gw-name">${esc(name)}</span>
            <span class="gw-hd-sub" id="gw-sub">${on ? "监听中" : (bound ? "已绑定未启动" : "本地对话")}</span>
          </div>
          <div class="gw-hd-r">
            <button class="gw-usage-pill" id="gw-usage-pill" type="button" title="查看 Token 用量统计" onclick="window._gwOpenUsage()">${esc(usagePillText())}</button>
            <button class="gw-ibtn" type="button" title="${SCOPE ? `清空「${esc(scopeName(SCOPE))}」的会话上下文` : "清空所有会话与聊天记录"}" onclick="window._gwResetSession()">${ICON.trash}</button>
            <button class="gw-ibtn" type="button" title="会话设置" onclick="window._gwOpenSettings()">${ICON.gear}${bound ? "" : `<span class="wdot"></span>`}</button>
          </div>
        </header>

        <div class="gw-msgs" id="gw-msgs">${renderMsgsHtml()}</div>
        <button class="gw-to-bot" id="gw-to-bot" type="button" hidden onclick="window._gwScrollBottom()">${ICON.down} 新消息</button>

        <div class="gw-input-pane">
          <div class="gw-cmd-menu" id="gw-cmd-menu" hidden></div>
          <div class="gw-input-bar">
            <div class="gw-chips">
              <button class="gw-chip" type="button" onclick="window._gwQuickSend('/clear')">/clear</button>
              <button class="gw-chip" type="button" onclick="window._gwQuickSend('/new')">/new</button>
              <button class="gw-chip" type="button" onclick="window._gwQuickSend('/status')">/status</button>
              <button class="gw-chip" type="button" onclick="window._gwQuickSend('/help')">/help</button>
            </div>
            <label class="gw-sync ${bound ? "" : "off"}" title="${bound ? "同时发送到已绑定的钉钉群" : "先点右上角 ⚙ 绑定钉钉群"}">
              <input type="checkbox" id="gw-sync-cb" ${bound && SYNC_GROUP ? "checked" : ""} ${bound ? "" : "disabled"} onchange="window._gwToggleSync(this.checked)" />
              同步钉钉群
            </label>
          </div>
          <div class="gw-quote" id="gw-quote" ${QUOTE_TAG ? "" : "hidden"}>
            <span>引用 <strong class="mono">#${esc(QUOTE_TAG)}</strong></span>
            <button type="button" onclick="window._gwQuote('')">×</button>
          </div>
          <div class="gw-pending-imgs" id="gw-pending-imgs" hidden></div>
          <textarea class="gw-ta" id="gw-ta" placeholder="${esc(ph)}"></textarea>
          <div class="gw-send-row">
            <span class="gw-kbd">Enter 发送 · Shift+Enter 换行</span>
            <button class="gw-send" id="gw-send" type="button" onclick="window._gwSend()">${ICON.send} 发送</button>
          </div>
        </div>
      </div>
      </div>
    `;
    _sideSig = calcSideSig();

    const ta = $("#gw-ta");
    if (ta) {
      ta.addEventListener("input", () => updateCmdMenu(ta.value));
      ta.addEventListener("paste", e => {
        const items = (e.clipboardData && e.clipboardData.items) || [];
        for (const it of items) {
          if (it.kind === "file" && it.type.startsWith("image/")) {
            e.preventDefault();
            uploadImageFile(it.getAsFile());
          }
        }
      });
      ta.addEventListener("keydown", e => {
        if (handleCmdMenuKey(e, ta)) return;
        if (e.key === "Enter" && !e.shiftKey && !e.isComposing) {
          e.preventDefault();
          hideCmdMenu();
          window._gwSend();
        }
      });
    }
    const win = root.querySelector(".gw-win");
    if (win) {
      win.addEventListener("dragover", e => {
        if (e.dataTransfer && Array.from(e.dataTransfer.types || []).includes("Files")) {
          e.preventDefault();
          win.classList.add("drag-over");
        }
      });
      win.addEventListener("dragleave", () => win.classList.remove("drag-over"));
      win.addEventListener("drop", e => {
        win.classList.remove("drag-over");
        const files = (e.dataTransfer && e.dataTransfer.files) || [];
        const imgs = Array.from(files).filter(f => f.type && f.type.startsWith("image/"));
        if (!imgs.length) return;
        e.preventDefault();
        imgs.slice(0, 4).forEach(uploadImageFile);
      });
    }
    const msgs = $("#gw-msgs");
    if (msgs) {
      restoreLogScroll({});
      msgs.scrollTop = msgs.scrollHeight;
      msgs.addEventListener("scroll", () => {
        const b = $("#gw-to-bot");
        if (b) b.hidden = msgs.scrollHeight - msgs.scrollTop - msgs.clientHeight < 100;
      });
    }
    _rendered = true;
    _msgSig = calcSig();
  }

  /* 进度窗只讲节点：Claude 的过程说明；命令 / 工具只归纳成一句「在做什么」 */
  function stageLabel(stage) {
    const st = String(stage || "");
    const m = st.match(/^(Bash|Read|Grep|Glob|Edit|MultiEdit|Write|NotebookEdit|WebSearch|WebFetch|Task|Agent|Skill|ToolSearch|mcp__\S+|[A-Z][A-Za-z]+)(?:\s|$)/);
    if (!m || m[1] === "Claude") return st || "Claude 正在处理…";
    const t = m[1];
    if (/^(Edit|MultiEdit|Write|NotebookEdit)$/.test(t)) return "正在修改文件…";
    if (/^(Read|Grep|Glob)$/.test(t)) return "正在查看代码…";
    if (/^Web/.test(t)) return "正在查资料…";
    if (t === "Bash") return "正在执行…";
    return "正在处理…";
  }
  function renderJobNotes(job) {
    const notes = Array.isArray(job.notes) ? job.notes : [];
    if (!notes.length) return "";
    // 和桌面版会话一样：说明是正文，中间的操作折成一行概括，不展示命令和输出
    const actText = a => [["cmd", "执行了", "条命令"], ["edit", "修改了", "次文件"], ["read", "查看了", "次代码"], ["other", "用了", "次其他工具"]]
      .filter(x => a && a[x[0]]).map(x => `${x[1]} ${a[x[0]]} ${x[2]}`).join(" · ");
    return `<div class="gw-notes" data-log="${esc(`${job.cwd || ""}@${job.started_ts || ""}`)}">${notes.map(n =>
      (n.text ? `<div class="gw-note" title="${esc(n.at || "")}">${renderMd(n.text)}</div>` : "") +
      (actText(n.acts) ? `<div class="gw-acts">${actText(n.acts)}</div>` : "")).join("")}</div>`;
  }
  /* 卡片会整体重绘：记住每个详情区的滚动位置；原来在底部的继续跟到最新 */
  function captureLogScroll() {
    const m = {};
    document.querySelectorAll(".gw-notes[data-log]").forEach(el => {
      m[el.getAttribute("data-log")] = el.scrollHeight - el.scrollTop - el.clientHeight < 40 ? -1 : el.scrollTop;
    });
    return m;
  }
  function restoreLogScroll(m) {
    document.querySelectorAll(".gw-notes[data-log]").forEach(el => {
      const v = m[el.getAttribute("data-log")];
      el.scrollTop = v === undefined || v < 0 ? el.scrollHeight : v;
    });
  }

  /* 收不到群消息：不属于某个项目，只在「全部会话」的消息流末尾提示，恢复后自动消失。
     发送失败已经标在对应会话的那条消息下面，这里不重复 */
  function listenErrText() {
    return !SCOPE && ST && ST.running && ST.listen_error ? `暂时收不到钉钉群消息，正在自动重试：${ST.listen_error}` : "";
  }

  function calcSig() {
    const last = MSGS[MSGS.length - 1];
    const jobSig = runningJobs().map(j => [j.id, j.cwd || "", j.started_ts, stageLabel(j.stage), JSON.stringify(j.notes || [])].join(":")).join(";");
    return `${SCOPE}:${listenErrText()}:${MSGS.length}:${last ? last.id + ":" + (last.text || "").length : ""}:${jobSig}`;
  }

  function patchChat() {
    if (!_rendered) return renderChat();
    const cfg = (ST && ST.config) || {};
    const on = !!(ST && ST.running);
    const bound = isGroupBound(cfg);
    const job = currentRunningJob();

    const dot = $("#gw-dot");
    if (dot) dot.className = "gw-dot" + (on ? " on" : "");
    const nm = $("#gw-name");
    if (nm) nm.textContent = SCOPE ? scopeName(SCOPE) : (cfg.group_name || "Claude 助手");
    const sub = $("#gw-sub");
    if (sub) {
      const nJobs = runningJobs().length;
      sub.textContent = job
        ? (nJobs > 1 ? `${nJobs} 个处理中` : `处理中 ${fmtElapsed(job.started_ts)}`)
        : (on ? "监听中" : (bound ? "已绑定未启动" : "本地对话"));
    }
    patchSide();
    document.querySelectorAll(".gw-think-time[data-started]").forEach(el => {
      const st = Number(el.getAttribute("data-started"));
      if (st) el.textContent = fmtElapsed(st);
    });

    const cb = $("#gw-sync-cb");
    if (cb) {
      cb.disabled = !bound;
      cb.checked = bound && SYNC_GROUP;
      const lbl = cb.closest(".gw-sync");
      if (lbl) lbl.className = "gw-sync" + (bound ? "" : " off");
    }

    const stopBtn = $("#gw-stop-btn");
    if (stopBtn) stopBtn.remove();  // 中止改到每张进行中卡片 / 侧边栏，避免一键误停所有项目
    const up = $("#gw-usage-pill");
    if (up) up.textContent = usagePillText();

    const sig = calcSig();
    if (sig === _msgSig) return;
    _msgSig = sig;
    const msgs = $("#gw-msgs");
    if (!msgs) return;
    const nearBot = msgs.scrollHeight - msgs.scrollTop - msgs.clientHeight < 110;
    const logPos = captureLogScroll();
    const top = msgs.scrollTop;
    msgs.innerHTML = renderMsgsHtml();
    restoreLogScroll(logPos);
    if (!nearBot) msgs.scrollTop = top;
    if (nearBot) {
      msgs.scrollTop = msgs.scrollHeight;
      const b = $("#gw-to-bot");
      if (b) b.hidden = true;
    } else {
      const b = $("#gw-to-bot");
      if (b) b.hidden = false;
    }
  }

  const MODEL_PRESETS = [
    ["sonnet", "Sonnet", "均衡推荐"],
    ["opus", "Opus", "深度推理"],
    ["fable", "Fable", "最强 · 最贵"],
    ["haiku", "Haiku", "极速轻量"],
  ];
  // 分诊每条消息都要跑一次，看重快和省，推荐项与主模型不同
  const ROUTE_MODEL_PRESETS = [
    ["sonnet", "Sonnet", "更准"],
    ["opus", "Opus", "较慢较贵"],
    ["fable", "Fable", "最慢最贵"],
    ["haiku", "Haiku", "快且省 · 默认"],
  ];
  const EFFORT_PRESETS = [
    ["low", "低", "极快"],
    ["medium", "中", "均衡"],
    ["high", "高", "深度"],
    ["xhigh", "超高", "攻坚"],
    ["max", "最大", "极限"],
  ];
  const CHAT_TOOL_PRESETS = [
    ["edit", "可编辑", "默认"],
    ["readonly", "只读", "仅查代码"],
    ["none", "纯对话", "不用工具"],
  ];
  const PERM_PRESETS = [
    ["acceptEdits", "仅当前目录", "沙盒默认"],
    ["auto", "自动模式", "智能放行"],
    ["bypassPermissions", "跳过权限", "完全放开"],
  ];
  const PERM_LABELS = {
    acceptEdits: "仅当前目录",
    auto: "自动模式",
    bypassPermissions: "跳过权限",
  };

  function initDraft() {
    const cfg = (ST && ST.config) || {};
    DRAFT = {
      group_id: cfg.group_id || "",
      group_name: cfg.group_name || "",
      sender_mode: cfg.sender_mode || "webhook",
      webhook_url: "",
      webhook_secret: "",
      webhook_keyword: cfg.webhook_keyword || "",
      default_cwd: cfg.default_cwd || "",
      default_model: cfg.default_model || "sonnet",
      default_effort: cfg.default_effort || "high",
      route_model: cfg.route_model || "haiku",
      permission_mode: cfg.permission_mode || "acceptEdits",
      chat_tools: cfg.chat_tools || "edit",
      require_prefix: cfg.require_prefix || "",
      poll_interval_sec: Number(cfg.poll_interval_sec || 4),
      allowed_sender_names: Array.isArray(cfg.allowed_sender_names)
        ? cfg.allowed_sender_names.join(", ")
        : (cfg.allowed_sender_names || ""),
      allow_self: cfg.allow_self !== false,
      notify_at_me: cfg.notify_at_me !== false,
      notify_progress: cfg.notify_progress === true,
      cost_warn_usd: Number(cfg.cost_warn_usd ?? 1.0),
      daily_warn_usd: Number(cfg.daily_warn_usd ?? 10.0),
      context_warn_tokens: Number(cfg.context_warn_tokens ?? 400000),
      asr_cmd: cfg.asr_cmd || "",
      // 多项目会话（界面用分钟 / 小时，保存时换算成秒）
      live_idle_min: Math.round(Number(cfg.live_idle_sec ?? 1800) / 60),
      fresh_idle_hours: Math.round(Number(cfg.session_fresh_idle_sec ?? 14400) / 360) / 10,
      max_live_sessions: Number(cfg.max_live_sessions ?? 4),
      // 授权与审查
      approval_mode: cfg.approval_mode || "high",
      approval_rules: { ...(cfg.approval_rules || {}) },
      approval_extra_bash: (cfg.approval_extra_bash || []).join("\n"),
      approval_timeout_min: Math.max(1, Math.round(Number(cfg.approval_timeout_sec ?? 600) / 60)),
    };
  }

  function syncDraftFromDom() {
    if (!DRAFT) return;
    const read = id => {
      const el = $(id);
      return el ? el.value : undefined;
    };
    const map = [
      ["#gw-group-id", "group_id"],
      ["#gw-group-name", "group_name"],
      ["#gw-group-id-manual", "group_id"],
      ["#gw-webhook-url", "webhook_url"],
      ["#gw-webhook-secret", "webhook_secret"],
      ["#gw-webhook-keyword", "webhook_keyword"],
      ["#gw-default-cwd", "default_cwd"],
      ["#gw-default-model-custom", "default_model"],
      ["#gw-route-model-custom", "route_model"],
      ["#gw-require-prefix", "require_prefix"],
      ["#gw-poll-sec", "poll_interval_sec"],
      ["#gw-allowed-names", "allowed_sender_names"],
      ["#gw-cost-warn", "cost_warn_usd"],
      ["#gw-daily-warn", "daily_warn_usd"],
      ["#gw-ctx-warn", "context_warn_tokens"],
      ["#gw-asr-cmd", "asr_cmd"],
      ["#gw-live-idle", "live_idle_min"],
      ["#gw-fresh-idle", "fresh_idle_hours"],
      ["#gw-max-live", "max_live_sessions"],
      ["#gw-ap-extra", "approval_extra_bash"],
      ["#gw-ap-timeout", "approval_timeout_min"],
    ];
    for (const [sel, key] of map) {
      const v = read(sel);
      if (v !== undefined) {
        const isNum = ["poll_interval_sec", "cost_warn_usd", "daily_warn_usd", "context_warn_tokens", "live_idle_min", "fresh_idle_hours", "max_live_sessions", "approval_timeout_min"].includes(key);
        const trimmed = isNum ? Number(v === "" ? 0 : v) : v.trim();
        // 避免切 Tab / 隐藏字段意外把已绑定的 group_id 或 group_name 清空
        if ((key === "group_id" || key === "group_name") && !trimmed) continue;
        DRAFT[key] = trimmed;
      }
    }
  }

  function renderSeg(key, options, currentVal, colsClass) {
    const cur = String(currentVal || "").toLowerCase();
    return `
      <div class="gw-seg ${colsClass}">
        ${options.map(([val, lbl, sub]) => `
          <button type="button" class="gw-seg-btn ${cur === String(val).toLowerCase() ? "active" : ""}" onclick="window._gwSetDraft('${key}','${val}')">
            <strong>${esc(lbl)}</strong>
            ${sub ? `<span>${esc(sub)}</span>` : ""}
          </button>
        `).join("")}
      </div>
    `;
  }

  // 现代美学独立设置弹窗（三标签页：连接 / 模型 / 高级）
  function renderSettingsModal() {
    let mask = $("#gw-modal-mask");
    if (!MODAL_OPEN) {
      if (mask) mask.remove();
      return;
    }
    if (!DRAFT) initDraft();
    if (!mask) {
      mask = document.createElement("div");
      mask.id = "gw-modal-mask";
      mask.className = "gw-modal-mask";
      mask.addEventListener("click", e => {
        if (e.target === mask) window._gwCloseSettings();
      });
      document.body.appendChild(mask);
    }

    const cfg = (ST && ST.config) || {};
    const on = !!(ST && ST.running);
    const isWebhook = DRAFT.sender_mode === "webhook";
    const groupOpts = GROUPS.map(g =>
      `<option value="${esc(g.id)}" data-name="${esc(g.name)}" ${g.id === DRAFT.group_id ? "selected" : ""}>${esc(g.name)}</option>`
    ).join("");
    const boundHint = DRAFT.group_id && !GROUPS.some(g => g.id === DRAFT.group_id)
      ? `<option value="${esc(DRAFT.group_id)}" data-name="${esc(DRAFT.group_name || "")}" selected>${esc(DRAFT.group_name || DRAFT.group_id)}</option>`
      : "";

    let tabBody = "";
    if (SET_TAB === "conn") {
      tabBody = `
        <div class="gw-card">
          <div class="gw-card-hd">
            <span class="gw-card-title">绑定钉钉群</span>
            <span class="gw-card-sub">用于双向收发消息</span>
          </div>
          <div class="gw-inline">
            <select class="gw-sel" id="gw-group-select" onchange="window._gwPickGroup()">
              <option value="">请选择要联动的钉钉群…</option>
              ${boundHint}${groupOpts}
            </select>
            <button class="gw-ft-btn" type="button" onclick="window._gwLoadGroups()">拉取群列表</button>
          </div>
          <input id="gw-group-id" type="hidden" value="${esc(DRAFT.group_id)}" />
          <input id="gw-group-name" type="hidden" value="${esc(DRAFT.group_name)}" />
        </div>

        <div class="gw-card">
          <div class="gw-card-hd">
            <span class="gw-card-title">回复方式</span>
            <span class="gw-card-sub">决定 Claude 怎么把结果发回群里</span>
          </div>
          <div class="gw-modes">
            <div class="gw-mode ${isWebhook ? "on" : ""}" onclick="window._gwSetDraft('sender_mode','webhook')">
              <div class="gw-mode-top"><strong>群机器人（推荐）</strong><span class="gw-radio"></span></div>
              <span>身份分开，不和你的消息混淆</span>
            </div>
            <div class="gw-mode ${!isWebhook ? "on" : ""}" onclick="window._gwSetDraft('sender_mode','dws_user')">
              <div class="gw-mode-top"><strong>我自己的账号</strong><span class="gw-radio"></span></div>
              <span>零额外配置，不用加机器人</span>
            </div>
          </div>
          ${isWebhook ? `
            <div class="gw-card-div"></div>
            <div class="gw-field">
              <div class="gw-field-hd">
                <span class="gw-field-lbl">Webhook 地址或 Token</span>
                ${cfg.has_webhook_url ? `<span class="gw-field-hint" style="color:var(--green)">已保存：${esc(cfg.webhook_url_masked)}</span>` : `<span class="gw-field-hint">群设置 → 机器人 → 自定义机器人</span>`}
              </div>
              <input class="gw-inp" id="gw-webhook-url" type="password" autocomplete="off" value="${esc(DRAFT.webhook_url)}" placeholder="${cfg.has_webhook_url ? "留空保持已保存的地址不变" : "https://oapi.dingtalk.com/robot/send?access_token=..."}" />
            </div>
            <div class="gw-grid2">
              <div class="gw-field">
                <span class="gw-field-lbl">加签密钥（可选）</span>
                <input class="gw-inp" id="gw-webhook-secret" type="password" autocomplete="off" value="${esc(DRAFT.webhook_secret)}" placeholder="${cfg.has_webhook_secret ? "已保存，留空不变" : "SEC..."}" />
              </div>
              <div class="gw-field">
                <span class="gw-field-lbl">安全关键词（可选）</span>
                <input class="gw-inp" id="gw-webhook-keyword" value="${esc(DRAFT.webhook_keyword)}" placeholder="例如：Claude" />
              </div>
            </div>
          ` : ""}
        </div>

        <div class="gw-card">
          <div class="gw-switch-row">
            <div class="gw-switch-info">
              <strong>回复时 @我 强提醒</strong>
              <span>用群机器人回复时附带 @本人，提升手机钉钉通知声音触达</span>
            </div>
            <button class="gw-switch ${DRAFT.notify_at_me ? "on" : ""}" type="button" role="switch" aria-checked="${DRAFT.notify_at_me}" onclick="window._gwSetDraft('notify_at_me', ${!DRAFT.notify_at_me})"></button>
          </div>
          <div class="gw-card-div"></div>
          <div class="gw-switch-row">
            <div class="gw-switch-info">
              <strong>钉钉同步执行进度</strong>
              <span>开始处理及长任务心跳发到群里（静默不 @），方便手机看状态</span>
            </div>
            <button class="gw-switch ${DRAFT.notify_progress ? "on" : ""}" type="button" role="switch" aria-checked="${DRAFT.notify_progress}" onclick="window._gwSetDraft('notify_progress', ${!DRAFT.notify_progress})"></button>
          </div>
          <div class="gw-card-div"></div>
          <div class="gw-switch-row">
            <div class="gw-switch-info">
              <strong>钉钉群消息监听</strong>
              <span>${on ? "正在实时同步群消息并自动回复" : "开启后自动拉取群里发来的消息"}</span>
            </div>
            <div style="display:flex;align-items:center;gap:10px">
              <button class="gw-ft-btn ghost" type="button" onclick="window._gwTestSend()">测试发送</button>
              <button class="gw-switch ${on ? "on" : ""}" type="button" role="switch" aria-checked="${on}" onclick="window._gwToggle(${!on})" title="${on ? "点击停止监听" : "点击启动监听"}"></button>
            </div>
          </div>
        </div>
      `;
    } else if (SET_TAB === "model") {
      tabBody = `
        <div class="gw-card">
          <div class="gw-card-hd">
            <span class="gw-card-title">Claude 模型与思考深度</span>
            <span class="gw-card-sub">${esc(DRAFT.default_model)} · ${esc(DRAFT.default_effort || "默认")}</span>
          </div>
          <p class="gw-desc" style="margin-top:-6px">不区分会话/任务模式，Claude 会根据你发的内容自行判断是讨论回答还是动手处理。</p>
          <div class="gw-field">
            <div class="gw-field-hd">
              <span class="gw-field-lbl">模型</span>
              <span class="gw-field-hint">常用别名，或下方填完整模型 ID</span>
            </div>
            ${renderSeg("default_model", MODEL_PRESETS, DRAFT.default_model, "c4")}
            <input class="gw-inp" id="gw-default-model-custom" value="${esc(DRAFT.default_model)}" placeholder="也可输入完整模型 ID，如 claude-sonnet-4-5" />
          </div>
          <div class="gw-card-div"></div>
          <div class="gw-field">
            <div class="gw-field-hd">
              <span class="gw-field-lbl">思考深度</span>
              <span class="gw-field-hint">越高越严谨，耗时与消耗越高</span>
            </div>
            ${renderSeg("default_effort", EFFORT_PRESETS, DRAFT.default_effort, "c5")}
          </div>
          <div class="gw-card-div"></div>
          <div class="gw-field">
            <div class="gw-field-hd">
              <span class="gw-field-lbl">权限模式</span>
              <span class="gw-field-hint">控制 Claude 可操作的范围</span>
            </div>
            ${renderSeg("permission_mode", PERM_PRESETS, DRAFT.permission_mode, "c3")}
            ${DRAFT.permission_mode === "bypassPermissions"
              ? `<p class="gw-desc" style="color:var(--amber);margin-top:2px">⚠ 将透传 <code>--dangerously-skip-permissions</code> 跳过所有权限确认，请确保仅本人账号在可信环境使用。</p>`
              : (DRAFT.permission_mode === "auto"
                ? `<p class="gw-desc" style="margin-top:2px">使用 Claude CLI 原生 <code>--permission-mode auto</code>，自动判断并放行安全操作。</p>`
                : `<p class="gw-desc" style="margin-top:2px">沙盒模式：自动通过当前工作目录内的编辑，并限制不要改动目录之外的文件。</p>`)}
          </div>
        </div>

        <div class="gw-card">
          <div class="gw-card-hd">
            <span class="gw-card-title">智能分诊模型</span>
            <span class="gw-card-sub">${esc(DRAFT.route_model || "haiku")}</span>
          </div>
          <p class="gw-desc" style="margin-top:-6px">判断每条消息该交给哪个项目时用的模型，与上面处理任务的模型互不影响。几乎每条消息都会调用一次，越强的模型通常分得越准，但派发更慢、用量更高。</p>
          <div class="gw-field">
            ${renderSeg("route_model", ROUTE_MODEL_PRESETS, DRAFT.route_model, "c4")}
            <input class="gw-inp" id="gw-route-model-custom" value="${esc(DRAFT.route_model)}" placeholder="也可输入完整模型 ID，留空 = haiku" />
          </div>
        </div>
      `;
    } else if (SET_TAB === "auth") {
      const cat = (ST && ST.config && ST.config.approval_catalog) || { rules: [], defaults: {}, levels: {} };
      const mode = DRAFT.approval_mode || "high";
      const on = apEffective(cat, mode, DRAFT.approval_rules);
      const off = mode === "off";
      const groups = {};
      for (const r of cat.rules || []) (groups[r.group] = groups[r.group] || []).push(r);
      const nOverride = Object.keys(DRAFT.approval_rules || {}).length;
      const lvColor = { critical: "var(--red, #ef4444)", high: "var(--amber, #f59e0b)", normal: "var(--ink-3)" };
      tabBody = `
        <div class="gw-card">
          <div class="gw-card-hd">
            <span class="gw-card-title">审查档位</span>
            <span class="gw-card-sub">${off ? "全部跳过" : `已启用 ${on.size} 条规则`}</span>
          </div>
          <p class="gw-desc" style="margin-top:-6px">Claude 执行命中规则的操作前，先在钉钉发审批消息（带「允许 / 拒绝」按钮），你批准后才执行；超时自动拒绝。普通的提交、推送等日常操作默认不审。</p>
          ${renderSeg("approval_mode", [
            ["off", "全部跳过", "所有操作直接执行"],
            ["critical", "只审很危险", "强推、删远端、正式服写操作…"],
            ["high", "危险都审（推荐）", "再加重置、发版、Jenkins…"],
          ], mode, "c3")}
          ${off ? `<p class="gw-desc" style="color:var(--amber);margin-top:6px">⚠ 已全部跳过审查：强制推送、GM 正式服写操作等也会直接执行。</p>` : ""}
        </div>
        <div class="gw-card" style="${off ? "opacity:.5;pointer-events:none" : ""}">
          <div class="gw-card-hd">
            <span class="gw-card-title">需要审查的操作</span>
            <span class="gw-card-sub">${nOverride ? `已单独调整 ${nOverride} 条 · <a href="javascript:void 0" onclick="window._gwApReset()">恢复档位默认</a>` : "按档位默认"}</span>
          </div>
          ${Object.entries(groups).map(([g, rs]) => `
            <div class="gw-field-lbl" style="margin:10px 0 4px">${esc(g)}</div>
            ${rs.map(r => `
              <div class="gw-switch-row" style="padding:5px 0">
                <div class="gw-switch-info">
                  <strong>${esc(r.label)} <span style="font-size:10.5px;font-weight:500;color:${lvColor[r.level] || "var(--ink-3)"}">· ${esc((cat.levels || {})[r.level] || r.level)}</span></strong>
                  <span><code>${esc(r.example)}</code></span>
                </div>
                <button class="gw-switch ${on.has(r.id) ? "on" : ""}" type="button" role="switch" aria-checked="${on.has(r.id)}" onclick="window._gwApToggle('${esc(r.id)}')"></button>
              </div>
            `).join("")}
          `).join("")}
        </div>
        <div class="gw-card" style="${off ? "opacity:.5;pointer-events:none" : ""}">
          <div class="gw-card-hd"><span class="gw-card-title">自定义与超时</span></div>
          <div class="gw-field">
            <div class="gw-field-hd">
              <span class="gw-field-lbl">额外需要审查的命令</span>
              <span class="gw-field-hint">每行一个正则，匹配 Bash 命令，如 <code>make\s+deploy</code></span>
            </div>
            <textarea class="gw-inp" id="gw-ap-extra" rows="3" style="resize:vertical;font-family:ui-monospace,monospace">${esc(DRAFT.approval_extra_bash || "")}</textarea>
          </div>
          <div class="gw-field">
            <div class="gw-field-hd">
              <span class="gw-field-lbl">等待审批时长（分钟）</span>
              <span class="gw-field-hint">超时未处理自动拒绝</span>
            </div>
            <input class="gw-inp" id="gw-ap-timeout" type="number" min="1" max="60" value="${esc(DRAFT.approval_timeout_min)}" />
          </div>
        </div>
      `;
    } else if (SET_TAB === "usage") {
      const u = USAGE || {};
      const td = u.today || {};
      const ss = u.session || {};
      const tot = u.total || {};
      const byMdl = Object.entries(u.by_model || {}).sort((a, b) => Number(b[1].total || 0) - Number(a[1].total || 0));
      const days = u.recent_days || [];
      const maxDay = Math.max(1, ...days.map(d => Number(d.total || 0)));
      const brkSum = Math.max(1, Number(tot.total || 0));
      const brkRows = [
        ["输入", Number(tot.input || 0), "#007FFF"],
        ["输出", Number(tot.output || 0), "#22c55e"],
        ["缓存写入", Number(tot.cache_create || 0), "#f59e0b"],
        ["缓存读取", Number(tot.cache_read || 0), "#8b5cf6"],
      ];
      const overDaily = Number(DRAFT.daily_warn_usd || 0) > 0 && Number(td.cost_usd || 0) >= Number(DRAFT.daily_warn_usd || 0);
      tabBody = `
        <div class="gw-kpis">
          <div class="gw-kpi">
            <span class="gw-kpi-lbl">当前会话</span>
            <span class="gw-kpi-val">${esc(fmtTok(ss.total))}</span>
            <span class="gw-kpi-sub">$${Number(ss.cost_usd || 0).toFixed(4)} · ${Number(ss.calls || 0)} 次</span>
          </div>
          <div class="gw-kpi" style="${overDaily ? "border-color:var(--amber-bd);background:var(--amber-bg)" : ""}">
            <span class="gw-kpi-lbl">今日${overDaily ? " ⚠ 超预算" : ""}</span>
            <span class="gw-kpi-val" style="${overDaily ? "color:var(--amber)" : ""}">${esc(fmtTok(td.total))}</span>
            <span class="gw-kpi-sub">$${Number(td.cost_usd || 0).toFixed(4)} · ${Number(td.calls || 0)} 次</span>
          </div>
          <div class="gw-kpi">
            <span class="gw-kpi-lbl">累计</span>
            <span class="gw-kpi-val">${esc(fmtTok(tot.total))}</span>
            <span class="gw-kpi-sub">$${Number(tot.cost_usd || 0).toFixed(4)} · ${Number(tot.calls || 0)} 次</span>
          </div>
        </div>

        <div class="gw-card">
          <div class="gw-card-hd">
            <span class="gw-card-title">费用与上下文预警</span>
            <span class="gw-card-sub">设为 0 关闭提醒</span>
          </div>
          <div class="gw-grid2" style="grid-template-columns:repeat(3,1fr)">
            <div class="gw-field">
              <span class="gw-field-lbl">单次 ($)</span>
              <input class="gw-inp" id="gw-cost-warn" type="number" step="0.1" min="0" value="${esc(DRAFT.cost_warn_usd)}" />
            </div>
            <div class="gw-field">
              <span class="gw-field-lbl">每日 ($)</span>
              <input class="gw-inp" id="gw-daily-warn" type="number" step="1" min="0" value="${esc(DRAFT.daily_warn_usd)}" />
            </div>
            <div class="gw-field">
              <span class="gw-field-lbl">上下文 (tok)</span>
              <input class="gw-inp" id="gw-ctx-warn" type="number" step="50000" min="0" value="${esc(DRAFT.context_warn_tokens)}" />
            </div>
          </div>
        </div>

        <div class="gw-card">
          <div class="gw-card-hd">
            <span class="gw-card-title">多项目会话</span>
            <span class="gw-card-sub">进程回收不丢上下文，下次自动续接</span>
          </div>
          <div class="gw-grid2" style="grid-template-columns:repeat(3,1fr)">
            <div class="gw-field">
              <span class="gw-field-lbl">空闲回收进程 (分钟)</span>
              <input class="gw-inp" id="gw-live-idle" type="number" step="5" min="1" max="1440" value="${esc(DRAFT.live_idle_min)}" />
            </div>
            <div class="gw-field">
              <span class="gw-field-lbl">多久没聊开新会话 (小时)</span>
              <input class="gw-inp" id="gw-fresh-idle" type="number" step="0.5" min="0" max="720" value="${esc(DRAFT.fresh_idle_hours)}" title="设为 0 则永远续接同一个会话" />
            </div>
            <div class="gw-field">
              <span class="gw-field-lbl">最多同时会话数</span>
              <input class="gw-inp" id="gw-max-live" type="number" step="1" min="1" max="12" value="${esc(DRAFT.max_live_sessions)}" />
            </div>
          </div>
        </div>

        <div class="gw-card">
          <div class="gw-card-hd">
            <span class="gw-card-title">Token 构成（累计）</span>
            <span class="gw-card-sub">含 Prompt Cache 读写</span>
          </div>
          ${brkRows.map(([lbl, v, color]) => `
            <div class="gw-stat-row">
              <span style="color:var(--ink-2)">${lbl}</span>
              <div class="gw-stat-track"><div class="gw-stat-fill" style="width:${Math.max(v ? 3 : 0, Math.round(v / brkSum * 100))}%;background:${color}"></div></div>
              <span class="gw-stat-num">${esc(fmtTok(v))}</span>
            </div>
          `).join("")}
        </div>

        <div class="gw-card">
          <div class="gw-card-hd">
            <span class="gw-card-title">按模型统计</span>
            <span class="gw-card-sub">${byMdl.length} 个模型</span>
          </div>
          ${byMdl.length ? byMdl.map(([m, b]) => `
            <div class="gw-switch-row" style="font-size:12px">
              <span class="mono" style="color:var(--ink);font-weight:600">${esc(m)}</span>
              <span class="gw-stat-num">${esc(fmtTok(b.total))} · $${Number(b.cost_usd || 0).toFixed(4)} · ${Number(b.calls || 0)} 次</span>
            </div>
          `).join("") : `<span class="gw-desc">暂无调用记录，发一条消息后这里会自动累计。</span>`}
        </div>

        ${days.length ? `
          <div class="gw-card">
            <div class="gw-card-hd">
              <span class="gw-card-title">最近 ${days.length} 天用量</span>
              <span class="gw-card-sub">峰值 ${esc(fmtTok(maxDay))}</span>
            </div>
            <div class="gw-days">
              ${days.map(d => {
                const h = Math.max(4, Math.round(Number(d.total || 0) / maxDay * 54));
                return `<div class="gw-day" title="${esc(d.date)}: ${esc(fmtTok(d.total))} tok · $${Number(d.cost_usd || 0).toFixed(4)}">
                  <div class="gw-day-bar" style="height:${h}px"></div>
                  <span class="gw-day-lbl">${esc((d.date || "").slice(5))}</span>
                </div>`;
              }).join("")}
            </div>
          </div>
        ` : ""}
      `;
    } else {
      tabBody = `
        <div class="gw-card">
          <div class="gw-field">
            <div class="gw-field-hd">
              <span class="gw-field-lbl">工具权限</span>
              <span class="gw-field-hint">默认可编辑，能直接帮你处理工作任务</span>
            </div>
            ${renderSeg("chat_tools", CHAT_TOOL_PRESETS, DRAFT.chat_tools, "c3")}
          </div>
          <div class="gw-card-div"></div>
          <div class="gw-field">
            <div class="gw-field-hd">
              <span class="gw-field-lbl">默认工作目录</span>
              <span class="gw-field-hint">可选</span>
            </div>
            <div class="gw-inline">
              <input class="gw-inp" id="gw-default-cwd" value="${esc(DRAFT.default_cwd)}" placeholder="如：/Volumes/Work/MyProject 或 D:\\Work\\MyProject" />
              <button class="gw-ft-btn" type="button" onclick="window._gwPickCwd()">选择目录</button>
            </div>
          </div>
        </div>

        <div class="gw-card">
          <div class="gw-card-hd">
            <span class="gw-card-title">触发与权限</span>
            <span class="gw-card-sub">默认仅本人可用</span>
          </div>
          <div class="gw-switch-row">
            <div class="gw-switch-info">
              <strong>允许本人账号触发</strong>
              <span>当前识别：${esc((ST && ST.owner && ST.owner.user_name) || "自动检测中")}</span>
            </div>
            <button class="gw-switch ${DRAFT.allow_self ? "on" : ""}" type="button" role="switch" aria-checked="${DRAFT.allow_self}" onclick="window._gwSetDraft('allow_self', ${!DRAFT.allow_self})"></button>
          </div>
          <div class="gw-card-div"></div>
          <div class="gw-grid2">
            <div class="gw-field">
              <span class="gw-field-lbl">触发前缀</span>
              <input class="gw-inp" id="gw-require-prefix" value="${esc(DRAFT.require_prefix)}" placeholder="留空 = 每条触发" />
            </div>
            <div class="gw-field">
              <span class="gw-field-lbl">轮询间隔（秒）</span>
              <input class="gw-inp" id="gw-poll-sec" type="number" min="2" max="120" value="${esc(DRAFT.poll_interval_sec)}" />
            </div>
          </div>
          <div class="gw-field">
            <span class="gw-field-lbl">额外白名单姓名（逗号分隔）</span>
            <input class="gw-inp" id="gw-allowed-names" value="${esc(DRAFT.allowed_sender_names)}" placeholder="例如：张三, 李四" />
          </div>
          <div class="gw-field">
            <span class="gw-field-lbl">手动填写群 ID（下拉搜不到群时用）</span>
            <input class="gw-inp" id="gw-group-id-manual" value="${esc(DRAFT.group_id)}" placeholder="openConversationId" />
          </div>
          <div class="gw-field">
            <span class="gw-field-lbl">语音转文字命令（可选）</span>
            <input class="gw-inp" id="gw-asr-cmd" value="${esc(DRAFT.asr_cmd)}" placeholder="留空：优先用钉钉自带转写，其次自动检测本机 whisper；支持 {audio}" />
          </div>
        </div>

        <div class="gw-card">
          <div class="gw-switch-row">
            <div class="gw-switch-info">
              <strong>清空本地聊天记录</strong>
              <span>仅清除本窗口显示的历史，不影响钉钉群</span>
            </div>
            <button class="gw-ft-btn danger" type="button" onclick="window._gwClearMessages()">清空</button>
          </div>
          <div class="gw-card-div"></div>
          <div class="gw-field">
            <span class="gw-field-lbl">独立拆出运行命令</span>
            <div class="gw-code-line">python3 -m gateway --data "${esc((ST && ST.data_dir) || "")}"</div>
          </div>
        </div>
      `;
    }

    mask.innerHTML = `
      <div class="gw-modal" role="dialog" aria-modal="true" aria-label="会话设置">
        <div class="gw-modal-hd">
          <div class="gw-modal-title">
            <span class="gw-modal-ico">${ICON.gear}</span>
            <div>
              <h3>会话设置</h3>
              <p>配置钉钉群联动、Claude 模型与思考度</p>
            </div>
          </div>
          <div style="display:flex;align-items:center;gap:8px">
            <span class="gw-pill-st ${on ? "on" : ""}">${on ? "监听中" : "未启动"}</span>
            <button class="gw-ibtn" type="button" onclick="window._gwCloseSettings()" title="关闭">${ICON.close}</button>
          </div>
        </div>

        <div class="gw-tabs-wrap">
          <div class="gw-tabs" role="tablist">
            <button type="button" role="tab" class="gw-tab ${SET_TAB === "conn" ? "active" : ""}" onclick="window._gwSetTab('conn')">钉钉连接</button>
            <button type="button" role="tab" class="gw-tab ${SET_TAB === "model" ? "active" : ""}" onclick="window._gwSetTab('model')">模型与权限</button>
            <button type="button" role="tab" class="gw-tab ${SET_TAB === "auth" ? "active" : ""}" onclick="window._gwSetTab('auth')">授权与审查</button>
            <button type="button" role="tab" class="gw-tab ${SET_TAB === "usage" ? "active" : ""}" onclick="window._gwSetTab('usage')">用量</button>
            <button type="button" role="tab" class="gw-tab ${SET_TAB === "adv" ? "active" : ""}" onclick="window._gwSetTab('adv')">高级</button>
          </div>
        </div>

        <div class="gw-modal-bd">
          ${tabBody}
        </div>

        <div class="gw-modal-ft">
          <span class="gw-desc">${esc(DRAFT.default_model)} / ${esc(DRAFT.default_effort || "默认")} · ${esc(PERM_LABELS[DRAFT.permission_mode] || "仅当前目录")}</span>
          <div style="display:flex;gap:8px">
            <button class="gw-ft-btn ghost" type="button" onclick="window._gwCloseSettings()">取消</button>
            <button class="gw-ft-btn primary" type="button" onclick="window._gwSaveConfig()">保存设置</button>
          </div>
        </div>
      </div>
    `;
  }

  async function loadGateway(quiet) {
    try {
      const res = await api("/api/gateway/status");
      ST = res;
      MSGS = res.messages || [];
      TASKS = res.tasks || [];
      SESS = res.active_session || null;
      ACTIVE_TURN = res.active_turn || null;
      TURNS = res.active_turns || [];
      OVERVIEW = res.overview || OVERVIEW;
      APPROVALS = res.approvals || (res.overview ? [] : APPROVALS);
      ROUTE_TODAY = res.route_today || ROUTE_TODAY;
      USAGE = res.usage || USAGE;
      if (SCOPE && !OVERVIEW.some(x => x.key === SCOPE)) SCOPE = "";
      updateBadge({ running: res.running, running_tasks: (TURNS.length || (ACTIVE_TURN ? 1 : 0)) + TASKS.filter(t => t.status === "running").length });
      if (SCOPE) await pollMessages();
      else patchChat();
      if (MODAL_OPEN) renderSettingsModal();
    } catch (e) {
      if (!quiet) toast("加载智能会话状态失败：" + (e.message || e), 4200);
    }
  }

  async function pollMessages() {
    if (CUR_VIEW !== "gateway") return;
    if (!ST) return loadGateway(true);   // 首次加载失败（多半正赶上后台重启）：补拉一次，否则会一直显示「本地对话」、不能同步钉钉群
    try {
      const res = await api(`/api/gateway/messages?limit=${SCOPE ? 200 : 150}${SCOPE ? `&cwd=${encodeURIComponent(SCOPE)}` : ""}`);
      if (!res || !res.ok) return;
      if (ST) {
        ST.running = res.running;
        if (res.listen_error !== undefined) ST.listen_error = res.listen_error;
      }
      MSGS = res.messages || [];
      TASKS = res.tasks || [];
      SESS = res.active_session || null;
      ACTIVE_TURN = res.active_turn || null;
      TURNS = res.active_turns || [];
      OVERVIEW = res.overview || OVERVIEW;
      APPROVALS = res.approvals || (res.overview ? [] : APPROVALS);
      ROUTE_TODAY = res.route_today || ROUTE_TODAY;
      USAGE = res.usage || USAGE;
      updateBadge({ running: res.running, running_tasks: (TURNS.length || (ACTIVE_TURN ? 1 : 0)) + TASKS.filter(t => t.status === "running").length });
      patchChat();
    } catch (_) {}
  }

  document.addEventListener("keydown", e => {
    if (e.key === "Escape") {
      if ($("#gw-lightbox")) return window._gwCloseLightbox();
      if (MODAL_OPEN) window._gwCloseSettings();
    }
  });

  window._gwOpenLightbox = url => {
    window._gwCloseLightbox();
    if (!url) return;
    const mask = document.createElement("div");
    mask.id = "gw-lightbox";
    mask.className = "gw-lightbox";
    mask.onclick = e => { if (e.target === mask) window._gwCloseLightbox(); };
    mask.innerHTML = `<button class="gw-lightbox-close" type="button" onclick="window._gwCloseLightbox()" title="关闭">×</button><img src="${esc(url)}" alt="图片预览" />`;
    document.body.appendChild(mask);
  };
  window._gwCloseLightbox = () => {
    const el = $("#gw-lightbox");
    if (el) el.remove();
  };

  window.loadGateway = loadGateway;
  window._gwStageLabel = stageLabel;
  window._gwFmtElapsed = fmtElapsed;

  /* 会话任务详情：「智能任务」列表里点开看原话、过程和结果；没做完的每 3 秒刷新，做完直接接上结果 */
  const JOB_LABEL = {
    running: ["处理中", "accent"], approval: ["等你审批", "amber"], background: ["等后台任务", ""], queued: ["排队中", ""],
    done: ["已完成", "green"], error: ["出错", "red"], stopped: ["已中止", ""], need_info: ["等你补充", "amber"], cannot: ["无法完成", "amber"],
  };
  window._gwJobLabel = st => JOB_LABEL[st] || [st, ""];
  function fmtDur(sec) {
    const s = Math.round(Number(sec || 0));
    return !s ? "" : s < 60 ? `${s} 秒` : s < 3600 ? `${Math.floor(s / 60)} 分 ${s % 60} 秒` : `${Math.floor(s / 3600)} 小时 ${Math.floor(s % 3600 / 60)} 分`;
  }
  function jobDetailHtml(j) {
    const [lbl, cls] = window._gwJobLabel(j.status);
    const meta = [
      j.live ? (j.started_ts && j.status !== "queued" ? `已进行 ${fmtElapsed(j.started_ts)}` : "") : [j.started_at && `开始 ${j.started_at.slice(5, 16)}`, j.ended_at && `结束 ${j.ended_at.slice(5, 16)}`, fmtDur(j.duration_sec) && `用时 ${fmtDur(j.duration_sec)}`].filter(Boolean).join(" · "),
      [j.model, j.effort].filter(Boolean).join(" · "),
      j.tokens ? `${fmtTok(j.tokens)} tok` : "", j.cost_usd ? `$${Number(j.cost_usd).toFixed(3)}` : "",
    ].filter(Boolean);
    const sec = (t, h) => h ? `<div class="gw-jd-sec"><h4>${t}</h4>${h}</div>` : "";
    const stage = !j.live ? "" : j.status === "approval" || j.status === "background" ? (j.note || "") : j.status === "queued" ? "项目正在做别的任务，做完自动开始" : stageLabel(j.stage);
    return `<div class="gw-jd">
      <div class="gw-jd-top"><span class="tag ${cls}">${esc(lbl)}</span><span class="tag ${j.project ? "accent" : ""}">${esc(j.project || "通用助手")}</span>${meta.map(x => `<span class="mono">${esc(x)}</span>`).join("")}</div>
      ${stage ? `<div class="gw-jd-stage">${esc(stage)}</div>` : ""}
      ${sec("需求原话", `<div class="gw-jd-box" style="white-space:pre-wrap">${esc(j.prompt || j.title || "")}</div>`)}
      ${sec("处理过程", renderJobNotes(j))}
      ${j.error ? sec("出错原因", `<div class="gw-jd-box" style="color:var(--red);white-space:pre-wrap">${esc(j.error)}</div>`) : ""}
      ${sec(j.live ? "已给出的答复" : "结果", j.result ? `<div class="gw-bubble gw-jd-res">${renderMd(j.result)}</div>` : (j.live || j.error ? "" : `<div class="gw-jd-box" style="color:var(--ink-3)">没有留下文字结果</div>`))}
    </div>`;
  }
  let _jobTimer = null;
  window._gwOpenJob = async id => {
    injectStyles();
    const load = async () => { try { return await api(`/api/gateway/job?id=${encodeURIComponent(id)}`); } catch (_) { return null; } };
    const res = await load();
    if (!res || !res.ok) return toast((res && res.msg) || "读取任务详情失败", 3600);
    let j = res.job, sig = "";
    openModal(j.title || "会话任务", `<div id="gw-job-bd"></div>`, `<span id="gw-job-ft" style="display:flex;gap:8px"></span>`, "wide");
    const bd = $("#gw-job-bd"), ft = $("#gw-job-ft");
    const draw = () => {
      const log = captureLogScroll();
      bd.innerHTML = jobDetailHtml(j);
      restoreLogScroll(log);
      const s = `${j.live}:${j.status}`;
      if (s === sig) return;
      sig = s;
      const arg = v => `decodeURIComponent('${encodeJsArg(v)}')`;
      ft.innerHTML = `${j.live && j.status !== "queued" ? `<button class="btn subtle-danger" onclick="closeModal();stopGwJob(${arg(j.stop_key)}, ${arg(j.task_id || "")})">停止</button>` : ""}
        <button class="btn primary" onclick="closeModal();openGwJob(${arg(j.key)})">${j.status === "approval" ? "去审批" : "打开会话"}</button>`;
    };
    draw();
    clearInterval(_jobTimer);
    if (!j.live) return;
    const timer = _jobTimer = setInterval(async () => {
      if (!document.body.contains(bd)) return $("#modalRoot").hidden ? clearInterval(timer) : undefined;   // 被别的弹窗盖住时先停着
      const r = await load();
      if (!r || !document.body.contains(bd)) return;
      if (r.ok) { j = r.job; draw(); }
      if (!r.ok || !j.live) { clearInterval(timer); loadData(); }
    }, 3000);
  };
  window.syncGatewayBadge = sm => updateBadge(sm || (D && D.gateway));

  const SLASH_CMDS = [
    ["/clear", "清空上下文与本地聊天记录", true],
    ["/new", "开启新会话（保留历史记录）", true],
    ["/compact", "压缩当前上下文（Claude CLI）", true],
    ["/model ", "查看或切换模型（如 sonnet / opus / fable）", false],
    ["/effort ", "查看或切换思考深度（low/medium/high/xhigh/max）", false],
    ["/cwd ", "查看或切换默认工作目录", false],
    ["/status", "查看运行状态、模型与思考深度", true],
    ["/stop", "中止当前正在执行的任务", true],
    ["/help", "查看全部命令说明（支持任意 Claude CLI 命令）", true],
  ];
  let _cmdMatches = [];
  let _cmdIdx = 0;

  function hideCmdMenu() {
    const el = $("#gw-cmd-menu");
    if (el) el.hidden = true;
    _cmdMatches = [];
  }

  function updateCmdMenu(val) {
    const el = $("#gw-cmd-menu");
    if (!el) return;
    if (!val || !val.startsWith("/") || /\s/.test(val)) {
      hideCmdMenu();
      return;
    }
    const q = val.toLowerCase();
    _cmdMatches = SLASH_CMDS.filter(([c]) => c.trim().toLowerCase().startsWith(q));
    if (!_cmdMatches.length) {
      hideCmdMenu();
      return;
    }
    _cmdIdx = Math.min(_cmdIdx, _cmdMatches.length - 1);
    el.innerHTML = _cmdMatches.map(([cmd, desc], i) => `
      <button type="button" class="gw-cmd-item ${i === _cmdIdx ? "active" : ""}" onmousedown="event.preventDefault();window._gwPickSlash('${cmd}')">
        <code>${esc(cmd.trim())}</code>
        <span>${esc(desc)}</span>
      </button>
    `).join("");
    el.hidden = false;
  }

  function handleCmdMenuKey(e, ta) {
    const el = $("#gw-cmd-menu");
    if (!el || el.hidden || !_cmdMatches.length) return false;
    if (e.key === "ArrowDown") {
      e.preventDefault();
      _cmdIdx = (_cmdIdx + 1) % _cmdMatches.length;
      updateCmdMenu(ta.value);
      return true;
    }
    if (e.key === "ArrowUp") {
      e.preventDefault();
      _cmdIdx = (_cmdIdx - 1 + _cmdMatches.length) % _cmdMatches.length;
      updateCmdMenu(ta.value);
      return true;
    }
    if (e.key === "Escape") {
      e.preventDefault();
      hideCmdMenu();
      return true;
    }
    if (e.key === "Tab" || (e.key === "Enter" && !e.shiftKey && !e.isComposing)) {
      const [cmd] = _cmdMatches[_cmdIdx];
      if (e.key === "Enter" && ta.value.trim() === cmd.trim()) {
        hideCmdMenu();
        return false; // 已经输入完整命令时直接回车发送
      }
      e.preventDefault();
      window._gwPickSlash(cmd);
      return true;
    }
    return false;
  }

  window._gwPickSlash = cmd => {
    const ta = $("#gw-ta");
    if (!ta) return;
    ta.value = cmd;
    hideCmdMenu();
    ta.focus();
    ta.setSelectionRange(ta.value.length, ta.value.length);
  };

  window._gwOpenSettings = async () => {
    if (!ST) await loadGateway();
    initDraft();
    const cfg = (ST && ST.config) || {};
    SET_TAB = isGroupBound(cfg) ? "model" : "conn";
    MODAL_OPEN = true;
    renderSettingsModal();
  };
  window._gwCloseSettings = () => {
    MODAL_OPEN = false;
    DRAFT = null;
    renderSettingsModal();
  };
  window._gwOpenUsage = async () => {
    if (!ST) await loadGateway();
    initDraft();
    SET_TAB = "usage";
    MODAL_OPEN = true;
    renderSettingsModal();
  };
  window._gwSetTab = tab => {
    syncDraftFromDom();
    SET_TAB = ["conn", "model", "auth", "usage", "adv"].includes(tab) ? tab : "model";
    renderSettingsModal();
  };
  function apEffective(cat, mode, overrides) {
    if (mode === "off") return new Set();
    const set = new Set((cat.defaults || {})[mode] || []);
    for (const [id, v] of Object.entries(overrides || {})) v ? set.add(id) : set.delete(id);
    return set;
  }
  window._gwApToggle = id => {
    syncDraftFromDom();
    if (!DRAFT) initDraft();
    const cat = (ST && ST.config && ST.config.approval_catalog) || { defaults: {} };
    const mode = DRAFT.approval_mode || "high";
    const cur = apEffective(cat, mode, DRAFT.approval_rules).has(id);
    const dflt = ((cat.defaults || {})[mode] || []).includes(id);
    const rules = { ...(DRAFT.approval_rules || {}) };
    if (!cur === dflt) delete rules[id]; else rules[id] = !cur;
    DRAFT.approval_rules = rules;
    renderSettingsModal();
  };
  window._gwApReset = () => {
    syncDraftFromDom();
    if (!DRAFT) initDraft();
    DRAFT.approval_rules = {};
    renderSettingsModal();
  };
  window._gwSetDraft = (key, val) => {
    syncDraftFromDom();
    if (!DRAFT) initDraft();
    DRAFT[key] = val;
    renderSettingsModal();
  };

  window._gwToggleSync = val => { SYNC_GROUP = !!val; };
  window._gwScrollBottom = () => {
    const msgs = $("#gw-msgs");
    if (msgs) msgs.scrollTop = msgs.scrollHeight;
    const b = $("#gw-to-bot");
    if (b) b.hidden = true;
  };
  window._gwCopyRaw = async text => {
    try {
      await navigator.clipboard.writeText(text || "");
      toast("已复制");
    } catch (_) {
      toast("复制失败", 2800);
    }
  };
  window._gwQuote = tag => {
    QUOTE_TAG = (tag || "").replace(/^#/, "").trim();
    const q = $("#gw-quote");
    if (q) {
      q.hidden = !QUOTE_TAG;
      if (QUOTE_TAG) q.querySelector("span").innerHTML = `引用 <strong class="mono">#${esc(QUOTE_TAG)}</strong>`;
    }
    const ta = $("#gw-ta");
    if (ta && QUOTE_TAG) ta.focus();
  };
  window._gwFill = prefix => {
    const ta = $("#gw-ta");
    if (!ta) return;
    ta.value = prefix;
    ta.focus();
    ta.setSelectionRange(ta.value.length, ta.value.length);
  };
  window._gwQuickSend = async text => {
    const ta = $("#gw-ta");
    if (ta) ta.value = text;
    await window._gwSend();
  };

  function renderPendingImgs() {
    const box = $("#gw-pending-imgs");
    if (!box) return;
    box.hidden = PENDING_IMGS.length === 0;
    box.innerHTML = PENDING_IMGS.map((im, i) => `
      <div class="gw-pimg">
        <img src="${esc(im.url)}" alt="待发送图片" />
        <button type="button" title="移除" onclick="window._gwRemovePendingImg(${i})">×</button>
      </div>
    `).join("");
  }

  function uploadImageFile(file) {
    if (!file) return;
    if (PENDING_IMGS.length >= 4) return toast("一次最多附带 4 张图片", 2800);
    const reader = new FileReader();
    reader.onload = async () => {
      try {
        const res = await post("/api/gateway/upload-image", {
          data_base64: String(reader.result || ""),
          filename: file.name || "paste.png",
        });
        if (!res || !res.ok) return toast((res && res.msg) || "图片上传失败", 4200);
        PENDING_IMGS.push({ file: res.file, url: res.url });
        renderPendingImgs();
      } catch (e) {
        toast("图片上传失败：" + (e.message || e), 4200);
      }
    };
    reader.readAsDataURL(file);
  }

  window._gwRemovePendingImg = idx => {
    PENDING_IMGS.splice(idx, 1);
    renderPendingImgs();
  };

  window._gwSend = async () => {
    if (SENDING) return;
    const ta = $("#gw-ta");
    const text = (ta ? ta.value : "").trim();
    const imgFiles = PENDING_IMGS.map(im => im.file);
    if (!text && !imgFiles.length) return;
    SENDING = true;
    const btn = $("#gw-send");
    if (btn) btn.disabled = true;
    const cfg = (ST && ST.config) || {};
    const wantSync = isGroupBound(cfg) && SYNC_GROUP;
    const tag = QUOTE_TAG;
    try {
      const res = await post("/api/gateway/chat", { text, sync_to_group: wantSync, quoted_tag: tag, image_files: imgFiles, target_cwd: SCOPE });
      if (!res || !res.ok) {
        toast((res && res.msg) || "发送失败", 4200);
        return;
      }
      if (ta) ta.value = "";
      PENDING_IMGS = [];
      renderPendingImgs();
      if (tag) window._gwQuote("");
      if (res.sync_error) toast("同步钉钉失败：" + res.sync_error, 4200);
      await pollMessages();
      window._gwScrollBottom();
    } catch (e) {
      toast("发送失败：" + (e.message || e), 4200);
    } finally {
      SENDING = false;
      if (btn) btn.disabled = false;
    }
  };

  window._gwLoadGroups = async () => {
    syncDraftFromDom();
    try {
      toast("正在拉取钉钉群列表…");
      const res = await api("/api/gateway/groups");
      if (!res.ok) return toast(res.msg || "拉取失败", 4200);
      GROUPS = res.groups || [];
      renderSettingsModal();
      toast(`已拉取 ${GROUPS.length} 个群`);
    } catch (e) {
      toast("拉取失败：" + (e.message || e), 4200);
    }
  };
  window._gwPickGroup = () => {
    const sel = $("#gw-group-select");
    if (!sel || !sel.value) return;
    const opt = sel.options[sel.selectedIndex];
    if (!DRAFT) initDraft();
    DRAFT.group_id = sel.value;
    DRAFT.group_name = (opt && opt.dataset && opt.dataset.name) ? opt.dataset.name : sel.value;
    const gid = $("#gw-group-id");
    const gnm = $("#gw-group-name");
    if (gid) gid.value = DRAFT.group_id;
    if (gnm) gnm.value = DRAFT.group_name;
  };
  window._gwPickCwd = async () => {
    syncDraftFromDom();
    if (!DRAFT) initDraft();
    const cur = DRAFT.default_cwd || "";
    const bridge = window.assistantBridge;
    let picked = "";
    try {
      if (bridge && typeof bridge.pickFolder === "function") {
        const res = await bridge.pickFolder(cur || undefined);
        picked = res && res.path ? res.path : "";
      } else {
        picked = (prompt("输入默认工作目录绝对路径：", cur) || "").trim();
      }
    } catch (e) {
      toast("打开目录选择器失败：" + (e.message || e), 4200);
      return;
    }
    if (!picked) return;
    DRAFT.default_cwd = picked;
    const inp = $("#gw-default-cwd");
    if (inp) inp.value = picked;
    toast("已选择目录：" + picked);
  };

  function collectPatch() {
    syncDraftFromDom();
    if (!DRAFT) initDraft();
    const d = { ...DRAFT };
    if (d.live_idle_min !== undefined) d.live_idle_sec = Math.round(Number(d.live_idle_min || 30) * 60);
    if (d.fresh_idle_hours !== undefined) d.session_fresh_idle_sec = Math.round(Number(d.fresh_idle_hours || 0) * 3600);
    delete d.live_idle_min;
    delete d.fresh_idle_hours;
    if (d.approval_timeout_min !== undefined) d.approval_timeout_sec = Math.round(Number(d.approval_timeout_min || 10) * 60);
    delete d.approval_timeout_min;
    if (typeof d.approval_extra_bash === "string") d.approval_extra_bash = d.approval_extra_bash.split("\n").map(x => x.trim()).filter(Boolean);
    return d;
  }

  window._gwSaveConfig = async () => {
    try {
      const res = await post("/api/gateway/config", collectPatch());
      if (!res.ok) return toast(res.msg || "保存失败", 4200);
      toast("设置已保存");
      if (ST) ST.config = res.config || ST.config;
      initDraft();
      await loadGateway();
    } catch (e) {
      toast("保存失败：" + (e.message || e), 4200);
    }
  };
  window._gwToggle = async enable => {
    try {
      if (enable) await post("/api/gateway/config", collectPatch());
      const res = await post("/api/gateway/toggle", { enabled: !!enable });
      toast(res.msg || (enable ? "已启动" : "已停止"), res.ok ? 2800 : 4200);
      await loadGateway();
    } catch (e) {
      toast("操作失败：" + (e.message || e), 4200);
    }
  };
  window._gwTestSend = async () => {
    try {
      await post("/api/gateway/config", collectPatch());
      const res = await post("/api/gateway/test-webhook", {});
      toast(res.msg || (res.ok ? "测试消息已发送" : "发送失败"), res.ok ? 2800 : 4200);
      await loadGateway();
    } catch (e) {
      toast("发送失败：" + (e.message || e), 4200);
    }
  };
  window._gwSelectScope = async key => {
    SCOPE = key || "";
    try { localStorage.setItem("gw-scope", SCOPE); } catch (_) {}
    MSGS = [];
    _msgSig = "";
    _sideSig = "";
    renderChat();
    await pollMessages();
    window._gwScrollBottom();
  };
  window._gwToggleSide = () => {
    SIDE_OPEN = !SIDE_OPEN;
    try { localStorage.setItem("gw-side", SIDE_OPEN ? "1" : "0"); } catch (_) {}
    const side = $("#gw-side");
    if (side) side.classList.toggle("collapsed", !SIDE_OPEN);
  };
  window._gwApprove = async (id, allow) => {
    try {
      const res = await post("/api/gateway/approval", { id, allow });
      toast(res.msg || (res.ok ? "已处理" : "操作失败"));
      APPROVALS = APPROVALS.filter(a => a.id !== id);
      _sideSig = "";
      await pollMessages();
    } catch (e) {
      toast("操作失败：" + (e.message || e), 4200);
    }
  };
  window._gwSessionAction = async (action, key) => {
    try {
      const res = await post("/api/gateway/session-action", { action, key });
      toast(res.msg || (res.ok ? "已完成" : "操作失败"));
      _sideSig = "";
      await pollMessages();
    } catch (e) {
      toast("操作失败：" + (e.message || e), 4200);
    }
  };
  window._gwResetSession = async () => {
    if (SCOPE) return window._gwSessionAction("reset", SCOPE);
    try {
      await post("/api/gateway/reset-session", {});
      await post("/api/gateway/clear-messages", {});
      MSGS = [];
      ACTIVE_TURN = null;
      _msgSig = "";
      if (QUOTE_TAG) window._gwQuote("");
      patchChat();
      toast("已清空当前会话");
      await pollMessages();
    } catch (e) {
      toast("清空失败：" + (e.message || e), 4200);
    }
  };
  window._gwStopTask = async tid => {
    try {
      const res = await post("/api/gateway/stop-task", { task_id: tid });
      toast(res.msg || "已中止");
      await pollMessages();
    } catch (e) {
      toast("中止失败：" + (e.message || e), 4200);
    }
  };
  window._gwClearMessages = async () => {
    try {
      const res = await post("/api/gateway/clear-messages", {});
      toast(res.msg || "已清空");
      MSGS = [];
      _msgSig = "";
      await loadGateway();
    } catch (e) {
      toast("清空失败：" + (e.message || e), 4200);
    }
  };

  if (!_pollTimer) {
    _pollTimer = setInterval(pollMessages, 1500);
    setInterval(() => {
      if (CUR_VIEW !== "gateway") return;
      const jobs = runningJobs();
      if (!jobs.length) return;
      document.querySelectorAll(".gw-think-time[data-started]").forEach(el => {
        const st = Number(el.getAttribute("data-started"));
        if (st) el.textContent = fmtElapsed(st);
      });
      const sub = $("#gw-sub");
      if (sub) sub.textContent = jobs.length > 1 ? `${jobs.length} 个处理中` : `处理中 ${fmtElapsed(jobs[0].started_ts)}`;
    }, 1000);
  }
})();
