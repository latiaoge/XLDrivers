// 上下文桥：只暴露白名单 IPC，渲染进程拿不到 Node/Electron 全权对象。

const { contextBridge, ipcRenderer } = require('electron');

contextBridge.exposeInMainWorld('desktopAPI', {
  // 拖动：逐帧定位已移到主进程轮询真实屏幕光标，渲染层只报告开始/结束
  dragStart: () => ipcRenderer.send('drag-start'),
  dragMove: () => {}, // 兼容旧调用，主进程不再依赖逐帧坐标
  dragEnd: () => ipcRenderer.send('drag-end'),

  // 窗口控制
  setPassThrough: (ignore) => ipcRenderer.send('set-pass-through', ignore),
  setMode: (mode) => ipcRenderer.send('set-mode', mode),
  saveTheme: (theme) => ipcRenderer.send('save-theme', theme),

  // 读配置
  getState: () => ipcRenderer.invoke('get-state'),
  getAvatarUrl: () => ipcRenderer.invoke('get-avatar-url'),
  getScreenSize: () => ipcRenderer.invoke('get-screen-size'),

  // 顶部麦克风条：点击胶囊/空格请求切换录音；宿主中继给麦克风条的状态与对话文字
  requestMicToggle: () => ipcRenderer.send('bar-toggle-mic'),
  setBarHover: (hover) => ipcRenderer.send('bar-hover', !!hover),
  reportPillRect: (rect) => ipcRenderer.send('bar-pill-rect', rect),
  onToggleMic: (cb) => { ipcRenderer.on('toggle-mic', () => cb()); },
  emitBarEvent: (payload) => ipcRenderer.send('host-bar-event', payload),
  onBarEvent: (cb) => { ipcRenderer.on('bar-event', (_event, payload) => cb(payload)); },

  // 退出（托盘/右键菜单备用）
  quit: () => ipcRenderer.send('app-quit'),
});
