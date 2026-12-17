// 小粒数字人 · Electron 桌面壳主进程
// 职责：透明/无边框/置顶窗口、IPC、拖动、鼠标穿透、位置记忆。
// 业务（渲染/对话/TTS）全部在 Flask 7861，本题只做窗口壳；对话直连本机 WorkBuddy CLI。

const { app, BrowserWindow, ipcMain, screen, desktopCapturer } = require('electron');
const path = require('path');
const fs = require('fs');

const STATE_FILE = path.join(__dirname, 'state.json');
const AVATAR_URL = process.env.XLDRIVERS_URL || 'http://127.0.0.1:7861';
// 收起态：只显示全身形象（无圆球边框/背景，9:16 透明小人）；展开态才带聊天区
const BALL_SIZE = { width: 240, height: 430 };
const PANEL_SIZE = { width: 720, height: 566 };
const PANEL_AVATAR_CX = PANEL_SIZE.width - 2 - 108;   // 面板右栏人物中心距窗口左边
const BAR_SIZE = { width: 760, height: 264 };   // 顶部麦克风条 + 字幕（Skydive 式悬浮条）
const BAR_TOP_GAP = 8;
const SCREEN_POST_INTERVAL = 1000;
const SCREEN_FORCE_RESEND_MS = 10000;
const SCREEN_POST_URL = AVATAR_URL.replace(/\/+$/, '') + '/api/screen/frame';
const HOTKEY_POLL_MS = 100;
let screenTimer = null;
let screenBusy = false;
let lastFrameSig = '';
let lastFrameAt = 0;
let hotkeyTimer = null;
let hotkeyBusy = false;
let hotkeyCount = null;

function loadState() {
  try {
    return JSON.parse(fs.readFileSync(STATE_FILE, 'utf8'));
  } catch (_) {
    return {};
  }
}

function saveState(patch) {
  const next = Object.assign(loadState(), patch);
  try {
    fs.writeFileSync(STATE_FILE, JSON.stringify(next, null, 2));
  } catch (_) {
    // 位置记忆失败不影响功能
  }
}

// Electron 33(Chromium 128) 默认可能禁用 WebGPU，显式打开。
// 前端已有 WASM 兜底：拿不到 WebGPU 也不会黑屏，只是帧率低。
app.commandLine.appendSwitch('enable-unsafe-webgpu');

let win = null;
let barWin = null;
let currentMode = 'ball';
let dragOrigin = null;
let dragTimer = null;

function expectedSize() {
  return currentMode === 'panel' ? PANEL_SIZE : BALL_SIZE;
}

function clampPos(x, y, size) {
  const work = screen.getPrimaryDisplay().workArea;
  return {
    x: Math.max(work.x, Math.min(Math.round(x), work.x + work.width - size.width)),
    y: Math.max(work.y, Math.min(Math.round(y), work.y + work.height - size.height)),
  };
}

// 一次性 setBounds 带上固定宽高：拖动中任何路径都改不动窗口尺寸，
// 从根上杜绝"拖一下就变大"。
function setWindowBounds(x, y, size) {
  const p = clampPos(x, y, size);
  win.setBounds({ x: p.x, y: p.y, width: size.width, height: size.height });
}

function stopDrag() {
  if (dragTimer) { clearInterval(dragTimer); dragTimer = null; }
  dragOrigin = null;
}

// 主屏缩略图旁路：1fps 抓屏、画面没变不重复上传（空闲 10s 强制补一帧保鲜）。
// 只发本机 7861，失败静默重试，不影响窗口拖动/穿透。
async function postScreenFrame() {
  if (screenBusy) return;
  screenBusy = true;
  try {
    const primary = screen.getPrimaryDisplay();
    const sources = await desktopCapturer.getSources({
      types: ['screen'],
      thumbnailSize: { width: 1280, height: 720 },
    });
    const src = sources.find((s) => String(s.display_id) === String(primary.id)) || sources[0];
    if (!src || !src.thumbnail || src.thumbnail.isEmpty()) return;
    const thumb = src.thumbnail;
    const sig = thumb.toDataURL();
    if (sig === lastFrameSig && Date.now() - lastFrameAt < SCREEN_FORCE_RESEND_MS) return;
    const size = thumb.getSize();
    const res = await fetch(SCREEN_POST_URL, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        image: thumb.toJPEG(68).toString('base64'),
        width: size.width,
        height: size.height,
      }),
    });
    if (res.ok) {
      lastFrameSig = sig;
      lastFrameAt = Date.now();
    }
  } catch (_) {
    // 服务未起 / 抓屏瞬时失败：静默，下一轮重试
  } finally {
    screenBusy = false;
  }
}

function startScreenStream() {
  if (screenTimer) return;
  postScreenFrame();
  screenTimer = setInterval(postScreenFrame, SCREEN_POST_INTERVAL);
}

