import {createPlaybackSync, formatTime} from "./playback.mjs";
import {mountBrush} from "./brush.mjs";
import {mountLaser} from "./laser.mjs";
import {normalizeServerUrl, parseInvitation} from "./invitation.mjs";

const byId = id => document.getElementById(id);
const root = byId("rrApp");
const evoToken = root.dataset.evoToken || "";

const CLOSE_REPLACED = 4000;
const CLOSE_ENDED = 4001;
const CLOSE_EXPIRED = 4004;

let session = null; // { server_url, room, member, token, pass, name, invite }
let socket = null;
let roomState = null;
let localState = null;
let reconnectTimer = null;
let pollTimer = null;
let pingTimer = null;
let syncTimer = null;
let retryDelay = 400;
let leaving = false;
let currentSrcClip = "";
let readyClip = null;
let reportedProgress = new Map();
let lastReportedSources = "";
let noticeTimer = null;
let clockOffset = 0;

const player = byId("rrPlayer");
const seekInput = byId("rrSeek");
const timeLabel = byId("rrTimeLabel");
const playToggle = byId("rrPlayToggle");
const rateSelect = byId("rrRate");
const volumeInput = byId("rrVolume");

function showNotice(text, isError = false) {
  const box = byId("rrNotice");
  clearTimeout(noticeTimer);
  box.textContent = text || "";
  box.classList.toggle("is-error", Boolean(isError));
  box.hidden = !text;
  if (text) {
    noticeTimer = setTimeout(() => {
      box.hidden = true;
      box.textContent = "";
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

async function evoPost(path, fields = {}) {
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
  const resp = await fetch(serverUrl + path, options);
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
  if (socket && socket.readyState === WebSocket.OPEN) {
    socket.send(JSON.stringify(command));
  }
}

function nowMs() {
  return performance.timeOrigin + performance.now();
}

const playbackSync = createPlaybackSync({
  now: () => nowMs() + clockOffset,
});

const brush = mountBrush({
  player,
  localClip: () => readyClip,
  memberId: () => session?.member,
  send: sendWS,
  onEnable: () => laser.disable(),
  onActiveChange: active => byId("brushToggle").classList.toggle("rr-btn-on", active),
  pausePending: () => false,
});

const laser = mountLaser({
  player,
  localClip: () => readyClip,
  memberId: () => session?.member,
  send: sendWS,
  onEnable: () => brush.disable(),
  onActiveChange: active => byId("laserToggle").classList.toggle("rr-btn-on", active),
});

function renderCacheStats(cache) {
  if (!cache) return;
  const used = formatBytes(cache.total_bytes);
  const limit = formatBytes(cache.limit_bytes);
  const free = cache.disk_free_bytes != null ? ` · 磁盘剩余 ${formatBytes(cache.disk_free_bytes)}` : "";
  byId("rrCacheText").textContent = `录像盘缓存：${used} / ${limit}（${cache.clip_count || 0} 段）${free}`;
  const note = byId("rrCacheRootNote");
  if (note && cache.root) note.textContent = "缓存目录：" + cache.root;
}

function renderLogs(events = []) {
  const list = byId("rrLogList");
  list.replaceChildren();
  for (const item of [...events].reverse().slice(0, 15)) {
    const li = document.createElement("li");
    const t = new Date((item.ts || 0) * 1000).toLocaleTimeString();
    li.textContent = `[${t}] ${item.message}`;
    list.append(li);
  }
}

function unloadVideo() {
  currentSrcClip = "";
  readyClip = null;
  player.pause();
  player.removeAttribute("src");
  player.load();
  player.hidden = true;
  byId("rrEmptyStage").hidden = false;
}

function mediaUrlFor(roomId, clipId) {
  return `/review-room/media/${encodeURIComponent(roomId)}/${encodeURIComponent(clipId)}?t=${encodeURIComponent(evoToken)}`;
}

function syncPlayerMedia() {
  if (!session || !roomState) {
    unloadVideo();
    return;
  }
  const activeId = roomState.activeClip || "";
  const clip = (roomState.clips || []).find(c => c.id === activeId);
  if (!clip) {
    unloadVideo();
    byId("rrEmptyTitle").textContent = "房间里还没有片段";
    byId("rrEmptyHint").textContent = "点击右上角「上传本地视频」，或等待队友上传。";
    return;
  }
  const dl = localState?.downloads?.[activeId];
  const isLocal = (localState?.local_clip_ids || []).includes(activeId);
  const readyOnDisk = isLocal || Boolean(dl?.complete);
  if (!readyOnDisk) {
    if (currentSrcClip) unloadVideo();
    const pct = dl && dl.size ? Math.floor((dl.received * 100) / dl.size) : 0;
    byId("rrEmptyTitle").textContent = `正在缓存到录像盘 · ${pct}%`;
    byId("rrEmptyHint").textContent = clip.displayName || clip.name;
    return;
  }
  if (currentSrcClip === activeId && player.getAttribute("src")) return;
  currentSrcClip = activeId;
  readyClip = null;
  byId("rrEmptyStage").hidden = true;
  player.hidden = false;
  player.src = mediaUrlFor(session.room, activeId);
  player.load();
}

function applyPlaybackState() {
  if (!roomState?.playback || !readyClip || readyClip !== roomState.activeClip) return;
  const pb = roomState.playback;
  playToggle.textContent = pb.state === "playing" ? "暂停" : "播放";
  if (Number.isFinite(pb.rate) && pb.rate > 0) {
    if (Math.abs(player.playbackRate - pb.rate) > 0.01) player.playbackRate = pb.rate;
    rateSelect.value = String(pb.rate);
  }
  const target = playbackSync.targetTime(pb);
  if (Number.isFinite(target) && Number.isFinite(player.duration) && player.duration > 0) {
    const clamped = Math.max(0, Math.min(player.duration, target));
    const drift = Math.abs((player.currentTime || 0) - clamped);
    if (pb.state === "paused" ? drift > 0.04 : drift > 0.35) {
      try { player.currentTime = clamped; } catch {}
    }
  }
  if (pb.state === "playing" && player.paused) {
    player.play().catch(() => {});
  } else if (pb.state !== "playing" && !player.paused) {
    player.pause();
  }
}

player.addEventListener("loadeddata", () => {
  if (!currentSrcClip || !roomState || currentSrcClip !== roomState.activeClip) return;
  readyClip = currentSrcClip;
  reportClipProgress(readyClip, 1);
  applyPlaybackState();
});

player.addEventListener("timeupdate", () => {
  if (!Number.isFinite(player.duration) || player.duration <= 0) return;
  if (!seekInput.matches(":active")) {
    seekInput.value = String(Math.round((player.currentTime / player.duration) * 1000));
  }
  timeLabel.textContent = `${formatTime(player.currentTime)} / ${formatTime(player.duration)}`;
});

function reportClipProgress(clipId, progress, deferred = false) {
  const rounded = progress >= 1 ? 1 : Math.max(0, Math.min(0.99, Math.round(progress * 100) / 100));
  const sig = `${rounded}:${deferred}`;
  if (reportedProgress.get(clipId) === sig) return;
  reportedProgress.set(clipId, sig);
  sendWS({type: "media_progress", clipId, progress: rounded, deferred, autoPaused: false, route: ""});
}

function reportLocalStateToRoom() {
  if (!localState || !roomState || !socket || socket.readyState !== WebSocket.OPEN) return;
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

function renderRoom() {
  const inRoom = Boolean(session);
  byId("rrEntrySection").hidden = inRoom;
  byId("rrRoomSection").hidden = !inRoom;
  if (!inRoom) return;
  byId("rrRoomLabel").textContent = `房间 ${session.room}`;
  if (!roomState) return;

  const membersBox = byId("rrMembers");
  membersBox.replaceChildren();
  const online = (roomState.members || []).filter(m => m.online);
  for (const m of roomState.members || []) {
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

  const clips = roomState.clips || [];
  byId("rrClipCount").textContent = String(clips.length);
  const list = byId("rrClipList");
  list.replaceChildren();
  for (const clip of clips) {
    const li = document.createElement("li");
    li.className = "rr-clip-item" + (clip.id === roomState.activeClip ? " is-active" : "");
    const top = document.createElement("div");
    top.className = "rr-clip-top";
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "rr-clip-title";
    btn.textContent = clip.displayName || clip.name;
    btn.title = clip.name;
    btn.onclick = () => sendWS({type: "select_clip", clipId: clip.id});
    top.append(btn);
    if (session.member === roomState.host || clip.uploader === session.member) {
      const del = document.createElement("button");
      del.type = "button";
      del.className = "btn";
      del.textContent = "删";
      del.onclick = () => sendWS({type: "delete_clip", clipId: clip.id});
      top.append(del);
    }

    const dl = localState?.downloads?.[clip.id];
    const isLocal = (localState?.local_clip_ids || []).includes(clip.id);
    const readyCount = online.filter(m => clip.progress?.[m.id] === 1).length;
    const serverReady = (clip.ready || []).filter(Boolean).length;
    const totalChunks = (clip.ready || []).length || 1;
    let statusText = `${readyCount}/${online.length} 就绪`;
    let pct = 100;
    if (isLocal) {
      pct = Math.round((serverReady * 100) / totalChunks);
      statusText = pct < 100 ? `上传 ${pct}%` : `已上传 · ${readyCount}/${online.length} 就绪`;
    } else if (dl && !dl.complete) {
      pct = Math.round((dl.progress || 0) * 100);
      statusText = dl.error ? `失败：${dl.error}` : `缓存中 ${pct}%`;
    } else if (!dl) {
      pct = Math.round((serverReady * 100) / totalChunks);
      statusText = pct < 100 ? `等待上传 ${pct}%` : "等待缓存";
    }

    const meta = document.createElement("div");
    meta.className = "rr-clip-meta";
    const owner = document.createElement("span");
    owner.textContent = (clip.uploader === session.member ? "我" : (clip.uploaderName || "队友")) + " · " + formatBytes(clip.size);
    const st = document.createElement("span");
    st.textContent = statusText;
    meta.append(owner, st);

    const bar = document.createElement("div");
    bar.className = "rr-progress-bar";
    const fill = document.createElement("div");
    fill.className = "rr-progress-fill";
    fill.style.width = `${Math.max(0, Math.min(100, pct))}%`;
    bar.append(fill);

    li.append(top, meta, bar);
    list.append(li);
  }

  syncPlayerMedia();
  applyPlaybackState();
}

function schedulePythonSync() {
  if (!session || !roomState) return;
  if (syncTimer) return;
  syncTimer = setTimeout(async () => {
    syncTimer = null;
    if (!session || !roomState) return;
    try {
      const next = await evoPost("/review-room/api/sync", {snapshot: roomState});
      localState = next;
      renderCacheStats(next.cache);
      renderLogs(next.events);
      reportLocalStateToRoom();
      renderRoom();
    } catch {}
  }, 120);
}

function startPollingLocal() {
  clearInterval(pollTimer);
  pollTimer = setInterval(async () => {
    try {
      const next = await evoGet("/review-room/api/state");
      localState = next;
      renderCacheStats(next.cache);
      renderLogs(next.events);
      if (session && roomState) {
        reportLocalStateToRoom();
        renderRoom();
      }
    } catch {}
  }, 1000);
}

function connectSocket() {
  if (!session || leaving) return;
  clearTimeout(reconnectTimer);
  const wsUrl = new URL(`/api/rooms/${encodeURIComponent(session.room)}/socket`, session.server_url);
  wsUrl.protocol = wsUrl.protocol === "https:" ? "wss:" : "ws:";
  const ws = new WebSocket(wsUrl);
  socket = ws;
  byId("rrConnStatus").textContent = "正在连接…";

  ws.onopen = () => {
    if (socket !== ws) return;
    retryDelay = 400;
    reportedProgress.clear();
    lastReportedSources = "";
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
    sendWS({type: "ping", clientTime: nowMs()});
  };

  ws.onmessage = ({data}) => {
    if (socket !== ws || leaving) return;
    const msg = JSON.parse(data);
    if (msg.type === "pong" && Number.isFinite(msg.serverTime) && Number.isFinite(msg.clientTime)) {
      const rtt = nowMs() - msg.clientTime;
      clockOffset = msg.serverTime - (msg.clientTime + rtt / 2);
      return;
    }
    if (!Array.isArray(msg.members)) {
      if (msg.type === "error") showNotice(msg.error, true);
      if (msg.type === "chunk_ready" && roomState) {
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
      } else if (msg.type === "playback" && roomState) {
        roomState.playback = msg.playback;
        applyPlaybackState();
      }
      brush.onMessage(msg);
      laser.onMessage(msg);
      return;
    }
    roomState = msg;
    byId("rrConnStatus").textContent = "已连接（中转模式）";
    brush.updateSnapshot(msg);
    laser.updateSnapshot(msg);
    schedulePythonSync();
    renderRoom();
  };

  ws.onclose = async ({code}) => {
    clearInterval(pingTimer);
    if (socket !== ws || leaving) return;
    brush.disconnect();
    laser.disconnect();
    if ([CLOSE_REPLACED, CLOSE_ENDED, CLOSE_EXPIRED].includes(code)) {
      unloadVideo();
      await evoPost("/review-room/api/leave", {room: session?.room || ""}).catch(() => {});
      session = null;
      roomState = null;
      renderRoom();
      showNotice(code === CLOSE_EXPIRED ? "房间已销毁或过期" : "会话已断开，已清理房间缓存", true);
      return;
    }
    byId("rrConnStatus").textContent = "连接中断，正在重连…";
    reconnectTimer = setTimeout(connectSocket, retryDelay);
    retryDelay = Math.min(retryDelay * 2, 3000);
  };
}

async function probeServerConfig(serverUrl) {
  const wrap = byId("rrCreateKeyWrap");
  if (!serverUrl) {
    wrap.hidden = true;
    return;
  }
  try {
    const cfg = await remoteRequest(serverUrl, "/api/config");
    wrap.hidden = !cfg?.keyRequired;
  } catch {
    wrap.hidden = false;
  }
}

byId("rrConfigForm").onsubmit = async event => {
  event.preventDefault();
  try {
    const res = await evoPost("/review-room/api/config", {
      server_url: byId("rrServerUrl").value,
      nickname: byId("rrNickname").value,
      cache_limit_gb: byId("rrCacheLimit").value,
    });
    byId("rrServerUrl").value = res.server_url || "";
    renderCacheStats(res.cache);
    await probeServerConfig(res.server_url);
    showNotice("配置已保存");
  } catch (err) {
    showNotice(err.message, true);
  }
};

function handleInviteParse(text) {
  const parsed = parseInvitation(text);
  if (!parsed) return;
  if (parsed.serverUrl) byId("rrServerUrl").value = parsed.serverUrl;
  byId("rrInviteInput").value = parsed.link;
  if (parsed.pass) byId("rrJoinPass").value = parsed.pass;
}

byId("rrInviteInput").addEventListener("paste", event => {
  const pasted = event.clipboardData?.getData("text") || "";
  if (parseInvitation(pasted)) {
    event.preventDefault();
    handleInviteParse(pasted);
  }
});

byId("rrInviteInput").addEventListener("change", () => handleInviteParse(byId("rrInviteInput").value));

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
  localState = next;
  session = next.session;
  renderCacheStats(next.cache);
  renderRoom();
  connectSocket();
}

byId("rrCreateBtn").onclick = async () => {
  const serverUrl = normalizeServerUrl(byId("rrServerUrl").value);
  const name = byId("rrNickname").value.trim() || "玩家";
  if (!serverUrl) return showNotice("请先填写有效的复盘房服务端地址", true);
  try {
    const joined = await remoteRequest(serverUrl, "/api/rooms", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({name, key: byId("rrCreateKey").value.trim()}),
    });
    await enterWithResponse(serverUrl, joined, name);
    showNotice("房间已创建");
  } catch (err) {
    showNotice(err.message, true);
  }
};

byId("rrJoinBtn").onclick = async () => {
  const parsed = parseInvitation(byId("rrInviteInput").value);
  const serverUrl = normalizeServerUrl(parsed?.serverUrl || byId("rrServerUrl").value);
  const pass = (byId("rrJoinPass").value || parsed?.pass || "").trim();
  const name = byId("rrNickname").value.trim() || "玩家";
  if (!serverUrl) return showNotice("请先填写复盘房服务端地址或粘贴完整邀请链接", true);
  if (!parsed?.room) return showNotice("请粘贴有效的邀请链接或 16 位房间号", true);
  if (!pass) return showNotice("请填写房间口令", true);
  try {
    const joined = await remoteRequest(serverUrl, `/api/rooms/${encodeURIComponent(parsed.room)}/join`, {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({name, pass}),
    });
    byId("rrServerUrl").value = serverUrl;
    await enterWithResponse(serverUrl, {...joined, pass}, name);
    showNotice("已进入复盘房");
  } catch (err) {
    showNotice(err.message, true);
  }
};

byId("rrCopyInviteBtn").onclick = async () => {
  if (!session) return;
  const link = `${session.server_url}${session.invite || ("/?room=" + session.room)}`;
  const text = `${link}\n房间口令：${session.pass || ""}`;
  try {
    await navigator.clipboard.writeText(text);
    showNotice("已复制邀请链接和口令");
  } catch {
    showNotice(text);
  }
};

byId("rrPickUploadBtn").onclick = async () => {
  try {
    const res = await evoPost("/review-room/api/pick-upload");
    if (res.cancelled) return;
    localState = res;
    renderCacheStats(res.cache);
    renderLogs(res.events);
    reportLocalStateToRoom();
    if (res.errors?.length) {
      showNotice(res.errors.join("；"), true);
    } else if (res.results?.length) {
      showNotice(`已开始后台上传 ${res.results.length} 个视频`);
    }
  } catch (err) {
    showNotice(err.message, true);
  }
};

byId("rrLeaveBtn").onclick = async () => {
  if (!session) return;
  leaving = true;
  clearTimeout(reconnectTimer);
  clearInterval(pingTimer);
  const oldSession = session;
  // 先彻底卸载 <video> 释放 Windows 文件句柄，再通知 Python 清理缓存目录
  unloadVideo();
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
  session = null;
  roomState = null;
  leaving = false;
  if (res?.cache) renderCacheStats(res.cache);
  renderRoom();
  showNotice("已离开房间并清空本次录像盘缓存");
};

byId("rrClearCacheBtn").onclick = async () => {
  try {
    const res = await evoPost("/review-room/api/cache/clear");
    renderCacheStats(res.cache);
    showNotice(`已清理 ${formatBytes(res.cleared?.freed_bytes || 0)} 闲置缓存`);
  } catch (err) {
    showNotice(err.message, true);
  }
};

playToggle.onclick = () => {
  if (!roomState?.playback) return;
  const cmd = roomState.playback.state === "playing" ? "pause" : "play";
  sendWS({type: cmd});
};

seekInput.onchange = () => {
  if (!Number.isFinite(player.duration) || player.duration <= 0) return;
  const target = (Number(seekInput.value) / 1000) * player.duration;
  sendWS({type: "seek", time: target});
};

byId("rrStepBack").onclick = () => sendWS({type: "step", delta: -1 / 60});
byId("rrStepFwd").onclick = () => sendWS({type: "step", delta: 1 / 60});
rateSelect.onchange = () => sendWS({type: "set_rate", rate: Number(rateSelect.value) || 1});
volumeInput.oninput = () => { player.volume = Number(volumeInput.value); };

for (const btn of document.querySelectorAll("#clearDialog [data-close]")) {
  btn.onclick = () => byId("clearDialog").close();
}

async function boot() {
  startPollingLocal();
  try {
    const state = await evoGet("/review-room/api/state");
    localState = state;
    renderCacheStats(state.cache);
    renderLogs(state.events);
    if (state.session) {
      session = state.session;
      renderRoom();
      connectSocket();
    } else {
      await probeServerConfig(normalizeServerUrl(byId("rrServerUrl").value));
    }
  } catch (err) {
    showNotice(err.message, true);
  }
}

void boot();
