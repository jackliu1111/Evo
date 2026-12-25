"""复盘房功能页（私房分支独立模块）：页面路由、本地缓存管理、后台传输与 HTTP Range 播放接口。

设计原则：
- 不导入 panel_app，避免循环依赖
- 缓存与下载完全落在录像所在盘 `.apex-review-cache/`，彻底告别浏览器 OPFS
- 敏感服务器地址与房间信息均由用户在界面输入并存于本机 settings.json，不硬编码进仓库
"""

from __future__ import annotations

from collections import deque
import json
import os
import re
import secrets
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlparse

from flask import Blueprint, Response, current_app, jsonify, render_template, request, send_file

import app_settings
import evo_usage
import process_info
import recorder
from paths import DATA_DIR
from review_room_autocut import AutoCutController
from review_room_cache import (
    CACHE_DIR_NAME,
    DEFAULT_CACHE_LIMIT_BYTES,
    ReviewRoomCache,
    sanitize_id,
)
from review_room_client import ReviewRoomService, normalize_server_url
from review_room_ws import ReviewRoomWsBridge

PRIVATE_BUILD_TAG = "review-m3"
PRIVATE_DISABLE_OFFICIAL_UPDATES = True

MEDIA_MIME_TYPES = {
    ".mp4": "video/mp4",
    ".webm": "video/webm",
    ".mkv": "video/x-matroska",
}

SETTING_SERVER = "review_room_server"
SETTING_CACHE_LIMIT_GB = "review_room_cache_limit_gb"
SETTING_NICKNAME = "review_room_nickname"
SETTING_AUTOCUT_ENABLED = "review_room_autocut_enabled"
SETTING_AUTOCUT_EXPORT_MODE = "review_room_autocut_export_mode"
SETTING_BG_UNLOAD = "review_room_bg_unload"

bp = Blueprint("review_room", __name__)

_service_lock = threading.Lock()
_service: ReviewRoomService | None = None
_ws_bridge: ReviewRoomWsBridge | None = None
_autocut: AutoCutController | None = None
_hook_registered = False
_range_latencies_ms: deque[float] = deque(maxlen=200)
_REMOTE_PATH_RE = re.compile(r"^/api/(config|rooms(/[A-Za-z0-9_-]{1,64}/(join|leave))?)$")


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


def configured_autocut_enabled() -> bool:
    raw = app_settings.get(SETTING_AUTOCUT_ENABLED)
    return True if raw is None else bool(raw)


def configured_autocut_export_mode() -> str:
    raw = str(app_settings.get(SETTING_AUTOCUT_EXPORT_MODE) or "mix").strip().lower()
    return raw if raw in ("mix", "game") else "mix"


def configured_bg_unload() -> bool:
    raw = app_settings.get(SETTING_BG_UNLOAD)
    return True if raw is None else bool(raw)


def _recording_dir() -> Path:
    return Path(app_settings.get("recording_dir") or (DATA_DIR / "recordings"))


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


def get_ws_bridge() -> ReviewRoomWsBridge:
    global _ws_bridge
    with _service_lock:
        if _ws_bridge is None:
            _ws_bridge = ReviewRoomWsBridge()
        return _ws_bridge


def get_autocut() -> AutoCutController:
    global _autocut, _hook_registered
    svc = get_service()
    with _service_lock:
        if _autocut is None:
            _autocut = AutoCutController(
                svc,
                ffmpeg_finder=recorder.find_ffmpeg,
                recording_dir_getter=_recording_dir,
                data_dir=DATA_DIR,
            )
            _autocut.configure(
                enabled=configured_autocut_enabled(),
                export_mode=configured_autocut_export_mode(),
            )
        if not _hook_registered:
            # 生产模式下录屏跑在独立 evo-collect 子进程，由 evo_app 通过队列转发给 on_recording_saved；
            # 仅在同进程已加载 match_recording 时挂接进程内回调，避免托盘进程提前引入 numpy/OpenBLAS。
            mr = sys.modules.get("match_recording")
            if mr is not None and hasattr(mr, "register_recording_saved_listener"):
                mr.register_recording_saved_listener(on_recording_saved)
                _hook_registered = True
        return _autocut


