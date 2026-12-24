"""Evo 的软件窗口：用 Windows 自带的 WebView2（Edge 用的同一个组件）显示面板，深色自定义标题栏。

托盘程序在单独的进程里运行它（见 evo_app.py 的 PanelServer）：关掉窗口，这个进程就退出，内存全部还给系统。
窗口去掉了 Windows 自带的标题栏和边框（frameless），所以：
- 标题栏是面板网页顶部的一条（panel/templates/base.html，只在 Evo 窗口里显示）
- 在标题栏按下鼠标时，告诉 Windows"用户按住了标题栏"，拖动交给 Windows 处理，手感和普通窗口一样；
  四边和四角的细条同理，交给 Windows 改大小
- 最小化 / 最大化 / 关闭是网页里的按钮，通过 window.pywebview.api 调用下面的 WindowApi
- 去掉边框时 Windows 窗体顺带拿掉了系统菜单、标题栏样式和最小化标记（反馈版 #61）。
  在窗口显示前加回这几个样式，再接住 WM_NCCALCSIZE 让标题栏和边框不占地方（_native_frame）
- 网页里的视频全屏（录像、看直播）时窗口撑满整块显示器，退出时回到原样（WindowApi._set_fullscreen；pywebview 自己不管）
- 网页画出来之前先盖着启动画面（splash.py），网页画好了调 WindowApi.page_shown 拿掉

单独试：python code/app_window.py http://127.0.0.1:5000/   （先另外启动面板：python code/panel_app.py --no-browser）
"""

import base64
import ctypes
import logging
import sys
import threading
from ctypes import wintypes
from pathlib import Path
from urllib.parse import urlsplit

import webview

import app_settings
import process_info
import splash
import storage
import webview2
from paths import DATA_DIR

INIT_TIMEOUT_SECONDS = 25.0
SUSPEND_DELAY_SECONDS = 20.0


def _is_watch_url(url):
    path = (urlsplit(str(url or "")).path or "").lower()
    return "/watch" in path or path.rstrip("/") == "/esports/streamers"


def _is_live_room_url(url):
    path = (urlsplit(str(url or "")).path or "").lower().rstrip("/")
    return path == "/review-room" or path.startswith("/review-room/")


class WebView2InitError(RuntimeError):
    """WebView2 内核初始化失败或超时，需要关闭黑屏窗体并由托盘进程自愈或兜底。"""

    def __init__(self, message, *, timeout=False):
        super().__init__(message)
        self.timeout = bool(timeout)

USER_AGENT = (f"Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
              f"EvoApp/{storage.APP_VERSION}")  # 面板网页看到 EvoApp，就显示自定义标题栏
WM_NCLBUTTONDOWN = 0x00A1
HIT = {"caption": 2, "left": 10, "right": 11, "top": 12, "topleft": 13, "topright": 14,
       "bottom": 15, "bottomleft": 16, "bottomright": 17}

GWL_STYLE = -16
WS_CAPTION = 0x00C00000  # 有它 Windows 才放最小化 / 还原的动画
WS_SYSMENU = 0x00080000  # Windows 要求最小化标记和系统菜单样式一起设置
WS_THICKFRAME = 0x00040000  # 带 WS_CAPTION 时必须含它，WM_NCLBUTTONDOWN 边缘缩放才会被 Windows 接受
WS_MINIMIZEBOX = 0x00020000
NATIVE_STYLE = WS_CAPTION | WS_SYSMENU | WS_THICKFRAME | WS_MINIMIZEBOX
WM_STYLECHANGING = 0x007C
WM_NCDESTROY = 0x0082
WM_NCCALCSIZE = 0x0083
SWP_FRAME = 0x0020 | 0x0001 | 0x0002 | 0x0004 | 0x0010  # FRAMECHANGED，不动大小、位置、前后、焦点
SW_RESTORE = 9
FLASHW_STOP = 0
FRAME_SUBCLASS_ID = 61
PANEL_CONNECTION_ERRORS = {"ServerUnreachable", "Timeout", "ConnectionAborted", "ConnectionReset", "Disconnected", "CannotConnect"}

_user32 = ctypes.WinDLL("user32")
_user32.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
_user32.SendMessageW.restype = ctypes.c_ssize_t
_user32.GetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int]
_user32.GetWindowLongPtrW.restype = ctypes.c_ssize_t
_user32.SetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t]
_user32.SetWindowLongPtrW.restype = ctypes.c_ssize_t
_user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                 wintypes.UINT]
_user32.IsIconic.argtypes = [wintypes.HWND]
_user32.IsZoomed.argtypes = [wintypes.HWND]
_user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
_user32.SetForegroundWindow.argtypes = [wintypes.HWND]
_user32.MonitorFromRect.argtypes = [ctypes.POINTER(wintypes.RECT), wintypes.DWORD]
_user32.MonitorFromRect.restype = wintypes.HANDLE
_user32.GetMonitorInfoW.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
_comctl32 = ctypes.WinDLL("comctl32")
_SUBCLASSPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM,
                                   ctypes.c_size_t, ctypes.c_size_t)
