import assert from "node:assert/strict";
import test from "node:test";

import {createFluencyTracker, percentile, summarizeSamples} from "../panel/static/review-room/metrics.mjs";

test("percentile and summarizeSamples compute deterministic stats", () => {
  assert.equal(percentile([], 95), 0);
  const samples = [10, 16, 16, 17, 17, 16, 18, 55, 62, 16];
  const s = summarizeSamples(samples);
  assert.equal(s.count, 10);
  assert.equal(s.max, 62);
  assert.ok(s.p95 >= 55);
  assert.ok(s.p50 >= 16 && s.p50 <= 17);
});

test("fluency tracker records stutters, seeks, sync drift and unload cycles", () => {
  const tracker = createFluencyTracker({now: () => 1000});
  tracker.recordFrameInterval(16.6);
  tracker.recordFrameInterval(16.7);
  tracker.recordFrameInterval(72.4); // >50ms stutter
  tracker.recordSeekLatency(42.5);
  tracker.recordSeekLatency(88.2);
  tracker.recordSyncDrift(-35);
  tracker.recordSyncDrift(12);
  tracker.recordUnloadCycle({action: "unload", memoryBeforeUnloadMb: 310, memoryAfterUnloadMb: 92});
  tracker.recordUnloadCycle({action: "resume", resumeTtffMs: 185});

  const snap = tracker.snapshot({buildTag: "review-m3"});
  assert.equal(snap.buildTag, "review-m3");
  assert.equal(snap.stutterOver50msCount, 1);
  assert.equal(snap.frameIntervalMs.count, 3);
  assert.equal(snap.seekLatencyMs.count, 2);
  assert.equal(snap.syncDriftMs.max, 35);
  assert.equal(snap.lightweightUnloadCycles.length, 2);
  assert.equal(snap.lightweightUnloadCycles[1].resumeTtffMs, 185);
});
