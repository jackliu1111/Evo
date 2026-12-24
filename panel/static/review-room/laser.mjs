import {normalizePoint, projectPoint, videoContentRect} from "./brush-geometry.mjs";

const TRAIL_TTL_MS = 650;
const HEAD_HOLD_MS = 200;
const END_FADE_MS = 300;
const GAP_BREAK_MS = 220;
const SEND_INTERVAL_MS = 22;
const MIN_SEND_DELTA = 0.002;
const MAX_TRAIL_POINTS = 96;

const byId = id => document.getElementById(id);

function isValidCoord(value) {
  return typeof value === "number" && Number.isFinite(value) && value >= 0 && value <= 1;
}

export function createLaserState({
  trailTtlMs = TRAIL_TTL_MS,
  holdMs = HEAD_HOLD_MS,
  endFadeMs = END_FADE_MS,
  gapMs = GAP_BREAK_MS,
} = {}) {
  const trails = new Map();

  function pruneTrail(entry, now) {
    const cutoff = now - trailTtlMs;
    while (entry.points.length && entry.points[0].t <= cutoff) {
      entry.points.shift();
    }
    if (!entry.points.length) return false;
    if (entry.endedAt !== null && now - entry.endedAt >= trailTtlMs) return false;
    return true;
  }

  return {
    addPoint(member, x, y, now, {breakTrail = false} = {}) {
      if (!member?.id || !isValidCoord(x) || !isValidCoord(y)) return;
      let entry = trails.get(member.id);
      if (!entry) {
        entry = {
          id: member.id,
          color: member.color || "#f47e65",
          name: member.name || "",
          local: Boolean(member.local),
          points: [],
          endedAt: null,
        };
        trails.set(member.id, entry);
      } else {
        if (member.color) entry.color = member.color;
        if (member.name) entry.name = member.name;
        entry.local = Boolean(member.local);
      }

      const prev = entry.points.at(-1);
      const gap = breakTrail || !prev || entry.endedAt !== null || (now - prev.t > gapMs);
      entry.endedAt = null;

      if (!gap && Math.hypot(x - prev.x, y - prev.y) < 0.0005) {
        prev.t = now;
        return;
      }
      entry.points.push({x, y, t: now, gap});
      if (entry.points.length > MAX_TRAIL_POINTS) {
        entry.points.splice(0, entry.points.length - MAX_TRAIL_POINTS);
      }
    },

    endMember(memberId, now) {
      const entry = trails.get(memberId);
      if (!entry || entry.endedAt !== null) return;
      entry.endedAt = now;
    },

    pruneMembers(onlineIds, now) {
      for (const [id, entry] of trails) {
        if (!entry.local && !onlineIds.has(id)) {
          this.endMember(id, now);
        }
      }
    },

    clear() {
      trails.clear();
    },

    snapshot(now) {
      const active = [];
      for (const [id, entry] of trails) {
        if (!pruneTrail(entry, now)) {
          trails.delete(id);
          continue;
        }
        const points = entry.points.map(point => ({
          x: point.x,
          y: point.y,
          t: point.t,
          gap: point.gap,
          life: Math.max(0, Math.min(1, 1 - (now - point.t) / trailTtlMs)),
        }));
        const last = entry.points.at(-1);
        let headAlpha = 0;
        if (entry.endedAt !== null) {
          headAlpha = Math.max(0, 1 - (now - entry.endedAt) / endFadeMs);
        } else {
          const age = Math.max(0, now - last.t);
          if (age <= holdMs) {
            headAlpha = 1;
          } else {
            const fadeSpan = Math.max(1, trailTtlMs - holdMs);
            headAlpha = Math.max(0, 1 - (age - holdMs) / fadeSpan);
          }
        }
        active.push({
          id: entry.id,
          color: entry.color,
          name: entry.name,
          local: entry.local,
          points,
          head: headAlpha > 0 ? {x: last.x, y: last.y, alpha: headAlpha} : null,
        });
      }
      return active;
    },

    hasActive(now) {
      for (const [id, entry] of trails) {
        if (pruneTrail(entry, now)) return true;
        trails.delete(id);
      }
      return false;
    },
  };
}

