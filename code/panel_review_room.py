"""复盘房功能页（私房分支独立模块）：页面路由、本地缓存管理、后台传输与 HTTP Range 播放接口。

设计原则：
- 不导入 panel_app，避免循环依赖
- 缓存与下载完全落在录像所在盘 `.apex-review-cache/`，彻底告别浏览器 OPFS
- 敏感服务器地址与房间信息均由用户在界面输入并存于本机 settings.json，不硬编码进仓库
"""

from __future__ import annotations

import json
import mimetypes
import os
import secrets
import sys
import threading
import time
from pathlib import Path

from flask import Blueprint, current_app, jsonify, render_template, request, send_file

import app_settings
import recorder
from paths import DATA_DIR
from review_room_cache import (
    CACHE_DIR_NAME,
    DEFAULT_CACHE_LIMIT_BYTES,
    ReviewRoomCache,
    sanitize_id,
)
from review_room_client import ReviewRoomService, normalize_server_url

PRIVATE_BUILD_TAG = "review-m1"
PRIVATE_DISABLE_OFFICIAL_UPDATES = True

SETTING_SERVER = "review_room_server"
SETTING_CACHE_LIMIT_GB = "review_room_cache_limit_gb"
SETTING_NICKNAME = "review_room_nickname"

bp = Blueprint("review_room", __name__)

_service_lock = threading.Lock()
_service: ReviewRoomService | None = None


def cache_root_dir() -> Path:
    """缓存根目录：优先测试环境变量，否则落在当前录像目录下的 `.apex-review-cache`。"""
    override = os.environ.get("EVO_REVIEW_CACHE_DIR", "").strip()
    if override:
        return Path(override)
    rec_dir = Path(app_settings.get("recording_dir") or (DATA_DIR / "recordings"))
    return rec_dir / CACHE_DIR_NAME


def configured_cache_limit_bytes() -> int:
    raw = app_settings.get(SETTING_CACHE_LIMIT_GB)
    try:
        gb = float(raw)
        if gb > 0:
            return int(gb * 1024 * 1024 * 1024)
    except (TypeError, ValueError):
        pass
    return DEFAULT_CACHE_LIMIT_BYTES


def get_service() -> ReviewRoomService:
    global _service
    root = cache_root_dir()
    limit = configured_cache_limit_bytes()
    with _service_lock:
        if _service is None:
            cache = ReviewRoomCache(root, limit_bytes=limit)
            cache.prune_orphans()
            _service = ReviewRoomService(cache, ffmpeg_finder=recorder.find_ffmpeg)
        else:
            if _service.cache.root != root:
                _service.cache.set_root(root)
            if _service.cache.limit_bytes != limit:
                _service.cache.set_limit_bytes(limit)
        return _service


def _check_get_token() -> bool:
    expected = str(current_app.config.get("TOKEN") or "")
    got = str(request.headers.get("X-Evo-Token") or request.args.get("t") or "")
    return bool(expected) and secrets.compare_digest(got.encode(), expected.encode())


def _form_json(field: str, default=None):
    raw = request.form.get(field)
    if not raw:
        return default
    return json.loads(raw)


