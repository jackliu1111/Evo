// 复盘房播放控制协议命令构造（严格对齐服务端 review-room/playback.go）

export const ALLOWED_PLAYBACK_RATES = Object.freeze([0.25, 0.5, 0.75, 1, 1.5, 2]);

export function resolveActiveClipId(roomState) {
  const id = roomState?.activeClip || roomState?.playback?.clipId || "";
  return typeof id === "string" && id.trim() ? id.trim() : "";
}

export function isNotReadyPlayError(errorText) {
  if (typeof errorText !== "string") return false;
  return errorText.includes("直接开播") || errorText.includes("尚未媒体就绪");
}

export function buildPlayCommand(clipId) {
  if (typeof clipId !== "string" || !clipId.trim()) return null;
  return {type: "play", clipId: clipId.trim()};
}

export function buildForcePlayCommand(clipId) {
  if (typeof clipId !== "string" || !clipId.trim()) return null;
  return {type: "force_play", clipId: clipId.trim()};
}

export function buildPauseCommand(clipId, pausePayload = null) {
  if (typeof clipId !== "string" || !clipId.trim()) return null;
  const cmd = {type: "pause", clipId: clipId.trim()};
  if (pausePayload && typeof pausePayload === "object") {
    if (Number.isFinite(pausePayload.mediaTime) && pausePayload.mediaTime >= 0) {
      cmd.mediaTime = pausePayload.mediaTime;
    }
    if (Number.isInteger(pausePayload.frameVersion) && pausePayload.frameVersion >= 0) {
      cmd.frameVersion = pausePayload.frameVersion;
    }
  }
  return cmd;
}

export function buildSeekCommand(clipId, mediaTime) {
  if (typeof clipId !== "string" || !clipId.trim() || !Number.isFinite(mediaTime)) return null;
  return {type: "seek", clipId: clipId.trim(), mediaTime: Math.max(0, mediaTime)};
}

export function buildStepCommand(clipId, direction) {
  if (typeof clipId !== "string" || !clipId.trim()) return null;
  if (direction !== -1 && direction !== 1) return null;
  return {type: "step", clipId: clipId.trim(), direction};
}

export function buildSetRateCommand(clipId, playbackRate) {
  if (typeof clipId !== "string" || !clipId.trim()) return null;
  const rate = Number(playbackRate);
  if (!ALLOWED_PLAYBACK_RATES.includes(rate)) return null;
  return {type: "set_rate", clipId: clipId.trim(), playbackRate: rate};
}