_comctl32.SetWindowSubclass.argtypes = [wintypes.HWND, _SUBCLASSPROC, ctypes.c_size_t, ctypes.c_size_t]
_comctl32.RemoveWindowSubclass.argtypes = [wintypes.HWND, _SUBCLASSPROC, ctypes.c_size_t]
_comctl32.DefSubclassProc.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
_comctl32.DefSubclassProc.restype = ctypes.c_ssize_t
_dwmapi = ctypes.WinDLL("dwmapi")


class _NcCalcSizeParams(ctypes.Structure):
    _fields_ = [("rgrc", wintypes.RECT * 3), ("lppos", ctypes.c_void_p)]


class _MonitorInfo(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT), ("rcWork", wintypes.RECT),
                ("dwFlags", wintypes.DWORD)]


class _FlashInfo(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.UINT), ("hwnd", wintypes.HWND), ("dwFlags", wintypes.DWORD),
                ("uCount", wintypes.UINT), ("dwTimeout", wintypes.DWORD)]


_user32.FlashWindowEx.argtypes = [ctypes.POINTER(_FlashInfo)]


class WindowApi:
    """窗口桥接实现与内部状态。pywebview 会反射暴露下划线前缀成员，因此必须由 run() 通过显式白名单闭包门面导出公开桥接方法。"""

    def __init__(self, url=""):
        self._window = None
        panel_url = urlsplit(url)
        self._panel_origin = None
        if panel_url.scheme == "http" and panel_url.hostname in ("127.0.0.1", "localhost"):
            self._panel_origin = panel_url.netloc
        self._retry_panel = False
        self._before_fullscreen = None  # 网页里的视频全屏之前窗口的样子：(WindowState, 平常的位置和大小)
        self._fullscreen_hooked = False
        self._resource_hooks_detached = False
        self._memory_low = None
        self._window_inactive = False
        self._synced_window_state = None
        self._memory_target_unsupported = False
        self._suspend_timer = None
        self._suspend_lock = threading.Lock()
        self._suspend_gen = 0
        self._suspended = False
        self._wv_hidden_for_suspend = False
        self._suspend_unsupported = False
        self._settings_configured = False
        self._splash = None
        self._core_ready = threading.Event()
        self._init_error = None
        self._init_timeout = False
        self._init_lock = threading.Lock()
        self._watchdog = None

    def _form(self):
        return self._window.native  # WinForms 的窗口对象

    def _on_ui(self, func):
        """在窗口自己的线程里执行（WinForms 要求窗口操作都在这个线程里做）。"""
        from System import Action

        self._form().Invoke(Action(func))

    def _maximized(self):
        from System.Windows.Forms import FormWindowState

        return self._form().WindowState == FormWindowState.Maximized

    def _nc_button_down(self, where):
        """告诉 Windows：用户在标题栏 / 某条边上按下了鼠标。接下来的拖动由 Windows 接管。"""
        form = self._form()

        def go():
            _user32.ReleaseCapture()
            _user32.SendMessageW(form.Handle.ToInt64(), WM_NCLBUTTONDOWN, HIT[where], 0)

        self._on_ui(go)

    def begin_drag(self):
        if not self._maximized():  # 最大化时不能拖
            self._nc_button_down("caption")

    def begin_resize(self, edge):
        if edge in HIT and edge != "caption" and not self._maximized():
            self._nc_button_down(edge)

    def toggle_maximize(self):
        def go():
            from System.Drawing import Rectangle
            from System.Windows.Forms import FormWindowState, Screen

            form = self._form()
            if form.WindowState == FormWindowState.Maximized:
                form.WindowState = FormWindowState.Normal
            else:
                # 没有边框的窗口最大化时会盖住任务栏：限定在屏幕的工作区里（坐标相对于这块屏幕）
                screen = Screen.FromHandle(form.Handle)
                area, bounds = screen.WorkingArea, screen.Bounds
                form.MaximizedBounds = Rectangle(area.X - bounds.X, area.Y - bounds.Y, area.Width, area.Height)
                form.WindowState = FormWindowState.Maximized
            _native_frame(form)  # 窗体换状态时可能重算样式：再补一次

        self._on_ui(go)
        return self._maximized()

    def is_maximized(self):
        return self._maximized()

    def _set_fullscreen(self, on):
        """网页里的东西全屏 / 退出全屏（录像、看直播的全屏按钮，网页的 Fullscreen API；2026-11-21 用户要的"真全屏"）。
        pywebview 不管 WebView2 的这个事件，网页全屏只铺满 Evo 窗口里那一块。这里接住它：全屏时窗口撑满所在的整块显示器
        （盖住任务栏，四角改直角），退出时（Esc、再点全屏按钮）回到原来的位置和大小，原来是最大化的就回到最大化。
        在窗口自己的线程里调（WebView2 的事件本来就在这个线程里）。"""
        from System.Windows.Forms import FormWindowState, Screen

        form = self._form()
        if on and self._before_fullscreen is None:
            maximized = form.WindowState == FormWindowState.Maximized
            self._before_fullscreen = (form.WindowState, form.RestoreBounds if maximized else form.Bounds)
            form.WindowState = FormWindowState.Normal
            form.Bounds = Screen.FromHandle(form.Handle).Bounds
            _set_corners(form, 1)  # DWMWCP_DONOTROUND：铺满屏幕时不要圆角
            form.Activate()
        elif not on and self._before_fullscreen is not None:
            state, bounds = self._before_fullscreen
            self._before_fullscreen = None
            _set_corners(form, 2)
            form.WindowState = FormWindowState.Normal  # 先回到普通状态，位置和大小才设得上
            form.Bounds = bounds
            if state == FormWindowState.Maximized:
                form.WindowState = FormWindowState.Maximized  # MaximizedBounds 还是工作区（toggle_maximize 设的），不盖任务栏
        _native_frame(form)

    def _detach_unused_resource_hooks(self, core=None):
        """pywebview 默认给所有资源（*）挂了同步 CLR WebResourceRequested/Response 回调；Evo 不用它们，
        卸掉避免切页时每个 CSS/图片请求都阻塞窗口 UI 线程。在窗口线程里调。"""
        if self._resource_hooks_detached:
            return
        browser = getattr(self._form(), "browser", None)
        wv = getattr(browser, "webview", None)
        core = core or getattr(wv, "CoreWebView2", None)
        if core is None:
            return
        try:
            core.WebResourceRequested -= browser.on_web_resource_request
            core.WebResourceResponseReceived -= browser.on_web_resource_response
            from Microsoft.Web.WebView2.Core import CoreWebView2WebResourceContext

            core.RemoveWebResourceRequestedFilter("*", CoreWebView2WebResourceContext.All)
        except Exception:  # noqa: BLE001 不同版本 pywebview 签名变化时静默退回默认行为
            pass
        self._resource_hooks_detached = True

    def _configure_settings(self, core=None):
        """关闭窗口面板用不到的 WebView2 内置功能 仅在窗口线程配置一次。"""
        if self._settings_configured:
            return
        if core is None:
            if self._window is None or getattr(self._window, "native", None) is None:
                return
            browser = getattr(self._form(), "browser", None)
            wv = getattr(browser, "webview", None)
            core = getattr(wv, "CoreWebView2", None)
        settings = getattr(core, "Settings", None) if core is not None else None
        if settings is None:
            return
        for attr in (
            "IsStatusBarEnabled",
            "AreDefaultScriptDialogsEnabled",
            "IsSwipeNavigationEnabled",
            "IsPinchZoomEnabled",
        ):
            try:
                setattr(settings, attr, False)
            except Exception:  # noqa: BLE001 旧版运行时缺省单个设置项时继续配置其余项
                pass
        self._settings_configured = True

    def _webview_control(self):
        if self._window is None or getattr(self._window, "native", None) is None:
            return None
        form = self._form()
        if getattr(form, "IsDisposed", False) or getattr(form, "Disposing", False):
            return None
        return getattr(getattr(form, "browser", None), "webview", None)

    def _restore_wv_visible(self, wv=None):
        if not self._wv_hidden_for_suspend:
            return
        wv = wv or self._webview_control()
        if wv is not None:
            try:
                wv.Visible = True
            except Exception:  # noqa: BLE001 控件已销毁时忽略可见性恢复失败
                pass
        self._wv_hidden_for_suspend = False

    def _handle_suspend_error(self, exc, wv=None):
        self._restore_wv_visible(wv)
        if isinstance(exc, (AttributeError, NotImplementedError)) or "0x80004001" in str(exc).lower():
            self._suspend_unsupported = True
            logging.getLogger("evo").info("WebView2 不支持后台挂起，已跳过：%s", exc)
        else:
            logging.getLogger("evo").info("WebView2 后台挂起未完成：%s", exc)

    def _cancel_suspend_timer(self):
        with self._suspend_lock:
            self._suspend_gen += 1
            timer, self._suspend_timer = self._suspend_timer, None
        if timer is not None:
            timer.cancel()

    def _schedule_suspend(self, delay=None):
        if self._suspend_unsupported:
            return
        wait = SUSPEND_DELAY_SECONDS if delay is None else delay
        with self._suspend_lock:
            self._suspend_gen += 1
            gen = self._suspend_gen
            timer = threading.Timer(wait, self._run_delayed_suspend, args=(gen,))
            timer.daemon = True
            old, self._suspend_timer = self._suspend_timer, timer
        if old is not None:
            old.cancel()
        timer.start()

    def _resume_if_suspended(self, core=None):
        self._cancel_suspend_timer()
        wv = self._webview_control()
        if core is None and wv is not None:
            core = getattr(wv, "CoreWebView2", None)
        if core is not None and (self._suspended or bool(getattr(core, "IsSuspended", False))):
            try:
                core.Resume()
            except Exception as e:  # noqa: BLE001 恢复渲染进程失败不崩窗 仅记日志
                logging.getLogger("evo").info("WebView2 恢复渲染进程失败：%s", e)
            self._suspended = False
        elif core is not None:
            self._suspended = False
        self._restore_wv_visible(wv)

    def _run_delayed_suspend(self, gen=None):
        if self._window is None:
            return
        events = getattr(self._window, "events", None)
        closed = getattr(events, "closed", None)
        if closed is not None and closed.is_set():
            return
        with self._suspend_lock:
            if gen is not None and gen != self._suspend_gen:
                return
        try:
            self._on_ui(lambda: self._try_suspend_on_ui(gen=gen))
        except Exception:  # noqa: BLE001 窗口已销毁或句柄失效时静默退出
            pass

    def _try_suspend_on_ui(self, core=None, gen=None):
        if self._suspend_unsupported or self._window is None:
            return
        with self._suspend_lock:
            if gen is not None and gen != self._suspend_gen:
                return
        form = self._form()
        if getattr(form, "IsDisposed", False) or getattr(form, "Disposing", False):
            return
        from System.Windows.Forms import FormWindowState

        if getattr(form, "WindowState", None) != FormWindowState.Minimized:
            return
        wv = self._webview_control()
        core = core or (getattr(wv, "CoreWebView2", None) if wv is not None else None)
        if core is None:
            return
        url = str(getattr(core, "Source", "") or "")
        if _is_watch_url(url) or _is_live_room_url(url) or bool(getattr(core, "IsDocumentPlayingAudio", False)):
            return
        if self._suspended or bool(getattr(core, "IsSuspended", False)):
            self._suspended = True
            return
        # 此处有意为之 WebView2 要求先隐藏控件使控制器 IsVisible 为 False 再调用 TrySuspendAsync
        if wv is not None and getattr(wv, "Visible", True):
            try:
                wv.Visible = False
                self._wv_hidden_for_suspend = True
            except Exception as e:  # noqa: BLE001 隐藏控件失败时放弃挂起避免触发无效状态异常
                self._handle_suspend_error(e, wv)
                return
        try:
            task = core.TrySuspendAsync()
        except Exception as e:  # noqa: BLE001 同步调用失败时恢复可见性并按错误类型决定是否熔断
            self._handle_suspend_error(e, wv)
            return
        if task is not None and hasattr(task, "GetAwaiter"):
            try:
                from System import Action

                awaiter = task.GetAwaiter()

                def finish():
                    try:
                        ok = bool(awaiter.GetResult())
                    except Exception as exc:  # noqa: BLE001 观察异步挂起异常并恢复控件可见性
                        self._handle_suspend_error(exc, wv)
                        return
                    with self._suspend_lock:
                        stale = gen is not None and gen != self._suspend_gen
                    if stale:
                        if ok:
                            try:
                                core.Resume()
                            except Exception as exc:  # noqa: BLE001 竞态还原补发恢复失败仅记日志
                                logging.getLogger("evo").info("WebView2 竞态恢复失败：%s", exc)
                        self._restore_wv_visible(wv)
                        return
                    if ok:
                        self._suspended = True
                    else:
                        self._restore_wv_visible(wv)

                awaiter.OnCompleted(Action(finish))
            except Exception as e:  # noqa: BLE001 挂接异步回调失败时恢复可见性不悬空状态
                self._handle_suspend_error(e, wv)
            return
        ok = True if task is None else bool(task)
        if ok:
            self._suspended = True
        else:
            self._restore_wv_visible(wv)

    def _sync_memory_target(self, core=None, *, force=False):
        """最小化或切出后台失焦时切换低内存水位；最小化时按条件延迟挂起非直播/非复盘房页，还原时恢复。在窗口线程里调。"""
        form = self._form()
        if getattr(form, "IsDisposed", False) or getattr(form, "Disposing", False):
            return
        state = getattr(form, "WindowState", None)
        from System.Windows.Forms import FormWindowState

        minimized = state == FormWindowState.Minimized
        low = minimized or self._window_inactive
        if (
            core is None
            and not force
            and self._synced_window_state is not None
            and state == self._synced_window_state
            and self._memory_low is low
        ):
            return
        browser = getattr(form, "browser", None)
        wv = getattr(browser, "webview", None)
        core = core or getattr(wv, "CoreWebView2", None)
        if core is None:
            return
        if not self._memory_target_unsupported:
            try:
                from Microsoft.Web.WebView2.Core import CoreWebView2MemoryUsageTargetLevel

                if self._memory_low is not low:
                    # 此处有意为之 内存水位与条件挂起解耦 直播、复盘房与有声页仅降水位不挂起
                    core.MemoryUsageTargetLevel = (
                        CoreWebView2MemoryUsageTargetLevel.Low if low else CoreWebView2MemoryUsageTargetLevel.Normal
                    )
                    self._memory_low = low
            except Exception as e:  # noqa: BLE001 旧版 WebView2 运行时抛出 COM 或 NotImplemented 异常时熔断重试并记一次日志
                self._memory_target_unsupported = True
                logging.getLogger("evo").info("WebView2 不支持低内存水位切换，已跳过：%s", e)
        self._synced_window_state = state
        if minimized:
            self._schedule_suspend()
        else:
            self._resume_if_suspended(core)

    def _on_resize(self, _sender, _args):
        self._sync_memory_target()

    def _on_deactivate(self, _sender, _args):
        self._window_inactive = True
        self._sync_memory_target(force=True)

    def _on_activated(self, _sender, _args):
        self._window_inactive = False
        self._sync_memory_target(force=True)

    def _cancel_watchdog(self):
        with self._init_lock:
            timer, self._watchdog = self._watchdog, None
        if timer is not None:
            timer.cancel()

    def _start_watchdog(self, timeout=INIT_TIMEOUT_SECONDS):
        self._cancel_watchdog()
        timer = threading.Timer(timeout, self._on_init_timeout)
        timer.daemon = True
        with self._init_lock:
            self._watchdog = timer
        timer.start()

    def _mark_ready(self):
        """在锁内原子标记内核就绪并取消看门狗，防止超时与就绪回调竞态。"""
        with self._init_lock:
            if self._init_error is not None:
                return False
            self._core_ready.set()
            timer, self._watchdog = self._watchdog, None
        if timer is not None:
            timer.cancel()
        return True

    def _fail_init(self, reason, *, abort_if_ready=False, timeout=False):
        """初始化失败或超时后立即退出黑屏窗体，向托盘交还控制权。"""
        with self._init_lock:
            if self._init_error is not None or (abort_if_ready and self._core_ready.is_set()):
                return
            self._init_error = reason
            self._init_timeout = bool(timeout)
            timer, self._watchdog = self._watchdog, None
        if timer is not None:
            timer.cancel()
        logging.getLogger("evo").error("%s", reason)
        if self._splash is not None:
            try:
                self._splash.remove()
            except Exception:  # noqa: BLE001 关闭失败窗体时不让启动画面异常阻断退出
                pass

        def close_window():
            if self._window is not None:
                self._window.destroy()

        try:
            self._on_ui(close_window)
        except Exception:  # noqa: BLE001 窗体句柄未就绪时直接回退 destroy
            try:
                close_window()
            except Exception:  # noqa: BLE001 窗体已释放忽略
                pass

    def _on_init_timeout(self):
        if self._window is not None:
            events = getattr(self._window, "events", None)
            closed = getattr(events, "closed", None)
            if closed is not None and closed.is_set():
                return
        self._fail_init(f"WebView2 初始化超时（超过 {INIT_TIMEOUT_SECONDS:g} 秒未就绪）", abort_if_ready=True, timeout=True)

    def _on_core_ready(self, sender, args):
        if not getattr(args, "IsSuccess", True):
            exc = getattr(args, "InitializationException", None)
            detail = f"WebView2 初始化失败：{exc}" if exc else "WebView2 初始化失败（IsSuccess=False）"
            self._fail_init(detail)
            return
        if not self._mark_ready():
            return
        core = getattr(sender, "CoreWebView2", None)
        self._detach_unused_resource_hooks(core)
        self._configure_settings(core)
        self._sync_memory_target(core)
        if core is not None and not self._fullscreen_hooked:
            try:
                core.ContainsFullScreenElementChanged += self._on_fullscreen_changed
                self._fullscreen_hooked = True
            except Exception:  # noqa: BLE001
                pass

    def _hook_fullscreen(self):
        """网页加载好以后（WebView2 已经建好）挂上全屏事件，只挂一次。CoreWebView2 只能在窗口线程里碰。"""
        if self._fullscreen_hooked and self._resource_hooks_detached and self._settings_configured:
            return

        def go():
            core = self._form().browser.webview.CoreWebView2
            if core is None:
                return
            self._detach_unused_resource_hooks(core)
            self._configure_settings(core)
            if not self._fullscreen_hooked:
                core.ContainsFullScreenElementChanged += self._on_fullscreen_changed
                self._fullscreen_hooked = True

        self._on_ui(go)

    def _on_fullscreen_changed(self, sender, args):
        try:
            self._set_fullscreen(bool(sender.ContainsFullScreenElement))
        except Exception:  # noqa: BLE001 出错时宁可不全屏，也不能让窗口跟着崩
            pass

    def platform_login(self, platform, token):
        """看直播页点"登录斗鱼看原画"：另开一个小窗口显示平台官方的登录页（login_window.py）。返回开了没有。
        开哪个网页由配置定（不听页面的）；登录凭证由这个进程直接交给本机的面板，不经过页面里的脚本。"""
        import login_window

        try:
            return bool(login_window.open_login(self._window, str(platform), str(token)))
        except Exception:  # noqa: BLE001 开不了（浏览器组件出了错）：页面会说没打开
            return False

    def page_shown(self, theme=None):
        """网页画好了（base.html，每个页面都调）：拿掉启动画面（splash.py），顺便记下现在选的主题。"""
        if self._splash is not None:
            self._splash.remove()
        self.remember_theme(theme)

    def remember_theme(self, theme):
        """记下面板选的主题（dark / light / system），下次打开窗口时启动画面和底色用一样的颜色。
        只在变了的时候写 settings.json（托盘进程也写这个文件，少写一次就少一次撞上的机会）。"""
        if theme in splash.THEME_CHOICES:
            if app_settings.get("window_theme") != theme:
                app_settings.set_value("window_theme", theme)
            self._sync_background(theme)

    def _sync_background(self, theme):
        """切换深浅主题时同步窗口和 WebView2 底色，避免后续切页闪旧主题颜色。"""
        if self._window is None or getattr(self._window, "native", None) is None:
            return
        bg = splash.THEMES[splash.resolve_theme(theme)]["bg"]

        def go():
            from System.Drawing import ColorTranslator

            form = self._form()
            color = ColorTranslator.FromHtml(bg)
            form.BackColor = color
            wv = getattr(getattr(form, "browser", None), "webview", None)
            if wv is not None:
                wv.DefaultBackgroundColor = color

        try:
            self._on_ui(go)
        except Exception:  # noqa: BLE001 窗口已关闭或测试桩对象无 WinForms 句柄
            pass

    def minimize(self):
        self._window.minimize()

    def close(self):
        self._window.destroy()

    def pick_folder(self, start=""):
        """设置页"更改位置"的"浏览…"（data_move.py）：弹出 Windows 选文件夹的对话框，返回选的文件夹，没选返回 None。"""
        chosen = self._window.create_file_dialog(webview.FileDialog.FOLDER, directory=start or "")
        return chosen[0] if chosen else None

    def save_image(self, filename, data_url):
        """分享战绩的"保存图片…"（panel/templates/_share.html）：弹出 Windows 的"另存为"，默认放在"图片"文件夹，
        把网页上画好的 PNG 存到选的位置。返回存好的路径；取消了返回 None。只接受 PNG。"""
        data = _png_bytes(data_url)
        pictures = Path.home() / "Pictures"
        chosen = self._window.create_file_dialog(
            webview.FileDialog.SAVE, directory=str(pictures) if pictures.is_dir() else "",
            save_filename=Path(filename).name, file_types=("PNG 图片 (*.png)",))
        if not chosen:
            return None
        path = Path(chosen[0] if isinstance(chosen, (list, tuple)) else chosen)
        if path.suffix.lower() != ".png":
            path = path.with_name(path.name + ".png")
        path.write_bytes(data)
        return str(path)

    def allow_foreground(self):
        """点"安装并重新启动""数据搬好后重新打开"时调用（base.html）：允许接下来新打开的 Evo 把窗口放到最前、拿到焦点。
        Windows 只让刚被点过的程序这样做，新 Evo 是后台打开的，没有这个许可窗口会被别的程序挡住。"""
        _user32.AllowSetForegroundWindow(-1)  # ASFW_ANY：到用户下一次按键、点鼠标为止

    def _on_navigation_starting(self, sender, args):
        self._retry_panel = False
        self._cancel_suspend_timer()

    def _on_navigation_completed(self, sender, args):
        self._retry_panel = False
        if not args.IsSuccess and str(args.WebErrorStatus) in PANEL_CONNECTION_ERRORS:
            source = sender.Source
            self._retry_panel = source is not None and source.Scheme == "http" and source.Authority == self._panel_origin

    def _bring_to_front(self):
        def go():
            self._resume_if_suspended()
            form = self._form()
            hwnd = form.Handle.ToInt64()
            if _user32.IsIconic(hwnd):
                _user32.ShowWindow(hwnd, SW_RESTORE)  # Windows 会恢复成最小化前的普通或最大化状态
            elif not form.Visible:
                form.Show()
            if not _user32.SetForegroundWindow(hwnd):
                # 用户已经切走或 Windows 拒绝激活时，清掉系统留下的任务栏提示。
                info = _FlashInfo(ctypes.sizeof(_FlashInfo), hwnd, FLASHW_STOP)
                _user32.FlashWindowEx(ctypes.byref(info))
            if self._retry_panel:
                # 只有上一次本机面板导航因连接失败才重新加载，正常唤回保留正在看的页面。
                self._retry_panel = False
                form.browser.webview.Reload()

        self._on_ui(go)


