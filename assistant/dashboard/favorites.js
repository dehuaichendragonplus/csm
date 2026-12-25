// 收藏页：AI 自动收藏的列表、待确认、来源跳转与编辑。依赖 index.html 里的 $ / esc / api / post / toast / openModal / talkHtml / shortTime
(() => {
  "use strict";
  let F = null;            // /api/favorites 的返回
  let rev = "";
  let scope = localStorage.getItem("fav_scope") || "all";   // all | pending | global | archived | rejected | p:<项目>
  let type = "";
  let query = "";
  let asking = "";         // 正在选移除原因的收藏 id
  let calStep = false;     // 首次进来有待确认时，自动切过去一次

  const TYPES = { notice: ["提醒", "amber"], doc: ["文档", "accent"], link: ["链接", "green"], message: ["聊天", ""] };
  const RELATION = { direct: "直接发给你的", all: "全员通知", joined: "你参与了讨论", role: "你负责的范围", weak: "关联是推测的" };
  const bridge = () => window.assistantBridge && window.assistantBridge.addBookmark ? window.assistantBridge : null;
  const byId = id => (F.items || []).find(i => i.id === id);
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

  function statusHtml() {
    const s = F.status || {};
    if (F.broken) return `<div class="panel alert"><div class="panel-bd fav-status"><span class="grow">${esc(F.broken)}</span></div></div>`;
    if (!F.enabled) return `<div class="panel accent"><div class="panel-bd fav-status"><span class="grow">
      <strong style="color:var(--ink)">AI 自动收藏未开启</strong><br>开启后会分析钉钉聊天，把与你有关、以后还会用到的规定、文档、链接和结论收进来。首次会回看最近 7 天，结果先放进「待确认」由你定标准。聊天内容会发给你已登录的 Claude 分析。</span>
      <button class="btn primary" onclick="favAct({op:'enable'})">开启</button></div></div>`;
    const wait = F.items.filter(i => i.status === "pending").length;
    if (s.state === "error" || s.state === "need_profile") return `<div class="panel warn"><div class="panel-bd fav-status"><span class="grow">${esc(s.msg)}</span><button class="btn sm" onclick="favAct({op:'run'})">重试</button></div></div>`;
    if (!F.calibrated && s.state === "ok" && wait) return `<div class="panel accent"><div class="panel-bd fav-status"><span class="grow">
      <strong style="color:var(--ink)">先帮我校准一次</strong><br>最近 7 天挑出的内容都在「待确认」里，请逐条选收藏或移除。处理完之后，符合标准的才会自动收藏。</span></div></div>`;
    return "";
  }

  function sideHtml() {
    const n = f => F.items.filter(f).length;
    const act = i => i.status === "active";
    const btn = (key, name, count, hot) => `<button class="${scope === key ? "active" : ""}" data-scope="${esc(key)}"><span>${esc(name)}</span><span class="n ${hot && count ? "hot" : ""}">${count}</span></button>`;
    const projs = [...new Set(F.items.filter(i => act(i) && i.project).map(i => i.project))].sort();
    return btn("all", "全部", n(act)) + btn("pending", "待确认", n(i => i.status === "pending"), true)
      + `<div class="lbl">归类</div>` + btn("global", "通用", n(i => act(i) && !i.project)) + projs.map(p => btn("p:" + p, p, n(i => act(i) && i.project === p))).join("")
      + `<div class="lbl">其他</div>` + btn("archived", "已归档", n(i => i.status === "archived")) + btn("rejected", "未收藏", F.rejected.length);
  }

  function actsHtml(i) {
    const b = (cls, op, label, title = "") => `<button class="btn sm ${cls}" data-op="${op}" data-id="${i.id}"${title ? ` title="${title}"` : ""}>${label}</button>`;
    if (asking === i.id) return `<span class="row-meta">为什么不要？</span>` + Object.entries(F.reasons).map(([k, v]) => `<button class="btn sm" data-op="remove" data-reason="${k}" data-id="${i.id}">${esc(v)}</button>`).join("") + b("ghost", "ask-cancel", "取消");
    if (i.status === "pending") return b("", "detail", "详情") + b("ok", "accept", "收藏") + b("", "ask", "不要");
    if (i.status === "archived") return b("", "detail", "详情") + b("", "restore", "恢复") + b("ghost", "ask", "移除");
    return b("", "detail", "详情") + b("ghost", "archive", "归档") + b("ghost", "ask", "移除");
  }

  function rowHtml(i) {
    const [name, cls] = TYPES[i.type] || TYPES.message;
    const src = i.source;
    const from = src.conversation_id
      ? `<button class="fav-src" data-op="open" data-id="${i.id}" title="在钉钉中定位到这条消息">↗ ${esc(src.sender)} · ${src.kind === "all-direct" ? "单聊" : esc(src.chat)}</button>`
      : `<span>手动添加</span>`;
    const overdue = i.due && i.due < today();
    return `<div class="row">
      <div class="row-main">
        <div class="row-title"><span class="tag ${cls}">${name}</span><span class="open-detail" style="cursor:pointer" data-op="detail" data-id="${i.id}">${esc(i.title)}</span>
          ${i.project ? `<span class="tag">${esc(i.project)}</span>` : ""}${i.due ? `<span class="tag ${overdue ? "" : "amber"}">${esc(i.due.slice(5))}${overdue ? " 已过" : " 到期"}</span>` : ""}${i.has_update ? '<span class="tag accent">有新版本</span>' : ""}</div>
        ${i.summary ? `<div class="row-desc">${esc(i.summary)}</div>` : ""}
        ${linksHtml(i, 3)}
        ${i.status === "pending" && i.doubt ? `<div class="row-meta" style="color:var(--amber)">${esc(i.doubt)}</div>` : ""}
        <div class="row-meta">${from}<span class="mono">${shortTime(src.when)}</span></div>
      </div>
      <div class="row-acts">${actsHtml(i)}</div>
    </div>`;
  }

  function linksHtml(i, max = 99) {
    const list = i.links.map(l => `<a href="${esc(l.url)}" target="_blank" rel="noopener noreferrer" title="${esc(l.url)}">${esc(l.title || l.url.replace(/^https?:\/\//, "").slice(0, 48))}</a>`)
      .concat(i.files.map(f => `<span>📎 ${esc(f.name)}</span>`));
    if (!list.length) return "";
    return `<div class="fav-links">${list.slice(0, max).join("")}${list.length > max ? `<span class="row-meta">还有 ${list.length - max} 个，见详情</span>` : ""}</div>`;
  }

  const rejHtml = r => `<div class="row"><div class="row-main">
      <div class="row-title">${esc(r.title)}</div><div class="row-desc">${esc(r.why)}</div>
      <div class="row-meta"><span>${esc(r.sender || "")} · ${esc(r.chat || "")}</span><span class="mono">${shortTime(r.when)}</span></div></div>
      <div class="row-acts">${r.can ? `<button class="btn sm" data-op="detail" data-id="${r.id}">详情</button><button class="btn sm" data-op="restore" data-id="${r.id}">还是要收藏</button>` : ""}</div></div>`;

  function emptyText() {
    if (query || type) return "没有符合条件的收藏";
    if (scope === "pending") return "没有需要确认的内容";
    if (scope === "archived") return "没有归档的收藏";
    if (scope === "rejected") return "这里会列出 AI 看过但没有收藏的内容和理由，保留 14 天";
    return F.enabled ? (F.status.state === "running" ? "正在分析最近的聊天…" : "还没有收藏。也可以在任意消息的详情里点「加入收藏」") : "还没有收藏";
  }

  function renderList() {
    const rows = scope === "rejected" ? F.rejected.filter(r => !query || (r.title + r.why + r.sender + r.chat).toLowerCase().includes(query.trim().toLowerCase())) : visible();
    $("#favList").innerHTML = rows.length ? rows.map(scope === "rejected" ? rejHtml : rowHtml).join("") : `<div class="empty">${emptyText()}</div>`;
  }

  function render() {
    if (scope.startsWith("p:") && !F.items.some(i => i.status === "active" && "p:" + i.project === scope)) scope = "all";
    const root = $("#view-favorites");
    if (!$("#favList")) {          // 工具栏只建一次，刷新时不打断正在输入的搜索
      root.innerHTML = `<div id="favStatus"></div>
        <div class="fav-layout"><div class="fav-side" id="favSide"></div>
          <div class="panel"><div class="fav-bar">
            <div class="seg" id="favType"><button class="active" data-type="">全部</button>${Object.entries(TYPES).map(([k, v]) => `<button data-type="${k}">${v[0]}</button>`).join("")}</div>
            <input class="input" id="favQ" placeholder="搜索标题、内容、发送人" aria-label="搜索收藏">
            <button class="btn sm primary" onclick="openFavAdd()">+ 添加</button></div>
            <div class="panel-bd flush" id="favList"></div>
            <div class="empty-slim" id="favFoot"></div></div></div>`;
      $("#favQ").oninput = e => { query = e.target.value; renderList(); };
      $("#favType").onclick = e => {
        const b = e.target.closest("button");
        if (!b) return;
        type = b.dataset.type;
        $$("#favType button").forEach(x => x.classList.toggle("active", x === b));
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
    $("#favStatus").innerHTML = statusHtml();
    $("#favStatus").hidden = !$("#favStatus").innerHTML;
    $("#favSide").innerHTML = sideHtml();
    const s = F.status || {};
    $("#favFoot").innerHTML = F.enabled ? `<span>${s.state === "running" ? `正在分析${s.pending ? `，还剩 ${s.pending} 条消息` : ""}…` : s.at ? `上次分析 ${shortTime(s.at)}${s.msg && s.state === "ok" ? `，${esc(s.msg)}` : ""}` : ""}　今日用量 $${Number(F.cost_today || 0).toFixed(2)}</span>
      <span>${s.state === "running" ? "" : `<button class="btn sm ghost" onclick="favAct({op:'run'})">立即分析</button>`}<button class="btn sm ghost" onclick="favAct({op:'disable'})">关闭自动收藏</button></span>` : "";
    renderList();
  }

  function onListClick(e) {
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
    const foot = `${src.conversation_id ? `<button class="btn" id="favGo">在钉钉中查看</button><button class="btn" id="favCopy" title="钉钉里定位不到时，用这段文字搜索">复制原文片段</button>` : ""}
      ${canMark ? `<button class="btn" id="favMark" title="加到 CSM 的收藏文档">转入收藏文档</button>` : ""}
      ${dropped ? `<button class="btn primary" id="favTake">还是要收藏</button>`
        : `<button class="btn" id="favRemind">提醒我</button><button class="btn ${pending ? "" : "primary"}" id="favSave">保存</button>${pending ? `<button class="btn primary" id="favTake">收藏</button>` : ""}`}`;
    replaceModal("收藏详情", body, foot, "wide");
    if (dropped) ["#favT", "#favS", "#favP", "#favD"].forEach(sel => { $(sel).disabled = true; });
    const form = () => ({ title: $("#favT").value, summary: $("#favS").value, project: $("#favP").value, due: $("#favD").value });
    const before = JSON.stringify(form());
    const on = (sel, fn) => { const el = $(sel); if (el) el.onclick = fn; };
    on("#favGo", () => act({ op: "open", id }));
    on("#favCopy", async () => {
      const text = (i.evidence || i.snapshot).split("\n")[0].slice(0, 40);
      try { await navigator.clipboard.writeText(text); toast("已复制，可在钉钉里搜索"); } catch (_) { toast("复制失败，请手动选中：" + text); }
    });
    on("#favMark", () => mark(i));
    on("#favRemind", () => remind(i));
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
    const btn = $("#favMark");
    btn.disabled = true;
    const r = await bridge().addBookmark({ project: i.project, description: i.summary, links: i.links.map(l => ({ title: l.title || i.title, url: l.url })) })
      .catch(e => ({ ok: false, error: e.message }));
    if (!r.ok) { btn.disabled = false; return toast("转入失败：" + (r.error || "未知错误")); }
    await act({ op: "bookmarked", id: i.id }, true);
    btn.textContent = "已转入";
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
  window.favAct = act;
  window.loadFavorites = load;
  window.syncFavorites = sync;
  if (CUR_VIEW === "favorites") load();
  if (D) sync();
})();