def on_recording_saved(video_path: Path | str) -> dict | None:
    """接收 Evo 录屏落盘事件（同进程或跨进程队列转发），投递给后台自动剪辑队列。"""
    return get_autocut().on_recording_saved(video_path)


def _check_get_token() -> bool:
    expected = str(current_app.config.get("TOKEN") or "")
    got = str(request.headers.get("X-Evo-Token") or request.args.get("t") or "")
    return bool(expected) and secrets.compare_digest(got.encode(), expected.encode())


def _form_json(field: str, default=None):
    raw = request.form.get(field)
    if not raw:
        return default
    return json.loads(raw)


def _pick_video_files_native(*, title: str = "选择要上传到复盘房的视频", multi: bool = True) -> list[str]:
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
        initial = str(_recording_dir())
        if Path(initial).is_dir():
            ofn.lpstrInitialDir = initial
        ofn.lpstrTitle = title
        # OFN_EXPLORER | [OFN_ALLOWMULTISELECT] | OFN_FILEMUSTEXIST | OFN_NOCHANGEDIR
        ofn.Flags = 0x00080000 | (0x00000200 if multi else 0) | 0x00001000 | 0x00000008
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


def _percentile(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round((p / 100.0) * (len(ordered) - 1)))))
    return round(float(ordered[idx]), 2)


def _memory_payload(source: str, webview_mb: float, webview_procs: int, evo_mb: float) -> dict:
    return {
        "source": source,
        "webview2_mb": round(webview_mb, 1),
        "webview2_procs": webview_procs,
        "evo_mb": round(evo_mb, 1),
        "total_mb": round(evo_mb + webview_mb, 1),
    }


def _collect_memory_metrics() -> dict:
    """采样 Evo 自己进程树（托盘/面板、窗口、Evo 的 WebView2、ffmpeg、记录子进程）的内存占用（MB）。

    只统计 Evo 子树：系统里 Teams / Office / 小组件等无关的 msedgewebview2.exe 一律不算，
    否则「卸载前后 WebView2 内存」对比会被别人的进程淹没。
    优先 Windows 专用工作集（process_info，Proc.memory 已是 MB），跨平台兜底 psutil（同样只限自己的子树）。
    """
    my_pid = os.getpid()
    try:
        snap = process_info.snapshot()
        if snap and my_pid in snap:
            webview_mb = 0.0
            webview_procs = 0
            evo_mb = 0.0
            for pid in evo_usage.own_descendants(snap, my_pid):
                proc = snap[pid]
                mb = float(proc.memory or 0)
                if str(proc.name or "").lower() == "msedgewebview2.exe":
                    webview_mb += mb
                    webview_procs += 1
                else:
                    evo_mb += mb
            return _memory_payload("process_info", webview_mb, webview_procs, evo_mb)
    except Exception:
        pass
    try:
        import psutil

        me = psutil.Process(my_pid)
        mb_of = lambda info: getattr(info, "private", None) or info.rss  # noqa: E731
        evo_mb = mb_of(me.memory_info()) / (1024 * 1024)
        webview_mb = 0.0
        webview_procs = 0
        for child in me.children(recursive=True):
            try:
                name = (child.name() or "").lower()
                mb = mb_of(child.memory_info()) / (1024 * 1024)
            except psutil.Error:
                continue
            if name == "msedgewebview2.exe":
                webview_mb += mb
                webview_procs += 1
            else:
                evo_mb += mb
        return _memory_payload("psutil", webview_mb, webview_procs, evo_mb)
    except Exception:
        pass
    return _memory_payload("unavailable", 0.0, 0, 0.0)


_FOREGROUND_NAME_TTL_S = 5.0
_foreground_names: dict[int, tuple[str, float]] = {}
_foreground_lock = threading.Lock()


def _foreground_pid() -> int:
    """当前前台窗口所属进程号（只读 user32，不打开任何进程）；取不到返回 0。"""
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    hwnd = user32.GetForegroundWindow()
    if not hwnd:
        return 0
    pid = wintypes.DWORD(0)
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return int(pid.value)


