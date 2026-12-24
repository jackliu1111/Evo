// 复盘房播放流畅度与轻量卸载指标采集（纯浏览器 API，零外部依赖）

const MAX_SAMPLES = 2000;
const STUTTER_THRESHOLD_MS = 50;

export function percentile(values, p) {
  if (!Array.isArray(values) || values.length === 0) return 0;
  const sorted = [...values].filter(Number.isFinite).sort((a, b) => a - b);
  if (sorted.length === 0) return 0;
  const idx = Math.min(sorted.length - 1, Math.max(0, Math.round((p / 100) * (sorted.length - 1))));
  return Math.round(sorted[idx] * 100) / 100;
}

export function summarizeSamples(values) {
  const clean = (Array.isArray(values) ? values : []).filter(Number.isFinite);
  if (clean.length === 0) {
    return {count: 0, avg: 0, p50: 0, p95: 0, p99: 0, max: 0};
  }
  const sum = clean.reduce((acc, v) => acc + v, 0);
  return {
    count: clean.length,
    avg: Math.round((sum / clean.length) * 100) / 100,
    p50: percentile(clean, 50),
    p95: percentile(clean, 95),
    p99: percentile(clean, 99),
    max: Math.round(Math.max(...clean) * 100) / 100,
  };
}

function pushBounded(arr, val) {
  if (!Number.isFinite(val) || val < 0) return;
  arr.push(val);
  if (arr.length > MAX_SAMPLES) arr.shift();
}

export function createFluencyTracker({now = () => performance.now()} = {}) {
  const frameIntervalsMs = [];
  const seekLatenciesMs = [];
  const clipTtffMs = [];
  const syncDriftsMs = [];
  const unloadCycles = [];

  let stutterCount = 0;
  let waitingCount = 0;
  let waitingTotalMs = 0;
  let waitingStartedAt = null;
  let stalledCount = 0;
  let seekStartedAt = null;
  let loadStartedAt = null;
  let longTaskCount = 0;
  let longTaskTotalMs = 0;
  let videoEl = null;
  let lastFrameNow = null;
  let rvfcHandle = null;
  let longTaskObserver = null;

  function onVideoFrame(cbNow) {
    if (!videoEl) return;
    if (lastFrameNow !== null && !videoEl.paused) {
      const delta = cbNow - lastFrameNow;
      if (delta > 0 && delta < 5000) {
        pushBounded(frameIntervalsMs, delta);
        if (delta > STUTTER_THRESHOLD_MS) stutterCount += 1;
      }
    }
    lastFrameNow = cbNow;
    if (typeof videoEl.requestVideoFrameCallback === "function") {
      rvfcHandle = videoEl.requestVideoFrameCallback(onVideoFrame);
    }
  }

  function finishWaiting() {
    if (waitingStartedAt !== null) {
      waitingTotalMs += Math.max(0, now() - waitingStartedAt);
      waitingStartedAt = null;
    }
  }

  function attachVideo(el) {
    videoEl = el;
    if (!el) return;
    el.addEventListener("loadstart", () => {
      loadStartedAt = now();
      lastFrameNow = null;
      finishWaiting();
    });
    el.addEventListener("loadeddata", () => {
      if (loadStartedAt !== null) {
        pushBounded(clipTtffMs, now() - loadStartedAt);
        loadStartedAt = null;
      }
    });
    el.addEventListener("seeking", () => {
      seekStartedAt = now();
    });
    el.addEventListener("seeked", () => {
      if (seekStartedAt !== null) {
        pushBounded(seekLatenciesMs, now() - seekStartedAt);
        seekStartedAt = null;
      }
    });
    el.addEventListener("waiting", () => {
      waitingCount += 1;
      if (waitingStartedAt === null) waitingStartedAt = now();
    });
    el.addEventListener("playing", finishWaiting);
    el.addEventListener("pause", () => {
      lastFrameNow = null;
      finishWaiting();
    });
    el.addEventListener("stalled", () => {
      stalledCount += 1;
    });
    if (typeof el.requestVideoFrameCallback === "function") {
      rvfcHandle = el.requestVideoFrameCallback(onVideoFrame);
    }
  }

  function observeLongTasks() {
    if (typeof PerformanceObserver !== "function" || longTaskObserver) return;
    try {
      longTaskObserver = new PerformanceObserver(list => {
        for (const entry of list.getEntries()) {
          longTaskCount += 1;
          longTaskTotalMs += entry.duration || 0;
        }
      });
      longTaskObserver.observe({type: "longtask", buffered: true});
    } catch {
      longTaskObserver = null;
    }
  }

  function recordFrameInterval(ms) {
    pushBounded(frameIntervalsMs, ms);
    if (ms > STUTTER_THRESHOLD_MS) stutterCount += 1;
  }

  function recordSeekLatency(ms) {
    pushBounded(seekLatenciesMs, ms);
  }

  function recordSyncDrift(ms) {
    pushBounded(syncDriftsMs, Math.abs(ms));
  }

  function recordUnloadCycle(entry) {
    unloadCycles.push({ts: Date.now(), ...entry});
    if (unloadCycles.length > 50) unloadCycles.shift();
  }

  function playbackQuality() {
    if (videoEl && typeof videoEl.getVideoPlaybackQuality === "function") {
      const q = videoEl.getVideoPlaybackQuality();
      const total = Number(q.totalVideoFrames) || 0;
      const dropped = Number(q.droppedVideoFrames) || 0;
      return {
        totalVideoFrames: total,
        droppedVideoFrames: dropped,
        corruptedVideoFrames: Number(q.corruptedVideoFrames) || 0,
        droppedRatio: total > 0 ? Math.round((dropped / total) * 10000) / 10000 : 0,
      };
    }
    return {totalVideoFrames: 0, droppedVideoFrames: 0, corruptedVideoFrames: 0, droppedRatio: 0};
  }

  function snapshot(extra = {}) {
    return {
      capturedAt: new Date().toISOString(),
      playbackQuality: playbackQuality(),
      frameIntervalMs: summarizeSamples(frameIntervalsMs),
      stutterOver50msCount: stutterCount,
      waitingCount,
      waitingTotalMs: Math.round(waitingTotalMs),
      stalledCount,
      seekLatencyMs: summarizeSamples(seekLatenciesMs),
      clipSwitchTtffMs: summarizeSamples(clipTtffMs),
      syncDriftMs: summarizeSamples(syncDriftsMs),
      longTaskCount,
      longTaskTotalMs: Math.round(longTaskTotalMs),
      lightweightUnloadCycles: [...unloadCycles],
      ...extra,
    };
  }

  function destroy() {
    if (videoEl && rvfcHandle !== null && typeof videoEl.cancelVideoFrameCallback === "function") {
      videoEl.cancelVideoFrameCallback(rvfcHandle);
    }
    if (longTaskObserver) {
      longTaskObserver.disconnect();
      longTaskObserver = null;
    }
  }

  return {
    attachVideo,
    observeLongTasks,
    recordFrameInterval,
    recordSeekLatency,
    recordSyncDrift,
    recordUnloadCycle,
    snapshot,
    destroy,
  };
}
