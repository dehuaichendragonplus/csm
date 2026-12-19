// 钉钉私人助手独立窗口入口与待处理角标提醒（Electron 桌面端弹出单例原生子窗口，不跳系统浏览器）。
(function () {
  'use strict';

  const POLL_INTERVAL_MS = 20 * 1000;
  const MIN_REFRESH_GAP_MS = 5 * 1000;

  const btn = document.getElementById('btn-dingtalk-console');
  const dot = document.getElementById('dingtalk-console-dot');
  const badge = document.getElementById('dingtalk-console-badge');
  if (!btn) return;

  const bridge = window.electronBridge && window.electronBridge.assistant;
  let busy = false;
  let refreshing = false;
  let lastRefreshAt = 0;

  function renderBadge(info) {
    const online = Boolean(info && info.online);
    const total = Math.max(0, Number((info && info.total) || 0));
    const urgent = Boolean(info && info.urgent);
    const buildFailures = Math.max(0, Number((info && info.buildFailures) || 0));
    const displayCount = total > 0 ? total : (buildFailures > 0 ? buildFailures : 0);

    if (dot) {
      dot.classList.toggle('online', online && !urgent);
      dot.classList.toggle('urgent', online && urgent);
    }
    btn.classList.toggle('has-urgent', online && urgent);

    if (badge) {
      if (online && displayCount > 0) {
        badge.textContent = displayCount > 99 ? '99+' : String(displayCount);
        badge.classList.toggle('urgent', urgent);
        badge.classList.remove('hidden');
      } else {
        badge.classList.add('hidden');
      }
    }

    if (online && info.summary) {
      btn.title = `钉钉私人助手：${info.summary}（点击打开独立窗口）`;
    } else if (online) {
      btn.title = '打开钉钉私人助手独立窗口';
    } else {
      btn.title = '打开钉钉私人助手独立窗口（当前未运行，点击启动）';
    }
  }

  async function refreshPending(force) {
    if (!bridge || typeof bridge.getPending !== 'function' || refreshing) return;
    const now = Date.now();
    if (!force && now - lastRefreshAt < MIN_REFRESH_GAP_MS) return;
    refreshing = true;
    lastRefreshAt = now;
    try {
      const info = await bridge.getPending();
      renderBadge(info);
    } catch (_) {
      renderBadge({ online: false, total: 0, urgent: false });
    } finally {
      refreshing = false;
    }
  }

  async function openAssistantWindow() {
    if (busy) return;
    busy = true;
    btn.disabled = true;
    try {
      if (bridge && typeof bridge.openWindow === 'function') {
        const res = await bridge.openWindow();
        if (!res || !res.ok) {
          const msg = (res && res.error) || '打开钉钉私人助手失败';
          if (typeof window.showToast === 'function') window.showToast(msg, 'error', 5000);
          else alert(msg);
        } else {
          setTimeout(() => refreshPending(true), 800);
        }
        return;
      }
      // 纯浏览器开发模式兜底
      const resp = await fetch('/api/dingtalk-assistant/status', { cache: 'no-store' });
      const data = await resp.json().catch(() => ({}));
      if (data && data.online && data.url) {
        window.open(data.url, '_blank', 'noopener,noreferrer');
      } else {
        const tip = '请在 CSM 桌面客户端中打开钉钉私人助手独立窗口';
        if (typeof window.showToast === 'function') window.showToast(tip, 'info', 4000);
        else alert(tip);
      }
    } catch (err) {
      const msg = (err && err.message) || '打开钉钉私人助手失败';
      if (typeof window.showToast === 'function') window.showToast(msg, 'error', 5000);
      else alert(msg);
    } finally {
      busy = false;
      btn.disabled = false;
    }
  }

  btn.addEventListener('click', openAssistantWindow);
  window.addEventListener('focus', () => refreshPending(false));
  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'visible') refreshPending(false);
  });

  if (bridge && typeof bridge.getPending === 'function') {
    refreshPending(true);
    setInterval(() => {
      if (document.visibilityState === 'visible') refreshPending(false);
    }, POLL_INTERVAL_MS);
  }
})();