_PUBLIC_JS_API_METHODS = (
    "begin_drag",
    "begin_resize",
    "toggle_maximize",
    "is_maximized",
    "platform_login",
    "page_shown",
    "remember_theme",
    "minimize",
    "close",
    "pick_folder",
    "save_image",
    "allow_foreground",
)


def _build_js_api_facade(api):
    """构造无实例字典的闭包门面，仅向 pywebview 暴露显式白名单公开方法。"""
    for name in _PUBLIC_JS_API_METHODS:
        if not callable(getattr(api, name, None)):
            raise AttributeError(f"WindowApi 缺少公开桥接方法：{name}")

    class _WindowJsApiFacade:
        __slots__ = ()

        def begin_drag(self):
            return api.begin_drag()

        def begin_resize(self, edge):
            return api.begin_resize(edge)

        def toggle_maximize(self):
            return api.toggle_maximize()

        def is_maximized(self):
            return api.is_maximized()

        def platform_login(self, platform, token):
            return api.platform_login(platform, token)

        def page_shown(self, theme=None):
            return api.page_shown(theme)

        def remember_theme(self, theme):
            return api.remember_theme(theme)

        def minimize(self):
            return api.minimize()

        def close(self):
            return api.close()

        def pick_folder(self, start=""):
            return api.pick_folder(start)

        def save_image(self, filename, data_url):
            return api.save_image(filename, data_url)

        def allow_foreground(self):
            return api.allow_foreground()

    return _WindowJsApiFacade()


