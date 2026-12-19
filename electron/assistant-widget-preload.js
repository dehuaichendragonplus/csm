'use strict';
const { contextBridge, ipcRenderer } = require('electron');

contextBridge.exposeInMainWorld('widgetBridge', {
  getData: () => ipcRenderer.invoke('assistant:widget-refresh'),
  openConsole: () => ipcRenderer.invoke('assistant:widget-open-console'),
  hide: () => ipcRenderer.invoke('assistant:widget-set', { enabled: false }),
  onData: (cb) => {
    const listener = (_e, data) => cb(data);
    ipcRenderer.on('assistant-widget:data', listener);
    return () => ipcRenderer.removeListener('assistant-widget:data', listener);
  }
});
