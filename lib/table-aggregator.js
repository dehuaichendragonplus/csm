'use strict';
const fs = require('node:fs');
const { determineStatus, suggestDirection } = require('./status');
const { hashFile, fileVersion } = require('./sync-state');
const { cachedLocalModifiers } = require('./local-author');

function aggregateTables(filelist, driveMap, state) {
  const statsByIndex = filelist.map(entry => {
    try {
      const st = fs.statSync(entry.savePath);
      return {
        exists: true,
        size: st.size,
        version: fileVersion(st),
        mtime: st.mtime.toISOString()
      };
    } catch (_) {
      return { exists: false, size: null, version: null, mtime: null };
    }
  });

  const existingItems = [];
  filelist.forEach((entry, i) => {
    if (statsByIndex[i].exists && entry.savePath) {
      existingItems.push({ savePath: entry.savePath, version: statsByIndex[i].version });
    }
  });
  // 只读缓存：查作者要跑 git，不能让列表等它（由 /local-authors 异步补上）
  const localModifiers = cachedLocalModifiers(existingItems);

  return filelist.map((entry, i) => {
    const driveInfo = entry.spreadsheetId ? driveMap.get(entry.spreadsheetId) : null;
    const stateRow = state[entry.path] || null;
    const stInfo = statsByIndex[i];

    const localExists = stInfo.exists;
    const localSize = stInfo.size;
    const localVersion = stInfo.version;
    const localMtime = stInfo.mtime;
    const modInfo = localExists && entry.savePath ? localModifiers.get(entry.savePath) : null;

    // Local file diverges from what we last downloaded (e.g. git checkout, manual revert)
    let localChanged = false;
    // 大小变了一定是改过；只有修改时间变了时，有内容指纹就比指纹（git 操作只改时间不改内容），没有指纹按改过处理
    if (localExists && stateRow && (stateRow.lastSyncedSize != null || stateRow.lastSyncedMtime != null)) {
      if (stateRow.lastSyncedSize != null && stateRow.lastSyncedSize !== localSize) localChanged = true;
      else if (stateRow.lastSyncedMtime != null && stateRow.lastSyncedMtime !== localMtime) {
        localChanged = stateRow.lastSyncedHash ? hashFile(entry.savePath) !== stateRow.lastSyncedHash : true;
      }
    }

    const apiError = driveInfo ? driveInfo.error : null;
    const cloudModifiedTime = driveInfo ? driveInfo.modifiedTime : null;
    const lastSyncedModifiedTime = stateRow ? stateRow.lastSyncedModifiedTime : null;
    const status = determineStatus({
      spreadsheetId: entry.spreadsheetId,
      cloudModifiedTime,
      cloudModifiedBy: driveInfo ? driveInfo.modifiedBy || null : null,
      lastSyncedModifiedTime,
      localExists,
      apiError,
      localChanged
    });
    let errorMsg = null;
    if (status === 'error') {
      errorMsg = entry.incompleteReason || apiError || 'unknown error';
    }
    return {
      path: entry.path,
      name: entry.name,
      description: entry.description,
      cloudName: driveInfo ? driveInfo.name : null,
      spreadsheetId: entry.spreadsheetId,
      status,
      cloudModifiedTime,
      cloudModifiedBy: driveInfo ? driveInfo.modifiedBy || null : null,
      // IMPORTRANGE 镜像表：cloudModifiedTime 是有效版本 = max(自身, 各源表)；这里另给出自身时间、源表与「无法检查源表更新」提示
      cloudOwnModifiedTime: driveInfo && driveInfo.ownModifiedTime ? driveInfo.ownModifiedTime : null,
      cloudSources: driveInfo && Array.isArray(driveInfo.sources) ? driveInfo.sources.map(s => ({ id: s.id, name: s.name || null, modifiedTime: s.modifiedTime || null, error: s.error || null })) : null,
      cloudChangedVia: driveInfo ? driveInfo.changedVia || null : null,
      sourceWarning: driveInfo ? driveInfo.sourceWarning || null : null,
      lastSyncedModifiedTime,
      lastSyncedAt: stateRow ? stateRow.lastSyncedAt : null,
      localExists,
      localMtime,
      localVersion,
      localModifiedBy: modInfo ? modInfo.author : null,
      localModifiedBySource: modInfo ? modInfo.source : null,
      // 同步建议：download / upload / conflict / null（与配置表清单同一套规则）
      localChanged,
      direction: suggestDirection({ status, cloudModifiedTime, localMtime, localChanged }),
      error: errorMsg
    };
  });
}

module.exports = { aggregateTables };
