import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";
import {fileURLToPath} from "node:url";

import {createPlaybackSync} from "../panel/static/review-room/playback.mjs";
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
} from "../panel/static/review-room/playback-commands.mjs";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const REPO_ROOT = path.resolve(__dirname, "..");

function createFakeVideo({duration = 60} = {}) {
  let currentTime = 0;
  let playbackRate = 1;
  let paused = true;
  let seeking = false;
  const seeks = [];
  let playCalls = 0;
  let pauseCalls = 0;

  return {
    duration,
    get currentTime() { return currentTime; },
    set currentTime(value) {
      seeks.push(value);
      currentTime = value;
    },
    get playbackRate() { return playbackRate; },
    set playbackRate(value) { playbackRate = value; },
    get paused() { return paused; },
    get seeking() { return seeking; },
    set seeking(value) { seeking = value; },
    get seeks() { return seeks; },
    get playCalls() { return playCalls; },
    get pauseCalls() { return pauseCalls; },
    advance(wallSeconds) {
      if (!paused) {
        currentTime = Math.min(duration, currentTime + wallSeconds * playbackRate);
      }
    },
    play() {
      playCalls += 1;
      paused = false;
      return Promise.resolve();
    },
    pause() {
      pauseCalls += 1;
      paused = true;
    },
  };
}

test("playback command builders match Go review-room/playback.go schema", () => {
  const clipId = "clip_abc123";

  assert.deepEqual(buildPlayCommand(clipId), {type: "play", clipId});
  assert.deepEqual(buildForcePlayCommand(clipId), {type: "force_play", clipId});
  assert.deepEqual(buildPauseCommand(clipId), {type: "pause", clipId});
  assert.deepEqual(
    buildPauseCommand(clipId, {mediaTime: 12.345, frameVersion: 7}),
    {type: "pause", clipId, mediaTime: 12.345, frameVersion: 7},
  );
  assert.deepEqual(buildSeekCommand(clipId, 25.5), {type: "seek", clipId, mediaTime: 25.5});
  assert.deepEqual(buildSeekCommand(clipId, -3), {type: "seek", clipId, mediaTime: 0});
  assert.deepEqual(buildStepCommand(clipId, -1), {type: "step", clipId, direction: -1});
  assert.deepEqual(buildStepCommand(clipId, 1), {type: "step", clipId, direction: 1});

  for (const rate of ALLOWED_PLAYBACK_RATES) {
    assert.deepEqual(buildSetRateCommand(clipId, rate), {
      type: "set_rate",
      clipId,
      playbackRate: rate,
    });
  }

  // Ensure legacy broken fields (delta/rate/time) are never produced
  const stepCmd = buildStepCommand(clipId, 1);
  assert.equal("delta" in stepCmd, false);
  const rateCmd = buildSetRateCommand(clipId, 1.5);
  assert.equal("rate" in rateCmd, false);
  const seekCmd = buildSeekCommand(clipId, 10);
  assert.equal("time" in seekCmd, false);
});

test("playback command builders reject missing clipId and invalid values", () => {
  assert.equal(buildPlayCommand(""), null);
  assert.equal(buildForcePlayCommand(null), null);
  assert.equal(buildPauseCommand(""), null);
  assert.equal(buildSeekCommand("clip_1", Number.NaN), null);
  assert.equal(buildSeekCommand("clip_1", Number.POSITIVE_INFINITY), null);
  assert.equal(buildStepCommand("clip_1", -1 / 60), null);
  assert.equal(buildStepCommand("clip_1", 0), null);
  assert.equal(buildStepCommand("clip_1", 2), null);
  assert.equal(buildSetRateCommand("clip_1", 3), null);
  assert.equal(buildSetRateCommand("clip_1", 0), null);
  assert.equal(buildSetRateCommand("clip_1", Number.NaN), null);

  assert.equal(resolveActiveClipId({activeClip: "c1", playback: {clipId: "c2"}}), "c1");
  assert.equal(resolveActiveClipId({activeClip: "", playback: {clipId: "c2"}}), "c2");
  assert.equal(resolveActiveClipId(null), "");

  assert.equal(isNotReadyPlayError("还有成员尚未媒体就绪，可选择直接开播"), true);
  assert.equal(isNotReadyPlayError("当前复盘片段已变更"), false);
});