PNG_PREFIX = "data:image/png;base64,"
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


def _png_bytes(data_url):
    """网页传来的 data:image/png;base64,... → PNG 文件的内容。不是 PNG 就报错（这个口子只用来存分享图片）。"""
    if not isinstance(data_url, str) or not data_url.startswith(PNG_PREFIX):
        raise ValueError("不是 PNG 图片")
    data = base64.b64decode(data_url[len(PNG_PREFIX):], validate=True)
    if not data.startswith(PNG_SIGNATURE):
        raise ValueError("不是 PNG 图片")
    return data


def _set_corners(form, preference):
    """Windows 11 的窗口四角：2 = 圆角（DWMWCP_ROUND），1 = 直角（DWMWCP_DONOTROUND）。旧版 Windows 不支持就算了。"""
    hwnd = wintypes.HWND(form.Handle.ToInt64())
    value = ctypes.c_int(preference)
    _dwmapi.DwmSetWindowAttribute(hwnd, 33, ctypes.byref(value), ctypes.sizeof(value))


@_SUBCLASSPROC
def _frame_proc(hwnd, msg, wparam, lparam, _id, _data):
    """Evo 窗口收到的系统消息先过这里（_native_frame 挂上的）。管两件事：WM_NCCALCSIZE 让标题栏和边框不占地方，整个窗口都是网页；
    WM_STYLECHANGING 让 _native_frame 加的样式冲不掉。"""
    if msg == WM_NCCALCSIZE and wparam:
        if _user32.IsZoomed(hwnd):  # 最大化时有标题栏样式的窗口会往屏幕外多出一圈边框：网页只占这块屏幕的工作区（不盖任务栏）
            params = _NcCalcSizeParams.from_address(lparam)
            # 还原过程中句柄可能仍指向窗口最小化前的位置。用 Windows 这次要放窗口的位置选屏幕。
            monitor = _user32.MonitorFromRect(ctypes.byref(params.rgrc[0]), 2)  # 2：最近的那块屏幕
            info = _MonitorInfo(cbSize=ctypes.sizeof(_MonitorInfo))
            if _user32.GetMonitorInfoW(monitor, ctypes.byref(info)):
                params.rgrc[0] = info.rcWork
        return 0
    if msg == WM_STYLECHANGING and lparam and (wparam & 0xFFFFFFFF) == (GWL_STYLE & 0xFFFFFFFF):
        # 谁要改窗口样式（WinForms 的 UpdateStyles() 会整体写回去），写进去之前先把这几个位补上，就冲不掉了
        wintypes.DWORD.from_address(lparam + 4).value |= NATIVE_STYLE  # STYLESTRUCT：旧样式、新样式各 4 字节
    if msg == WM_NCDESTROY:
        _comctl32.RemoveWindowSubclass(hwnd, _frame_proc, FRAME_SUBCLASS_ID)
    return _comctl32.DefSubclassProc(hwnd, msg, wparam, lparam)


