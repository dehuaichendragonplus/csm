#!/bin/bash
# 钉钉网关 /restart 用：build CSM（可选）→ 校验 → 退出正在运行的 CSM → 替换 → 重新打开。
# 用法：rebuild-restart-mac.sh <仓库目录> [延迟秒数=20] [build|nobuild]
# 由网关以脱离会话的方式启动（网关自己就跑在 CSM 进程里，直接退出会把当前会话一起杀掉）。
set -u
REPO="${1:?缺少仓库目录}"
DELAY="${2:-20}"
MODE="${3:-build}"
OUT=/tmp/csm-gw-build
BACKUP=/tmp/csm-old-app.app

log() { echo "[$(date '+%F %T')] $*"; }
# 2026-12-29 脚本在退出旧 App 后无声中断，没替换也没重开：收到信号时记下来并继续做完
for S in HUP INT TERM; do trap "log '收到 ${S}，忽略并继续'" "${S}"; done
notify() { /usr/bin/osascript -e "display notification \"$2\" with title \"$1\"" >/dev/null 2>&1 || true; }

# 正在运行的 CSM（默认用仓库里的 dist/mac-arm64/CSM.app）
RUNNING=$(pgrep -fl "CSM.app/Contents/MacOS/CSM$" | head -1 | sed -E 's/^[0-9]+ //; s#/Contents/MacOS/CSM$##')
APP="${RUNNING:-${REPO}/dist/mac-arm64/CSM.app}"
log "目标 App：${APP}；模式：${MODE}；${DELAY}s 后开始"
sleep "${DELAY}"

NEW="${APP}"
if [ "${MODE}" = "build" ]; then
  cd "${REPO}" || { notify "CSM 重启失败" "找不到仓库 ${REPO}"; exit 1; }
  rm -rf "${OUT}"
  log "开始 build"
  if ! npx electron-builder --mac dir --arm64 --publish never -c.directories.output="${OUT}" >"${OUT}.log" 2>&1; then
    log "build 失败，见 ${OUT}.log；不重启"
    notify "CSM 重启已取消" "build 失败，CSM 保持原样运行，日志 ${OUT}.log"
    exit 1
  fi
  NEW="${OUT}/mac-arm64/CSM.app"
  # 校验：新包里的网关代码与仓库一致
  for f in gateway/service.py gateway/features.py; do
    if ! cmp -s "${NEW}/Contents/Resources/assistant/${f}" "${REPO}/assistant/${f}"; then
      log "校验失败：${f} 与仓库不一致；不重启"
      notify "CSM 重启已取消" "新包校验失败（${f}），CSM 保持原样运行"
      exit 1
    fi
  done
  log "build 完成并通过校验"
fi

/usr/bin/osascript -e 'tell application "CSM" to quit' >/dev/null 2>&1 || true
for _ in $(seq 1 30); do pgrep -f "${APP}/Contents/MacOS/CSM" >/dev/null || break; sleep 1; done
pkill -f "${APP}/Contents/MacOS/CSM" 2>/dev/null || true
sleep 2

if [ "${MODE}" = "build" ]; then
  # 自动更新配置：dir 目标不生成 app-update.yml，从旧包带过去
  UPD="${APP}/Contents/Resources/app-update.yml"
  [ -f "${UPD}" ] && cp "${UPD}" "${NEW}/Contents/Resources/" 2>/dev/null
  rm -rf "${BACKUP}" && mv "${APP}" "${BACKUP}" && ditto "${NEW}" "${APP}" && log "已替换（旧包备份在 ${BACKUP}）"
fi

# 开机自启服务会在 App 退出时接管 8787 后台；不重启它，新 App 会直接复用旧代码的后台
SWAP_TS=$(date +%s)
AGENT="gui/$(id -u)/com.dragonplus.csm.assistant-service"
if launchctl print "${AGENT}" >/dev/null 2>&1; then
  launchctl kickstart -k "${AGENT}" >/dev/null 2>&1 && log "已重启后台服务（${AGENT}）"
fi
# 兜底：还占着 8787 的旧后台直接结束（runner / App 会用新代码重新拉起）
for PID in $(lsof -t -nP -iTCP:8787 -sTCP:LISTEN 2>/dev/null); do
  kill "${PID}" 2>/dev/null && log "结束旧后台 pid=${PID}"
done

open "${APP}" && log "已启动"
sleep 15
backend_new() {
  local pid start
  pid=$(lsof -t -nP -iTCP:8787 -sTCP:LISTEN 2>/dev/null | head -1)
  [ -n "${pid}" ] || return 1
  start=$(LC_ALL=C date -j -f "%a %b %d %T %Y" "$(LC_ALL=C ps -o lstart= -p "${pid}" | xargs)" +%s 2>/dev/null) || return 1
  [ "${start}" -ge "${SWAP_TS}" ]
}
for _ in $(seq 1 30); do backend_new && break; sleep 2; done
if ! backend_new; then
  log "⚠ 8787 上的后台不是新启动的进程，新代码可能没有生效"
fi
if pgrep -f "${APP}/Contents/MacOS/CSM" >/dev/null; then
  log "运行中 OK（后台 pid=$(lsof -t -nP -iTCP:8787 -sTCP:LISTEN 2>/dev/null | head -1)）"
else
  log "启动失败，回滚旧包"
  if [ "${MODE}" = "build" ] && [ -d "${BACKUP}" ]; then
    rm -rf "${APP}" && mv "${BACKUP}" "${APP}" && open "${APP}"
  fi
  notify "CSM 重启失败" "新版没起来，已回滚到旧版"
fi
