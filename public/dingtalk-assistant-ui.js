// 钉钉私人助手独立窗口入口（Electron 桌面端弹出单例原生子窗口，不跳系统浏览器）。
(function () {
  'use strict';

  const btn = document.getElementById('btn-dingtalk-console');
  if (!btn) return;

  const bridge = window.electronBridge && window.electronBridge.assistant;
  let busy = false;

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
})();
