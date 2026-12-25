"""复盘房 M1 自动化测试：本地磁盘缓存、LRU 淘汰、Windows 文件锁重试、双实例真实 HTTP 上传/下载与 Flask Range 流。

运行：python tests/test_review_room.py
"""

from __future__ import annotations

import hashlib
import http.server
import json
import os
import re
import struct
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
CODE = ROOT / "code"
if str(CODE) not in sys.path:
    sys.path.insert(0, str(CODE))

import review_room_cache as rrc  # noqa: E402
import review_room_client as rrclient  # noqa: E402
import review_room_ws as rrws  # noqa: E402


def _box(box_type: bytes, payload: bytes) -> bytes:
    return struct.pack(">I4s", 8 + len(payload), box_type) + payload


def build_minimal_mp4(size_target: int = 128 * 1024, width: int = 1920, height: int = 1080,
                      duration_sec: float = 12.0, fps: int = 60) -> bytes:
    """构造带合法 ftyp + moov(mvhd/trak/tkhd/mdia/hdlr/mdhd/minf/stbl/stts) + mdat 的 MP4 字节流。"""
    ftyp = _box(b"ftyp", b"isom\x00\x00\x02\x00isommp41")
    timescale = 1000
    dur_units = int(round(duration_sec * timescale))
    # mvhd v0: 1B version + 3B flags + 4B ctime + 4B mtime + 4B timescale + 4B duration + 80B rest
    mvhd_payload = struct.pack(">4BIIII", 0, 0, 0, 0, 0, 0, timescale, dur_units) + b"\x00" * 80
    mvhd = _box(b"mvhd", mvhd_payload)

    # tkhd v0: version/flags (4) + 72B header + 4B width (16.16) + 4B height (16.16)
    tkhd_payload = b"\x00" * 4 + b"\x00" * 72 + struct.pack(">II", width << 16, height << 16)
    tkhd = _box(b"tkhd", tkhd_payload)

    hdlr = _box(b"hdlr", b"\x00" * 8 + b"vide" + b"\x00" * 12)
    md_scale = fps * 1000
    mdhd = _box(b"mdhd", struct.pack(">4BIIII", 0, 0, 0, 0, 0, 0, md_scale, int(duration_sec * md_scale)) + b"\x00" * 4)
    frame_count = int(duration_sec * fps)
    stts = _box(b"stts", struct.pack(">4BIII", 0, 0, 0, 0, 1, frame_count, 1000))
    stbl = _box(b"stbl", stts)
    minf = _box(b"minf", stbl)
    mdia = _box(b"mdia", mdhd + hdlr + minf)
    trak = _box(b"trak", tkhd + mdia)
    moov = _box(b"moov", mvhd + trak)

    prefix = ftyp + moov
    mdat_body_len = max(64, size_target - len(prefix) - 8)
    # 使用可验证的确定性伪随机字节填充
    chunk = hashlib.sha256(b"evo-review-room-test-seed").digest()
    mdat_body = (chunk * ((mdat_body_len // len(chunk)) + 1))[:mdat_body_len]
    mdat = _box(b"mdat", mdat_body)
    return prefix + mdat


class _MiniRelayState:
    """内存态轻量复盘房中转契约，用于双实例真实 HTTP 上传/下载及焦点/409/代次验证。"""

    def __init__(self, chunk_size: int = 32 * 1024, *, enforce_focus: bool = False):
        self.chunk_size = chunk_size
        self.enforce_focus = enforce_focus
        self.lock = threading.Lock()
        self.clips: dict[str, dict] = {}
        self.chunks: dict[tuple[str, int], bytes] = {}
        self.seq = 0
        self.upload_focus: str | None = None
        self.parallel_uploads: list[str] | None = None
        self.download_focus: str | None = None
        self.parallel_downloads: list[str] | None = None
        self.active_clip: str | None = None
        self.fail_put_409: dict[tuple[str, int], int] = {}
        self.fail_get_409: dict[tuple[str, int], int] = {}
        self.put_requests: list[tuple[str, int, str | None]] = []
        self.get_requests: list[tuple[str, int]] = []

    def register_clip(self, payload: dict) -> dict:
        with self.lock:
            self.seq += 1
            cid = f"clip_{self.seq:06d}"
            size = int(payload["size"])
            count = (size + self.chunk_size - 1) // self.chunk_size
            clip = {
                "id": cid,
                "name": payload["name"],
                "size": size,
                "duration": payload["duration"],
                "width": payload["width"],
                "height": payload["height"],
                "chunkSize": self.chunk_size,
                "ready": [False] * count,
                "preferDirect": bool(payload.get("preferDirect")),
                "fingerprint": payload.get("fingerprint", ""),
                "cloudGen": 1,
                "progress": {},
            }
            self.clips[cid] = clip
            return dict(clip)

    def bump_cloud_gen(self, cid: str) -> int:
        """模拟服务端缓存清理后重建：递增 cloudGen 并清空 ready 位图。"""
        with self.lock:
            clip = self.clips[cid]
            clip["cloudGen"] = int(clip.get("cloudGen") or 0) + 1
            clip["ready"] = [False] * len(clip["ready"])
            for idx in range(len(clip["ready"])):
                self.chunks.pop((cid, idx), None)
            return clip["cloudGen"]

    def _allowed_upload_ids_locked(self) -> set[str]:
        if self.upload_focus is not None or self.parallel_uploads is not None:
            ids = set()
            if self.upload_focus:
                ids.add(self.upload_focus)
            for cid in self.parallel_uploads or []:
                if cid:
                    ids.add(cid)
            return ids
        return set(self.clips.keys())

    def _allowed_download_ids_locked(self) -> set[str]:
        if self.download_focus is not None or self.parallel_downloads is not None:
            ids = set()
            if self.download_focus:
                ids.add(self.download_focus)
            for cid in self.parallel_downloads or []:
                if cid:
                    ids.add(cid)
            return ids
        return set(self.clips.keys())

    def put_chunk(self, cid: str, index: int, data: bytes, gen_header: str | None = None) -> int:
        with self.lock:
            self.put_requests.append((cid, index, gen_header))
            clip = self.clips.get(cid)
            if not clip or index < 0 or index >= len(clip["ready"]):
                return 404
            if gen_header and gen_header != str(clip["cloudGen"]):
                return 409
            if self.fail_put_409.get((cid, index), 0) > 0:
                self.fail_put_409[(cid, index)] -= 1
                return 409
            if self.enforce_focus and cid not in self._allowed_upload_ids_locked():
                return 409
            self.chunks[(cid, index)] = data
            clip["ready"][index] = True
            return 204

    def get_chunk(self, cid: str, index: int) -> tuple[int, bytes | None]:
        with self.lock:
            self.get_requests.append((cid, index))
            clip = self.clips.get(cid)
            if not clip or index < 0 or index >= len(clip["ready"]) or not clip["ready"][index]:
                return 404, None
            if self.fail_get_409.get((cid, index), 0) > 0:
                self.fail_get_409[(cid, index)] -= 1
                return 409, None
            if self.enforce_focus and cid not in self._allowed_download_ids_locked():
                return 409, None
            data = self.chunks.get((cid, index))
            if data is None:
                return 404, None
            return 200, data

    def snapshot(self) -> dict:
        with self.lock:
            clips = [dict(c, ready=list(c["ready"])) for c in self.clips.values()]
            default_focus = clips[0]["id"] if clips else ""
            active = default_focus if self.active_clip is None else self.active_clip
            up_focus = default_focus if self.upload_focus is None else self.upload_focus
            up_parallel = [c["id"] for c in clips[1:]] if self.parallel_uploads is None else list(self.parallel_uploads)
            dl_focus = default_focus if self.download_focus is None else self.download_focus
            dl_parallel = [c["id"] for c in clips[1:]] if self.parallel_downloads is None else list(self.parallel_downloads)
        return {
            "clips": clips,
            "activeClip": active,
            "uploadFocus": up_focus,
            "parallelUploads": up_parallel,
            "downloadFocus": dl_focus,
            "parallelDownloads": dl_parallel,
        }


def _start_relay_server(relay: _MiniRelayState):
    post_re = re.compile(r"^/api/rooms/([^/]+)/clips$")
    chunk_re = re.compile(r"^/api/rooms/([^/]+)/clips/([^/]+)/chunks/(\d+)$")

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002
            pass

        def do_POST(self):
            if not post_re.match(self.path):
                self.send_error(404)
                return
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            clip = relay.register_clip(body)
            raw = json.dumps(clip).encode("utf-8")
            self.send_response(201)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_PUT(self):
            m = chunk_re.match(self.path)
            if not m:
                self.send_error(404)
                return
            _, cid, idx = m.groups()
            length = int(self.headers.get("Content-Length") or 0)
            data = self.rfile.read(length)
            status = relay.put_chunk(cid, int(idx), data, self.headers.get("X-Clip-Generation"))
            if status != 204:
                self.send_error(status)
                return
            self.send_response(204)
            self.end_headers()

        def do_GET(self):
            m = chunk_re.match(self.path)
            if not m:
                self.send_error(404)
                return
            _, cid, idx = m.groups()
            status, data = relay.get_chunk(cid, int(idx))
            if status != 200 or data is None:
                self.send_error(status)
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{server.server_port}"


class TestReviewRoomCache(unittest.TestCase):
    def test_out_of_order_chunks_atomic_promote_and_clear_room(self):
        with tempfile.TemporaryDirectory() as td:
            cache = rrc.ReviewRoomCache(Path(td) / ".apex-review-cache", retry_delays=(0.01, 0.02))
            payload = os.urandom(90_000)
            chunk_size = 32_768
            # 乱序写入分片 2 -> 0 -> 1
            st2 = cache.write_chunk("RoomAlpha_000001", "clipA", name="fight.mp4", size=len(payload),
                                    chunk_size=chunk_size, index=2, data=payload[chunk_size * 2:])
            self.assertFalse(st2["complete"])
            self.assertIsNone(cache.get_ready_path("RoomAlpha_000001", "clipA"))

            st0 = cache.write_chunk("RoomAlpha_000001", "clipA", name="fight.mp4", size=len(payload),
                                    chunk_size=chunk_size, index=0, data=payload[:chunk_size])
            self.assertFalse(st0["complete"])

            st1 = cache.write_chunk("RoomAlpha_000001", "clipA", name="fight.mp4", size=len(payload),
                                    chunk_size=chunk_size, index=1, data=payload[chunk_size:chunk_size * 2])
            self.assertTrue(st1["complete"])
            ready_path = cache.get_ready_path("RoomAlpha_000001", "clipA")
            self.assertIsNotNone(ready_path)
            self.assertEqual(ready_path.read_bytes(), payload)
            self.assertFalse(ready_path.with_name(ready_path.name + ".part").exists())

            cleared = cache.clear_room("RoomAlpha_000001")
            self.assertEqual(cleared["errors"], [])
            self.assertGreaterEqual(cleared["freed_bytes"], len(payload))
            self.assertFalse((Path(td) / ".apex-review-cache" / "RoomAlpha_000001").exists())

    def test_lru_evicts_completed_clips_but_protects_active_and_reading(self):
        with tempfile.TemporaryDirectory() as td:
            cache = rrc.ReviewRoomCache(Path(td) / ".apex-review-cache", retry_delays=(0.01,))
            # 测试专用小上限（200 KB）
            cache._limit_bytes = 200_000
            blob = b"A" * 80_000
            cache.write_chunk("RoomLRU_00000001", "clip1", name="1.mp4", size=len(blob), chunk_size=len(blob), index=0, data=blob)
            time.sleep(0.02)
            cache.write_chunk("RoomLRU_00000001", "clip2", name="2.mp4", size=len(blob), chunk_size=len(blob), index=0, data=blob)
            # 保护 clip1（模拟正在被 Range 读取），让 clip2 成为最旧可淘汰项
            cache.acquire_reader("RoomLRU_00000001", "clip1")
            try:
                time.sleep(0.02)
                cache.write_chunk("RoomLRU_00000001", "clip3", name="3.mp4", size=len(blob), chunk_size=len(blob),
                                  index=0, data=blob, active_clip_id="clip3")
                # clip2 已完成但也必须被淘汰；clip1 正被读取必须保留
                self.assertIsNotNone(cache.get_ready_path("RoomLRU_00000001", "clip1"))
                self.assertIsNone(cache.get_ready_path("RoomLRU_00000001", "clip2"))
                self.assertIsNotNone(cache.get_ready_path("RoomLRU_00000001", "clip3"))
            finally:
                cache.release_reader("RoomLRU_00000001", "clip1")

    def test_windows_transient_permission_error_retries_and_succeeds(self):
        with tempfile.TemporaryDirectory() as td:
            cache = rrc.ReviewRoomCache(Path(td) / ".apex-review-cache", retry_delays=(0.01, 0.01, 0.01))
            blob = b"B" * 16_384
            real_replace = os.replace
            attempts = {"replace": 0}

            def flaky_replace(src, dst):
                if str(dst).endswith("clipLock.mp4") and attempts["replace"] < 2:
                    attempts["replace"] += 1
                    err = PermissionError("sharing violation")
                    err.winerror = 32  # type: ignore[attr-defined]
                    raise err
                return real_replace(src, dst)

            with patch("review_room_cache.os.replace", side_effect=flaky_replace):
                st = cache.write_chunk("RoomLock_0000001", "clipLock", name="lock.mp4", size=len(blob),
                                       chunk_size=len(blob), index=0, data=blob)
            self.assertTrue(st["complete"])
            self.assertEqual(attempts["replace"], 2)

    def test_path_traversal_rejected_and_prune_orphans(self):
        with tempfile.TemporaryDirectory() as td:
            cache = rrc.ReviewRoomCache(Path(td) / ".apex-review-cache", retry_delays=(0.01,))
            with self.assertRaises(ValueError):
                rrc.sanitize_id("../escape")
            with self.assertRaises(ValueError):
                rrc.sanitize_id("a/b")
            blob = b"C" * 1024
            cache.write_chunk("OldRoom_00000001", "c1", name="1.mp4", size=len(blob), chunk_size=len(blob), index=0, data=blob)
            cache.write_chunk("KeepRoom_0000001", "c2", name="2.mp4", size=len(blob), chunk_size=len(blob), index=0, data=blob)
            res = cache.prune_orphans(active_room_ids=("KeepRoom_0000001",))
            self.assertIn("OldRoom_00000001", res["removed_rooms"])
            self.assertIsNone(cache.get_ready_path("OldRoom_00000001", "c1"))
            self.assertIsNotNone(cache.get_ready_path("KeepRoom_0000001", "c2"))

    def test_acquire_ready_path_refcount_and_write_chunk_protects_active_reader(self):
        with tempfile.TemporaryDirectory() as td:
            cache = rrc.ReviewRoomCache(Path(td) / ".apex-review-cache", retry_delays=(0.01,))
            rid, cid = "RoomReadGuard01", "clipGuard"
            # 未就绪时 acquire_ready_path 返回 None 且不增加读计数
            self.assertIsNone(cache.acquire_ready_path(rid, cid))
            self.assertFalse(cache._is_reading(rid, cid))

            blob = b"D" * 16_384
            cache.write_chunk(rid, cid, name="guard.mp4", size=len(blob), chunk_size=len(blob), index=0, data=blob)
            ready = cache.acquire_ready_path(rid, cid)
            self.assertIsNotNone(ready)
            self.assertTrue(cache._is_reading(rid, cid))
            try:
                # 正在读取时尝试以不同 size 覆写必须拒绝，且不得破坏已有完整文件与元数据
                with self.assertRaises(PermissionError):
                    cache.write_chunk(rid, cid, name="guard.mp4", size=len(blob) + 1024,
                                      chunk_size=len(blob) + 1024, index=0, data=b"E" * (len(blob) + 1024))
                st = cache.get_clip_state(rid, cid)
                self.assertIsNotNone(st)
                self.assertTrue(st["complete"])
                self.assertEqual(ready.read_bytes(), blob)
                self.assertFalse(ready.with_name(ready.name + ".part").exists())
            finally:
                cache.release_reader(rid, cid)
            self.assertFalse(cache._is_reading(rid, cid))

    def test_clear_room_pending_cleanup_on_release_and_reentry_cancels_pending(self):
        with tempfile.TemporaryDirectory() as td:
            cache = rrc.ReviewRoomCache(Path(td) / ".apex-review-cache", retry_delays=(0.01,))
            rid, cid = "RoomPendingClr1", "clipHold"
            blob = b"F" * 16_384
            cache.write_chunk(rid, cid, name="hold.mp4", size=len(blob), chunk_size=len(blob), index=0, data=blob)
            ready = cache.acquire_ready_path(rid, cid)
            self.assertIsNotNone(ready)
            self.assertTrue(cache._is_reading(rid, cid))

            real_unlink = Path.unlink

            def win_locked_while_reading(path_self, *args, **kwargs):
                if path_self == ready and cache._is_reading(rid, cid):
                    err = PermissionError("sharing violation")
                    err.winerror = 32  # type: ignore[attr-defined]
                    raise err
                return real_unlink(path_self, *args, **kwargs)

            with patch.object(Path, "unlink", win_locked_while_reading):
                res = cache.clear_room(rid, wait_readers_timeout=0.02)
            # 读句柄未释放且 WinError 32 阻断删除时，房间进入待清理且保留完整缓存（无孤儿媒体）
            self.assertTrue(res["errors"])
            self.assertIn(rid, cache._pending_clear_rooms)
            self.assertTrue(ready.exists())
            self.assertIsNotNone(cache.get_ready_path(rid, cid))

            # 释放最后一个读计数后，自动补删房间目录与媒体文件
            cache.release_reader(rid, cid)
            self.assertFalse(cache._is_reading(rid, cid))
            self.assertNotIn(rid, cache._pending_clear_rooms)
            self.assertFalse(cache._room_dir(rid).exists())
            self.assertFalse(ready.exists())

            # 场景二：退房 pending 期间重入房间（新的 acquire_reader）必须取消延迟删除
            cache.write_chunk(rid, cid, name="hold.mp4", size=len(blob), chunk_size=len(blob), index=0, data=blob)
            ready2 = cache.acquire_ready_path(rid, cid)
            self.assertIsNotNone(ready2)
            with patch.object(Path, "unlink", win_locked_while_reading):
                res2 = cache.clear_room(rid, wait_readers_timeout=0.02)
            self.assertTrue(res2["errors"])
            self.assertIn(rid, cache._pending_clear_rooms)

            # 旧流尚未结束前新会话重入读，取消 pending；旧流与新流相继结束都不应误删房间
            cache.acquire_reader(rid, cid)
            self.assertNotIn(rid, cache._pending_clear_rooms)
            cache.release_reader(rid, cid)
            self.assertTrue(ready2.exists())
            cache.release_reader(rid, cid)
            self.assertFalse(cache._is_reading(rid, cid))
            self.assertTrue(ready2.exists())


class TestReviewRoomTwoPeerTransfer(unittest.TestCase):
    def test_two_instances_real_http_upload_download_and_leave_cleanup(self):
        relay = _MiniRelayState(chunk_size=32 * 1024, enforce_focus=True)
        server, base_url = _start_relay_server(relay)
        try:
            with tempfile.TemporaryDirectory() as td:
                td_path = Path(td)
                src_mp4 = td_path / "match_20261224.mp4"
                raw_mp4 = build_minimal_mp4(size_target=110 * 1024, width=1920, height=1080, duration_sec=10.5, fps=60)
                src_mp4.write_bytes(raw_mp4)

                # 校验 MP4 元数据解析与分片指纹计算
                meta = rrclient.probe_video_metadata(src_mp4)
                self.assertEqual(meta["width"], 1920)
                self.assertEqual(meta["height"], 1080)
                self.assertAlmostEqual(meta["duration"], 10.5, places=1)
                self.assertEqual(len(rrclient.compute_fingerprint(src_mp4)), 64)

                peer_a = rrclient.ReviewRoomService(rrc.ReviewRoomCache(td_path / "cache_a", retry_delays=(0.01,)))
                peer_b = rrclient.ReviewRoomService(rrc.ReviewRoomCache(td_path / "cache_b", retry_delays=(0.01,)))
                room_id = "RoomPairTest0001"
                peer_a.set_session({"server_url": base_url, "room": room_id, "member": "memA", "token": "tokA"})
                peer_b.set_session({"server_url": base_url, "room": room_id, "member": "memB", "token": "tokB"})

                # Peer A 登记真实 MP4（默认关闭 P2P），再由房间快照授予 uploadFocus 启动上传
                res = peer_a.upload_local_file(src_mp4)
                cid = res["clip"]["id"]
                self.assertFalse(res["clip"]["preferDirect"])
                peer_a.sync_snapshot(relay.snapshot())

                # 等待 Peer A 分片全部上传到中转服务
                deadline = time.time() + 10.0
                while time.time() < deadline:
                    snap = relay.snapshot()
                    if snap["clips"] and all(snap["clips"][0]["ready"]):
                        break
                    time.sleep(0.05)
                snap = relay.snapshot()
                self.assertTrue(all(snap["clips"][0]["ready"]), "Peer A 分片未在超时前上传完毕")

                # Peer B 同步房间快照（含 downloadFocus）并下载到本地盘缓存
                peer_b.sync_snapshot(snap)
                deadline = time.time() + 10.0
                cached_path = None
                while time.time() < deadline:
                    cached_path, is_cached = peer_b.resolve_media_path(room_id, cid)
                    if cached_path is not None and is_cached:
                        break
                    time.sleep(0.05)
                self.assertIsNotNone(cached_path, "Peer B 未下载完成到本地缓存")
                self.assertEqual(cached_path.read_bytes(), raw_mp4)

                # 退房后 Peer B 的房间缓存目录必须彻底清空
                left = peer_b.leave_room(room_id)
                self.assertEqual(left["cleared"]["errors"], [])
                self.assertEqual(left["cache"]["total_bytes"], 0)
                peer_a.leave_room(room_id)
        finally:
            server.shutdown()
            server.server_close()

    def test_register_does_not_put_before_upload_focus_granted(self):
        relay = _MiniRelayState(chunk_size=32 * 1024, enforce_focus=True)
        relay.upload_focus = ""
        relay.parallel_uploads = []
        server, base_url = _start_relay_server(relay)
        try:
            with tempfile.TemporaryDirectory() as td:
                td_path = Path(td)
                src_mp4 = td_path / "wait_focus.mp4"
                raw_mp4 = build_minimal_mp4(size_target=96 * 1024)
                src_mp4.write_bytes(raw_mp4)

                peer = rrclient.ReviewRoomService(rrc.ReviewRoomCache(td_path / "cache", retry_delays=(0.01,)))
                peer.set_session({"server_url": base_url, "room": "RoomFocusWait001", "member": "memA", "token": "tokA"})

                res = peer.upload_local_file(src_mp4)
                cid = res["clip"]["id"]
                time.sleep(0.15)
                # 登记后尚未获得 uploadFocus：绝不能抢跑发 PUT
                self.assertEqual(relay.put_requests, [])

                # 即使收到无 uploadFocus 的快照，也绝不发 PUT
                peer.sync_snapshot(relay.snapshot())
                peer._wait_inflight(timeout=3.0)
                self.assertEqual(relay.put_requests, [])

                # 服务端授予 uploadFocus 后，立即上传并完整就绪
                relay.upload_focus = cid
                peer.sync_snapshot(relay.snapshot())
                peer._wait_inflight(timeout=5.0)
                snap = relay.snapshot()
                self.assertTrue(all(snap["clips"][0]["ready"]))
                self.assertEqual(peer.state_view()["diagnostics"]["deferred_409"]["upload"], 0)
                peer.leave_room("RoomFocusWait001")
        finally:
            server.shutdown()
            server.server_close()

    def test_http_409_on_upload_and_download_recovers_on_next_snapshot(self):
        relay = _MiniRelayState(chunk_size=32 * 1024, enforce_focus=True)
        server, base_url = _start_relay_server(relay)
        try:
            with tempfile.TemporaryDirectory() as td:
                td_path = Path(td)
                src_mp4 = td_path / "retry_409.mp4"
                raw_mp4 = build_minimal_mp4(size_target=100 * 1024)
                expected_sha = hashlib.sha256(raw_mp4).hexdigest()
                src_mp4.write_bytes(raw_mp4)

                peer_a = rrclient.ReviewRoomService(rrc.ReviewRoomCache(td_path / "cache_a", retry_delays=(0.01,)))
                peer_b = rrclient.ReviewRoomService(rrc.ReviewRoomCache(td_path / "cache_b", retry_delays=(0.01,)))
                room_id = "RoomRetry4090001"
                peer_a.set_session({"server_url": base_url, "room": room_id, "member": "memA", "token": "tokA"})
                peer_b.set_session({"server_url": base_url, "room": room_id, "member": "memB", "token": "tokB"})

                res = peer_a.upload_local_file(src_mp4)
                cid = res["clip"]["id"]

                # 1. 注入上传分片 #0 的瞬态 HTTP 409
                relay.fail_put_409[(cid, 0)] = 1
                peer_a.sync_snapshot(relay.snapshot())
                peer_a._wait_inflight(timeout=5.0)
                snap_after_409 = relay.snapshot()
                self.assertFalse(snap_after_409["clips"][0]["ready"][0], "分片 #0 应被 409 暂缓")
                st_a = peer_a.state_view()
                self.assertGreaterEqual(st_a["diagnostics"]["deferred_409"]["upload"], 1)
                self.assertFalse(any(e["level"] == "error" for e in st_a["events"]), f"409 不应刷错误日志: {st_a['events']}")

                # 下一次 sync_snapshot 重新调度分片 #0，完成 100% 上传
                peer_a.sync_snapshot(snap_after_409)
                peer_a._wait_inflight(timeout=5.0)
                snap_ready = relay.snapshot()
                self.assertTrue(all(snap_ready["clips"][0]["ready"]), "二次快照后应完成全部上传")

                # 2. 注入下载分片 #0 的瞬态 HTTP 409
                relay.fail_get_409[(cid, 0)] = 1
                peer_b.sync_snapshot(snap_ready)
                peer_b._wait_inflight(timeout=5.0)
                st_b = peer_b.state_view()
                self.assertFalse(st_b["downloads"][cid]["complete"])
                self.assertEqual(st_b["downloads"][cid]["error"], "", "下载 409 不得写入永久 error")
                self.assertGreaterEqual(st_b["diagnostics"]["deferred_409"]["download"], 1)
                self.assertFalse(any(e["level"] == "error" for e in st_b["events"]), f"下载 409 不应刷错误日志: {st_b['events']}")

                # 下一次 sync_snapshot 补齐分片 #0，校验 SHA-256 完全一致
                peer_b.sync_snapshot(snap_ready)
                peer_b._wait_inflight(timeout=5.0)
                cached_path, is_cached = peer_b.resolve_media_path(room_id, cid)
                self.assertTrue(is_cached and cached_path is not None)
                self.assertEqual(hashlib.sha256(cached_path.read_bytes()).hexdigest(), expected_sha)

                # 3. 验证 cloudGen 递增后允许以新 X-Clip-Generation 重新上传全部防呆分片
                new_gen = relay.bump_cloud_gen(cid)
                self.assertEqual(new_gen, 2)
                relay.put_requests.clear()
                peer_a.sync_snapshot(relay.snapshot())
                peer_a._wait_inflight(timeout=5.0)
                snap_gen2 = relay.snapshot()
                self.assertTrue(all(snap_gen2["clips"][0]["ready"]), "cloudGen 递增后应重新上传全部通过")
                self.assertTrue(all(gen_hdr == "2" for _, _, gen_hdr in relay.put_requests))

                peer_a.leave_room(room_id)
                peer_b.leave_room(room_id)
        finally:
            server.shutdown()
            server.server_close()

    def test_unfocused_clips_not_downloaded_when_download_focus_elsewhere(self):
        relay = _MiniRelayState(chunk_size=32 * 1024, enforce_focus=True)
        server, base_url = _start_relay_server(relay)
        try:
            with tempfile.TemporaryDirectory() as td:
                td_path = Path(td)
                mp4_1 = td_path / "clip1.mp4"
                mp4_2 = td_path / "clip2.mp4"
                raw_1 = build_minimal_mp4(size_target=70 * 1024, duration_sec=8.0)
                raw_2 = build_minimal_mp4(size_target=80 * 1024, duration_sec=11.0)
                mp4_1.write_bytes(raw_1)
                mp4_2.write_bytes(raw_2)

                peer_a = rrclient.ReviewRoomService(rrc.ReviewRoomCache(td_path / "cache_a", retry_delays=(0.01,)))
                peer_b = rrclient.ReviewRoomService(rrc.ReviewRoomCache(td_path / "cache_b", retry_delays=(0.01,)))
                room_id = "RoomDlFocus00001"
                peer_a.set_session({"server_url": base_url, "room": room_id, "member": "memA", "token": "tokA"})
                peer_b.set_session({"server_url": base_url, "room": room_id, "member": "memB", "token": "tokB"})

                cid1 = peer_a.upload_local_file(mp4_1)["clip"]["id"]
                cid2 = peer_a.upload_local_file(mp4_2)["clip"]["id"]
                peer_a.sync_snapshot(relay.snapshot())
                peer_a._wait_inflight(timeout=5.0)

                # 即使 activeClip 指向 cid2，只要 downloadFocus=cid1 且 parallelDownloads=[]，绝不能偷下 cid2
                relay.active_clip = cid2
                relay.download_focus = cid1
                relay.parallel_downloads = []
                relay.get_requests.clear()

                peer_b.sync_snapshot(relay.snapshot())
                peer_b._wait_inflight(timeout=5.0)
                requested_cids = {cid for cid, _ in relay.get_requests}
                self.assertEqual(requested_cids, {cid1}, f"未获焦片段 {cid2} 不得被提前下载: {relay.get_requests}")
                p1, ok1 = peer_b.resolve_media_path(room_id, cid1)
                self.assertTrue(ok1 and p1 is not None and p1.read_bytes() == raw_1)
                self.assertEqual(peer_b.state_view()["diagnostics"]["deferred_409"]["download"], 0)

                # 切换 downloadFocus 到 cid2 后，才开始下载 cid2 并校验完整性
                relay.download_focus = cid2
                peer_b.sync_snapshot(relay.snapshot())
                peer_b._wait_inflight(timeout=5.0)
                p2, ok2 = peer_b.resolve_media_path(room_id, cid2)
                self.assertTrue(ok2 and p2 is not None)
                self.assertEqual(hashlib.sha256(p2.read_bytes()).hexdigest(), hashlib.sha256(raw_2).hexdigest())

                peer_a.leave_room(room_id)
                peer_b.leave_room(room_id)
        finally:
            server.shutdown()
            server.server_close()

    def test_enqueue_local_upload_async_populates_local_clip_ids_and_upload_jobs(self):
        relay = _MiniRelayState(chunk_size=32 * 1024, enforce_focus=True)
        relay.upload_focus = ""
        relay.parallel_uploads = []
        server, base_url = _start_relay_server(relay)
        try:
            with tempfile.TemporaryDirectory() as td:
                td_path = Path(td)
                src_mp4 = td_path / "async_upload.mp4"
                raw_mp4 = build_minimal_mp4(size_target=90 * 1024)
                src_mp4.write_bytes(raw_mp4)

                peer = rrclient.ReviewRoomService(rrc.ReviewRoomCache(td_path / "cache", retry_delays=(0.01,)))
                peer.set_session({"server_url": base_url, "room": "RoomAsyncUp00001", "member": "memA", "token": "tokA"})

                # 模拟耗时哈希：验证 enqueue_local_upload 立即返回 hashing 任务且不阻塞主线程
                gate = threading.Event()
                real_fp = rrclient.compute_fingerprint

                def slow_fp(path, *args, **kwargs):
                    gate.wait(timeout=3.0)
                    return real_fp(path, *args, **kwargs)

                with patch("review_room_client.compute_fingerprint", side_effect=slow_fp):
                    t0 = time.perf_counter()
                    queued = peer.enqueue_local_upload(src_mp4)
                    elapsed = time.perf_counter() - t0
                    self.assertLess(elapsed, 0.5)
                    self.assertEqual(queued["stage"], "hashing")
                    st_pending = peer.state_view()
                    self.assertTrue(any(j["id"] == queued["id"] and j["stage"] == "hashing" for j in st_pending["upload_jobs"]))
                    gate.set()
                    peer._wait_inflight(timeout=5.0)

                st_done = peer.state_view()
                self.assertEqual(len(st_done["local_clip_ids"]), 1)
                cid = st_done["local_clip_ids"][0]
                matched = [j for j in st_done["upload_jobs"] if j["id"] == queued["id"]]
                self.assertEqual(len(matched), 1)
                self.assertEqual(matched[0]["clip_id"], cid)
                self.assertEqual(matched[0]["stage"], "uploading")
                # 异步登记完成后仍未获 uploadFocus，不应抢跑 PUT
                self.assertEqual(relay.put_requests, [])

                # 获焦上传完成后 upload_jobs 进入 done
                relay.upload_focus = cid
                peer.sync_snapshot(relay.snapshot())
                peer._wait_inflight(timeout=5.0)
                peer.sync_snapshot(relay.snapshot())
                st_finished = peer.state_view()
                matched_done = [j for j in st_finished["upload_jobs"] if j["id"] == queued["id"]]
                self.assertEqual(matched_done[0]["stage"], "done")
                peer.leave_room("RoomAsyncUp00001")
        finally:
            server.shutdown()
            server.server_close()

    def test_stale_snapshot_preserves_pending_local_clip_until_seen_then_deletes(self):
        relay = _MiniRelayState(chunk_size=32 * 1024, enforce_focus=True)
        server, base_url = _start_relay_server(relay)
        try:
            with tempfile.TemporaryDirectory() as td:
                td_path = Path(td)
                src_mp4 = td_path / "stale_snap.mp4"
                src_mp4.write_bytes(build_minimal_mp4(size_target=72 * 1024))
                peer = rrclient.ReviewRoomService(rrc.ReviewRoomCache(td_path / "cache", retry_delays=(0.01,)))
                peer.set_session({"server_url": base_url, "room": "RoomStaleSnap1", "member": "memA", "token": "tokA"})

                res = peer.upload_local_file(src_mp4)
                cid = res["clip"]["id"]
                self.assertIn(cid, peer._local_files)
                self.assertIn(cid, peer._pending_local_clips)

                # 刚登记后收到尚未包含 cid 的旧快照，不得误删本地文件映射
                peer.sync_snapshot({"clips": [], "activeClip": ""})
                self.assertIn(cid, peer._local_files)
                resolved, is_cached = peer.resolve_media_path("RoomStaleSnap1", cid)
                self.assertEqual(resolved, src_mp4.resolve())
                self.assertFalse(is_cached)

                # 一旦新快照里出现过 cid，宽限标记清除；后续再从快照消失才视为真删除
                peer.sync_snapshot(relay.snapshot())
                peer._wait_inflight(timeout=5.0)
                self.assertNotIn(cid, peer._pending_local_clips)
                self.assertIn(cid, peer._local_files)

                peer.sync_snapshot({"clips": [], "activeClip": ""})
                self.assertNotIn(cid, peer._local_files)

                # 若新登记片段超过 15s 宽限期仍未出现在快照中，也应清理
                res2 = peer.upload_local_file(src_mp4)
                cid2 = res2["clip"]["id"]
                peer._pending_local_clips[cid2] = time.monotonic() - 20.0
                peer.sync_snapshot({"clips": [], "activeClip": ""})
                self.assertNotIn(cid2, peer._local_files)

                peer.leave_room("RoomStaleSnap1")
        finally:
            server.shutdown()
            server.server_close()


class TestReviewRoomWsBridge(unittest.TestCase):
    def test_ws_bridge_ticket_security_and_bidirectional_relay(self):
        import base64
        import socket

        # RFC 6455 Section 1.3 canonical test vector — catches any WS_GUID typo
        self.assertEqual(
            rrws._ws_accept_value("dGhlIHNhbXBsZSBub25jZQ=="),
            "s3pPLMBiTxaQ9kYGzzhZRbK+xOo=",
        )

        received_by_upstream: list[str] = []
        upstream_paths: list[str] = []

        srv_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv_sock.bind(("127.0.0.1", 0))
        srv_sock.listen(4)
        upstream_port = srv_sock.getsockname()[1]
        stop_event = threading.Event()

        def _upstream_loop():
            srv_sock.settimeout(0.2)
            while not stop_event.is_set():
                try:
                    conn, _ = srv_sock.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                try:
                    reader = rrws._SockReader(conn)
                    req_head = reader.read_until(b"\r\n\r\n")
                    req_line, headers = rrws._parse_http_headers(req_head)
                    upstream_paths.append(req_line.split(" ")[1])
                    accept = rrws._ws_accept_value(headers["sec-websocket-key"])
                    conn.sendall(
                        f"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: {accept}\r\n\r\n".encode("ascii")
                    )
                    fin, op, payload = rrws._read_ws_frame(reader)
                    if op == 0x1:
                        text = payload.decode("utf-8")
                        received_by_upstream.append(text)
                        conn.sendall(rrws._encode_ws_frame(True, 0x1, f"echo:{text}".encode("utf-8"), mask=False))
                except OSError:
                    pass
                finally:
                    rrws._close_sock(conn)

        t_up = threading.Thread(target=_upstream_loop, daemon=True)
        t_up.start()
        bridge = rrws.ReviewRoomWsBridge()
        try:
            # 1. 无效票据必须被拒绝（403）
            with socket.create_connection(("127.0.0.1", bridge.port), timeout=5.0) as bad_cli:
                ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
                bad_cli.sendall(
                    f"GET /?ticket=invalid_ticket HTTP/1.1\r\nHost: 127.0.0.1:{bridge.port}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: {ws_key}\r\nSec-WebSocket-Version: 13\r\n\r\n".encode("ascii")
                )
                bad_resp = bad_cli.recv(1024).decode("iso-8859-1")
                self.assertIn("403 Forbidden", bad_resp)

            # 2. 有效一次性票据可完成握手与双向帧转发
            ticket = bridge.issue_ticket(f"http://127.0.0.1:{upstream_port}/review", "RoomWsBridge01")
            with socket.create_connection(("127.0.0.1", bridge.port), timeout=5.0) as cli:
                ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
                cli.sendall(
                    f"GET /?ticket={ticket} HTTP/1.1\r\nHost: 127.0.0.1:{bridge.port}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: {ws_key}\r\nSec-WebSocket-Version: 13\r\n\r\n".encode("ascii")
                )
                cli_reader = rrws._SockReader(cli)
                resp_head = cli_reader.read_until(b"\r\n\r\n").decode("iso-8859-1")
                self.assertIn("101 Switching Protocols", resp_head)
                cli.sendall(rrws._encode_ws_frame(True, 0x1, b'{"type":"ping"}', mask=True))
                _, op, echo_payload = rrws._read_ws_frame(cli_reader)
                self.assertEqual(op, 0x1)
                self.assertEqual(echo_payload.decode("utf-8"), 'echo:{"type":"ping"}')

            self.assertEqual(upstream_paths, ["/review/api/rooms/RoomWsBridge01/socket"])
            self.assertEqual(received_by_upstream, ['{"type":"ping"}'])

            # 3. 同一票据不能重复使用（403）
            with socket.create_connection(("127.0.0.1", bridge.port), timeout=5.0) as reuse_cli:
                ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
                reuse_cli.sendall(
                    f"GET /?ticket={ticket} HTTP/1.1\r\nHost: 127.0.0.1:{bridge.port}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: {ws_key}\r\nSec-WebSocket-Version: 13\r\n\r\n".encode("ascii")
                )
                reuse_resp = reuse_cli.recv(1024).decode("iso-8859-1")
                self.assertIn("403 Forbidden", reuse_resp)
        finally:
            stop_event.set()
            bridge.close()
            try:
                srv_sock.close()
            except OSError:
                pass
            t_up.join(timeout=2.0)


class TestReviewRoomMemoryMetrics(unittest.TestCase):
    """M3 内存指标：只统计 Evo 自己的进程树，Proc.memory 本身就是 MB。"""

    def setUp(self):
        try:
            import panel_review_room
        except (ImportError, OSError, AttributeError) as exc:  # 非 Windows 没有 ctypes.WinDLL，或缺 Flask
            self.skipTest(f"当前环境无法导入 panel_review_room（需 Windows + Flask）：{exc}")
        self.prr = panel_review_room

    @staticmethod
    def _proc(pid, parent, name, created, memory):
        import process_info
        return process_info.Proc(pid, parent, name, created, 0.0, memory)

    def _snapshot(self):
        P = self._proc
        procs = [
            P(100, 1, "evo.exe", 1000, 80.0),                      # 托盘 / 面板（本进程）
            P(200, 100, "evo.exe", 2000, 40.0),                    # 窗口
            P(300, 200, "msedgewebview2.exe", 3000, 120.0),        # Evo 自己的 WebView2
            P(400, 100, "ffmpeg.exe", 2500, 20.0),                 # Evo 的 ffmpeg
            P(500, 1, "explorer.exe", 900, 50.0),
            P(501, 500, "ms-teams.exe", 1100, 60.0),
            P(502, 501, "msedgewebview2.exe", 1200, 300.0),        # Teams 的 WebView2（外人）
            P(600, 9999, "msedgewebview2.exe", 1300, 200.0),       # Office / 小组件的孤儿 WebView2（外人）
        ]
        return {p.pid: p for p in procs}

    def test_only_evo_process_tree_is_counted(self):
        with patch.object(self.prr.process_info, "snapshot", return_value=self._snapshot()), \
                patch.object(self.prr.os, "getpid", return_value=100):
            m = self.prr._collect_memory_metrics()
        self.assertEqual(m["source"], "process_info")
        self.assertEqual(m["webview2_procs"], 1)
        self.assertEqual(m["webview2_mb"], 120.0)  # 不含 Teams 300 与孤儿 200
        self.assertEqual(m["evo_mb"], 140.0)       # 80 + 40 + 20，Proc.memory 已是 MB 不再除 1024*1024
        self.assertGreater(m["evo_mb"], 0)
        self.assertEqual(m["total_mb"], round(m["evo_mb"] + m["webview2_mb"], 1))
        self.assertEqual(m["total_mb"], 260.0)

    def test_psutil_fallback_is_restricted_to_own_children(self):
        import types

        class _Err(Exception):
            pass

        def _fake_proc(name, mb):
            return types.SimpleNamespace(
                name=lambda: name,
                memory_info=lambda: types.SimpleNamespace(rss=int(mb * 1024 * 1024)),
            )

        me = types.SimpleNamespace(
            memory_info=lambda: types.SimpleNamespace(rss=50 * 1024 * 1024),
            children=lambda recursive=True: [_fake_proc("msedgewebview2.exe", 30), _fake_proc("ffmpeg.exe", 10)],
        )

        def _scan_all(*a, **k):
            raise AssertionError("psutil.process_iter 会扫到无关进程，不应被调用")

        fake_psutil = types.SimpleNamespace(Process=lambda pid: me, process_iter=_scan_all, Error=_Err)
        with patch.object(self.prr.process_info, "snapshot", return_value={}), \
                patch.dict(sys.modules, {"psutil": fake_psutil}):
            m = self.prr._collect_memory_metrics()
        self.assertEqual(m["source"], "psutil")
        self.assertEqual(m["webview2_procs"], 1)
        self.assertEqual(m["webview2_mb"], 30.0)
        self.assertEqual(m["evo_mb"], 60.0)
        self.assertEqual(m["total_mb"], 90.0)


class TestReviewRoomGameForeground(unittest.TestCase):
    def setUp(self):
        try:
            import panel_review_room
        except (ImportError, OSError, AttributeError) as exc:
            self.skipTest(f"当前环境无法导入 panel_review_room（需 Windows + Flask）：{exc}")
        self.prr = panel_review_room
        self.prr._foreground_names.clear()
        import types
        self._fake_game_detect = types.SimpleNamespace(GAME_PROCESSES={"r5apex.exe", "r5apex_dx12.exe"})

    def _procs(self):
        import process_info
        return {
            10: process_info.Proc(10, 1, "r5apex_dx12.exe", 1, 0.0, 4000.0),
            20: process_info.Proc(20, 1, "discord.exe", 1, 0.0, 300.0),
        }

    def _check(self, pid):
        with patch.object(self.prr.sys, "platform", "win32"), \
                patch.dict(sys.modules, {"game_detect": self._fake_game_detect}), \
                patch.object(self.prr, "_foreground_pid", return_value=pid), \
                patch.object(self.prr.process_info, "snapshot", return_value=self._procs()):
            return self.prr._is_game_foreground()

    def test_game_in_foreground_true_other_app_false(self):
        self.assertTrue(self._check(10))
        self._prr_reset()
        self.assertFalse(self._check(20))   # 二号屏上的 Discord 在前台：不算游戏前台
        self._prr_reset()
        self.assertFalse(self._check(0))    # 取不到前台窗口

    def _prr_reset(self):
        self.prr._foreground_names.clear()

    def test_non_windows_is_always_false(self):
        with patch.object(self.prr.sys, "platform", "linux"), \
                patch.object(self.prr, "_foreground_pid", side_effect=AssertionError("非 Windows 不应查询前台")):
            self.assertFalse(self.prr._is_game_foreground())


class TestReviewRoomFlaskRoutes(unittest.TestCase):
    def test_flask_range_streaming_and_private_update_guard(self):
        try:
            import flask  # noqa: F401
        except ImportError:
            self.skipTest("当前 Python 环境未安装 Flask，跳过路由与 Range 集成测试")

        with tempfile.TemporaryDirectory() as td:
            os.environ["EVO_REVIEW_CACHE_DIR"] = str(Path(td) / ".apex-review-cache")
            try:
                import panel_app
                import panel_review_room

                panel_review_room._service = None
                client = panel_app.app.test_client()
                tok = panel_app.app.config["TOKEN"]

                # 1. 页面可正常渲染且私房模式关闭官方更新提示
                resp = client.get("/review-room", base_url="http://127.0.0.1:5000")
                self.assertEqual(resp.status_code, 200)
                self.assertIn("多人复盘房", resp.get_data(as_text=True))

                # 2. 未带 CSRF token 的 POST 被拒绝
                bad = client.post("/review-room/api/config", data={"server_url": "https://example.com"},
                                  base_url="http://127.0.0.1:5000")
                self.assertEqual(bad.status_code, 403)

                # 3. 写入完整缓存片段并验证 HTTP 206 Range 播放与 X-Evo-Range-Ms
                svc = panel_review_room.get_service()
                mp4_bytes = build_minimal_mp4(size_target=65536)
                svc.cache.write_chunk("RoomFlaskTest001", "clipRange", name="range.mp4",
                                      size=len(mp4_bytes), chunk_size=len(mp4_bytes), index=0, data=mp4_bytes)
                r206 = client.get(
                    f"/review-room/media/RoomFlaskTest001/clipRange?t={tok}",
                    headers={"Range": "bytes=0-1023"},
                    base_url="http://127.0.0.1:5000",
                )
                self.assertEqual(r206.status_code, 206)
                self.assertEqual(len(r206.data), 1024)
                self.assertEqual(r206.data, mp4_bytes[:1024])
                self.assertIn("X-Evo-Range-Ms", r206.headers)
                r206.close()

                # 4. 验证读流结束后读计数已归零，且普通（非 force）一键清缓存即可释放全部空间
                self.assertFalse(svc.cache._is_reading("RoomFlaskTest001", "clipRange"))
                clr = client.post("/review-room/api/cache/clear", data={"token": tok},
                                  base_url="http://127.0.0.1:5000")
                self.assertEqual(clr.status_code, 200)
                body = clr.get_json()
                self.assertEqual(body["cleared"]["errors"], [], msg=str(body))
                self.assertEqual(body["cache"]["total_bytes"], 0, msg=str(body))

                # 4b. 验证 HEAD 与 304 条件请求不会泄漏读计数
                svc.cache.write_chunk("RoomFlaskTest001", "clipHead304", name="h304.mp4",
                                      size=len(mp4_bytes), chunk_size=len(mp4_bytes), index=0, data=mp4_bytes)
                r_head = client.head(
                    f"/review-room/media/RoomFlaskTest001/clipHead304?t={tok}",
                    base_url="http://127.0.0.1:5000",
                )
                self.assertEqual(r_head.status_code, 200)
                etag = r_head.headers.get("ETag")
                last_mod = r_head.headers.get("Last-Modified")
                r_head.close()
                self.assertFalse(svc.cache._is_reading("RoomFlaskTest001", "clipHead304"))

                cond_headers = {}
                if etag:
                    cond_headers["If-None-Match"] = etag
                if last_mod:
                    cond_headers["If-Modified-Since"] = last_mod
                self.assertTrue(cond_headers, "send_file must provide ETag or Last-Modified for 304 check")
                r_304 = client.get(
                    f"/review-room/media/RoomFlaskTest001/clipHead304?t={tok}",
                    headers=cond_headers,
                    base_url="http://127.0.0.1:5000",
                )
                self.assertEqual(r_304.status_code, 304)
                r_304.close()
                self.assertFalse(svc.cache._is_reading("RoomFlaskTest001", "clipHead304"))
                clr2 = client.post("/review-room/api/cache/clear", data={"token": tok},
                                   base_url="http://127.0.0.1:5000")
                self.assertEqual(clr2.status_code, 200)
                self.assertEqual(clr2.get_json()["cache"]["total_bytes"], 0)

                # 5. 私房分支下官方检查更新与一键更新安全短路
                chk = client.post("/update/check", data={"token": tok}, base_url="http://127.0.0.1:5000")
                self.assertEqual(chk.status_code, 302)
                dl = client.post("/update/download", data={"token": tok}, base_url="http://127.0.0.1:5000")
                self.assertEqual(dl.status_code, 302)

                # 6. 验证 POST /review-room/api/pick-upload 默认非阻塞入队与 sync=1 同步登记
                relay = _MiniRelayState(chunk_size=32 * 1024, enforce_focus=True)
                server, base_url = _start_relay_server(relay)
                try:
                    mp4_async = Path(td) / "pick_async.mp4"
                    mp4_sync = Path(td) / "pick_sync.mp4"
                    mp4_async.write_bytes(build_minimal_mp4(size_target=72 * 1024))
                    mp4_sync.write_bytes(build_minimal_mp4(size_target=72 * 1024))
                    svc.set_session({
                        "server_url": base_url,
                        "room": "RoomPickUpload01",
                        "member": "memPick",
                        "token": "tokPick",
                    })
                    r_async = client.post(
                        "/review-room/api/pick-upload",
                        data={"token": tok, "path": str(mp4_async)},
                        base_url="http://127.0.0.1:5000",
                    )
                    self.assertEqual(r_async.status_code, 200)
                    async_body = r_async.get_json()
                    self.assertTrue(async_body["ok"])
                    self.assertEqual(len(async_body["queued"]), 1)
                    self.assertEqual(async_body["results"], [])
                    self.assertTrue(any(j["id"] == async_body["queued"][0]["id"] for j in async_body["upload_jobs"]))
                    svc._wait_inflight(timeout=5.0)
                    self.assertEqual(len(svc.state_view()["local_clip_ids"]), 1)

                    r_sync = client.post(
                        "/review-room/api/pick-upload",
                        data={"token": tok, "path": str(mp4_sync), "sync": "1"},
                        base_url="http://127.0.0.1:5000",
                    )
                    self.assertEqual(r_sync.status_code, 200)
                    sync_body = r_sync.get_json()
                    self.assertTrue(sync_body["ok"])
                    self.assertEqual(sync_body["queued"], [])
                    self.assertEqual(len(sync_body["results"]), 1)
                    self.assertEqual(len(sync_body["local_clip_ids"]), 2)
                    svc.leave_room("RoomPickUpload01")
                finally:
                    server.shutdown()
                    server.server_close()
            finally:
                os.environ.pop("EVO_REVIEW_CACHE_DIR", None)


    def test_metrics_and_state_expose_real_memory_and_game_foreground(self):
        try:
            import flask  # noqa: F401
        except ImportError:
            self.skipTest("当前 Python 环境未安装 Flask，跳过路由集成测试")
        if sys.platform != "win32":
            self.skipTest("真实进程内存采样仅在 Windows（process_info / psutil）上验证")

        with tempfile.TemporaryDirectory() as td:
            os.environ["EVO_REVIEW_CACHE_DIR"] = str(Path(td) / ".apex-review-cache")
            try:
                import panel_app
                import panel_review_room

                panel_review_room._service = None
                client = panel_app.app.test_client()
                tok = panel_app.app.config["TOKEN"]
                metrics = client.get(f"/review-room/api/metrics?t={tok}", base_url="http://127.0.0.1:5000")
                self.assertEqual(metrics.status_code, 200)
                body = metrics.get_json()
                self.assertGreater(body["memory"]["evo_mb"], 0, msg=str(body["memory"]))
                self.assertEqual(body["memory"]["total_mb"],
                                 round(body["memory"]["evo_mb"] + body["memory"]["webview2_mb"], 1))
                self.assertIsInstance(body["game_foreground"], bool)
                state = client.get(f"/review-room/api/state?t={tok}", base_url="http://127.0.0.1:5000")
                self.assertEqual(state.status_code, 200)
                self.assertIsInstance(state.get_json()["game_foreground"], bool)
            finally:
                os.environ.pop("EVO_REVIEW_CACHE_DIR", None)

    def test_remote_proxy_and_ws_ticket_routes(self):
        try:
            import flask  # noqa: F401
        except ImportError:
            self.skipTest("当前 Python 环境未安装 Flask，跳过路由集成测试")

        seen_requests: list[tuple[str, str, str, str]] = []

        class MockRemoteHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format, *args):  # noqa: A002
                pass

            def do_GET(self):
                seen_requests.append(("GET", self.path, self.headers.get("Authorization", ""), ""))
                raw = json.dumps({"maxClips": 12, "createKeyRequired": False}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length).decode("utf-8") if length else ""
                seen_requests.append(("POST", self.path, self.headers.get("Authorization", ""), body))
                raw = json.dumps({"room": "RoomProxy001", "member": "mem1", "token": "tok1"}).encode("utf-8")
                self.send_response(201)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        remote_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), MockRemoteHandler)
        remote_thread = threading.Thread(target=remote_srv.serve_forever, daemon=True)
        remote_thread.start()
        remote_url = f"http://127.0.0.1:{remote_srv.server_port}/review/"
        try:
            with tempfile.TemporaryDirectory() as td:
                os.environ["EVO_REVIEW_CACHE_DIR"] = str(Path(td) / ".apex-review-cache")
                try:
                    import panel_app
                    import panel_review_room

                    panel_review_room._service = None
                    client = panel_app.app.test_client()
                    tok = panel_app.app.config["TOKEN"]

                    # 1. 白名单拦截非法路径与错误 HTTP 方法
                    bad_path = client.post(
                        "/review-room/api/remote",
                        data={"token": tok, "server_url": remote_url, "path": "/api/rooms/r1/clips", "method": "POST"},
                        base_url="http://127.0.0.1:5000",
                    )
                    self.assertEqual(bad_path.status_code, 400)

                    bad_method = client.post(
                        "/review-room/api/remote",
                        data={"token": tok, "server_url": remote_url, "path": "/api/config", "method": "POST"},
                        base_url="http://127.0.0.1:5000",
                    )
                    self.assertEqual(bad_method.status_code, 400)

                    # 2. 合法 /api/config 与 /api/rooms 转发
                    ok_cfg = client.post(
                        "/review-room/api/remote",
                        data={"token": tok, "server_url": remote_url, "path": "/api/config", "method": "GET"},
                        base_url="http://127.0.0.1:5000",
                    )
                    self.assertEqual(ok_cfg.status_code, 200)
                    self.assertEqual(ok_cfg.get_json()["maxClips"], 12)

                    ok_join = client.post(
                        "/review-room/api/remote",
                        data={
                            "token": tok,
                            "server_url": remote_url,
                            "path": "/api/rooms/RoomProxy001/join",
                            "method": "POST",
                            "auth_token": "secret-join-tok",
                            "body": json.dumps({"name": "Tester"}),
                        },
                        base_url="http://127.0.0.1:5000",
                    )
                    self.assertEqual(ok_join.status_code, 201)
                    self.assertEqual(ok_join.get_json()["room"], "RoomProxy001")
                    self.assertEqual(seen_requests[0][:2], ("GET", "/api/config"))
                    self.assertEqual(seen_requests[1][0], "POST")
                    self.assertEqual(seen_requests[1][1], "/api/rooms/RoomProxy001/join")
                    self.assertEqual(seen_requests[1][2], "Bearer secret-join-tok")

                    # 3. /review-room/api/ws-ticket 返回回环 WS 地址并校验 room_id
                    bad_ws = client.post(
                        "/review-room/api/ws-ticket",
                        data={"token": tok, "server_url": remote_url, "room": "../bad"},
                        base_url="http://127.0.0.1:5000",
                    )
                    self.assertEqual(bad_ws.status_code, 400)

                    ok_ws = client.post(
                        "/review-room/api/ws-ticket",
                        data={"token": tok, "server_url": remote_url, "room": "RoomProxy001"},
                        base_url="http://127.0.0.1:5000",
                    )
                    self.assertEqual(ok_ws.status_code, 200)
                    ws_url = ok_ws.get_json()["ws_url"]
                    self.assertTrue(ws_url.startswith("ws://127.0.0.1:"))
                    self.assertIn("?ticket=", ws_url)
                finally:
                    os.environ.pop("EVO_REVIEW_CACHE_DIR", None)
        finally:
            remote_srv.shutdown()
            remote_srv.server_close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
