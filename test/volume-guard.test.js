'use strict';
const { test } = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { spawn, execFileSync } = require('node:child_process');
const { EventEmitter } = require('node:events');
const { startVolumeGuard, isOnSeparateVolume } = require('../electron/volume-guard');

const sleep = ms => new Promise(r => setTimeout(r, ms));
const alive = pid => { try { process.kill(pid, 0); return true; } catch (_) { return false; } };
async function until(fn, ms) {
  const end = Date.now() + ms;
  while (Date.now() < end) { if (fn()) return true; await sleep(100); }
  return fn();
}

test('只有 macOS 上可执行文件与用户目录不同卷时才需要守护', () => {
  const statSync = p => ({ dev: p.startsWith('/Volumes/') ? 2 : 1 });
  const opts = { statSync, homeDir: '/Users/a' };
  assert.equal(isOnSeparateVolume('/Volumes/Work/CSM', { ...opts, platform: 'darwin' }), true);
  assert.equal(isOnSeparateVolume('/Applications/CSM', { ...opts, platform: 'darwin' }), false);
  assert.equal(isOnSeparateVolume('/Volumes/Work/CSM', { ...opts, platform: 'win32' }), false);
  assert.equal(isOnSeparateVolume('/x', { platform: 'darwin', statSync: () => { throw new Error('ENOENT'); } }), false);
});

test('守护进程用系统盘的 shell 和工作目录，自己不能依赖外接盘', () => {
  const calls = [];
  const spawnImpl = (bin, args, opts) => { calls.push({ bin, args, opts }); return Object.assign(new EventEmitter(), { unref() {} }); };
  assert.equal(startVolumeGuard({ needed: () => false, spawnImpl }), null);
  assert.equal(calls.length, 0);
  assert.ok(startVolumeGuard({ pid: 42, execPath: '/Volumes/W/CSM', needed: () => true, spawnImpl }));
  assert.equal(calls[0].bin, '/bin/sh');
  assert.equal(calls[0].opts.cwd, '/');
  assert.equal(calls[0].opts.detached, true);
  assert.deepEqual(calls[0].args.slice(3, 5), ['42', '/Volumes/W/CSM']);
});

const macOnly = { skip: process.platform !== 'darwin' };

// 主进程 + 一个普通子进程（相当于渲染进程）+ 一个独立进程组的子进程（相当于助手后台）
function startFakeApp() {
  const code = `const {spawn}=require('child_process');
    const a=spawn('/bin/sleep',['60']); const b=spawn('/bin/sleep',['60'],{detached:true});
    console.log(a.pid+' '+b.pid); setInterval(()=>{},1000);`;
  const proc = spawn(process.execPath, ['-e', code], { stdio: ['ignore', 'pipe', 'ignore'] });
  return new Promise(resolve => proc.stdout.once('data', d => {
    const [plain, group] = String(d).trim().split(' ').map(Number);
    resolve({ proc, pids: [proc.pid, plain, group] });
  }));
}
const cleanup = pids => pids.forEach(p => { try { process.kill(p, 'SIGKILL'); } catch (_) { /* 已退出 */ } });

test('可执行文件被删除（重新打包）时不误杀；主进程退出后守护自行结束', macOnly, async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'csm-guard-'));
  const exe = path.join(dir, 'app');
  fs.writeFileSync(exe, 'x');
  const { proc, pids } = await startFakeApp();
  const guard = startVolumeGuard({ pid: proc.pid, execPath: exe, pollSeconds: 0.2, notify: false, needed: () => true });
  try {
    await sleep(500);
    fs.rmSync(exe);
    await sleep(1500);
    assert.deepEqual(pids.map(alive), [true, true, true]);
    const exited = new Promise(r => guard.once('exit', r));
    cleanup(pids);
    assert.equal(await Promise.race([exited, sleep(5000).then(() => 'timeout')]), 0);
  } finally {
    cleanup([...pids, guard.pid]);
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

for (const mainCrashes of [false, true]) test(`所在磁盘被强制断开后，结束主进程和全部子进程并记日志${mainCrashes ? '（主进程先自己崩溃）' : ''}`, macOnly, async t => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'csm-guard-'));
  const dmg = path.join(dir, 'v.dmg');
  const mnt = path.join(dir, 'mnt');
  const logFile = path.join(dir, 'main.log');
  fs.mkdirSync(mnt);
  const hdiutil = (...a) => execFileSync('/usr/bin/hdiutil', a, { stdio: 'ignore', timeout: 30000 });
  try {
    hdiutil('create', '-size', '10m', '-fs', 'APFS', '-volname', 'CsmGuardTest', dmg);
    hdiutil('attach', '-nobrowse', '-mountpoint', mnt, dmg);
  } catch (_) {
    fs.rmSync(dir, { recursive: true, force: true });
    return t.skip('当前环境不能挂载磁盘映像');
  }
  const exe = path.join(mnt, 'app');
  fs.writeFileSync(exe, 'x');
  const { proc, pids } = await startFakeApp();
  assert.equal(isOnSeparateVolume(exe), true);
  const guard = startVolumeGuard({ pid: proc.pid, execPath: exe, logFile, pollSeconds: 0.2, notify: false });
  try {
    await sleep(1000);
    assert.deepEqual(pids.map(alive), [true, true, true]);
    hdiutil('detach', '-force', mnt);
    if (mainCrashes) process.kill(proc.pid, 'SIGKILL');
    assert.ok(await until(() => !pids.some(alive), 10000), `仍存活：${pids.filter(alive)}`);
    assert.ok(await until(() => fs.existsSync(logFile), 3000));
    assert.match(fs.readFileSync(logFile, 'utf8'), /volume-guard.*磁盘已断开/);
  } finally {
    cleanup([...pids, guard.pid]);
    try { hdiutil('detach', '-force', mnt); } catch (_) { /* 已断开 */ }
    fs.rmSync(dir, { recursive: true, force: true });
  }
});
