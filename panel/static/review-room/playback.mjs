export function formatTime(value, precise = false) {
  const units = precise ? 1000 : 100;
  const ticks = precise ? Math.round(value * units) : Math.floor(value * units);
  const minutes = Math.floor(ticks / (60 * units));
  const seconds = ((ticks % (60 * units)) / units).toFixed(precise ? 3 : 2);
  return minutes + ":" + seconds.padStart(precise ? 6 : 5, "0");
}

const SOFT_DRIFT = 0.12;
const HARD_DRIFT = 0.4;
const RATE_ADJUSTMENT = 0.05;
const MICROSECOND = 1e-6;
const PAUSE_MATCH_TOLERANCE = 0.001;

function clampTime(time, duration) {
  return Math.max(0, Math.min(time, duration));
}

export function createPlaybackSync({player, now, onPlayError}) {
  let state, sourceId, offset;
  let bestRTT = Infinity;
  let needsInitialSeek = true;
  let lastAppliedVersion = -1;
  let playBlocked = false;
  let pendingPause = null;
  let appliedPaused = null;

  function targetTime(duration) {
    if (!state) return 0;
    if (pendingPause && pendingPause.clipId === state.clipId && pendingPause.mediaTime !== undefined) {
      return clampTime(pendingPause.mediaTime, duration);
    }
    const elapsed = state.state === "playing" && offset !== undefined
      ? Math.max(0, now() + offset - state.serverTime) / 1000
      : 0;
    return clampTime(state.mediaTime + elapsed * state.playbackRate, duration);
  }

  function apply(resolvedPause = null) {
    if (!sourceId || sourceId !== state?.clipId || !Number.isFinite(player.duration)) return;
    const playing = state.state === "playing";
    if (playing && pendingPause && pendingPause.clipId === state.clipId && state.version <= pendingPause.baseVersion) {
      return;
    }
    if (playing && offset === undefined) return;

    const position = targetTime(player.duration);
    const newSeek = state.version !== lastAppliedVersion && state.action === "seek";
    if (!playing) {
      if (!player.paused) player.pause();
      if (player.playbackRate !== state.playbackRate) player.playbackRate = state.playbackRate;

      const alreadyApplied = !needsInitialSeek && !newSeek &&
        appliedPaused?.clipId === state.clipId &&
        appliedPaused.mediaTime === position;
      const matchedLocalPause = !needsInitialSeek &&
        resolvedPause?.clipId === state.clipId &&
        resolvedPause.mediaTime !== undefined &&
        Math.abs(position - resolvedPause.mediaTime) <= MICROSECOND &&
        Math.abs(position - player.currentTime) <= PAUSE_MATCH_TOLERANCE;

      if (!alreadyApplied && !matchedLocalPause) {
        // Chromium truncates seek times to microseconds. At 2/30 s it can display
        // the previous frame. Seek just inside the frame without changing the
        // shared clock or accumulating an offset on subsequent steps.
        const target = position > 0
          ? Math.min(player.duration, position + 2 * MICROSECOND)
          : position;
        if (Math.abs(target - player.currentTime) > MICROSECOND) {
          player.currentTime = target;
        }
      }
      appliedPaused = {clipId: state.clipId, mediaTime: position};
      needsInitialSeek = false;
      lastAppliedVersion = state.version;
      return;
    }

    appliedPaused = null;
    const delta = position - player.currentTime;
    const drift = Math.abs(delta);
    const precise = needsInitialSeek || newSeek || drift > HARD_DRIFT;
    const rate = !precise && drift >= SOFT_DRIFT
      ? state.playbackRate * (1 + Math.sign(delta) * RATE_ADJUSTMENT)
      : state.playbackRate;

    if (position >= player.duration) player.pause();
    if (precise && drift > MICROSECOND) player.currentTime = position;
    if (player.playbackRate !== rate) player.playbackRate = rate;
    needsInitialSeek = false;
    lastAppliedVersion = state.version;

    if (position < player.duration && player.paused && !playBlocked) {
      const clipId = sourceId;
      player.play().catch(error => {
        if (error.name === "AbortError" || sourceId !== clipId || state?.state !== "playing") return;
        playBlocked = true;
        onPlayError(error);
      });
    }
  }

  return {
    get state() { return state; },
    get pausePending() { return pendingPause !== null; },
    pauseLocally() {
      if (!state || state.state !== "playing") return null;
      const active = sourceId === state.clipId && Number.isFinite(player.duration) &&
        !player.paused && !player.seeking && !playBlocked;
      player.pause();
      const mediaTime = active ? clampTime(player.currentTime, player.duration) : undefined;
      pendingPause = {clipId: state.clipId, baseVersion: state.version, mediaTime};
      return mediaTime === undefined ? {} : {mediaTime, frameVersion: state.frameVersion};
    },
    cancelPendingPause() {
      pendingPause = null;
    },
    clearRoom() {
      state = sourceId = undefined;
      lastAppliedVersion = -1;
      playBlocked = false;
      pendingPause = null;
      appliedPaused = null;
      player.pause();
    },
    update(next, {heartbeat = false} = {}) {
      if (state && (next.version < state.version || (next.version === state.version && !heartbeat))) return;
      let resolvedPause = null;
      if (pendingPause) {
        if (next.clipId !== pendingPause.clipId) {
          pendingPause = null;
        } else if (next.version > pendingPause.baseVersion) {
          if (next.state === "playing" && next.action === "set_rate") {
            pendingPause.baseVersion = next.version;
          } else {
            resolvedPause = pendingPause;
            pendingPause = null;
          }
        }
      }
      state = next;
      apply(resolvedPause);
    },
    resetClockSamples() {
      bestRTT = Infinity;
    },
    calibrate({clientTime, serverTime}) {
      const received = now();
      const rtt = received - clientTime;
      if (!Number.isFinite(rtt) || !Number.isFinite(serverTime) || rtt < 0 || rtt >= bestRTT) return;
      bestRTT = rtt;
      offset = serverTime - (received + clientTime) / 2;
      apply();
    },
    sourceReady(id) {
      sourceId = id;
      needsInitialSeek = true;
      appliedPaused = null;
      if (pendingPause && pendingPause.clipId !== id) pendingPause = null;
      apply();
    },
    resumeAfterAudioGesture() {
      playBlocked = false;
      apply();
    },
    targetTime,
  };
}
