"""复盘房本地磁盘缓存管理器（纯标准库，替代浏览器 OPFS）。

缓存全部落在录像所在盘的 `.apex-review-cache/<room_id>/` 下，绝不写入 C 盘浏览器 OPFS：
- 下载中先写入 `<clip_id>.mp4.part` + `<clip_id>.meta.json`，分片可断点续写
- 全部收齐后原子 `os.replace` 切换为 `<clip_id>.mp4`（带 Windows `WinError 32` 退避重试）
- 按上限（默认 4 GiB）执行 LRU 自动淘汰，同时淘汰旧的已完成和未完成片段，保护当前播放与正在读取的片段
- 支持退房清空、启动清理孤儿目录与界面一键清空
"""

from __future__ import annotations

import json
import os
import re
import shutil
import threading
import time
from pathlib import Path

CACHE_DIR_NAME = ".apex-review-cache"
DEFAULT_CACHE_LIMIT_BYTES = 4 * 1024 * 1024 * 1024  # 4 GiB
MIN_CACHE_LIMIT_BYTES = 256 * 1024 * 1024  # 256 MiB
MAX_CACHE_LIMIT_BYTES = 64 * 1024 * 1024 * 1024  # 64 GiB

SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
WIN_LOCK_RETRY_DELAYS = (0.05, 0.15, 0.35, 0.7, 1.2)
ALLOWED_MEDIA_EXTS = (".mp4", ".webm", ".mkv")


def sanitize_id(value: str, label: str = "id") -> str:
    text = str(value or "").strip()
    if not SAFE_ID_RE.fullmatch(text):
        raise ValueError(f"无效的 {label}")
    return text


def media_ext(name: str) -> str:
    suffix = Path(str(name or "")).suffix.lower()
    return suffix if suffix in ALLOWED_MEDIA_EXTS else ".mp4"


def _is_retryable_os_error(exc: OSError) -> bool:
    winerr = getattr(exc, "winerror", None)
    if winerr in (5, 32, 33):  # ACCESS_DENIED / SHARING_VIOLATION / LOCK_VIOLATION
        return True
    return isinstance(exc, PermissionError)


def retry_fs_op(fn, *args, delays=WIN_LOCK_RETRY_DELAYS, **kwargs):
    """对 Windows 短暂句柄占用（WinError 32 / PermissionError）做短退避重试。"""
    for attempt in range(len(delays) + 1):
        try:
            return fn(*args, **kwargs)
        except OSError as exc:
            if not _is_retryable_os_error(exc) or attempt >= len(delays):
                raise
            time.sleep(delays[attempt])