def _process_name_of(pid: int) -> str:
    """单个进程号对应的小写进程名：走 process_info.snapshot（不打开进程、不碰游戏），并按 PID 短暂缓存。"""
    now = time.monotonic()
    with _foreground_lock:
        hit = _foreground_names.get(pid)
        if hit and now < hit[1]:
            return hit[0]
    proc = process_info.snapshot().get(pid)
    name = str(proc.name or "").lower() if proc is not None else ""
    with _foreground_lock:
        if len(_foreground_names) > 32:
            _foreground_names.clear()
        _foreground_names[pid] = (name, now + _FOREGROUND_NAME_TTL_S)
    return name


def _is_game_foreground() -> bool:
    """Apex 是否正是当前前台窗口（仅 Windows；其它平台恒为 False）。供后台轻量模式判断「玩家在打游戏」。"""
    if sys.platform != "win32":
        return False
    try:
        pid = _foreground_pid()
        if pid <= 0:
            return False
        import game_detect

        return _process_name_of(pid) in game_detect.GAME_PROCESSES
    except Exception:
        return False


@bp.get("/review-room")
def page():
    svc = get_service()
    ac = get_autocut()
    server_url = str(app_settings.get(SETTING_SERVER) or "")
    nickname = str(app_settings.get(SETTING_NICKNAME) or "")
    limit_gb = round(svc.cache.limit_bytes / (1024 ** 3), 2)
    return render_template(
        "review_room.html",
        private_build_tag=PRIVATE_BUILD_TAG,
        server_url=server_url,
        nickname=nickname,
        cache_limit_gb=limit_gb,
        autocut_enabled=ac.status()["enabled"],
        autocut_export_mode=ac.status()["export_mode"],
        bg_unload_enabled=configured_bg_unload(),
        initial_state=svc.state_view(),
    )


@bp.get("/review-room/api/state")
def api_state():
    if not _check_get_token():
        return jsonify(ok=False, error="无效的面板口令"), 403
    return jsonify(
        ok=True,
        **get_service().state_view(),
        autocut=get_autocut().status(),
        bg_unload=configured_bg_unload(),
        game_foreground=_is_game_foreground(),
    )


@bp.post("/review-room/api/autocut/config")
def api_autocut_config():
    ac = get_autocut()
    enabled_raw = request.form.get("enabled")
    export_mode = str(request.form.get("export_mode") or "").strip().lower()
    bg_unload_raw = request.form.get("bg_unload")

    enabled = None
    if enabled_raw is not None:
        enabled = enabled_raw in ("1", "true", "True", "on")
        app_settings.set_value(SETTING_AUTOCUT_ENABLED, enabled)
    if export_mode:
        if export_mode not in ("mix", "game"):
            return jsonify(ok=False, error="导出音轨仅支持 mix 或 game"), 400
        app_settings.set_value(SETTING_AUTOCUT_EXPORT_MODE, export_mode)
    if bg_unload_raw is not None:
        bg_unload = bg_unload_raw in ("1", "true", "True", "on")
        app_settings.set_value(SETTING_BG_UNLOAD, bg_unload)

    status = ac.configure(
        enabled=enabled,
        export_mode=export_mode or None,
    )
    return jsonify(ok=True, autocut=status, bg_unload=configured_bg_unload())


@bp.post("/review-room/api/autocut/run")
def api_autocut_run():
    ac = get_autocut()
    explicit = str(request.form.get("path") or "").strip()
    if explicit:
        paths = [explicit]
    else:
        paths = _pick_video_files_native(title="选择要自动剪辑并上传的录像", multi=False)
    if not paths:
        return jsonify(ok=True, cancelled=True, autocut=ac.status())
    try:
        job = ac.enqueue(paths[0], trigger="manual")
    except ValueError as exc:
        return jsonify(ok=False, error=str(exc)), 400
    return jsonify(ok=True, cancelled=False, job=job, autocut=ac.status())


@bp.get("/review-room/api/metrics")
def api_metrics():
    if not _check_get_token():
        return jsonify(ok=False, error="无效的面板口令"), 403
    latencies = list(_range_latencies_ms)
    svc = get_service()
    return jsonify(
        ok=True,
        ts=time.time(),
        build_tag=PRIVATE_BUILD_TAG,
        memory=_collect_memory_metrics(),
        game_foreground=_is_game_foreground(),
        range_ms={
            "count": len(latencies),
            "p50": _percentile(latencies, 50),
            "p95": _percentile(latencies, 95),
            "max": round(max(latencies), 2) if latencies else 0.0,
        },
        cache=svc.cache.stats(),
    )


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


