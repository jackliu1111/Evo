import test from "node:test";
import assert from "node:assert/strict";
import {
  UNGROUPED_SECTION_ID,
  buildClipSections,
  findAdjacentClipId,
  describeClipStatus,
} from "../panel/static/review-room/clip-grouping.mjs";

test("buildClipSections handles empty, null, and malformed roomState", () => {
  assert.deepEqual(buildClipSections(null), {sections: [], orderedIds: []});
  assert.deepEqual(buildClipSections(undefined), {sections: [], orderedIds: []});
  assert.deepEqual(buildClipSections({}), {sections: [], orderedIds: []});
  assert.deepEqual(buildClipSections({clips: []}), {sections: [], orderedIds: []});
  assert.deepEqual(buildClipSections({clips: [null, {}, {id: ""}]}), {sections: [], orderedIds: []});
});

test("buildClipSections renders flat ungrouped section when no groups exist", () => {
  const c1 = {id: "c1", name: "fight1.mp4"};
  const c2 = {id: "c2", name: "fight2.mp4"};
  const res = buildClipSections({clips: [c1, c2]});

  assert.deepEqual(res.orderedIds, ["c1", "c2"]);
  assert.equal(res.sections.length, 1);
  assert.deepEqual(res.sections[0], {
    id: UNGROUPED_SECTION_ID,
    title: "",
    subtitle: "2 段",
    grouped: false,
    clips: [c1, c2],
  });
});

test("buildClipSections respects arrangement.order in flat room and appends unreferenced clips", () => {
  const c1 = {id: "c1", name: "a.mp4"};
  const c2 = {id: "c2", name: "b.mp4"};
  const c3 = {id: "c3", name: "c.mp4"};
  const res = buildClipSections({
    arrangement: {order: ["c3", "stale", "c1", "c3"]},
    clips: [c1, c2, c3],
  });

  assert.deepEqual(res.orderedIds, ["c3", "c1", "c2"]);
  assert.equal(res.sections.length, 1);
  assert.equal(res.sections[0].grouped, false);
  assert.equal(res.sections[0].id, UNGROUPED_SECTION_ID);
  assert.deepEqual(res.sections[0].clips.map(c => c.id), ["c3", "c1", "c2"]);
});

test("buildClipSections groups clips via Go snapshot groups + clip.groupId with trailing ungrouped section", () => {
  const c1 = {id: "c1", groupId: "g1", name: "p1.mp4", autoCut: {startMs: 120000, endMs: 155000}};
  const c2 = {id: "c2", groupId: "g2", name: "p2.mp4"};
  const c3 = {id: "c3", groupId: "g1", name: "p3.mp4", autoCut: {startMs: 135000, endMs: 190000}};
  const c4 = {id: "c4", groupId: "", name: "loose.mp4"};
  const c5 = {id: "c5", groupId: "deleted-group", name: "orphan.mp4"};

  const res = buildClipSections({
    groups: [
      {id: "g1", name: "第一局 21:05"},
      {id: "g2", name: "第二局"},
      {id: "g-empty", name: "空分组"},
    ],
    clips: [c1, c2, c3, c4, c5],
  });

  assert.deepEqual(res.orderedIds, ["c1", "c3", "c2", "c4", "c5"]);
  assert.equal(res.sections.length, 3);

  assert.equal(res.sections[0].id, "g1");
  assert.equal(res.sections[0].title, "第一局 21:05");
  assert.equal(res.sections[0].subtitle, "2 段 · 02:00–03:10");
  assert.equal(res.sections[0].grouped, true);
  assert.deepEqual(res.sections[0].clips, [c1, c3]);

  assert.equal(res.sections[1].id, "g2");
  assert.equal(res.sections[1].title, "第二局");
  assert.equal(res.sections[1].subtitle, "1 段");
  assert.equal(res.sections[1].grouped, true);
  assert.deepEqual(res.sections[1].clips, [c2]);

  assert.equal(res.sections[2].id, UNGROUPED_SECTION_ID);
  assert.equal(res.sections[2].title, "未分组");
  assert.equal(res.sections[2].subtitle, "2 段");
  assert.equal(res.sections[2].grouped, true);
  assert.deepEqual(res.sections[2].clips, [c4, c5]);
});