def _pick_video_files_native() -> list[str]:
    """用原生文件选择框挑选本地视频（不把 GB 级文件塞进浏览器内存）。"""
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        class OPENFILENAMEW(ctypes.Structure):
            _fields_ = [
                ("lStructSize", wintypes.DWORD),
                ("hwndOwner", wintypes.HWND),
                ("hInstance", wintypes.HINSTANCE),
                ("lpstrFilter", wintypes.LPCWSTR),
                ("lpstrCustomFilter", wintypes.LPWSTR),
                ("nMaxCustFilter", wintypes.DWORD),
                ("nFilterIndex", wintypes.DWORD),
                ("lpstrFile", wintypes.LPWSTR),
                ("nMaxFile", wintypes.DWORD),
                ("lpstrFileTitle", wintypes.LPWSTR),
                ("nMaxFileTitle", wintypes.DWORD),
                ("lpstrInitialDir", wintypes.LPCWSTR),
                ("lpstrTitle", wintypes.LPCWSTR),
                ("Flags", wintypes.DWORD),
                ("nFileOffset", wintypes.WORD),
                ("nFileExtension", wintypes.WORD),
                ("lpstrDefExt", wintypes.LPCWSTR),
                ("lCustData", wintypes.LPARAM),
                ("lpfnHook", ctypes.c_void_p),
                ("lpTemplateName", wintypes.LPCWSTR),
                ("pvReserved", ctypes.c_void_p),
                ("dwReserved", wintypes.DWORD),
                ("FlagsEx", wintypes.DWORD),
            ]

        buf = ctypes.create_unicode_buffer(65536)
        ofn = OPENFILENAMEW()
        ofn.lStructSize = ctypes.sizeof(OPENFILENAMEW)
        ofn.lpstrFilter = "视频文件 (*.mp4;*.mkv;*.webm)\0*.mp4;*.mkv;*.webm\0所有文件 (*.*)\0*.*\0\0"
        ofn.lpstrFile = ctypes.cast(buf, wintypes.LPWSTR)
        ofn.nMaxFile = len(buf)
        initial = str(app_settings.get("recording_dir") or (DATA_DIR / "recordings"))
        if Path(initial).is_dir():
            ofn.lpstrInitialDir = initial
        ofn.lpstrTitle = "选择要上传到复盘房的视频"
        # OFN_EXPLORER | OFN_ALLOWMULTISELECT | OFN_FILEMUSTEXIST | OFN_NOCHANGEDIR
        ofn.Flags = 0x00080000 | 0x00000200 | 0x00001000 | 0x00000008
        if not ctypes.windll.comdlg32.GetOpenFileNameW(ctypes.byref(ofn)):
            return []
        parts = [p for p in buf[:].split("\0") if p]
        if not parts:
            return []
        if len(parts) == 1:
            return [parts[0]]
        folder = Path(parts[0])
        return [str(folder / name) for name in parts[1:]]
    return []


@bp.get("/review-room")
def page():
    svc = get_service()
    server_url = str(app_settings.get(SETTING_SERVER) or "")
    nickname = str(app_settings.get(SETTING_NICKNAME) or "")
    limit_gb = round(svc.cache.limit_bytes / (1024 ** 3), 2)
    return render_template(
        "review_room.html",
        private_build_tag=PRIVATE_BUILD_TAG,
        server_url=server_url,
        nickname=nickname,
        cache_limit_gb=limit_gb,
        initial_state=svc.state_view(),
    )


@bp.get("/review-room/api/state")
def api_state():
    if not _check_get_token():
        return jsonify(ok=False, error="无效的面板口令"), 403
    return jsonify(ok=True, **get_service().state_view())


@bp.post("/review-room/api/config")
def api_config():
    raw_server = str(request.form.get("server_url") or "").strip()
    raw_nick = str(request.form.get("nickname") or "").strip()[:32]
    raw_limit = str(request.form.get("cache_limit_gb") or "").strip()
    try:
        server_url = normalize_server_url(raw_server) if raw_server else ""
    except ValueError as exc:
        return jsonify(ok=False, error=str(exc)), 400
    app_settings.set_value(SETTING_SERVER, server_url)
    if raw_nick:
        app_settings.set_value(SETTING_NICKNAME, raw_nick)
    if raw_limit:
        try:
            gb = float(raw_limit)
            if not (0.25 <= gb <= 64):
                raise ValueError
            app_settings.set_value(SETTING_CACHE_LIMIT_GB, round(gb, 2))
        except ValueError:
            return jsonify(ok=False, error="缓存上限需在 0.25 到 64 GB 之间"), 400
    svc = get_service()
    return jsonify(
        ok=True,
        server_url=server_url,
        nickname=str(app_settings.get(SETTING_NICKNAME) or ""),
        cache=svc.cache.stats(),
    )


