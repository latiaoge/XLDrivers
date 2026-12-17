// 宿主 UI 桥接 —— 数字人桌面壳的渲染进程逻辑。
// 职责：iframe 握手/主题同步（P0）、拖动转发（P1）、智能穿透（P2）、
//       对话面板与 postMessage 桥（P3）。
// 复用 company.html 挂件的成熟约定：source 标记、5px 拖阈值、isComposing 闸门、
// 按钮/输入框不参与拖动、拖完吞 click。

(function () {
  const api = window.desktopAPI;
  const iframe = document.getElementById('avatar');
  const body = document.body;
  const panel = document.getElementById('panel');
  const bubbles = document.getElementById('bubbles');
  const textInput = document.getElementById('text');
  const sendBtn = document.getElementById('send');
  const viewBtn = document.getElementById('view-btn');
  const interruptBtn = document.getElementById('interrupt');
  const collapseBtn = document.getElementById('collapse');

  let state = {};
  let avatarUrl = 'http://127.0.0.1:7861';
  let theme = 'dark';
  let mode = 'ball';          // ball | panel
  let view = 'head';          // head | full
  let ready = false;          // iframe 桥接就绪（脚本跑起来，模型未必加载完）
  let pendingAsk = '';
  let drag = null;
  let dragEndAt = 0;
  let hovering = false;       // 鼠标是否在可交互热区

  function log(...a) { console.log('[host]', ...a); }

  function sendToAvatar(data) {
    if (!iframe.contentWindow) return;
    iframe.contentWindow.postMessage(Object.assign({ source: 'xliclaw' }, data), '*');
  }

  function buildSrc() {
    const sep = avatarUrl.includes('?') ? '&' : '?';
    return `${avatarUrl}/${sep}embed=1&mode=${mode}&theme=${theme}`;
  }

  function applyTheme() {
    body.classList.toggle('theme-light', theme === 'light');
    body.classList.toggle('theme-dark', theme !== 'light');
    // 关键：宿主与 iframe 的 color-scheme 必须一致，否则浏览器给 iframe 铺底板（黑/白块）
    document.documentElement.style.colorScheme = theme;
    document.documentElement.dataset.theme = theme;
  }

  // ---------- P3：气泡 ----------
  function esc(s) {
    return String(s == null ? '' : s)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;');
  }

  function addBubble(who, text) {
    const t = String(text || '').trim();
    if (!t) return;
    const el = document.createElement('div');
    el.className = 'bubble ' + (who === 'me' ? 'user' : 'avatar');
    el.textContent = t;
    bubbles.appendChild(el);
    requestAnimationFrame(() => { bubbles.scrollTop = bubbles.scrollHeight; });
  }

  function setTyping(on) {
    let el = document.getElementById('typing');
    if (on) {
      if (!el) {
        el = document.createElement('div');
        el.id = 'typing';
        el.className = 'bubble avatar typing';
        el.textContent = '···';
        bubbles.appendChild(el);
      }
    } else if (el) {
      el.remove();
    }
  }

  // 顶部麦克风条（desktop/bar/）拿不到本窗口 iframe 的 postMessage，由主进程中继
  function emitBar(payload) {
    if (api && api.emitBarEvent) api.emitBarEvent(payload);
  }

  function flushAsk() {
    if (!pendingAsk || !ready) return;
    const text = pendingAsk;
    pendingAsk = '';
    sendToAvatar({ action: 'ask', text });
  }

  function ask(text) {
    const t = String(text || '').trim();
    if (!t) return;
    addBubble('me', t);
    emitBar({ kind: 'user', text: t });
    setTyping(true);
    pendingAsk = t;
    flushAsk();
  }

  function submit() {
    if (!textInput) return;
    const t = (textInput.value || '').trim();
    if (!t) return;
    textInput.value = '';
    ask(t);
  }

  // ---------- P0/P3：模式切换 ----------
  function setMode(next) {
    if (mode === next) return;
    mode = next;
    // 两个 class 都要切：host.css 里人物 iframe 限制到右栏、避开对话区，
    // 全靠 body.mode-panel 生效。漏加会导致人物铺满窗口挡住聊天框。
    body.classList.toggle('mode-ball', mode === 'ball');
    body.classList.toggle('mode-panel', mode === 'panel');
    panel.classList.toggle('hidden', mode !== 'panel');
    sendToAvatar({ action: 'mode', mode });
    // P1：通知主进程改变窗口尺寸（ball 180×180 / panel 720×566）
    if (api) api.setMode(mode);
    // 回到收起态先清掉旧的悬停标记：否则鼠标还停在原处时 hovering 仍为 true，
    // inside === hovering 不会触发 applyPassThrough，界面会一直点不中直到移出再移入
    if (mode === 'ball') hovering = false;
    // P2：面板态接管鼠标；收起态交给穿透逻辑（鼠标移入热区再接管）
    applyPassThrough();
    if (mode === 'panel') {
      setTimeout(() => { try { textInput.focus({ preventScroll: true }); } catch (e) {} }, 200);
      flushAsk();
    }
  }

  function openPanel() {
    if (mode === 'panel') return;
    setMode('panel');
    sendToAvatar({ action: 'activate' });
  }

  function closePanel() {
    if (mode === 'ball') return;
    setMode('ball');
  }

  // ---------- P1：拖动转发 ----------
  // 从 company.html avCanDrag 移植：按钮/输入框/文本不参与拖动。
  function canDrag(target, clientX) {
    if (!target || !target.closest) return false;
    if (target.closest('button, input, textarea, a, select, label, .bubbles')) return false;
    if (mode === 'panel') {
      // 面板态：右栏 216px 人物区（头像/全身）整列可拖，用来把数字人挪到屏幕任意位置；
      // 左栏对话区不拖，避免在气泡/输入条上误拖窗口
      return clientX >= window.innerWidth - 216;
    }
    return true;
  }

  function initDrag() {
    body.addEventListener('pointerdown', (e) => {
      if (!canDrag(e.target, e.clientX)) return;
      // 不再用 setPointerCapture：窗口移动/智能穿透切换会让它失效，
      // 导致 pointerup 丢失、拖动状态卡住、窗口一直黏着鼠标。
      // 逐帧定位已移到主进程轮询真实屏幕光标，这里只报告开始/结束。
      drag = { sx: e.screenX, sy: e.screenY, moved: false };
      if (api) api.dragStart();
    });
    body.addEventListener('pointermove', (e) => {
      if (!drag || drag.moved) return;
      // 5px 阈值只用来判定"这次算拖动"，好抑制随后的误展开；
      // 窗口位置的主计算已不依赖这里的坐标。
      const dx = e.screenX - drag.sx;
      const dy = e.screenY - drag.sy;
      if (Math.abs(dx) + Math.abs(dy) > 5) drag.moved = true;
    });
    function finishDrag() {
      if (!drag) return;
      const moved = drag.moved;
      drag = null;
      if (moved) dragEndAt = Date.now();
      // 无论是否真移动，都结束主进程的拖动轮询，避免黏住
      if (api) api.dragEnd();
    }
    // 挂在 window 上：只要在窗口内抬起都能收到，比 setPointerCapture 可靠
    window.addEventListener('pointerup', finishDrag);
    window.addEventListener('pointercancel', finishDrag);
  }

  // ---------- P2：智能穿透 ----------
  // 默认 setIgnoreMouseEvents(true,{forward:true})：鼠标事件穿透到桌面，
  // 但 pointermove 仍转发给页面。页面判断 hover 到热区就切回接收。
  function applyPassThrough() {
    if (!api) return;
    const shouldIgnore = mode === 'ball' && !hovering && !drag;
    api.setPassThrough(shouldIgnore);
  }

  function initHover() {
    body.addEventListener('pointermove', (e) => {
      if (mode !== 'ball' || drag) return;
      // 收起态整个 240×430 竖窗就是全身小人热区（无圆球边框），悬停即接管鼠标，
      // 这样双击才能落到宿主层；移出窗口恢复穿透。
      const r = body.getBoundingClientRect();
      const inside = e.clientX >= r.left && e.clientX <= r.right
        && e.clientY >= r.top && e.clientY <= r.bottom;
      if (inside !== hovering) {
        hovering = inside;
        applyPassThrough();
      }
    });
    body.addEventListener('pointerleave', () => {
      if (hovering) { hovering = false; applyPassThrough(); }
    });
  }

  // ---------- P0：iframe 消息 ----------
  window.addEventListener('message', (event) => {
    const d = event.data || {};
    if (d.source !== 'xldrivers') return;

    switch (d.action) {
      case 'ready':
        ready = true;
        sendToAvatar({ action: 'theme', theme });
        sendToAvatar({ action: 'mode', mode });
        if (view === 'full') sendToAvatar({ action: 'view', view: 'full' });
        flushAsk();
        log('iframe ready');
        break;
      case 'transparent':
        // 收起态无圆球外壳/边框，人物始终完整显示，不需要改透明度
        break;
      case 'status':
        // status 文案里"就绪"代表真正可对话
        if (/就绪/.test(String(d.text || ''))) { ready = true; flushAsk(); }
        emitBar({ kind: 'status', text: d.text || '', error: d.kind === 'error' });
        break;
      case 'subtitle':
        // 流式回答实时字幕（与面板气泡并存）：顶端悬浮条里跟着显示
        emitBar({ kind: 'stream', text: d.text || '' });
        break;
      case 'view':
        view = d.view === 'full' ? 'full' : 'head';
        viewBtn.textContent = view === 'full' ? '头像' : '全身';
        break;
      case 'userText':
        setTyping(false);
        addBubble('me', d.text);
        emitBar({ kind: 'user', text: d.text });
        setTyping(true);
        break;
      case 'reply':
        setTyping(false);
        addBubble('avatar', d.text);
        emitBar({ kind: 'reply', text: d.text });
        break;
      case 'rec':
        emitBar({ kind: 'rec', on: !!d.on });
        break;
      case 'tap':
        // 单击不再展开面板（改成双击全身小人），iframe 里的 tap 一律忽略
        break;
      default:
        break;
    }
  });

  // ---------- 事件绑定 ----------
  function bindUI() {
    // 双击全身小人展开文字输入/聊天面板；拖完那一下 click/dblclick 吞掉，避免误展开
    body.addEventListener('dblclick', (e) => {
      if (mode !== 'ball') return;
      if (drag || Date.now() - dragEndAt < 600) return;
      if (e.target && e.target.closest && e.target.closest('button, input')) return;
      openPanel();
    });

    sendBtn.addEventListener('click', (e) => { e.stopPropagation(); submit(); });
    textInput.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' && !e.isComposing) { e.preventDefault(); submit(); }
    });
    textInput.addEventListener('pointerdown', (e) => e.stopPropagation());

    // 顶部麦克风条点胶囊、或全局 Ctrl 热键（主进程轮询 /api/hotkey）都通过 IPC 中继到这里切麦克风；
    function toggleMic() {
      sendToAvatar({ action: 'mic' });
    }
    if (api && api.onToggleMic) api.onToggleMic(toggleMic);

    viewBtn.addEventListener('click', (e) => {
      e.stopPropagation();
      sendToAvatar({ action: 'view', view: view === 'full' ? 'head' : 'full' });
    });

    interruptBtn.addEventListener('click', (e) => {
      e.stopPropagation();
      sendToAvatar({ action: 'interrupt' });
      setTyping(false);
    });

    collapseBtn.addEventListener('click', (e) => { e.stopPropagation(); closePanel(); });

    // 键盘只留 Esc 收起面板；麦克风开关改由全局 Ctrl 热键处理（任意窗口/浏览器都生效），
    // 空格键不再监听，输入框和其它软件里都是普通空格
    document.addEventListener('keydown', (e) => {
      if (e.key === 'Escape' && mode === 'panel') closePanel();
    });
  }

  async function boot() {
    if (!api) { log('错误：desktopAPI 未注入，检查 preload.js'); return; }
    state = await api.getState();
    avatarUrl = await api.getAvatarUrl();
    theme = state.theme === 'light' ? 'light' : 'dark';
    mode = state.mode === 'panel' ? 'panel' : 'ball';
    applyTheme();
    // 与 setMode() 保持一致：启动即 panel 时也必须切 mode-panel，
    // 否则 host.css 的右栏避让不生效，人物 iframe 铺满窗口挡住聊天框。
    body.classList.toggle('mode-ball', mode === 'ball');
    body.classList.toggle('mode-panel', mode === 'panel');
    panel.classList.toggle('hidden', mode !== 'panel');

    initDrag();
    initHover();
    bindUI();

    iframe.src = buildSrc();
    // P2：初始穿透状态（圆球态默认穿透）
    applyPassThrough();
    log('加载', iframe.src, 'mode=', mode);
  }

  boot();
})();
