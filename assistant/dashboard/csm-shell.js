/* CSM 钉钉私人助手扩展界面（独立模块化，纯原生 JS）
 * 覆盖：
 * 1. 运行环境检测与授权引导（Python 3 / dws 安装与授权 / Jira PAT 引导 / Jenkins 权限提示）
 * 2. 我的身份（钉钉 / Git / Jira 自动识别 + 常用别名）
 * 3. 项目与多仓库管理（CRUD）+ AI 自主探索本机项目（勾选导入 + 忽略列表）
 * 4. Jenkins 权限自适应：readonly 模式下自动隐藏需要 API 权限的构建操作按钮
 */
(function () {
  'use strict';

  const bridge = window.assistantBridge || null;
  const REPO_TYPES = [
    { value: 'code', label: '代码 (code)' },
    { value: 'art', label: '资源 (art)' },
    { value: 'level', label: '关卡 (level)' },
    { value: 'config', label: '配置 (config)' }
  ];
  const LFS_MODES = [
    { value: 'skip', label: '跳过 LFS (skip)' },
    { value: 'on_demand', label: '按需拉取 (on_demand)' },
    { value: 'full', label: '完整拉取 (full)' }
  ];

  const esc = s => String(s == null ? '' : s).replace(/[&<>"']/g, c => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
  }[c]));

  function safeHttpUrl(raw) {
    try {
      const u = new URL(String(raw || ''));
      return (u.protocol === 'http:' || u.protocol === 'https:') ? u.toString() : '';
    } catch (_) {
      return '';
    }
  }

  let envState = null;
  let hostState = null;
  let wpState = null; // 工作画像与首次引导状态（/api/workprofile）
  let wpPoll = null;
  let lastScan = null;
  let dwsLogUnsub = null;
  let claudeLogUnsub = null;
  let projectsCache = { jira_base: 'https://jira.dragonplus.vip', projects: [], ignored_paths: [] };

  const AUTH_META = {
    dws: { title: '钉钉账号 (dws)', desc: '需要钉钉本人授权才能读取消息、待办和日程。', btn: '去授权钉钉' },
    jira: { title: 'Jira 账号', desc: '连接 Jira 后可自动同步与跟进分配给你的个人工单。', btn: '去连接 Jira' },
    jenkins: { title: 'Jenkins 个人账号', desc: '当前为只读构建信息模式，如需查看完整日志或触发构建，请配置个人 API Token。', btn: '去授权 Jenkins' },
    claude: { title: 'Claude AI (claude CLI)', desc: '需要登录 Claude AI 才能启用 AI 任务分析与项目智能归类。', btn: '去授权 Claude AI' },
    gm_prod: { title: 'GM 正式服 (gm-prod)', desc: '授权后可按项目查看与审核 GM 正式服的动态资源发布申请。', btn: '去授权 GM 正式服' },
    profile: { title: '工作画像', desc: 'AI 研判未开启：先授权 Claude 并确认你的工作画像，助手才会按你的职责自动把消息分给你。', btn: '去完成首次引导' }
  };

  function isDismissed(scopeKey) {
    try { return sessionStorage.getItem(`csm_auth_dismiss_${scopeKey}`) === '1'; } catch (_) { return false; }
  }
  function setDismissed(scopeKey) {
    try { sessionStorage.setItem(`csm_auth_dismiss_${scopeKey}`, '1'); } catch (_) {}
  }

  function clearDwsLogSub() {
    if (dwsLogUnsub) { try { dwsLogUnsub(); } catch (_) {} dwsLogUnsub = null; }
    if (claudeLogUnsub) { try { claudeLogUnsub(); } catch (_) {} claudeLogUnsub = null; }
  }

  async function api(url, opts = {}) {
    const resp = await fetch(url, {
      cache: 'no-store',
      headers: opts.body ? { 'Content-Type': 'application/json' } : undefined,
      ...opts,
      body: opts.body && typeof opts.body !== 'string' ? JSON.stringify(opts.body) : opts.body
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok || data.ok === false) {
      throw new Error(data.msg || data.error || `HTTP ${resp.status}`);
    }
    return data;
  }

  function injectStyles() {
    if (document.getElementById('csm-shell-styles')) return;
    const style = document.createElement('style');
    style.id = 'csm-shell-styles';
    style.textContent = `
      .csm-shell-overlay { position: fixed; inset: 0; background: rgba(6, 10, 18, 0.72); display: flex; align-items: center; justify-content: center; z-index: 9999; backdrop-filter: blur(4px); }
      .csm-shell-overlay.hidden { display: none; }
      .csm-shell-modal { width: min(940px, calc(100vw - 24px)); height: min(820px, calc(100vh - 32px)); max-height: calc(100vh - 32px); background: var(--surface, #11161f); color: var(--ink, #eef2f6); border: 1px solid var(--border-strong, rgba(255,255,255,.14)); border-radius: 14px; display: flex; flex-direction: column; overflow: hidden; box-shadow: 0 24px 60px rgba(0,0,0,.45); }
      .csm-shell-hd { display: flex; align-items: center; justify-content: space-between; gap: 10px; padding: 14px 18px; border-bottom: 1px solid var(--border, rgba(255,255,255,.08)); flex: 0 0 auto; position: relative; z-index: 2; background: var(--surface, #11161f); }
      .csm-shell-hd h3 { margin: 0; font-size: 15px; }
      .csm-shell-tabs { display: flex; gap: 6px; padding: 10px 18px 0; border-bottom: 1px solid var(--border, rgba(255,255,255,.08)); overflow-x: auto; white-space: nowrap; scrollbar-width: none; flex: 0 0 auto; position: relative; z-index: 2; background: var(--surface, #11161f); }
      .csm-shell-tabs::-webkit-scrollbar { display: none; }
      .csm-shell-tab { background: transparent; border: none; border-bottom: 2px solid transparent; color: var(--ink-2, #9aa5b5); padding: 8px 12px; cursor: pointer; font-size: 13px; flex: none; }
      .csm-shell-tab.active { color: var(--accent, #38bdf8); border-bottom-color: var(--accent, #38bdf8); font-weight: 600; }
      .csm-shell-bd { padding: 16px 18px; overflow-y: auto; display: flex; flex-direction: column; gap: 14px; min-width: 0; min-height: 0; flex: 1 1 auto; }
      .csm-shell-bd > * { flex-shrink: 0; }
      .csm-stack { display: flex; flex-direction: column; gap: 14px; min-width: 0; }
      .csm-card { background: var(--surface-2, #161c27); border: 1px solid var(--border, rgba(255,255,255,.08)); border-radius: 10px; padding: 12px 14px; min-width: 0; flex-shrink: 0; }
      .csm-row { display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap; min-width: 0; }
      .csm-badge { font-size: 11px; padding: 2px 8px; border-radius: 999px; background: rgba(148,163,184,.16); color: var(--ink-2, #cbd5e1); }
      .csm-badge.ok { background: rgba(16,185,129,.16); color: #34d399; }
      .csm-badge.warn { background: rgba(245,158,11,.16); color: #fbbf24; }
      .csm-badge.ro { background: rgba(56,189,248,.16); color: #38bdf8; }
      .csm-btn { border: 1px solid var(--border-strong, rgba(255,255,255,.16)); background: rgba(255,255,255,.04); color: var(--ink, #eef2f6); border-radius: 7px; padding: 5px 11px; font-size: 12px; cursor: pointer; white-space: nowrap; }
      .csm-btn.primary { background: #0284c7; border-color: #0284c7; color: #fff; }
      .csm-btn.danger { color: #f87171; border-color: rgba(248,113,113,.32); }
      .csm-btn:disabled { opacity: .55; cursor: not-allowed; }
      .csm-input, .csm-select { background: var(--bg, #0a0d12); color: var(--ink, #eef2f6); border: 1px solid var(--border-strong, rgba(255,255,255,.16)); border-radius: 6px; padding: 6px 8px; font-size: 12px; min-width: 0; max-width: 100%; }
      .csm-log { background: #05080d; color: #94a3b8; font-family: ui-monospace, monospace; font-size: 11px; padding: 8px 10px; border-radius: 6px; max-height: 120px; overflow: auto; white-space: pre-wrap; word-break: break-all; }
      .csm-muted { color: var(--ink-2, #9aa5b5); font-size: 12px; word-break: break-word; }
      .csm-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(170px, 1fr)); gap: 8px; }
      .csm-repo-line { display: flex; flex-wrap: wrap; gap: 6px; align-items: center; padding: 6px 8px; border-radius: 6px; background: rgba(255,255,255,.03); margin-top: 6px; min-width: 0; }
      .csm-authz-list { display: flex; flex-direction: column; margin-top: 6px; }
      .csm-input[type="time"] { color-scheme: dark; }
      [data-theme="light"] .csm-input[type="time"] { color-scheme: light; }
      .csm-authz-line { display: grid; grid-template-columns: minmax(120px, 1.1fr) 160px minmax(0, 2fr); gap: 12px; align-items: center; padding: 8px 0; border-top: 1px solid var(--border, rgba(255,255,255,.08)); font-size: 12px; }
      .csm-authz-line:first-child { border-top: none; }
      .csm-authz-name { color: var(--ink, #eef2f6); }
      .csm-authz-eff { color: var(--ink-2, #9aa5b5); line-height: 1.5; }
      .csm-authz-eff.warn { color: #fbbf24; }
      .csm-authz-log { display: flex; flex-direction: column; gap: 8px; margin-top: 8px; max-height: 220px; overflow: auto; font-size: 12px; }
      .csm-authz-save { position: sticky; bottom: -18px; margin: 0 -18px -18px; padding: 12px 18px; border-top: 1px solid var(--border, rgba(255,255,255,.08)); background: var(--surface, #10151e); }
      @media (max-width: 640px) { .csm-authz-line { grid-template-columns: 1fr; gap: 6px; } }
      .csm-repo-line .csm-muted { word-break: break-all; min-width: 0; }
      @media (max-width: 680px) {
        .csm-shell-modal { width: calc(100vw - 12px); max-height: calc(100vh - 16px); border-radius: 10px; }
        .csm-shell-hd, .csm-shell-bd { padding: 12px; }
        .csm-shell-tabs { padding: 6px 12px 0; }
        .csm-grid { grid-template-columns: 1fr; }
        .csm-row { align-items: stretch; }
        .csm-input, .csm-select { width: 100% !important; }
      }
      body.jenkins-readonly [data-jenkins-action], body.jenkins-readonly .btn-jenkins-fix, body.jenkins-readonly .btn-jenkins-rebuild { display: none !important; }
      .csm-jenkins-ro-banner { font-size: 12px; color: #7dd3fc; background: rgba(14,165,233,.10); border: 1px solid rgba(14,165,233,.25); border-radius: 8px; padding: 6px 10px; margin: 8px 0; }
      .csm-auth-bar { display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap; padding: 9px 12px; border-radius: 9px; margin-bottom: 12px; font-size: 12px; border: 1px solid rgba(245,158,11,.35); background: rgba(245,158,11,.10); color: #fde68a; }
      .csm-auth-bar.info { border-color: rgba(56,189,248,.30); background: rgba(14,165,233,.09); color: #bae6fd; }
      .csm-auth-bar-actions { display: flex; align-items: center; gap: 6px; flex-shrink: 0; }
      .csm-step { display: flex; gap: 12px; align-items: flex-start; }
      .csm-step-no { flex: 0 0 26px; height: 26px; border-radius: 50%; display: flex; align-items: center; justify-content: center; font-size: 12px; font-weight: 600; background: rgba(148,163,184,.18); color: var(--ink-2, #cbd5e1); }
      .csm-step-no.ok { background: rgba(16,185,129,.2); color: #34d399; }
      .csm-step-body { flex: 1; min-width: 0; display: flex; flex-direction: column; gap: 8px; }
      .csm-sec-title { font-size: 12px; font-weight: 600; color: var(--ink-2, #9aa5b5); letter-spacing: .04em; margin: 8px 2px 0; display: flex; align-items: center; gap: 6px; }
      .csm-sec-title:first-child { margin-top: 0; }
      .csm-sec-title::before { content: ''; width: 3px; height: 12px; border-radius: 2px; background: var(--accent, #38bdf8); opacity: .8; }
      .csm-two { display: grid; grid-template-columns: 1fr 1fr; gap: 14px; align-items: stretch; }
      @media (max-width: 860px) { .csm-two { grid-template-columns: 1fr; } }
      .csm-kv { display: grid; grid-template-columns: 96px 1fr; gap: 8px 12px; align-items: baseline; font-size: 12px; }
      .csm-kv > .k { color: var(--ink-2, #9aa5b5); }
      .csm-kv.wide { grid-template-columns: 144px 1fr; gap: 10px 14px; align-items: start; }
      .csm-kv.wide > .k { line-height: 22px; }
      @media (max-width: 680px) { .csm-kv.wide { grid-template-columns: 1fr; gap: 4px 0; } .csm-kv.wide > .k { margin-top: 6px; line-height: 1.4; } }
      .csm-chips { display: flex; flex-wrap: wrap; gap: 6px; align-items: center; }
      .csm-chip { display: inline-flex; align-items: center; gap: 5px; font-size: 11px; line-height: 1.4; padding: 3px 8px; border-radius: 6px; background: rgba(255,255,255,.06); border: 1px solid rgba(255,255,255,.06); color: var(--ink, #eef2f6); }
      .csm-chip.muted { color: var(--ink-2, #9aa5b5); background: rgba(255,255,255,.03); }
      .csm-chip-meta { color: var(--ink-2, #9aa5b5); font-variant-numeric: tabular-nums; }
      .csm-proj-pick { display: inline-flex; align-items: center; gap: 6px; font-size: 12px; padding: 5px 10px; border-radius: 7px; border: 1px solid var(--border, rgba(255,255,255,.10)); background: rgba(255,255,255,.03); color: var(--ink, #eef2f6); cursor: pointer; user-select: none; }
      .csm-proj-pick:has(input:checked) { border-color: rgba(56,189,248,.45); background: rgba(56,189,248,.12); color: #e0f2fe; }
      .csm-proj-pick input { accent-color: #38bdf8; margin: 0; }
      .csm-wp-sec { padding-top: 12px; margin-top: 12px; border-top: 1px solid var(--border, rgba(255,255,255,.08)); }
      .csm-wp-sec:first-child { padding-top: 0; margin-top: 0; border-top: 0; }
      .csm-wp-sec-hd { font-size: 11px; font-weight: 600; color: var(--ink-2, #9aa5b5); letter-spacing: .04em; margin-bottom: 8px; }
      .csm-rule-list { display: flex; flex-direction: column; gap: 7px; font-size: 12px; line-height: 1.55; }
      .csm-rule-row { display: grid; grid-template-columns: 64px 1fr; gap: 10px; align-items: baseline; }
      .csm-rule-tag { font-size: 11px; font-weight: 500; text-align: center; padding: 1px 6px; border-radius: 5px; background: rgba(148,163,184,.14); color: var(--ink-2, #cbd5e1); white-space: nowrap; }
      .csm-rule-tag.do { background: rgba(16,185,129,.14); color: #34d399; }
      .csm-rule-tag.dont { background: rgba(245,158,11,.14); color: #fbbf24; }
      .csm-rule-tag.role { background: rgba(56,189,248,.14); color: #7dd3fc; }
      .csm-pf-row { display: grid; grid-template-columns: 52px minmax(0, 1fr); gap: 10px; align-items: start; padding: 7px 0; border-bottom: 1px solid var(--border, rgba(255,255,255,.07)); }
      .csm-pf-row:last-child { border-bottom: 0; }
      .csm-pf-ev { margin-top: 3px; font-size: 11.5px; color: var(--ink-2, #9aa5b5); }
      .csm-pf-ev summary { cursor: pointer; }
      .csm-pf-ev div { margin-top: 3px; padding-left: 8px; border-left: 2px solid rgba(148,163,184,.3); overflow-wrap: anywhere; }
      .csm-person-list { display: flex; flex-wrap: wrap; gap: 8px; }
      .csm-person-card { display: inline-flex; align-items: center; gap: 6px; flex-wrap: wrap; padding: 5px 9px; border-radius: 8px; background: rgba(255,255,255,.035); border: 1px solid var(--border, rgba(255,255,255,.08)); font-size: 12px; }
      .csm-person-role { font-size: 11px; color: var(--ink-2, #9aa5b5); }
      .csm-person-proj { font-size: 11px; padding: 1px 6px; border-radius: 4px; background: rgba(56,189,248,.10); color: #7dd3fc; }
      .csm-wp-footer { display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap; margin-top: 12px; padding-top: 12px; border-top: 1px solid var(--border, rgba(255,255,255,.08)); }
      .csm-wp-footer-actions { display: flex; align-items: center; gap: 8px; margin-left: auto; }
      .csm-review-bar { margin-top: 10px; padding: 9px 12px; border-radius: 8px; background: rgba(255,255,255,.035); border: 1px solid var(--border, rgba(255,255,255,.08)); font-size: 12px; line-height: 1.55; }
      .csm-review-bar .k { color: var(--ink-2, #9aa5b5); font-size: 11px; margin-bottom: 3px; }
      .csm-kpi-grid { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 10px; margin-top: 10px; }
      @media (max-width: 680px) { .csm-kpi-grid { grid-template-columns: 1fr; } }
      .csm-kpi { padding: 10px 12px; border-radius: 8px; background: rgba(255,255,255,.03); border: 1px solid var(--border, rgba(255,255,255,.07)); }
      .csm-kpi-label { font-size: 11px; color: var(--ink-2, #9aa5b5); }
      .csm-kpi-val { font-size: 18px; font-weight: 600; color: var(--ink, #eef2f6); margin-top: 4px; font-variant-numeric: tabular-nums; line-height: 1.2; }
      .csm-kpi-sub { font-size: 11px; color: var(--ink-2, #9aa5b5); margin-top: 2px; }
      .csm-proj { display: grid; grid-template-columns: 46px minmax(110px, 160px) 1fr; gap: 10px; align-items: baseline; padding: 7px 0; border-top: 1px solid var(--border, rgba(255,255,255,.08)); font-size: 12px; }
      .csm-proj:first-child { border-top: 0; }
      .csm-lv { font-size: 11px; text-align: center; padding: 1px 0; border-radius: 5px; background: rgba(148,163,184,.16); color: var(--ink-2, #cbd5e1); }
      .csm-lv.main { background: rgba(16,185,129,.16); color: #34d399; }
      .csm-lv.part { background: rgba(56,189,248,.16); color: #38bdf8; }
      details.csm-fold { border-top: 1px solid var(--border, rgba(255,255,255,.06)); padding-top: 6px; margin-top: 6px; }
      details.csm-fold > summary { cursor: pointer; color: var(--ink-2, #9aa5b5); font-size: 12px; list-style: none; padding: 3px 0; user-select: none; }
      details.csm-fold > summary:hover { color: var(--ink, #eef2f6); }
      details.csm-fold > summary::before { content: '▸ '; }
      details.csm-fold[open] > summary::before { content: '▾ '; }
      .csm-wp-text { background: #05080d; color: #cbd5e1; font-size: 12px; line-height: 1.6; padding: 10px 12px; border-radius: 8px; max-height: 300px; overflow: auto; white-space: pre-wrap; word-break: break-word; }
      .csm-textarea { width: 100%; min-height: 64px; resize: vertical; box-sizing: border-box; background: var(--bg, #0a0d12); color: var(--ink, #eef2f6); border: 1px solid var(--border-strong, rgba(255,255,255,.16)); border-radius: 6px; padding: 6px 8px; font-size: 12px; font-family: inherit; }
      .csm-card-pulse { border-color: var(--accent, #38bdf8) !important; box-shadow: 0 0 0 2px rgba(56,189,248,.35); transition: box-shadow .3s ease, border-color .3s ease; }
      .csm-auth-prompt-ov { position: fixed; inset: 0; background: rgba(6,10,18,.68); display: flex; align-items: center; justify-content: center; z-index: 10020; backdrop-filter: blur(3px); }
      .csm-auth-prompt-box { width: min(440px, calc(100vw - 28px)); background: var(--surface, #11161f); color: var(--ink, #eef2f6); border: 1px solid var(--border-strong, rgba(255,255,255,.16)); border-radius: 12px; padding: 16px 18px; box-shadow: 0 18px 48px rgba(0,0,0,.5); display: flex; flex-direction: column; gap: 10px; }
      .csm-weekly-modal { width: min(1160px, calc(100vw - 24px)); height: min(860px, calc(100vh - 28px)); background: var(--surface, #11161f); color: var(--ink, #eef2f6); border: 1px solid var(--border-strong, rgba(255,255,255,.14)); border-radius: 14px; display: flex; flex-direction: column; overflow: hidden; box-shadow: 0 24px 60px rgba(0,0,0,.5); }
      .csm-weekly-frame { flex: 1; width: 100%; border: none; background: var(--bg, #0a0d12); }
      @media (max-width: 680px) {
        .csm-weekly-modal { width: calc(100vw - 12px); height: calc(100vh - 16px); border-radius: 10px; }
      }
    `;
    document.head.appendChild(style);
  }

  function ensureShellOverlay() {
    let ov = document.getElementById('csm-shell-overlay');
    if (ov) return ov;
    ov = document.createElement('div');
    ov.id = 'csm-shell-overlay';
    ov.className = 'csm-shell-overlay hidden';
    ov.innerHTML = `
      <div class="csm-shell-modal" role="dialog" aria-label="设置">
        <div class="csm-shell-hd">
          <h3>设置</h3>
          <button class="csm-btn" id="csm-shell-close">✕ 关闭</button>
        </div>
        <div class="csm-shell-tabs">
          <button class="csm-shell-tab active" data-tab="auth">账号授权</button>
          <button class="csm-shell-tab" data-tab="authz">任务授权</button>
          <button class="csm-shell-tab" data-tab="automation">运行与模型</button>
          <button class="csm-shell-tab" data-tab="projects">项目</button>
          <button class="csm-shell-tab" data-tab="identity">身份</button>
          <button class="csm-shell-tab" data-tab="desktop">桌面与外观</button>
          <button class="csm-shell-tab" data-tab="env">运行环境</button>
        </div>
        <div class="csm-shell-bd" id="csm-shell-body"></div>
      </div>`;
    document.body.appendChild(ov);
    ov.querySelector('#csm-shell-close').onclick = () => { clearDwsLogSub(); stopWpPoll(); ov.classList.add('hidden'); };
    ov.onclick = e => { if (e.target === ov) { clearDwsLogSub(); ov.classList.add('hidden'); } };
    ov.querySelectorAll('.csm-shell-tab').forEach(btn => {
      btn.onclick = () => openTab(btn.dataset.tab);
    });
    return ov;
  }

  function applyJenkinsMode(jenkins) {
    const isRo = !jenkins || jenkins.mode !== 'full';
    document.body.classList.toggle('jenkins-readonly', isRo);
    if (!isRo) return;
    // 对旧模板里没有 data-jenkins-action 属性的按钮做文本匹配隐藏（仅限构建操作词）
    document.querySelectorAll('#view-release button').forEach(btn => {
      const t = (btn.textContent || '').trim();
      if (t === '自主修复' || t === '重新构建' || t === '拉取日志诊断') {
        btn.setAttribute('data-jenkins-action', '1');
      }
    });
  }

  function getMissingAuth() {
    const dwsAuth = (envState && envState.dws_auth) || {};
    const jk = (envState && envState.jenkins) || { mode: 'readonly' };
    const claudeAuth = (hostState && hostState.claudeAuth) || {};
    return {
      dws: !dwsAuth.authenticated,
      jira: !(envState && envState.jira_configured),
      jenkins: jk.mode !== 'full',
      claude: !(claudeAuth.loggedIn || (wpState && wpState.claude && wpState.claude.loggedIn)),
      profile: !!(wpState && !wpState.confirmed_at)
    };
  }

  function promptAuth(key, customReason) {
    const meta = AUTH_META[key] || { title: key, desc: '该功能需要完成账号授权后使用。', btn: '去授权页面' };
    const old = document.getElementById('csm-auth-prompt');
    if (old) old.remove();
    const ov = document.createElement('div');
    ov.id = 'csm-auth-prompt';
    ov.className = 'csm-auth-prompt-ov';
    ov.innerHTML = `
      <div class="csm-auth-prompt-box" role="dialog" aria-label="需要账号授权">
        <strong style="font-size:14px">需要授权：${esc(meta.title)}</strong>
        <div class="csm-muted" style="line-height:1.5">${esc(customReason || meta.desc)}</div>
        <div class="csm-row" style="justify-content:flex-end;margin-top:4px">
          <button class="csm-btn" id="csm-ap-cancel">暂不</button>
          <button class="csm-btn primary" id="csm-ap-go">${esc(meta.btn)}</button>
        </div>
      </div>`;
    document.body.appendChild(ov);
    const close = () => ov.remove();
    ov.onclick = e => { if (e.target === ov) close(); };
    ov.querySelector('#csm-ap-cancel').onclick = close;
    ov.querySelector('#csm-ap-go').onclick = () => {
      close();
      openTab('setup', { focusCard: key });
    };
  }

  function renderViewAuthBanners() {
    if (!envState) return;
    const missing = getMissingAuth();
    const specs = [
      { viewId: 'view-overview', keys: missing.dws ? [{ key: 'dws', level: 'warn' }] : missing.profile ? [{ key: 'profile', level: 'warn' }] : (missing.jira ? [{ key: 'jira', level: 'info', dismiss: 'overview_jira' }] : []) },
      { viewId: 'view-engine', keys: missing.claude ? [{ key: 'claude', level: 'warn' }] : [] },
      { viewId: 'view-daily', keys: missing.dws ? [{ key: 'dws', level: 'warn' }] : (missing.jira ? [{ key: 'jira', level: 'info', dismiss: 'daily_jira' }] : []) },
      { viewId: 'view-release', keys: missing.jenkins ? [{ key: 'jenkins', level: 'info', dismiss: 'release_jenkins' }] : [] }
    ];
    for (const s of specs) {
      const view = document.getElementById(s.viewId);
      if (!view) continue;
      view.querySelectorAll('.csm-auth-bar').forEach(el => el.remove());
      for (const item of s.keys) {
        if (item.dismiss && isDismissed(item.dismiss)) continue;
        const meta = AUTH_META[item.key];
        const bar = document.createElement('div');
        bar.className = `csm-auth-bar${item.level === 'info' ? ' info' : ''}`;
        bar.innerHTML = `
          <span>${item.level === 'warn' ? '⚠️' : 'ℹ️'} ${esc(meta.desc)}</span>
          <span class="csm-auth-bar-actions">
            <button class="csm-btn primary" data-go-auth="${esc(item.key)}">${esc(meta.btn)}</button>
            ${item.dismiss ? `<button class="csm-btn" data-dismiss="${esc(item.dismiss)}" title="本次会话不再提醒">×</button>` : ''}
          </span>`;
        bar.querySelector('[data-go-auth]').onclick = () => item.key === 'profile' ? openOnboarding() : openTab('auth', { focusCard: item.key });
        const dis = bar.querySelector('[data-dismiss]');
        if (dis) dis.onclick = () => { setDismissed(item.dismiss); bar.remove(); };
        view.insertBefore(bar, view.firstChild);
      }
    }
  }

  async function refreshEnv() {
    envState = await api('/api/env/status').catch(() => null);
    if (bridge && bridge.getStatus) {
      hostState = await bridge.getStatus().catch(() => hostState);
    }
    wpState = await api('/api/workprofile').catch(() => wpState);
    if (envState && envState.jenkins) applyJenkinsMode(envState.jenkins);
    renderViewAuthBanners();
    return envState;
  }

  async function openTab(tab = 'auth', opts = {}) {
    clearDwsLogSub();
    let targetTab = tab;
    const effOpts = { ...(opts || {}) };
    if (tab === 'setup') targetTab = (effOpts.focusCard === 'python') ? 'env' : 'auth';
    else if (tab === 'discover') { targetTab = 'projects'; effOpts.expandDiscover = true; }

    const ov = ensureShellOverlay();
    ov.classList.remove('hidden');
    ov.querySelector('.csm-shell-hd h3').textContent = '设置';
    ov.querySelector('.csm-shell-tabs').style.display = '';
    ov.querySelectorAll('.csm-shell-tab').forEach(b => b.classList.toggle('active', b.dataset.tab === targetTab));
    const bd = ov.querySelector('#csm-shell-body');
    bd.innerHTML = '<div class="csm-muted">正在加载…</div>';
    if (targetTab === 'auth') {
      await renderSetup(bd);
      if (effOpts.focusCard) {
        const card = bd.querySelector(`#csm-card-${effOpts.focusCard}`);
        if (card) {
          card.scrollIntoView({ behavior: 'smooth', block: 'center' });
          card.classList.add('csm-card-pulse');
          setTimeout(() => card.classList.remove('csm-card-pulse'), 2200);
        }
      }
    } else if (targetTab === 'authz') {
      await renderAuthz(bd);
    } else if (targetTab === 'automation') {
      await renderAutomation(bd);
    } else if (targetTab === 'projects') {
      await renderProjectsHub(bd, effOpts);
    } else if (targetTab === 'identity') {
      await renderIdentityHub(bd);
    } else if (targetTab === 'desktop') {
      await renderDesktop(bd);
    } else if (targetTab === 'env') {
      await renderEnv(bd);
    }
  }

  // 重新跑一次 dws auth status 并写回身份缓存；返回要提示的问题，空串表示正常
  async function redetectIdentity() {
    try {
      const r = await api('/api/identity', { method: 'POST', body: { refresh: true } });
      return (r.profile && r.profile.dws_error) || '';
    } catch (e) {
      return `刷新身份失败：${(e && e.message) || e}`;
    }
  }

  async function renderSetup(bd, dwsNote = '') {
    const st = await refreshEnv();
    const hostSt = hostState || (bridge ? await bridge.getStatus().catch(() => null) : null);
    if (hostSt) hostState = hostSt;
    const cli = (hostSt && hostSt.cli) || (st && st.cli) || {};
    const dwsAuth = (st && st.dws_auth) || {};
    const jk = (st && st.jenkins) || { mode: 'readonly', reason: '未配置凭证' };
    const gmProd = (st && st.gm_prod) || {};
    const claudeAuth = (hostSt && hostSt.claudeAuth) || { loggedIn: false };
    const claudeExpire = claudeAuth.loginExpiresAt ? String(claudeAuth.loginExpiresAt).slice(0, 10) : '';
    const jiraBase = (st && st.jira_base) || 'https://jira.dragonplus.vip';
    const safeBase = safeHttpUrl(jiraBase);
    const patUrl = safeBase ? safeHttpUrl(`${safeBase.replace(/\/+$/, '')}/secure/ViewProfile.jspa?selectedTab=com.atlassian.pats.pats-plugin:jira-user-personal-access-tokens`) : '';
    const jenkinsUrl = (jk && jk.url) || 'https://jenkins.dragonplus.vip';
    const safeJkBase = safeHttpUrl(jenkinsUrl);
    const jkTokenUrl = safeJkBase ? safeHttpUrl(`${safeJkBase.replace(/\/+$/, '')}/me/security`) : '';
    const jkUserUrl = safeJkBase ? safeHttpUrl(`${safeJkBase.replace(/\/+$/, '')}/me/api/json`) : '';

    bd.innerHTML = `
      ${hostSt && hostSt.secretsCorrupt ? `<div class="csm-card" style="border-color:rgba(248,113,113,.4)"><div class="csm-muted" style="color:#fca5a5">⚠️ 本地加密凭证文件曾损坏并已备份为 secrets.json.bak，请重新保存 Token。</div></div>` : ''}
      <div class="csm-card" id="csm-card-dws">
        <div class="csm-row">
          <strong>1. 钉钉账号（dws）</strong>
          <span class="csm-badge ${dwsAuth.authenticated ? 'ok' : 'warn'}">${dwsAuth.authenticated ? '已授权 · ' + esc(dwsAuth.user_name || '') : (cli.dws && cli.dws.available ? '已安装 · 待授权' : '未安装')}</span>
        </div>
        <div class="csm-muted" style="margin-top:6px">每位成员需使用自己的钉钉账号完成授权；所有消息、待办、日程仅来自你本人账号。</div>
        <div class="csm-row" style="margin-top:10px;justify-content:flex-start">
          ${!(cli.dws && cli.dws.available) ? '<button class="csm-btn primary" id="csm-dws-install">一键安装 dws</button>' : ''}
          <button class="csm-btn primary" id="csm-dws-device">设备码登录（推荐）</button>
          <button class="csm-btn" id="csm-dws-login">浏览器直连登录</button>
          <button class="csm-btn" id="csm-dws-cancel" style="display:none">取消授权</button>
          ${dwsAuth.authenticated ? '<button class="csm-btn danger" id="csm-dws-logout">清除授权</button>' : ''}
          <button class="csm-btn" id="csm-env-recheck">刷新状态</button>
        </div>
        <div class="csm-log" id="csm-dws-log" style="display:none;margin-top:8px"></div>
      </div>
      <div class="csm-card" id="csm-card-jira">
        <div class="csm-row"><strong>2. Jira 个人授权（可选）</strong><span class="csm-badge ${st && st.jira_configured ? 'ok' : ''}">${st && st.jira_configured ? '已加密配置' : '未配置'}</span></div>
        <div class="csm-muted" style="margin-top:6px">在默认浏览器中打开 Jira 个人令牌页，新建 Personal Access Token 并复制，然后粘贴到下方输入框（仅保存在本机系统加密存储中）。</div>
        <div class="csm-row" style="margin-top:10px;justify-content:flex-start">
          <input class="csm-input" id="csm-jira-base" value="${esc(jiraBase)}" placeholder="Jira 地址" style="flex:1 1 220px;min-width:160px">
          ${patUrl ? `<a class="csm-btn" href="${esc(patUrl)}" target="_blank" rel="noopener">1. 打开 Jira 令牌页 ↗</a>` : ''}
        </div>
        <div class="csm-row" style="margin-top:8px;justify-content:flex-start">
          <input class="csm-input" id="csm-jira-tok" type="password" placeholder="2. 粘贴新建的 Personal Access Token" style="flex:2 1 220px;min-width:180px">
          <button class="csm-btn primary" id="csm-jira-save">校验并加密保存</button>
          ${st && st.jira_configured ? '<button class="csm-btn danger" id="csm-jira-clear">清除授权</button>' : ''}
        </div>
        <div class="csm-muted" id="csm-jira-msg" style="margin-top:6px"></div>
      </div>
      <div class="csm-card" id="csm-card-jenkins">
        <div class="csm-row"><strong>3. Jenkins 个人授权（可选）</strong><span class="csm-badge ${jk.mode === 'full' ? 'ok' : 'ro'}">${jk.mode === 'full' ? '完整权限' : '只读构建信息'}</span></div>
        <div class="csm-muted" style="margin-top:6px">${esc(jk.reason || '')}${jk.mode === 'full' && !(hostSt && hostSt.jenkinsConfigured) ? '（来自外部 Jenkins MCP / 环境变量）' : ''}。无 Jenkins 权限的成员可跳过；用户名请填 <b>登录账号（User ID，不是中文昵称）</b>，可在「查看用户名」页面直接复制 <code>"id"</code> 字段的值；API Token 在令牌页点 Add new Token 生成后粘贴。</div>
        <div class="csm-row" style="margin-top:10px;justify-content:flex-start">
          <input class="csm-input" id="csm-jenkins-url" value="${esc(jenkinsUrl)}" placeholder="Jenkins 地址" style="flex:1 1 200px;min-width:150px">
          ${jkUserUrl ? `<a class="csm-btn" href="${esc(jkUserUrl)}" target="_blank" rel="noopener">查看用户名 (id) ↗</a>` : ''}
          ${jkTokenUrl ? `<a class="csm-btn" href="${esc(jkTokenUrl)}" target="_blank" rel="noopener">1. 打开 Jenkins 令牌页 ↗</a>` : ''}
        </div>
        <div class="csm-row" style="margin-top:8px;justify-content:flex-start">
          <input class="csm-input" id="csm-jenkins-user" placeholder="2. 登录账号（User ID，非昵称）" style="flex:1 1 160px;min-width:140px">
          <input class="csm-input" id="csm-jenkins-tok" type="password" placeholder="3. 粘贴 API Token" style="flex:2 1 180px;min-width:160px">
          <button class="csm-btn primary" id="csm-jenkins-save">校验并加密保存</button>
          ${hostSt && hostSt.jenkinsConfigured ? '<button class="csm-btn danger" id="csm-jenkins-clear">清除授权</button>' : ''}
        </div>
        <div class="csm-muted" id="csm-jenkins-msg" style="margin-top:6px"></div>
      </div>
      <div class="csm-card" id="csm-card-claude">
        <div class="csm-row">
          <strong>4. Claude AI（claude CLI，可选）</strong>
          <span class="csm-badge ${claudeAuth.loggedIn ? 'ok' : 'warn'}">${claudeAuth.loggedIn ? '已授权' + (claudeAuth.email ? ' · ' + esc(claudeAuth.email) : '') : (cli.claude && cli.claude.available ? '已安装 · 待授权' : '未安装')}</span>
        </div>
        <div class="csm-muted" style="margin-top:6px">${claudeAuth.loggedIn
          ? `组织：${esc(claudeAuth.orgName || '-')} · 方式：${esc(claudeAuth.authMethod || '-')}${claudeExpire ? ` · 有效期至：${esc(claudeExpire)}` : ''}`
          : '用于 AI 自主探索项目归类、需求整理与任务分析；不登录也可正常查看待办、日程和钉钉消息。'}</div>
        <div class="csm-row" style="margin-top:10px;justify-content:flex-start">
          ${!(cli.claude && cli.claude.available) ? '<button class="csm-btn primary" id="csm-claude-install">一键安装 claude</button>' : ''}
          <button class="csm-btn primary" id="csm-claude-login">${claudeAuth.loggedIn ? '重新登录' : '登录 Claude 账号'}</button>
          <button class="csm-btn" id="csm-claude-cancel" style="display:none">取消授权</button>
          ${claudeAuth.loggedIn ? '<button class="csm-btn danger" id="csm-claude-logout">清除授权</button>' : ''}
        </div>
        <div class="csm-log" id="csm-claude-log" style="display:none;margin-top:8px"></div>
      </div>
      <div class="csm-card" id="csm-card-gm-prod">
        <div class="csm-row">
          <strong>5. GM 正式服（gm-prod，资源审核，可选）</strong>
          <span class="csm-badge ${gmProd.auth_ok ? 'ok' : gmProd.needs_reauth ? 'warn' : ''}">${gmProd.auth_ok ? '已授权' : gmProd.needs_reauth ? '待重新授权' : '未授权'}</span>
        </div>
        <div class="csm-muted" style="margin-top:6px">通过独立 OAuth 2.0 (PKCE) 直连 <code>${esc(gmProd.mcp_url || 'https://gm-mcp.dragonplus.top/mcp')}</code>，凭证仅保存在本机（权限 0600）。仅 <code>super / dev / qa</code> 角色可使用动态资源发布审核。</div>
        <div class="csm-row" style="margin-top:10px;justify-content:flex-start">
          <button class="csm-btn primary" id="csm-gm-login">${gmProd.auth_ok ? '重新 SSO 授权' : 'SSO 登录授权 GM 正式服'}</button>
          ${gmProd.auth_ok || gmProd.has_token ? '<button class="csm-btn danger" id="csm-gm-logout">退出授权</button>' : ''}
        </div>
        <div class="csm-muted" id="csm-gm-msg" style="margin-top:6px">${gmProd.last_error ? esc(gmProd.last_error) : ''}</div>
      </div>`;

    const logEl = bd.querySelector('#csm-dws-log');
    const appendLog = txt => { logEl.style.display = 'block'; logEl.textContent += txt; logEl.scrollTop = logEl.scrollHeight; };
    if (dwsNote) appendLog(`${dwsNote}\n`);
    clearDwsLogSub();
    if (bridge && bridge.onDwsLoginOutput) dwsLogUnsub = bridge.onDwsLoginOutput(d => appendLog(d.text || ''));
    const isoBtn = bd.querySelector('#csm-switch-isolated');
    if (isoBtn && bridge && bridge.openIsolated) {
      isoBtn.onclick = async () => { isoBtn.disabled = true; await bridge.openIsolated(); };
    }

    const recheckBtn = bd.querySelector('#csm-env-recheck');
    recheckBtn.onclick = async () => {
      recheckBtn.disabled = true;
      recheckBtn.textContent = '刷新中…';
      const err = await redetectIdentity();
      clearDwsLogSub();
      await renderSetup(bd, err && `⚠️ ${err}`);
    };
    const instBtn = bd.querySelector('#csm-dws-install');
    if (instBtn) {
      instBtn.onclick = async () => {
        if (!bridge) return appendLog('请在终端执行: npm i -g dingtalk-workspace-cli\n');
        instBtn.disabled = true;
        appendLog('正在安装 dingtalk-workspace-cli…\n');
        const r = await bridge.installDws();
        appendLog((r.output || '') + '\n' + (r.ok ? '安装完成' : '安装失败') + '\n');
        instBtn.disabled = false;
      };
    }
    const cancelBtn = bd.querySelector('#csm-dws-cancel');
    const loginBtn = bd.querySelector('#csm-dws-login');
    const deviceBtn = bd.querySelector('#csm-dws-device');
    if (cancelBtn) {
      cancelBtn.onclick = async () => {
        if (bridge && bridge.cancelDwsLogin) await bridge.cancelDwsLogin();
        appendLog('\n已取消当前授权流程。\n');
        cancelBtn.style.display = 'none';
        loginBtn.disabled = false;
        deviceBtn.disabled = false;
      };
    }
    const doLogin = async device => {
      if (!bridge) return appendLog(`请在终端执行: dws auth login ${device ? '--device' : ''}\n`);
      loginBtn.disabled = true;
      deviceBtn.disabled = true;
      if (cancelBtn) cancelBtn.style.display = '';
      appendLog(device ? '启动设备码登录（请在打开的页面输入下方授权码）…\n' : '启动浏览器回调登录…\n');
      const r = await bridge.runDwsLogin({ device });
      if (cancelBtn) cancelBtn.style.display = 'none';
      loginBtn.disabled = false;
      deviceBtn.disabled = false;
      if (r.ok) {
        appendLog('\n✅ 授权成功，正在刷新身份…\n');
        const err = await redetectIdentity();
        if (bridge.startMonitor) bridge.startMonitor();
        clearDwsLogSub();
        await renderSetup(bd, err && `⚠️ 授权已完成，但状态没刷新出来：${err}`);
        return;
      }
      appendLog(`\n❌ 授权未完成：${r.error || r.output || ''}\n`);
      if (r.fallbackDevice && !device) {
        appendLog('💡 提示：已检测到浏览器回调兼容性问题，请直接点击「设备码登录（推荐）」完成授权。\n');
      }
      clearDwsLogSub();
    };
    loginBtn.onclick = () => doLogin(false);
    deviceBtn.onclick = () => doLogin(true);
    const dwsLogoutBtn = bd.querySelector('#csm-dws-logout');
    if (dwsLogoutBtn) {
      dwsLogoutBtn.onclick = async () => {
        if (!confirm('确定清除本机钉钉账号授权？（将停止消息监控）')) return;
        dwsLogoutBtn.disabled = true;
        let ok = true;
        if (bridge && bridge.dwsLogout) {
          const r = await bridge.dwsLogout();
          ok = Boolean(r && r.ok);
          if (!ok) {
            appendLog(`\n❌ 清除钉钉授权失败：${(r && (r.error || r.output)) || ''}\n`);
            dwsLogoutBtn.disabled = false;
            return;
          }
        }
        await api('/api/identity', { method: 'POST', body: { clear: 'dws' } }).catch(() => {});
        clearDwsLogSub();
        await renderSetup(bd);
      };
    }
    bd.querySelector('#csm-jira-save').onclick = async () => {
      const msg = bd.querySelector('#csm-jira-msg');
      const base = bd.querySelector('#csm-jira-base').value.trim();
      const token = bd.querySelector('#csm-jira-tok').value.trim();
      if (!token) {
        msg.textContent = '❌ 请先粘贴 Jira Personal Access Token。';
        return;
      }
      msg.textContent = '正在校验…';
      if (bridge && bridge.saveJira) {
        const r = await bridge.saveJira({ jiraBase: base, token });
        if (r.ok) {
          msg.textContent = `✅ 已加密保存并识别身份：${r.user.displayName || r.user.name} (${r.user.emailAddress || ''})`;
          await api('/api/identity', { method: 'POST', body: { refresh: true } }).catch(() => {});
          clearDwsLogSub();
          await renderSetup(bd);
        } else {
          msg.textContent = `❌ ${r.error || '保存失败'}`;
        }
      } else {
        const r = await api('/api/jira/verify', { method: 'POST', body: { jira_base: base, token } });
        msg.textContent = r.ok ? `✅ 校验通过：${r.display_name || r.name}（纯浏览器模式请通过环境变量注入保存）` : `❌ ${r.error || '校验失败'}`;
      }
    };
    const clrBtn = bd.querySelector('#csm-jira-clear');
    if (clrBtn) {
      clrBtn.onclick = async () => {
        if (!confirm('确定清除本机 Jira 授权？')) return;
        clrBtn.disabled = true;
        await api('/api/identity', { method: 'POST', body: { clear: 'jira' } }).catch(() => {});
        if (bridge && bridge.clearJira) await bridge.clearJira();
        clearDwsLogSub();
        await renderSetup(bd);
      };
    }
    const jkSaveBtn = bd.querySelector('#csm-jenkins-save');
    if (jkSaveBtn) {
      jkSaveBtn.onclick = async () => {
        const msg = bd.querySelector('#csm-jenkins-msg');
        const url = bd.querySelector('#csm-jenkins-url').value.trim();
        const username = bd.querySelector('#csm-jenkins-user').value.trim();
        const token = bd.querySelector('#csm-jenkins-tok').value.trim();
        if (!url || !username || !token) {
          msg.textContent = '❌ 请填写 Jenkins 地址、用户名和 API Token。';
          return;
        }
        if (!bridge || !bridge.saveJenkins) {
          msg.textContent = '请在 CSM 桌面客户端中保存 Jenkins 凭证。';
          return;
        }
        jkSaveBtn.disabled = true;
        msg.textContent = '正在校验…';
        try {
          const r = await bridge.saveJenkins({ jenkinsUrl: url, username, token });
          if (r && r.ok) {
            msg.textContent = `✅ 已加密保存并验证身份：${(r.user && (r.user.fullName || r.user.id)) || username}`;
            clearDwsLogSub();
            await renderSetup(bd);
          } else {
            msg.textContent = `❌ ${(r && r.error) || '保存失败'}`;
          }
        } finally {
          jkSaveBtn.disabled = false;
        }
      };
    }
    const jkClrBtn = bd.querySelector('#csm-jenkins-clear');
    if (jkClrBtn) {
      jkClrBtn.onclick = async () => {
        if (!confirm('确定清除 CSM 保存的 Jenkins 凭证？')) return;
        jkClrBtn.disabled = true;
        if (bridge && bridge.clearJenkins) await bridge.clearJenkins();
        clearDwsLogSub();
        await renderSetup(bd);
      };
    }

    const gmLoginBtn = bd.querySelector('#csm-gm-login');
    if (gmLoginBtn) {
      gmLoginBtn.onclick = async () => {
        const msg = bd.querySelector('#csm-gm-msg');
        gmLoginBtn.disabled = true;
        if (msg) msg.textContent = '正在发起 SSO 授权…';
        try {
          const r = await api('/api/gm/oauth/start', { method: 'POST', body: {} });
          if (r && r.auth_url) {
            window.open(r.auth_url, '_blank', 'noopener');
            if (msg) msg.innerHTML = `已在浏览器打开登录页；若未弹出请点 <a href="${esc(safeHttpUrl(r.auth_url))}" target="_blank" rel="noopener">这里授权 ↗</a>`;
            const started = Date.now();
            const timer = setInterval(async () => {
              if (!bd.isConnected || Date.now() - started > 180000) { clearInterval(timer); return; }
              try {
                const gs = await api('/api/gm/status');
                if (gs && gs.auth_ok) {
                  clearInterval(timer);
                  clearDwsLogSub();
                  await renderSetup(bd);
                }
              } catch (_) {}
            }, 2500);
          }
        } catch (e) {
          if (msg) msg.textContent = `❌ ${e.message || '发起授权失败'}`;
        } finally {
          gmLoginBtn.disabled = false;
        }
      };
    }
    const gmLogoutBtn = bd.querySelector('#csm-gm-logout');
    if (gmLogoutBtn) {
      gmLogoutBtn.onclick = async () => {
        if (!confirm('确定退出 GM 正式服授权？（将停止待审核提醒轮询）')) return;
        gmLogoutBtn.disabled = true;
        await api('/api/gm/oauth/logout', { method: 'POST', body: {} }).catch(() => {});
        clearDwsLogSub();
        await renderSetup(bd);
      };
    }

    const claudeLogEl = bd.querySelector('#csm-claude-log');
    const appendClaudeLog = txt => { claudeLogEl.style.display = 'block'; claudeLogEl.textContent += txt; claudeLogEl.scrollTop = claudeLogEl.scrollHeight; };
    if (bridge && bridge.onClaudeLoginOutput) claudeLogUnsub = bridge.onClaudeLoginOutput(d => appendClaudeLog(d.text || ''));
    const claudeInstBtn = bd.querySelector('#csm-claude-install');
    if (claudeInstBtn) {
      claudeInstBtn.onclick = async () => {
        if (!bridge || !bridge.installClaude) return appendClaudeLog('请在终端执行: npm i -g @anthropic-ai/claude-code\n');
        claudeInstBtn.disabled = true;
        appendClaudeLog('正在安装 @anthropic-ai/claude-code…\n');
        const r = await bridge.installClaude();
        appendClaudeLog((r.output || '') + '\n' + (r.ok ? '安装完成' : '安装失败') + '\n');
        claudeInstBtn.disabled = false;
        if (r.ok) { clearDwsLogSub(); await renderSetup(bd); }
      };
    }
    const claudeLoginBtn = bd.querySelector('#csm-claude-login');
    const claudeCancelBtn = bd.querySelector('#csm-claude-cancel');
    if (claudeCancelBtn) {
      claudeCancelBtn.onclick = async () => {
        if (bridge && bridge.cancelClaudeLogin) await bridge.cancelClaudeLogin();
        appendClaudeLog('\n已取消当前 Claude 登录流程。\n');
        claudeCancelBtn.style.display = 'none';
        claudeLoginBtn.disabled = false;
      };
    }
    if (claudeLoginBtn) {
      claudeLoginBtn.onclick = async () => {
        if (!bridge || !bridge.runClaudeLogin) return appendClaudeLog('请在终端执行: claude auth login\n');
        claudeLoginBtn.disabled = true;
        if (claudeCancelBtn) claudeCancelBtn.style.display = '';
        appendClaudeLog('启动 Claude 账号登录（请在打开的浏览器中完成授权）…\n');
        const r = await bridge.runClaudeLogin();
        if (claudeCancelBtn) claudeCancelBtn.style.display = 'none';
        claudeLoginBtn.disabled = false;
        if (r && r.ok) {
          appendClaudeLog('\n✅ Claude 登录成功\n');
          clearDwsLogSub();
          await renderSetup(bd);
          return;
        }
        appendClaudeLog(`\n❌ 登录未完成：${(r && (r.error || r.output)) || ''}\n`);
      };
    }
    const claudeLogoutBtn = bd.querySelector('#csm-claude-logout');
    if (claudeLogoutBtn) {
      claudeLogoutBtn.onclick = async () => {
        if (!confirm('确定清除本机 Claude AI 账号授权？')) return;
        claudeLogoutBtn.disabled = true;
        if (bridge && bridge.claudeLogout) {
          const r = await bridge.claudeLogout();
          if (!r || !r.ok) {
            appendClaudeLog(`\n❌ 清除 Claude 授权失败：${(r && (r.error || r.output)) || ''}\n`);
            claudeLogoutBtn.disabled = false;
            return;
          }
        }
        clearDwsLogSub();
        await renderSetup(bd);
      };
    }
  }

  async function renderDesktop(bd) {
    const widgetCfg = bridge && bridge.getWidgetSettings ? await bridge.getWidgetSettings().catch(() => null) : null;
    const curTheme = document.documentElement.dataset.theme === 'light' ? 'light' : 'dark';
    bd.innerHTML = `
      <div class="csm-card" id="csm-card-theme">
        <div class="csm-row">
          <strong>界面皮肤</strong>
          <span class="csm-badge" id="csm-theme-cur">${curTheme === 'light' ? '亮色' : '暗色'}</span>
        </div>
        <div class="csm-muted" style="margin-top:6px">在亮色与暗色主题之间切换，选择会记住。</div>
        <div class="csm-row" style="margin-top:10px;justify-content:flex-start"><button class="csm-btn" id="csm-theme-toggle">◐ 切换皮肤</button></div>
      </div>
      <div class="csm-card" id="csm-card-widget">
        <div class="csm-row">
          <strong>桌面悬浮小部件（Windows / Mac 通用）</strong>
          <span class="csm-badge ${widgetCfg && widgetCfg.enabled ? 'ok' : ''}">${widgetCfg && widgetCfg.enabled ? '已启用' : '未启用'}</span>
        </div>
        <div class="csm-muted" style="margin-top:6px">在桌面常驻显示待决定、新需求与构建失败数量，支持拖动位置、自动记忆坐标，点击直达控制台。</div>
        <div class="csm-row" style="margin-top:12px;justify-content:flex-start;gap:16px">
          <label class="csm-muted"><input type="checkbox" id="csm-widget-enabled" ${widgetCfg && widgetCfg.enabled ? 'checked' : ''} ${widgetCfg ? '' : 'disabled'}> 启用桌面小部件</label>
          <label class="csm-muted"><input type="checkbox" id="csm-widget-top" ${!widgetCfg || widgetCfg.alwaysOnTop !== false ? 'checked' : ''} ${widgetCfg ? '' : 'disabled'}> 窗口置顶</label>
          <label class="csm-muted"><input type="checkbox" id="csm-widget-autostart" ${widgetCfg && widgetCfg.autoStart ? 'checked' : ''} ${widgetCfg && widgetCfg.autoStartSupported !== false ? '' : 'disabled'}> 开机自启动</label>
          <label class="csm-muted" style="display:flex;align-items:center;gap:6px">透明度
            <input type="range" id="csm-widget-opacity" min="50" max="100" step="5" value="${widgetCfg ? Math.round((widgetCfg.opacity || 0.92) * 100) : 92}" ${widgetCfg ? '' : 'disabled'}>
            <span id="csm-widget-op-val">${widgetCfg ? Math.round((widgetCfg.opacity || 0.92) * 100) : 92}%</span>
          </label>
        </div>
        <div class="csm-muted" style="margin-top:8px">开启「开机自启动」后，登录系统时会自动启动 CSM 并在桌面显示小部件（Windows / Mac 通用）。</div>
        ${!widgetCfg ? '<div class="csm-muted" style="margin-top:6px">请在 CSM 桌面客户端中调整桌面小部件设置。</div>' : ''}
      </div>
      <div class="csm-card" id="csm-card-svc-autostart">
        <div class="csm-row">
          <strong>后台服务开机自启（无需打开 CSM）</strong>
          <span class="csm-badge" id="csm-svc-auto-badge">检测中…</span>
        </div>
        <div class="csm-muted" style="margin-top:6px">登录系统后自动在后台运行钉钉助手服务（Windows / Mac 通用）：钉钉消息监听、智能会话（钉钉群对话）、自动任务照常工作，不用打开 CSM 窗口；之后打开 CSM 会直接复用这个后台。</div>
        <div class="csm-row" style="margin-top:12px;justify-content:flex-start;gap:16px">
          <label class="csm-muted"><input type="checkbox" id="csm-svc-autostart" disabled> 登录系统时自动启动后台服务</label>
        </div>
        <div class="csm-muted" id="csm-svc-auto-note" style="margin-top:8px">没打开 CSM 时：提醒改用系统通知（macOS 通知中心 / Windows 通知）；Jira / Jenkins 凭证只在 CSM 打开时安全注入，期间相关查询暂不可用。</div>
      </div>`;
    bd.querySelector('#csm-theme-toggle').onclick = () => { if (typeof toggleTheme === 'function') toggleTheme(); };
    const svcCb = bd.querySelector('#csm-svc-autostart');
    const svcBadge = bd.querySelector('#csm-svc-auto-badge');
    const svcNote = bd.querySelector('#csm-svc-auto-note');
    const paintSvc = st => {
      if (!svcCb || !st) return;
      if (st.supported === false) {
        svcCb.checked = false;
        svcCb.disabled = true;
        svcBadge.textContent = '暂不支持';
        svcBadge.className = 'csm-badge';
        if (svcNote) svcNote.textContent = st.msg || '当前系统暂不支持（仅支持 macOS / Windows）';
        return;
      }
      svcCb.disabled = false;
      svcCb.checked = Boolean(st.enabled);
      svcBadge.textContent = st.enabled ? (st.runner_pid ? '已开启 · 守护中' : '已开启') : '未开启';
      svcBadge.className = `csm-badge${st.enabled ? ' ok' : ''}`;
    };
    api('/api/autostart').then(paintSvc).catch(() => { if (svcBadge) svcBadge.textContent = '读取失败'; });
    if (svcCb) svcCb.onchange = async () => {
      svcCb.disabled = true;
      try {
        const res = await api('/api/autostart', { method: 'POST', body: { enabled: svcCb.checked } });
        paintSvc(res);
        if (res && res.msg && svcNote) svcNote.textContent = res.msg;
        if (res && res.ok === false) svcCb.checked = !svcCb.checked;
      } catch (e) {
        svcCb.checked = !svcCb.checked;
        if (svcNote) svcNote.textContent = `操作失败：${(e && e.message) || e}`;
      } finally {
        svcCb.disabled = false;
      }
    };
    const wEn = bd.querySelector('#csm-widget-enabled');
    const wTop = bd.querySelector('#csm-widget-top');
    const wAuto = bd.querySelector('#csm-widget-autostart');
    const wOp = bd.querySelector('#csm-widget-opacity');
    const wOpVal = bd.querySelector('#csm-widget-op-val');
    if (wEn && bridge && bridge.setWidgetSettings) {
      const saveW = async patch => {
        const res = await bridge.setWidgetSettings(patch).catch(() => null);
        if (res) {
          const badge = bd.querySelector('#csm-card-widget .csm-badge');
          if (badge) {
            badge.textContent = res.enabled ? '已启用' : '未启用';
            badge.className = `csm-badge${res.enabled ? ' ok' : ''}`;
          }
          if (wAuto) wAuto.checked = Boolean(res.autoStart);
        }
      };
      wEn.onchange = () => saveW({ enabled: wEn.checked });
      if (wTop) wTop.onchange = () => saveW({ alwaysOnTop: wTop.checked });
      if (wAuto) wAuto.onchange = () => saveW({ autoStart: wAuto.checked });
      if (wOp) {
        wOp.oninput = () => { if (wOpVal) wOpVal.textContent = `${wOp.value}%`; };
        wOp.onchange = () => saveW({ opacity: Number(wOp.value) / 100 });
      }
    }
  }

  // 任务授权：授权人 + 三道关。每一项右侧显示的是几个开关叠加后的实际效果，由后端 authz.describe 计算，页面不自己推断
  async function renderAuthz(bd) {
    const data = await api('/api/data').catch(() => window.D || {});
    const auto = data.auto || {};
    let view = auto.authz;
    if (!view) { bd.innerHTML = '<div class="csm-muted">读取任务授权失败，请关闭后重试。</div>'; return; }
    let projCandidates = Array.isArray(data.my_projects) ? data.my_projects.filter(Boolean) : [];
    if (!projCandidates.length) {
      const pdata = await api('/api/projects').catch(() => ({ projects: [] }));
      projCandidates = (pdata.projects || []).map(p => p && p.name).filter(Boolean);
    }
    const savedProjs = view.projects;
    const savedProjSet = new Set(savedProjs);
    const allProjs = Array.from(new Set([...projCandidates, ...savedProjs]));
    const projChecks = allProjs.map(p => `
      <label class="csm-proj-pick">
        <input type="checkbox" class="csm-st-proj" value="${esc(p)}" ${savedProjSet.has(p) ? 'checked' : ''}>
        <span>${esc(p)}</span>
      </label>`).join('');
    const log = (auto.auth_log || []).slice().reverse();
    const st = auto.settings || {};
    const today = auto.today;
    const quietRows = [{ name: '工作日', mode: 'quiet_work', start: 'quiet_start', end: 'quiet_end' },
      { name: '节假日', mode: 'quiet_rest', start: 'quiet_rest_start', end: 'quiet_rest_end' }];
    const opts = (names, keys, cur) => keys.map(k => `<option value="${esc(k)}" ${k === cur ? 'selected' : ''}>${esc(names[k])}</option>`).join('');
    const line = (name, select, kind, key) => `<div class="csm-authz-line"><div class="csm-authz-name">${esc(name)}</div>${select}<div class="csm-authz-eff" data-eff="${kind}:${esc(key)}"></div></div>`;
    const actLine = a => line(a.name, `<select class="csm-select csm-az-lv" data-act="${esc(a.key)}" aria-label="${esc(a.name)}">${opts(view.level_names, a.choices, a.level)}</select>`, 'act', a.key);
    const gate = (n, title, desc, body) => `<div class="csm-card"><div class="csm-row" style="justify-content:flex-start"><span class="csm-badge ro">第 ${n} 关</span><strong>${title}</strong></div><div class="csm-muted" style="margin-top:4px">${desc}</div>${body}</div>`;
    bd.innerHTML = `
      <div class="csm-card">
        <strong>授权人：${esc(view.owner)}（只有你本人）</strong>
        <div class="csm-muted" style="margin-top:4px">批准只能从两个地方给出：发到你钉钉单聊的卡片（只认你本人点击），和这台电脑上的面板。下面的设置所有项目共用。</div>
        ${view.paused ? '<div class="csm-auth-bar" style="margin:8px 0 0"><span>自主执行现在是暂停状态，恢复前不会接单，也不会开工。</span></div>' : ''}
      </div>
      <div class="csm-card">
        <div class="csm-row"><strong>免打扰时段</strong><label class="csm-muted"><input type="checkbox" id="csm-qt-on" ${st.quiet_on ? 'checked' : ''}> 启用</label></div>
        <div class="csm-muted" style="margin-top:4px">免打扰期间不往你的钉钉单聊发审批卡片（待审核、确认开工），结束后自动补发还没处理的。期间仍可在这台电脑的面板上审批，桌面通知、承诺提醒和日报不受影响。</div>
        <div class="csm-authz-list" style="margin-top:6px">${quietRows.map(q => `<div class="csm-authz-line csm-qt-row" data-mode-key="${q.mode}" data-start-key="${q.start}" data-end-key="${q.end}" data-name="${q.name}">
          <div class="csm-authz-name">${q.name}</div>
          <select class="csm-select csm-qt-mode" aria-label="${q.name}免打扰方式">${opts({ window: '按时段', all: '全天免打扰', off: '不免打扰' }, ['window', 'all', 'off'], st[q.mode] || 'window')}</select>
          <div class="csm-row" style="justify-content:flex-start">
            <span class="csm-qt-times" style="display:inline-flex;align-items:center;gap:8px">
              <input class="csm-input csm-qt-start" type="time" value="${esc(st[q.start] || '22:00')}" aria-label="${q.name}免打扰开始时间">
              <span class="csm-muted">到</span>
              <input class="csm-input csm-qt-end" type="time" value="${esc(st[q.end] || '09:00')}" aria-label="${q.name}免打扰结束时间">
            </span>
            <span class="csm-muted csm-qt-hint"></span>
          </div>
        </div>`).join('')}</div>
        <div class="csm-muted" style="margin-top:6px">节假日指周末和法定假日，调休上班日算工作日；零点后按新一天的类型算。${today ? `今天 ${esc(today.label)}，按${today.work ? '工作日' : '节假日'}。${today.known ? '' : `还没有 ${esc(today.year)} 年的法定假日安排，目前只按周末判断。`}` : ''}</div>
      </div>
      ${gate(1, '接单与开工', '引擎可以自己接哪些活、哪些项目，接到后要不要等你点「确认开工」。你手动派的活不受这里限制，派活就等于同意开工。', `
        <div class="csm-authz-list">${view.cats.map(c => line(c.name, `<select class="csm-select csm-az-cat" data-cat="${esc(c.key)}" data-sw="${esc(c.switch)}" aria-label="${esc(c.name)}">${opts(view.mode_names, ['off', 'confirm', 'auto'], c.mode)}</select>`, 'cat', c.key)).join('')}</div>
        <div class="csm-row" style="margin-top:10px;justify-content:flex-start">
          <strong style="font-size:12px">授权项目</strong>
          <span class="csm-badge" id="csm-az-proj-cnt"></span>
          <button type="button" class="csm-btn" id="csm-az-all">全选</button>
          <button type="button" class="csm-btn" id="csm-az-none">清空</button>
        </div>
        <div class="csm-muted" style="margin-top:4px">只有勾选的项目会自动接单；一个都不勾，上面的自动接单全部不生效。</div>
        <div class="csm-chips" style="margin-top:10px">${projChecks || '<div class="csm-muted">暂无可选项目，请先在「项目」页添加。</div>'}</div>`)}
      ${gate(2, '验收', '任务做完后点一次「通过」，就授权了下面所有「我确认后执行」的动作。编译或校验没过时，「自动执行」也会停下来等你。', `
        <div class="csm-authz-list">${view.actions.filter(a => a.gate === 'accept').map(actLine).join('')}</div>`)}
      ${gate(3, '回群', '消息发到群里就收不回，所以始终单独确认，不能设成自动。', `
        <div class="csm-authz-list">${view.actions.filter(a => a.gate === 'reply').map(actLine).join('')}</div>`)}
      <div class="csm-card">
        <strong>授权记录</strong>
        <div class="csm-muted" style="margin-top:4px">谁在什么时候、从哪里批了什么。修改授权设置也会记在这里。</div>
        <div class="csm-authz-log">${log.map(r => `<div><span class="csm-badge ${r.via === 'auto' ? 'warn' : ''}">${esc(view.gate_names[r.gate] || r.gate)}</span> <span class="csm-muted">${esc((r.at || '').slice(0, 11))} · ${esc(r.via === 'auto' ? view.via_names.auto : r.by + ' · ' + (view.via_names[r.via] || r.via))}</span><div>${esc(r.what)}${r.title ? `<span class="csm-muted">（${esc(r.title)}）</span>` : ''}</div></div>`).join('') || '<div class="csm-muted">还没有记录，从这个版本开始记。</div>'}</div>
      </div>
      <div class="csm-row csm-authz-save">
        <span class="csm-muted" id="csm-az-msg" style="margin-right:auto">以任务执行那一刻的设置为准。</span>
        <button class="csm-btn primary" id="csm-az-save">保存任务授权</button>
      </div>`;
    const qOn = bd.querySelector('#csm-qt-on');
    const qRows = Array.from(bd.querySelectorAll('.csm-qt-row')).map(el => ({
      ...el.dataset, mode: el.querySelector('.csm-qt-mode'), start: el.querySelector('.csm-qt-start'), end: el.querySelector('.csm-qt-end'),
      times: el.querySelector('.csm-qt-times'), hint: el.querySelector('.csm-qt-hint')
    }));
    const rowError = r => !qOn.checked || r.mode.value !== 'window' ? '' : !r.start.value || !r.end.value ? '请填写开始和结束时间'
      : r.start.value === r.end.value ? '开始和结束时间不能相同' : '';
    const quietError = () => { const r = qRows.find(rowError); return r ? `${r.name}免打扰：${rowError(r)}` : ''; };
    const paintQuiet = () => qRows.forEach(r => {
      r.mode.disabled = r.start.disabled = r.end.disabled = !qOn.checked;
      r.times.style.display = r.mode.value === 'window' ? 'inline-flex' : 'none';
      r.hint.textContent = rowError(r) || (r.mode.value === 'all' ? '当天不发，等到非免打扰时间再补发' : r.mode.value === 'off' ? '随时发送'
        : r.start.value > r.end.value ? `当天 ${r.end.value} 前和 ${r.start.value} 后` : '');
    });
    paintQuiet();
    const collect = () => {
      const patch = { levels: {}, start_confirm: {}, quiet_on: qOn.checked };
      qRows.forEach(r => {
        patch[r.modeKey] = r.mode.value;
        if (r.start.value) patch[r.startKey] = r.start.value;
        if (r.end.value) patch[r.endKey] = r.end.value;
      });
      if (allProjs.length) patch.projects = Array.from(bd.querySelectorAll('.csm-st-proj:checked')).map(el => el.value);
      bd.querySelectorAll('.csm-az-cat').forEach(el => {
        patch[el.dataset.sw] = el.value !== 'off';
        if (el.value !== 'off') patch.start_confirm[el.dataset.cat] = el.value === 'confirm';
      });
      bd.querySelectorAll('.csm-az-lv').forEach(el => { patch.levels[el.dataset.act] = el.value; });
      return patch;
    };
    const paint = v => {
      const put = (key, text, warn) => {
        const el = bd.querySelector(`[data-eff="${key}"]`);
        if (el) { el.textContent = text; el.classList.toggle('warn', !!warn); }
      };
      v.cats.forEach(c => put('cat:' + c.key, c.effect, c.mode !== 'off' && (!c.active || c.mode === 'auto')));
      v.actions.forEach(a => put('act:' + a.key, a.effect, a.risk));
      const badge = bd.querySelector('#csm-az-proj-cnt');
      badge.textContent = `已授权 ${v.projects.length} / ${allProjs.length}`;
      badge.className = `csm-badge ${v.projects.length ? 'ok' : 'warn'}`;
    };
    paint(view);
    const msg = bd.querySelector('#csm-az-msg');
    let seq = 0;
    const preview = async () => {
      const mine = ++seq;
      msg.textContent = '有改动还没保存。';
      try {
        const r = await api('/api/auto/authz_preview', { method: 'POST', body: { patch: collect() } });
        if (mine === seq && r.authz) paint(r.authz);
      } catch (err) { if (mine === seq) msg.textContent = `有改动还没保存（实际效果没算出来：${err.message}）`; }
    };
    bd.querySelectorAll('.csm-az-cat,.csm-az-lv,.csm-st-proj').forEach(el => { el.onchange = preview; });
    [qOn, ...qRows.flatMap(r => [r.mode, r.start, r.end])].forEach(el => { el.onchange = () => { paintQuiet(); msg.textContent = '有改动还没保存。'; }; });
    const setAll = on => { bd.querySelectorAll('.csm-st-proj').forEach(el => { el.checked = on; }); preview(); };
    bd.querySelector('#csm-az-all').onclick = () => setAll(true);
    bd.querySelector('#csm-az-none').onclick = () => setAll(false);
    bd.querySelector('#csm-az-save').onclick = async () => {
      const btn = bd.querySelector('#csm-az-save');
      if (quietError()) { msg.textContent = `❌ ${quietError()}`; return; }
      btn.disabled = true;
      seq++;
      msg.textContent = '正在保存…';
      try {
        await api('/api/auto/settings', { method: 'POST', body: { patch: collect() } });
        if (typeof window.loadData === 'function') window.loadData();
        await renderAuthz(bd);
        bd.querySelector('#csm-az-msg').textContent = '✅ 任务授权已保存，对之后的执行生效。';
      } catch (err) {
        msg.textContent = `❌ 保存失败：${err.message}`;
        btn.disabled = false;
      }
    };
  }

  async function renderAutomation(bd) {
    let data = window.D;
    if (!data || !data.auto) {
      data = await api('/api/data').catch(() => ({}));
    }
    const st = (data.auto && data.auto.settings) || {};
    const dc = (data.extras && data.extras.digest_cfg) || {};
    const aiPurposes = (data.auto && data.auto.ai_purposes) || [];
    const aiCfg = Object.assign({}, st.model ? { task: st.model } : {}, st.ai_models || {});
    bd.innerHTML = `
      <div class="csm-card">
        <strong>预算与工作目录</strong>
        <div class="csm-muted" style="margin-top:4px">预算用完后不再开新任务，已经在跑的一轮会跑完。谁能让任务开工、改动由谁批准，在「任务授权」里设置。</div>
        <div class="csm-grid" style="margin-top:10px">
          <div><div class="csm-muted" style="margin-bottom:4px">每日预算（USD）</div><input class="csm-input" id="csm-st-budget" type="number" step="1" value="${esc(st.daily_budget || 20)}" style="width:100%"></div>
          <div><div class="csm-muted" style="margin-bottom:4px">工作树目录（留空用默认数据目录）</div><input class="csm-input" id="csm-st-wtroot" value="${esc(st.worktree_root || '')}" placeholder="可选：与目标仓库同盘" style="width:100%"></div>
        </div>
      </div>
      <div class="csm-card">
        <strong>AI 模型</strong>
        <div class="csm-muted" style="margin-top:4px">给不同 AI 用途指定模型（fable / opus / sonnet / haiku 或完整模型 ID）。留空 = 用默认：自主执行为 Opus，其余跟随「其他 AI 用途默认」（Sonnet）。保存后对之后的调用生效。</div>
        <datalist id="csm-model-hints">${((data.auto && data.auto.ai_model_hints) || ['fable', 'opus', 'sonnet', 'haiku']).map(m => `<option value="${esc(m)}"></option>`).join('')}</datalist>
        <div class="csm-grid" style="margin-top:10px">
          ${aiPurposes.map(p => `<div><div class="csm-muted" style="margin-bottom:4px">${esc(p.name)}</div><input class="csm-input csm-st-ai" list="csm-model-hints" data-purpose="${esc(p.key)}" value="${esc(aiCfg[p.key] || '')}" placeholder="${esc(p.builtin ? '默认 ' + p.builtin : '跟随默认（' + p.model + '）')}" style="width:100%"></div>`).join('')}
        </div>
      </div>
      <div class="csm-card">
        <strong>定时晨报 / 收工日报（发到钉钉单聊）</strong>
        <div class="csm-grid" style="margin-top:10px">
          <div><label class="csm-muted"><input type="checkbox" id="csm-dg-m-on" ${dc.morning_enabled ? 'checked' : ''}> 自动晨报</label><input class="csm-input" id="csm-dg-m-time" value="${esc(dc.morning_time || '10:00')}" style="width:100%;margin-top:6px"></div>
          <div><label class="csm-muted"><input type="checkbox" id="csm-dg-e-on" ${dc.evening_enabled ? 'checked' : ''}> 自动收工日报</label><input class="csm-input" id="csm-dg-e-time" value="${esc(dc.evening_time || '19:00')}" style="width:100%;margin-top:6px"></div>
        </div>
      </div>
      <div class="csm-row" style="justify-content:flex-end">
        <span class="csm-muted" id="csm-auto-msg" style="margin-right:auto"></span>
        <button class="csm-btn primary" id="csm-auto-save">保存</button>
      </div>`;
    bd.querySelector('#csm-auto-save').onclick = async () => {
      const btn = bd.querySelector('#csm-auto-save');
      const msg = bd.querySelector('#csm-auto-msg');
      btn.disabled = true;
      msg.textContent = '正在保存…';
      try {
        const patch = { daily_budget: Number(bd.querySelector('#csm-st-budget').value || 20) };
        patch.worktree_root = (bd.querySelector('#csm-st-wtroot').value || '').trim();
        patch.ai_models = {};
        bd.querySelectorAll('.csm-st-ai').forEach(el => { patch.ai_models[el.dataset.purpose] = (el.value || '').trim(); });
        await api('/api/auto/settings', { method: 'POST', body: { patch } });
        await api('/api/digest/config', {
          method: 'POST',
          body: {
            morning_enabled: bd.querySelector('#csm-dg-m-on').checked,
            morning_time: bd.querySelector('#csm-dg-m-time').value,
            evening_enabled: bd.querySelector('#csm-dg-e-on').checked,
            evening_time: bd.querySelector('#csm-dg-e-time').value
          }
        });
        msg.textContent = '✅ 已保存';
        if (typeof window.loadData === 'function') window.loadData();
      } catch (err) {
        msg.textContent = `❌ 保存失败：${err.message}`;
      } finally {
        btn.disabled = false;
      }
    };
  }

  async function renderEnv(bd) {
    const st = await refreshEnv();
    const hostSt = hostState || (bridge ? await bridge.getStatus().catch(() => null) : null);
    if (hostSt) hostState = hostSt;
    const cli = (hostSt && hostSt.cli) || (st && st.cli) || {};
    const cliRow = (id, title, info, installBtnHtml = '') => `
      <div class="csm-card" id="csm-card-${id}">
        <div class="csm-row"><strong>${esc(title)}</strong><span class="csm-badge ${info && info.available ? 'ok' : 'warn'}">${info && info.available ? esc(info.version || '已就绪') : '未安装'}</span></div>
        <div class="csm-row" style="margin-top:6px">
          <div class="csm-muted">${info && info.available ? esc(info.path || '') : '未在本机 PATH 中检测到该命令。'}</div>
          ${installBtnHtml}
        </div>
      </div>`;
    bd.innerHTML = `
      ${hostSt && hostSt.externalDetected ? `<div class="csm-card" style="border-color:rgba(245,158,11,.4)"><div class="csm-row"><span>检测到外部已在运行旧版钉钉私人助手（${esc(hostSt.url || '')}）</span><button class="csm-btn primary" id="csm-switch-isolated">切换独立端口托管</button></div></div>` : ''}
      ${hostSt && hostSt.secretsCorrupt ? `<div class="csm-card" style="border-color:rgba(248,113,113,.4)"><div class="csm-muted" style="color:#fca5a5">⚠️ 本地加密凭证文件曾损坏并已备份为 secrets.json.bak，请前往「账号授权」重新保存 Token。</div></div>` : ''}
      ${cliRow('python', 'Python 3.10+ 运行环境', cli.python)}
      ${cliRow('dws-cli', '钉钉 CLI (dws)', cli.dws, !(cli.dws && cli.dws.available) ? '<button class="csm-btn primary" id="csm-env-dws-install">一键安装</button>' : '')}
      ${cliRow('git', 'Git 命令行', cli.git)}
      ${cliRow('claude-cli', 'Claude AI CLI (claude)', cli.claude, !(cli.claude && cli.claude.available) ? '<button class="csm-btn primary" id="csm-env-claude-install">一键安装</button>' : '')}
      <div class="csm-card">
        <div class="csm-row"><strong>本地数据目录</strong><button class="csm-btn" id="csm-env-refresh">重新检测</button></div>
        <div class="csm-muted" style="margin-top:6px;word-break:break-all">${esc((st && st.data_dir) || '')}</div>
        <div class="csm-log" id="csm-env-log" style="display:none;margin-top:8px"></div>
      </div>`;
    const envLog = bd.querySelector('#csm-env-log');
    const appendEnvLog = txt => { envLog.style.display = 'block'; envLog.textContent += txt; envLog.scrollTop = envLog.scrollHeight; };
    const isoBtn = bd.querySelector('#csm-switch-isolated');
    if (isoBtn && bridge && bridge.openIsolated) isoBtn.onclick = async () => { isoBtn.disabled = true; await bridge.openIsolated(); };
    bd.querySelector('#csm-env-refresh').onclick = () => renderEnv(bd);
    const dwsInst = bd.querySelector('#csm-env-dws-install');
    if (dwsInst) dwsInst.onclick = async () => {
      if (!bridge || !bridge.installDws) return appendEnvLog('请在终端执行: npm i -g dingtalk-workspace-cli\n');
      dwsInst.disabled = true;
      appendEnvLog('正在安装 dingtalk-workspace-cli…\n');
      const r = await bridge.installDws();
      appendEnvLog((r.output || '') + '\n' + (r.ok ? '安装完成' : '安装失败') + '\n');
      dwsInst.disabled = false;
      if (r.ok) await renderEnv(bd);
    };
    const clInst = bd.querySelector('#csm-env-claude-install');
    if (clInst) clInst.onclick = async () => {
      if (!bridge || !bridge.installClaude) return appendEnvLog('请在终端执行: npm i -g @anthropic-ai/claude-code\n');
      clInst.disabled = true;
      appendEnvLog('正在安装 @anthropic-ai/claude-code…\n');
      const r = await bridge.installClaude();
      appendEnvLog((r.output || '') + '\n' + (r.ok ? '安装完成' : '安装失败') + '\n');
      clInst.disabled = false;
      if (r.ok) await renderEnv(bd);
    };
  }

  async function renderIdentityHub(bd) {
    bd.innerHTML = `
      <div class="csm-sec-title">我是谁</div>
      <div class="csm-stack" id="csm-hub-identity"></div>
      <div class="csm-sec-title">我负责什么</div>
      <div class="csm-stack" id="csm-hub-profile"></div>
      <div class="csm-sec-title">助手学到了什么</div>
      <div class="csm-stack" id="csm-hub-learning"></div>`;
    await renderIdentity(bd.querySelector('#csm-hub-identity'));
    await renderWorkProfile(bd.querySelector('#csm-hub-profile'));
    await renderLearning(bd.querySelector('#csm-hub-learning'));
  }

  async function renderProjectsHub(bd, opts = {}) {
    bd.innerHTML = `
      <div class="csm-card">
        <div class="csm-row">
          <strong>探索本机项目（全程只读）</strong>
          <button class="csm-btn" id="csm-hub-toggle-disc">${opts.expandDiscover ? '收起探索面板' : '✦ 展开探索本机项目'}</button>
        </div>
        <div id="csm-hub-discover" style="margin-top:10px;padding-top:10px;border-top:1px solid var(--border,rgba(255,255,255,.08));display:${opts.expandDiscover ? 'flex' : 'none'};flex-direction:column;gap:10px"></div>
      </div>
      <div class="csm-stack" id="csm-hub-projects"></div>`;
    const projBox = bd.querySelector('#csm-hub-projects');
    const discBox = bd.querySelector('#csm-hub-discover');
    const togBtn = bd.querySelector('#csm-hub-toggle-disc');
    await renderProjects(projBox);
    const onApplied = async () => {
      await renderProjects(projBox);
      discBox.style.display = 'none';
      togBtn.textContent = '✦ 展开探索本机项目';
    };
    let discLoaded = false;
    if (opts.expandDiscover) {
      discLoaded = true;
      await renderDiscover(discBox, onApplied, true);
    }
    togBtn.onclick = async () => {
      const open = discBox.style.display === 'none';
      discBox.style.display = open ? 'flex' : 'none';
      togBtn.textContent = open ? '收起探索面板' : '✦ 展开探索本机项目';
      if (open && !discLoaded) {
        discLoaded = true;
        await renderDiscover(discBox, onApplied, true);
      }
    };
  }

  function stopWpPoll() { if (wpPoll) { clearInterval(wpPoll); wpPoll = null; } }

  async function wpAction(body) {
    const r = await api('/api/workprofile', { method: 'POST', body }).catch(e => ({ ok: false, msg: String(e && e.message || e) }));
    if (r && r.claude) wpState = r;
    return r || { ok: false };
  }

  // 把画像文本拆成「项目分工 / 职责与边界 / 数据概览 / 相关人物」四个清晰区块，便于阅读；解析不了的行原样保留
  // 详细画像：每条结论都附依据原文，方便本人核对
  function renderPersona(p) {
    if (!p || !p.stats) return { mine: '', people: '' };
    const s = p.stats;
    const ev = x => `<details class="csm-pf-ev"><summary>依据 ${x.n} 条</summary>${(x.quotes || []).map(q => `<div>${esc(q)}</div>`).join('')}</details>`;
    const row = (tag, cls, html, x) => `<div class="csm-pf-row"><span class="csm-rule-tag ${cls}">${esc(tag)}</span><div>${html}${ev(x)}</div></div>`;
    const sec = (title, rows) => rows.length ? `<div class="csm-wp-sec"><div class="csm-wp-sec-hd">${title}</div>${rows.join('')}</div>` : '';
    const mine = sec('工作内容', (p.work || []).map(w => row(w.share, w.share === '主要' ? 'do' : '', `<strong>${esc(w.name)}</strong> <span class="csm-muted">${esc(w.detail)}</span>`, w)))
      + sec('工作性质', (p.nature || []).map(x => row('性质', 'role', esc(x.text), x)))
      + sec('做事方式', (p.style || []).map(x => row('习惯', '', esc(x.text) + (x.single ? ' <span class="csm-muted">（只在一个会话里见到）</span>' : ''), x)))
      + `<div class="csm-muted" style="margin-top:6px">依据：你的 ${s.mine || 0} 条消息${s.from ? `（${esc(s.from)} 至 ${esc(s.to)}）` : ''}、${s.commits || 0} 次提交、${s.reqs || 0} 条已确认需求；分析于 ${esc(p.at)}（${esc(p.reason)}）。${p.few ? '聊天样本还少，做事方式仅供参考。' : ''}</div>`;
    const people = (p.people || []).map(x => `<div class="csm-pf-row" style="grid-template-columns:minmax(0,1fr)"><div><strong>${esc(x.name)}</strong> <span class="csm-person-role">${esc(x.title || '职位未登记')}</span> ${(x.projects || []).map(j => `<span class="csm-person-proj">${esc(j)}</span>`).join(' ')}
      ${x.asks ? `<div style="margin-top:3px">常找我：${esc(x.asks)}</div>` : ''}${x.gives ? `<div style="margin-top:3px">我常找 TA：${esc(x.gives)}</div>` : ''}${x.how ? `<div class="csm-muted">对接：${esc(x.how)}</div>` : ''}${ev(x)}</div></div>`).join('');
    return { mine, people };
  }

  function renderWpStructured(text, persona) {
    const LV = { '主力': 'main', '参与': 'part', '偶尔': '' };
    const dutyOrder = ['工种', '常规', '不做'];
    const statKeys = ['近2年提交', '本机有仓库但无我提交', '本机有仓库但无提交', '已确认需求数', '常给我派活'];
    const pf = renderPersona(persona);
    const inPersona = new Set(((persona && persona.people) || []).map(p => p.name));
    const projRows = [], rules = [], duties = [], stats = [], people = [], other = [], raw = [];
    String(text || '').split('\n').forEach(line => {
      const t = line.trim();
      if (!t) return;
      const m = t.match(/^([^：:|]{1,14})[：:]\s*(.+)$/);
      if (!m) { raw.push(t); return; }
      const k = m[1].trim(), v = m[2].trim();
      if (k in LV) {
        if (/[|｜]/.test(v)) { const [n, ...rest] = v.split(/[|｜]/); projRows.push({ k, name: n.trim(), desc: rest.join('｜').trim() }); }
        else v.split(/[、,，]/).map(x => x.trim()).filter(Boolean).forEach(n => projRows.push({ k, name: n, desc: '' }));
      } else if (k === '分工原则') {
        const sm = v.match(/^(主动接|不接)[：:]\s*(.+)$/);
        if (sm) rules.push({ tag: sm[1], cls: sm[1] === '主动接' ? 'do' : 'dont', text: sm[2].trim() });
        else rules.push({ tag: '原则', cls: '', text: v });
      } else if (dutyOrder.includes(k)) {
        duties.push({ k, v });
      } else if (k === '工作内容' && pf.mine) {
        return;  // 下方「工作内容」有带依据的详细版
      } else if (k === '人物') {
        const parts = v.split(/[|｜]/).map(s => s.trim()).filter(Boolean);
        if (inPersona.has(parts[0])) return;
        if (parts.length >= 2) {
          people.push({ name: parts[0], role: parts[1], projs: parts.slice(2).join('、').split(/[、,，]/).map(s => s.trim()).filter(Boolean) });
        } else {
          people.push({ name: v, role: '', projs: [] });
        }
      } else if (statKeys.some(c => k.startsWith(c))) {
        stats.push({ k, v });
      } else {
        other.push({ k, v });
      }
    });

    const parts = [];
    if (projRows.length) {
      parts.push(`<div class="csm-wp-sec"><div class="csm-wp-sec-hd">项目分工</div><div>${projRows.map(r => `<div class="csm-proj"><span class="csm-lv ${LV[r.k]}">${esc(r.k)}</span><strong>${esc(r.name)}</strong><span class="csm-muted">${esc(r.desc)}</span></div>`).join('')}</div></div>`);
    }

    if (pf.mine) parts.push(pf.mine);

    const dutyRows = [];
    duties.sort((a, b) => dutyOrder.indexOf(a.k) - dutyOrder.indexOf(b.k));
    duties.forEach(d => {
      if (d.k === '工种') dutyRows.push({ tag: '工种', cls: 'role', text: d.v });
      else if (d.k === '常规') dutyRows.push({ tag: '常规', cls: '', text: d.v });
      else if (d.k === '不做') {
        const dup = rules.some(r => r.tag === '不接' && r.text === d.v);
        if (!dup) dutyRows.push({ tag: '不做', cls: 'dont', text: d.v });
      }
    });
    const combinedRules = [...dutyRows, ...rules];
    if (combinedRules.length) {
      parts.push(`<div class="csm-wp-sec"><div class="csm-wp-sec-hd">职责与边界</div><div class="csm-rule-list">${combinedRules.map(r => `<div class="csm-rule-row"><span class="csm-rule-tag ${r.cls}">${esc(r.tag)}</span><span>${esc(r.text)}</span></div>`).join('')}</div></div>`);
    }

    const formatStatVal = (k, v) => {
      const items = v.split('、').map(c => c.trim()).filter(Boolean);
      const isIdle = k.startsWith('本机有仓库但无');
      if (items.length <= 1 && !k.startsWith('近2年提交') && !k.startsWith('已确认需求数') && !isIdle) {
        return esc(v);
      }
      return `<div class="csm-chips">${items.map(item => {
        if (k.startsWith('近2年提交') || k.startsWith('已确认需求数')) {
          const sm = item.match(/^(\S+)\s+(.+)$/);
          if (sm) return `<span class="csm-chip"><span>${esc(sm[1])}</span><span class="csm-chip-meta">${esc(sm[2])}</span></span>`;
        }
        return `<span class="csm-chip${isIdle ? ' muted' : ''}">${esc(item)}</span>`;
      }).join('')}</div>`;
    };
    const kvRows = [...stats, ...other];
    if (kvRows.length) {
      parts.push(`<div class="csm-wp-sec"><div class="csm-wp-sec-hd">数据概览</div><div class="csm-kv wide">${kvRows.map(x => `<div class="k">${esc(x.k)}</div><div>${formatStatVal(x.k, x.v)}</div>`).join('')}</div></div>`);
    }

    if (people.length || pf.people) {
      parts.push(`<div class="csm-wp-sec"><div class="csm-wp-sec-hd">相关人物</div>${pf.people}<div class="csm-person-list" style="margin-top:8px">${people.map(p => `<div class="csm-person-card"><strong>${esc(p.name)}</strong>${p.role ? `<span class="csm-person-role">${esc(p.role)}</span>` : ''}${p.projs.map(pr => `<span class="csm-person-proj">${esc(pr)}</span>`).join('')}</div>`).join('')}</div></div>`);
    }

    if (raw.length) {
      parts.push(`<div class="csm-wp-sec"><div class="csm-muted" style="white-space:pre-wrap">${esc(raw.join('\n'))}</div></div>`);
    }
    return parts.join('');
  }

  // 工作画像卡片：生成 / 查看 / 补充纠正 / 确认（首次引导第 3 步与「项目与身份」页共用）
  async function renderWorkProfile(box, opts = {}) {
    stopWpPoll();
    wpState = await api('/api/workprofile').catch(() => wpState) || {};
    const st = wpState;
    const claudeOk = st.claude && st.claude.loggedIn;
    const hasText = !!st.text;
    box.innerHTML = `
      <div class="csm-card">
        <div class="csm-row">
          <strong>${opts.onboarding ? '工作画像' : '我的工作画像'}</strong>
          <div style="display:flex;gap:8px;align-items:center">
            <span class="csm-badge ${st.confirmed_at ? 'ok' : 'warn'}">${st.confirmed_at ? '已确认 · AI 研判已开启' : '未确认 · AI 研判未开启'}</span>
            <button class="csm-btn ${hasText ? '' : 'primary'}" id="csm-wp-gen" ${claudeOk && !st.building ? '' : 'disabled'}>${st.building ? '生成中…' : (hasText ? '重新生成' : '生成工作画像')}</button>
          </div>
        </div>
        <div class="csm-muted" style="margin-top:6px" id="csm-wp-meta">${st.building ? '正在读取记忆与仓库并由 AI 提炼，约 1 分钟…' : (st.generated_at ? '生成于 ' + esc(st.generated_at) : '')}${st.confirmed_at ? ' · 确认于 ' + esc(st.confirmed_at) : ''}${st.distilled_at ? ` · 职责由 AI 提炼于 ${esc(st.distilled_at)}${st.distill_reason ? '（' + esc(st.distill_reason) + '）' : ''}` : ''}</div>
        ${!claudeOk ? '<div class="csm-auth-bar" style="margin:10px 0 0">⚠️ 需要先安装并登录 Claude（claude CLI）才能生成画像。</div>' : ''}
        ${hasText ? `<div style="margin-top:12px">${renderWpStructured(st.text, st.persona)}</div>` : ''}
        ${st.error ? `<div class="csm-muted" style="color:#f87171;margin-top:6px">${esc(st.error)}</div>` : ''}
        <details class="csm-fold" style="margin-top:10px"><summary>这份画像是怎么来的</summary>
          <div class="csm-muted" style="margin-top:4px">工种以钉钉通讯录的职位 / 部门为准，AI 再读取本机 Claude 记忆与各仓库的长期提交，提炼出你负责的项目和分工；并结合你自己发的消息、已确认的需求和同事找你时说的话，分析工作内容、工作性质、做事方式。每条结论都附依据，依据不足的不显示；助手代你发的话不计入。画像用来判断钉钉消息该不该你处理。提交统计和你的纠正随时在本地更新；职责只在出现新项目或记忆积累较多时（至少间隔 3 天）才由 AI 重新提炼，以节省 token。个人项目不会纳入；所有数据只在本机读取，提炼时交给你本人的 Claude 账号处理。</div>
        </details>
        <details class="csm-fold" ${st.notes ? 'open' : ''}><summary>补充或纠正（最高优先）</summary>
          <div class="csm-muted" style="margin:2px 0 6px">一行一条，例如：我是系统策划（工种识别错时写这一行）；MergeTM2 也归我负责；JigsawPuzzle1 已不归我</div>
          <textarea class="csm-textarea" id="csm-wp-notes" style="min-height:64px">${esc(st.notes || '')}</textarea>
        </details>
        <div class="csm-wp-footer">
          <div class="csm-muted" id="csm-wp-msg"></div>
          <div class="csm-wp-footer-actions">
            <button class="csm-btn" id="csm-wp-save" ${hasText ? '' : 'disabled'}>保存补充并刷新画像</button>
            <button class="csm-btn primary" id="csm-wp-confirm" ${hasText && !st.building ? '' : 'disabled'}>${st.confirmed_at ? '重新确认' : '确认画像，开启 AI 研判'}</button>
          </div>
        </div>
      </div>`;
    const msg = t => { box.querySelector('#csm-wp-msg').textContent = t || ''; };
    const notes = () => box.querySelector('#csm-wp-notes').value;
    const watch = () => {
      stopWpPoll();
      wpPoll = setInterval(async () => {
        if (!document.body.contains(box)) return stopWpPoll();
        const s2 = await api('/api/workprofile').catch(() => null);
        if (s2 && !s2.building) { stopWpPoll(); await renderWorkProfile(box, opts); if (opts.onChange) opts.onChange(); }
      }, 3000);
    };
    if (st.building) watch();
    box.querySelector('#csm-wp-gen').onclick = async () => {
      const r = await wpAction({ action: 'generate' });
      if (!r.ok) return msg(r.msg || '生成失败');
      await renderWorkProfile(box, opts); watch();
    };
    box.querySelector('#csm-wp-save').onclick = async () => {
      await wpAction({ action: 'save', notes: notes() });
      await renderWorkProfile(box, opts); watch();
    };
    box.querySelector('#csm-wp-confirm').onclick = async () => {
      const r = await wpAction({ action: 'confirm', notes: notes() });
      if (!r.ok) return msg(r.msg || '确认失败');
      await refreshEnv();
      await renderWorkProfile(box, opts);
      msg(r.msg);
      watch();
      if (opts.onChange) opts.onChange();
    };
  }

  // 越用越聪明：本地学习情况（复盘、学到的规则、人物、模块索引）
  async function renderLearning(box) {
    const L = await api('/api/learning').catch(() => null);
    if (!L) { box.innerHTML = ''; return; }
    const rv = L.review || {};
    const mods = Object.values(L.modules || {});
    const rules = L.rules || [];
    const ruleSig = sig => { const p = String(sig).split('|'); return `${esc(p[0])} · ${esc(p[1] || '')}：「${esc(p.slice(2).join('|'))}」`; };
    const totalTerms = mods.reduce((a, m) => a + (m.terms || 0), 0);
    box.innerHTML = `
      <div class="csm-card">
        <div class="csm-row"><strong>越用越聪明</strong><span class="csm-muted">${L.updated_at ? '更新于 ' + esc(L.updated_at) : '尚未学习'}</span></div>
        <div class="csm-muted" style="margin-top:6px">全部在本机计算、不消耗 token：从你的回复、认领/否决、自动执行、处理结果里学习，研判时逐条附上「模块线索」和「相似先例」。</div>
        <div class="csm-review-bar">
          <div class="k">研判复盘</div>
          <div>${esc(rv.text || '数据积累中')}</div>
        </div>
        <div class="csm-kpi-grid">
          <div class="csm-kpi">
            <div class="csm-kpi-label">已学到的判定先例</div>
            <div class="csm-kpi-val">${L.labels || 0}</div>
            <div class="csm-kpi-sub">条（其中自动发现 ${L.implicit || 0} 条）</div>
          </div>
          <div class="csm-kpi">
            <div class="csm-kpi-label">处理结果回流</div>
            <div class="csm-kpi-val">${L.outcomes || 0}</div>
            <div class="csm-kpi-sub">条需求已关联到提交</div>
          </div>
          <div class="csm-kpi">
            <div class="csm-kpi-label">模块归属索引</div>
            <div class="csm-kpi-val">${mods.length}</div>
            <div class="csm-kpi-sub">个仓库 · ${totalTerms} 个模块词</div>
          </div>
        </div>
        ${L.people_line ? `<div class="csm-muted" style="margin-top:10px">人物：${esc(L.people_line)}</div>` : ''}
        <details class="csm-fold" style="margin-top:10px"><summary><strong>学到的跳过规则（${rules.filter(r => !r.disabled && !r.stale).length} 条生效）</strong></summary>
          <div class="csm-muted" style="margin:2px 0 6px">同群同人同模板的消息连续 ${6} 次以上都不是你的，就直接判掉、不再花 token。你认领过一次就自动失效，也可以手动撤销。</div>
          ${rules.length ? rules.slice(0, 20).map(r => `<div class="csm-repo-line"><span class="csm-muted" style="flex:1">${ruleSig(r.sig)} · ${r.n} 次${r.stale ? ' · 已失效' : ''}</span>
            ${r.stale ? '' : `<button class="csm-btn${r.disabled ? '' : ' danger'}" data-sig="${esc(r.sig)}" data-act="${r.disabled ? 'enable_rule' : 'disable_rule'}">${r.disabled ? '恢复' : '撤销'}</button>`}</div>`).join('') : '<div class="csm-muted">暂无</div>'}
        </details>
      </div>`;
    box.querySelectorAll('[data-sig]').forEach(b => {
      b.onclick = async () => {
        b.disabled = true;
        await api('/api/learning', { method: 'POST', body: { action: b.dataset.act, sig: b.dataset.sig } }).catch(() => null);
        await renderLearning(box);
      };
    });
  }

  // 首次引导第 2 步：安装并登录 claude CLI
  function renderClaudeStep(box, onDone) {
    const c = (wpState && wpState.claude) || {};
    box.innerHTML = `
      <div class="csm-muted">${c.loggedIn ? `已登录${c.email ? '：' + esc(c.email) : ''}${c.orgName ? ' · ' + esc(c.orgName) : ''}` : (c.installed ? '已安装，尚未登录。登录会打开浏览器完成授权。' : '未检测到 claude CLI，需要先安装（依赖 Node.js / npm）。')}</div>
      <div class="csm-row" style="justify-content:flex-start">
        ${!c.installed ? '<button class="csm-btn primary" data-cl="install">一键安装 claude</button>' : ''}
        ${c.installed && !c.loggedIn ? '<button class="csm-btn primary" data-cl="login">登录 Claude 账号</button>' : ''}
        <button class="csm-btn" data-cl="recheck">重新检测</button>
      </div>
      <div class="csm-log" style="display:none"></div>`;
    const logEl = box.querySelector('.csm-log');
    const log = t => { logEl.style.display = 'block'; logEl.textContent += t; logEl.scrollTop = logEl.scrollHeight; };
    const inst = box.querySelector('[data-cl="install"]');
    if (inst) inst.onclick = async () => {
      if (!bridge || !bridge.installClaude) return log('请在终端执行：npm i -g @anthropic-ai/claude-code\n然后点「重新检测」。\n');
      inst.disabled = true; log('正在安装 @anthropic-ai/claude-code…\n');
      const r = await bridge.installClaude();
      log((r.output || '') + '\n' + (r.ok ? '安装完成\n' : '安装失败\n'));
      if (r.ok) onDone();
      else inst.disabled = false;
    };
    const login = box.querySelector('[data-cl="login"]');
    if (login) login.onclick = async () => {
      if (!bridge || !bridge.runClaudeLogin) return log('请在终端执行：claude auth login\n完成后点「重新检测」。\n');
      login.disabled = true; log('启动 Claude 登录，请在浏览器中完成授权…\n');
      if (claudeLogUnsub) { try { claudeLogUnsub(); } catch (_) {} }
      if (bridge.onClaudeLoginOutput) claudeLogUnsub = bridge.onClaudeLoginOutput(d => log(d.text || ''));
      const r = await bridge.runClaudeLogin();
      if (r && r.ok) { log('\n✅ 登录成功\n'); onDone(); }
      else { log(`\n❌ 登录未完成：${(r && (r.error || r.output)) || ''}\n`); login.disabled = false; }
    };
    box.querySelector('[data-cl="recheck"]').onclick = onDone;
  }

  // 首次使用引导：钉钉授权 → Claude 授权 → 生成并确认工作画像
  async function openOnboarding() {
    clearDwsLogSub();
    stopWpPoll();
    const ov = ensureShellOverlay();
    ov.classList.remove('hidden');
    ov.querySelector('.csm-shell-hd h3').textContent = '首次使用引导';
    ov.querySelector('.csm-shell-tabs').style.display = 'none';
    const bd = ov.querySelector('#csm-shell-body');
    await refreshEnv();
    const dwsOk = !!(envState && envState.dws_auth && envState.dws_auth.authenticated);
    const claudeOk = !!(wpState && wpState.claude && wpState.claude.loggedIn);
    const done = !!(wpState && wpState.confirmed_at);
    const step = (no, ok, title, desc, id) => `
      <div class="csm-card"><div class="csm-step">
        <div class="csm-step-no ${ok ? 'ok' : ''}">${ok ? '✓' : no}</div>
        <div class="csm-step-body"><div class="csm-row"><strong>${title}</strong><span class="csm-badge ${ok ? 'ok' : 'warn'}">${ok ? '已完成' : '待完成'}</span></div>
          <div class="csm-muted">${desc}</div><div id="${id}"></div></div>
      </div></div>`;
    bd.innerHTML = `
      <div class="csm-muted">完成下面三步后，助手会按你的工作职责自动判断哪些钉钉消息该你处理。</div>
      ${step(1, dwsOk, '授权钉钉账号', '读取你所在群和单聊的消息。', 'csm-ob-dws')}
      ${step(2, claudeOk, '安装并登录 Claude（claude CLI）', 'AI 研判与画像提炼都由你本人的 Claude 账号完成。', 'csm-ob-claude')}
      ${step(3, done, '生成并确认工作画像', '确认后才开启 AI 研判；之后可在「设置 › 项目与身份」随时修订。', 'csm-ob-profile')}
      <div class="csm-row" style="justify-content:flex-end">
        <button class="csm-btn" id="csm-ob-later">${done ? '完成' : '稍后再说'}</button>
      </div>`;
    const dwsBox = bd.querySelector('#csm-ob-dws');
    if (!dwsOk) {
      dwsBox.innerHTML = '<button class="csm-btn primary">去授权钉钉</button>';
      dwsBox.querySelector('button').onclick = () => openTab('auth', { focusCard: 'dws' });
    }
    const clBox = bd.querySelector('#csm-ob-claude');
    if (!claudeOk) renderClaudeStep(clBox, () => openOnboarding());
    const pfBox = bd.querySelector('#csm-ob-profile');
    if (claudeOk) await renderWorkProfile(pfBox, { onboarding: true, onChange: () => { if (wpState && wpState.confirmed_at) openOnboarding(); } });
    else pfBox.innerHTML = '<div class="csm-muted">完成第 2 步后可生成。</div>';
    bd.querySelector('#csm-ob-later').onclick = () => { stopWpPoll(); clearDwsLogSub(); ov.classList.add('hidden'); };
  }

  async function renderIdentity(bd) {
    const res = await api('/api/identity');
    const p = res.profile || {};
    bd.innerHTML = `
      <div class="csm-two">
        <div class="csm-card">
          <div class="csm-row"><strong>自动识别的身份</strong><button class="csm-btn" id="csm-id-refresh">重新识别</button></div>
          <div class="csm-kv" style="margin-top:10px">
            <div class="k">钉钉姓名</div><div>${esc(p.user_name || '未授权')}</div>
            <div class="k">组织</div><div>${esc(p.corp_name || '-')}</div>
            <div class="k">Git 用户名</div><div>${esc(p.git_name || '未检测到')}</div>
            <div class="k">Git 邮箱</div><div>${esc(p.git_email || '-')}</div>
            <div class="k">Jira 显示名</div><div>${esc(p.jira_display_name || '未配置')}</div>
            <div class="k">职位 / 部门</div><div>${esc([p.title, p.dept_name].filter(Boolean).join(' / ') || '未获取到，可点「重新识别」')}</div>
          </div>
        </div>
        <div class="csm-card">
          <strong>常用别名 / 群内称呼</strong>
          <div class="csm-muted" style="margin:4px 0 8px">逗号分隔。用于精准匹配「@我 / 我答应的事 / 我的提交」，所有统计均仅限本人。</div>
          ${(p.aliases || []).length ? `<div class="csm-chips" style="margin-bottom:10px">${(p.aliases || []).map(a => `<span class="csm-chip">${esc(a)}</span>`).join('')}</div>` : ''}
          <div class="csm-row">
            <input class="csm-input" id="csm-id-aliases" value="${esc((p.aliases || []).join(', '))}" style="flex:1">
            <button class="csm-btn primary" id="csm-id-save">保存别名</button>
          </div>
        </div>
      </div>`;
    bd.querySelector('#csm-id-refresh').onclick = async () => {
      await api('/api/identity?refresh=1');
      await renderIdentity(bd);
    };
    bd.querySelector('#csm-id-save').onclick = async () => {
      const aliases = bd.querySelector('#csm-id-aliases').value.split(/[,，]/).map(s => s.trim()).filter(Boolean);
      await api('/api/identity', { method: 'POST', body: { aliases } });
      await renderIdentity(bd);
    };
  }

  async function renderDiscover(bd, onApplied = null, embedded = false) {
    const csmProjects = bridge && bridge.getCsmProjects ? await bridge.getCsmProjects().catch(() => []) : [];
    const csmDirs = (csmProjects || []).map(p => p.dir || p.path || '').filter(Boolean);
    const rootRes = await api('/api/projects/discover/roots', { method: 'POST', body: { csm_project_dirs: csmDirs } });
    const roots = rootRes.roots || [];

    const missingClaude = getMissingAuth().claude;
    const inner = `
        <div class="csm-row"><strong>${embedded ? '选择扫描目录' : 'AI 自主探索本机项目（全程只读）'}</strong><button class="csm-btn" id="csm-disc-add-root">+ 添加扫描目录</button></div>
        <div id="csm-disc-roots" style="margin-top:8px;display:flex;flex-direction:column;gap:4px">
          ${roots.map(r => `<label class="csm-muted"><input type="checkbox" class="csm-root-chk" value="${esc(r.path)}" ${r.selected ? 'checked' : ''}> ${esc(r.path)} <span class="csm-badge">${esc(r.source)}</span></label>`).join('') || '<div class="csm-muted">未检测到默认工作目录，请点击右上角手动添加。</div>'}
        </div>
        <div class="csm-row" style="margin-top:10px;justify-content:flex-start">
          <label class="csm-muted"><input type="checkbox" id="csm-disc-ai" checked> 启用 AI 智能归类（本机有 claude CLI 时自动启用）</label>
          ${missingClaude ? '<button class="csm-btn" id="csm-disc-go-claude">去授权 Claude AI ↗</button>' : ''}
          <button class="csm-btn primary" id="csm-disc-run">开始探索</button>
        </div>`;
    bd.innerHTML = `${embedded ? `<div>${inner}</div>` : `<div class="csm-card">${inner}</div>`}<div id="csm-disc-results"></div>`;
    const goClaudeBtn = bd.querySelector('#csm-disc-go-claude');
    if (goClaudeBtn) goClaudeBtn.onclick = () => openTab('setup', { focusCard: 'claude' });

    bd.querySelector('#csm-disc-add-root').onclick = async () => {
      let picked = '';
      if (bridge && bridge.pickFolder) {
        const res = await bridge.pickFolder();
        picked = res && res.path ? res.path : '';
      } else {
        picked = prompt('输入要扫描的目录绝对路径：') || '';
      }
      if (!picked) return;
      const box = bd.querySelector('#csm-disc-roots');
      const lbl = document.createElement('label');
      lbl.className = 'csm-muted';
      lbl.innerHTML = `<input type="checkbox" class="csm-root-chk" value="${esc(picked)}" checked> ${esc(picked)} <span class="csm-badge">手动</span>`;
      box.appendChild(lbl);
    };

    const drawResults = res => {
      const box = bd.querySelector('#csm-disc-results');
      if (!res || !res.groups) { box.innerHTML = ''; return; }
      const groups = res.groups;
      box.innerHTML = `
        <div class="csm-card">
          <div class="csm-row">
            <div>
              <strong>探索完成：共 ${groups.length} 个项目组</strong>
              <span class="csm-badge ro" style="margin-left:6px">本机仓库类型：${esc(res.inferred_profile || '综合')}</span>
              <span class="csm-badge" style="margin-left:4px">${res.used_ai ? '已用 AI 归类' : '启发式规则'}</span>
            </div>
            <button class="csm-btn primary" id="csm-disc-apply">确认导入所选</button>
          </div>
          <div style="margin-top:10px;display:flex;flex-direction:column;gap:8px">
            ${groups.map((g, gi) => `
              <div style="border:1px solid var(--border);border-radius:8px;padding:8px 10px">
                <div class="csm-row"><strong>${esc(g.name)}</strong>${g.jira ? `<span class="csm-badge">${esc(g.jira)}</span>` : ''}</div>
                ${(g.repos || []).map((r, ri) => `
                  <div class="csm-repo-line">
                    <input type="checkbox" class="csm-pick-repo" data-gi="${gi}" data-ri="${ri}" ${!r.is_stale_or_backup && !r.already_added ? 'checked' : ''}>
                    <span class="csm-badge">${esc(r.type)}</span>
                    <strong>${esc(r.label)}</strong>
                    <span class="csm-muted">${esc(r.path)}</span>
                    <span class="csm-muted">${esc((r.reasons || []).join(' · '))}</span>
                    ${r.already_added ? '<span class="csm-badge ok">已添加</span>' : ''}
                    <button class="csm-btn" data-ign="${esc(r.path)}" style="margin-left:auto">忽略</button>
                  </div>`).join('')}
              </div>`).join('') || '<div class="csm-muted">未发现新的 Git 或工程目录。</div>'}
          </div>
        </div>`;

      const ignoredPaths = [];
      box.querySelectorAll('[data-ign]').forEach(btn => {
        btn.onclick = async () => {
          const ignPath = btn.dataset.ign;
          try {
            await api('/api/projects/discover/apply', { method: 'POST', body: { selected: [], ignored_paths: [ignPath] } });
            btn.closest('.csm-repo-line').remove();
          } catch (err) {
            alert(`忽略失败：${err.message}`);
          }
        };
      });
      box.querySelector('#csm-disc-apply').onclick = async () => {
        const pickedMap = new Map();
        box.querySelectorAll('.csm-pick-repo:checked').forEach(chk => {
          const g = groups[Number(chk.dataset.gi)];
          const r = g.repos[Number(chk.dataset.ri)];
          if (!pickedMap.has(g.name)) pickedMap.set(g.name, { name: g.name, jira: g.jira || '', aliases: g.aliases || [], repos: [] });
          pickedMap.get(g.name).repos.push(r);
        });
        await api('/api/projects/discover/apply', {
          method: 'POST',
          body: { selected: Array.from(pickedMap.values()), ignored_paths: [], inferred_profile: res.inferred_profile }
        });
        if (typeof onApplied === 'function') await onApplied();
        else await renderProjects(bd);
      };
    };

    if (lastScan) drawResults(lastScan);
    bd.querySelector('#csm-disc-run').onclick = async () => {
      const btn = bd.querySelector('#csm-disc-run');
      const useAi = bd.querySelector('#csm-disc-ai').checked;
      if (useAi && getMissingAuth().claude) {
        promptAuth('claude', '你勾选了「启用 AI 智能归类」，但当前未登录 Claude AI。你可以前往授权页面登录，或取消勾选后使用启发式规则探索。');
        return;
      }
      const selectedRoots = Array.from(bd.querySelectorAll('.csm-root-chk:checked')).map(x => x.value);
      btn.disabled = true;
      btn.textContent = '探索中…';
      try {
        lastScan = await api('/api/projects/discover/scan', {
          method: 'POST',
          body: { roots: selectedRoots, use_ai: useAi }
        });
        drawResults(lastScan);
      } finally {
        btn.disabled = false;
        btn.textContent = '开始探索';
      }
    };
  }

  let autolinkTried = false;
  async function renderProjects(bd) {
    projectsCache = await api('/api/projects');
    const projs = projectsCache.projects || [];
    bd.innerHTML = `
      <div class="csm-card">
        <div class="csm-row"><strong>新增项目</strong><span class="csm-muted">仅修改助手配置，删除项目或仓库绝不删除磁盘文件</span></div>
        <div class="csm-row" style="margin-top:8px;justify-content:flex-start">
          <button class="csm-btn" id="csm-autolink">⚡ 智能关联仓库</button>
          <span class="csm-muted" id="csm-autolink-msg">由 AI 结合目录名 / remote / Unity 产品名 / 提交记录，判断本机仓库属于哪个项目（只读扫描，拿不准的不关联）</span>
        </div>
        <div class="csm-row" style="margin-top:8px;justify-content:flex-start">
          <input class="csm-input" id="csm-new-name" placeholder="项目名称">
          <input class="csm-input" id="csm-new-jira" placeholder="Jira Key（可选）" style="width:120px">
          <input class="csm-input" id="csm-new-aliases" placeholder="别名（逗号分隔）" style="flex:1">
          <button class="csm-btn primary" id="csm-new-add">+ 新增项目</button>
        </div>
      </div>
      ${projs.map((p, pi) => `
        <div class="csm-card" data-pi="${pi}">
          <div class="csm-row">
            <div><strong>${esc(p.name)}</strong> ${p.jira ? `<span class="csm-badge">${esc(p.jira)}</span>` : '<span class="csm-muted">未填 Jira Key</span>'} <span class="csm-muted">${esc((p.aliases || []).join(', '))}</span></div>
            <div style="display:flex;gap:6px">
              <button class="csm-btn" data-edit-proj="${pi}">编辑</button>
              <button class="csm-btn" data-add-repo="${pi}">+ 添加仓库</button>
              <button class="csm-btn danger" data-del-proj="${esc(p.name)}">移除配置</button>
            </div>
          </div>
          <div class="csm-row" data-edit-row="${pi}" style="display:none;margin-top:8px;justify-content:flex-start">
            <input class="csm-input" data-edit-jira="${pi}" value="${esc(p.jira || '')}" placeholder="Jira Key（可留空）" aria-label="${esc(p.name)} 的 Jira Key" style="width:120px">
            <input class="csm-input" data-edit-aliases="${pi}" value="${esc((p.aliases || []).join(', '))}" placeholder="别名（逗号分隔）" aria-label="${esc(p.name)} 的别名" style="flex:1">
            <button class="csm-btn primary" data-edit-save="${pi}">保存</button>
            <button class="csm-btn" data-edit-cancel="${pi}">取消</button>
          </div>
          ${(p.repos || []).map((r, ri) => `
            <div class="csm-repo-line">
              <select class="csm-select" data-rtype="${pi}:${ri}">${REPO_TYPES.map(t => `<option value="${t.value}" ${r.type === t.value ? 'selected' : ''}>${t.label}</option>`).join('')}</select>
              <select class="csm-select" data-rlfs="${pi}:${ri}">${LFS_MODES.map(m => `<option value="${m.value}" ${r.lfs_mode === m.value ? 'selected' : ''}>${m.label}</option>`).join('')}</select>
              <label class="csm-muted"><input type="checkbox" data-rauto="${pi}:${ri}" ${r.allow_auto_merge ? 'checked' : ''}> 允许自动合并</label>
              <span class="csm-muted" style="flex:1">${esc(r.path)}</span>
              <input class="csm-input" data-rcwd="${pi}:${ri}" value="${esc(r.claude_cwd || '')}" placeholder="Claude 启动目录（留空=主仓库）" title="自主任务在这个目录启动 Claude，以加载挂在该目录下的项目 MCP；修改和提交仍只在任务 worktree 里" style="width:220px">
              <button class="csm-btn danger" data-del-repo="${pi}:${ri}">移除</button>
            </div>`).join('') || '<div class="csm-muted" style="margin-top:6px">暂未关联本地仓库</div>'}
        </div>`).join('')}`;

    const runAutolink = async (silent) => {
      const btn = bd.querySelector('#csm-autolink');
      const msg = bd.querySelector('#csm-autolink-msg');
      if (!btn) return;
      btn.disabled = true;
      msg.textContent = 'AI 正在分析仓库与项目的归属（可能需要几十秒）…';
      try {
        const csmProjects = bridge && bridge.getCsmProjects ? await bridge.getCsmProjects().catch(() => []) : [];
        const csmDirs = (csmProjects || []).map(p => p.dir || p.path || '').filter(Boolean);
        const res = await api('/api/projects/autolink', { method: 'POST', body: { csm_project_dirs: csmDirs } });
        const n = (res.linked || []).length;
        if (n) {
          await renderProjects(bd);
          const m2 = bd.querySelector('#csm-autolink-msg');
          if (m2) m2.textContent = `${res.used_ai ? 'AI' : '名称规则（未用上 AI）'}已关联 ${n} 个仓库：` + res.linked.map(x => `${x.project} ← ${String(x.path).split(/[\\/]/).pop()}${x.reason ? '（' + x.reason + '）' : ''}`).join('；');
        } else {
          msg.textContent = silent ? '未发现可自动关联的新仓库，可展开「探索本机项目」手动添加' : '没有发现新的可关联仓库（已关联、已忽略或疑似备份的目录会被跳过）';
          btn.disabled = false;
        }
      } catch (err) {
        msg.textContent = `智能关联失败：${err.message}`;
        btn.disabled = false;
      }
    };
    bd.querySelector('#csm-autolink').onclick = () => runAutolink(false);
    // 有项目还没关联仓库时，首次打开自动跑一次智能关联
    if (!autolinkTried && projs.some(p => !(p.repos || []).length)) {
      autolinkTried = true;
      runAutolink(true);
    }

    bd.querySelector('#csm-new-add').onclick = async () => {
      const name = bd.querySelector('#csm-new-name').value.trim();
      if (!name) return;
      const jira = bd.querySelector('#csm-new-jira').value.trim();
      const aliases = bd.querySelector('#csm-new-aliases').value.split(/[,，]/).map(s => s.trim()).filter(Boolean);
      await api('/api/projects', { method: 'POST', body: { name, jira, aliases: aliases.length ? aliases : [name.toLowerCase()], repos: [] } });
      await renderProjects(bd);
    };

    // Jira Key / 别名：建好之后（含探索、智能关联导入的项目）也能改，不影响已关联的仓库
    bd.querySelectorAll('[data-edit-proj]').forEach(btn => {
      const pi = btn.dataset.editProj;
      const p = projs[Number(pi)];
      const row = bd.querySelector(`[data-edit-row="${pi}"]`);
      const jiraEl = row.querySelector('[data-edit-jira]');
      const aliasEl = row.querySelector('[data-edit-aliases]');
      const saveBtn = row.querySelector('[data-edit-save]');
      const close = () => {
        row.style.display = 'none';
        jiraEl.value = p.jira || '';
        aliasEl.value = (p.aliases || []).join(', ');
      };
      const save = async () => {
        const jira = jiraEl.value.trim().toUpperCase();
        if (jira && !/^[A-Z][A-Z0-9_]*$/.test(jira)) {
          alert('Jira Key 只能包含字母、数字和下划线，并以字母开头（例如 ABC）。');
          jiraEl.focus();
          return;
        }
        const aliases = Array.from(new Set(aliasEl.value.split(/[,，]/).map(s => s.trim()).filter(Boolean)));
        saveBtn.disabled = true;
        try {
          await api(`/api/projects/${encodeURIComponent(p.name)}`, { method: 'PUT', body: { jira, aliases } });
          await renderProjects(bd);
        } catch (err) {
          saveBtn.disabled = false;
          alert(`保存失败：${err.message}`);
        }
      };
      btn.onclick = () => {
        if (row.style.display !== 'none') return close();
        row.style.display = '';
        jiraEl.focus();
      };
      saveBtn.onclick = save;
      row.querySelector('[data-edit-cancel]').onclick = close;
      [jiraEl, aliasEl].forEach(el => {
        el.onkeydown = e => {
          if (e.key === 'Enter') { e.preventDefault(); save(); }
          if (e.key === 'Escape') { e.stopPropagation(); close(); }
        };
      });
    });

    bd.querySelectorAll('[data-del-proj]').forEach(btn => {
      btn.onclick = async () => {
        if (!confirm(`确定从助手配置中移除「${btn.dataset.delProj}」？（不会删除磁盘文件）`)) return;
        await api(`/api/projects/${encodeURIComponent(btn.dataset.delProj)}`, { method: 'DELETE' });
        await renderProjects(bd);
      };
    });

    bd.querySelectorAll('[data-add-repo]').forEach(btn => {
      btn.onclick = async () => {
        const p = projs[Number(btn.dataset.addRepo)];
        let picked = '';
        if (bridge && bridge.pickFolder) {
          const r = await bridge.pickFolder();
          picked = r && r.path ? r.path : '';
        } else {
          picked = prompt('输入仓库本地路径：') || '';
        }
        if (!picked) return;
        const repos = [...(p.repos || []), { path: picked, type: 'code', lfs_mode: 'skip', allow_auto_merge: false }];
        await api(`/api/projects/${encodeURIComponent(p.name)}`, { method: 'PUT', body: { repos } });
        await renderProjects(bd);
      };
    });

    const saveRepoEdit = async (pi, ri, patch) => {
      const p = projs[pi];
      const nextRepos = (p.repos || []).map((r, i) => i === ri ? { ...r, ...patch } : r);
      try {
        await api(`/api/projects/${encodeURIComponent(p.name)}`, { method: 'PUT', body: { repos: nextRepos } });
        p.repos = nextRepos;
      } catch (err) {
        alert(`保存仓库设置失败：${err.message}`);
        await renderProjects(bd);
      }
    };
    bd.querySelectorAll('[data-rtype]').forEach(el => {
      el.onchange = () => { const [pi, ri] = el.dataset.rtype.split(':').map(Number); saveRepoEdit(pi, ri, { type: el.value }); };
    });
    bd.querySelectorAll('[data-rlfs]').forEach(el => {
      el.onchange = () => { const [pi, ri] = el.dataset.rlfs.split(':').map(Number); saveRepoEdit(pi, ri, { lfs_mode: el.value }); };
    });
    bd.querySelectorAll('[data-rauto]').forEach(el => {
      el.onchange = () => { const [pi, ri] = el.dataset.rauto.split(':').map(Number); saveRepoEdit(pi, ri, { allow_auto_merge: el.checked }); };
    });
    bd.querySelectorAll('[data-rcwd]').forEach(el => {
      el.onchange = () => { const [pi, ri] = el.dataset.rcwd.split(':').map(Number); saveRepoEdit(pi, ri, { claude_cwd: el.value.trim() }); };
    });
    bd.querySelectorAll('[data-del-repo]').forEach(btn => {
      btn.onclick = async () => {
        const [pi, ri] = btn.dataset.delRepo.split(':').map(Number);
        const p = projs[pi];
        const repos = (p.repos || []).filter((_, i) => i !== ri);
        await api(`/api/projects/${encodeURIComponent(p.name)}`, { method: 'PUT', body: { repos } });
        await renderProjects(bd);
      };
    });
  }

  function openWeeklyOverlay() {
    let ov = document.getElementById('csm-weekly-overlay');
    if (!ov) {
      ov = document.createElement('div');
      ov.id = 'csm-weekly-overlay';
      ov.className = 'csm-shell-overlay hidden';
      ov.innerHTML = `
        <div class="csm-weekly-modal" role="dialog" aria-label="周报总结">
          <div class="csm-shell-hd">
            <h3>周报总结</h3>
            <div style="display:flex;gap:8px;align-items:center">
              <button class="csm-btn" id="csm-weekly-close">✕ 关闭</button>
            </div>
          </div>
          <iframe class="csm-weekly-frame" id="csm-weekly-frame" title="周报总结" src="about:blank"></iframe>
        </div>`;
      document.body.appendChild(ov);
      const close = () => ov.classList.add('hidden');
      ov.querySelector('#csm-weekly-close').onclick = close;
      ov.onclick = e => { if (e.target === ov) close(); };
      document.addEventListener('keydown', e => {
        if (e.key === 'Escape' && !ov.classList.contains('hidden')) close();
      });
    }
    const frame = ov.querySelector('#csm-weekly-frame');
    if (frame) {
      let curPath = '';
      try { curPath = frame.contentWindow && frame.contentWindow.location ? frame.contentWindow.location.pathname : ''; } catch (_) { curPath = ''; }
      const attrSrc = frame.getAttribute('src') || '';
      if (!attrSrc || attrSrc === 'about:blank' || (curPath !== '/weekly' && curPath !== '/weekly.html')) {
        frame.src = '/weekly';
      }
    }
    ov.classList.remove('hidden');
  }

  function mountNavButtons() {
    // 兜底拦截任何遗留的 /weekly 链接，改为内置叠加窗口打开
    document.querySelectorAll('a[href="/weekly"]').forEach(a => {
      a.removeAttribute('target');
      const lbl = a.querySelector('.nav-lbl');
      if (lbl) lbl.textContent = '周报总结';
      a.onclick = e => { e.preventDefault(); openWeeklyOverlay(); };
    });
  }

  async function init() {
    injectStyles();
    mountNavButtons();
    const st = await refreshEnv();
    setInterval(refreshEnv, 60000);
    // 首次使用：钉钉未授权、Claude 未登录或工作画像未确认时弹出引导；都已就绪则保持安静
    const needOnboarding = st && (!st.dws_auth || !st.dws_auth.authenticated || (wpState && !wpState.confirmed_at));
    if (needOnboarding && !sessionStorage.getItem('csm_onboarding_shown')) {
      sessionStorage.setItem('csm_onboarding_shown', '1');
      if (st.cli && st.cli.python && st.cli.python.available === false) openTab('setup', { focusCard: 'python' });
      else openOnboarding();
    }
  }

  window.CSM_ASSISTANT_SHELL = { openTab, refreshEnv, promptAuth, getMissingAuth, openWeeklyOverlay, openOnboarding };
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init);
  else init();
})();