test("buildClipSections handles arrangement.groups with clipIds, stale IDs, duplicate guard, and unreferenced clips", () => {
  const c1 = {id: "c1", name: "a.mp4"};
  const c2 = {id: "c2", name: "b.mp4"};
  const c3 = {id: "c3", name: "c.mp4"};
  const c4 = {id: "c4", name: "d.mp4"};
  const c5 = {id: "c5", name: "e.mp4"};

  const res = buildClipSections({
    arrangement: {
      groups: [
        {id: "g1", title: "自动团战 1", clipIds: ["c2", "stale-1", "c1", "c2"], autoCut: {startMs: 3665000, endMs: 3720000}},
        {id: "g2", name: "自动团战 2", clipIds: ["c1", "c3"]},
        {id: "g-stale", name: "失效组", clipIds: ["ghost-1", "ghost-2"]},
      ],
      order: ["c5", "c4"],
    },
    clips: [c1, c2, c3, c4, c5, c1], // duplicate c1 in raw clips too
  });

  assert.deepEqual(res.orderedIds, ["c2", "c1", "c3", "c5", "c4"]);
  assert.equal(new Set(res.orderedIds).size, res.orderedIds.length);
  assert.equal(res.sections.length, 3);

  assert.equal(res.sections[0].id, "g1");
  assert.equal(res.sections[0].title, "自动团战 1");
  assert.equal(res.sections[0].subtitle, "2 段 · 1:01:05–1:02:00");
  assert.deepEqual(res.sections[0].clips.map(c => c.id), ["c2", "c1"]);

  assert.equal(res.sections[1].id, "g2");
  assert.deepEqual(res.sections[1].clips.map(c => c.id), ["c3"]);

  assert.equal(res.sections[2].id, UNGROUPED_SECTION_ID);
  assert.equal(res.sections[2].title, "未分组");
  assert.deepEqual(res.sections[2].clips.map(c => c.id), ["c5", "c4"]);
});

test("buildClipSections falls back to flat section if all configured groups contain only stale IDs", () => {
  const c1 = {id: "c1", name: "only.mp4"};
  const res = buildClipSections({
    arrangement: {groups: [{id: "g1", name: "旧组", clipIds: ["missing"]}]},
    clips: [c1],
  });

  assert.deepEqual(res.orderedIds, ["c1"]);
  assert.equal(res.sections.length, 1);
  assert.equal(res.sections[0].id, UNGROUPED_SECTION_ID);
  assert.equal(res.sections[0].grouped, false);
  assert.equal(res.sections[0].title, "");
});

test("findAdjacentClipId navigates across group boundaries and respects start/end boundaries", () => {
  const state = {
    groups: [
      {id: "g1", name: "第一局"},
      {id: "g2", name: "第二局"},
    ],
    clips: [
      {id: "c1", groupId: "g1"},
      {id: "c2", groupId: "g2"},
      {id: "c3", groupId: "g1"},
      {id: "c4", groupId: ""},
    ],
    activeClip: "c1",
  };
  // orderedIds => ["c1", "c3", "c2", "c4"]

  assert.equal(findAdjacentClipId({...state, activeClip: "c1"}, -1), "");
  assert.equal(findAdjacentClipId({...state, activeClip: "c1"}, 1), "c3");
  assert.equal(findAdjacentClipId({...state, activeClip: "c3"}, 1), "c2");
  assert.equal(findAdjacentClipId({...state, activeClip: "c2"}, -1), "c3");
  assert.equal(findAdjacentClipId({...state, activeClip: "c2"}, 1), "c4");
  assert.equal(findAdjacentClipId({...state, activeClip: "c4"}, -1), "c2");
  assert.equal(findAdjacentClipId({...state, activeClip: "c4"}, 1), "");

  // Unknown, missing, empty, invalid delta
  assert.equal(findAdjacentClipId({...state, activeClip: "unknown"}, 1), "");
  assert.equal(findAdjacentClipId({...state, activeClip: ""}, 1), "");
  assert.equal(findAdjacentClipId({...state, activeClip: "c3"}, 0), "");
  assert.equal(findAdjacentClipId({...state, activeClip: "c3"}, 1.5), "");
  assert.equal(findAdjacentClipId(null, 1), "");
  assert.equal(findAdjacentClipId({clips: [], activeClip: "c1"}, 1), "");
});