export function createLaserSender({
  send,
  intervalMs = SEND_INTERVAL_MS,
  minDelta = MIN_SEND_DELTA,
  resendAfterMs = HEAD_HOLD_MS,
  now = () => performance.now(),
  setTimer = setTimeout,
  clearTimer = clearTimeout,
}) {
  let sentClipId = null;
  let lastSent = null;
  let lastSentAt = null;
  let pending = null;
  let timer = null;

  function cancelTimer() {
    if (timer !== null) {
      clearTimer(timer);
      timer = null;
    }
  }

  function isDuplicate(clipId, point, elapsed) {
    return Boolean(
      lastSent &&
      sentClipId === clipId &&
      elapsed < resendAfterMs &&
      Math.hypot(point.x - lastSent.x, point.y - lastSent.y) < minDelta
    );
  }

  function emit(clipId, point) {
    lastSent = point;
    lastSentAt = now();
    sentClipId = clipId;
    pending = null;
    send({type: "laser_move", clipId, x: point.x, y: point.y});
  }

  function flushPending() {
    timer = null;
    if (!pending) return;
    const {clipId, point} = pending;
    pending = null;
    const elapsed = lastSentAt === null ? intervalMs : now() - lastSentAt;
    if (isDuplicate(clipId, point, elapsed)) return;
    emit(clipId, point);
  }

  return {
    move(clipId, point) {
      if (!clipId || !point || !isValidCoord(point.x) || !isValidCoord(point.y)) return;
      if (sentClipId && sentClipId !== clipId) {
        this.reset();
      }
      const elapsed = lastSentAt === null ? intervalMs : now() - lastSentAt;
      if (isDuplicate(clipId, point, elapsed)) return;
      if (elapsed >= intervalMs) {
        cancelTimer();
        emit(clipId, point);
        return;
      }
      pending = {clipId, point};
      if (timer === null) {
        timer = setTimer(flushPending, Math.max(1, intervalMs - elapsed));
      }
    },

    end() {
      cancelTimer();
      if (pending && pending.clipId === sentClipId) {
        const finalPoint = pending.point;
        pending = null;
        if (!lastSent || Math.hypot(finalPoint.x - lastSent.x, finalPoint.y - lastSent.y) >= minDelta) {
          emit(sentClipId, finalPoint);
        }
      } else {
        pending = null;
      }
      if (!sentClipId) return;
      const clipId = sentClipId;
      sentClipId = null;
      lastSent = null;
      lastSentAt = null;
      send({type: "laser_end", clipId});
    },

    reset() {
      cancelTimer();
      pending = null;
      sentClipId = null;
      lastSent = null;
      lastSentAt = null;
    },
  };
}

function drawRoundedRect(context, x, y, width, height, radius) {
  context.beginPath();
  if (typeof context.roundRect === "function") {
    context.roundRect(x, y, width, height, radius);
  } else {
    context.rect(x, y, width, height);
  }
}

function drawMemberBadge(context, rect, pos, name, color, alpha) {
  const chars = Array.from(name);
  const label = chars.length > 10 ? chars.slice(0, 10).join("") + "…" : name;
  context.save();
  context.font = '600 11px system-ui, -apple-system, "PingFang SC", "Microsoft YaHei", sans-serif';
  const textWidth = context.measureText(label).width;
  const padX = 7;
  const dotSpace = 10;
  const pillH = 20;
  const pillW = Math.ceil(textWidth + padX * 2 + dotSpace);

  let x = pos.x + 12;
  let y = pos.y - pillH - 6;
  if (x + pillW > rect.left + rect.width - 6) x = pos.x - pillW - 12;
  if (y < rect.top + 6) y = pos.y + 12;
  x = Math.max(rect.left + 6, Math.min(rect.left + rect.width - pillW - 6, x));
  y = Math.max(rect.top + 6, Math.min(rect.top + rect.height - pillH - 6, y));

  const raster = typeof document !== "undefined" && document.documentElement?.dataset?.ui === "raster";
  if (raster) {
    context.globalAlpha = 0.94 * alpha;
    context.fillStyle = color;
    context.fillRect(x, y, pillW - 6, pillH);
    context.fillStyle = "#0A0A0A";
    context.textBaseline = "middle";
    context.fillText(label, x + padX, y + pillH / 2 + 0.5);
    context.restore();
    return;
  }

  context.globalAlpha = 0.84 * alpha;
  context.fillStyle = "#0e111a";
  drawRoundedRect(context, x, y, pillW, pillH, 10);
  context.fill();

  context.globalAlpha = 0.7 * alpha;
  context.strokeStyle = color;
  context.lineWidth = 1;
  context.stroke();

  context.globalAlpha = 0.96 * alpha;
  context.fillStyle = color;
  context.beginPath();
  context.arc(x + padX + 2.5, y + pillH / 2, 2.8, 0, Math.PI * 2);
  context.fill();

  context.fillStyle = "#f8faff";
  context.textBaseline = "middle";
  context.fillText(label, x + padX + dotSpace, y + pillH / 2 + 0.5);
  context.restore();
}

