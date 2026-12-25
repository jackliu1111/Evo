import {createPlaybackSync, formatTime} from "./playback.mjs";
import {
  ALLOWED_PLAYBACK_RATES,
  buildForcePlayCommand,
  buildPauseCommand,
  buildPlayCommand,
  buildSeekCommand,
  buildSetRateCommand,
  buildStepCommand,
  isNotReadyPlayError,
  resolveActiveClipId,
} from "./playback-commands.mjs";
import {
  UNGROUPED_SECTION_ID,
  buildClipSections,
  describeClipStatus,
  findAdjacentClipId,
} from "./clip-grouping.mjs";
import {mountBrush} from "./brush.mjs";
import {mountLaser} from "./laser.mjs";
import {normalizeServerUrl, parseInvitation} from "./invitation.mjs";
import {createFluencyTracker} from "./metrics.mjs";

const byId = id => document.getElementById(id);
const root = byId("rrApp");

if (root) {
  initReviewRoomApp(root);
}

function initReviewRoomApp(root) {
  const evoToken = root.dataset.evoToken || "";

  const CLOSE_REPLACED = 4000;
  const CLOSE_ENDED = 4001;
  const CLOSE_EXPIRED = 4004;
  const BG_UNLOAD_DELAY_MS = 3000;
  const SERVER_PROBE_DEBOUNCE_MS = 300;
  const DEFAULT_POLICY_HINT = "后台轻量模式待命";
  const SVG_NS = "http://www.w3.org/2000/svg";
  const AUTOCUT_ACTIVE_STAGES = new Set([
    "queued",
    "extracting",
    "model",
    "analyzing",
    "cutting",
    "uploading",
  ]);

  let disposed = false;
  const pageAbort = new AbortController();

  let session = null; // { server_url, room, member, token, pass, name, invite }
  let socket = null;
  let roomState = null;
  let localState = null;
  let reconnectTimer = null;
  let pollTimer = null;
  let pingTimer = null;
  let syncTimer = null;
  let noticeTimer = null;
  let serverProbeTimer = null;
  let retryDelay = 400;
  let clockSamples = 0;
  let leaving = false;
  let connectSeq = 0;
  let wsTicketAbort = null;
  let currentSrcClip = "";
  let readyClip = null;
  let reportedProgress = new Map();
  let lastReportedSources = "";
  let forcePlaySuggested = false;
  let probeSeq = 0;
  let lastProbedUrl = null;
  let lastProbeOk = false;
  let savedServerUrl = root.dataset.serverUrl || "";
  let settingsSavedOnOpen = false;
  let lastMembersSig = "";
  let lastAutoCutSig = "";
  let lastLogsSig = "";
  let lastClipListStructSig = "";
  const clipListEntries = new Map();

  const collapsedGroupIds = new Set();
  let sidebarCollapsed = false;
  let theaterMode = false;
  let lastNonZeroVolume = 1;

  let bgUnloadEnabled = byId("rrBgUnloadToggle")?.checked ?? true;
  let bgUnloadTimer = null;
  let bgMetricsTimer = null;
  let bgUnloaded = false;
  let gameForeground = false; // 后端 /review-room/api/state 报告：Apex 正是前台窗口
  let bgResumeStartedAt = null;
  let bgPendingMemoryBefore = null;

  const player = byId("rrPlayer");
  const seekInput = byId("rrSeek");
  const timeLabel = byId("rrTimeLabel");
  const playToggle = byId("rrPlayToggle");
  const forcePlayBtn = byId("rrForcePlayBtn");
  const rateSelect = byId("rrRate");
  const volumeInput = byId("rrVolume");
  const muteBtn = byId("rrMuteBtn");
  const prevClipBtn = byId("rrPrevClipBtn");
  const nextClipBtn = byId("rrNextClipBtn");
  const serverUrlInput = byId("rrServerUrl");
  const settingsDialog = byId("rrSettingsDialog");
  const shortcutsDialog = byId("rrShortcutsDialog");
  const clearDialog = byId("clearDialog");

  function isPageAlive() {
    return !disposed && Boolean(root.isConnected);
  }

  function nowMs() {
    return performance.timeOrigin + performance.now();
  }

  async function confirmAction(options) {
    if (typeof window.evoConfirm === "function") {
      return Boolean(await window.evoConfirm(options));
    }
    return true;
  }

  function createTrashIcon() {
    const svg = document.createElementNS(SVG_NS, "svg");
    svg.setAttribute("width", "14");
    svg.setAttribute("height", "14");
    svg.setAttribute("viewBox", "0 0 24 24");
    svg.setAttribute("fill", "none");
    svg.setAttribute("stroke", "currentColor");
    svg.setAttribute("stroke-width", "2");
    svg.setAttribute("stroke-linecap", "round");
    svg.setAttribute("stroke-linejoin", "round");
    svg.setAttribute("aria-hidden", "true");
    for (const d of [
      "M3 6h18",
      "M8 6V4h8v2",
      "M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6",
    ]) {
      const p = document.createElementNS(SVG_NS, "path");
      p.setAttribute("d", d);
      svg.append(p);
    }
    return svg;
  }

  function openDialog(dialog) {
    if (!isPageAlive() || !dialog || dialog.open) return;
    if (dialog === settingsDialog) {
      settingsSavedOnOpen = false;
    }
    if (typeof dialog.showModal === "function") {
      dialog.showModal();
    } else {
      dialog.setAttribute("open", "");
    }
    if (dialog === settingsDialog && serverUrlInput && !normalizeServerUrl(serverUrlInput.value)) {
      serverUrlInput.focus();
    } else {
      dialog.querySelector("h2[tabindex]")?.focus?.();
    }
  }

  function handleSettingsDialogClose() {
    if (!isPageAlive()) return;
    if (settingsSavedOnOpen) {
      settingsSavedOnOpen = false;
      return;
    }
    clearTimeout(serverProbeTimer);
    serverProbeTimer = null;
    if (serverUrlInput && serverUrlInput.value !== savedServerUrl) {
      serverUrlInput.value = savedServerUrl;
    }
    updateServerSummary(savedServerUrl);
    void probeServerConfig(normalizeServerUrl(savedServerUrl));
  }

  function closeDialog(dialog) {
    if (!dialog || !dialog.open) return;
    if (typeof dialog.close === "function") {
      dialog.close();
    } else {
      dialog.removeAttribute("open");
      if (dialog === settingsDialog) handleSettingsDialogClose();
    }
  }

  function bindDialog(dialog) {
    if (!dialog) return;
    for (const btn of dialog.querySelectorAll("[data-close]")) {
      btn.addEventListener("click", () => closeDialog(dialog), {signal: pageAbort.signal});
    }
    dialog.addEventListener("click", event => {
      if (event.target !== dialog) return;
      const rect = dialog.getBoundingClientRect();
      if (
        event.clientX < rect.left ||
        event.clientX > rect.right ||
        event.clientY < rect.top ||
        event.clientY > rect.bottom
      ) {
        closeDialog(dialog);
      }
    }, {signal: pageAbort.signal});
  }

  bindDialog(settingsDialog);
  settingsDialog?.addEventListener("close", handleSettingsDialogClose, {signal: pageAbort.signal});
  bindDialog(shortcutsDialog);
  bindDialog(clearDialog);

  function setEntryTab(tab) {
    const isJoin = tab !== "create";
    const tabJoin = byId("rrTabJoin");
    const tabCreate = byId("rrTabCreate");
    const joinFields = byId("rrJoinFields");
    const createFields = byId("rrCreateFields");
    if (tabJoin) tabJoin.setAttribute("aria-pressed", String(isJoin));
    if (tabCreate) tabCreate.setAttribute("aria-pressed", String(!isJoin));
    if (joinFields) joinFields.hidden = !isJoin;
    if (createFields) createFields.hidden = isJoin;
  }

  byId("rrTabJoin")?.addEventListener("click", () => setEntryTab("join"), {signal: pageAbort.signal});
  byId("rrTabCreate")?.addEventListener("click", () => setEntryTab("create"), {signal: pageAbort.signal});

  function setSideTab(tab) {
    const isClips = tab !== "tools";
    const tabClips = byId("rrSideTabClips");
    const tabTools = byId("rrSideTabTools");
    const panelClips = byId("rrSidePanelClips");
    const panelTools = byId("rrSidePanelTools");
    if (tabClips) tabClips.setAttribute("aria-pressed", String(isClips));
    if (tabTools) tabTools.setAttribute("aria-pressed", String(!isClips));
    if (panelClips) panelClips.hidden = !isClips;
    if (panelTools) panelTools.hidden = isClips;
  }

  byId("rrSideTabClips")?.addEventListener("click", () => setSideTab("clips"), {signal: pageAbort.signal});
  byId("rrSideTabTools")?.addEventListener("click", () => setSideTab("tools"), {signal: pageAbort.signal});

  byId("rrOpenSettingsBtn")?.addEventListener("click", () => openDialog(settingsDialog), {
    signal: pageAbort.signal,
  });
  for (const trigger of root.querySelectorAll("[data-open-settings]")) {
    trigger.addEventListener("click", () => openDialog(settingsDialog), {signal: pageAbort.signal});
  }
  byId("rrShortcutsBtn")?.addEventListener("click", () => openDialog(shortcutsDialog), {
    signal: pageAbort.signal,
  });

  function updateServerSummary(rawUrl = serverUrlInput?.value ?? root.dataset.serverUrl ?? "") {
    if (!isPageAlive()) return;
    const summary = byId("rrServerSummary");
    if (!summary) return;
    const normalized = normalizeServerUrl(rawUrl);
    if (normalized) {
      let hostLabel = normalized;
      try {
        hostLabel = new URL(normalized).host || normalized;
      } catch {}
      summary.textContent = `服务端：${hostLabel}`;
      summary.title = normalized;
      summary.classList.remove("is-missing");
    } else {
      summary.textContent = "未配置服务端，点击设置";
      summary.title = "";
      summary.classList.add("is-missing");
    }
  }

  function setConnectionState(state, label) {
    if (!isPageAlive()) return;
    const statusEl = byId("rrConnStatus");
    const dotEl = byId("rrConnDot");
    if (statusEl) statusEl.textContent = label;
    if (dotEl) {
      dotEl.classList.toggle("is-connected", state === "connected");
      dotEl.classList.toggle("is-connecting", state === "connecting");
      dotEl.classList.toggle("is-error", state === "error");
    }
  }

  function syncWorkspaceLayout() {
    if (!isPageAlive()) return;
    const workspace = byId("rrWorkspace") || root.querySelector(".rr-workspace");
    if (workspace) {
      workspace.classList.toggle("is-sidebar-collapsed", sidebarCollapsed);
      workspace.classList.toggle("is-theater", theaterMode);
    }
    const toggleSidebarBtn = byId("rrToggleSidebarBtn");
    if (toggleSidebarBtn) {
      const label = sidebarCollapsed ? "展开侧栏" : "收起侧栏";
      toggleSidebarBtn.setAttribute("aria-expanded", String(!sidebarCollapsed));
      toggleSidebarBtn.setAttribute("aria-label", label);
      toggleSidebarBtn.title = label;
    }
    const theaterBtn = byId("rrTheaterBtn");
    if (theaterBtn) {
      const label = theaterMode ? "退出影院模式" : "影院模式";
      theaterBtn.setAttribute("aria-pressed", String(theaterMode));
      theaterBtn.classList.toggle("rr-btn-on", theaterMode);
      theaterBtn.setAttribute("aria-label", label);
      theaterBtn.title = `${label} (T)`;
    }
  }

  function toggleSidebar() {
    if (!isPageAlive()) return;
    sidebarCollapsed = !sidebarCollapsed;
    syncWorkspaceLayout();
  }

  function toggleTheater() {
    if (!isPageAlive()) return;
    theaterMode = !theaterMode;
    syncWorkspaceLayout();
  }

  function getFullscreenTarget() {
    return byId("rrRoomSection") || byId("rrStage");
  }

  function isRoomFullscreen() {
    const target = getFullscreenTarget();
    const activeEl = document.fullscreenElement;
    return Boolean(target && activeEl && (activeEl === target || target.contains(activeEl)));
  }

  function syncFullscreenButton() {
    if (!isPageAlive()) return;
    const active = isRoomFullscreen();
    const btn = byId("rrFullscreenBtn");
    if (!btn) return;
    const label = active ? "退出全屏" : "全屏";
    btn.setAttribute("aria-pressed", String(active));
    btn.classList.toggle("rr-btn-on", active);
    btn.setAttribute("aria-label", label);
    btn.title = `${label} (F)`;
  }

  async function toggleFullscreen() {
    if (!isPageAlive()) return;
    if (document.fullscreenElement) {
      await document.exitFullscreen?.().catch(() => {});
    } else {
      const target = getFullscreenTarget();
      await target?.requestFullscreen?.().catch(() => {});
    }
    syncFullscreenButton();
  }

  function syncAudioControls() {
    if (!isPageAlive()) return;
    const muted = Boolean(player.muted || player.volume === 0);
    if (muteBtn) {
      const label = muted ? "取消静音" : "静音";
      muteBtn.setAttribute("aria-pressed", String(muted));
      muteBtn.classList.toggle("rr-btn-on", muted);
      muteBtn.setAttribute("aria-label", label);
      muteBtn.title = `${label} (M)`;
    }
    if (volumeInput && !volumeInput.matches(":active")) {
      volumeInput.value = String(muted ? 0 : player.volume);
    }
  }

  function toggleMute() {
    if (!isPageAlive()) return;
    if (player.muted || player.volume === 0) {
      player.muted = false;
      if (player.volume === 0) {
        player.volume = lastNonZeroVolume > 0 ? lastNonZeroVolume : 1;
      }
    } else {
      if (player.volume > 0) lastNonZeroVolume = player.volume;
      player.muted = true;
    }
    syncAudioControls();
  }

  byId("rrToggleSidebarBtn")?.addEventListener("click", toggleSidebar, {signal: pageAbort.signal});
  byId("rrTheaterBtn")?.addEventListener("click", toggleTheater, {signal: pageAbort.signal});
  byId("rrFullscreenBtn")?.addEventListener("click", () => void toggleFullscreen(), {
    signal: pageAbort.signal,
  });
  muteBtn?.addEventListener("click", toggleMute, {signal: pageAbort.signal});
  document.addEventListener("fullscreenchange", syncFullscreenButton, {signal: pageAbort.signal});
  player.addEventListener("volumechange", syncAudioControls, {signal: pageAbort.signal});

  const fluency = createFluencyTracker();
  fluency.attachVideo(player);
  fluency.observeLongTasks();

  function showNotice(text, isError = false) {
    if (!isPageAlive()) return;
    const box = byId("rrNotice");
    if (!box) return;
    clearTimeout(noticeTimer);
    noticeTimer = null;
    box.textContent = text || "";
    box.classList.toggle("is-error", Boolean(isError));
    box.hidden = !text;
    if (text) {
      noticeTimer = setTimeout(() => {
        noticeTimer = null;
        if (!isPageAlive()) return;
        const current = byId("rrNotice");
        if (!current) return;
        current.hidden = true;
        current.textContent = "";
      }, isError ? 6000 : 3500);
    }
  }

  function formatBytes(bytes) {
    const n = Number(bytes) || 0;
    if (n >= 1024 ** 3) return (n / 1024 ** 3).toFixed(2) + " GB";
    if (n >= 1024 ** 2) return (n / 1024 ** 2).toFixed(1) + " MB";
    if (n >= 1024) return (n / 1024).toFixed(0) + " KB";
    return n + " B";
  }

  async function evoPost(path, fields = {}, fetchOptions = {}) {
    const body = new URLSearchParams();
    body.set("token", evoToken);
    for (const [k, v] of Object.entries(fields)) {
      if (v === undefined || v === null) continue;
      body.set(k, typeof v === "string" ? v : JSON.stringify(v));
    }
    const resp = await fetch(path, {
      method: "POST",
      headers: {"X-Evo-Fetch": "1"},
      body,
      signal: fetchOptions.signal,
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok || data.ok === false) {
      throw new Error(data.error || `本地接口失败 (${resp.status})`);
    }
    return data;
  }

  async function evoGet(path) {
    const resp = await fetch(path, {
      headers: {"X-Evo-Token": evoToken},
      cache: "no-store",
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok || data.ok === false) {
      throw new Error(data.error || `本地查询失败 (${resp.status})`);
    }
    return data;
  }

  async function remoteRequest(serverUrl, path, options = {}) {
    const body = new URLSearchParams();
    body.set("token", evoToken);
    body.set("server_url", serverUrl || "");
    body.set("path", path || "");
    body.set("method", (options.method || "GET").toUpperCase());
    if (options.body !== undefined && options.body !== null) {
      body.set("body", typeof options.body === "string" ? options.body : JSON.stringify(options.body));
    }
    const authHeader = options.headers?.Authorization ?? options.headers?.authorization;
    if (typeof authHeader === "string" && authHeader.startsWith("Bearer ")) {
      body.set("auth_token", authHeader.slice(7).trim());
    }
    const resp = await fetch("/review-room/api/remote", {
      method: "POST",
      headers: {"X-Evo-Fetch": "1"},
      body,
    });
    let data = null;
    if (resp.status !== 204) {
      try { data = await resp.json(); } catch {}
    }
    if (!resp.ok) {
      const err = new Error(data?.error || `服务端请求失败 (${resp.status})`);
      err.status = resp.status;
      throw err;
    }
    return data;
  }

  function sendWS(command) {
    if (!isPageAlive()) return;
    if (socket && socket.readyState === WebSocket.OPEN) {
      socket.send(JSON.stringify(command));
    }
  }

  const playbackSync = createPlaybackSync({
    player,
    now: nowMs,
    onPlayError: () => showNotice("浏览器阻止了自动播放，请点击播放按钮", true),
  });

  const brush = mountBrush({
    player,
    localClip: () => readyClip,
    memberId: () => session?.member,
    send: sendWS,
    onEnable: () => laser.disable(),
    onActiveChange: active => byId("brushToggle")?.classList.toggle("rr-btn-on", active),
    pausePending: () => playbackSync.pausePending,
  });

  const laser = mountLaser({
    player,
    localClip: () => readyClip,
    memberId: () => session?.member,
    send: sendWS,
    onEnable: () => brush.disable(),
    onActiveChange: active => byId("laserToggle")?.classList.toggle("rr-btn-on", active),
  });

  function clearBackgroundUnloadTimers() {
    clearTimeout(bgUnloadTimer);
    bgUnloadTimer = null;
    clearTimeout(bgMetricsTimer);
    bgMetricsTimer = null;
  }

  function resetRoomClientState() {
    clearBackgroundUnloadTimers();
    bgUnloaded = false;
    bgResumeStartedAt = null;
    bgPendingMemoryBefore = null;
    reportedProgress.clear();
    collapsedGroupIds.clear();
    lastMembersSig = "";
    lastClipListStructSig = "";
    clipListEntries.clear();
    lastReportedSources = "";
    forcePlaySuggested = false;
    playbackSync.clearRoom();
    const hint = byId("rrPolicyHint");
    if (hint) hint.textContent = DEFAULT_POLICY_HINT;
  }

  function renderCacheStats(cache) {
    if (!isPageAlive() || !cache) return;
    const used = formatBytes(cache.total_bytes);
    const limit = formatBytes(cache.limit_bytes);
    const free = cache.disk_free_bytes != null ? ` · 剩余 ${formatBytes(cache.disk_free_bytes)}` : "";
    const cacheText = byId("rrCacheText");
    if (cacheText) {
      cacheText.textContent = `缓存 ${used} / ${limit}（${cache.clip_count || 0} 段）${free}`;
    }
    const note = byId("rrCacheRootNote");
    if (note && cache.root) note.textContent = "缓存目录：" + cache.root;
  }

  const AUTOCUT_STAGE_LABEL = {
    queued: "排队中",
    extracting: "抽音轨",
    model: "准备模型",
    analyzing: "识别战斗",
    cutting: "无损切片",
    uploading: "后台上传",
    done: "已完成",
    empty: "未检测到战斗",
    failed: "失败",
  };

  function renderAutoCut(autocut) {
    if (!isPageAlive() || !autocut) return;
    const toggle = byId("rrAutoCutToggle");
    const modeSel = byId("rrAutoCutExportMode");
    if (toggle && !toggle.matches(":focus")) toggle.checked = Boolean(autocut.enabled);
    if (modeSel && !modeSel.matches(":focus") && autocut.export_mode) modeSel.value = autocut.export_mode;

    const jobs = autocut.jobs || [];
    const hasActive = jobs.some(job => AUTOCUT_ACTIVE_STAGES.has(job?.stage));
    const badge = byId("rrAutoCutBadge");
    if (badge) {
      badge.hidden = !hasActive;
    }

    const list = byId("rrAutoCutList");
    if (!list) return;
    const visibleJobs = jobs.slice(0, 6);
    const sig = JSON.stringify({
      hasActive,
      jobs: visibleJobs.map(job => [
        job.video || "",
        job.stage || "",
        job.percent || 0,
        job.tracks?.analysis_role || "",
        job.tracks?.analysis_index ?? "",
        job.tracks?.export_role || "",
        job.tracks?.export_index ?? "",
        job.clips_count || 0,
        job.uploaded_count || 0,
        job.elapsed_s || 0,
        job.error || "",
      ]),
    });
    if (sig === lastAutoCutSig && list.childElementCount > 0) return;
    lastAutoCutSig = sig;
    const prevScrollTop = list.scrollTop;
    list.replaceChildren();
    if (!jobs.length) {
      const li = document.createElement("li");
      li.className = "note";
      li.textContent = "暂无自动剪辑任务";
      list.append(li);
      return;
    }
    for (const job of visibleJobs) {
      const li = document.createElement("li");
      li.className = "rr-autocut-item" + (job.stage === "failed" ? " is-error" : "");
      const title = document.createElement("strong");
      title.textContent = `${job.video} · ${AUTOCUT_STAGE_LABEL[job.stage] || job.stage} (${job.percent || 0}%)`;
      const sub = document.createElement("span");
      sub.className = "note";
      const parts = [];
      if (job.tracks) {
        parts.push(`分析轨:${job.tracks.analysis_role || job.tracks.analysis_index} → 导出轨:${job.tracks.export_role || job.tracks.export_index}`);
      }
      if (job.clips_count) {
        parts.push(`片段 ${job.uploaded_count || 0}/${job.clips_count}`);
      }
      if (job.elapsed_s) {
        parts.push(`${job.elapsed_s}s`);
      }
      sub.textContent = job.error ? `失败：${job.error}` : (parts.join(" · ") || "等待处理");
      li.append(title, sub);
      list.append(li);
    }
    list.scrollTop = prevScrollTop;
  }

  function renderLogs(events = []) {
    if (!isPageAlive()) return;
    const list = byId("rrLogList");
    if (!list) return;
    const tail = events.slice(-15);
    const sig = JSON.stringify(tail.map(item => [item?.ts || 0, item?.message || ""]));
    if (sig === lastLogsSig && list.childElementCount > 0) return;
    lastLogsSig = sig;
    const prevScrollTop = list.scrollTop;
    list.replaceChildren();
    if (!events.length) {
      const li = document.createElement("li");
      li.textContent = "暂无传输记录";
      list.append(li);
      return;
    }
    for (const item of [...tail].reverse()) {
      const li = document.createElement("li");
      const t = new Date((item.ts || 0) * 1000).toLocaleTimeString();
      li.textContent = `[${t}] ${item.message}`;
      list.append(li);
    }
    list.scrollTop = prevScrollTop;
  }

  function unloadVideo() {
    currentSrcClip = "";
    readyClip = null;
    playbackSync.sourceReady(null);
    player.pause();
    player.removeAttribute("src");
    player.load();
    player.hidden = true;
    const emptyStage = byId("rrEmptyStage");
    if (emptyStage) emptyStage.hidden = false;
    player.dispatchEvent(new Event("clipchange"));
  }

  function mediaUrlFor(roomId, clipId) {
    return `/review-room/media/${encodeURIComponent(roomId)}/${encodeURIComponent(clipId)}?t=${encodeURIComponent(evoToken)}`;
  }

  function syncPlayerMedia() {
    if (!isPageAlive()) return;
    const emptyActions = byId("rrEmptyActions");
    if (!session || !roomState) {
      unloadVideo();
      if (emptyActions) emptyActions.hidden = false;
      return;
    }
    if (bgUnloaded) {
      if (emptyActions) emptyActions.hidden = true;
      return;
    }
    const activeId = roomState.activeClip || "";
    const clip = (roomState.clips || []).find(c => c.id === activeId);
    if (!clip) {
      unloadVideo();
      const emptyTitle = byId("rrEmptyTitle");
      const emptyHint = byId("rrEmptyHint");
      if (emptyTitle) emptyTitle.textContent = "房间里还没有片段";
      if (emptyHint) emptyHint.textContent = "上传本地录像或邀请队友加入复盘";
      if (emptyActions) emptyActions.hidden = false;
      return;
    }
    const dl = localState?.downloads?.[activeId];
    const isLocal = (localState?.local_clip_ids || []).includes(activeId);
    const readyOnDisk = isLocal || Boolean(dl?.complete);
    if (!readyOnDisk) {
      if (currentSrcClip) unloadVideo();
      const pct = dl && dl.size ? Math.floor((dl.received * 100) / dl.size) : 0;
      const emptyTitle = byId("rrEmptyTitle");
      const emptyHint = byId("rrEmptyHint");
      if (emptyTitle) emptyTitle.textContent = `正在缓存到录像盘 · ${pct}%`;
      if (emptyHint) emptyHint.textContent = clip.displayName || clip.name;
      if (emptyActions) emptyActions.hidden = true;
      return;
    }
    if (currentSrcClip === activeId && player.getAttribute("src")) return;
    currentSrcClip = activeId;
    readyClip = null;
    playbackSync.sourceReady(null);
    player.dispatchEvent(new Event("clipchange"));
    const emptyStage = byId("rrEmptyStage");
    if (emptyStage) emptyStage.hidden = true;
    player.hidden = false;
    player.src = mediaUrlFor(session.room, activeId);
    player.load();
  }

  function selectClip(clipId) {
    if (!isPageAlive() || !clipId) return;
    resumeOnUserAction();
    playbackSync.cancelPendingPause();
    forcePlaySuggested = false;
    sendWS({type: "select_clip", clipId});
  }

  function updatePlaybackControls() {
    if (!isPageAlive()) return;
    const pb = roomState?.playback;
    const clipId = resolveActiveClipId(roomState);
    const activeClip = (roomState?.clips || []).find(c => c.id === clipId) || null;
    const playing = pb?.state === "playing" && !playbackSync.pausePending;
    const connected = Boolean(socket && socket.readyState === WebSocket.OPEN);
    const onlineMembers = (roomState?.members || []).filter(m => m.online);
    const hasUnreadyOnline = Boolean(
      activeClip && onlineMembers.some(m => activeClip.progress?.[m.id] !== 1),
    );

    if (playToggle) {
      const playToggleText = byId("rrPlayToggleText");
      if (playToggleText) {
        playToggleText.textContent = playing ? "暂停" : "播放";
      } else {
        playToggle.textContent = playing ? "暂停" : "播放";
      }
      playToggle.classList.toggle("is-playing", playing);
      playToggle.dataset.playing = String(playing);
      playToggle.disabled = !connected || !clipId;
    }
    if (forcePlayBtn) {
      const showForce = Boolean(clipId && !playing && (hasUnreadyOnline || forcePlaySuggested));
      forcePlayBtn.hidden = !showForce;
      forcePlayBtn.disabled = !connected || !clipId;
    }
    const stepBackBtn = byId("rrStepBack");
    const stepFwdBtn = byId("rrStepFwd");
    if (stepBackBtn) stepBackBtn.disabled = !connected || !clipId || playing;
    if (stepFwdBtn) stepFwdBtn.disabled = !connected || !clipId || playing;
    if (prevClipBtn) {
      prevClipBtn.disabled = !connected || !findAdjacentClipId(roomState, -1);
    }
    if (nextClipBtn) {
      nextClipBtn.disabled = !connected || !findAdjacentClipId(roomState, 1);
    }
    if (rateSelect) {
      rateSelect.disabled = !connected || !clipId;
      const rate = Number(pb?.playbackRate);
      if (ALLOWED_PLAYBACK_RATES.includes(rate) && rateSelect.value !== String(rate)) {
        rateSelect.value = String(rate);
      }
    }
    if (seekInput) {
      seekInput.disabled = !connected || !clipId;
    }
  }

  player.addEventListener("loadeddata", () => {
    if (!isPageAlive()) return;
    if (!currentSrcClip || !roomState || currentSrcClip !== roomState.activeClip) return;
    readyClip = currentSrcClip;
    if (bgResumeStartedAt !== null) {
      const ttff = Math.round(performance.now() - bgResumeStartedAt);
      bgResumeStartedAt = null;
      fluency.recordUnloadCycle({
        action: "resume",
        resumeTtffMs: ttff,
        memoryBeforeUnloadMb: bgPendingMemoryBefore,
      });
      bgPendingMemoryBefore = null;
      const hint = byId("rrPolicyHint");
      if (hint) hint.textContent = `已从轻量模式恢复（耗时 ${ttff} ms）`;
    }
    reportClipProgress(readyClip, 1);
    playbackSync.sourceReady(readyClip);
    updatePlaybackControls();
  }, {signal: pageAbort.signal});

  player.addEventListener("play", () => {
    if (!isPageAlive()) return;
    if (roomState?.playback?.state === "playing") {
      playbackSync.resumeAfterAudioGesture();
    }
  }, {signal: pageAbort.signal});

  player.addEventListener("timeupdate", () => {
    if (!isPageAlive()) return;
    if (!Number.isFinite(player.duration) || player.duration <= 0) return;
    if (seekInput && !seekInput.matches(":active")) {
      seekInput.value = String(Math.round((player.currentTime / player.duration) * 1000));
    }
    if (timeLabel) {
      timeLabel.textContent = `${formatTime(player.currentTime)} / ${formatTime(player.duration)}`;
    }
    if (playbackSync.state && readyClip && playbackSync.state.clipId === readyClip) {
      const expected = playbackSync.targetTime(player.duration);
      if (Number.isFinite(expected)) {
        fluency.recordSyncDrift(Math.abs(player.currentTime - expected) * 1000);
      }
    }
  }, {signal: pageAbort.signal});

  function reportClipProgress(clipId, progress, deferred = false) {
    const rounded = progress >= 1 ? 1 : Math.max(0, Math.min(0.99, Math.round(progress * 100) / 100));
    const sig = `${rounded}:${deferred}`;
    if (reportedProgress.get(clipId) === sig) return;
    reportedProgress.set(clipId, sig);
    sendWS({type: "media_progress", clipId, progress: rounded, deferred, autoPaused: false, route: ""});
  }

  function reportLocalStateToRoom() {
    if (!isPageAlive() || !localState || !roomState || !socket || socket.readyState !== WebSocket.OPEN) return;
    const sources = (localState.local_clip_ids || []).join(",");
    if (sources !== lastReportedSources) {
      lastReportedSources = sources;
      sendWS({type: "upload_sources", clipIds: localState.local_clip_ids || []});
    }
    for (const clip of roomState.clips || []) {
      const isLocal = (localState.local_clip_ids || []).includes(clip.id);
      if (isLocal) {
        reportClipProgress(clip.id, 1);
        continue;
      }
      const dl = localState.downloads?.[clip.id];
      if (!dl) continue;
      if (dl.complete) {
        // 活跃片段由 loadeddata 确认解码后报 1；非活跃后台片段下载完整后先报 1 让全员就绪
        if (clip.id !== roomState.activeClip || readyClip === clip.id) {
          reportClipProgress(clip.id, 1);
        }
      } else if (dl.progress > 0) {
        reportClipProgress(clip.id, dl.progress);
      }
    }
  }

  function renderActiveClipBar(sections, onlineMembers) {
    const groupEl = byId("rrActiveGroup");
    const titleEl = byId("rrActiveTitle");
    const metaEl = byId("rrActiveMeta");
    const activeId = resolveActiveClipId(roomState);
    let activeClip = null;
    let activeSection = null;
    for (const section of sections) {
      const found = section.clips.find(c => c.id === activeId);
      if (found) {
        activeClip = found;
        activeSection = section;
        break;
      }
    }
    if (!activeClip) {
      if (groupEl) {
        groupEl.hidden = true;
        groupEl.textContent = "";
      }
      if (titleEl) {
        titleEl.textContent = "等待片段";
        titleEl.title = "";
      }
      if (metaEl) metaEl.textContent = "";
      return;
    }

    const hasNamedGroup = Boolean(
      activeSection &&
      activeSection.grouped &&
      activeSection.id !== UNGROUPED_SECTION_ID &&
      activeSection.title,
    );
    if (groupEl) {
      groupEl.hidden = !hasNamedGroup;
      groupEl.textContent = hasNamedGroup ? activeSection.title : "";
      groupEl.title = hasNamedGroup ? activeSection.title : "";
    }
    const displayName = activeClip.displayName || activeClip.name || "未命名片段";
    if (titleEl) {
      titleEl.textContent = displayName;
      titleEl.title = activeClip.name || displayName;
    }
    if (metaEl) {
      const status = describeClipStatus(activeClip, {
        onlineMembers,
        localClipIds: localState?.local_clip_ids || [],
        downloads: localState?.downloads || {},
      });
      const uploader = activeClip.uploader === session?.member ? "我" : (activeClip.uploaderName || "队友");
      metaEl.textContent = `${uploader} · ${status.statusText}`;
    }
  }

  function canDeleteClip(clip) {
    return Boolean(session && (session.member === roomState?.host || clip.uploader === session.member));
  }

  function updateClipElement(entry, clip, onlineMembers) {
    const status = describeClipStatus(clip, {
      onlineMembers,
      localClipIds: localState?.local_clip_ids || [],
      downloads: localState?.downloads || {},
    });
    const isActive = clip.id === roomState?.activeClip;
    const displayName = clip.displayName || clip.name || "未命名片段";
    const fullTitle = clip.name || displayName;
    const uploader = clip.uploader === session?.member ? "我" : (clip.uploaderName || "队友");
    const ownerText = `${uploader} · ${formatBytes(clip.size)}`;
    const widthPct = `${status.pct}%`;

    entry.displayName = displayName;
    entry.item.classList.toggle("is-active", isActive);
    entry.item.classList.toggle("is-ready", status.state === "ready");
    entry.item.classList.toggle("is-error", status.state === "error");

    if (entry.titleBtn.textContent !== displayName) entry.titleBtn.textContent = displayName;
    if (entry.titleBtn.title !== fullTitle) entry.titleBtn.title = fullTitle;
    if (isActive) {
      if (entry.titleBtn.getAttribute("aria-current") !== "true") {
        entry.titleBtn.setAttribute("aria-current", "true");
      }
    } else if (entry.titleBtn.hasAttribute("aria-current")) {
      entry.titleBtn.removeAttribute("aria-current");
    }

    if (entry.owner.textContent !== ownerText) entry.owner.textContent = ownerText;
    if (entry.st.textContent !== status.statusText) entry.st.textContent = status.statusText;
    if (entry.fill.style.width !== widthPct) entry.fill.style.width = widthPct;
  }

  function createClipElement(clip, onlineMembers) {
    const item = document.createElement("div");
    item.className = "rr-clip-item";

    const top = document.createElement("div");
    top.className = "rr-clip-top";

    const titleBtn = document.createElement("button");
    titleBtn.type = "button";
    titleBtn.className = "rr-clip-title";
    titleBtn.onclick = () => selectClip(clip.id);
    top.append(titleBtn);

    const entry = {
      item,
      titleBtn,
      owner: document.createElement("span"),
      st: document.createElement("span"),
      fill: document.createElement("div"),
      displayName: clip.displayName || clip.name || "未命名片段",
    };

    if (canDeleteClip(clip)) {
      const del = document.createElement("button");
      del.type = "button";
      del.className = "rr-clip-del";
      del.setAttribute("aria-label", "删除片段");
      del.title = "删除片段";
      del.append(createTrashIcon());
      del.onclick = async event => {
        event.stopPropagation();
        const ok = await confirmAction({
          title: "删除片段",
          message: `确定删除「${entry.displayName}」吗？删除后房间内所有成员都无法查看该片段。`,
          confirmText: "删除",
          cancelText: "取消",
          danger: true,
        });
        if (!ok || !isPageAlive()) return;
        sendWS({type: "delete_clip", clipId: clip.id});
      };
      top.append(del);
    }

    const meta = document.createElement("div");
    meta.className = "rr-clip-meta";
    meta.append(entry.owner, entry.st);

    const bar = document.createElement("div");
    bar.className = "rr-progress-bar";
    entry.fill.className = "rr-progress-fill";
    bar.append(entry.fill);

    item.append(top, meta, bar);
    updateClipElement(entry, clip, onlineMembers);
    return entry;
  }

  function renderClipList(sections, onlineMembers) {
    const list = byId("rrClipList");
    if (!list) return;

    const structSig = !sections.length
      ? "empty"
      : JSON.stringify(sections.map(section => ({
          id: section.id,
          grouped: Boolean(section.grouped),
          title: section.title || "",
          subtitle: section.subtitle || "",
          clips: section.clips.map(clip => [clip.id, canDeleteClip(clip)]),
        })));

    if (structSig === lastClipListStructSig && list.childElementCount > 0) {
      if (!sections.length) return;
      let canReconcile = true;
      for (const section of sections) {
        for (const clip of section.clips) {
          const entry = clipListEntries.get(clip.id);
          if (!entry || !entry.item.isConnected) {
            canReconcile = false;
            break;
          }
        }
        if (!canReconcile) break;
      }
      if (canReconcile) {
        for (const section of sections) {
          for (const clip of section.clips) {
            updateClipElement(clipListEntries.get(clip.id), clip, onlineMembers);
          }
        }
        return;
      }
    }

    lastClipListStructSig = structSig;
    clipListEntries.clear();
    const prevScrollTop = list.scrollTop;
    list.replaceChildren();

    if (!sections.length) {
      const empty = document.createElement("div");
      empty.className = "rr-empty-list";
      empty.textContent = "暂无片段，点击上方「上传录像」添加";
      list.append(empty);
      return;
    }

    for (const section of sections) {
      if (section.grouped) {
        const details = document.createElement("details");
        details.className = "rr-group";
        if (!collapsedGroupIds.has(section.id)) {
          details.setAttribute("open", "");
        }
        details.addEventListener("toggle", () => {
          if (!details.isConnected) return;
          if (details.open) collapsedGroupIds.delete(section.id);
          else collapsedGroupIds.add(section.id);
        });

        const summary = document.createElement("summary");
        summary.className = "rr-group-head";
        const titleSpan = document.createElement("span");
        titleSpan.className = "rr-group-title";
        titleSpan.textContent = section.title;
        titleSpan.title = section.title;
        const countSpan = document.createElement("span");
        countSpan.className = "rr-group-count num";
        countSpan.textContent = section.subtitle;
        summary.append(titleSpan, countSpan);

        const body = document.createElement("div");
        body.className = "rr-group-body";
        for (const clip of section.clips) {
          const entry = createClipElement(clip, onlineMembers);
          clipListEntries.set(clip.id, entry);
          body.append(entry.item);
        }

        details.append(summary, body);
        list.append(details);
      } else {
        for (const clip of section.clips) {
          const entry = createClipElement(clip, onlineMembers);
          clipListEntries.set(clip.id, entry);
          list.append(entry.item);
        }
      }
    }

    list.scrollTop = prevScrollTop;
  }

  function renderRoom() {
    if (!isPageAlive()) return;
    const inRoom = Boolean(session);
    const entrySec = byId("rrEntrySection");
    const roomSec = byId("rrRoomSection");
    if (entrySec) entrySec.hidden = inRoom;
    if (roomSec) roomSec.hidden = !inRoom;
    if (!inRoom) {
      lastMembersSig = "";
      lastClipListStructSig = "";
      clipListEntries.clear();
      updateServerSummary(savedServerUrl);
      return;
    }
    const roomLabel = byId("rrRoomLabel");
    if (roomLabel) roomLabel.textContent = `房间 ${session.room}`;
    if (!roomState) {
      renderActiveClipBar([], []);
      updatePlaybackControls();
      return;
    }

    const membersBox = byId("rrMembers");
    const members = roomState.members || [];
    const online = members.filter(m => m.online);
    const membersSig = JSON.stringify({
      me: session.member,
      host: roomState.host || "",
      members: members.map(m => [m.id, m.name, Boolean(m.online), m.color || ""]),
    });
    if (membersBox && (membersSig !== lastMembersSig || membersBox.childElementCount !== members.length)) {
      lastMembersSig = membersSig;
      membersBox.replaceChildren();
      for (const m of members) {
        const pill = document.createElement("span");
        pill.className = "rr-member-pill" + (m.online ? "" : " offline");
        const dot = document.createElement("span");
        dot.className = "rr-member-dot";
        dot.style.setProperty("--member-color", m.color || "var(--accent)");
        const label = document.createElement("span");
        label.textContent = m.name + (m.id === session.member ? "（我）" : "") + (m.id === roomState.host ? " · 房主" : "");
        pill.append(dot, label);
        membersBox.append(pill);
      }
    }

    const {sections, orderedIds} = buildClipSections(roomState);
    const clipCount = byId("rrClipCount");
    if (clipCount) clipCount.textContent = String(orderedIds.length);
    renderActiveClipBar(sections, online);
    renderClipList(sections, online);

    syncPlayerMedia();
    updatePlaybackControls();
  }

  function schedulePythonSync() {
    if (!isPageAlive() || !session || !roomState) return;
    if (syncTimer) return;
    syncTimer = setTimeout(async () => {
      syncTimer = null;
      if (!isPageAlive() || !session || !roomState) return;
      try {
        const next = await evoPost("/review-room/api/sync", {snapshot: roomState});
        if (!isPageAlive()) return;
        localState = next;
        renderCacheStats(next.cache);
        renderAutoCut(next.autocut);
        renderLogs(next.events);
        reportLocalStateToRoom();
        renderRoom();
      } catch {}
    }, 120);
  }

  function startPollingLocal() {
    clearInterval(pollTimer);
    pollTimer = setInterval(async () => {
      if (!isPageAlive()) return;
      try {
        const next = await evoGet("/review-room/api/state");
        if (!isPageAlive()) return;
        localState = next;
        renderCacheStats(next.cache);
        renderAutoCut(next.autocut);
        renderLogs(next.events);
        if (typeof next.game_foreground === "boolean") {
          gameForeground = next.game_foreground;
          evaluateBackgroundState();
        }
        if (typeof next.bg_unload === "boolean") {
          bgUnloadEnabled = next.bg_unload;
          const el = byId("rrBgUnloadToggle");
          if (el && !el.matches(":focus")) el.checked = bgUnloadEnabled;
        }
        if (session && roomState) {
          reportLocalStateToRoom();
          renderRoom();
        }
      } catch {}
    }, 1000);
  }

  function sendNextClockSample() {
    if (!isPageAlive() || clockSamples <= 0) return;
    clockSamples -= 1;
    sendWS({type: "ping", clientTime: nowMs()});
  }

  function abortPendingSocketTicket() {
    connectSeq += 1;
    if (wsTicketAbort) {
      try { wsTicketAbort.abort(); } catch {}
      wsTicketAbort = null;
    }
  }

  async function connectSocket() {
    if (!isPageAlive() || !session || leaving) return;
    clearTimeout(reconnectTimer);
    reconnectTimer = null;
    abortPendingSocketTicket();
    const seq = connectSeq;
    const ticketAbort = new AbortController();
    wsTicketAbort = ticketAbort;
    setConnectionState("connecting", "正在连接…");
    let ticket;
    try {
      ticket = await evoPost(
        "/review-room/api/ws-ticket",
        {server_url: session.server_url, room: session.room},
        {signal: ticketAbort.signal},
      );
    } catch (err) {
      if (wsTicketAbort === ticketAbort) wsTicketAbort = null;
      if (err?.name === "AbortError") return;
      if (!isPageAlive() || !session || leaving || seq !== connectSeq) return;
      setConnectionState("error", "连接中断，重连中…");
      updatePlaybackControls();
      reconnectTimer = setTimeout(() => void connectSocket(), retryDelay);
      retryDelay = Math.min(retryDelay * 2, 3000);
      return;
    }
    if (wsTicketAbort === ticketAbort) wsTicketAbort = null;
    if (!isPageAlive() || !session || leaving || seq !== connectSeq) return;
    if (!ticket?.ws_url) {
      setConnectionState("error", "连接中断，重连中…");
      updatePlaybackControls();
      reconnectTimer = setTimeout(() => void connectSocket(), retryDelay);
      retryDelay = Math.min(retryDelay * 2, 3000);
      return;
    }
    if (socket) {
      const prev = socket;
      socket = null;
      try { prev.close(); } catch {}
    }
    const ws = new WebSocket(ticket.ws_url);
    socket = ws;

    ws.onopen = () => {
      if (!isPageAlive() || socket !== ws) return;
      retryDelay = 400;
      reportedProgress.clear();
      lastReportedSources = "";
      playbackSync.resetClockSamples();
      clockSamples = 3;
      ws.send(JSON.stringify({
        token: session.token,
        mediaDeltas: true,
        retryP2P: false,
        p2p: false,
        resumeCutTasks: false,
        sourceClipIds: localState?.local_clip_ids || [],
      }));
      clearInterval(pingTimer);
      pingTimer = setInterval(() => sendWS({type: "ping", clientTime: nowMs()}), 15000);
      sendNextClockSample();
    };

    ws.onmessage = ({data}) => {
      if (!isPageAlive() || socket !== ws || leaving) return;
      let msg;
      try {
        msg = JSON.parse(data);
      } catch {
        return;
      }
      if (msg.type === "pong") {
        if (Number.isFinite(msg.serverTime) && Number.isFinite(msg.clientTime)) {
          playbackSync.calibrate(msg);
          sendNextClockSample();
        }
        return;
      }
      if (!Array.isArray(msg.members)) {
        if (msg.type === "error") {
          if (playbackSync.pausePending) {
            playbackSync.cancelPendingPause();
          }
          if (isNotReadyPlayError(msg.error)) {
            forcePlaySuggested = true;
          }
          showNotice(msg.error, true);
          updatePlaybackControls();
        } else if (msg.type === "chunk_ready" && roomState) {
          const clip = (roomState.clips || []).find(c => c.id === msg.clipId);
          if (clip && clip.ready && clip.ready[msg.index] === false) {
            clip.ready[msg.index] = true;
            schedulePythonSync();
            renderRoom();
          }
        } else if (msg.type === "media_progress" && roomState) {
          for (const clip of roomState.clips || []) {
            if (msg.progress?.[clip.id]) clip.progress = msg.progress[clip.id];
          }
          renderRoom();
        } else if (msg.type === "playback_heartbeat" && roomState && msg.playback) {
          roomState.playback = msg.playback;
          playbackSync.update(msg.playback, {heartbeat: true});
          if (msg.playback.state === "playing") forcePlaySuggested = false;
          updatePlaybackControls();
        }
        brush.onMessage(msg);
        laser.onMessage(msg);
        return;
      }
      const prevClip = roomState?.activeClip || "";
      roomState = msg;
      if (msg.activeClip !== prevClip || msg.playback?.state === "playing") {
        forcePlaySuggested = false;
      }
      setConnectionState("connected", "已连接");
      if (msg.playback) {
        playbackSync.update(msg.playback);
      }
      brush.updateSnapshot(msg);
      laser.updateSnapshot(msg);
      schedulePythonSync();
      renderRoom();
    };

    ws.onclose = async ({code}) => {
      clearInterval(pingTimer);
      pingTimer = null;
      if (!isPageAlive() || socket !== ws || leaving) return;
      brush.disconnect();
      laser.disconnect();
      playbackSync.cancelPendingPause();
      if ([CLOSE_REPLACED, CLOSE_ENDED, CLOSE_EXPIRED].includes(code)) {
        const oldRoom = session?.room || "";
        abortPendingSocketTicket();
        socket = null;
        unloadVideo();
        resetRoomClientState();
        setConnectionState("idle", "未连接");
        await evoPost("/review-room/api/leave", {room: oldRoom}).catch(() => {});
        if (!isPageAlive()) return;
        session = null;
        roomState = null;
        renderRoom();
        showNotice(code === CLOSE_EXPIRED ? "房间已销毁或过期" : "会话已断开，已清理房间缓存", true);
        return;
      }
      setConnectionState("error", "连接中断，重连中…");
      updatePlaybackControls();
      reconnectTimer = setTimeout(() => void connectSocket(), retryDelay);
      retryDelay = Math.min(retryDelay * 2, 3000);
    };
  }

  async function probeServerConfig(serverUrl, {force = false} = {}) {
    if (!isPageAlive()) return;
    const wrap = byId("rrCreateKeyWrap");
    if (!wrap) return;
    const normalized = normalizeServerUrl(serverUrl || "");
    if (!normalized) {
      probeSeq += 1;
      lastProbedUrl = "";
      lastProbeOk = false;
      wrap.hidden = true;
      return;
    }
    if (!force && normalized === lastProbedUrl && lastProbeOk) return;
    const seq = ++probeSeq;
    lastProbedUrl = normalized;
    lastProbeOk = false;
    try {
      const cfg = await remoteRequest(normalized, "/api/config");
      if (!isPageAlive() || seq !== probeSeq) return;
      lastProbeOk = true;
      wrap.hidden = !cfg?.keyRequired;
    } catch {
      if (!isPageAlive() || seq !== probeSeq) return;
      lastProbeOk = false;
      wrap.hidden = false;
    }
  }

  function triggerImmediateServerProbe() {
    clearTimeout(serverProbeTimer);
    serverProbeTimer = null;
    if (!isPageAlive() || !serverUrlInput) return;
    void probeServerConfig(normalizeServerUrl(serverUrlInput.value));
  }

  if (serverUrlInput) {
    serverUrlInput.addEventListener("input", () => {
      clearTimeout(serverProbeTimer);
      serverProbeTimer = setTimeout(() => {
        serverProbeTimer = null;
        if (!isPageAlive()) return;
        void probeServerConfig(normalizeServerUrl(serverUrlInput.value));
      }, SERVER_PROBE_DEBOUNCE_MS);
    }, {signal: pageAbort.signal});
    serverUrlInput.addEventListener("change", triggerImmediateServerProbe, {signal: pageAbort.signal});
    serverUrlInput.addEventListener("blur", triggerImmediateServerProbe, {signal: pageAbort.signal});
  }

  byId("rrConfigForm").onsubmit = async event => {
    event.preventDefault();
    if (!isPageAlive()) return;
    clearTimeout(serverProbeTimer);
    serverProbeTimer = null;
    try {
      const res = await evoPost("/review-room/api/config", {
        server_url: serverUrlInput.value,
        nickname: byId("rrNickname").value,
        cache_limit_gb: byId("rrCacheLimit").value,
      });
      if (!isPageAlive()) return;
      savedServerUrl = res.server_url || "";
      root.dataset.serverUrl = savedServerUrl;
      serverUrlInput.value = savedServerUrl;
      updateServerSummary(savedServerUrl);
      renderCacheStats(res.cache);
      await probeServerConfig(savedServerUrl, {force: true});
      if (!isPageAlive()) return;
      settingsSavedOnOpen = true;
      closeDialog(settingsDialog);
      showNotice("配置已保存");
    } catch (err) {
      if (isPageAlive()) showNotice(err.message, true);
    }
  };

  function handleInviteParse(text) {
    const parsed = parseInvitation(text);
    if (!parsed) return;
    setEntryTab("join");
    if (parsed.serverUrl && serverUrlInput) {
      serverUrlInput.value = parsed.serverUrl;
      updateServerSummary(parsed.serverUrl);
      clearTimeout(serverProbeTimer);
      serverProbeTimer = null;
      void probeServerConfig(normalizeServerUrl(parsed.serverUrl));
    }
    byId("rrInviteInput").value = parsed.link;
    if (parsed.pass) byId("rrJoinPass").value = parsed.pass;
  }

  byId("rrInviteInput").addEventListener("paste", event => {
    const pasted = event.clipboardData?.getData("text") || "";
    if (parseInvitation(pasted)) {
      event.preventDefault();
      handleInviteParse(pasted);
    }
  }, {signal: pageAbort.signal});

  byId("rrInviteInput").addEventListener("change", () => handleInviteParse(byId("rrInviteInput").value), {
    signal: pageAbort.signal,
  });

  async function enterWithResponse(serverUrl, joined, name) {
    const next = await evoPost("/review-room/api/session", {
      payload: {
        server_url: serverUrl,
        room: joined.room,
        member: joined.member,
        token: joined.token,
        pass: joined.pass || byId("rrJoinPass").value.trim(),
        name,
        invite: joined.invite || `/?room=${joined.room}`,
      },
    });
    if (!isPageAlive()) return;
    savedServerUrl = serverUrl || "";
    root.dataset.serverUrl = savedServerUrl;
    localState = next;
    session = next.session;
    renderCacheStats(next.cache);
    renderRoom();
    connectSocket();
  }

  byId("rrCreateBtn").onclick = async () => {
    if (!isPageAlive()) return;
    const serverUrl = normalizeServerUrl(serverUrlInput.value);
    const name = byId("rrNickname").value.trim() || "玩家";
    if (!serverUrl) {
      showNotice("请先在设置中配置复盘房服务端地址", true);
      openDialog(settingsDialog);
      return;
    }
    try {
      const joined = await remoteRequest(serverUrl, "/api/rooms", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({name, key: byId("rrCreateKey").value.trim()}),
      });
      if (!isPageAlive()) return;
      updateServerSummary(serverUrl);
      await enterWithResponse(serverUrl, joined, name);
      if (isPageAlive()) showNotice("房间已创建");
    } catch (err) {
      if (isPageAlive()) showNotice(err.message, true);
    }
  };

  byId("rrJoinBtn").onclick = async () => {
    if (!isPageAlive()) return;
    const parsed = parseInvitation(byId("rrInviteInput").value);
    const serverUrl = normalizeServerUrl(parsed?.serverUrl || serverUrlInput.value);
    const pass = (byId("rrJoinPass").value || parsed?.pass || "").trim();
    const name = byId("rrNickname").value.trim() || "玩家";
    if (!serverUrl) {
      showNotice("请先配置服务端地址或粘贴完整邀请链接", true);
      openDialog(settingsDialog);
      return;
    }
    if (!parsed?.room) return showNotice("请粘贴有效的邀请链接或 16 位房间号", true);
    if (!pass) return showNotice("请填写房间口令", true);
    try {
      const joined = await remoteRequest(serverUrl, `/api/rooms/${encodeURIComponent(parsed.room)}/join`, {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({name, pass}),
      });
      if (!isPageAlive()) return;
      serverUrlInput.value = serverUrl;
      updateServerSummary(serverUrl);
      await enterWithResponse(serverUrl, {...joined, pass}, name);
      if (isPageAlive()) showNotice("已进入复盘房");
    } catch (err) {
      if (isPageAlive()) showNotice(err.message, true);
    }
  };

  async function handleCopyInvite() {
    if (!isPageAlive() || !session) return;
    const link = `${session.server_url}${session.invite || ("/?room=" + session.room)}`;
    const text = `${link}\n房间口令：${session.pass || ""}`;
    try {
      await navigator.clipboard.writeText(text);
      if (isPageAlive()) showNotice("已复制邀请链接和口令");
    } catch {
      if (isPageAlive()) showNotice(text);
    }
  }

  async function handlePickUpload() {
    if (!isPageAlive()) return;
    try {
      const res = await evoPost("/review-room/api/pick-upload");
      if (!isPageAlive() || res.cancelled) return;
      localState = res;
      renderCacheStats(res.cache);
      renderLogs(res.events);
      reportLocalStateToRoom();
      if (res.errors?.length) {
        showNotice(res.errors.join("；"), true);
      } else if (Array.isArray(res.queued) && res.queued.length) {
        showNotice(`已加入后台校验并上传队列（${res.queued.length} 个视频）`);
      } else if (res.queued) {
        showNotice("已加入后台校验并上传队列");
      } else if (res.results?.length) {
        const pending = res.results.some(item => item?.queued || item?.status === "queued" || item?.pending);
        showNotice(
          pending
            ? `已加入后台校验并上传队列（${res.results.length} 个视频）`
            : `已开始后台上传 ${res.results.length} 个视频`,
        );
      }
    } catch (err) {
      if (isPageAlive()) showNotice(err.message, true);
    }
  }

  byId("rrCopyInviteBtn")?.addEventListener("click", () => void handleCopyInvite(), {
    signal: pageAbort.signal,
  });
  byId("rrEmptyInviteBtn")?.addEventListener("click", () => void handleCopyInvite(), {
    signal: pageAbort.signal,
  });
  byId("rrPickUploadBtn")?.addEventListener("click", () => void handlePickUpload(), {
    signal: pageAbort.signal,
  });
  byId("rrEmptyUploadBtn")?.addEventListener("click", () => void handlePickUpload(), {
    signal: pageAbort.signal,
  });

  byId("rrLeaveBtn").onclick = async () => {
    if (!isPageAlive() || !session || leaving) return;
    const ok = await confirmAction({
      title: "离开复盘房",
      message: "离开后将断开房间连接并清空本次录像盘缓存。",
      confirmText: "离开房间",
      cancelText: "取消",
      danger: true,
    });
    if (!ok || !isPageAlive() || !session || leaving) return;
    leaving = true;
    abortPendingSocketTicket();
    clearTimeout(reconnectTimer);
    reconnectTimer = null;
    clearInterval(pingTimer);
    pingTimer = null;
    clearTimeout(syncTimer);
    syncTimer = null;
    if (isRoomFullscreen()) {
      await document.exitFullscreen?.().catch(() => {});
    }
    const oldSession = session;
    // 先彻底卸载 <video> 释放 Windows 文件句柄，再通知 Python 清理缓存目录
    unloadVideo();
    resetRoomClientState();
    setConnectionState("idle", "未连接");
    brush.disconnect();
    laser.disconnect();
    if (socket) {
      const old = socket;
      socket = null;
      try { old.close(); } catch {}
    }
    await remoteRequest(oldSession.server_url, `/api/rooms/${encodeURIComponent(oldSession.room)}/leave`, {
      method: "POST",
      headers: {Authorization: "Bearer " + oldSession.token},
    }).catch(() => {});
    const res = await evoPost("/review-room/api/leave", {room: oldSession.room}).catch(() => null);
    leaving = false;
    if (!isPageAlive()) return;
    session = null;
    roomState = null;
    if (res?.cache) renderCacheStats(res.cache);
    renderRoom();
    showNotice("已离开房间并清空本次录像盘缓存");
  };

  byId("rrClearCacheBtn").onclick = async () => {
    if (!isPageAlive()) return;
    try {
      const res = await evoPost("/review-room/api/cache/clear");
      if (!isPageAlive()) return;
      renderCacheStats(res.cache);
      showNotice(`已清理 ${formatBytes(res.cleared?.freed_bytes || 0)} 闲置缓存`);
    } catch (err) {
      if (isPageAlive()) showNotice(err.message, true);
    }
  };

  async function savePolicyConfig() {
    if (!isPageAlive()) return;
    const enabled = Boolean(byId("rrAutoCutToggle")?.checked);
    const exportMode = byId("rrAutoCutExportMode")?.value || "mix";
    bgUnloadEnabled = Boolean(byId("rrBgUnloadToggle")?.checked);
    try {
      const res = await evoPost("/review-room/api/autocut/config", {
        enabled: enabled ? "1" : "0",
        export_mode: exportMode,
        bg_unload: bgUnloadEnabled ? "1" : "0",
      });
      if (!isPageAlive()) return;
      renderAutoCut(res.autocut);
      if (!bgUnloadEnabled && bgUnloaded) resumeFromBackgroundUnload();
      showNotice("自动剪辑与轻量模式策略已更新");
    } catch (err) {
      if (isPageAlive()) showNotice(err.message, true);
    }
  }

  byId("rrAutoCutToggle")?.addEventListener("change", savePolicyConfig, {signal: pageAbort.signal});
  byId("rrAutoCutExportMode")?.addEventListener("change", savePolicyConfig, {signal: pageAbort.signal});
  byId("rrBgUnloadToggle")?.addEventListener("change", savePolicyConfig, {signal: pageAbort.signal});

  byId("rrAutoCutPickBtn")?.addEventListener("click", async () => {
    if (!isPageAlive()) return;
    try {
      const res = await evoPost("/review-room/api/autocut/run");
      if (!isPageAlive() || res.cancelled) return;
      renderAutoCut(res.autocut);
      showNotice(`已加入自动剪辑队列：${res.job?.video || ""}`);
    } catch (err) {
      if (isPageAlive()) showNotice(err.message, true);
    }
  }, {signal: pageAbort.signal});

  // 只在「页面真被藏起来」或「Apex 真在前台」时才卸载视频；
  // 第二屏点 Discord、弹出系统文件选择框等窗口失焦（blur）都不算，绝不能卸载还看得见的视频。
  function shouldBackgroundUnload() {
    return document.hidden || gameForeground;
  }

  function scheduleBackgroundUnload() {
    if (!isPageAlive() || !bgUnloadEnabled || !session || bgUnloaded || !currentSrcClip) return;
    if (bgUnloadTimer) return; // 防抖计时进行中：轮询每秒重复触发不能把计时重置
    bgUnloadTimer = setTimeout(async () => {
      bgUnloadTimer = null;
      if (!isPageAlive() || !bgUnloadEnabled || !session || bgUnloaded || !currentSrcClip) return;
      if (!shouldBackgroundUnload()) return;
      const before = await evoGet("/review-room/api/metrics").catch(() => null);
      if (!isPageAlive() || !bgUnloadEnabled || !session || bgUnloaded || !currentSrcClip) return;
      if (!shouldBackgroundUnload()) return;
      bgPendingMemoryBefore = before?.memory?.webview2_mb ?? null;
      bgUnloaded = true;
      unloadVideo();
      const emptyTitle = byId("rrEmptyTitle");
      const emptyHint = byId("rrEmptyHint");
      const emptyActions = byId("rrEmptyActions");
      if (emptyTitle) emptyTitle.textContent = "已切入后台轻量模式（视频已卸载）";
      if (emptyHint) emptyHint.textContent = "切回窗口后自动恢复当前进度，房间同步保持在线。";
      if (emptyActions) emptyActions.hidden = true;
      const hint = byId("rrPolicyHint");
      if (hint) hint.textContent = "后台轻量模式生效中 · 视频解码器已释放";
      clearTimeout(bgMetricsTimer);
      bgMetricsTimer = setTimeout(async () => {
        bgMetricsTimer = null;
        if (!isPageAlive() || !bgUnloaded) return;
        const after = await evoGet("/review-room/api/metrics").catch(() => null);
        if (!isPageAlive() || !bgUnloaded) return;
        fluency.recordUnloadCycle({
          action: "unload",
          memoryBeforeUnloadMb: bgPendingMemoryBefore,
          memoryAfterUnloadMb: after?.memory?.webview2_mb ?? null,
        });
      }, 1500);
    }, BG_UNLOAD_DELAY_MS);
  }

  function resumeFromBackgroundUnload() {
    clearBackgroundUnloadTimers();
    if (!isPageAlive() || !bgUnloaded) return;
    bgUnloaded = false;
    bgResumeStartedAt = performance.now();
    syncPlayerMedia();
  }

  // 统一入口：页面隐藏或游戏在前台 → 排队卸载；两者都不成立 → 取消排队并恢复。
  function evaluateBackgroundState() {
    if (!isPageAlive()) return;
    if (shouldBackgroundUnload()) scheduleBackgroundUnload();
    else resumeFromBackgroundUnload();
  }

  // 用户在页面里点了播放 / 拖进度 / 逐帧 / 切段：页面显然在前台，立即恢复（不等下一次轮询）。
  function resumeOnUserAction() {
    if (!bgUnloaded) return;
    gameForeground = false;
    resumeFromBackgroundUnload();
  }

  document.addEventListener("visibilitychange", evaluateBackgroundState, {signal: pageAbort.signal});
  window.addEventListener("focus", evaluateBackgroundState, {signal: pageAbort.signal});

  byId("rrExportMetricsBtn")?.addEventListener("click", async () => {
    if (!isPageAlive()) return;
    try {
      const serverMetrics = await evoGet("/review-room/api/metrics");
      if (!isPageAlive()) return;
      const report = fluency.snapshot({
        buildTag: root.dataset.buildTag || "",
        inRoom: Boolean(session),
        bgUnloadEnabled,
        backend: serverMetrics,
      });
      const blob = new Blob([JSON.stringify(report, null, 2)], {type: "application/json"});
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = `evo-review-fluency-${new Date().toISOString().replace(/[:.]/g, "-")}.json`;
      a.click();
      setTimeout(() => URL.revokeObjectURL(url), 2000);
      const wvMb = serverMetrics?.memory?.webview2_mb ?? 0;
      const p99 = report.frameIntervalMs?.p99 ?? 0;
      const dropped = report.playbackQuality?.droppedVideoFrames ?? 0;
      showNotice(`已导出流畅度诊断（WebView2 ${wvMb} MB · 帧间隔 P99 ${p99} ms · 丢帧 ${dropped}）`);
    } catch (err) {
      if (isPageAlive()) showNotice(err.message, true);
    }
  }, {signal: pageAbort.signal});

  function handlePlayToggle() {
    if (!isPageAlive()) return;
    const clipId = resolveActiveClipId(roomState);
    if (!clipId || !roomState?.playback) return;
    resumeOnUserAction();
    playbackSync.resumeAfterAudioGesture();
    if (roomState.playback.state === "playing") {
      if (playbackSync.pausePending) {
        playbackSync.cancelPendingPause();
        const cmd = buildPlayCommand(clipId);
        if (cmd) sendWS(cmd);
        updatePlaybackControls();
        return;
      }
      const pausePayload = playbackSync.pauseLocally();
      const cmd = buildPauseCommand(clipId, pausePayload);
      if (cmd) sendWS(cmd);
      player.dispatchEvent(new Event("pausepending"));
      updatePlaybackControls();
      return;
    }
    playbackSync.cancelPendingPause();
    const cmd = buildPlayCommand(clipId);
    if (cmd) sendWS(cmd);
  }

  playToggle.onclick = handlePlayToggle;

  if (forcePlayBtn) {
    forcePlayBtn.onclick = () => {
      if (!isPageAlive()) return;
      const clipId = resolveActiveClipId(roomState);
      if (!clipId) return;
      resumeOnUserAction();
      playbackSync.cancelPendingPause();
      playbackSync.resumeAfterAudioGesture();
      const cmd = buildForcePlayCommand(clipId);
      if (cmd) sendWS(cmd);
    };
  }

  seekInput.onchange = () => {
    if (!isPageAlive()) return;
    const clipId = resolveActiveClipId(roomState);
    const activeClip = (roomState?.clips || []).find(c => c.id === clipId);
    const duration = (Number.isFinite(player.duration) && player.duration > 0)
      ? player.duration
      : (Number(activeClip?.duration) || 0);
    if (!clipId || duration <= 0) return;
    resumeOnUserAction();
    const target = (Number(seekInput.value) / 1000) * duration;
    playbackSync.cancelPendingPause();
    const cmd = buildSeekCommand(clipId, target);
    if (cmd) sendWS(cmd);
  };

  byId("rrStepBack").onclick = () => {
    if (!isPageAlive()) return;
    resumeOnUserAction();
    const cmd = buildStepCommand(resolveActiveClipId(roomState), -1);
    if (cmd) sendWS(cmd);
  };

  byId("rrStepFwd").onclick = () => {
    if (!isPageAlive()) return;
    resumeOnUserAction();
    const cmd = buildStepCommand(resolveActiveClipId(roomState), 1);
    if (cmd) sendWS(cmd);
  };

  if (prevClipBtn) {
    prevClipBtn.onclick = () => {
      if (!isPageAlive()) return;
      const targetId = findAdjacentClipId(roomState, -1);
      if (!targetId) return;
      resumeOnUserAction();
      selectClip(targetId);
    };
  }

  if (nextClipBtn) {
    nextClipBtn.onclick = () => {
      if (!isPageAlive()) return;
      const targetId = findAdjacentClipId(roomState, 1);
      if (!targetId) return;
      resumeOnUserAction();
      selectClip(targetId);
    };
  }

  rateSelect.onchange = () => {
    if (!isPageAlive()) return;
    const cmd = buildSetRateCommand(resolveActiveClipId(roomState), Number(rateSelect.value) || 1);
    if (cmd) sendWS(cmd);
  };

  volumeInput.oninput = () => {
    if (!isPageAlive()) return;
    const vol = Math.max(0, Math.min(1, Number(volumeInput.value) || 0));
    player.volume = vol;
    if (vol > 0) {
      lastNonZeroVolume = vol;
      player.muted = false;
    } else {
      player.muted = true;
    }
    syncAudioControls();
  };

  document.addEventListener("keydown", event => {
    if (!isPageAlive() || !session) return;
    if (event.ctrlKey || event.metaKey || event.altKey) return;
    const target = event.target;
    if (target instanceof Element && target.closest("input, textarea, select, [contenteditable]")) {
      return;
    }
    if (document.querySelector("dialog[open]")) return;

    if (event.code === "Space") {
      event.preventDefault();
      if (!playToggle?.disabled) handlePlayToggle();
    } else if (event.code === "ArrowLeft") {
      const btn = byId("rrStepBack");
      if (btn && !btn.disabled) {
        event.preventDefault();
        btn.click();
      }
    } else if (event.code === "ArrowRight") {
      const btn = byId("rrStepFwd");
      if (btn && !btn.disabled) {
        event.preventDefault();
        btn.click();
      }
    } else if (event.code === "KeyB") {
      const btn = byId("brushToggle");
      if (btn && !btn.disabled) {
        event.preventDefault();
        btn.click();
      }
    } else if (event.code === "KeyL") {
      const btn = byId("laserToggle");
      if (btn && !btn.disabled) {
        event.preventDefault();
        btn.click();
      }
    } else if (event.code === "KeyM") {
      event.preventDefault();
      toggleMute();
    } else if (event.code === "KeyT") {
      event.preventDefault();
      toggleTheater();
    } else if (event.code === "KeyF") {
      event.preventDefault();
      void toggleFullscreen();
    } else if (event.key === "?" || (event.code === "Slash" && event.shiftKey)) {
      event.preventDefault();
      openDialog(shortcutsDialog);
    }
  }, {signal: pageAbort.signal});

  function disposePage() {
    if (disposed) return;
    disposed = true;
    abortPendingSocketTicket();
    clearInterval(pollTimer);
    pollTimer = null;
    clearInterval(pingTimer);
    pingTimer = null;
    clearTimeout(reconnectTimer);
    reconnectTimer = null;
    clearTimeout(syncTimer);
    syncTimer = null;
    clearTimeout(noticeTimer);
    noticeTimer = null;
    clearTimeout(serverProbeTimer);
    serverProbeTimer = null;
    clearBackgroundUnloadTimers();
    clipListEntries.clear();
    pageAbort.abort();
    closeDialog(settingsDialog);
    closeDialog(shortcutsDialog);
    closeDialog(clearDialog);
    try { fluency.destroy(); } catch {}
    try { brush.disconnect(); } catch {}
    try { laser.disconnect(); } catch {}
    try { unloadVideo(); } catch {}
    try { playbackSync.clearRoom(); } catch {}
    if (socket) {
      const old = socket;
      socket = null;
      try { old.close(); } catch {}
    }
  }

  if (!Array.isArray(window.__evoPageCleanup)) {
    window.__evoPageCleanup = [];
  }
  window.__evoPageCleanup.push(disposePage);
  window.addEventListener("pagehide", disposePage, {signal: pageAbort.signal});

  async function boot() {
    if (!isPageAlive()) return;
    updateServerSummary(savedServerUrl);
    syncWorkspaceLayout();
    syncFullscreenButton();
    syncAudioControls();
    startPollingLocal();
    try {
      const state = await evoGet("/review-room/api/state");
      if (!isPageAlive()) return;
      localState = state;
      renderCacheStats(state.cache);
      renderAutoCut(state.autocut);
      renderLogs(state.events);
      if (typeof state.bg_unload === "boolean") {
        bgUnloadEnabled = state.bg_unload;
        const el = byId("rrBgUnloadToggle");
        if (el) el.checked = bgUnloadEnabled;
      }
      if (state.session) {
        session = state.session;
        renderRoom();
        connectSocket();
      } else {
        updateServerSummary(savedServerUrl);
        await probeServerConfig(normalizeServerUrl(serverUrlInput.value), {force: true});
      }
    } catch (err) {
      if (isPageAlive()) showNotice(err.message, true);
    }
  }

  void boot();
}