@bp.post("/review-room/api/remote")
def api_remote():
    raw_server = str(request.form.get("server_url") or "").strip()
    path = str(request.form.get("path") or "").strip()
    method = str(request.form.get("method") or "GET").strip().upper()
    raw_body = request.form.get("body")
    auth_token = str(request.form.get("auth_token") or "").strip()

    try:
        server_url = normalize_server_url(raw_server)
    except ValueError as exc:
        return jsonify(ok=False, error=str(exc)), 400
    if not server_url:
        return jsonify(ok=False, error="缺少复盘房服务地址"), 400
    if not _REMOTE_PATH_RE.fullmatch(path):
        return jsonify(ok=False, error="不支持的远端接口路径"), 400
    if path == "/api/config" and method != "GET":
        return jsonify(ok=False, error="/api/config 仅支持 GET"), 400
    if path.startswith("/api/rooms") and method != "POST":
        return jsonify(ok=False, error="房间接口仅支持 POST"), 400

    parsed = urlparse(server_url)
    target_url = f"{parsed.scheme}://{parsed.netloc}{parsed.path.rstrip('/')}{path}"
    headers = {"Accept": "application/json"}
    data = None
    if raw_body is not None and raw_body != "":
        data = raw_body.encode("utf-8")
        headers["Content-Type"] = "application/json"
    elif method == "POST":
        data = b""
    if auth_token:
        headers["Authorization"] = f"Bearer {auth_token}"

    req = urllib.request.Request(target_url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=15.0) as resp:
            payload = resp.read()
            if resp.status == 204 or not payload:
                return "", 204
            ctype = resp.headers.get("Content-Type") or "application/json"
            return Response(payload, status=resp.status, content_type=ctype)
    except urllib.error.HTTPError as exc:
        try:
            payload = exc.read()
        except OSError:
            payload = b""
        if payload:
            ctype = (exc.headers.get("Content-Type") if exc.headers else None) or "application/json"
            return Response(payload, status=exc.code, content_type=ctype)
        return jsonify(ok=False, error=f"请求失败 ({exc.code})"), exc.code
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return jsonify(ok=False, error=f"无法连接复盘房服务端：{exc}"), 502


@bp.post("/review-room/api/ws-ticket")
def api_ws_ticket():
    raw_server = str(request.form.get("server_url") or "").strip()
    raw_room = str(request.form.get("room") or "").strip()
    try:
        server_url = normalize_server_url(raw_server)
        if not server_url:
            raise ValueError("缺少复盘房服务地址")
        room = sanitize_id(raw_room, "room_id")
    except ValueError as exc:
        return jsonify(ok=False, error=str(exc)), 400
    bridge = get_ws_bridge()
    ticket = bridge.issue_ticket(server_url, room)
    return jsonify(ok=True, ws_url=f"ws://127.0.0.1:{bridge.port}/?ticket={ticket}")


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
        return jsonify(ok=True, cancelled=True, queued=[], results=[], errors=[], **svc.state_view())
    sync_mode = request.form.get("sync") == "1"
    queued = []
    results = []
    errors = []
    for p in paths:
        try:
            if sync_mode:
                results.append(svc.upload_local_file(p))
            else:
                queued.append(svc.enqueue_local_upload(p))
        except Exception as exc:
            errors.append(f"{Path(p).name}：{exc}")
    has_any = bool(results or queued)
    return jsonify(
        ok=not errors or has_any,
        cancelled=False,
        queued=queued,
        results=results,
        errors=errors,
        **svc.state_view(),
    ), (200 if has_any or not errors else 400)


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
    path, is_cached = svc.resolve_media_and_acquire(rid, cid)
    if path is None:
        return jsonify(ok=False, error="片段尚未缓存完成"), 404
    try:
        if not path.is_file():
            if is_cached:
                svc.cache.release_reader(rid, cid)
            return jsonify(ok=False, error="片段尚未缓存完成"), 404
        mime = MEDIA_MIME_TYPES.get(path.suffix.lower(), "video/mp4")
        resp = send_file(path, mimetype=mime, conditional=True, max_age=0)
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        _range_latencies_ms.append(elapsed_ms)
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