function drawTrail(context, rect, trail) {
  const projected = trail.points.map(point => {
    const pos = projectPoint(rect, point);
    return {x: pos.x, y: pos.y, gap: point.gap, life: point.life};
  });

  // Split points at segment breaks so re-entering never draws a teleport line.
  const runs = [];
  for (const pt of projected) {
    if (pt.gap || runs.length === 0) {
      runs.push([pt]);
    } else {
      runs.at(-1).push(pt);
    }
  }

  context.lineCap = "round";
  context.lineJoin = "round";

  for (const run of runs) {
    if (run.length < 2) continue;
    for (let i = 1; i < run.length; i++) {
      const prev = run[i - 1];
      const curr = run[i];
      const p0 = i === 1 ? prev : {x: (run[i - 2].x + prev.x) / 2, y: (run[i - 2].y + prev.y) / 2};
      const p1 = i === run.length - 1 ? curr : {x: (prev.x + curr.x) / 2, y: (prev.y + curr.y) / 2};
      const life = curr.life;
      const alpha = Math.pow(life, 1.55);
      if (alpha <= 0.01) continue;

      context.beginPath();
      context.moveTo(p0.x, p0.y);
      context.quadraticCurveTo(prev.x, prev.y, p1.x, p1.y);

      context.strokeStyle = trail.color;
      context.lineWidth = 2 + 10 * life;
      context.globalAlpha = 0.24 * alpha;
      context.stroke();

      context.lineWidth = 1.2 + 3.8 * life;
      context.globalAlpha = 0.88 * alpha;
      context.stroke();

      if (life > 0.3) {
        context.strokeStyle = "#ffffff";
        context.lineWidth = 1.6 * life;
        context.globalAlpha = 0.55 * alpha;
        context.stroke();
      }
    }
  }

  if (!trail.head) return;
  const pos = projectPoint(rect, trail.head);
  const alpha = trail.head.alpha;

  context.fillStyle = trail.color;
  context.globalAlpha = 0.22 * alpha;
  context.beginPath();
  context.arc(pos.x, pos.y, 16, 0, Math.PI * 2);
  context.fill();

  context.globalAlpha = 0.38 * alpha;
  context.beginPath();
  context.arc(pos.x, pos.y, 10, 0, Math.PI * 2);
  context.fill();

  context.fillStyle = "#0b0d14";
  context.globalAlpha = 0.45 * alpha;
  context.beginPath();
  context.arc(pos.x, pos.y, 6.2, 0, Math.PI * 2);
  context.fill();

  context.fillStyle = trail.color;
  context.globalAlpha = 0.96 * alpha;
  context.beginPath();
  context.arc(pos.x, pos.y, 5, 0, Math.PI * 2);
  context.fill();

  context.fillStyle = "#ffffff";
  context.globalAlpha = 0.96 * alpha;
  context.beginPath();
  context.arc(pos.x, pos.y, 2.2, 0, Math.PI * 2);
  context.fill();

  if (!trail.local && trail.name && alpha > 0.05) {
    drawMemberBadge(context, rect, pos, trail.name, trail.color, alpha);
  }
}