def _write_json_atomic(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    raw = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    tmp.write_text(raw, encoding="utf-8")
    try:
        retry_fs_op(os.replace, tmp, path)
    except OSError:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _read_json(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _unlink_retry(path: Path, delays=WIN_LOCK_RETRY_DELAYS) -> bool:
    if not path.exists():
        return True
    try:
        retry_fs_op(path.unlink, delays=delays)
        return True
    except FileNotFoundError:
        return True
    except OSError:
        return False


def _rmtree_retry(folder: Path, delays=WIN_LOCK_RETRY_DELAYS) -> tuple[int, list[str]]:
    """逐文件带重试删除目录，返回 (释放字节数, 删除失败的相对路径列表)。"""
    freed = 0
    errors: list[str] = []
    if not folder.exists():
        return 0, []
    for root, dirs, files in os.walk(folder, topdown=False):
        root_path = Path(root)
        # 先删媒体/分片文件，再删 .meta.json；若某个片段的媒体文件被占用，保留其 .meta.json 避免产生无元数据孤儿文件
        sorted_files = sorted(files, key=lambda fn: (1 if fn.endswith(".meta.json") else 0, fn))
        failed_cids: set[str] = set()
        for fname in sorted_files:
            fpath = root_path / fname
            if fname.endswith(".meta.json"):
                cid = fname[:-len(".meta.json")]
                if cid in failed_cids:
                    continue
            try:
                size = fpath.stat().st_size
            except OSError:
                size = 0
            if _unlink_retry(fpath, delays=delays):
                freed += size
            else:
                errors.append(str(fpath))
                cid = fname.split(".", 1)[0]
                if cid:
                    failed_cids.add(cid)
        for dname in dirs:
            dpath = root_path / dname
            try:
                retry_fs_op(dpath.rmdir, delays=delays)
            except OSError:
                pass
    try:
        retry_fs_op(folder.rmdir, delays=delays)
    except OSError:
        if folder.exists() and not errors:
            errors.append(str(folder))
    return freed, errors


def _dir_size(folder: Path) -> int:
    total = 0
    if not folder.exists():
        return 0
    for root, _, files in os.walk(folder):
        for fname in files:
            try:
                total += (Path(root) / fname).stat().st_size
            except OSError:
                pass
    return total


class ReviewRoomCache:
    """管理 `<base_dir>/.apex-review-cache/` 下的分片暂存、完整媒体与 LRU 回收。"""

    def __init__(self, cache_root: Path | str, limit_bytes: int = DEFAULT_CACHE_LIMIT_BYTES,
                 retry_delays: tuple[float, ...] = WIN_LOCK_RETRY_DELAYS):
        self._root = Path(cache_root)
        self._limit_bytes = max(MIN_CACHE_LIMIT_BYTES, min(MAX_CACHE_LIMIT_BYTES, int(limit_bytes)))
        self._retry_delays = tuple(retry_delays)
        self._lock = threading.RLock()
        self._reader_cond = threading.Condition(self._lock)
        self._clip_locks: dict[tuple[str, str], threading.RLock] = {}
        self._readers: dict[tuple[str, str], int] = {}
        self._pending_clear_rooms: set[str] = set()
        self._room_epochs: dict[str, int] = {}

    @property
    def root(self) -> Path:
        return self._root

    @property
    def limit_bytes(self) -> int:
        with self._lock:
            return self._limit_bytes

    def set_root(self, cache_root: Path | str) -> None:
        with self._lock:
            self._root = Path(cache_root)

    def set_limit_bytes(self, limit_bytes: int) -> int:
        clamped = max(MIN_CACHE_LIMIT_BYTES, min(MAX_CACHE_LIMIT_BYTES, int(limit_bytes)))
        with self._lock:
            self._limit_bytes = clamped
            return self._limit_bytes

    def _clip_lock(self, room_id: str, clip_id: str) -> threading.RLock:
        key = (room_id, clip_id)
        with self._lock:
            lock = self._clip_locks.get(key)
            if lock is None:
                lock = threading.RLock()
                self._clip_locks[key] = lock
            return lock

    def _room_dir(self, room_id: str) -> Path:
        return self._root / sanitize_id(room_id, "room_id")

    def _meta_path(self, room_id: str, clip_id: str) -> Path:
        return self._room_dir(room_id) / f"{sanitize_id(clip_id, 'clip_id')}.meta.json"

    def _media_paths(self, room_id: str, clip_id: str, ext: str = ".mp4") -> tuple[Path, Path]:
        cid = sanitize_id(clip_id, "clip_id")
        rdir = self._room_dir(room_id)
        final_path = rdir / f"{cid}{ext}"
        part_path = rdir / f"{cid}{ext}.part"
        return final_path, part_path

    def _room_has_readers_locked(self, room_id: str) -> bool:
        return any(r == room_id and c > 0 for (r, _), c in self._readers.items())

    def acquire_reader(self, room_id: str, clip_id: str) -> None:
        rid = sanitize_id(room_id, "room_id")
        cid = sanitize_id(clip_id, "clip_id")
        key = (rid, cid)
        with self._lock:
            self._pending_clear_rooms.discard(rid)
            self._room_epochs[rid] = self._room_epochs.get(rid, 0) + 1
            self._readers[key] = self._readers.get(key, 0) + 1

    def release_reader(self, room_id: str, clip_id: str) -> None:
        rid = sanitize_id(room_id, "room_id")
        cid = sanitize_id(clip_id, "clip_id")
        key = (rid, cid)
        should_clear = False
        epoch = 0
        with self._lock:
            count = self._readers.get(key, 0)
            if count <= 1:
                self._readers.pop(key, None)
            else:
                self._readers[key] = count - 1
            self._reader_cond.notify_all()
            if rid in self._pending_clear_rooms and not self._room_has_readers_locked(rid):
                self._pending_clear_rooms.discard(rid)
                epoch = self._room_epochs.get(rid, 0)
                should_clear = True
        if should_clear:
            with self._lock:
                if (
                    self._room_has_readers_locked(rid)
                    or self._room_epochs.get(rid, 0) != epoch
                ):
                    should_clear = False
            if should_clear:
                _, errors = _rmtree_retry(self._room_dir(rid), delays=())
                with self._lock:
                    if not errors and not self._room_has_readers_locked(rid):
                        for k in [k for k in self._clip_locks if k[0] == rid]:
                            self._clip_locks.pop(k, None)

    def wait_no_readers(self, room_id: str, timeout: float = 2.0) -> bool:
        rid = sanitize_id(room_id, "room_id")
        deadline = time.monotonic() + max(0.0, float(timeout))
        with self._lock:
            while self._room_has_readers_locked(rid):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._reader_cond.wait(timeout=remaining)
            return True

    def _is_reading(self, room_id: str, clip_id: str) -> bool:
        with self._lock:
            return self._readers.get((room_id, clip_id), 0) > 0

    def _load_meta(self, room_id: str, clip_id: str) -> dict | None:
        return _read_json(self._meta_path(room_id, clip_id))

    def _clip_disk_bytes(self, room_id: str, clip_id: str, ext: str = ".mp4") -> int:
        final_path, part_path = self._media_paths(room_id, clip_id, ext)
        meta_path = self._meta_path(room_id, clip_id)
        total = 0
        for p in (final_path, part_path, meta_path):
            try:
                if p.exists():
                    total += p.stat().st_size
            except OSError:
                pass
        return total

    def get_clip_state(self, room_id: str, clip_id: str) -> dict | None:
        rid = sanitize_id(room_id, "room_id")
        cid = sanitize_id(clip_id, "clip_id")
        with self._clip_lock(rid, cid):
            meta = self._load_meta(rid, cid)
            if not meta:
                return None
            ext = media_ext(meta.get("name", ""))
            final_path, part_path = self._media_paths(rid, cid, ext)
            size = int(meta.get("size") or 0)
            chunk_size = int(meta.get("chunk_size") or (4 * 1024 * 1024))
            chunk_count = max(1, (size + chunk_size - 1) // chunk_size) if size > 0 else 0
            ready = sorted({int(i) for i in (meta.get("ready") or []) if 0 <= int(i) < chunk_count})
            complete = bool(meta.get("complete")) and final_path.is_file() and final_path.stat().st_size == size
            if not complete and not part_path.exists():
                ready = []
            received = 0
            for idx in ready:
                start = idx * chunk_size
                received += min(chunk_size, max(0, size - start))
            if complete:
                received = size
                ready = list(range(chunk_count))
            return {
                "room_id": rid,
                "clip_id": cid,
                "name": meta.get("name", ""),
                "ext": ext,
                "size": size,
                "chunk_size": chunk_size,
                "chunk_count": chunk_count,
                "ready": ready,
                "received": received,
                "complete": complete,
                "path": str(final_path) if complete else None,
                "last_accessed": float(meta.get("last_accessed") or 0),
            }

    def _get_ready_path_locked(self, rid: str, cid: str) -> Path | None:
        meta = self._load_meta(rid, cid)
        if not meta or not meta.get("complete"):
            return None
        ext = media_ext(meta.get("name", ""))
        final_path, _ = self._media_paths(rid, cid, ext)
        size = int(meta.get("size") or 0)
        try:
            if not final_path.is_file() or final_path.stat().st_size != size:
                return None
        except OSError:
            return None
        now = time.time()
        if now - float(meta.get("last_accessed") or 0) >= 5.0:
            meta["last_accessed"] = now
            try:
                _write_json_atomic(self._meta_path(rid, cid), meta)
            except OSError:
                pass
        return final_path

    def get_ready_path(self, room_id: str, clip_id: str) -> Path | None:
        rid = sanitize_id(room_id, "room_id")
        cid = sanitize_id(clip_id, "clip_id")
        with self._clip_lock(rid, cid):
            return self._get_ready_path_locked(rid, cid)

    def acquire_ready_path(self, room_id: str, clip_id: str) -> Path | None:
        rid = sanitize_id(room_id, "room_id")
        cid = sanitize_id(clip_id, "clip_id")
        with self._clip_lock(rid, cid):
            final_path = self._get_ready_path_locked(rid, cid)
            if final_path is None:
                return None
            self.acquire_reader(rid, cid)
            return final_path

    def write_chunk(
        self,
        room_id: str,
        clip_id: str,
        *,
        name: str,
        size: int,
        chunk_size: int,
        index: int,
        data: bytes,
        active_clip_id: str = "",
    ) -> dict:
        """写入单个分片到 `.part`；当全部分片收齐时原子替换为最终文件。"""
        rid = sanitize_id(room_id, "room_id")
        cid = sanitize_id(clip_id, "clip_id")
        if size <= 0 or chunk_size <= 0:
            raise ValueError("无效的片段大小或分片大小")
        chunk_count = (size + chunk_size - 1) // chunk_size
        if index < 0 or index >= chunk_count:
            raise ValueError("分片序号越界")
        start = index * chunk_size
        expected_len = min(chunk_size, size - start)
        if len(data) != expected_len:
            raise ValueError(f"分片长度不匹配：收到 {len(data)}，预期 {expected_len}")

        ext = media_ext(name)
        rdir = self._room_dir(rid)
        rdir.mkdir(parents=True, exist_ok=True)
        final_path, part_path = self._media_paths(rid, cid, ext)
        meta_path = self._meta_path(rid, cid)

        with self._lock:
            self._pending_clear_rooms.discard(rid)
            self._room_epochs[rid] = self._room_epochs.get(rid, 0) + 1

        with self._clip_lock(rid, cid):
            meta = self._load_meta(rid, cid)
            if (
                meta
                and meta.get("complete")
                and int(meta.get("size") or 0) == size
                and final_path.is_file()
                and final_path.stat().st_size == size
            ):
                return self.get_clip_state(rid, cid)

            # 新片段首次落盘前按需执行 LRU 淘汰（排除当前片段和正在播放/读取的片段）
            existing_bytes = self._clip_disk_bytes(rid, cid, ext)
            need_extra = max(0, size - existing_bytes)
            if need_extra > 0:
                self.evict_for(need_extra, protect={(rid, cid), (rid, active_clip_id)} if active_clip_id else {(rid, cid)})

            if not meta or int(meta.get("size") or 0) != size or int(meta.get("chunk_size") or 0) != chunk_size:
                if self._is_reading(rid, cid):
                    raise PermissionError("片段正在读取中，暂无法覆写")
                if not _unlink_retry(final_path, delays=self._retry_delays):
                    raise PermissionError(f"旧缓存文件被占用，无法覆写：{final_path.name}")
                _unlink_retry(part_path, delays=self._retry_delays)
                meta = {
                    "room_id": rid,
                    "clip_id": cid,
                    "name": name,
                    "ext": ext,
                    "size": size,
                    "chunk_size": chunk_size,
                    "ready": [],
                    "complete": False,
                    "created_at": time.time(),
                    "last_accessed": time.time(),
                }

            mode = "r+b" if part_path.exists() else "w+b"
            with retry_fs_op(open, part_path, mode, delays=self._retry_delays) as fp:
                fp.seek(start)
                fp.write(data)
                fp.flush()

            ready_set = {int(i) for i in meta.get("ready") or [] if 0 <= int(i) < chunk_count}
            ready_set.add(index)
            meta["ready"] = sorted(ready_set)
            meta["last_accessed"] = time.time()

            if len(ready_set) == chunk_count:
                actual_size = part_path.stat().st_size
                if actual_size != size:
                    raise OSError(f"暂存文件大小异常：{actual_size} != {size}")
                retry_fs_op(os.replace, part_path, final_path, delays=self._retry_delays)
                meta["complete"] = True
                meta["completed_at"] = time.time()

            _write_json_atomic(meta_path, meta)
            return self.get_clip_state(rid, cid)

    def remove_clip(self, room_id: str, clip_id: str) -> tuple[bool, int]:
        rid = sanitize_id(room_id, "room_id")
        cid = sanitize_id(clip_id, "clip_id")
        freed = 0
        ok = True
        with self._clip_lock(rid, cid):
            if self._is_reading(rid, cid):
                return False, 0
            meta = self._load_meta(rid, cid)
            exts = {media_ext(meta.get("name", ""))} if meta else set()
            exts.update(ALLOWED_MEDIA_EXTS)
            rdir = self._room_dir(rid)
            candidates = [self._meta_path(rid, cid)]
            for ext in exts:
                candidates.append(rdir / f"{cid}{ext}")
                candidates.append(rdir / f"{cid}{ext}.part")
            for p in candidates:
                if not p.exists():
                    continue
                try:
                    sz = p.stat().st_size
                except OSError:
                    sz = 0
                if _unlink_retry(p, delays=self._retry_delays):
                    freed += sz
                else:
                    ok = False
        return ok, freed

    def _list_all_clips(self) -> list[dict]:
        items: list[dict] = []
        if not self._root.exists():
            return items
        try:
            room_entries = list(self._root.iterdir())
        except OSError:
            return items
        for rdir in room_entries:
            if not rdir.is_dir() or not SAFE_ID_RE.fullmatch(rdir.name):
                continue
            rid = rdir.name
            try:
                children = list(rdir.iterdir())
            except OSError:
                continue
            for entry in children:
                if not entry.name.endswith(".meta.json"):
                    continue
                cid = entry.name[:-len(".meta.json")]
                if not SAFE_ID_RE.fullmatch(cid):
                    continue
                meta = _read_json(entry) or {}
                ext = media_ext(meta.get("name", ""))
                disk_bytes = self._clip_disk_bytes(rid, cid, ext)
                try:
                    fallback_ts = entry.stat().st_mtime
                except OSError:
                    fallback_ts = 0.0
                items.append({
                    "room_id": rid,
                    "clip_id": cid,
                    "bytes": disk_bytes,
                    "complete": bool(meta.get("complete")),
                    "last_accessed": float(meta.get("last_accessed") or fallback_ts),
                })
        return items

    def evict_for(self, needed_bytes: int, *, protect: set[tuple[str, str]] | None = None) -> int:
        """当缓存占用 + needed_bytes 超过上限时，按 LRU 淘汰最久未访问片段（含已完成片段）。"""
        protected = protect or set()
        with self._lock:
            limit = self._limit_bytes
        total = _dir_size(self._root)
        if total + needed_bytes <= limit:
            return 0
        target_free = (total + needed_bytes) - limit
        freed_total = 0
        candidates = sorted(self._list_all_clips(), key=lambda x: x["last_accessed"])
        for item in candidates:
            if freed_total >= target_free:
                break
            key = (item["room_id"], item["clip_id"])
            if key in protected or self._is_reading(*key):
                continue
            ok, freed = self.remove_clip(*key)
            if ok:
                freed_total += freed
        return freed_total

    def clear_room(self, room_id: str, *, wait_readers_timeout: float = 0.0) -> dict:
        rid = sanitize_id(room_id, "room_id")
        if wait_readers_timeout > 0:
            self.wait_no_readers(rid, timeout=wait_readers_timeout)
        with self._lock:
            still_reading = self._room_has_readers_locked(rid)
            if still_reading:
                self._pending_clear_rooms.add(rid)
        delays = () if (still_reading and wait_readers_timeout > 0) else self._retry_delays
        rdir = self._room_dir(rid)
        freed, errors = _rmtree_retry(rdir, delays=delays)
        with self._lock:
            now_reading = self._room_has_readers_locked(rid)
            if now_reading or (errors and not still_reading):
                self._pending_clear_rooms.add(rid)
            elif not errors:
                self._pending_clear_rooms.discard(rid)
            for key in [k for k in self._clip_locks if k[0] == rid]:
                if not self._readers.get(key):
                    self._clip_locks.pop(key, None)
        return {"room_id": rid, "freed_bytes": freed, "errors": errors}

    def prune_orphans(self, active_room_ids: tuple[str, ...] | set[str] = (), *, force: bool = False) -> dict:
        active = {sanitize_id(r, "room_id") for r in active_room_ids if SAFE_ID_RE.fullmatch(str(r or ""))}
        freed_total = 0
        removed_rooms: list[str] = []
        errors: list[str] = []
        if not self._root.exists():
            return {"freed_bytes": 0, "removed_rooms": [], "errors": []}
        try:
            entries = list(self._root.iterdir())
        except OSError:
            return {"freed_bytes": 0, "removed_rooms": [], "errors": []}
        for entry in entries:
            if entry.name in active:
                continue
            if entry.is_dir():
                with self._lock:
                    busy = self._room_has_readers_locked(entry.name)
                if not force and busy:
                    with self._lock:
                        self._pending_clear_rooms.add(entry.name)
                    continue
                freed, errs = _rmtree_retry(entry, delays=self._retry_delays)
                freed_total += freed
                if not errs:
                    removed_rooms.append(entry.name)
                    with self._lock:
                        self._pending_clear_rooms.discard(entry.name)
                elif busy:
                    with self._lock:
                        self._pending_clear_rooms.add(entry.name)
                errors.extend(errs)
            elif entry.is_file():
                try:
                    sz = entry.stat().st_size
                except OSError:
                    sz = 0
                if _unlink_retry(entry, delays=self._retry_delays):
                    freed_total += sz
                else:
                    errors.append(str(entry))
        return {"freed_bytes": freed_total, "removed_rooms": removed_rooms, "errors": errors}

    def clear_all(self, exclude_rooms: tuple[str, ...] | set[str] = (), *, force: bool = False) -> dict:
        return self.prune_orphans(active_room_ids=exclude_rooms, force=force)

    def stats(self) -> dict:
        total = 0
        rooms: list[dict] = []
        clip_count = 0
        if self._root.exists():
            try:
                entries = sorted(self._root.iterdir(), key=lambda p: p.name)
            except OSError:
                entries = []
            for entry in entries:
                if not entry.is_dir():
                    try:
                        total += entry.stat().st_size
                    except OSError:
                        pass
                    continue
                rbytes = _dir_size(entry)
                rclips = sum(1 for p in entry.glob("*.meta.json"))
                total += rbytes
                clip_count += rclips
                rooms.append({"room_id": entry.name, "bytes": rbytes, "clips": rclips})
        disk_free = None
        probe = self._root
        while not probe.exists() and probe.parent != probe:
            probe = probe.parent
        try:
            disk_free = shutil.disk_usage(probe).free
        except OSError:
            pass
        return {
            "root": str(self._root),
            "total_bytes": total,
            "limit_bytes": self.limit_bytes,
            "disk_free_bytes": disk_free,
            "room_count": len(rooms),
            "clip_count": clip_count,
            "rooms": rooms,
        }
