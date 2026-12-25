// 复盘房片段分组整理、上下段导航与传输状态描述（纯函数，对齐服务端 arrangement.go / rooms.go）

export const UNGROUPED_SECTION_ID = "__ungrouped__";

function clampPct(value) {
  if (!Number.isFinite(value)) return 0;
  return Math.max(0, Math.min(100, Math.round(value)));
}

function readTimeWindow(obj) {
  if (!obj || typeof obj !== "object") return null;
  const startMs = Number(obj.startMs);
  const endMs = Number(obj.endMs);
  if (!Number.isFinite(startMs) || !Number.isFinite(endMs) || startMs < 0 || endMs <= startMs) {
    return null;
  }
  return {startMs, endMs};
}

function formatOffsetMs(ms) {
  const totalSec = Math.max(0, Math.floor(ms / 1000));
  const hours = Math.floor(totalSec / 3600);
  const minutes = Math.floor((totalSec % 3600) / 60);
  const seconds = totalSec % 60;
  const mm = String(minutes).padStart(2, "0");
  const ss = String(seconds).padStart(2, "0");
  return hours > 0 ? `${hours}:${mm}:${ss}` : `${mm}:${ss}`;
}

function resolveGroupTitle(group) {
  const raw = typeof group?.name === "string" && group.name.trim()
    ? group.name.trim()
    : (typeof group?.title === "string" && group.title.trim() ? group.title.trim() : "");
  return raw || "未命名分组";
}

function buildSectionSubtitle(group, clips, isNamedGroup) {
  if (group && typeof group.subtitle === "string" && group.subtitle.trim()) {
    return group.subtitle.trim();
  }
  const countText = `${clips.length} 段`;
  if (!isNamedGroup) return countText;

  let minStart = Infinity;
  let maxEnd = -Infinity;
  const groupWindow = readTimeWindow(group?.autoCut) || readTimeWindow(group);
  if (groupWindow) {
    minStart = groupWindow.startMs;
    maxEnd = groupWindow.endMs;
  } else {
    for (const clip of clips) {
      const win = readTimeWindow(clip?.autoCut);
      if (!win) continue;
      if (win.startMs < minStart) minStart = win.startMs;
      if (win.endMs > maxEnd) maxEnd = win.endMs;
    }
  }
  if (Number.isFinite(minStart) && Number.isFinite(maxEnd) && maxEnd > minStart) {
    return `${countText} · ${formatOffsetMs(minStart)}–${formatOffsetMs(maxEnd)}`;
  }
  return countText;
}

function extractId(entry) {
  if (typeof entry === "string") return entry;
  if (entry && typeof entry === "object" && typeof entry.id === "string") return entry.id;
  return "";
}

/**
 * 将房间快照中的片段按分组与编排顺序整理为可渲染的分组列表。
 * 同时兼容：
 * 1. Go 服务端标准快照：`roomState.groups` + `clip.groupId`
 * 2. 编排对象格式：`roomState.arrangement.groups`（支持 `clipIds`/`clips` 或 `clip.groupId`）与 `roomState.arrangement.order`
 *
 * 保证不丢失、不重复 `roomState.clips` 中的任何有效片段。
 */
export function buildClipSections(roomState) {
  const rawClips = Array.isArray(roomState?.clips) ? roomState.clips : [];
  const uniqueClips = [];
  const clipById = new Map();
  for (const clip of rawClips) {
    if (!clip || typeof clip !== "object") continue;
    const id = typeof clip.id === "string" ? clip.id : "";
    if (!id || clipById.has(id)) continue;
    clipById.set(id, clip);
    uniqueClips.push(clip);
  }
  if (!uniqueClips.length) {
    return {sections: [], orderedIds: []};
  }

  const arrangement = roomState?.arrangement && typeof roomState.arrangement === "object"
    ? roomState.arrangement
    : null;
  const rawOrder = Array.isArray(arrangement?.order) ? arrangement.order : [];

  let rawGroups = [];
  if (Array.isArray(arrangement?.groups) && arrangement.groups.length > 0) {
    rawGroups = arrangement.groups;
  } else if (arrangement?.groups && typeof arrangement.groups === "object" && !Array.isArray(arrangement.groups)) {
    rawGroups = Object.entries(arrangement.groups).map(([id, g]) =>
      g && typeof g === "object" ? {id, ...g} : {id, name: String(g || "")}
    );
  } else if (Array.isArray(roomState?.groups) && roomState.groups.length > 0) {
    rawGroups = roomState.groups;
  }

  const groupMap = new Map();
  const normalizedGroups = [];
  for (const g of rawGroups) {
    if (!g || typeof g !== "object") continue;
    const id = typeof g.id === "string" ? g.id.trim() : "";
    if (!id || id === UNGROUPED_SECTION_ID || groupMap.has(id)) continue;
    const normalized = {...g, id};
    groupMap.set(id, normalized);
    normalizedGroups.push(normalized);
  }

  let orderedGroups = normalizedGroups;
  if (rawOrder.length > 0 && normalizedGroups.length > 0) {
    const seenGroupIds = new Set();
    const reordered = [];
    for (const entry of rawOrder) {
      const id = extractId(entry).trim();
      if (id && groupMap.has(id) && !seenGroupIds.has(id)) {
        seenGroupIds.add(id);
        reordered.push(groupMap.get(id));
      }
    }
    if (reordered.length > 0) {
      for (const g of normalizedGroups) {
        if (!seenGroupIds.has(g.id)) reordered.push(g);
      }
      orderedGroups = reordered;
    }
  }

  const orderedClips = [];
  const orderedClipSeen = new Set();
  for (const entry of rawOrder) {
    const id = extractId(entry);
    if (id && clipById.has(id) && !orderedClipSeen.has(id)) {
      orderedClipSeen.add(id);
      orderedClips.push(clipById.get(id));
    }
  }
  for (const clip of uniqueClips) {
    if (!orderedClipSeen.has(clip.id)) {
      orderedClipSeen.add(clip.id);
      orderedClips.push(clip);
    }
  }

  const placedIds = new Set();
  const sections = [];

  for (const group of orderedGroups) {
    const explicitList = Array.isArray(group.clipIds)
      ? group.clipIds
      : (Array.isArray(group.clips) ? group.clips : null);

    const groupClips = [];
    if (explicitList) {
      for (const item of explicitList) {
        const clipId = extractId(item);
        if (!clipId || placedIds.has(clipId) || !clipById.has(clipId)) continue;
        placedIds.add(clipId);
        groupClips.push(clipById.get(clipId));
      }
    } else {
      for (const clip of orderedClips) {
        if (placedIds.has(clip.id)) continue;
        if (clip.groupId === group.id) {
          placedIds.add(clip.id);
          groupClips.push(clip);
        }
      }
    }

    if (!groupClips.length) continue;

    sections.push({
      id: group.id,
      title: resolveGroupTitle(group),
      subtitle: buildSectionSubtitle(group, groupClips, true),
      grouped: true,
      clips: groupClips,
    });
  }

  const ungroupedClips = orderedClips.filter(clip => !placedIds.has(clip.id));
  if (ungroupedClips.length > 0) {
    const hasOtherGroups = sections.length > 0;
    sections.push({
      id: UNGROUPED_SECTION_ID,
      title: hasOtherGroups ? "未分组" : "",
      subtitle: buildSectionSubtitle(null, ungroupedClips, false),
      grouped: hasOtherGroups,
      clips: ungroupedClips,
    });
  }

  const orderedIds = [];
  for (const section of sections) {
    for (const clip of section.clips) {
      orderedIds.push(clip.id);
    }
  }

  return {sections, orderedIds};
}