@bp.post("/review-room/api/session")
def api_session():
    try:
        payload = _form_json("payload") or {
            "server_url": request.form.get("server_url", ""),
            "room": request.form.get("room", ""),
            "member": request.form.get("member", ""),
            "token": request.form.get("room_token", ""),
            "pass": request.form.get("pass", ""),
            "name": request.form.get("name", ""),
            "invite": request.form.get("invite", ""),
        }
        state = get_service().set_session(payload)
        if payload.get("server_url"):
            app_settings.set_value(SETTING_SERVER, normalize_server_url(payload["server_url"]))
        if payload.get("name"):
            app_settings.set_value(SETTING_NICKNAME, str(payload["name"])[:32])
        return jsonify(ok=True, **state)
    except (ValueError, RuntimeError) as exc:
        return jsonify(ok=False, error=str(exc)), 400


@bp.post("/review-room/api/sync")
def api_sync():
    try:
        snapshot = _form_json("snapshot", {})
        if not isinstance(snapshot, dict):
            return jsonify(ok=False, error="快照格式错误"), 400
        state = get_service().sync_snapshot(snapshot)
        return jsonify(ok=True, **state)
    except (ValueError, RuntimeError) as exc:
        return jsonify(ok=False, error=str(exc)), 400


@bp.post("/review-room/api/pick-upload")
def api_pick_upload():
    svc = get_service()
    explicit = str(request.form.get("path") or "").strip()
    if explicit:
        paths = [explicit]
    else:
        paths = _pick_video_files_native()
    if not paths:
        return jsonify(ok=True, cancelled=True, results=[], **svc.state_view())
    results = []
    errors = []
    for p in paths:
        try:
            res = svc.upload_local_file(p)
            results.append(res)
        except Exception as exc:
            errors.append(f"{Path(p).name}：{exc}")
    return jsonify(
        ok=not errors or bool(results),
        cancelled=False,
        results=results,
        errors=errors,
        **svc.state_view(),
    ), (200 if results or not errors else 400)


@bp.post("/review-room/api/leave")
def api_leave():
    room_id = str(request.form.get("room") or "").strip() or None
    result = get_service().leave_room(room_id)
    return jsonify(ok=True, **result)


@bp.post("/review-room/api/cache/clear")
def api_cache_clear():
    svc = get_service()
    force = request.form.get("force") == "1"
    active_room = (svc.state_view().get("session") or {}).get("room")
    exclude = (active_room,) if active_room and not force else ()
    result = svc.cache.clear_all(exclude_rooms=exclude, force=force)
    return jsonify(ok=True, cleared=result, cache=svc.cache.stats())


class _ReleaseStream:
    """包装 WSGI 响应流，确保无论通过迭代结束、close() 还是 GC 回收都只释放一次读计数。"""

    def __init__(self, inner, on_release):
        self._inner = inner
        self._on_release = on_release
        self._released = False

    def _release(self):
        if not self._released:
            self._released = True
            self._on_release()

    def __iter__(self):
        try:
            yield from self._inner
        finally:
            self.close()

    def close(self):
        try:
            close_fn = getattr(self._inner, "close", None)
            if callable(close_fn):
                close_fn()
        finally:
            self._release()

    def __del__(self):
        self._release()


@bp.get("/review-room/media/<room_id>/<clip_id>")
def media(room_id: str, clip_id: str):
    if not _check_get_token():
        return jsonify(ok=False, error="无效的面板口令"), 403
    try:
        rid = sanitize_id(room_id, "room_id")
        cid = sanitize_id(clip_id, "clip_id")
    except ValueError as exc:
        return jsonify(ok=False, error=str(exc)), 400
    svc = get_service()
    started = time.perf_counter()
    path, is_cached = svc.resolve_media_path(rid, cid)
    if path is None or not path.is_file():
        return jsonify(ok=False, error="片段尚未缓存完成"), 404
    mime = mimetypes.guess_type(path.name)[0] or "video/mp4"
    if is_cached:
        svc.cache.acquire_reader(rid, cid)
    try:
        resp = send_file(path, mimetype=mime, conditional=True, max_age=0)
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        resp.headers["X-Evo-Range-Ms"] = f"{elapsed_ms:.2f}"
        if is_cached:
            released = False

            def release_once():
                nonlocal released
                if not released:
                    released = True
                    svc.cache.release_reader(rid, cid)

            resp.response = _ReleaseStream(resp.response, release_once)
            resp.call_on_close(release_once)
        return resp
    except Exception:
        if is_cached:
            svc.cache.release_reader(rid, cid)
        raise