test("describeClipStatus covers local uploading, local ready, remote downloading, remote error, waiting upload, waiting cache, and remote ready", () => {
  const onlineMembers = [{id: "m1", online: true}, {id: "m2", online: true}];

  // 1. Local uploading
  assert.deepEqual(
    describeClipStatus(
      {id: "c1", ready: [true, false, false, false], progress: {m1: 1, m2: 0}},
      {onlineMembers, localClipIds: ["c1"], downloads: {}},
    ),
    {pct: 25, statusText: "上传 25%", readyCount: 1, onlineCount: 2, state: "uploading"},
  );

  // 2. Local ready
  assert.deepEqual(
    describeClipStatus(
      {id: "c1", ready: [true, true], progress: {m1: 1, m2: 0.5}},
      {onlineMembers, localClipIds: ["c1"], downloads: {}},
    ),
    {pct: 100, statusText: "已上传 · 1/2 就绪", readyCount: 1, onlineCount: 2, state: "ready"},
  );

  // 3. Remote downloading (explicit progress and received/size fallback)
  assert.deepEqual(
    describeClipStatus(
      {id: "c2", ready: [true, true], progress: {m1: 1, m2: 0.4}},
      {onlineMembers, localClipIds: [], downloads: {c2: {complete: false, progress: 0.42}}},
    ),
    {pct: 42, statusText: "缓存中 42%", readyCount: 1, onlineCount: 2, state: "downloading"},
  );
  assert.deepEqual(
    describeClipStatus(
      {id: "c2", ready: [true, true], progress: {m1: 1}},
      {onlineMembers, localClipIds: [], downloads: {c2: {complete: false, progress: null, received: 30, size: 100}}},
    ),
    {pct: 30, statusText: "缓存中 30%", readyCount: 1, onlineCount: 2, state: "downloading"},
  );

  // 4. Remote error
  assert.deepEqual(
    describeClipStatus(
      {id: "c2", ready: [true, true], progress: {m1: 1}},
      {onlineMembers, localClipIds: [], downloads: {c2: {complete: false, progress: 0.3, error: "连接超时"}}},
    ),
    {pct: 30, statusText: "失败：连接超时", readyCount: 1, onlineCount: 2, state: "error"},
  );

  // 5. Waiting upload (server chunks incomplete, no local download yet)
  assert.deepEqual(
    describeClipStatus(
      {id: "c3", ready: [true, false], progress: {m1: 1}},
      {onlineMembers, localClipIds: [], downloads: {}},
    ),
    {pct: 50, statusText: "等待上传 50%", readyCount: 1, onlineCount: 2, state: "waiting"},
  );

  // 6. Waiting cache (server chunks complete, no local download yet)
  assert.deepEqual(
    describeClipStatus(
      {id: "c3", ready: [true, true], progress: {m1: 1}},
      {onlineMembers, localClipIds: [], downloads: {}},
    ),
    {pct: 100, statusText: "等待缓存", readyCount: 1, onlineCount: 2, state: "waiting"},
  );

  // 7. Remote complete & ready
  assert.deepEqual(
    describeClipStatus(
      {id: "c4", ready: [true, true], progress: {m1: 1, m2: 1}},
      {onlineMembers, localClipIds: [], downloads: {c4: {complete: true, progress: 1}}},
    ),
    {pct: 100, statusText: "2/2 就绪", readyCount: 2, onlineCount: 2, state: "ready"},
  );
});

test("describeClipStatus defensively handles empty onlineMembers and missing clip.ready/progress", () => {
  assert.deepEqual(
    describeClipStatus({id: "c1"}, {onlineMembers: [], localClipIds: ["c1"]}),
    {pct: 0, statusText: "上传 0%", readyCount: 0, onlineCount: 0, state: "uploading"},
  );

  assert.deepEqual(
    describeClipStatus({id: "c1", ready: [true]}, {onlineMembers: [], localClipIds: new Set(["c1"])}),
    {pct: 100, statusText: "已上传", readyCount: 0, onlineCount: 0, state: "ready"},
  );

  assert.deepEqual(
    describeClipStatus({id: "c2", ready: [true]}, {onlineMembers: [], downloads: {c2: {complete: true}}}),
    {pct: 100, statusText: "已就绪", readyCount: 0, onlineCount: 0, state: "ready"},
  );

  assert.deepEqual(
    describeClipStatus({id: "c3"}),
    {pct: 0, statusText: "等待上传 0%", readyCount: 0, onlineCount: 0, state: "waiting"},
  );

  assert.deepEqual(
    describeClipStatus(null),
    {pct: 0, statusText: "等待缓存", readyCount: 0, onlineCount: 0, state: "waiting"},
  );
});