test("createPlaybackSync plays smoothly at 1.5x and never resets to 0 on heartbeats", () => {
  const player = createFakeVideo({duration: 120});
  let clock = 10_000;
  const playErrors = [];
  const sync = createPlaybackSync({
    player,
    now: () => clock,
    onPlayError: err => playErrors.push(err),
  });

  // Calibrate clock offset: serverTime is +500ms ahead of client clock (RTT = 20ms)
  sync.resetClockSamples();
  const pingSent = clock;
  clock += 20;
  sync.calibrate({clientTime: pingSent, serverTime: pingSent + 10 + 500});

  const clipId = "clip_play_1";
  const serverStart = clock + 500;
  sync.update({
    clipId,
    state: "playing",
    mediaTime: 10.0,
    playbackRate: 1.5,
    serverTime: serverStart,
    version: 1,
    frameVersion: 1,
    action: "play",
  });
  sync.sourceReady(clipId);

  assert.equal(player.paused, false);
  assert.equal(player.playbackRate, 1.5);
  assert.ok(Math.abs(player.currentTime - 10.0) < 0.01);
  const initialSeeks = player.seeks.length;

  // Advance 1s wall time -> video advances 1.5s to 11.5s; heartbeat arrives with matching server state
  clock += 1000;
  player.advance(1.0);
  sync.update({
    clipId,
    state: "playing",
    mediaTime: 10.0,
    playbackRate: 1.5,
    serverTime: serverStart,
    version: 1,
    frameVersion: 1,
  }, {heartbeat: true});

  assert.equal(player.seeks.length, initialSeeks, "heartbeat with zero drift must not seek or reset to 0");
  assert.ok(Math.abs(player.currentTime - 11.5) < 0.01);
  assert.equal(player.playbackRate, 1.5);

  // Advance another 3s -> 16.0s; heartbeat arrives with tiny drift (0.05s) -> still no seek
  clock += 3000;
  player.advance(3.0);
  player.currentTime -= 0.05; // simulate slight 50ms lag (records one manual assignment)
  const seeksBeforeHeartbeat = player.seeks.length;
  sync.update({
    clipId,
    state: "playing",
    mediaTime: 10.0,
    playbackRate: 1.5,
    serverTime: serverStart,
    version: 1,
    frameVersion: 1,
  }, {heartbeat: true});

  assert.equal(player.seeks.length, seeksBeforeHeartbeat, "small drift must not hard-seek");
  assert.ok(player.currentTime > 15.5, "playback position must never reset to 0");
  assert.equal(player.playbackRate, 1.5);

  // Verify numeric targetTime(duration) computes authoritative playing time
  const expected = sync.targetTime(player.duration);
  assert.ok(Math.abs(expected - 16.0) < 0.01);
  assert.equal(playErrors.length, 0);
});

test("createPlaybackSync handles pauseLocally, server pause confirm, error cancel, seek, and step", () => {
  const player = createFakeVideo({duration: 90});
  let clock = 50_000;
  const sync = createPlaybackSync({
    player,
    now: () => clock,
    onPlayError: () => {},
  });

  sync.resetClockSamples();
  sync.calibrate({clientTime: clock, serverTime: clock});

  const clipId = "clip_ctrl";
  sync.update({
    clipId,
    state: "playing",
    mediaTime: 20.0,
    playbackRate: 1,
    serverTime: clock,
    version: 2,
    frameVersion: 4,
    action: "play",
  });
  sync.sourceReady(clipId);

  clock += 2500;
  player.advance(2.5); // now at 22.5s

  // Local pause immediately freezes playback and builds exact payload for Go server
  const pausePayload = sync.pauseLocally();
  assert.equal(sync.pausePending, true);
  assert.equal(player.paused, true);
  assert.deepEqual(pausePayload, {mediaTime: 22.5, frameVersion: 4});

  const pauseCmd = buildPauseCommand(clipId, pausePayload);
  assert.deepEqual(pauseCmd, {type: "pause", clipId, mediaTime: 22.5, frameVersion: 4});

  // Stale playing heartbeat while pausePending must NOT resume playback
  sync.update({
    clipId,
    state: "playing",
    mediaTime: 20.0,
    playbackRate: 1,
    serverTime: clock - 2500,
    version: 2,
    frameVersion: 4,
  }, {heartbeat: true});
  assert.equal(player.paused, true);

  // Server confirms pause at 22.5s (version 3) -> resolves pausePending without redundant seek
  const seeksBeforeConfirm = player.seeks.length;
  sync.update({
    clipId,
    state: "paused",
    mediaTime: 22.5,
    playbackRate: 1,
    serverTime: clock,
    version: 3,
    frameVersion: 4,
    action: "pause",
  });
  assert.equal(sync.pausePending, false);
  assert.equal(player.paused, true);
  assert.equal(player.seeks.length, seeksBeforeConfirm);

  // Step forward +1 frame at 60fps -> version 4, frameVersion 5
  const steppedTime = 22.5 + 1 / 60;
  sync.update({
    clipId,
    state: "paused",
    mediaTime: steppedTime,
    playbackRate: 1,
    serverTime: clock,
    version: 4,
    frameVersion: 5,
    action: "step",
  });
  assert.ok(Math.abs(player.currentTime - steppedTime) < 1e-4);

  // Seek to 45.25s -> version 5, frameVersion 6
  sync.update({
    clipId,
    state: "paused",
    mediaTime: 45.25,
    playbackRate: 1,
    serverTime: clock,
    version: 5,
    frameVersion: 6,
    action: "seek",
  });
  assert.ok(Math.abs(player.currentTime - 45.25) < 1e-4);

  // Resume playing, locally pause, then simulate server error -> cancelPendingPause clears pending state
  sync.update({
    clipId,
    state: "playing",
    mediaTime: 45.25,
    playbackRate: 1,
    serverTime: clock,
    version: 6,
    frameVersion: 7,
    action: "play",
  });
  assert.equal(player.paused, false);
  sync.pauseLocally();
  assert.equal(sync.pausePending, true);
  sync.cancelPendingPause();
  assert.equal(sync.pausePending, false);

  // clearRoom resets state cleanly
  sync.clearRoom();
  assert.equal(sync.state, undefined);
  assert.equal(sync.pausePending, false);
  assert.equal(player.paused, true);
});

