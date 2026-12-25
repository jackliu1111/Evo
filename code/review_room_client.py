"""复盘房后台传输引擎（纯标准库，跑在 Evo 托盘/面板 Python 进程中）。

核心职责：
1. 维护当前复盘房会话，窗口关闭或切换 Evo 页面时后台传输不中断
2. 计算与复盘房服务端完全一致的 4 MiB 分片 SHA-256 指纹并探测视频元数据
3. 默认关闭 P2P（preferDirect=False），多线程直接通过服务器分片接口上传本地文件
4. 依据房间快照调度后台分片下载，写入录像盘的 ReviewRoomCache（彻底告别 C 盘 OPFS）
5. 退房时先停齐在途传输并等待文件句柄关闭，再彻底清空当前房间缓存
"""

from __future__ import annotations

import concurrent.futures
import hashlib
import json
import logging
import re
import struct
import subprocess
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlparse

from review_room_cache import ALLOWED_MEDIA_EXTS, ReviewRoomCache, sanitize_id

log = logging.getLogger("evo.review_room")

FINGERPRINT_CHUNK_BYTES = 4 * 1024 * 1024
MAX_CLIP_BYTES = 2_000_000_000
MAX_DOWNLOAD_WORKERS = 3
MAX_UPLOAD_WORKERS = 3
HTTP_TIMEOUT_SECONDS = 30
CHUNK_TIMEOUT_SECONDS = 120
MAX_CHUNK_RETRIES = 4
LOG_RING_LIMIT = 80
# 登记片段时允许调用方附带的可选字段（自动剪辑区间 / 录像时刻）；其余字段一律丢弃，避免覆盖视频元数据
_UPLOAD_EXTRA_META_KEYS = frozenset({"autoCut", "recordingTime"})


def normalize_server_url(raw: str) -> str:
    """规范化远端复盘房基地址（只保留 scheme://host[:port]，拒绝不安全协议）。"""
    text = str(raw or "").strip()
    if not text:
        return ""
    if "://" not in text:
        text = "https://" + text
    parsed = urlparse(text)
    if parsed.scheme not in ("https", "http"):
        raise ValueError("复盘房地址只支持 http 或 https")
    if not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("复盘房地址格式无效")
    if parsed.scheme == "http" and parsed.hostname not in ("127.0.0.1", "localhost", "::1"):
        raise ValueError("非本机复盘房地址必须使用 https")
    netloc = parsed.hostname
    if ":" in netloc and not netloc.startswith("["):
        netloc = f"[{netloc}]"
    if parsed.port:
        netloc = f"{netloc}:{parsed.port}"
    return f"{parsed.scheme}://{netloc}"


def compute_fingerprint(path: Path | str, chunk_size: int = FINGERPRINT_CHUNK_BYTES,
                        cancel: threading.Event | None = None) -> str:
    """与前端 file-fingerprint.mjs 完全一致：按 4 MiB 分片计算 SHA-256，再对摘要拼接做 SHA-256。"""
    fpath = Path(path)
    digests = bytearray()
    with open(fpath, "rb") as fp:
        while True:
            if cancel is not None and cancel.is_set():
                raise RuntimeError("指纹校验已取消")
            buf = fp.read(chunk_size)
            if not buf:
                break
            digests.extend(hashlib.sha256(buf).digest())
    return hashlib.sha256(bytes(digests)).hexdigest()


def _iter_mp4_boxes(fp, start: int, end: int):
    pos = start
    while pos + 8 <= end:
        fp.seek(pos)
        header = fp.read(16)
        if len(header) < 8:
            return
        size = struct.unpack(">I", header[:4])[0]
        box_type = header[4:8]
        hdr_len = 8
        if size == 1:
            if len(header) < 16:
                return
            size = struct.unpack(">Q", header[8:16])[0]
            hdr_len = 16
        elif size == 0:
            size = end - pos
        if size < hdr_len or pos + size > end:
            return
        yield box_type, pos + hdr_len, pos + size
        pos += size


