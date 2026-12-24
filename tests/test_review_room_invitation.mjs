import test from "node:test";
import assert from "node:assert/strict";
import {normalizeServerUrl, parseInvitation} from "../panel/static/review-room/invitation.mjs";

test("parses standard multiline invite with passphrase", () => {
  const res = parseInvitation("https://review.example.com/?room=QcAwzA9AE9hL7_g1\n房间口令：fMxtn3py");
  assert.deepEqual(res, {
    serverUrl: "https://review.example.com",
    room: "QcAwzA9AE9hL7_g1",
    pass: "fMxtn3py",
    link: "https://review.example.com/?room=QcAwzA9AE9hL7_g1",
  });
});

test("parses single-line merged /review/ invite without 404 suffix bug", () => {
  const res = parseInvitation("https://review.example.com/review/?room=C1DzUCNNoNL9l-w4房间口令：po8hPNgN");
  assert.deepEqual(res, {
    serverUrl: "https://review.example.com",
    room: "C1DzUCNNoNL9l-w4",
    pass: "po8hPNgN",
    link: "https://review.example.com/review/?room=C1DzUCNNoNL9l-w4",
  });
});

test("parses bare 16-char room ID with optional passphrase", () => {
  const res = parseInvitation("MrWVnEEOn6t-WXXn 房间口令: MetMK89s");
  assert.deepEqual(res, {
    serverUrl: "",
    room: "MrWVnEEOn6t-WXXn",
    pass: "MetMK89s",
    link: "MrWVnEEOn6t-WXXn",
  });
});

test("rejects non-loopback plain http URLs", () => {
  assert.equal(parseInvitation("http://example.com/?room=QcAwzA9AE9hL7_g1"), null);
  assert.equal(normalizeServerUrl("http://example.com"), "");
  assert.equal(normalizeServerUrl("http://127.0.0.1:8799/review/"), "http://127.0.0.1:8799");
  assert.equal(normalizeServerUrl("review.example.com/review/"), "https://review.example.com");
});
