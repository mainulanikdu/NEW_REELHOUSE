'use strict';

(() => {
  const $ = (id) => document.getElementById(id);

  const OP_META = {
    reframe: { label: '9:16 Reframe', tone: 'reframe' },
    cut_range: { label: 'Cut Range', tone: 'cut_range' },
    shorten_segment: { label: 'Intro / Outro', tone: 'shorten_segment' },
    overlay_text: { label: 'Text Overlay', tone: 'overlay_text' },
    captions: { label: 'Captions', tone: 'captions' },
  };

  const TEXT_STYLES = [
    ['bold-yellow', 'Bold yellow'],
    ['white-box', 'White box'],
    ['plain', 'Plain white'],
  ];

  const DEFAULTS = {
    reframe: () => ({ op: 'reframe', aspect: '9:16', mode: 'crop' }),
    cut_range: () => ({ op: 'cut_range', start: 0, end: 2 }),
    shorten_segment: () => ({
      op: 'shorten_segment',
      segment: 'intro',
      target_duration_s: 2,
      keep: '',
      boundary: '',
    }),
    overlay_text: () => ({
      op: 'overlay_text',
      text: '',
      at: 0,
      duration: 2.5,
      style: 'bold-yellow',
      max_words_per_line: 4,
    }),
    captions: () => ({
      op: 'captions',
      source: 'manual',
      style: 'bold-yellow',
      max_words_per_line: 4,
      segments: [{ start: 0, end: 2, text: '' }],
    }),
  };

  const PRESETS = {
    'vertical-hook': () => [
      { op: 'reframe', aspect: '9:16', mode: 'crop' },
      { op: 'overlay_text', text: 'Watch until the end', at: 0, duration: 2.5, style: 'bold-yellow', max_words_per_line: 4 },
    ],
    'trim-intro': () => [
      { op: 'shorten_segment', segment: 'intro', target_duration_s: 2, keep: 'last', boundary: '' },
    ],
    'caption-reel': () => [
      { op: 'reframe', aspect: '9:16', mode: 'crop' },
      {
        op: 'captions',
        source: 'manual',
        style: 'white-box',
        max_words_per_line: 4,
        segments: [
          { start: 0, end: 2, text: 'First hook line' },
          { start: 2, end: 4, text: 'Key takeaway here' },
        ],
      },
    ],
  };

  const state = {
    authMode: 'none', // 'supabase' | 'api_key' | 'none'
    authTab: 'login', // 'login' | 'signup'
    user: null,
    token: '',
    connected: false,
    authRequired: false,
    ffmpegVersion: '',
    maxUploadMb: 500,
    videoFile: null,
    sourceURL: '',
    sourceDuration: 0,
    sourceWidth: 0,
    sourceHeight: 0,
    outputURL: '',
    outputBlob: null,
    previewMode: 'source',
    ops: [],
    opErrors: {},
    jobId: '',
    jobStatus: '',
    busy: false,
    activeXhr: null,
    pollTimer: null,
    pollEpoch: 0,
    pollFailures: 0,
    elapsedTimer: null,
    jobStartedAt: 0,
    fieldSeq: 0,
  };

  // --- Utilities & Toasts ---
  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function showToast(message, type = 'info', durationMs = 3600) {
    const stack = $('toastStack');
    if (!stack || !message) return;
    const toast = el('div', `toast ${type}`);
    const body = el('div', 'toast-body');
    body.append(el('span', 'toast-dot'), el('span', '', message));
    const closeBtn = el('button', 'toast-close', '×');
    closeBtn.type = 'button';
    closeBtn.setAttribute('aria-label', 'Dismiss notification');
    const dismiss = () => toast.remove();
    closeBtn.addEventListener('click', dismiss);
    toast.append(body, closeBtn);
    stack.append(toast);
    if (stack.children.length > 4) {
      stack.firstElementChild.remove();
    }
    if (durationMs > 0) {
      setTimeout(dismiss, durationMs);
    }
  }

  function formatTime(sec) {
    if (!Number.isFinite(sec) || sec < 0) return '00:00.0';
    const m = Math.floor(sec / 60);
    const s = sec - m * 60;
    return `${String(m).padStart(2, '0')}:${s.toFixed(1).padStart(4, '0')}`;
  }

  function formatElapsed(ms) {
    const total = Math.max(0, Math.floor(ms / 1000));
    const m = Math.floor(total / 60);
    const s = total % 60;
    return `${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}`;
  }

  function formatBytes(bytes) {
    if (!Number.isFinite(bytes) || bytes <= 0) return '0 MB';
    return `${(bytes / 1048576).toFixed(1)} MB`;
  }

  function gcd(a, b) {
    let x = Math.abs(Math.round(a));
    let y = Math.abs(Math.round(b));
    while (y) {
      [x, y] = [y, x % y];
    }
    return x || 1;
  }

  function aspectLabel(w, h) {
    if (!w || !h) return '';
    const d = gcd(w, h);
    const rw = w / d;
    const rh = h / d;
    if (rw <= 21 && rh <= 21) return `${rw}:${rh}`;
    return `${(w / h).toFixed(2)}:1`;
  }

  function activeVideo() {
    return state.previewMode === 'output' && state.outputURL ? $('outputVideo') : $('sourceVideo');
  }

  function currentPlayhead() {
    const v = $('sourceVideo');
    if (!state.sourceURL || !Number.isFinite(v.currentTime)) return null;
    return Math.round(v.currentTime * 10) / 10;
  }

  function parseApiError(data, status) {
    return (
      data?.message ||
      data?.details?.map?.((d) => `${d.loc}: ${d.msg}`).join('\n') ||
      data?.detail ||
      data?.error ||
      `HTTP ${status}`
    );
  }

  async function apiFetch(path, opts = {}) {
    const headers = { ...(opts.headers || {}) };
    if (state.token) {
      headers.Authorization = `Bearer ${state.token}`;
    }
    const res = await fetch(path, {
      ...opts,
      headers,
      credentials: 'same-origin',
      cache: 'no-store',
    });
    if (!res.ok) {
      let data;
      try {
        data = await res.json();
      } catch {
        // non-JSON response
      }
      if (res.status === 401 && state.authMode === 'supabase' && state.user && !path.startsWith('/auth/')) {
        handleSessionExpired();
      }
      const err = new Error(parseApiError(data, res.status));
      err.status = res.status;
      throw err;
    }
    return res;
  }

  // --- Auth & Workspace Visibility ---
  function setAuthDrawer(open) {
    if (state.authMode === 'supabase') {
      $('authDrawer').hidden = true;
      $('connToggle').setAttribute('aria-expanded', 'false');
      return;
    }
    $('authDrawer').hidden = !open;
    $('connToggle').setAttribute('aria-expanded', open ? 'true' : 'false');
    if (open && !state.connected) {
      setTimeout(() => $('apiKeyInput').focus(), 20);
    }
  }

  function updateConnectionUI(ok, label, message = '', isError = false) {
    state.connected = ok;
    const dot = $('connDot');
    dot.className = 'status-dot ' + (ok ? 'ok' : isError ? 'bad' : 'warn');
    $('connLabel').textContent = label;
    const msgEl = $('authMessage');
    msgEl.textContent = message;
    msgEl.className = 'inline-feedback ' + (ok ? 'success' : isError ? 'error' : '');
    $('disconnectBtn').hidden = !(ok && state.authMode === 'api_key');
    $('connChevron').hidden = state.authMode === 'supabase';
    syncControls();
  }

  function setAuthTab(tab) {
    state.authTab = tab;
    const isSignup = tab === 'signup';
    $('tabLogin').classList.toggle('active', !isSignup);
    $('tabLogin').setAttribute('aria-selected', !isSignup ? 'true' : 'false');
    $('tabSignup').classList.toggle('active', isSignup);
    $('tabSignup').setAttribute('aria-selected', isSignup ? 'true' : 'false');
    $('authGateTitle').textContent = isSignup ? 'Create your studio account' : 'Welcome to REELHOUSE';
    $('authGateSubtitle').textContent = isSignup
      ? 'Start rendering 9:16 reels, trims, and captions for free.'
      : 'Sign in to access your cloud video rendering workspace.';
    $('authPasswordInput').autocomplete = isSignup ? 'new-password' : 'current-password';
    $('authPasswordInput').placeholder = isSignup ? 'Choose a strong password (8+ chars)' : 'Enter your password';
    $('authPasswordHint').hidden = !isSignup;
    $('authSubmitLabel').textContent = isSignup ? 'Create account' : 'Sign in';
    $('authFormError').textContent = '';
    $('authFormSuccess').textContent = '';
  }

  function applyAuthenticatedWorkspace(user) {
    state.user = user;
    $('bootState').hidden = true;
    $('authGate').hidden = true;
    $('workspaceMain').hidden = false;

    const shortVer = (state.ffmpegVersion || '').split('-')[0];
    if (state.authMode === 'supabase' && user) {
      $('userPill').hidden = false;
      $('userEmail').textContent = user.email || 'Account';
      $('userAvatar').textContent = (user.email || 'U').charAt(0).toUpperCase();
      updateConnectionUI(true, shortVer ? `FFmpeg ${shortVer}` : 'Engine Ready');
    } else {
      $('userPill').hidden = true;
    }
    fetchRecentJobs();
  }

  function showSupabaseAuthGate() {
    state.user = null;
    state.connected = false;
    $('bootState').hidden = true;
    $('workspaceMain').hidden = true;
    $('authDrawer').hidden = true;
    $('userPill').hidden = true;
    $('authGate').hidden = false;
    updateConnectionUI(false, 'Sign in required', '', false);
    setTimeout(() => $('authEmailInput').focus(), 20);
  }

  function handleSessionExpired() {
    stopPolling();
    stopElapsedTimer();
    state.busy = false;
    showSupabaseAuthGate();
    showToast('Your session expired. Please sign in again.', 'error');
  }

  async function bootstrapApp() {
    try {
      const cfgRes = await fetch('/auth/config', { cache: 'no-store' });
      const cfg = await cfgRes.json();
      state.authMode = cfg.auth_mode || 'none';
      state.authRequired = Boolean(cfg.auth_required);
      state.ffmpegVersion = cfg.ffmpeg || '';
      if (cfg.max_upload_mb) {
        state.maxUploadMb = cfg.max_upload_mb;
        $('dropzoneSub').textContent = `MP4 or MOV · Up to ${cfg.max_upload_mb} MB · H.264 / AAC`;
      }

      if (state.authMode === 'supabase') {
        const meRes = await fetch('/auth/me', { credentials: 'same-origin', cache: 'no-store' });
        const me = await meRes.json();
        if (me.authenticated && me.user) {
          applyAuthenticatedWorkspace(me.user);
        } else {
          showSupabaseAuthGate();
        }
        return;
      }

      $('bootState').hidden = true;
      $('authGate').hidden = true;
      $('workspaceMain').hidden = false;
      await probeEngine(false);
    } catch (err) {
      $('bootState').hidden = true;
      $('workspaceMain').hidden = false;
      updateConnectionUI(false, 'Engine offline', err.message, true);
      showToast('Could not connect to REELHOUSE server.', 'error');
    }
  }

  async function probeEngine(manual = false) {
    if (manual) {
      const key = $('apiKeyInput').value.trim();
      if (state.authRequired && !key) {
        updateConnectionUI(false, 'API key required', 'Paste your API_KEY to connect.', true);
        return;
      }
      state.token = key;
    }

    $('connectBtn').disabled = true;
    try {
      const res = await apiFetch('/health');
      const data = await res.json();
      if (data.status !== 'ok') {
        throw new Error(data.message || 'Renderer unavailable');
      }
      state.ffmpegVersion = data.ffmpeg || '';
      state.authRequired = data.auth_required !== false;
      $('apiKeyInput').value = '';
      $('apiKeyInput').type = 'password';
      $('toggleKeyBtn').textContent = 'Show';

      const shortVer = state.ffmpegVersion.split('-')[0];
      const chipLabel = state.authRequired
        ? `Connected · FFmpeg ${shortVer}`
        : `Local Engine · FFmpeg ${shortVer}`;
      const detailMsg = state.authRequired
        ? `Authenticated. FFmpeg ${state.ffmpegVersion} is ready.`
        : `Running in local no-auth mode. FFmpeg ${state.ffmpegVersion} is ready.`;

      $('authHint').textContent = state.authRequired
        ? 'Authenticate with your Render API key. Credentials stay in tab memory only and are never saved to browser storage.'
        : 'Server is running in local no-auth mode (REELHOUSE_ALLOW_NO_AUTH=1). No API key is needed.';

      updateConnectionUI(true, chipLabel, detailMsg, false);
      setAuthDrawer(false);
      if (manual) showToast('Connected to render engine.', 'success');
      fetchRecentJobs();
    } catch (err) {
      state.token = '';
      if (!manual && err.status === 401) {
        state.authRequired = true;
        updateConnectionUI(false, 'Connect API key', 'Enter your API_KEY to unlock rendering.', false);
        setAuthDrawer(true);
      } else {
        updateConnectionUI(false, 'Not connected', err.message, true);
        if (manual) {
          setAuthDrawer(true);
          showToast(err.message, 'error');
        }
      }
    } finally {
      $('connectBtn').disabled = false;
    }
  }

  async function submitSupabaseAuth(e) {
    e.preventDefault();
    $('authFormError').textContent = '';
    $('authFormSuccess').textContent = '';

    const email = $('authEmailInput').value.trim();
    const password = $('authPasswordInput').value;
    if (!email || !/^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(email)) {
      $('authFormError').textContent = 'Enter a valid email address.';
      return;
    }
    if (state.authTab === 'signup' && password.length < 8) {
      $('authFormError').textContent = 'Password must be at least 8 characters.';
      return;
    }
    if (!password) {
      $('authFormError').textContent = 'Enter your password.';
      return;
    }

    const btn = $('authSubmitBtn');
    btn.disabled = true;
    btn.classList.add('is-loading');

    try {
      const endpoint = state.authTab === 'signup' ? '/auth/signup' : '/auth/login';
      const res = await apiFetch(endpoint, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ email, password }),
      });
      const data = await res.json();

      if (data.authenticated && data.user) {
        $('authPasswordInput').value = '';
        applyAuthenticatedWorkspace(data.user);
        showToast(
          state.authTab === 'signup'
            ? `Account created! Welcome, ${data.user.email}.`
            : `Signed in as ${data.user.email}.`,
          'success'
        );
      } else if (data.needs_email_confirmation) {
        $('authPasswordInput').value = '';
        $('authFormSuccess').textContent =
          'Account created! Check your email inbox for a confirmation link, then sign in.';
        showToast('Check your email to verify your account.', 'info', 5000);
        setAuthTab('login');
        $('authFormSuccess').textContent =
          'Account created! Check your email inbox for a confirmation link, then sign in.';
      }
    } catch (err) {
      $('authFormError').textContent = err.message;
    } finally {
      btn.disabled = false;
      btn.classList.remove('is-loading');
    }
  }

  async function handleLogout() {
    try {
      await apiFetch('/auth/logout', { method: 'POST' });
    } catch {
      // clear locally regardless
    }
    if (state.activeXhr) state.activeXhr.abort();
    stopPolling();
    stopElapsedTimer();
    state.busy = false;
    clearOutput();
    state.jobId = '';
    state.jobStatus = '';
    $('jobIdLabel').textContent = 'No active job';
    $('recentJobsList').replaceChildren();
    setProgress('idle', 0, 'Load a video and configure edits to export.', false);
    showSupabaseAuthGate();
    showToast('Signed out.', 'info');
  }

  // --- Recent Renders History ---
  async function fetchRecentJobs() {
    if (!state.connected) return;
    try {
      const res = await apiFetch('/v1/render-jobs');
      const data = await res.json();
      renderRecentJobs(data.jobs || []);
    } catch {
      // non-fatal
    }
  }

  function renderRecentJobs(jobs) {
    const list = $('recentJobsList');
    list.replaceChildren();
    if (!jobs.length) return;

    jobs.slice(0, 6).forEach((job) => {
      const row = el('div', 'recent-job-item');
      const meta = el('div', 'recent-job-meta');
      meta.append(
        el('span', 'recent-job-id', job.job_id),
        el('span', 'state-badge', job.status)
      );
      meta.lastElementChild.dataset.state = job.status;
      if (job.duration_s) {
        meta.append(el('span', 'recent-job-dur', `${Number(job.duration_s).toFixed(1)}s`));
      }

      const loadBtn = el('button', 'btn btn-ghost btn-xs', 'Load');
      loadBtn.type = 'button';
      loadBtn.disabled = state.busy;
      loadBtn.addEventListener('click', () => {
        $('existingIdInput').value = job.job_id;
        loadExistingJob();
      });

      row.append(meta, loadBtn);
      list.append(row);
    });
  }

  // --- Preview, Orientation & Timeline ---
  function updateOrientation() {
    const v = activeVideo();
    const hasMedia = state.previewMode === 'output' ? Boolean(state.outputURL) : Boolean(state.sourceURL);
    if (hasMedia && v.videoWidth > 0 && v.videoHeight > 0 && v.videoHeight > v.videoWidth) {
      $('viewport').dataset.orientation = 'portrait';
    } else {
      $('viewport').dataset.orientation = 'landscape';
    }
  }

  function updateTimecode() {
    const v = activeVideo();
    const hasMedia = state.previewMode === 'output' ? Boolean(state.outputURL) : Boolean(state.sourceURL);
    if (!hasMedia || !Number.isFinite(v.duration)) {
      $('timecodeReadout').textContent = '00:00.0 / 00:00.0';
      $('timelinePlayhead').style.left = '0%';
      return;
    }
    const cur = Number.isFinite(v.currentTime) ? v.currentTime : 0;
    $('timecodeReadout').textContent = `${formatTime(cur)} / ${formatTime(v.duration)}`;

    if (state.previewMode === 'source' && state.sourceDuration > 0) {
      const pct = Math.max(0, Math.min(100, (cur / state.sourceDuration) * 100));
      $('timelinePlayhead').style.left = `${pct}%`;
      $('timelineBar').setAttribute('aria-valuenow', String(Math.round(pct)));
    }
  }

  function renderTimelineMarkers() {
    const root = $('timelineMarkers');
    root.replaceChildren();
    const dur = state.sourceDuration;
    if (!dur || dur <= 0) return;

    const addMarker = (type, start, end) => {
      if (!Number.isFinite(start) || !Number.isFinite(end) || end <= start) return;
      const left = Math.max(0, Math.min(100, (start / dur) * 100));
      const right = Math.max(left, Math.min(100, (end / dur) * 100));
      const bar = el('div', `tl-marker ${type}`);
      bar.style.left = `${left}%`;
      bar.style.width = `${Math.max(0.8, right - left)}%`;
      root.append(bar);
    };

    for (const op of state.ops) {
      if (op.op === 'cut_range') {
        addMarker('cut_range', Number(op.start), Number(op.end));
      } else if (op.op === 'shorten_segment') {
        if (op.segment === 'intro' && op.boundary !== '') {
          addMarker('shorten_segment', 0, Number(op.boundary));
        } else if (op.segment === 'outro' && op.boundary !== '') {
          addMarker('shorten_segment', Number(op.boundary), dur);
        }
      } else if (op.op === 'overlay_text') {
        addMarker('overlay_text', Number(op.at), Number(op.at) + Number(op.duration));
      } else if (op.op === 'captions') {
        for (const seg of op.segments || []) {
          addMarker('captions', Number(seg.start), Number(seg.end));
        }
      }
    }
  }

  function updateFileMeta() {
    if (!state.videoFile) {
      $('timelineWrap').hidden = true;
      $('replaceFileBtn').hidden = true;
      $('removeFileBtn').hidden = true;
      return;
    }
    $('timelineWrap').hidden = false;
    $('replaceFileBtn').hidden = false;
    $('removeFileBtn').hidden = false;
    $('fileMetaPrimary').textContent = state.videoFile.name;

    const parts = [formatBytes(state.videoFile.size)];
    if (state.sourceWidth && state.sourceHeight) {
      const ar = aspectLabel(state.sourceWidth, state.sourceHeight);
      parts.push(`${state.sourceWidth}×${state.sourceHeight}${ar ? ` (${ar})` : ''}`);
    }
    if (state.sourceDuration > 0) {
      parts.push(`${state.sourceDuration.toFixed(1)}s`);
    }
    $('fileMetaSpecs').textContent = parts.join(' · ');
  }

  function showPreview(mode) {
    state.previewMode = mode === 'output' && state.outputURL ? 'output' : 'source';
    const isSource = state.previewMode === 'source';

    $('sourceVideo').hidden = !isSource || !state.sourceURL;
    $('outputVideo').hidden = isSource || !state.outputURL;
    $('dropzone').hidden = Boolean(isSource ? state.sourceURL : state.outputURL);

    $('sourceTab').classList.toggle('active', isSource);
    $('sourceTab').setAttribute('aria-selected', isSource ? 'true' : 'false');
    $('outputTab').classList.toggle('active', !isSource);
    $('outputTab').setAttribute('aria-selected', !isSource ? 'true' : 'false');

    if (isSource) {
      $('outputVideo').pause();
    } else {
      $('sourceVideo').pause();
    }

    updateOrientation();
    updateTimecode();
  }

  function selectFile(file) {
    $('fileError').textContent = '';
    if (!file) return;
    if (!/\.(mp4|mov)$/i.test(file.name)) {
      $('fileError').textContent = 'Unsupported format. Please select an MP4 or MOV video.';
      showToast('Unsupported video format. Choose MP4 or MOV.', 'error');
      return;
    }
    if (state.maxUploadMb > 0 && file.size > state.maxUploadMb * 1048576) {
      const msg = `File is ${formatBytes(file.size)}; maximum upload size is ${state.maxUploadMb} MB.`;
      $('fileError').textContent = msg;
      showToast(msg, 'error');
      return;
    }
    if (state.sourceURL) URL.revokeObjectURL(state.sourceURL);
    state.videoFile = file;
    state.sourceURL = URL.createObjectURL(file);
    state.sourceDuration = 0;
    state.sourceWidth = 0;
    state.sourceHeight = 0;
    $('sourceVideo').src = state.sourceURL;
    updateFileMeta();
    showPreview('source');
    renderOps();
    syncControls();
    showToast(`Loaded ${file.name} (${formatBytes(file.size)})`, 'info', 2600);
  }

  function clearSourceFile() {
    state.videoFile = null;
    $('fileInput').value = '';
    if (state.sourceURL) URL.revokeObjectURL(state.sourceURL);
    state.sourceURL = '';
    state.sourceDuration = 0;
    state.sourceWidth = 0;
    state.sourceHeight = 0;
    $('sourceVideo').removeAttribute('src');
    $('sourceVideo').load();
    $('fileError').textContent = '';
    updateFileMeta();
    showPreview('source');
    renderOps();
    syncControls();
  }

  function clearOutput() {
    if (state.outputURL) URL.revokeObjectURL(state.outputURL);
    state.outputURL = '';
    state.outputBlob = null;
    $('outputVideo').removeAttribute('src');
    $('outputVideo').load();
    showPreview('source');
    syncControls();
  }

  // --- Operations Pipeline Builder ---
  function nextId(prefix) {
    state.fieldSeq += 1;
    return `${prefix}_${state.fieldSeq}`;
  }

  function makeField({ label, obj, key, type = 'text', options = [], wide = false, captureTime = false, placeholder = '' }) {
    const wrap = el('div', `field${wide ? ' wide' : ''}`);
    const id = nextId(key);
    const labelRow = el('div', 'field-label-row');
    const lbl = el('label', '', label);
    lbl.htmlFor = id;
    labelRow.append(lbl);

    let input;
    if (type === 'select') {
      input = el('select');
      for (const [val, text] of options) {
        const opt = el('option', '', text);
        opt.value = val;
        input.append(opt);
      }
    } else if (type === 'textarea') {
      input = el('textarea');
      input.rows = 2;
      if (placeholder) input.placeholder = placeholder;
    } else {
      input = el('input');
      input.type = type;
      if (type === 'number') {
        input.min = '0';
        input.step = 'any';
      }
      if (placeholder) input.placeholder = placeholder;
    }

    input.id = id;
    input.value = obj[key] ?? '';

    const applyValue = () => {
      obj[key] = type === 'number' ? (input.value === '' ? '' : Number(input.value)) : input.value;
      updateJSON();
      renderTimelineMarkers();
    };

    input.addEventListener('input', applyValue);
    input.addEventListener('change', applyValue);

    if (captureTime && state.sourceURL) {
      const nowBtn = el('button', 'now-btn', 'Set now');
      nowBtn.type = 'button';
      nowBtn.title = 'Use current video playhead timestamp';
      nowBtn.addEventListener('click', () => {
        const t = currentPlayhead();
        if (t === null) return;
        input.value = String(t);
        applyValue();
      });
      labelRow.append(nowBtn);
    }

    wrap.append(labelRow, input);
    return wrap;
  }

  function makeIconBtn(label, svgMarkup, onClick, extraClass = '') {
    const btn = el('button', `icon-btn${extraClass ? ' ' + extraClass : ''}`);
    btn.type = 'button';
    btn.setAttribute('aria-label', label);
    btn.title = label;
    btn.innerHTML = svgMarkup;
    btn.addEventListener('click', onClick);
    return btn;
  }

  function renderOps() {
    const root = $('opsList');
    root.replaceChildren();

    state.ops.forEach((op, idx) => {
      const meta = OP_META[op.op];
      const errMsg = state.opErrors[idx] || '';
      const card = el('div', `op-card${errMsg ? ' has-error' : ''}`);
      card.dataset.opIndex = String(idx);

      const head = el('div', 'op-card-head');
      const title = el('div', 'op-card-title');
      title.append(
        el('span', 'op-index', String(idx + 1).padStart(2, '0')),
        el('span', `op-badge ${meta.tone}`, meta.label)
      );

      const tools = el('div', 'op-card-tools');
      const upBtn = makeIconBtn(
        'Move up',
        '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="m18 15-6-6-6 6"/></svg>',
        () => {
          [state.ops[idx - 1], state.ops[idx]] = [state.ops[idx], state.ops[idx - 1]];
          state.opErrors = {};
          renderOps();
        }
      );
      upBtn.disabled = idx === 0;

      const downBtn = makeIconBtn(
        'Move down',
        '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="m6 9 6 6 6-6"/></svg>',
        () => {
          [state.ops[idx + 1], state.ops[idx]] = [state.ops[idx], state.ops[idx + 1]];
          state.opErrors = {};
          renderOps();
        }
      );
      downBtn.disabled = idx === state.ops.length - 1;

      const removeBtn = makeIconBtn(
        'Remove operation',
        '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M18 6 6 18M6 6l12 12"/></svg>',
        () => {
          state.ops.splice(idx, 1);
          state.opErrors = {};
          renderOps();
        },
        'danger'
      );

      tools.append(upBtn, downBtn, removeBtn);
      head.append(title, tools);
      card.append(head);

      const grid = el('div', 'fields-grid');

      if (op.op === 'reframe') {
        grid.append(
          makeField({
            label: '9:16 output framing',
            obj: op,
            key: 'mode',
            type: 'select',
            options: [
              ['crop', 'Crop to fill (1080×1920)'],
              ['pad', 'Letterbox / fit with padding'],
            ],
            wide: true,
          })
        );
      } else if (op.op === 'cut_range') {
        grid.append(
          makeField({ label: 'Cut start (s)', obj: op, key: 'start', type: 'number', captureTime: true }),
          makeField({ label: 'Cut end (s)', obj: op, key: 'end', type: 'number', captureTime: true })
        );
      } else if (op.op === 'shorten_segment') {
        const segField = makeField({
          label: 'Segment',
          obj: op,
          key: 'segment',
          type: 'select',
          options: [
            ['intro', 'Intro'],
            ['outro', 'Outro'],
          ],
        });
        segField.querySelector('select').addEventListener('change', (e) => {
          op.segment = e.target.value;
          op.boundary = '';
          renderOps();
        });
        grid.append(
          segField,
          makeField({ label: 'Target length (s)', obj: op, key: 'target_duration_s', type: 'number' }),
          makeField({
            label: op.segment === 'intro' ? 'Intro ends at (s)' : 'Outro starts at (s)',
            obj: op,
            key: 'boundary',
            type: 'number',
            captureTime: true,
            placeholder: 'Auto scene detect',
          }),
          makeField({
            label: 'Keep portion',
            obj: op,
            key: 'keep',
            type: 'select',
            options: [
              ['', 'Default'],
              ['first', 'First part'],
              ['last', 'Last part'],
            ],
          })
        );
      } else if (op.op === 'overlay_text') {
        grid.append(
          makeField({
            label: 'Overlay text',
            obj: op,
            key: 'text',
            type: 'textarea',
            wide: true,
            placeholder: 'e.g. Stop scrolling — 3 quick tips',
          }),
          makeField({ label: 'Start at (s)', obj: op, key: 'at', type: 'number', captureTime: true }),
          makeField({ label: 'Duration (s)', obj: op, key: 'duration', type: 'number' }),
          makeField({ label: 'Text style', obj: op, key: 'style', type: 'select', options: TEXT_STYLES }),
          makeField({ label: 'Words / line', obj: op, key: 'max_words_per_line', type: 'number' })
        );
      } else if (op.op === 'captions') {
        grid.append(
          makeField({ label: 'Caption style', obj: op, key: 'style', type: 'select', options: TEXT_STYLES }),
          makeField({ label: 'Words / line', obj: op, key: 'max_words_per_line', type: 'number' })
        );
        const capWrap = el('div', 'field wide');
        const list = el('div', 'captions-list');

        op.segments.forEach((seg, j) => {
          const row = el('div', 'caption-row');
          const textField = makeField({
            label: `Caption #${j + 1}`,
            obj: seg,
            key: 'text',
            placeholder: 'Enter caption line…',
          });
          textField.classList.add('caption-text-field');

          const delCap = makeIconBtn(
            'Remove caption',
            '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M18 6 6 18M6 6l12 12"/></svg>',
            () => {
              op.segments.splice(j, 1);
              renderOps();
            },
            'danger'
          );

          row.append(
            makeField({ label: 'Start (s)', obj: seg, key: 'start', type: 'number', captureTime: true }),
            makeField({ label: 'End (s)', obj: seg, key: 'end', type: 'number', captureTime: true }),
            textField,
            delCap
          );
          list.append(row);
        });

        const addCapBtn = el('button', 'btn btn-secondary btn-sm add-caption-btn', '+ Add caption line');
        addCapBtn.type = 'button';
        addCapBtn.disabled = op.segments.length >= 200;
        addCapBtn.addEventListener('click', () => {
          if (op.segments.length >= 200) return;
          const prev = op.segments[op.segments.length - 1];
          const nextStart = prev && Number.isFinite(Number(prev.end)) ? Number(prev.end) : 0;
          op.segments.push({ start: nextStart, end: Number((nextStart + 2).toFixed(1)), text: '' });
          renderOps();
        });

        capWrap.append(list, addCapBtn);
        grid.append(capWrap);
      }

      card.append(grid);
      if (errMsg) {
        card.append(el('p', 'op-card-error', errMsg));
      }
      root.append(card);
    });

    $('opsEmpty').hidden = state.ops.length > 0;
    $('clearOpsBtn').hidden = state.ops.length === 0;
    $('opCount').textContent = `${state.ops.length} / 20`;
    $('opButtons')
      .querySelectorAll('button')
      .forEach((b) => {
        b.disabled = state.ops.length >= 20;
      });

    updateJSON();
    renderTimelineMarkers();
    syncControls();
  }

  function buildInstructions() {
    return {
      schema_version: '1.0',
      operations: state.ops.map((o) => {
        if (o.op !== 'shorten_segment') return o;
        const { boundary, keep, ...rest } = o;
        if (keep) rest.keep = keep;
        if (boundary !== '') {
          rest[o.segment === 'intro' ? 'segment_end_s' : 'segment_start_s'] = boundary;
        }
        return rest;
      }),
    };
  }

  function updateJSON() {
    $('jsonPreview').textContent = JSON.stringify(buildInstructions(), null, 2);
  }

  function validatePipeline() {
    state.opErrors = {};
    if (!state.videoFile) throw new Error('Select a source video first.');
    if (!state.ops.length) throw new Error('Add at least one operation to the pipeline.');

    const isNum = (v, min, max = Infinity) => typeof v === 'number' && Number.isFinite(v) && v >= min && v <= max;
    const isText = (v) => typeof v === 'string' && v.trim().length > 0 && v.length <= 200;

    let firstBad = -1;
    state.ops.forEach((o, i) => {
      let msg = '';
      if (o.op === 'cut_range') {
        if (!(isNum(o.start, 0) && isNum(o.end, 0) && o.end > o.start)) {
          msg = 'Cut end must be greater than cut start.';
        }
      } else if (o.op === 'shorten_segment') {
        if (!(isNum(o.target_duration_s, 0.001, 3600) && (o.boundary === '' || isNum(o.boundary, 0)))) {
          msg = 'Enter a valid positive target duration and optional boundary timestamp.';
        }
      } else if (o.op === 'overlay_text') {
        if (!isText(o.text)) {
          msg = 'Overlay text cannot be empty (max 200 characters).';
        } else if (!(isNum(o.at, 0) && isNum(o.duration, 0.001, 60) && Number.isInteger(o.max_words_per_line) && isNum(o.max_words_per_line, 1, 12))) {
          msg = 'Check start time, duration (0–60s), and words per line (1–12).';
        }
      } else if (o.op === 'captions') {
        if (!o.segments.length) {
          msg = 'Add at least one caption segment.';
        } else if (!o.segments.every((s) => isText(s.text) && isNum(s.start, 0) && isNum(s.end, 0) && s.end > s.start)) {
          msg = 'Every caption needs non-empty text and end > start.';
        } else if (!(Number.isInteger(o.max_words_per_line) && isNum(o.max_words_per_line, 1, 12))) {
          msg = 'Words per line must be an integer between 1 and 12.';
        }
      }
      if (msg) {
        state.opErrors[i] = msg;
        if (firstBad === -1) firstBad = i;
      }
    });

    if (firstBad !== -1) {
      renderOps();
      const card = $('opsList').querySelector(`[data-op-index="${firstBad}"]`);
      if (card) card.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
      throw new Error(`Fix Step ${String(firstBad + 1).padStart(2, '0')} before rendering.`);
    }
  }

  // --- Progress, Stepper & Elapsed Timer ---
  function startElapsedTimer() {
    stopElapsedTimer();
    state.jobStartedAt = Date.now();
    $('elapsedTimer').hidden = false;
    $('elapsedTimer').textContent = '00:00';
    state.elapsedTimer = setInterval(() => {
      $('elapsedTimer').textContent = formatElapsed(Date.now() - state.jobStartedAt);
    }, 1000);
  }

  function stopElapsedTimer() {
    if (state.elapsedTimer) {
      clearInterval(state.elapsedTimer);
      state.elapsedTimer = null;
    }
  }

  function updateStepper(phase) {
    const phaseMap = {
      idle: -1,
      uploading: 0,
      queued: 1,
      rendering: 2,
      completed: 3,
      failed: 2,
      error: 0,
    };
    const activeIdx = phaseMap[phase] ?? -1;

    $('stepper')
      .querySelectorAll('.step')
      .forEach((stepEl, idx) => {
        stepEl.classList.remove('active', 'done', 'failed');
        if (phase === 'completed') {
          stepEl.classList.add('done');
        } else if ((phase === 'failed' || phase === 'error') && idx === activeIdx) {
          stepEl.classList.add('failed');
        } else if (idx < activeIdx) {
          stepEl.classList.add('done');
        } else if (idx === activeIdx) {
          stepEl.classList.add('active');
        }
      });
  }

  function setProgress(phase, pct, message, indeterminate = false) {
    const clamped = Math.max(0, Math.min(100, Math.round(Number(pct) || 0)));
    const badge = $('jobStateBadge');
    badge.textContent = phase === 'idle' ? 'Ready' : phase;
    badge.dataset.state = phase;

    $('progressPercent').textContent = indeterminate ? '…' : `${clamped}%`;
    $('progressBar').style.width = `${clamped}%`;
    $('progressTrack').setAttribute('aria-valuenow', String(clamped));
    $('progressTrack').classList.toggle('indeterminate', Boolean(indeterminate));
    $('progressTrack').classList.toggle('done', phase === 'completed');
    $('progressTrack').classList.toggle('failed', phase === 'failed' || phase === 'error');
    $('jobMessage').textContent = message;
    updateStepper(phase);
  }

  function syncControls() {
    const canRender = state.connected && Boolean(state.videoFile) && state.ops.length > 0 && !state.busy;
    const renderBtn = $('renderBtn');
    renderBtn.disabled = !canRender;
    renderBtn.classList.toggle('is-loading', state.busy);
    $('renderBtnLabel').textContent = state.busy ? 'Rendering…' : 'Render Video';
    $('refreshBtn').disabled = !state.connected || !state.jobId || Boolean(state.activeXhr);
    $('loadJobBtn').disabled = !state.connected || state.busy;
    $('downloadBtn').disabled = !state.connected || state.jobStatus !== 'completed';
    $('cancelUploadBtn').hidden = !state.activeXhr;
    $('outputTab').disabled = !state.outputURL;

    let hint = 'Ready to render.';
    if (!state.connected) hint = 'Connect to the render engine to begin.';
    else if (!state.videoFile) hint = 'Drop or browse for an MP4 / MOV source video.';
    else if (!state.ops.length) hint = 'Add at least one edit operation above.';
    else if (state.busy) hint = 'Render in progress…';
    $('readinessHint').textContent = hint;
  }

  // --- Upload (XHR with real progress) & Resilient Polling ---
  function stopPolling() {
    state.pollEpoch += 1;
    clearTimeout(state.pollTimer);
    state.pollTimer = null;
  }

  function schedulePoll(epoch, delayMs = 1500) {
    clearTimeout(state.pollTimer);
    state.pollTimer = setTimeout(() => pollJob(epoch), delayMs);
  }

  function uploadWithProgress(formData, onProgress) {
    return new Promise((resolve, reject) => {
      const xhr = new XMLHttpRequest();
      state.activeXhr = xhr;
      syncControls();

      xhr.open('POST', '/v1/render-jobs');
      xhr.withCredentials = true;
      if (state.token) {
        xhr.setRequestHeader('Authorization', `Bearer ${state.token}`);
      }

      xhr.upload.onprogress = (ev) => {
        if (ev.lengthComputable && ev.total > 0) {
          onProgress(ev.loaded, ev.total);
        }
      };

      xhr.onload = () => {
        state.activeXhr = null;
        syncControls();
        let data;
        try {
          data = JSON.parse(xhr.responseText);
        } catch {
          data = null;
        }
        if (xhr.status >= 200 && xhr.status < 300) {
          resolve(data);
        } else {
          if (xhr.status === 401 && state.authMode === 'supabase') {
            handleSessionExpired();
          }
          reject(new Error(parseApiError(data, xhr.status)));
        }
      };

      xhr.onerror = () => {
        state.activeXhr = null;
        syncControls();
        reject(new Error('Network error while uploading video.'));
      };

      xhr.onabort = () => {
        state.activeXhr = null;
        syncControls();
        reject(new Error('Upload cancelled.'));
      };

      xhr.send(formData);
    });
  }

  async function loadOutput(epoch = state.pollEpoch) {
    if (state.outputBlob) return state.outputBlob;
    const res = await apiFetch(`/v1/render-jobs/${state.jobId}/output`);
    const blob = await res.blob();
    if (epoch !== state.pollEpoch) return null;
    state.outputBlob = blob;
    state.outputURL = URL.createObjectURL(blob);
    $('outputVideo').src = state.outputURL;
    showPreview('output');
    syncControls();
    return blob;
  }

  async function pollJob(epoch = state.pollEpoch) {
    if (!state.jobId || !state.connected || epoch !== state.pollEpoch) return;
    try {
      const res = await apiFetch(`/v1/render-jobs/${state.jobId}`);
      const job = await res.json();
      if (epoch !== state.pollEpoch) return;

      state.pollFailures = 0;
      state.jobStatus = job.status;
      $('jobIdLabel').textContent = state.jobId;
      $('jobError').textContent = job.error || '';

      if (job.status === 'queued') {
        setProgress('queued', 0, 'Queued — waiting for render worker…', true);
        state.busy = true;
        syncControls();
        schedulePoll(epoch, 1400);
      } else if (job.status === 'rendering') {
        const pct = Number(job.progress) || 0;
        const msg = pct === 0 ? 'Analyzing media & starting FFmpeg…' : `Rendering video (${pct}%)…`;
        setProgress('rendering', pct, msg, pct === 0);
        state.busy = true;
        syncControls();
        schedulePoll(epoch, 1400);
      } else if (job.status === 'completed') {
        state.busy = false;
        stopElapsedTimer();
        const durText = job.duration_s ? ` (${job.duration_s.toFixed(1)}s)` : '';
        setProgress('completed', 100, `Render complete${durText}. Loading preview…`, false);
        syncControls();
        fetchRecentJobs();
        if (!state.outputBlob) {
          await loadOutput(epoch);
          if (epoch === state.pollEpoch) {
            setProgress('completed', 100, `Ready to preview & download${durText}.`, false);
            showToast(`Render complete${durText} — ready to download.`, 'success');
          }
        }
      } else {
        state.busy = false;
        stopElapsedTimer();
        setProgress('failed', job.progress || 0, 'Rendering failed.', false);
        syncControls();
        fetchRecentJobs();
        showToast(job.error || 'Rendering failed.', 'error', 5000);
      }
    } catch (err) {
      if (epoch !== state.pollEpoch) return;
      state.pollFailures += 1;
      if (state.pollFailures <= 3 && err.status !== 401) {
        const waitMs = state.pollFailures * 1800;
        $('jobError').textContent = `Connection hiccup (${err.message}). Retrying (${state.pollFailures}/3)…`;
        schedulePoll(epoch, waitMs);
      } else {
        state.busy = false;
        stopElapsedTimer();
        $('jobError').textContent = `Status check failed: ${err.message}. Click Refresh status to retry.`;
        syncControls();
      }
    }
  }

  async function startRender() {
    $('formError').textContent = '';
    $('jobError').textContent = '';

    try {
      validatePipeline();
    } catch (err) {
      $('formError').textContent = err.message;
      showToast(err.message, 'error');
      return;
    }

    stopPolling();
    clearOutput();
    state.jobId = '';
    state.jobStatus = '';
    state.pollFailures = 0;
    state.busy = true;
    $('jobIdLabel').textContent = 'Uploading…';
    startElapsedTimer();
    setProgress('uploading', 0, 'Uploading source video…', false);
    syncControls();

    const formData = new FormData();
    formData.append('video', state.videoFile, state.videoFile.name);
    formData.append('instructions', JSON.stringify(buildInstructions()));
    const epoch = state.pollEpoch;

    try {
      const job = await uploadWithProgress(formData, (loaded, total) => {
        const pct = Math.round((loaded / total) * 100);
        setProgress('uploading', pct, `Uploading ${formatBytes(loaded)} / ${formatBytes(total)}…`, false);
      });
      if (epoch !== state.pollEpoch) return;
      state.jobId = job.job_id;
      state.jobStatus = job.status;
      $('existingIdInput').value = state.jobId;
      $('jobIdLabel').textContent = state.jobId;
      setProgress('queued', 0, 'Upload complete. Job queued…', true);
      await pollJob(epoch);
    } catch (err) {
      state.busy = false;
      stopElapsedTimer();
      $('jobIdLabel').textContent = 'No active job';
      $('formError').textContent = err.message;
      setProgress('error', 0, err.message, false);
      syncControls();
      showToast(err.message, 'error');
    }
  }

  // --- Event Listeners ---
  $('tabLogin').addEventListener('click', () => setAuthTab('login'));
  $('tabSignup').addEventListener('click', () => setAuthTab('signup'));
  $('authForm').addEventListener('submit', submitSupabaseAuth);
  $('toggleAuthPwdBtn').addEventListener('click', () => {
    const inp = $('authPasswordInput');
    const hidden = inp.type === 'password';
    inp.type = hidden ? 'text' : 'password';
    $('toggleAuthPwdBtn').textContent = hidden ? 'Hide' : 'Show';
  });
  $('logoutBtn').addEventListener('click', handleLogout);

  $('connToggle').addEventListener('click', () => {
    if (state.authMode === 'supabase') return;
    setAuthDrawer($('authDrawer').hidden);
  });

  $('toggleKeyBtn').addEventListener('click', () => {
    const inp = $('apiKeyInput');
    const hidden = inp.type === 'password';
    inp.type = hidden ? 'text' : 'password';
    $('toggleKeyBtn').textContent = hidden ? 'Hide' : 'Show';
  });

  $('connectBtn').addEventListener('click', () => probeEngine(true));
  $('apiKeyInput').addEventListener('keydown', (e) => {
    if (e.key === 'Enter') {
      e.preventDefault();
      probeEngine(true);
    }
  });

  $('disconnectBtn').addEventListener('click', () => {
    state.token = '';
    $('apiKeyInput').value = '';
    if (state.activeXhr) state.activeXhr.abort();
    stopPolling();
    stopElapsedTimer();
    state.busy = false;
    clearOutput();
    state.jobId = '';
    state.jobStatus = '';
    $('jobIdLabel').textContent = 'No active job';
    $('elapsedTimer').hidden = true;
    setProgress('idle', 0, 'Disconnected.', false);
    updateConnectionUI(false, 'Connect API key', 'Disconnected.', false);
    setAuthDrawer(true);
    showToast('Disconnected from renderer.', 'info');
  });

  // File drop & selection
  $('fileInput').addEventListener('change', (e) => selectFile(e.target.files[0]));
  $('dropzone').addEventListener('click', () => $('fileInput').click());
  $('dropzone').addEventListener('keydown', (e) => {
    if (e.key === 'Enter' || e.key === ' ') {
      e.preventDefault();
      $('fileInput').click();
    }
  });
  $('replaceFileBtn').addEventListener('click', () => $('fileInput').click());
  $('removeFileBtn').addEventListener('click', clearSourceFile);

  const viewport = $('viewport');
  ['dragenter', 'dragover'].forEach((evt) => {
    viewport.addEventListener(evt, (e) => {
      e.preventDefault();
      viewport.classList.add('drag-over');
    });
  });
  ['dragleave', 'drop'].forEach((evt) => {
    viewport.addEventListener(evt, () => viewport.classList.remove('drag-over'));
  });
  viewport.addEventListener('drop', (e) => {
    e.preventDefault();
    selectFile(e.dataTransfer.files[0]);
  });

  // Video player & timeline events
  $('sourceTab').addEventListener('click', () => showPreview('source'));
  $('outputTab').addEventListener('click', () => showPreview('output'));

  $('sourceVideo').addEventListener('loadedmetadata', () => {
    const v = $('sourceVideo');
    state.sourceDuration = Number.isFinite(v.duration) ? v.duration : 0;
    state.sourceWidth = v.videoWidth || 0;
    state.sourceHeight = v.videoHeight || 0;
    updateFileMeta();
    updateOrientation();
    updateTimecode();
    renderTimelineMarkers();
  });

  $('outputVideo').addEventListener('loadedmetadata', () => {
    updateOrientation();
    updateTimecode();
  });

  $('sourceVideo').addEventListener('timeupdate', updateTimecode);
  $('outputVideo').addEventListener('timeupdate', updateTimecode);

  document.addEventListener('keydown', (e) => {
    if (e.code !== 'Space' || $('workspaceMain').hidden) return;
    const tag = (e.target && e.target.tagName) || '';
    if (['INPUT', 'TEXTAREA', 'SELECT', 'BUTTON', 'A'].includes(tag)) return;
    const v = activeVideo();
    if (!v || v.hidden) return;
    e.preventDefault();
    if (v.paused) v.play().catch(() => {});
    else v.pause();
  });

  function seekTimeline(clientX) {
    if (!state.sourceURL || !state.sourceDuration) return;
    const rect = $('timelineBar').getBoundingClientRect();
    const ratio = Math.max(0, Math.min(1, (clientX - rect.left) / rect.width));
    $('sourceVideo').currentTime = ratio * state.sourceDuration;
    if (state.previewMode !== 'source') showPreview('source');
    updateTimecode();
  }

  $('timelineBar').addEventListener('click', (e) => seekTimeline(e.clientX));
  $('timelineBar').addEventListener('keydown', (e) => {
    if (!state.sourceDuration) return;
    const step = e.shiftKey ? 5 : 1;
    if (e.key === 'ArrowRight') {
      e.preventDefault();
      $('sourceVideo').currentTime = Math.min(state.sourceDuration, $('sourceVideo').currentTime + step);
    } else if (e.key === 'ArrowLeft') {
      e.preventDefault();
      $('sourceVideo').currentTime = Math.max(0, $('sourceVideo').currentTime - step);
    }
  });

  // Operations, Presets & Copy JSON
  $('opButtons').addEventListener('click', (e) => {
    const btn = e.target.closest('button[data-add]');
    if (!btn || state.ops.length >= 20) return;
    const opName = btn.dataset.add;
    if (DEFAULTS[opName]) {
      state.ops.push(DEFAULTS[opName]());
      state.opErrors = {};
      renderOps();
    }
  });

  document.querySelectorAll('button[data-preset]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const factory = PRESETS[btn.dataset.preset];
      if (!factory) return;
      state.ops = factory();
      state.opErrors = {};
      $('formError').textContent = '';
      renderOps();
      showToast(`Applied "${btn.textContent.trim()}" preset.`, 'info', 2200);
    });
  });

  $('clearOpsBtn').addEventListener('click', () => {
    state.ops = [];
    state.opErrors = {};
    $('formError').textContent = '';
    renderOps();
  });

  $('copyJsonBtn').addEventListener('click', async () => {
    try {
      await navigator.clipboard.writeText($('jsonPreview').textContent);
      showToast('Copied instructions JSON to clipboard.', 'success', 2200);
    } catch {
      showToast('Copy failed — select text manually.', 'error');
    }
  });

  // Render, cancel, resume & download
  $('renderBtn').addEventListener('click', startRender);

  $('cancelUploadBtn').addEventListener('click', () => {
    if (state.activeXhr) state.activeXhr.abort();
  });

  $('refreshBtn').addEventListener('click', () => {
    state.pollFailures = 0;
    stopPolling();
    pollJob(state.pollEpoch);
  });

  function loadExistingJob() {
    const id = $('existingIdInput').value.trim();
    if (!/^rj_[0-9a-f]{8}$/.test(id)) {
      $('jobError').textContent = 'Enter a valid job ID (format: rj_a1b2c3d4).';
      return;
    }
    stopPolling();
    clearOutput();
    state.jobId = id;
    state.jobStatus = '';
    state.pollFailures = 0;
    $('jobError').textContent = '';
    $('jobIdLabel').textContent = id;
    state.busy = true;
    startElapsedTimer();
    syncControls();
    pollJob(state.pollEpoch);
  }

  $('loadJobBtn').addEventListener('click', loadExistingJob);
  $('existingIdInput').addEventListener('keydown', (e) => {
    if (e.key === 'Enter') {
      e.preventDefault();
      loadExistingJob();
    }
  });

  $('downloadBtn').addEventListener('click', async () => {
    try {
      $('downloadBtn').disabled = true;
      const blob = await loadOutput();
      if (!blob) return;
      const a = el('a');
      a.href = state.outputURL;
      a.download = `${state.jobId}.mp4`;
      document.body.append(a);
      a.click();
      a.remove();
    } catch (err) {
      $('jobError').textContent = err.message;
      showToast(err.message, 'error');
    } finally {
      syncControls();
    }
  });

  // Initialize
  renderOps();
  setProgress('idle', 0, 'Load a video and configure edits to export.', false);
  bootstrapApp();
})();