def _probe_mp4_header(path: Path) -> dict | None:
    """纯 Python 解析 MP4 moov 元数据（时长、宽、高、帧率），零外部进程开销。"""
    try:
        file_size = path.stat().st_size
    except OSError:
        return None
    if file_size < 16:
        return None
    duration = 0.0
    width = 0
    height = 0
    frame_rate = 0.0
    try:
        with open(path, "rb") as fp:
            moov = None
            for btype, bstart, bend in _iter_mp4_boxes(fp, 0, file_size):
                if btype == b"moov":
                    moov = (bstart, bend)
                    break
            if moov is None:
                return None
            for btype, bstart, bend in _iter_mp4_boxes(fp, *moov):
                if btype == b"mvhd" and bend - bstart >= 24:
                    fp.seek(bstart)
                    ver = fp.read(1)[0]
                    if ver == 0:
                        data = fp.read(19)
                        if len(data) == 19:
                            scale, dur = struct.unpack(">II", data[11:19])
                            if scale > 0 and dur > 0:
                                duration = dur / scale
                    elif ver == 1:
                        data = fp.read(31)
                        if len(data) == 31:
                            scale, dur = struct.unpack(">IQ", data[19:31])
                            if scale > 0 and dur > 0:
                                duration = dur / scale
                elif btype == b"trak":
                    tk_w = tk_h = 0
                    is_video = False
                    md_scale = 0
                    stts_box = None
                    for ttype, tstart, tend in _iter_mp4_boxes(fp, bstart, bend):
                        if ttype == b"tkhd" and tend - tstart >= 84:
                            fp.seek(tstart)
                            ver = fp.read(1)[0]
                            off = 84 if ver == 1 else 72
                            if tstart + 4 + off + 8 <= tend:
                                fp.seek(tstart + 4 + off)
                                raw_w, raw_h = struct.unpack(">II", fp.read(8))
                                tk_w = int(round(raw_w / 65536.0))
                                tk_h = int(round(raw_h / 65536.0))
                        elif ttype == b"mdia":
                            for mtype, mstart, mend in _iter_mp4_boxes(fp, tstart, tend):
                                if mtype == b"hdlr" and mend - mstart >= 12:
                                    fp.seek(mstart + 8)
                                    if fp.read(4) == b"vide":
                                        is_video = True
                                elif mtype == b"mdhd" and mend - mstart >= 24:
                                    fp.seek(mstart)
                                    ver = fp.read(1)[0]
                                    off = 20 if ver == 1 else 12
                                    if mstart + off + 4 <= mend:
                                        fp.seek(mstart + off)
                                        md_scale = struct.unpack(">I", fp.read(4))[0]
                                elif mtype == b"minf":
                                    for itype, istart, iend in _iter_mp4_boxes(fp, mstart, mend):
                                        if itype == b"stbl":
                                            for stype, sstart, send in _iter_mp4_boxes(fp, istart, iend):
                                                if stype == b"stts" and send - sstart >= 16 and send - sstart <= 1024 * 1024:
                                                    stts_box = (sstart, send)
                    if is_video and tk_w > 0 and tk_h > 0:
                        width, height = tk_w, tk_h
                        if md_scale > 0 and stts_box is not None:
                            fp.seek(stts_box[0])
                            raw_stts = fp.read(stts_box[1] - stts_box[0])
                            if len(raw_stts) >= 16 and raw_stts[0] == 0:
                                count = struct.unpack(">I", raw_stts[4:8])[0]
                                if 8 + count * 8 <= len(raw_stts):
                                    frames = ticks = 0
                                    for i in range(count):
                                        cnt, delta = struct.unpack(">II", raw_stts[8 + i * 8:16 + i * 8])
                                        if cnt <= 0 or delta <= 0:
                                            frames = ticks = 0
                                            break
                                        frames += cnt
                                        ticks += cnt * delta
                                    if ticks > 0:
                                        fps = md_scale * frames / ticks
                                        if 1.0 <= fps <= 1000.0:
                                            frame_rate = round(fps, 3)
                        break
    except OSError:
        return None
    if duration > 0 and width > 0 and height > 0:
        out = {
            "name": path.name,
            "size": file_size,
            "duration": round(duration, 3),
            "width": width,
            "height": height,
        }
        if frame_rate:
            out["frameRate"] = frame_rate
        return out
    return None


_FFMPEG_DUR_RE = re.compile(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)")
_FFMPEG_VID_RE = re.compile(r"Video:.*?,\s*(\d{2,5})x(\d{2,5})(?:[^,\n]*?,\s*(\d+(?:\.\d+)?)\s*fps)?")