def _native_frame(form):
    """点任务栏上的 Evo 图标能把窗口缩下去、再点放回来，带 Windows 自己的动画（反馈版 #61）。在窗口线程里调。
    WS_CAPTION 让 Windows 播放最小化和还原动画，WS_SYSMENU 和 WS_MINIMIZEBOX 一起提供系统最小化命令。
    _frame_proc 让这些样式的标题栏和边框不占地方，Evo 继续使用自己的标题栏。
    窗体换状态时可能重算样式，最大化、视频全屏以后再调一次（已经有了就不动）。"""
    hwnd = wintypes.HWND(form.Handle.ToInt64())
    _comctl32.SetWindowSubclass(hwnd, _frame_proc, FRAME_SUBCLASS_ID, 0)  # 已经挂过的再挂一次只是更新，不会挂两层
    style = _user32.GetWindowLongPtrW(hwnd, GWL_STYLE)
    if style and (style & NATIVE_STYLE) != NATIVE_STYLE:
        _user32.SetWindowLongPtrW(hwnd, GWL_STYLE, style | NATIVE_STYLE)
        _user32.SetWindowPos(hwnd, None, 0, 0, 0, 0, SWP_FRAME)  # 让 Windows 按新样式重新算一次（经过 _frame_proc）


def _watch_focus(api, focus):
    """托盘程序再点"打开面板"时会设置 focus：把已经打开的窗口调到最前面。"""
    closed = api._window.events.closed
    while True:
        focus.wait()
        focus.clear()
        if closed.is_set():
            return
        try:
            api._bring_to_front()
        except Exception:  # noqa: BLE001 单次失败时仍要能处理下一次托盘请求
            if closed.is_set():
                return
            logging.getLogger("evo").exception("从托盘恢复 Evo 窗口时出错")


