'use strict';
// 掉盘守护（仅 macOS）。
// CSM 从外接盘运行时，磁盘一旦掉线（扩展坞重置、线松动），即使马上重新挂载，旧进程的代码页也永远读不回来：
// 每个线程取指令就触发 SIGBUS，而 Electron 的信号处理函数在同一个文件里，同样读不出来，于是在内核里无限空转，
// 主进程加渲染进程能占满约 8 个核，且不会自己退出。那时主进程里的 JS 已经无法执行，只能靠外部进程收场，
// 所以这里用系统盘上的 /bin/sh 盯着，掉盘后结束整个 CSM。
const fs = require('node:fs');
const os = require('node:os');
const { spawn } = require('node:child_process');

const POLL_SECONDS = 3;

// 参数：$1 主进程 pid，$2 可执行文件，$3 日志文件，$4 轮询秒数，$5 为 1 时弹系统通知
// 事先打开的句柄在卷被强制卸载后会永久失效；不能改成检查路径，因为重新挂载后路径又存在了。
// 文件被删除或替换（重新打包）时句柄仍然有效，不会误判。
// 掉盘后主进程可能空转，也可能自己先崩溃；后一种情况子进程会变成孤儿（父进程变 1），所以平时要记着子进程名单。
const GUARD_SCRIPT = `
exec 3<"$2" || exit 0
gone=0; n=0; kids=" "
remember() {
  for k in $(/bin/ps -axo pid=,ppid=,pgid= | /usr/bin/awk -v m="$1" -v me="$$" '$2 == m && $1 != me { print ($1 == $3 ? "-" : "") $1 }'); do
    case "$kids" in *" $k "*) ;; *) kids="$kids$k " ;; esac
  done
}
while [ "$gone" -lt 2 ]; do
  if [ -r /dev/fd/3 ]; then
    gone=0
    kill -0 "$1" 2>/dev/null || exit 0
    [ $((n % 5)) -eq 0 ] && remember "$1"
    n=$((n + 1))
  else
    gone=$((gone + 1))
  fi
  sleep "$4"
done
remember "$1"
# 只动仍属于 CSM 的进程（父进程是主进程，或已成孤儿），避免 pid 被别的程序复用
mine=$(/bin/ps -axo pid=,ppid= | /usr/bin/awk -v m="$1" -v list="$kids" 'BEGIN { c = split(list, a, " "); for (i = 1; i <= c; i++) { p = a[i]; sub(/^-/, "", p); want[p] = a[i] } } ($1 in want) && ($2 == m || $2 == 1) { print want[$1] }')
kill -KILL "$1" 2>/dev/null
for k in $mine; do
  case "$k" in
    -*) kill -TERM -- "$k" 2>/dev/null ;;
    *) kill -KILL "$k" 2>/dev/null ;;
  esac
done
echo "[$(/bin/date -u +%Y-%m-%dT%H:%M:%SZ)] [error] [volume-guard] CSM 所在磁盘已断开，已结束进程 $1 及其子进程，避免空转占满 CPU" >> "$3"
if [ "$5" = 1 ]; then
  /usr/bin/osascript -e 'display notification "CSM 所在的外接盘断开过，已自动退出。请重新打开 CSM。" with title "CSM 已退出"' >/dev/null 2>&1
fi
sleep 3
for k in $mine; do
  case "$k" in -*) kill -KILL -- "$k" 2>/dev/null ;; esac
done
`;

// 可执行文件和用户目录不在同一个卷上，才有掉盘风险
function isOnSeparateVolume(execPath, { platform = process.platform, statSync = fs.statSync, homeDir = os.homedir() } = {}) {
  if (platform !== 'darwin') return false;
  try { return statSync(execPath).dev !== statSync(homeDir).dev; } catch (_) { return false; }
}

function startVolumeGuard({
  pid = process.pid,
  execPath = process.execPath,
  logFile = '/dev/null',
  pollSeconds = POLL_SECONDS,
  notify = true,
  needed = isOnSeparateVolume,
  spawnImpl = spawn
} = {}) {
  if (!needed(execPath)) return null;
  const proc = spawnImpl('/bin/sh', ['-c', GUARD_SCRIPT, 'csm-volume-guard',
    String(pid), execPath, logFile, String(pollSeconds), notify ? '1' : '0'], {
    cwd: '/',
    env: { PATH: '/usr/bin:/bin:/usr/sbin:/sbin', LANG: 'en_US.UTF-8' },
    stdio: 'ignore',
    detached: true
  });
  proc.on('error', () => { /* 守护起不来不影响使用 */ });
  proc.unref();
  return proc;
}

module.exports = { startVolumeGuard, isOnSeparateVolume, GUARD_SCRIPT };