export function mountLaser({player, localClip, memberId, send, onEnable, onActiveChange}) {
  const canvas = byId("laserCanvas");
  const toggle = byId("laserToggle");
  const context = canvas.getContext("2d");
  const state = createLaserState();
  const sender = createLaserSender({send});

  let clipId = "";
  let members = [];
  let connected = false;
  let enabled = false;
  let paintFrame;
  let activePointer = null;
  let activePointerType = "";

  function contentRect() {
    if (player.hidden || !player.isConnected) return null;
    return videoContentRect(player.getBoundingClientRect(), player.videoWidth, player.videoHeight);
  }

  function ready() {
    return connected && Boolean(context && clipId) &&
      localClip() === clipId &&
      player.readyState >= HTMLMediaElement.HAVE_METADATA &&
      Boolean(contentRect());
  }

  function needsCanvas(now = performance.now()) {
    return ready() && (enabled || state.hasActive(now));
  }

  function releaseCanvas() {
    if (paintFrame !== undefined) {
      cancelAnimationFrame(paintFrame);
      paintFrame = undefined;
    }
    delete canvas.dataset.pointing;
    canvas.dataset.active = "false";
    canvas.hidden = true;
    if (canvas.width) canvas.width = 0;
    if (canvas.height) canvas.height = 0;
  }

  function paint() {
    paintFrame = undefined;
    const now = performance.now();
    const trails = state.snapshot(now);
    if (!ready() || (!enabled && trails.length === 0)) {
      releaseCanvas();
      return;
    }
    if (trails.length === 0) {
      // Keep canvas.hidden = false while enabled for pointer hit-testing,
      // but release the GPU backing store when no trail is active.
      if (canvas.width) canvas.width = 0;
      if (canvas.height) canvas.height = 0;
      return;
    }
    const box = canvas.getBoundingClientRect();
    if (!context || !box.width || !box.height) return;
    const scale = window.devicePixelRatio || 1;
    const width = Math.max(1, Math.round(box.width * scale));
    const height = Math.max(1, Math.round(box.height * scale));
    if (canvas.width !== width) canvas.width = width;
    if (canvas.height !== height) canvas.height = height;
    context.setTransform(width / box.width, 0, 0, height / box.height, 0, 0);
    context.clearRect(0, 0, box.width, box.height);

    const rect = contentRect();
    if (rect && trails.length > 0) {
      rect.left -= box.left;
      rect.top -= box.top;
      context.save();
      context.beginPath();
      context.rect(rect.left, rect.top, rect.width, rect.height);
      context.clip();
      for (const trail of trails) {
        drawTrail(context, rect, trail);
      }
      context.restore();
    }

    if (trails.length > 0) {
      paintFrame = requestAnimationFrame(paint);
    }
  }

  function redraw() {
    paintFrame ??= requestAnimationFrame(paint);
  }

  function releaseActivePointer() {
    delete canvas.dataset.pointing;
    if (activePointer === null) return;
    try {
      if (canvas.hasPointerCapture?.(activePointer)) {
        canvas.releasePointerCapture(activePointer);
      }
    } catch {}
    activePointer = null;
    activePointerType = "";
  }

  function endLocal() {
    releaseActivePointer();
    sender.end();
    const id = memberId();
    if (id) state.endMember(id, performance.now());
    controls();
  }

  function controls() {
    const available = ready();
    if (!available) {
      releaseActivePointer();
      sender.reset();
    }
    toggle.disabled = !available;
    toggle.setAttribute("aria-pressed", String(enabled && available));
    canvas.dataset.active = String(enabled && available);
    onActiveChange?.(enabled && available);
    if (needsCanvas()) {
      canvas.hidden = false;
      redraw();
    } else {
      releaseCanvas();
    }
  }

  function emitLocal(event, breakTrail = false) {
    if (!enabled || !ready()) return;
    const id = memberId();
    const member = members.find(item => item.id === id);
    if (!member) return;
    const rect = contentRect();
    const point = normalizePoint(rect, event.clientX, event.clientY, false);
    if (!point) {
      endLocal();
      return;
    }
    const now = performance.now();
    const localMember = {id: member.id, color: member.color, name: member.name, local: true};
    const samples = event.getCoalescedEvents?.() || [];
    let added = false;
    for (const sample of samples) {
      const p = normalizePoint(rect, sample.clientX, sample.clientY, false);
      if (!p) continue;
      state.addPoint(localMember, p.x, p.y, now, {breakTrail: breakTrail && !added});
      added = true;
    }
    if (!added) {
      state.addPoint(localMember, point.x, point.y, now, {breakTrail});
    }
    sender.move(clipId, point);
    canvas.hidden = false;
    redraw();
  }

  canvas.onpointerdown = event => {
    if (!enabled || !ready()) return;
    document.activeElement?.closest?.("input, select, textarea, button, [contenteditable=true]")?.blur?.();
    event.preventDefault();
    event.stopPropagation();
    const isTouchOrPen = event.pointerType === "touch" || event.pointerType === "pen";
    if (!isTouchOrPen && event.button !== 0) return;
    activePointer = event.pointerId;
    activePointerType = event.pointerType;
    canvas.dataset.pointing = "true";
    try {
      canvas.setPointerCapture?.(event.pointerId);
    } catch {}
    emitLocal(event, isTouchOrPen);
  };

  canvas.onpointermove = event => {
    if (!enabled || !ready()) return;
    if (event.pointerType === "touch") {
      if (activePointer !== event.pointerId) return;
      event.preventDefault();
    }
    emitLocal(event, false);
  };

  canvas.onpointerup = event => {
    if (activePointer !== event.pointerId) return;
    const type = activePointerType;
    releaseActivePointer();
    if (type === "touch") endLocal();
  };

  canvas.onpointercancel = canvas.onlostpointercapture = event => {
    if (activePointer === event.pointerId) endLocal();
  };

  canvas.onpointerleave = event => {
    if (activePointer === null) {
      endLocal();
    }
  };

  canvas.onclick = event => {
    if (!enabled) return;
    event.preventDefault();
    event.stopPropagation();
  };

  toggle.onclick = () => {
    if (!ready()) return;
    enabled = !enabled;
    if (enabled) {
      onEnable?.();
      controls();
    } else {
      endLocal();
    }
  };

  for (const event of ["clipchange", "loadedmetadata", "loadeddata", "emptied", "resize"]) {
    player.addEventListener(event, controls);
  }
  const observer = new ResizeObserver(controls);
  observer.observe(player);
  if (canvas.parentElement) observer.observe(canvas.parentElement);
  window.addEventListener("resize", controls);
  window.addEventListener("blur", endLocal);
  document.addEventListener("fullscreenchange", controls);

  function watchDpr() {
    window.matchMedia?.(`(resolution: ${window.devicePixelRatio || 1}dppx)`)
      ?.addEventListener?.("change", () => {
        watchDpr();
        controls();
      }, {once: true});
  }
  watchDpr();

  function setClip(nextClip) {
    const normalized = nextClip || "";
    if (normalized === clipId) return;
    clipId = normalized;
    releaseActivePointer();
    sender.reset();
    state.clear();
    if (!clipId) enabled = false;
  }

  return {
    disable() {
      if (!enabled) return;
      enabled = false;
      endLocal();
    },

    updateSnapshot(snapshot) {
      connected = true;
      members = snapshot.members || [];
      setClip(snapshot.playback?.clipId ?? snapshot.activeClip);
      state.pruneMembers(new Set(members.filter(m => m.online).map(m => m.id)), performance.now());
      controls();
    },

    onMessage(event) {
      if (event.type === "playback_heartbeat") {
        const nextClip = event.playback?.clipId || "";
        if (nextClip !== clipId) {
          setClip(nextClip);
          controls();
        }
        return;
      }
      if (!clipId || event.clipId !== clipId || event.memberId === memberId()) return;
      if (event.type === "laser_move") {
        const member = members.find(item => item.id === event.memberId);
        state.addPoint({
          id: event.memberId,
          color: event.color || member?.color || "#f47e65",
          name: event.name || member?.name || "",
          local: false,
        }, event.x, event.y, performance.now());
        controls();
      } else if (event.type === "laser_end") {
        state.endMember(event.memberId, performance.now());
        controls();
      }
    },

    disconnect() {
      connected = false;
      enabled = false;
      releaseActivePointer();
      sender.reset();
      state.clear();
      controls();
    },
  };
}
