// 顶部麦克风条（Skydive 式）：居中麦克风胶囊 + 状态 + 对话字幕。
// 麦克风本体仍在数字人 iframe 里（MediaRecorder / ASR），这里只发切换请求，
// 接收宿主机中继来的状态与对话文字；字幕只读展示，不拦鼠标。

(function () {
  const api = window.desktopAPI;
  if (!api) return;

  const pill = document.getElementById('pill');
  const stateEl = document.getElementById('state');
  const userEl = document.getElementById('user');
  const replyEl = document.getElementById('reply');
  const noteEl = document.getElementById('note');

  const IDLE_HINT = '点击或按 Ctrl 说话';
  const HIDE_MS = 12000;
  const NOTE_MS = 4500;

  let recording = false;
  let hideTimer = 0;
  let noteTimer = 0;

  function setState(text, mode) {
    stateEl.textContent = text;
    pill.classList.toggle('rec', mode === 'rec');
    pill.classList.toggle('busy', mode === 'busy');
  }

  function clearHide() {
    if (hideTimer) { clearTimeout(hideTimer); hideTimer = 0; }
  }

  function hideCaptions() {
    clearHide();
    userEl.hidden = true;
    replyEl.hidden = true;
    userEl.textContent = '';
    replyEl.textContent = '';
  }

  function hideNote() {
    if (noteTimer) { clearTimeout(noteTimer); noteTimer = 0; }
    noteEl.hidden = true;
  }

  function showNote(text, isError, ms) {
    noteEl.textContent = text;
    noteEl.classList.toggle('err', !!isError);
    noteEl.hidden = false;
    if (noteTimer) clearTimeout(noteTimer);
    noteTimer = setTimeout(() => { noteEl.hidden = true; noteTimer = 0; }, ms || NOTE_MS);
  }

  function showUser(text) {
    userEl.textContent = '你：' + text;
    userEl.hidden = false;
  }

  function showReply(text, final) {
    const t = String(text || '');
    if (!t) {
      replyEl.hidden = true;
      replyEl.textContent = '';
      replyEl.classList.remove('more');
      return;
    }
    replyEl.hidden = false;
    replyEl.textContent = t;
    // 只有内容超过卡片高度时才在底部加渐隐，短句不要淡掉最后一行
    replyEl.classList.toggle('more', replyEl.scrollHeight > replyEl.clientHeight + 2);
    // 流式时跟到最新一句；定稿后回到开头，方便从头读整段
    replyEl.scrollTop = final ? 0 : replyEl.scrollHeight;
  }

  function hideLater(ms) {
    clearHide();
    hideTimer = setTimeout(() => { hideCaptions(); hideTimer = 0; }, ms);
  }

  function idle() {
    recording = false;
    setState(IDLE_HINT, '');
  }

  function handleStatus(text, isError) {
    const t = String(text || '').trim();
    if (!t) return;
    if (/正在听/.test(t)) { setState('正在听…', 'rec'); return; }
    if (/识别中/.test(t)) { setState('识别中…', 'busy'); return; }
    if (/思考中/.test(t)) { setState('思考中…', 'busy'); return; }
    if (/播报中/.test(t)) { setState('播报中…', 'busy'); return; }
    if (/已打断|已停止/.test(t)) {
      idle();
      if (!replyEl.hidden || !userEl.hidden) hideLater(2500);
      return;
    }
    if (/加载|初始化|预热/.test(t)) { if (!recording) setState('加载中…', 'busy'); return; }
    if (/已就绪|推理后端/.test(t)) { if (!recording) idle(); return; }
    if (isError || /没听清|无法打开麦克风|识别失败|启动失败|没答上来/.test(t)) {
      idle();
      showNote(t, true, 5000);
    }
  }

  function onEvent(ev) {
    if (!ev) return;
    switch (ev.kind) {
      case 'rec':
        recording = !!ev.on;
        if (recording) {
          clearHide();
          hideCaptions();
          hideNote();
          setState('正在听…', 'rec');
        } else {
          setState('识别中…', 'busy');
        }
        break;
      case 'user': {
        const t = String(ev.text || '').trim();
        if (!t) return;
        recording = false;
        clearHide();
        hideNote();
        showReply('', false);
        showUser(t);
        setState('思考中…', 'busy');
        break;
      }
      case 'stream': {
        const t = String(ev.text || '');
        clearHide();
        if (!t) { showReply('', false); setState('思考中…', 'busy'); return; }
        showReply(t, false);
        setState('播报中…', 'busy');
        break;
      }
      case 'reply': {
        const t = String(ev.text || '').trim();
        if (t) showReply(t, true);
        idle();
        if (t || !replyEl.hidden) hideLater(HIDE_MS);
        break;
      }
      case 'status':
        handleStatus(ev.text, !!ev.error);
        break;
      default:
        break;
    }
  }

  // ---- 胶囊矩形上报（供操作校验识别真正会挡鼠标的区域）----
  // cover = 胶囊 + 当前可见字幕的并集矩形，供任务截图把整个数字人悬浮层盖掉
  function reportPillRect() {
    const r = pill.getBoundingClientRect();
    let l = r.left, t = r.top, rt = r.right, b = r.bottom;
    for (const el of [noteEl, userEl, replyEl]) {
      if (!el || el.hidden) continue;
      const c = el.getBoundingClientRect();
      if (c.width < 2 || c.height < 2) continue;
      l = Math.min(l, c.left);
      t = Math.min(t, c.top);
      rt = Math.max(rt, c.right);
      b = Math.max(b, c.bottom);
    }
    api.reportPillRect({
      left: r.left, top: r.top, width: r.width, height: r.height,
      cover: { left: l, top: t, width: rt - l, height: b - t },
    });
  }
  if (window.ResizeObserver) {
    const ro = new ResizeObserver(reportPillRect);
    ro.observe(pill);
    for (const el of [noteEl, userEl, replyEl]) ro.observe(el);
  }
  window.addEventListener('resize', reportPillRect);
  reportPillRect();

  // ---- 鼠标穿透：只有悬停在胶囊上才让 Electron 接管鼠标 ----
  let hovering = false;
  function setHover(on) {
    if (on === hovering) return;
    hovering = on;
    api.setBarHover(on);
  }
  window.addEventListener('pointermove', (e) => {
    const r = pill.getBoundingClientRect();
    setHover(e.clientX >= r.left && e.clientX <= r.right && e.clientY >= r.top && e.clientY <= r.bottom);
  });
  window.addEventListener('pointerleave', () => setHover(false));
  window.addEventListener('blur', () => setHover(false));

  // ---- 点击胶囊：开关麦克风 ----
  // 键盘不在这里监听：麦克风条窗口不可聚焦（主进程 focusable:false）；
  // 键盘开关改为主进程轮询 /api/hotkey 的全局 Ctrl 热键（任意窗口/浏览器都生效）。
  pill.addEventListener('pointerdown', (e) => {
    if (e.button !== 0) return;
    e.preventDefault();
    if (api.requestMicToggle) api.requestMicToggle();
  });

  api.onBarEvent(onEvent);
  setState(IDLE_HINT, '');
})();