def run(url, focus=None, runtime_path=None):
    """打开 Evo 窗口，直到窗口关闭才返回。focus：托盘程序用来"把窗口调到最前"的信号（multiprocessing.Event）。"""
    if runtime_path:
        webview.settings["WEBVIEW2_RUNTIME_PATH"] = str(runtime_path)
    # 此处有意为之 必须先写入 WEBVIEW2_RUNTIME_PATH 再导入 winforms 否则模块级判定不会识别绿色运行时
    from webview.platforms import winforms

    if winforms.renderer != "edgechromium":
        raise RuntimeError(f"没有可用的 WebView2，pywebview 要改用 {winforms.renderer}")
    # 此处有意为之 窗口运行在独立子进程 不影响托盘与对局识别
    process_info.set_low_priority()
    webview.settings["ALLOW_DOWNLOADS"] = True
    api = WindowApi(url)
    theme = splash.resolve_theme(app_settings.get("window_theme"))
    window = webview.create_window(
        "Evo", url, js_api=_build_js_api_facade(api), width=1280, height=860, min_size=(960, 640),
        frameless=True, easy_drag=False, background_color=splash.THEMES[theme]["bg"],
    )
    api._window = window

    def before_show():
        form = window.native
        _native_frame(form)
        _set_corners(form, 2)
        if api._panel_origin is not None:
            form.browser.webview.NavigationStarting += api._on_navigation_starting
            form.browser.webview.NavigationCompleted += api._on_navigation_completed
        form.browser.webview.CoreWebView2InitializationCompleted += api._on_core_ready
        form.Resize += api._on_resize
        form.Deactivate += api._on_deactivate
        form.Activated += api._on_activated
        try:
            api._splash = splash.Splash(form, theme)
        except Exception:  # noqa: BLE001 画不了就算了 照旧是底色
            api._splash = None
        api._start_watchdog()
        if webview2.simulated() == "init_fail":
            timer = threading.Timer(0.4, lambda: api._fail_init("模拟 WebView2 初始化失败（IsSuccess=False）"))
            timer.daemon = True
            timer.start()

    def shown():
        try:
            api._bring_to_front()
        finally:
            if focus is not None:
                threading.Thread(target=_watch_focus, args=(api, focus), name="focus", daemon=True).start()

    def loaded():
        api._mark_ready()
        if api._splash is not None:
            timer = threading.Timer(splash.FALLBACK_AFTER_LOAD, api._splash.remove)
            timer.daemon = True
            timer.start()
        try:
            api._hook_fullscreen()
        except Exception:  # noqa: BLE001 挂不上全屏照旧只铺满窗口 不影响其他功能
            pass

    window.events.before_show += before_show
    window.events.shown += shown
    window.events.loaded += loaded
    try:
        webview.start(gui="edgechromium", private_mode=False, storage_path=str(DATA_DIR / "webview"),
                      user_agent=USER_AGENT)
    finally:
        api._cancel_watchdog()
        api._cancel_suspend_timer()
    with api._init_lock:
        init_error, init_timeout = api._init_error, api._init_timeout
    if init_error:
        raise WebView2InitError(init_error, timeout=init_timeout)


if __name__ == "__main__":
    run(sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:5000/")