// 全局 Ctrl 热键：服务端 WH_KEYBOARD_LL 钩子统计「单独轻按 Ctrl」次数，
// 这里轮询计数变化即通知宿主页面切麦克风（任何窗口/浏览器里按都生效）。
async function pollHotkey() {
  if (hotkeyBusy) return;
  hotkeyBusy = true;
  try {
    const res = await fetch(AVATAR_URL.replace(/\/+$/, '') + '/api/hotkey', {
      signal: AbortSignal.timeout(800),
    });
    if (!res.ok) return;
    const data = await res.json();
    const n = Number(data && data.count) || 0;
    // 首次只记基线；服务重启计数归零也重新记基线，避免凭空触发
    if (hotkeyCount === null || n < hotkeyCount) { hotkeyCount = n; return; }
    if (n > hotkeyCount) {
      // 两次轮询之间连按了多下也逐个补发（最多 3 次，防异常计数刷屏）
      const times = Math.min(3, n - hotkeyCount);
      hotkeyCount = n;
      for (let i = 0; i < times; i += 1) {
        if (win && !win.isDestroyed()) win.webContents.send('toggle-mic');
      }
    }
  } catch (_) {
    // 服务未起/超时：下一轮再试
  } finally {
    hotkeyBusy = false;
  }
}

function startHotkeyPoll() {
  if (hotkeyTimer) return;
  pollHotkey();
  hotkeyTimer = setInterval(pollHotkey, HOTKEY_POLL_MS);
}

function createWindow() {
  const state = loadState();
  const saved = state.bounds || {};
  currentMode = state.mode === 'panel' ? 'panel' : 'ball';
  const size = expectedSize();

  const p = clampPos(
    typeof saved.x === 'number' ? saved.x : 100,
    typeof saved.y === 'number' ? saved.y : 100,
    size
  );

  win = new BrowserWindow({
    x: p.x,
    y: p.y,
    width: size.width,
    height: size.height,
    show: false,
    transparent: true,
    frame: false,
    alwaysOnTop: true,
    skipTaskbar: true,
    resizable: false,
    hasShadow: false,
    backgroundColor: '#00000000',
    webPreferences: {
      preload: path.join(__dirname, 'preload.js'),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: false,
    },
  });

  // P0 默认接收鼠标；P2 会按需切到穿透
  win.setIgnoreMouseEvents(false);
  win.loadFile(path.join(__dirname, 'renderer', 'index.html'));
  // 启动不抢焦点（麦克风开关走全局 Ctrl 热键，不依赖窗口焦点）
  win.once('ready-to-show', () => { if (win && !win.isDestroyed()) win.showInactive(); });
  win.on('closed', () => {
    win = null;
    stopDrag();
    if (barWin && !barWin.isDestroyed()) barWin.close();
  });
  startScreenStream();
}

// 顶部麦克风条：主屏顶端居中、透明置顶；默认整窗鼠标穿透（forward 让渲染层收到
// pointermove），只有悬停到麦克风胶囊时渲染层通知主进程接管鼠标。
// 标题「小粒 · 麦克风」与桌面人物窗同属数字人悬浮层，server/ui_candidates.py 靠标题识别。
function createBarWindow() {
  const work = screen.getPrimaryDisplay().workArea;
  barWin = new BrowserWindow({
    x: work.x + Math.round((work.width - BAR_SIZE.width) / 2),
    y: work.y + BAR_TOP_GAP,
    width: BAR_SIZE.width,
    height: BAR_SIZE.height,
    show: false,
    transparent: true,
    frame: false,
    alwaysOnTop: true,
    skipTaskbar: true,
    focusable: false,   // 不可聚焦：点胶囊/悬停都不抢键盘焦点，空格键只认数字人主窗口
    resizable: false,
    hasShadow: false,
    backgroundColor: '#00000000',
    webPreferences: {
      preload: path.join(__dirname, 'preload.js'),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: false,
    },
  });
  barWin.setIgnoreMouseEvents(true, { forward: true });
  barWin.loadFile(path.join(__dirname, 'bar', 'index.html'));
  barWin.once('ready-to-show', () => { if (barWin && !barWin.isDestroyed()) barWin.showInactive(); });
  barWin.on('closed', () => {
    barWin = null;
    // 对麦克风条按 Alt+F4 也算退出整个桌面挂件，避免只剩人物窗却没法再说话
    if (win && !win.isDestroyed()) win.close();
  });
}

// ---- IPC ----

// 拖动：主进程轮询真实屏幕光标位置。渲染层只发开始/结束，不再逐帧传坐标，
// 彻底避开 pointer 事件在透明/穿透窗口上的坐标回授与 pointerup 丢失。
ipcMain.on('drag-start', () => {
  if (!win || win.isDestroyed()) return;
  const b = win.getBounds();
  const cur = screen.getCursorScreenPoint();
  dragOrigin = { winX: b.x, winY: b.y, cursorX: cur.x, cursorY: cur.y, startedAt: Date.now() };
  if (dragTimer) clearInterval(dragTimer);
  dragTimer = setInterval(() => {
    if (!dragOrigin || !win || win.isDestroyed()) { stopDrag(); return; }
    // 兜底：pointerup 丢失时最多跟 12 秒，防止窗口一直黏着鼠标
    if (Date.now() - dragOrigin.startedAt > 12000) { stopDrag(); return; }
    const cur = screen.getCursorScreenPoint();
    const size = expectedSize();
    setWindowBounds(
      dragOrigin.winX + (cur.x - dragOrigin.cursorX),
      dragOrigin.winY + (cur.y - dragOrigin.cursorY),
      size
    );
  }, 16);
});

