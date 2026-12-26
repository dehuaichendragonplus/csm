// 收藏页：AI 自动收藏的列表、待确认、来源跳转与编辑。依赖 index.html 里的 $ / $$ / esc / api / post / toast / openModal / replaceModal / closeModal / loadData / talkHtml / shortTime
(() => {
  "use strict";
  let F = null;            // /api/favorites 的返回
  let rev = "";
  let scope = localStorage.getItem("fav_scope") || "all";   // all | pending | global | archived | rejected | p:<项目>
  let layout = localStorage.getItem("fav_layout") || "grid"; // grid | list
  let type = "";
  let query = "";
  let asking = "";         // 正在选移除原因的收藏 id
  let calStep = false;     // 首次进来有待确认时，自动切过去一次

  const ICONS = {
    all: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="3" width="7" height="7" rx="1"/><rect x="14" y="3" width="7" height="7" rx="1"/><rect x="3" y="14" width="7" height="7" rx="1"/><rect x="14" y="14" width="7" height="7" rx="1"/></svg>`,
    notice: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M6 8a6 6 0 0 1 12 0c0 7 3 9 3 9H3s3-2 3-9"/><path d="M10.3 21a1.94 1.94 0 0 0 3.4 0"/></svg>`,
    doc: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><polyline points="14 2 14 8 20 8"/><line x1="8" y1="13" x2="16" y2="13"/><line x1="8" y1="17" x2="13" y2="17"/></svg>`,
    link: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M10 13a5 5 0 0 0 7.54.54l3-3a5 5 0 0 0-7.07-7.07l-1.72 1.71"/><path d="M14 11a5 5 0 0 0-7.54-.54l-3 3a5 5 0 0 0 7.07 7.07l1.71-1.71"/></svg>`,
    message: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"/></svg>`,
    search: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><circle cx="11" cy="11" r="8"/><line x1="21" y1="21" x2="16.65" y2="16.65"/></svg>`,
    plus: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><line x1="12" y1="5" x2="12" y2="19"/><line x1="5" y1="12" x2="19" y2="12"/></svg>`,
    grid: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="3" width="7" height="7" rx="1"/><rect x="14" y="3" width="7" height="7" rx="1"/><rect x="3" y="14" width="7" height="7" rx="1"/><rect x="14" y="14" width="7" height="7" rx="1"/></svg>`,
    list: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><line x1="8" y1="6" x2="21" y2="6"/><line x1="8" y1="12" x2="21" y2="12"/><line x1="8" y1="18" x2="21" y2="18"/><line x1="3" y1="6" x2="3.01" y2="6"/><line x1="3" y1="12" x2="3.01" y2="12"/><line x1="3" y1="18" x2="3.01" y2="18"/></svg>`,
    arrowUpRight: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><line x1="7" y1="17" x2="17" y2="7"/><polyline points="7 7 17 7 17 17"/></svg>`,
    archive: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><polyline points="21 8 21 21 3 21 3 8"/><rect x="1" y="3" width="22" height="5" rx="1"/><line x1="10" y1="12" x2="14" y2="12"/></svg>`,
    restore: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><polyline points="1 4 1 10 7 10"/><path d="M3.51 15a9 9 0 1 0 2.13-9.36L1 10"/></svg>`,
    trash: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><polyline points="3 6 5 6 21 6"/><path d="M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6"/><path d="M10 11v6"/><path d="M14 11v6"/><path d="M9 6V4a1 1 0 0 1 1-1h4a1 1 0 0 1 1 1v2"/></svg>`,
    paperclip: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M21.44 11.05l-9.19 9.19a6 6 0 0 1-8.49-8.49l9.19-9.19a4 4 0 0 1 5.66 5.66l-9.2 9.19a2 2 0 0 1-2.83-2.83l8.49-8.48"/></svg>`,
    refresh: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><polyline points="23 4 23 10 17 10"/><polyline points="1 20 1 14 7 14"/><path d="M3.51 9a9 9 0 0 1 14.85-3.36L23 10M1 14l4.64 4.36A9 9 0 0 0 20.49 15"/></svg>`,
    power: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M18.36 6.64a9 9 0 1 1-12.73 0"/><line x1="12" y1="2" x2="12" y2="12"/></svg>`,
    bookmark: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M19 21l-7-5-7 5V5a2 2 0 0 1 2-2h10a2 2 0 0 1 2 2z"/></svg>`,
    alert: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"/><line x1="12" y1="8" x2="12" y2="12"/><line x1="12" y1="16" x2="12.01" y2="16"/></svg>`,
    info: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"/><line x1="12" y1="16" x2="12" y2="12"/><line x1="12" y1="8" x2="12.01" y2="8"/></svg>`,
    check: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="20 6 9 17 4 12"/></svg>`,
    edit: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M11 4H4a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2v-7"/><path d="M18.5 2.5a2.121 2.121 0 0 1 3 3L12 15l-4 1 1-4 9.5-9.5z"/></svg>`
  };

  const TYPES = { notice: ["提醒", "notice"], doc: ["文档", "doc"], link: ["链接", "link"], message: ["聊天", "message"] };
  const RELATION = { direct: "直接发给你的", all: "全员通知", joined: "你参与了讨论", role: "你负责的范围", weak: "关联是推测的" };
  const bridge = () => window.assistantBridge && window.assistantBridge.addBookmark ? window.assistantBridge : null;
  const today = () => { const d = new Date(); return new Date(d - d.getTimezoneOffset() * 60000).toISOString().slice(0, 10); };

  async function load() {
    try {
      F = await api("/api/favorites");
    } catch (e) {
      if (!F) $("#view-favorites").innerHTML = `<div class="panel"><div class="empty">收藏加载失败：${esc(e.message)} <button class="btn sm" onclick="loadFavorites()">重试</button></div></div>`;
      return;
    }
    if (!calStep) {
      calStep = true;
      if (!F.calibrated && F.items.some(i => i.status === "pending")) scope = "pending";
    }
    render();
  }

  // 每次主数据刷新后调用：更新角标，列表有变化才重新拉
  function sync() {
    const b = (D && D.favorites) || {};
    const nb = $("#nb-favorites");
    nb.hidden = !b.pending;
    nb.textContent = b.pending || 0;
    nb.className = "nav-badge" + (b.pending ? " amber" : "");
    if (CUR_VIEW === "favorites" && b.rev !== rev) { rev = b.rev; load(); }
  }

  async function act(body, quiet) {
    let r;
    try { r = await post("/api/favorites", body); } catch (e) { r = { ok: false, msg: e.message }; }
    if (!quiet || !r.ok) toast(r.msg || (r.ok ? "已更新" : "操作失败"));
    if (F && CUR_VIEW === "favorites") await load();
    return r.ok;
  }

  const inScope = i => scope === "pending" ? i.status === "pending"
    : scope === "archived" ? i.status === "archived"
    : i.status === "active" && (scope === "all" || (scope === "global" ? !i.project : i.project === scope.slice(2)));

  function visible() {
    const q = query.trim().toLowerCase();
    return F.items.filter(i => inScope(i) && (!type || i.type === type) && (!q ||
      [i.title, i.summary, i.project, i.snapshot, i.source.chat, i.source.sender, ...i.links.map(l => l.title + " " + l.url), ...i.files.map(f => f.name)]
        .join("\n").toLowerCase().includes(q)));
  }

  function heroHtml() {
    const s = F.status || {};
    const activeCount = F.items.filter(i => i.status === "active").length;
    const pendingCount = F.items.filter(i => i.status === "pending").length;
    const cost = Number(F.cost_today || 0).toFixed(2);
    let pillCls = "";
    let pillText = "自动收藏已关闭";
    if (F.broken) { pillCls = "warn"; pillText = "状态异常"; }
    else if (F.enabled) {
      if (s.state === "running") { pillCls = "running"; pillText = s.pending ? `分析中 · 剩 ${s.pending} 条` : "正在分析"; }
      else if (s.state === "error" || s.state === "need_profile") { pillCls = "warn"; pillText = "需要处理"; }
      else { pillCls = "on"; pillText = "自动收藏运行中"; }
    }
    const lastRun = F.enabled && s.at ? `上次分析 <span class="mono">${shortTime(s.at)}</span>` : "";
    const metaParts = [
      `<span class="fav-hero-stat"><span>已收藏</span><b>${activeCount}</b></span>`,
      pendingCount ? `<span class="fav-hero-stat hot"><span>待确认</span><b>${pendingCount}</b></span>` : "",
      F.enabled ? `<span class="fav-hero-stat"><span>今日用量</span><b>$${cost}</b></span>` : "",
      lastRun ? `<span>${lastRun}${s.msg && s.state === "ok" ? ` · ${esc(s.msg)}` : ""}</span>` : ""
    ].filter(Boolean).join(`<span class="sep"></span>`);

    const aiActs = F.enabled
      ? `${s.state === "running" ? "" : `<button class="btn" onclick="favAct({op:'run'})" title="立即分析最近聊天">${ICONS.refresh}立即分析</button>`}
         <button class="btn ghost" onclick="favAct({op:'disable'})" title="暂停 AI 自动收藏">${ICONS.power}关闭自动</button>`
      : `<button class="btn" onclick="favAct({op:'enable'})">${ICONS.power}开启自动收藏</button>`;

    return `<div class="fav-hero-main">
        <div class="fav-hero-title-row">
          <h1 class="fav-hero-title">智能收藏</h1>
          <span class="fav-ai-pill ${pillCls}"><span class="dot"></span>${esc(pillText)}</span>
        </div>
        <div class="fav-hero-meta">${metaParts}</div>
      </div>
      <div class="fav-hero-acts">
        ${aiActs}
        <button class="btn primary" onclick="openFavAdd()">${ICONS.plus}添加收藏</button>
      </div>`;
  }

  function statusHtml() {
    const s = F.status || {};
    if (F.broken) return `<div class="panel alert"><div class="panel-bd fav-status"><span class="fav-status-ico">${ICONS.alert}</span><span class="grow">${esc(F.broken)}</span></div></div>`;
    if (!F.enabled) return `<div class="panel accent"><div class="panel-bd fav-status">
      <span class="fav-status-ico">${ICONS.info}</span>
      <span class="grow"><strong style="color:var(--ink)">AI 自动收藏未开启</strong><br>开启后会分析钉钉聊天，把与你有关、以后还会用到的规定、文档、链接和结论收进来。首次会回看最近 7 天，结果先放进「待确认」由你定标准。聊天内容会发给你已登录的 Claude 分析。</span>
      <button class="btn primary" onclick="favAct({op:'enable'})">开启</button></div></div>`;
    const wait = F.items.filter(i => i.status === "pending").length;
    if (s.state === "error" || s.state === "need_profile") return `<div class="panel warn"><div class="panel-bd fav-status"><span class="fav-status-ico">${ICONS.alert}</span><span class="grow">${esc(s.msg)}</span><button class="btn sm" onclick="favAct({op:'run'})">重试</button></div></div>`;
    if (!F.calibrated && s.state === "ok" && wait) return `<div class="panel accent"><div class="panel-bd fav-status">
      <span class="fav-status-ico">${ICONS.info}</span>
      <span class="grow"><strong style="color:var(--ink)">先帮我校准一次</strong><br>最近 7 天挑出的内容都在「待确认」里，请逐条选收藏或移除。处理完之后，符合标准的才会自动收藏。</span></div></div>`;
    return "";
  }

  function scopesHtml() {
    const n = f => F.items.filter(f).length;
    const isAct = i => i.status === "active";
    const btn = (key, name, count, hot) => `<button class="fav-scope ${scope === key ? "active" : ""}" data-scope="${esc(key)}"><span>${esc(name)}</span><span class="n ${hot && count ? "hot" : ""}">${count}</span></button>`;
    const projs = [...new Set(F.items.filter(i => isAct(i) && i.project).map(i => i.project))].sort();
    const groups = [
      btn("all", "全部", n(isAct)),
      btn("pending", "待确认", n(i => i.status === "pending"), true),
      btn("global", "通用", n(i => isAct(i) && !i.project)),
      ...projs.map(p => btn("p:" + p, p, n(i => isAct(i) && i.project === p)))
    ].join("");
    const others = [
      btn("archived", "已归档", n(i => i.status === "archived")),
      btn("rejected", "未收藏", F.rejected.length)
    ].join("");
    return `${groups}<span class="fav-scope-sep"></span>${others}`;
  }

  function linksHtml(i, max = 99) {
    const list = i.links.map(l => `<a class="fav-link-pill" href="${esc(l.url)}" target="_blank" rel="noopener noreferrer" title="${esc(l.url)}">${ICONS.link}<span>${esc(l.title || l.url.replace(/^https?:\/\//, "").slice(0, 48))}</span></a>`)
      .concat(i.files.map(f => `<span class="fav-link-pill fav-file-pill">${ICONS.paperclip}<span>${esc(f.name)}</span></span>`));
    if (!list.length) return "";
    return `<div class="fav-links">${list.slice(0, max).join("")}${list.length > max ? `<span class="row-meta">+${list.length - max} 项</span>` : ""}</div>`;
  }

  function askBarHtml(id) {
    return `<div class="fav-ask-bar"><span>为什么不要？</span>${Object.entries(F.reasons).map(([k, v]) => `<button class="btn sm" data-op="remove" data-reason="${k}" data-id="${id}">${esc(v)}</button>`).join("")}<button class="btn sm ghost" data-op="ask-cancel" data-id="${id}">取消</button></div>`;
  }

  function srcHtml(i) {
    const src = i.source;
    if (src.conversation_id) {
      return `<button class="fav-src" data-op="open" data-id="${i.id}" title="在钉钉中定位到这条消息">${ICONS.arrowUpRight}<span>${esc(src.sender)} · ${src.kind === "all-direct" ? "单聊" : esc(src.chat)}</span></button>`;
    }
    return `<span class="fav-src" style="cursor:default">手动添加</span>`;
  }

  function cardHtml(i) {
    const [name, cls] = TYPES[i.type] || TYPES.message;
    const overdue = i.due && i.due < today();
    const isAsking = asking === i.id;
    const cardCls = `fav-card is-${cls} ${i.status === "pending" ? "is-pending" : ""} ${isAsking ? "is-asking" : ""}`;
    const quick = i.status === "archived"
      ? `<button class="fav-icon-btn" data-op="detail" data-id="${i.id}" title="编辑详情">${ICONS.edit}</button>
         <button class="fav-icon-btn" data-op="restore" data-id="${i.id}" title="恢复到收藏">${ICONS.restore}</button>
         <button class="fav-icon-btn danger" data-op="ask" data-id="${i.id}" title="移除">${ICONS.trash}</button>`
      : `<button class="fav-icon-btn" data-op="detail" data-id="${i.id}" title="查看与编辑详情">${ICONS.edit}</button>
         ${i.status === "active" ? `<button class="fav-icon-btn" data-op="archive" data-id="${i.id}" title="归档">${ICONS.archive}</button>` : ""}
         <button class="fav-icon-btn danger" data-op="ask" data-id="${i.id}" title="${i.status === "pending" ? "不要这条" : "移除"}">${ICONS.trash}</button>`;

    const pendingBar = i.status === "pending" && !isAsking
      ? `<div class="fav-pending-acts"><button class="btn sm subtle-danger" data-op="ask" data-id="${i.id}">不要</button><button class="btn sm primary" data-op="accept" data-id="${i.id}">${ICONS.check}收藏</button></div>`
      : "";

    return `<article class="${cardCls}">
      <div class="fav-card-top">
        <div class="fav-card-badges">
          <span class="fav-type-chip ${cls}">${ICONS[cls] || ICONS.message}${name}</span>
          ${i.project ? `<span class="tag">${esc(i.project)}</span>` : ""}
          ${i.due ? `<span class="tag ${overdue ? "red" : "amber"}">${esc(i.due.slice(5))}${overdue ? " 已过" : " 到期"}</span>` : ""}
          ${i.has_update ? `<span class="tag accent">有新版本</span>` : ""}
        </div>
        <div class="fav-card-quick">${quick}</div>
      </div>
      <div class="fav-card-body" data-op="detail" data-id="${i.id}">
        <h3 class="fav-card-title">${esc(i.title)}</h3>
        ${i.summary ? `<div class="fav-card-desc">${esc(i.summary)}</div>` : ""}
      </div>
      ${linksHtml(i, 3)}
      ${i.status === "pending" && i.doubt ? `<div class="fav-card-doubt">${esc(i.doubt)}</div>` : ""}
      ${isAsking ? askBarHtml(i.id) : pendingBar}
      <div class="fav-card-foot">
        ${srcHtml(i)}
        <span class="fav-time mono">${shortTime(i.source.when)}</span>
      </div>
    </article>`;
  }

  function listRowHtml(i) {
    const [name, cls] = TYPES[i.type] || TYPES.message;
    const overdue = i.due && i.due < today();
    const isAsking = asking === i.id;
    const more = i.status === "pending"
      ? [`<button class="btn sm subtle-danger" onclick="favListOp('ask','${esc(i.id)}')">不要</button>`]
      : i.status === "archived"
      ? [
          `<button class="btn sm" onclick="favListOp('restore','${esc(i.id)}')">恢复</button>`,
          `<button class="btn sm subtle-danger" onclick="favListOp('ask','${esc(i.id)}')">移除</button>`,
        ]
      : [
          `<button class="btn sm" onclick="favListOp('archive','${esc(i.id)}')">归档</button>`,
          `<button class="btn sm subtle-danger" onclick="favListOp('ask','${esc(i.id)}')">移除</button>`,
        ];
    const main = i.status === "pending"
      ? `<button class="btn sm primary" onclick="favListOp('accept','${esc(i.id)}')">收藏</button>`
      : "";
    const acts = isAsking ? askBarHtml(i.id)
      : `${main}${moreIf("fav:" + i.id, i.title, more)}`;

    return `<div class="fav-list-row is-${cls} ${i.status === "pending" ? "is-pending" : ""} ${isAsking ? "is-asking" : ""}">
      <div class="row-main open-detail" role="button" tabindex="0" title="点击或按 Enter 查看详情" data-op="detail" data-id="${i.id}" onkeydown="openOnEnter(event)">
        <div class="row-title">
          <span class="fav-type-chip ${cls}">${ICONS[cls] || ICONS.message}${name}</span>
          <span>${esc(i.title)}</span>
          ${i.project ? `<span class="tag">${esc(i.project)}</span>` : ""}
          ${i.due ? `<span class="tag ${overdue ? "red" : "amber"}">${esc(i.due.slice(5))}${overdue ? " 已过" : " 到期"}</span>` : ""}
          ${i.has_update ? `<span class="tag accent">有新版本</span>` : ""}
        </div>
        ${i.summary ? `<div class="row-desc">${esc(i.summary)}</div>` : ""}
        ${linksHtml(i, 3)}
        ${i.status === "pending" && i.doubt ? `<div class="row-meta" style="color:var(--amber)">${esc(i.doubt)}</div>` : ""}
        <div class="row-meta">${srcHtml(i)}<span class="mono">${shortTime(i.source.when)}</span></div>
      </div>
      <div class="row-acts">${acts}</div>
    </div>`;
  }

  function rejCardHtml(r) {
    return `<article class="fav-card is-rejected">
      <div class="fav-card-top">
        <div class="fav-card-badges"><span class="fav-type-chip">未收藏</span></div>
        ${r.can ? `<div class="fav-card-quick"><button class="fav-icon-btn" data-op="detail" data-id="${r.id}" title="详情">${ICONS.edit}</button></div>` : ""}
      </div>
      <div class="fav-card-body" ${r.can ? `data-op="detail" data-id="${r.id}"` : ""}>
        <h3 class="fav-card-title">${esc(r.title)}</h3>
        <div class="fav-card-desc">${esc(r.why)}</div>
      </div>
      ${r.can ? `<div class="fav-pending-acts"><button class="btn sm" data-op="restore" data-id="${r.id}">${ICONS.restore}还是要收藏</button></div>` : ""}
      <div class="fav-card-foot">
        <span class="fav-src" style="cursor:default">${esc(r.sender || "")}${r.chat ? ` · ${esc(r.chat)}` : ""}</span>
        <span class="fav-time mono">${shortTime(r.when)}</span>
      </div>
    </article>`;
  }

  function rejRowHtml(r) {
    return `<div class="fav-list-row is-rejected">
      <div class="row-main ${r.can ? "open-detail" : ""}" ${r.can ? `role="button" tabindex="0" title="点击或按 Enter 查看详情" data-op="detail" data-id="${r.id}" onkeydown="openOnEnter(event)"` : ""}>
        <div class="row-title"><span class="fav-type-chip">未收藏</span><span>${esc(r.title)}</span></div>
        <div class="row-desc">${esc(r.why)}</div>
        <div class="row-meta"><span>${esc(r.sender || "")}${r.chat ? ` · ${esc(r.chat)}` : ""}</span><span class="mono">${shortTime(r.when)}</span></div>
      </div>
      <div class="row-acts">${r.can ? `<button class="btn sm" onclick="favListOp('restore','${esc(r.id)}')">还是要收藏</button>` : ""}</div>
    </div>`;
  }

  function emptyText() {
    if (query || type) return "没有符合条件的收藏，可以尝试切换类型或清空搜索词";
    if (scope === "pending") return "没有需要确认的内容";
    if (scope === "archived") return "没有归档的收藏";
    if (scope === "rejected") return "这里会列出 AI 看过但没有收藏的内容和理由，保留 14 天";
    return F.enabled ? (F.status.state === "running" ? "正在分析最近的聊天…" : "还没有收藏。也可以在任意消息的详情里点「加入收藏」") : "还没有收藏，点击右上角「添加收藏」手动记录";
  }

  function renderList() {
    const q = query.trim().toLowerCase();
    const isRej = scope === "rejected";
    const rows = isRej ? F.rejected.filter(r => !q || (r.title + r.why + r.sender + r.chat).toLowerCase().includes(q)) : visible();
    const clearBtn = $("#favClear");
    if (clearBtn) clearBtn.hidden = !query;
    const countEl = $("#favResultCount");
    if (countEl) {
      const hint = (q || type) ? `筛选出 ${rows.length} 条` : `共 ${rows.length} 条`;
      countEl.innerHTML = `<span>${hint}</span>${(q || type) ? `<button class="btn sm ghost" id="favResetFilter">清空筛选</button>` : ""}`;
      const rf = $("#favResetFilter");
      if (rf) rf.onclick = () => {
        query = ""; type = "";
        $("#favQ").value = "";
        $$("#favType button").forEach(x => x.classList.toggle("active", x.dataset.type === ""));
        renderList();
      };
    }
    const listEl = $("#favList");
    if (!rows.length) {
      listEl.className = "";
      listEl.innerHTML = `<div class="fav-empty">${ICONS.bookmark}<div>${emptyText()}</div></div>`;
      return;
    }
    if (layout === "list") {
      listEl.className = "fav-list-wrap";
      listEl.innerHTML = rows.map(isRej ? rejRowHtml : listRowHtml).join("");
    } else {
      listEl.className = "fav-grid";
      listEl.innerHTML = rows.map(isRej ? rejCardHtml : cardHtml).join("");
    }
  }

  function render() {
    if (scope.startsWith("p:") && !F.items.some(i => i.status === "active" && "p:" + i.project === scope)) scope = "all";
    const root = $("#view-favorites");
    if (!$("#favList")) {          // 工具栏只建一次，刷新时不打断正在输入的搜索
      root.innerHTML = `<div class="fav-shell">
        <div class="fav-hero" id="favHero"></div>
        <div id="favStatus"></div>
        <div class="fav-controls">
          <div class="fav-scopes" id="favSide"></div>
          <div class="fav-toolbar">
            <div class="fav-type-seg" id="favType">
              <button class="${!type ? "active" : ""}" data-type="">${ICONS.all}全部</button>
              ${Object.entries(TYPES).map(([k, v]) => `<button class="${type === k ? "active" : ""}" data-type="${k}">${ICONS[k] || ""}${v[0]}</button>`).join("")}
            </div>
            <div class="fav-search-wrap">
              ${ICONS.search}
              <input class="input" id="favQ" placeholder="搜索标题、摘要、发送人、链接…" aria-label="搜索收藏">
              <button class="fav-search-clear" id="favClear" type="button" title="清空搜索" hidden>×</button>
            </div>
            <div class="fav-view-toggle" id="favLayout" role="group" aria-label="切换视图">
              <button class="${layout === "grid" ? "active" : ""}" data-layout="grid" title="卡片视图">${ICONS.grid}</button>
              <button class="${layout === "list" ? "active" : ""}" data-layout="list" title="列表视图">${ICONS.list}</button>
            </div>
          </div>
        </div>
        <div class="fav-result-bar" id="favResultCount"></div>
        <div id="favList"></div>
      </div>`;
      $("#favQ").oninput = e => { query = e.target.value; renderList(); };
      $("#favClear").onclick = () => { query = ""; $("#favQ").value = ""; $("#favQ").focus(); renderList(); };
      $("#favType").onclick = e => {
        const b = e.target.closest("button");
        if (!b) return;
        type = b.dataset.type;
        $$("#favType button").forEach(x => x.classList.toggle("active", x === b));
        renderList();
      };
      $("#favLayout").onclick = e => {
        const b = e.target.closest("button");
        if (!b) return;
        layout = b.dataset.layout;
        localStorage.setItem("fav_layout", layout);
        $$("#favLayout button").forEach(x => x.classList.toggle("active", x === b));
        renderList();
      };
      $("#favSide").onclick = e => {
        const b = e.target.closest("button");
        if (!b) return;
        scope = b.dataset.scope;
        localStorage.setItem("fav_scope", scope);
        asking = "";
        render();
      };
      $("#favList").onclick = onListClick;
    }
    $("#favHero").innerHTML = heroHtml();
    $("#favStatus").innerHTML = statusHtml();
    $("#favStatus").hidden = !$("#favStatus").innerHTML;
    $("#favSide").innerHTML = scopesHtml();
    renderList();
  }

  function onListClick(e) {
    if (e.target.closest("a")) return; // 点击外部链接不触发卡片详情
    const b = e.target.closest("[data-op]");
    if (!b) return;
    const { op, id, reason } = b.dataset;
    if (op === "ask" || op === "ask-cancel") { asking = op === "ask" ? id : ""; return renderList(); }
    if (op === "detail") return detail(id);
    asking = "";
    act({ op, id, reason });
  }

  let seq = 0;
  async function detail(id) {
    const n = ++seq;
    openModal("收藏详情", `<div class="empty" id="favLoading${n}">正在加载…</div>`, "", "wide");
    let r;
    try { r = await api(`/api/favorites/detail?id=${encodeURIComponent(id)}`); } catch (e) { r = { ok: false, msg: e.message }; }
    const holder = $(`#favLoading${n}`);
    if (!holder) return;
    if (!r.ok) { holder.textContent = "加载失败：" + (r.msg || "未知错误"); return; }
    const i = r.item, src = i.source;
    const line = (label, html) => html ? `<div class="field"><label>${label}</label><div style="font-size:12.5px;line-height:1.6">${html}</div></div>` : "";
    const opts = ["", ...new Set([...(F ? F.projects : []), i.project].filter(Boolean))].map(p => `<option value="${esc(p)}" ${p === i.project ? "selected" : ""}>${esc(p || "通用")}</option>`).join("");
    const body = `
      <div class="field"><label for="favT">标题</label><input class="input" id="favT" maxlength="80" value="${esc(i.title)}"></div>
      <div class="field"><label for="favS">摘要</label><textarea class="textarea" id="favS" rows="2" maxlength="300">${esc(i.summary)}</textarea></div>
      <div class="form-row"><div class="field"><label for="favP">归类</label><select class="select" id="favP">${opts}</select></div>
        <div class="field"><label for="favD">到期日（可选）</label><input class="input" type="date" id="favD" value="${esc(i.due)}"></div></div>
      ${line("链接与文件", linksHtml(i))}
      ${line("为什么收藏", [RELATION[i.origin === "ai" ? i.relation : ""], i.evidence && `依据「${esc(i.evidence)}」`, i.reuse && `用途：${esc(i.reuse)}`].filter(Boolean).join("；"))}
      ${i.versions.length ? line("历史版本", i.versions.slice().reverse().map(v => `<div class="row-meta">${shortTime(v.when)}</div>${linksHtml({ links: v.links, files: v.files })}`).join("")) : ""}
      ${src.conversation_id ? `<div class="field"><label>来源消息与前后对话</label><div class="talk">${talkHtml(r, src.conversation_id, 3)}</div></div>` : ""}`;
    const dropped = i.status === "removed" || i.status === "rejected";      // 没收藏的只能看和捞回，不能编辑
    const pending = i.status === "pending";
    const canMark = !dropped && bridge() && i.links.length && !i.bookmarked;
    const item = (op, label, tip) => `<button class="btn" title="${tip}" onclick="favDetailOp('${op}')">${label}</button>`;
    const foot = detailFoot(src.conversation_id ? `<button class="btn" id="favGo" title="在钉钉中定位到这条消息">在钉钉中定位</button>` : "", [
      canMark && item("mark", "转入收藏文档", "加到 CSM 的收藏文档"),
      !dropped && item("remind", "提醒我", "到时间提醒我看这条"),
      src.conversation_id && item("copy", "复制原文片段", "钉钉里定位不到时，用这段文字搜索")],
      dropped ? `<button class="btn primary" id="favTake">还是要收藏</button>`
        : `<button class="btn ${pending ? "" : "primary"}" id="favSave">保存</button>${pending ? `<button class="btn primary" id="favTake">收藏</button>` : ""}`);
    replaceModal("收藏详情", body, foot, "wide");
    if (dropped) ["#favT", "#favS", "#favP", "#favD"].forEach(sel => { $(sel).disabled = true; });
    const form = () => ({ title: $("#favT").value, summary: $("#favS").value, project: $("#favP").value, due: $("#favD").value });
    const before = JSON.stringify(form());
    const on = (sel, fn) => { const el = $(sel); if (el) el.onclick = fn; };
    on("#favGo", () => act({ op: "open", id }));
    const copy = async () => {
      const text = (i.evidence || i.snapshot).split("\n")[0].slice(0, 40);
      try { await navigator.clipboard.writeText(text); toast("已复制，可在钉钉里搜索"); } catch (_) { toast("复制失败，请手动选中：" + text); }
    };
    window.favDetailOp = op => ({ copy, mark: () => mark(i), remind: () => remind(i) })[op]();
    on("#favSave", async () => {
      if (await act({ op: "edit", id, ...form() })) closeModal();
    });
    on("#favTake", async () => {
      if (!dropped && JSON.stringify(form()) !== before && !await act({ op: "edit", id, ...form() }, true)) return;      // 改过标题归类的先存下来
      if (await act({ op: dropped ? "restore" : "accept", id })) closeModal();
    });
  }

  function remind(i) {
    const day = i.due && i.due >= today() ? i.due : "";
    openModal("到时提醒我", `<div class="field"><label>提醒内容</label><div>${esc(i.title)}</div></div>
      <div class="form-row"><div class="field"><label for="favRd">日期</label><input class="input" type="date" id="favRd" min="${today()}" value="${esc(day)}"></div>
      <div class="field"><label for="favRt">时间</label><input class="input" type="time" id="favRt" value="10:00"></div></div>`,
      `<button class="btn primary" id="favRok">创建提醒</button>`, "narrow");
    $("#favRok").onclick = async () => {
      if (!$("#favRd").value || !$("#favRt").value) return toast("请选择日期和时间");
      if (await act({ op: "remind", id: i.id, due_at: `${$("#favRd").value} ${$("#favRt").value}` })) { closeModal(); loadData(); }
    };
  }

  async function mark(i) {
    const r = await bridge().addBookmark({ project: i.project, description: i.summary, links: i.links.map(l => ({ title: l.title || i.title, url: l.url })) })
      .catch(e => ({ ok: false, error: e.message }));
    if (!r.ok) return toast("转入失败：" + (r.error || "未知错误"));
    await act({ op: "bookmarked", id: i.id }, true);
    i.bookmarked = true;
    toast(r.added ? `已转入 CSM 收藏文档（${r.scope}）` : "CSM 收藏文档里已经有了");
  }

  window.openFavAdd = () => {
    const opts = ["", ...((F && F.projects) || [])].map(p => `<option value="${esc(p)}">${esc(p || "通用")}</option>`).join("");
    openModal("添加收藏", `<div class="field"><label for="faT">标题</label><input class="input" id="faT" maxlength="80"></div>
      <div class="field"><label for="faU">链接（可选）</label><input class="input" id="faU" placeholder="https://"></div>
      <div class="field"><label for="faS">说明（可选）</label><textarea class="textarea" id="faS" rows="3" maxlength="300"></textarea></div>
      <div class="field"><label for="faP">归类</label><select class="select" id="faP">${opts}</select></div>`,
      `<button class="btn primary" id="faOk">添加</button>`, "narrow");
    $("#faOk").onclick = async () => {
      if (await act({ op: "add", title: $("#faT").value, url: $("#faU").value, summary: $("#faS").value, project: $("#faP").value })) closeModal();
    };
  };
  window.favAddMessage = async btn => {
    btn.disabled = true;
    if (await act({ op: "add_message", mid: btn.dataset.mid })) btn.textContent = "★ 已收藏";
    else btn.disabled = false;
  };
  window.favListOp = (op, id) => {
    if (op === "ask" || op === "ask-cancel") { asking = op === "ask" ? id : ""; return renderList(); }
    if (op === "detail") return detail(id);
    asking = "";
    act({ op, id });
  };
  window.favAct = act;
  window.loadFavorites = load;
  window.syncFavorites = sync;
  if (CUR_VIEW === "favorites") load();
  if (D) sync();
})();
