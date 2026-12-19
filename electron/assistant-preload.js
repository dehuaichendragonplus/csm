'use strict';
const { contextBridge, ipcRenderer } = require('electron');

contextBridge.exposeInMainWorld('assistantBridge', {
  isElectron: true,
  platform: process.platform,
  getStatus: () => ipcRenderer.invoke('assistant:get-status'),
  openIsolated: () => ipcRenderer.invoke('assistant:open-window', { forceIsolated: true }),
  startMonitor: () => ipcRenderer.invoke('assistant:start'),
  stopMonitor: () => ipcRenderer.invoke('assistant:stop'),
  runDwsLogin: (opts) => ipcRenderer.invoke('assistant:dws-login', opts || {}),
  cancelDwsLogin: () => ipcRenderer.invoke('assistant:dws-cancel'),
  dwsLogout: () => ipcRenderer.invoke('assistant:dws-logout'),
  installDws: () => ipcRenderer.invoke('assistant:dws-install'),
  saveJira: (payload) => ipcRenderer.invoke('assistant:jira-save', payload || {}),
  clearJira: () => ipcRenderer.invoke('assistant:jira-clear'),
  saveJenkins: (payload) => ipcRenderer.invoke('assistant:jenkins-save', payload || {}),
  clearJenkins: () => ipcRenderer.invoke('assistant:jenkins-clear'),
  pickFolder: (startDir) => ipcRenderer.invoke('assistant:pick-folder', startDir),
  getCsmProjects: () => ipcRenderer.invoke('assistant:csm-projects'),
  onDwsLoginOutput: (callback) => {
    const listener = (_e, data) => callback(data);
    ipcRenderer.on('assistant:dws-login-output', listener);
    return () => ipcRenderer.removeListener('assistant:dws-login-output', listener);
  }
});