def _probe_via_ffmpeg(path: Path, ffmpeg_path: str | Path) -> dict | None:
    try:
        proc = subprocess.run(
            [str(ffmpeg_path), "-hide_banner", "-i", str(path)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    stderr = proc.stderr or ""
    dm = _FFMPEG_DUR_RE.search(stderr)
    vm = _FFMPEG_VID_RE.search(stderr)
    if not dm or not vm:
        return None
    h, m, s = int(dm.group(1)), int(dm.group(2)), float(dm.group(3))
    duration = h * 3600 + m * 60 + s
    width, height = int(vm.group(1)), int(vm.group(2))
    if duration <= 0 or width <= 0 or height <= 0:
        return None
    out = {
        "name": path.name,
        "size": path.stat().st_size,
        "duration": round(duration, 3),
        "width": width,
        "height": height,
    }
    if vm.group(3):
        fps = float(vm.group(3))
        if 1.0 <= fps <= 1000.0:
            out["frameRate"] = round(fps, 3)
    return out


def probe_video_metadata(path: Path | str, ffmpeg_path: str | Path | None = None) -> dict:
    fpath = Path(path)
    if not fpath.is_file():
        raise ValueError("视频文件不存在")
    if fpath.suffix.lower() not in ALLOWED_MEDIA_EXTS:
        raise ValueError("仅支持 .mp4、.webm 和 .mkv 视频文件")
    size = fpath.stat().st_size
    if size <= 0:
        raise ValueError("视频文件为空")
    if size > MAX_CLIP_BYTES:
        raise ValueError("单个复盘片段不能超过 2 GB")
    if fpath.suffix.lower() == ".mp4":
        parsed = _probe_mp4_header(fpath)
        if parsed is not None:
            return parsed
    if ffmpeg_path:
        parsed = _probe_via_ffmpeg(fpath, ffmpeg_path)
        if parsed is not None:
            return parsed
    raise ValueError("无法读取视频元数据（请确认文件完整且为标准 MP4/MKV/WebM）")


def _http_json(url: str, *, method: str = "GET", headers: dict | None = None,
               body: dict | None = None, timeout: float = HTTP_TIMEOUT_SECONDS) -> tuple[int, dict | None]:
    raw = None
    req_headers = {"Accept": "application/json", **(headers or {})}
    if body is not None:
        raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
        req_headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=raw, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = resp.read()
            data = json.loads(payload.decode("utf-8")) if payload else None
            return resp.status, data
    except urllib.error.HTTPError as exc:
        payload = exc.read()
        data = None
        try:
            data = json.loads(payload.decode("utf-8")) if payload else None
        except (ValueError, UnicodeDecodeError):
            pass
        msg = (data or {}).get("error") if isinstance(data, dict) else None
        err = RuntimeError(msg or f"请求失败 ({exc.code})")
        err.status = exc.code  # type: ignore[attr-defined]
        raise err from exc


class ReviewRoomService:
    """管理当前复盘房会话、本地源文件映射、后台上传/下载队列与缓存清理。"""

    def __init__(self, cache: ReviewRoomCache, ffmpeg_finder=None):
        self.cache = cache
        self._ffmpeg_finder = ffmpeg_finder
        self._lock = threading.RLock()
        self._session: dict | None = None
        self._cancel = threading.Event()
        self._local_files: dict[str, Path] = {}
        self._clips_by_id: dict[str, dict] = {}
        self._pending_local_clips: dict[str, float] = {}
        self._active_clip: str = ""
        self._upload_jobs: dict[str, dict] = {}
        self._download_state: dict[str, dict] = {}
        self._inflight_downloads: set[tuple[str, str, int]] = set()
        self._inflight_uploads: set[tuple[str, str, int, int]] = set()
        self._uploaded_chunks: dict[tuple[str, int], set[int]] = {}
        self._deferred_409: dict[str, int] = {"upload": 0, "download": 0}
        self._job_seq = 0
        self._events: list[dict] = []
        self._dl_pool = concurrent.futures.ThreadPoolExecutor(max_workers=MAX_DOWNLOAD_WORKERS, thread_name_prefix="rr-dl")
        self._ul_pool = concurrent.futures.ThreadPoolExecutor(max_workers=MAX_UPLOAD_WORKERS, thread_name_prefix="rr-ul")
        self._reg_pool = concurrent.futures.ThreadPoolExecutor(max_workers=2, thread_name_prefix="rr-reg")
        self._active_futures: set[concurrent.futures.Future] = set()

    def _note(self, level: str, message: str) -> None:
        entry = {"ts": round(time.time(), 3), "level": level, "message": str(message)}
        with self._lock:
            self._events.append(entry)
            if len(self._events) > LOG_RING_LIMIT:
                self._events = self._events[-LOG_RING_LIMIT:]
        if level == "error":
            log.warning("复盘房：%s", message)
        else:
            log.info("复盘房：%s", message)

    def set_session(self, info: dict) -> dict:
        server_url = normalize_server_url(info.get("server_url", ""))
        if not server_url:
            raise ValueError("缺少复盘房服务地址")
        room_id = sanitize_id(info.get("room", ""), "room")
        member_id = sanitize_id(info.get("member", ""), "member")
        token = str(info.get("token") or "").strip()
        if not token:
            raise ValueError("缺少房间会话令牌")
        old_room = None
        with self._lock:
            if self._session and self._session["room"] != room_id:
                old_room = self._session["room"]
                self._cancel.set()
            same_session = (
                self._session is not None
                and self._session["room"] == room_id
                and self._session["member"] == member_id
                and self._session["server_url"] == server_url
            )
            if not same_session:
                self._cancel = threading.Event()
                self._local_files.clear()
                self._clips_by_id.clear()
                self._pending_local_clips.clear()
                self._active_clip = ""
                self._upload_jobs.clear()
                self._download_state.clear()
                self._inflight_downloads.clear()
                self._inflight_uploads.clear()
                self._uploaded_chunks.clear()
                self._deferred_409 = {"upload": 0, "download": 0}
            self._session = {
                "server_url": server_url,
                "room": room_id,
                "member": member_id,
                "token": token,
                "pass": str(info.get("pass") or ""),
                "name": str(info.get("name") or ""),
                "invite": str(info.get("invite") or ""),
                "joined_at": time.time(),
            }
        if old_room:
            self._wait_inflight(timeout=4.0)
            self.cache.clear_room(old_room, wait_readers_timeout=1.5)
        self.cache.prune_orphans(active_room_ids=(room_id,))
        self._note("info", f"已绑定房间 {room_id}（{server_url}）")
        return self.state_view()

    def _wait_inflight(self, timeout: float = 8.0) -> None:
        with self._lock:
            futs = list(self._active_futures)
        if not futs:
            return
        concurrent.futures.wait(futs, timeout=timeout)

    def leave_room(self, room_id: str | None = None) -> dict:
        target_room = None
        with self._lock:
            if self._session:
                target_room = self._session["room"]
            elif room_id:
                target_room = sanitize_id(room_id, "room_id")
            self._cancel.set()
            self._session = None
            self._local_files.clear()
            self._clips_by_id.clear()
            self._pending_local_clips.clear()
            self._active_clip = ""
            self._upload_jobs.clear()
            self._download_state.clear()
            self._inflight_downloads.clear()
            self._inflight_uploads.clear()
            self._uploaded_chunks.clear()
            self._deferred_409 = {"upload": 0, "download": 0}
        self._wait_inflight(timeout=8.0)
        cleared = {"room_id": target_room, "freed_bytes": 0, "errors": []}
        if target_room:
            cleared = self.cache.clear_room(target_room, wait_readers_timeout=2.0)
            self._note("info", f"已离开房间 {target_room}，释放缓存 {cleared['freed_bytes']} B")
        with self._lock:
            self._cancel = threading.Event()
        return {"cleared": cleared, "cache": self.cache.stats()}

    def _track_future(self, fut: concurrent.futures.Future) -> None:
        with self._lock:
            self._active_futures.add(fut)
        fut.add_done_callback(lambda f: self._discard_future(f))

    def _discard_future(self, fut: concurrent.futures.Future) -> None:
        with self._lock:
            self._active_futures.discard(fut)

    def _next_job_id_locked(self, filename: str) -> str:
        self._job_seq += 1
        return f"ul-{int(time.time() * 1000)}-{self._job_seq}-{filename}"

    def enqueue_local_upload(self, file_path: Path | str) -> dict:
        """立即校验会话与本地文件并入队后台哈希/登记，不阻塞调用线程（如 Flask 请求）。"""
        with self._lock:
            if not self._session:
                raise RuntimeError("尚未加入复盘房")
        fpath = Path(file_path).resolve()
        if not fpath.is_file():
            raise ValueError("视频文件不存在")
        if fpath.suffix.lower() not in ALLOWED_MEDIA_EXTS:
            raise ValueError("仅支持 .mp4、.webm 和 .mkv 视频文件")
        size = fpath.stat().st_size
        if size <= 0:
            raise ValueError("视频文件为空")
        if size > MAX_CLIP_BYTES:
            raise ValueError("单个复盘片段不能超过 2 GB")
        with self._lock:
            if not self._session:
                raise RuntimeError("尚未加入复盘房")
            expected_room = self._session["room"]
            cancel = self._cancel
            job_id = self._next_job_id_locked(fpath.name)
            job = {
                "id": job_id,
                "name": fpath.name,
                "size": size,
                "stage": "hashing",
                "error": "",
            }
            self._upload_jobs[job_id] = dict(job)

        def _run_background() -> None:
            if cancel.is_set():
                return
            try:
                self.upload_local_file(
                    fpath,
                    existing_job_id=job_id,
                    _expected_room=expected_room,
                    _cancel=cancel,
                )
            except Exception:
                # 失败状态和日志已在 upload_local_file 内写入 _upload_jobs / _events
                pass

        fut = self._reg_pool.submit(_run_background)
        self._track_future(fut)
        return {**job, "local_path": str(fpath)}

    def upload_local_file(
        self,
        file_path: Path | str,
        *,
        existing_job_id: str | None = None,
        _expected_room: str | None = None,
        _cancel: threading.Event | None = None,
        extra_meta: dict | None = None,
    ) -> dict:
        """在当前房间登记本地视频并挂载源文件；等待房间快照下发 uploadFocus 后再开始分片 PUT。

        extra_meta：随登记请求带上的可选字段（仅 autoCut、recordingTime，如自动剪辑的区间与录像时刻），不能覆盖视频元数据。"""
        with self._lock:
            if not self._session:
                raise RuntimeError("尚未加入复盘房")
            if _expected_room and self._session["room"] != _expected_room:
                return {"clip": None, "skipped": True}
            sess = dict(self._session)
            cancel = _cancel or self._cancel
        fpath = Path(file_path).resolve()
        ffmpeg_path = self._ffmpeg_finder() if callable(self._ffmpeg_finder) else None
        safe_extra = {k: v for k, v in (extra_meta or {}).items() if k in _UPLOAD_EXTRA_META_KEYS}

        job_id = existing_job_id
        if job_id is None:
            meta = probe_video_metadata(fpath, ffmpeg_path=ffmpeg_path)
            with self._lock:
                job_id = self._next_job_id_locked(fpath.name)
                self._upload_jobs[job_id] = {
                    "id": job_id,
                    "name": fpath.name,
                    "size": meta["size"],
                    "stage": "hashing",
                    "error": "",
                }
        else:
            meta = None

        try:
            if cancel.is_set():
                raise RuntimeError("上传任务已取消")
            if meta is None:
                meta = probe_video_metadata(fpath, ffmpeg_path=ffmpeg_path)
                with self._lock:
                    if job_id in self._upload_jobs:
                        self._upload_jobs[job_id]["size"] = meta["size"]
            fingerprint = compute_fingerprint(fpath, cancel=cancel)
            if cancel.is_set():
                raise RuntimeError("上传任务已取消")
            url = f"{sess['server_url']}/api/rooms/{sess['room']}/clips"
            _, clip = _http_json(
                url,
                method="POST",
                headers={"Authorization": f"Bearer {sess['token']}"},
                body={**safe_extra, **meta, "fingerprint": fingerprint, "preferDirect": False},
            )
            if not isinstance(clip, dict) or not clip.get("id"):
                raise RuntimeError("服务端未返回有效片段编号")
            clip_id = sanitize_id(clip["id"], "clip_id")
            with self._lock:
                if cancel.is_set() or not self._session or self._session["room"] != sess["room"]:
                    return {"clip": clip, "skipped": True}
                self._local_files[clip_id] = fpath
                self._clips_by_id[clip_id] = clip
                self._pending_local_clips[clip_id] = time.monotonic()
                self._upload_jobs[job_id] = {
                    "id": job_id,
                    "clip_id": clip_id,
                    "name": fpath.name,
                    "size": meta["size"],
                    "stage": "uploading",
                    "error": "",
                }
            self._note("info", f"已登记上传片段 {fpath.name}（{clip_id}），等待服务端分配上传焦点")
            # 不在此处抢跑 PUT：服务端带 fingerprint 登记时 HasSource=false，须待前端 WS 上报
            # upload_sources 并经 sync_snapshot 获得 uploadFocus/parallelUploads 后再调度分片上传。
            return {"clip": clip, "local_path": str(fpath), "job_id": job_id}
        except Exception as exc:
            with self._lock:
                same_room = bool(self._session and self._session["room"] == sess["room"])
                if same_room and job_id in self._upload_jobs:
                    self._upload_jobs[job_id]["stage"] = "failed"
                    self._upload_jobs[job_id]["error"] = str(exc)
            if not cancel.is_set():
                self._note("error", f"上传登记失败（{fpath.name}）：{exc}")
            raise

    def sync_snapshot(self, snapshot: dict) -> dict:
        """同步来自房间 WebSocket 的最新快照，严格按服务端焦点车道驱动后台分片上传和下载。"""
        with self._lock:
            if not self._session:
                return self.state_view()
            sess = dict(self._session)
            room_id = sess["room"]
            clips = snapshot.get("clips") if isinstance(snapshot.get("clips"), list) else []
            active_clip = str(snapshot.get("activeClip") or "")
            self._active_clip = active_clip
            known_ids: set[str] = set()
            clip_map: dict[str, dict] = {}
            clip_gens: dict[str, int] = {}
            now_mono = time.monotonic()
            for c in clips:
                cid = str(c.get("id") or "")
                if not cid:
                    continue
                known_ids.add(cid)
                self._pending_local_clips.pop(cid, None)
                clip_map[cid] = c
                clip_gens[cid] = int(c.get("cloudGen") or 0)
            # 清理房间中已被删除的片段缓存（刚登记但尚未出现在旧快照里的本地片段保留 15s 宽限期）
            for old_id in list(self._clips_by_id.keys()):
                if old_id not in known_ids:
                    pending_ts = self._pending_local_clips.get(old_id)
                    if pending_ts is not None and (now_mono - pending_ts) < 15.0:
                        old_clip = self._clips_by_id[old_id]
                        clip_map[old_id] = old_clip
                        clip_gens[old_id] = int(old_clip.get("cloudGen") or 0)
                        continue
                    self._pending_local_clips.pop(old_id, None)
                    self._local_files.pop(old_id, None)
                    self._download_state.pop(old_id, None)
                    self.cache.remove_clip(room_id, old_id)
            # 清理已删除片段或旧 cloudGen 的已上传分片记录，允许新代次重新上传
            for key in list(self._uploaded_chunks.keys()):
                k_cid, k_gen = key
                if k_cid not in clip_map or clip_gens.get(k_cid) != k_gen:
                    self._uploaded_chunks.pop(key, None)
            self._clips_by_id = clip_map

            # 同步更新上传任务完成状态
            for job in self._upload_jobs.values():
                jcid = job.get("clip_id")
                if not jcid or job.get("stage") == "failed":
                    continue
                clip = clip_map.get(jcid)
                if not clip:
                    continue
                ready = clip.get("ready") or []
                if ready and all(ready) and not clip.get("cloudPurged"):
                    job["stage"] = "done"
                elif not clip.get("cloudPurged") and any(not r for r in ready):
                    job["stage"] = "uploading"

            upload_lanes = []
            if snapshot.get("uploadFocus") and not snapshot.get("drainUpload"):
                upload_lanes.append(str(snapshot["uploadFocus"]))
            for cid in snapshot.get("parallelUploads") or []:
                if cid and str(cid) not in upload_lanes:
                    upload_lanes.append(str(cid))

            has_download_focus = ("downloadFocus" in snapshot) or ("parallelDownloads" in snapshot)
            download_lanes = []
            if has_download_focus:
                if snapshot.get("downloadFocus") and not snapshot.get("drainDownload"):
                    download_lanes.append(str(snapshot["downloadFocus"]))
                for cid in snapshot.get("parallelDownloads") or []:
                    if cid and str(cid) not in download_lanes:
                        download_lanes.append(str(cid))
            else:
                # 仅兼容未携带焦点字段的极简快照
                if active_clip and active_clip in clip_map:
                    download_lanes.append(active_clip)
                elif len(clip_map) == 1:
                    download_lanes.extend(clip_map.keys())

            to_upload = [
                clip_map[cid]
                for cid in upload_lanes
                if cid in clip_map
                and cid in self._local_files
                and (not clip_map[cid].get("sender") or clip_map[cid].get("sender") == sess["member"])
            ]
            to_download = [
                clip_map[cid]
                for cid in download_lanes
                if cid in clip_map and cid not in self._local_files
            ]

        for clip in to_upload:
            self._schedule_uploads(sess, clip)
        for clip in to_download:
            self._schedule_downloads(sess, clip)
        return self.state_view()

    def _schedule_uploads(self, sess: dict, clip: dict) -> None:
        if clip.get("cloudPurged"):
            return
        cid = str(clip.get("id") or "")
        ready = clip.get("ready") or []
        prefer_direct = bool(clip.get("preferDirect"))
        relay_needed = clip.get("relayNeeded") or []
        gen = int(clip.get("cloudGen") or 0)
        with self._lock:
            fpath = self._local_files.get(cid)
            if not fpath or not fpath.is_file():
                return
            done_set = self._uploaded_chunks.setdefault((cid, gen), set())
            missing = []
            for idx, is_ready in enumerate(ready):
                if is_ready or idx in done_set:
                    continue
                if prefer_direct and (idx >= len(relay_needed) or not relay_needed[idx]):
                    continue
                key = (sess["room"], cid, gen, idx)
                if key in self._inflight_uploads:
                    continue
                self._inflight_uploads.add(key)
                missing.append(idx)
            cancel = self._cancel
        for idx in missing:
            fut = self._ul_pool.submit(self._upload_one_chunk, sess, clip, fpath, gen, idx, cancel)
            self._track_future(fut)

    def _upload_one_chunk(self, sess: dict, clip: dict, fpath: Path, gen: int, index: int,
                          cancel: threading.Event) -> None:
        cid = str(clip["id"])
        size = int(clip["size"])
        chunk_size = int(clip["chunkSize"])
        start = index * chunk_size
        length = min(chunk_size, size - start)
        key = (sess["room"], cid, gen, index)
        try:
            for attempt in range(MAX_CHUNK_RETRIES):
                if cancel.is_set():
                    return
                with open(fpath, "rb") as fp:
                    fp.seek(start)
                    body = fp.read(length)
                if len(body) != length:
                    raise RuntimeError("读取本地文件分片不完整")
                headers = {
                    "Authorization": f"Bearer {sess['token']}",
                    "Content-Type": "application/octet-stream",
                }
                if gen > 0:
                    headers["X-Clip-Generation"] = str(gen)
                url = f"{sess['server_url']}/api/rooms/{sess['room']}/clips/{cid}/chunks/{index}"
                req = urllib.request.Request(url, data=body, headers=headers, method="PUT")
                try:
                    with urllib.request.urlopen(req, timeout=CHUNK_TIMEOUT_SECONDS) as resp:
                        if 200 <= resp.status < 300:
                            with self._lock:
                                cur = self._clips_by_id.get(cid)
                                cur_gen = int(cur.get("cloudGen") or 0) if cur else gen
                                if cur_gen == gen:
                                    self._uploaded_chunks.setdefault((cid, gen), set()).add(index)
                            return
                except urllib.error.HTTPError as exc:
                    if exc.code == 409:
                        # 焦点切换/代次变化/分片并发占用属于瞬态冲突：静默让出并释放 in-flight，
                        # 等下一次 sync_snapshot 重新调度，绝不记为永久失败或刷错误日志。
                        with self._lock:
                            self._deferred_409["upload"] += 1
                        log.debug("复盘房：上传分片 %s#%d 暂缓（HTTP 409）", cid, index)
                        return
                    if exc.code in (400, 401, 403, 404, 413, 507):
                        self._note("error", f"上传分片 {cid}#{index} 被拒（HTTP {exc.code}）")
                        return
                    if attempt + 1 >= MAX_CHUNK_RETRIES:
                        self._note("error", f"上传分片 {cid}#{index} 失败：HTTP {exc.code}")
                        return
                except OSError as exc:
                    if attempt + 1 >= MAX_CHUNK_RETRIES:
                        self._note("error", f"上传分片 {cid}#{index} 网络失败：{exc}")
                        return
                time.sleep(min(2.0, 0.3 * (2 ** attempt)))
        finally:
            with self._lock:
                self._inflight_uploads.discard(key)

    def _schedule_downloads(self, sess: dict, clip: dict) -> None:
        if clip.get("cloudPurged"):
            return
        cid = str(clip.get("id") or "")
        ready = clip.get("ready") or []
        size = int(clip.get("size") or 0)
        chunk_size = int(clip.get("chunkSize") or (4 * 1024 * 1024))
        if size <= 0 or not any(ready):
            return
        room_id = sess["room"]
        existing = self.cache.get_clip_state(room_id, cid)
        if existing and existing["complete"]:
            with self._lock:
                self._download_state[cid] = {
                    "received": size,
                    "size": size,
                    "progress": 1.0,
                    "complete": True,
                    "error": "",
                }
            return
        have = set(existing["ready"]) if existing else set()
        with self._lock:
            self._download_state.setdefault(cid, {
                "received": existing["received"] if existing else 0,
                "size": size,
                "progress": (existing["received"] / size) if existing and size else 0.0,
                "complete": False,
                "error": "",
            })
            missing = []
            for idx, avail in enumerate(ready):
                if not avail or idx in have:
                    continue
                key = (room_id, cid, idx)
                if key in self._inflight_downloads:
                    continue
                self._inflight_downloads.add(key)
                missing.append(idx)
            cancel = self._cancel
        for idx in missing:
            fut = self._dl_pool.submit(self._download_one_chunk, sess, clip, idx, cancel)
            self._track_future(fut)

    def _download_one_chunk(self, sess: dict, clip: dict, index: int, cancel: threading.Event) -> None:
        room_id = sess["room"]
        cid = str(clip["id"])
        size = int(clip["size"])
        chunk_size = int(clip["chunkSize"])
        key = (room_id, cid, index)
        try:
            for attempt in range(MAX_CHUNK_RETRIES):
                if cancel.is_set():
                    return
                url = f"{sess['server_url']}/api/rooms/{room_id}/clips/{cid}/chunks/{index}"
                req = urllib.request.Request(url, headers={"Authorization": f"Bearer {sess['token']}"}, method="GET")
                try:
                    with urllib.request.urlopen(req, timeout=CHUNK_TIMEOUT_SECONDS) as resp:
                        data = resp.read()
                    if cancel.is_set():
                        return
                    with self._lock:
                        active_clip = self._active_clip
                    st = self.cache.write_chunk(
                        room_id,
                        cid,
                        name=str(clip.get("name") or f"{cid}.mp4"),
                        size=size,
                        chunk_size=chunk_size,
                        index=index,
                        data=data,
                        active_clip_id=active_clip,
                    )
                    with self._lock:
                        self._download_state[cid] = {
                            "received": st["received"],
                            "size": size,
                            "progress": 1.0 if st["complete"] else (st["received"] / size if size else 0.0),
                            "complete": bool(st["complete"]),
                            "error": "",
                        }
                    return
                except urllib.error.HTTPError as exc:
                    if exc.code == 409:
                        # 下载焦点切换属于瞬态冲突：不写永久 error、不刷错误日志，释放 in-flight 待下次快照重试。
                        with self._lock:
                            self._deferred_409["download"] += 1
                        log.debug("复盘房：下载分片 %s#%d 暂缓（HTTP 409）", cid, index)
                        return
                    if exc.code in (401, 403, 404, 410):
                        with self._lock:
                            if cid in self._download_state:
                                self._download_state[cid]["error"] = f"分片不可用 (HTTP {exc.code})"
                        return
                    if attempt + 1 >= MAX_CHUNK_RETRIES:
                        self._note("error", f"下载分片 {cid}#{index} 失败：HTTP {exc.code}")
                        return
                except OSError as exc:
                    if attempt + 1 >= MAX_CHUNK_RETRIES:
                        with self._lock:
                            if cid in self._download_state:
                                self._download_state[cid]["error"] = str(exc)
                        self._note("error", f"下载分片 {cid}#{index} 异常：{exc}")
                        return
                time.sleep(min(2.0, 0.3 * (2 ** attempt)))
        finally:
            with self._lock:
                self._inflight_downloads.discard(key)

    def resolve_media_path(self, room_id: str, clip_id: str) -> tuple[Path | None, bool]:
        """返回 (文件路径, 是否来自缓存目录)。本地上传的源文件直接读原文件。"""
        rid = sanitize_id(room_id, "room_id")
        cid = sanitize_id(clip_id, "clip_id")
        with self._lock:
            if self._session and self._session["room"] == rid:
                local = self._local_files.get(cid)
                if local and local.is_file():
                    return local, False
        cached = self.cache.get_ready_path(rid, cid)
        if cached and cached.is_file():
            return cached, True
        return None, False

    def resolve_media_and_acquire(self, room_id: str, clip_id: str) -> tuple[Path | None, bool]:
        """返回 (文件路径, 是否来自缓存目录)；若来自缓存目录则原子递增读计数。"""
        rid = sanitize_id(room_id, "room_id")
        cid = sanitize_id(clip_id, "clip_id")
        with self._lock:
            if self._session and self._session["room"] == rid:
                local = self._local_files.get(cid)
                if local and local.is_file():
                    return local, False
        cached = self.cache.acquire_ready_path(rid, cid)
        if cached is not None:
            return cached, True
        return None, False

    def state_view(self) -> dict:
        with self._lock:
            sess = dict(self._session) if self._session else None
            local_ids = sorted(self._local_files.keys())
            downloads = {cid: dict(info) for cid, info in self._download_state.items()}
            for cid in local_ids:
                clip = self._clips_by_id.get(cid)
                sz = int(clip["size"]) if clip and clip.get("size") else 0
                downloads[cid] = {"received": sz, "size": sz, "progress": 1.0, "complete": True, "local": True, "error": ""}
            uploads = [dict(j) for j in list(self._upload_jobs.values())[-12:]]
            events = list(self._events[-20:])
            diagnostics = {"deferred_409": dict(self._deferred_409)}
        return {
            "session": sess,
            "local_clip_ids": local_ids,
            "downloads": downloads,
            "uploads": uploads,
            "upload_jobs": uploads,
            "diagnostics": diagnostics,
            "events": events,
            "cache": self.cache.stats(),
        }
