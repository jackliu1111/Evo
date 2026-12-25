import {normalizePoint, projectPoint, videoContentRect} from "./brush-geometry.mjs";

const MAX_POINTS = 1024;
const POINT_BATCH = 32;
const byId = id => document.getElementById(id);
const sameStroke = (a, b) => a?.id === b?.id && a?.memberId === b?.memberId;

export function mountBrush({player, localClip, memberId, send, onEnable, onActiveChange, pausePending}) {
  const canvas = byId("brushCanvas");
  const toggle = byId("brushToggle");
  const undo = byId("brushUndo");
  const clear = byId("brushClear");
  const clearDialog = byId("clearDialog");
  const context = canvas.getContext("2d");
  let playback, members = [], strokes = [];
  let connected = false, enabled = false;
  let drawing, preview, paintFrame, sendTimer, previewTimer;

  function contentRect() {
    if (player.hidden || !player.isConnected) return null;
    return videoContentRect(player.getBoundingClientRect(), player.videoWidth, player.videoHeight);
  }

  function ready() {
    return connected && Boolean(context && playback?.clipId) && playback.state === "paused" &&
      localClip() === playback.clipId && player.readyState >= HTMLMediaElement.HAVE_CURRENT_DATA &&
      player.paused && !player.seeking && Boolean(contentRect());
  }

  function toggleReady() {
    if (ready()) return true;
    return Boolean(pausePending?.()) && connected && Boolean(context && playback?.clipId) &&
      localClip() === playback.clipId && player.readyState >= HTMLMediaElement.HAVE_CURRENT_DATA &&
      player.paused && Boolean(contentRect());
  }

  function needsCanvas() {
    return ready() && (enabled || Boolean(drawing || preview || strokes.length));
  }

  function releaseCanvas() {
    if (paintFrame !== undefined) {
      cancelAnimationFrame(paintFrame);
      paintFrame = undefined;
    }
    delete canvas.dataset.drawing;
    canvas.hidden = true;
    if (canvas.width) canvas.width = 0;
    if (canvas.height) canvas.height = 0;
  }

  function paint() {
    paintFrame = undefined;
    if (!needsCanvas()) {
      releaseCanvas();
      return;
    }
    const local = drawing?.stroke || preview;
    const visible = local
      ? [...strokes.filter(stroke => !sameStroke(stroke, local)), local]
      : strokes;
    if (visible.length === 0) {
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
    if (!rect) return;
    rect.left -= box.left;
    rect.top -= box.top;
    const raster = document.documentElement.dataset.ui === "raster";
    context.save();
    context.beginPath();
    context.rect(rect.left, rect.top, rect.width, rect.height);
    context.clip();
    context.lineWidth = raster ? Math.max(3, rect.width * 0.004) : 3;
    context.lineCap = raster ? "square" : "round";
    context.lineJoin = raster ? "miter" : "round";
    for (const stroke of visible) {
      const {color, points} = stroke;
      if (!points?.length) continue;
      const first = projectPoint(rect, points[0]);
      context.save();
      if (raster) {
        context.shadowColor = "rgba(10, 10, 10, 0.85)";
        context.shadowBlur = 4;
      }
      context.beginPath();
      if (points.length === 1) {
        context.fillStyle = color;
        if (raster) {
          context.fillRect(first.x - 2, first.y - 2, 4, 4);
        } else {
          context.arc(first.x, first.y, 1.5, 0, Math.PI * 2);
          context.fill();
        }
        context.restore();
        continue;
      }
      context.strokeStyle = color;
      context.moveTo(first.x, first.y);
      for (let i = 1; i < points.length; i++) {
        const point = projectPoint(rect, points[i]);
        context.lineTo(point.x, point.y);
      }
      context.stroke();
      if (raster && points.length >= 2) {
        const author = members.find(m => m.id === stroke.memberId)?.name;
        if (author) {
          const chars = Array.from(author);
          const label = chars.length > 10 ? chars.slice(0, 10).join("") + "…" : author;
          context.shadowBlur = 0;
          context.font = '700 11px "Inter Tight", system-ui, -apple-system, "PingFang SC", "Microsoft YaHei", sans-serif';
          const tw = Math.ceil(context.measureText(label).width) + 10;
          const bx = Math.max(rect.left + 4, Math.min(rect.left + rect.width - tw - 4, first.x));
          const by = Math.max(rect.top + 4, first.y - 20);
          context.fillStyle = color;
          context.fillRect(bx, by, tw, 17);
          context.fillStyle = "#0A0A0A";
          context.textBaseline = "middle";
          context.fillText(label, bx + 5, by + 9);
        }
      }
      context.restore();
    }
    context.restore();
  }

  function redraw() {
    paintFrame ??= requestAnimationFrame(paint);
  }

  function controls() {
    const available = ready();
    const canToggle = toggleReady();
    if (!available && drawing) end(false);
    toggle.disabled = !canToggle;
    const hasOwnStroke = strokes.some(stroke => stroke.memberId === memberId());
    const hasAnyStroke = strokes.length > 0;
    const showActions = available && (enabled || hasAnyStroke);
    if (undo) {
      undo.hidden = !showActions;
      undo.disabled = !available || !hasOwnStroke;
    }
    if (clear) {
      clear.hidden = !showActions;
      clear.disabled = !available || !hasAnyStroke;
    }
    toggle.setAttribute("aria-pressed", String(enabled && canToggle));
    canvas.dataset.active = String(enabled && available);
    onActiveChange?.(enabled && available);
    if (needsCanvas()) {
      canvas.hidden = false;
      redraw();
    } else {
      releaseCanvas();
    }
  }

  function sendStroke(type, data = {}) {
    send({type, clipId: playback.clipId, frameVersion: playback.frameVersion, ...data});
  }

  function discardPreview() {
    clearTimeout(previewTimer);
    preview = undefined;
  }

  function flush() {
    clearTimeout(sendTimer);
    sendTimer = undefined;
    if (!drawing || !ready()) return;
    const {stroke} = drawing;
    while (drawing.sent < stroke.points.length) {
      const points = stroke.points.slice(drawing.sent, drawing.sent + POINT_BATCH);
      sendStroke("stroke_points", {strokeId: stroke.id, points});
      drawing.sent += points.length;
    }
  }

  function end(commit) {
    if (!drawing) return;
    if (commit && ready()) {
      flush();
      sendStroke("stroke_end", {strokeId: drawing.stroke.id});
      preview = drawing.stroke;
      previewTimer = setTimeout(() => { preview = undefined; controls(); }, 1500);
    }
    const {pointer} = drawing;
    drawing = undefined;
    delete canvas.dataset.drawing;
    clearTimeout(sendTimer);
    sendTimer = undefined;
    if (canvas.hasPointerCapture(pointer)) canvas.releasePointerCapture(pointer);
    if (needsCanvas()) redraw();
    else releaseCanvas();
  }

  function collect(event) {
    const point = normalizePoint(contentRect(), event.clientX, event.clientY, true);
    if (!point || drawing.stroke.points.length >= MAX_POINTS) return;
    const last = drawing.stroke.points.at(-1);
    if (Math.hypot(last.x - point.x, last.y - point.y) < 0.001) return;
    drawing.stroke.points.push(point);
  }

  canvas.onpointerdown = event => {
    if (!enabled || !ready() || event.button !== 0 || drawing) return;
    document.activeElement?.closest?.("input, select, textarea, button, [contenteditable=true]")?.blur?.();
    const point = normalizePoint(contentRect(), event.clientX, event.clientY);
    const member = members.find(member => member.id === memberId());
    if (!point || !member) return;
    event.preventDefault();
    discardPreview();
    const stroke = {
      id: crypto.randomUUID(), memberId: member.id, color: member.color, points: [point],
    };
    drawing = {pointer: event.pointerId, stroke, sent: 1};
    canvas.dataset.drawing = "true";
    canvas.setPointerCapture(event.pointerId);
    sendStroke("stroke_start", {strokeId: stroke.id, points: stroke.points});
    redraw();
  };
  canvas.onpointermove = event => {
    if (drawing?.pointer !== event.pointerId || !ready()) return;
    const samples = event.getCoalescedEvents?.() || [];
    if (samples.length) samples.forEach(collect);
    else collect(event);
    sendTimer ??= setTimeout(flush, 32);
    redraw();
  };
  canvas.onpointerup = event => {
    if (drawing?.pointer !== event.pointerId) return;
    collect(event);
    end(true);
  };
  canvas.onpointercancel = canvas.onlostpointercapture = event => {
    if (drawing?.pointer === event.pointerId) end(true);
  };

  toggle.onclick = () => {
    if (!toggleReady()) return;
    enabled = !enabled;
    if (enabled) onEnable?.();
    else end(true);
    controls();
  };
  undo.onclick = () => {
    if (!ready()) return;
    end(true);
    sendStroke("stroke_undo");
  };
  clear.onclick = () => {
    if (!ready()) return;
    end(true);
    clearDialog.showModal();
  };
  byId("confirmClear").onclick = () => {
    clearDialog.close();
    if (ready() && strokes.length) sendStroke("stroke_clear");
  };
  for (const event of ["clipchange", "loadeddata", "emptied", "pause", "pausepending", "play", "seeking", "seeked", "resize"]) {
    player.addEventListener(event, controls);
  }
  const observer = new ResizeObserver(controls);
  observer.observe(player);
  if (canvas.parentElement) observer.observe(canvas.parentElement);
  window.addEventListener("resize", controls);
  window.addEventListener("review-ui-change", controls);
  document.addEventListener("fullscreenchange", controls);
  function watchDpr() {
    window.matchMedia?.(`(resolution: ${window.devicePixelRatio || 1}dppx)`)
      ?.addEventListener?.("change", () => {
        watchDpr();
        controls();
      }, {once: true});
  }
  watchDpr();

  function applyPlayback(next) {
    if (!next || (playback && next.version < playback.version)) return;
    const sourceChanged = next.clipId !== playback?.clipId;
    if (sourceChanged || next.frameVersion !== playback?.frameVersion || next.state === "playing") {
      clearDialog.close();
      end(false);
      discardPreview();
      strokes = [];
      if (sourceChanged || next.state === "playing") enabled = false;
    }
    playback = next;
  }

  return {
    disable() {
      if (!enabled && !drawing) return;
      enabled = false;
      end(true);
      controls();
    },
    updateSnapshot(snapshot) {
      connected = true;
      members = snapshot.members;
      applyPlayback(snapshot.playback);
      strokes = snapshot.strokes ?? [];
      controls();
    },
    onMessage(event) {
      if (event.type === "playback_heartbeat") {
        applyPlayback(event.playback);
        controls();
        return;
      }
      if (!playback || event.clipId !== playback.clipId || event.frameVersion !== playback.frameVersion ||
          playback.state !== "paused") return;
      const {stroke} = event;
      switch (event.type) {
        case "stroke_start":
          strokes.push(stroke);
          break;
        case "stroke_points":
          strokes.find(previous => sameStroke(previous, stroke))?.points.push(...stroke.points);
          break;
        case "stroke_end":
          if (sameStroke(preview, stroke)) discardPreview();
          break;
        case "stroke_undo":
          if (sameStroke(drawing?.stroke, stroke)) end(false);
          if (sameStroke(preview, stroke)) discardPreview();
          strokes = strokes.filter(previous => !sameStroke(previous, stroke));
          break;
        case "stroke_clear":
          clearDialog.close();
          end(false);
          discardPreview();
          strokes = [];
          break;
        default:
          return;
      }
      controls();
    },
    disconnect() {
      clearDialog.close();
      connected = enabled = false;
      end(false);
      discardPreview();
      controls();
    },
  };
}
