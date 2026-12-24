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
    """内存态轻量复盘房中转契约，用于双实例真实 HTTP 上传/下载验证。"""

    def __init__(self, chunk_size: int = 32 * 1024):
        self.chunk_size = chunk_size
        self.lock = threading.Lock()
        self.clips: dict[str, dict] = {}
        self.chunks: dict[tuple[str, int], bytes] = {}
        self.seq = 0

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

    def put_chunk(self, cid: str, index: int, data: bytes) -> bool:
        with self.lock:
            clip = self.clips.get(cid)
            if not clip or index < 0 or index >= len(clip["ready"]):
                return False
            self.chunks[(cid, index)] = data
            clip["ready"][index] = True
            return True

    def get_chunk(self, cid: str, index: int) -> bytes | None:
        with self.lock:
            return self.chunks.get((cid, index))

    def snapshot(self) -> dict:
        with self.lock:
            clips = [dict(c, ready=list(c["ready"])) for c in self.clips.values()]
        focus = clips[0]["id"] if clips else ""
        return {
            "clips": clips,
            "activeClip": focus,
            "uploadFocus": focus,
            "parallelUploads": [c["id"] for c in clips[1:]],
            "downloadFocus": focus,
            "parallelDownloads": [c["id"] for c in clips[1:]],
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
            if not relay.put_chunk(cid, int(idx), data):
                self.send_error(404)
                return
            self.send_response(204)
            self.end_headers()

        def do_GET(self):
            m = chunk_re.match(self.path)
            if not m:
                self.send_error(404)
                return
            _, cid, idx = m.groups()
            data = relay.get_chunk(cid, int(idx))
            if data is None:
                self.send_error(404)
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


class TestReviewRoomTwoPeerTransfer(unittest.TestCase):
    def test_two_instances_real_http_upload_download_and_leave_cleanup(self):
        relay = _MiniRelayState(chunk_size=32 * 1024)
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

                # Peer A 上传真实 MP4（默认关闭 P2P）
                res = peer_a.upload_local_file(src_mp4)
                cid = res["clip"]["id"]
                self.assertFalse(res["clip"]["preferDirect"])

                # 等待 Peer A 分片全部上传到中转服务
                deadline = time.time() + 10.0
                while time.time() < deadline:
                    snap = relay.snapshot()
                    if snap["clips"] and all(snap["clips"][0]["ready"]):
                        break
                    time.sleep(0.05)
                snap = relay.snapshot()
                self.assertTrue(all(snap["clips"][0]["ready"]), "Peer A 分片未在超时前上传完毕")

                # Peer B 同步房间快照并下载到本地盘缓存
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

                # 5. 私房分支下官方检查更新与一键更新安全短路
                chk = client.post("/update/check", data={"token": tok}, base_url="http://127.0.0.1:5000")
                self.assertEqual(chk.status_code, 302)
                dl = client.post("/update/download", data={"token": tok}, base_url="http://127.0.0.1:5000")
                self.assertEqual(dl.status_code, 302)
            finally:
                os.environ.pop("EVO_REVIEW_CACHE_DIR", None)


if __name__ == "__main__":
    unittest.main(verbosity=2)