test("review_room.html rate options match playback.go and include force-play control", () => {
  const html = fs.readFileSync(path.join(REPO_ROOT, "panel/templates/review_room.html"), "utf8");
  const selectMatch = html.match(/<select[^>]*id="rrRate"[^>]*>([\s\S]*?)<\/select>/);
  assert.ok(selectMatch, "rrRate select must exist in review_room.html");
  const optionValues = [...selectMatch[1].matchAll(/<option[^>]*value="([^"]+)"/g)].map(m => Number(m[1]));
  assert.deepEqual(optionValues, [...ALLOWED_PLAYBACK_RATES]);
  assert.match(html, /id="rrForcePlayBtn"/);
  const cacheLimitMatch = html.match(/<input[^>]*id="rrCacheLimit"[^>]*>/);
  assert.ok(cacheLimitMatch, "rrCacheLimit input must exist in review_room.html");
  assert.match(cacheLimitMatch[0], /\bmin="0\.25"/);
  assert.match(cacheLimitMatch[0], /\bstep="0\.25"/);
});

test("review-room-app.mjs background unload only on hidden page or game foreground (no blur trigger)", () => {
  const src = fs.readFileSync(path.join(REPO_ROOT, "panel/static/review-room/review-room-app.mjs"), "utf8");
  // 第二屏点 Discord / 弹出文件选择框都会 blur，绝不能因此卸载视频
  assert.doesNotMatch(src, /addEventListener\(\s*"blur"\s*,\s*scheduleBackgroundUnload/);
  assert.doesNotMatch(src, /document\.hasFocus\(\)/);
  assert.match(src, /game_foreground/);
  assert.match(src, /document\.hidden\s*\|\|\s*gameForeground/);
  assert.match(src, /addEventListener\(\s*"visibilitychange"\s*,\s*evaluateBackgroundState/);
  // 播放 / 拖进度 / 逐帧立即恢复
  assert.ok((src.match(/resumeOnUserAction\(\);/g) || []).length >= 5);
});

test("review-room-app.mjs uses playback_heartbeat, PJAX cleanup, and removes broken applyPlaybackState", () => {
  const src = fs.readFileSync(path.join(REPO_ROOT, "panel/static/review-room/review-room-app.mjs"), "utf8");
  assert.match(src, /__evoPageCleanup/);
  assert.match(src, /playback_heartbeat/);
  assert.doesNotMatch(src, /function\s+applyPlaybackState\b/);
  assert.doesNotMatch(src, /msg\.type\s*===\s*"playback"/);
});

test("review-room-app.mjs retains in-place clip reconciliation and polling signature guards", () => {
  const src = fs.readFileSync(path.join(REPO_ROOT, "panel/static/review-room/review-room-app.mjs"), "utf8");
  for (const sym of [
    "lastClipListStructSig",
    "clipListEntries",
    "updateClipElement",
    "lastMembersSig",
    "lastAutoCutSig",
    "lastLogsSig",
  ]) {
    assert.match(src, new RegExp(`\\b${sym}\\b`), `${sym} must be present for stable 1s polling`);
  }
  assert.match(
    src,
    /if\s*\(\s*structSig\s*===\s*lastClipListStructSig\s*&&\s*list\.childElementCount\s*>\s*0\s*\)/,
  );
});