// 兼容旧调用：渲染层已不再逐帧发坐标
ipcMain.on('drag-move', () => {});

ipcMain.on('drag-end', () => {
  stopDrag();
  if (!win || win.isDestroyed()) return;
  const b = win.getBounds();
  // 只保存坐标，尺寸由模式固定
  saveState({ bounds: { x: b.x, y: b.y } });
});

// ---- 顶部麦克风条 <-> 数字人宿主 ----
ipcMain.on('bar-toggle-mic', () => {
  if (win && !win.isDestroyed()) win.webContents.send('toggle-mic');
});

ipcMain.on('bar-hover', (_event, hover) => {
  if (!barWin || barWin.isDestroyed()) return;
  barWin.setIgnoreMouseEvents(!hover, { forward: true });
});

ipcMain.on('host-bar-event', (_event, payload) => {
  if (barWin && !barWin.isDestroyed()) barWin.webContents.send('bar-event', payload);
});

// 渲染层上报麦克风胶囊（以及胶囊+字幕的并集 cover）在窗口里的矩形；主进程换算成
// 屏幕物理像素写盘：server/ui_candidates.py 用胶囊矩形判断遮挡，用 cover 在任务截图里盖掉它
ipcMain.on('bar-pill-rect', (_event, rect) => {
  if (!barWin || barWin.isDestroyed() || !rect) return;
  try {
    const b = barWin.getBounds();
    const scale = screen.getDisplayMatching(b).scaleFactor || 1;
    const toScreen = (r) => ({
      x: Math.round((b.x + Number(r.left || 0)) * scale),
      y: Math.round((b.y + Number(r.top || 0)) * scale),
      w: Math.round(Number(r.width || 0) * scale),
      h: Math.round(Number(r.height || 0) * scale),
    });
    const pill = toScreen(rect);
    const cover = rect.cover ? toScreen(rect.cover) : pill;
    const data = { x: pill.x, y: pill.y, w: pill.w, h: pill.h, cover };
    fs.writeFileSync(path.join(__dirname, 'bar_pill.json'), JSON.stringify(data));
  } catch (_) {
    // 写盘失败只影响操作校验/截图遮罩的精细度，不影响界面
  }
});

ipcMain.on('set-pass-through', (_event, ignore) => {
  if (!win || win.isDestroyed()) return;
  win.setIgnoreMouseEvents(Boolean(ignore), { forward: true });
});

ipcMain.on('set-mode', (_event, mode) => {
  if (!win || win.isDestroyed()) return;
  const next = mode === 'panel' ? 'panel' : 'ball';
  const prev = currentMode;
  const b = win.getBounds();
  if (next === prev) {
    setWindowBounds(b.x, b.y, expectedSize());
  } else if (next === 'panel') {
    // 全身小人 → 聊天面板：人物中心保持在原屏幕位置，聊天区向左展开
    const ax = b.x + BALL_SIZE.width / 2;
    const ay = b.y + BALL_SIZE.height / 2;
    currentMode = next;
    setWindowBounds(ax - PANEL_AVATAR_CX, ay - PANEL_SIZE.height / 2, PANEL_SIZE);
  } else {
    // 聊天面板 → 全身小人：右栏人物中心对齐到小窗中心
    const ax = b.x + PANEL_AVATAR_CX;
    const ay = b.y + PANEL_SIZE.height / 2;
    currentMode = next;
    setWindowBounds(ax - BALL_SIZE.width / 2, ay - BALL_SIZE.height / 2, BALL_SIZE);
  }
  currentMode = next;
  const nb = win.getBounds();
  saveState({ mode: next, bounds: { x: nb.x, y: nb.y } });
});

ipcMain.on('save-theme', (_event, theme) => {
  saveState({ theme });
});

ipcMain.handle('get-state', () => loadState());
ipcMain.handle('get-avatar-url', () => AVATAR_URL);
ipcMain.handle('get-screen-size', () => screen.getPrimaryDisplay().workAreaSize);

ipcMain.on('app-quit', () => app.quit());

// 单实例：重复启动不弹第二个窗。必须在 whenReady 之前判断。
const gotLock = app.requestSingleInstanceLock();
if (!gotLock) {
  app.quit();
} else {
  app.on('second-instance', () => {
    if (win && !win.isDestroyed()) {
      if (win.isMinimized()) win.restore();
      win.showInactive();
    }
  });
  app.whenReady().then(() => {
    createWindow();
    createBarWindow();
    startHotkeyPoll();
  });
  app.on('window-all-closed', () => app.quit());
}