/**
 * 基于分组后的展示顺序，返回相对 activeClip 的上一段（delta = -1）或下一段（delta = 1）ID。
 * 在边界、空列表或未知 activeClip 时返回 ""。
 */
export function findAdjacentClipId(roomState, delta) {
  if (!roomState || !Number.isInteger(delta) || delta === 0) return "";
  const {orderedIds} = buildClipSections(roomState);
  if (!orderedIds.length) return "";
  const activeId = typeof roomState.activeClip === "string" ? roomState.activeClip : "";
  const index = orderedIds.indexOf(activeId);
  if (index === -1) return "";
  const nextIndex = index + delta;
  if (nextIndex < 0 || nextIndex >= orderedIds.length) return "";
  return orderedIds[nextIndex];
}

/**
 * 计算单个片段的进度百分比、状态文案、在线就绪人数与状态枚举。
 * state: "ready" | "uploading" | "downloading" | "waiting" | "error"
 */
export function describeClipStatus(clip, {onlineMembers = [], localClipIds = [], downloads = {}} = {}) {
  const members = Array.isArray(onlineMembers) ? onlineMembers.filter(Boolean) : [];
  const onlineCount = members.length;
  if (!clip || typeof clip !== "object") {
    return {
      pct: 0,
      statusText: "等待缓存",
      readyCount: 0,
      onlineCount,
      state: "waiting",
    };
  }

  const progressMap = clip.progress && typeof clip.progress === "object" ? clip.progress : {};
  const readyCount = members.filter(m => progressMap[m.id] === 1).length;

  const localSet = localClipIds instanceof Set
    ? localClipIds
    : new Set(Array.isArray(localClipIds) ? localClipIds : []);
  const isLocal = Boolean(clip.id && localSet.has(clip.id));
  const dl = clip.id && downloads && typeof downloads === "object" ? downloads[clip.id] : null;

  const readyArr = Array.isArray(clip.ready) ? clip.ready : [];
  const serverReady = readyArr.filter(Boolean).length;
  const totalChunks = readyArr.length || 1;
  const serverPct = clampPct((serverReady * 100) / totalChunks);

  if (isLocal) {
    if (serverPct < 100) {
      return {
        pct: serverPct,
        statusText: `上传 ${serverPct}%`,
        readyCount,
        onlineCount,
        state: "uploading",
      };
    }
    return {
      pct: 100,
      statusText: onlineCount > 0 ? `已上传 · ${readyCount}/${onlineCount} 就绪` : "已上传",
      readyCount,
      onlineCount,
      state: "ready",
    };
  }

  if (dl && !dl.complete) {
    const hasProgress = typeof dl.progress === "number" && Number.isFinite(dl.progress);
    const rawProgress = hasProgress
      ? dl.progress
      : (Number(dl.size) > 0 && Number.isFinite(Number(dl.received)) ? Number(dl.received) / Number(dl.size) : 0);
    const pct = clampPct(rawProgress * 100);
    if (dl.error) {
      return {
        pct,
        statusText: `失败：${dl.error}`,
        readyCount,
        onlineCount,
        state: "error",
      };
    }
    return {
      pct,
      statusText: `缓存中 ${pct}%`,
      readyCount,
      onlineCount,
      state: "downloading",
    };
  }

  if (!dl) {
    return {
      pct: serverPct,
      statusText: serverPct < 100 ? `等待上传 ${serverPct}%` : "等待缓存",
      readyCount,
      onlineCount,
      state: "waiting",
    };
  }

  return {
    pct: 100,
    statusText: onlineCount > 0 ? `${readyCount}/${onlineCount} 就绪` : "已就绪",
    readyCount,
    onlineCount,
    state: "ready",
  };
}
