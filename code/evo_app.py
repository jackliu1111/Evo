"""Evo 主程序：任务栏托盘图标 + 后台自动记录 + 按需打开的面板。打包成 Evo.exe 时，入口就是这个文件。

- 每 5 秒看一次 Apex 有没有在运行（只看进程名）。在运行、而且没有暂停，就启动一个记录子程序；
  游戏关掉或暂停时让它安全停下。子程序退出后，识别模型占的内存全部还给系统，托盘本身只占几十 MB，
  不玩游戏时几乎不占 CPU。识别模块万一崩溃也只影响子程序，托盘还在，下次检测到游戏会重新开始
- 打开 Evo 就弹出窗口（加 --background 则只待在托盘里：开机自启时这样打开，见 autostart.py）。Evo 已经在运行时再双击，
  就把窗口弹出来。关掉窗口 Evo 仍在托盘里继续记录，第一次关时会弹通知提示一下
- 右键托盘图标：打开 Evo / 暂停记录 / 退出；单击图标也能打开窗口。面板显示在 Evo 自己的窗口里
  （Windows 自带的 WebView2，见 app_window.py），窗口也在单独的进程里，关掉就把内存还给系统
- 打游戏时按快捷键也能把面板叫出来（默认关闭，2026-12-08 用户要的）：可通过 settings.json 的 open_hotkey（如 Ctrl+Alt+E）
  或环境变量 EVO_HOTKEY 开启，用 Windows 自己的 RegisterHotKey（不是键盘钩子，见 hotkey.py）。注册失败会弹托盘通知，菜单写当前的键
- 图标：平时是 Evo 图标；正在记录时右下角有个小红点；暂停时变灰。鼠标停在图标上能看到状态
- 同一个数据文件夹同时只能运行一个 Evo（防止同一局被记两遍）
- 运行记录写在数据文件夹的 logs/evo.log（打包后没有终端窗口，出了问题看这里）
- 一键更新（updater.py）：用户点了"安装并重新启动"，新版本的 Evo.exe 跑起来后托盘程序自己退出，
  新版本换好程序文件再把 Evo 打开（它带 --apply-update 运行，不弹窗口、不记录）
- 数据文件夹搬家（data_move.py）：设置页"更改位置"，或数据还在 C 盘旧的默认位置时自动搬到程序旁边。
  搬好后打开新的 Evo（--wait-pid 等这个退出），托盘程序自己退出；新的 Evo 启动时删掉旧位置里搬走的东西

运行：python code/evo_app.py
  用源码运行、这台电脑上装过 Evo 时：战绩记进安装版的数据文件夹（启动前先备份数据库），截图全部存进项目的 captures/，
  见 source_run.py。所以源码版和安装版不能同时开
测试：python code/evo_app.py --game notepad.exe   （把别的程序当作游戏，用来测试"开始/停止记录"；
  不想碰正式数据就先设 EVO_DATA_DIR 指向一个测试用的文件夹）
自检：python code/evo_app.py --check-image 截图.png   （识别截图，结果写进 logs/evo.log）
"""

import argparse
import ctypes
import hashlib
import logging
import multiprocessing
import os
import platform
import re
import shutil
import socket
import sys
import threading
import time
import traceback
import webbrowser
from ctypes import wintypes
from logging.handlers import RotatingFileHandler
from pathlib import Path
from queue import Empty

if __name__ == "__main__" and getattr(sys, "frozen", False) and "--ui-cal-worker" in sys.argv[1:]:
    from ui_calibration.worker import main as ui_cal_worker_main

    raise SystemExit(ui_cal_worker_main())

import source_run

# 用源码运行时：战绩记进安装版的数据文件夹，截图存进项目（见 source_run.py）。要在导入 paths 之前设好；
# 只在直接运行本文件时这样（记录、窗口子程序会继承环境变量），被别的代码 import 时不改
INSTALLED_DATA = source_run.use_installed_data() if __name__ == "__main__" else None

import pystray  # noqa: E402
from PIL import Image, ImageDraw, ImageOps  # noqa: E402

import app_settings  # noqa: E402
import app_shell  # noqa: E402
import autostart  # noqa: E402
import data_move  # noqa: E402
import evo_usage  # noqa: E402
import game_window  # noqa: E402
import hotkey  # noqa: E402
import storage  # noqa: E402
import webview2  # noqa: E402
from game_detect import GAME_PROCESSES, game_running  # noqa: E402
from icons import base_icon  # noqa: E402
from paths import ASSETS_DIR, CAPTURES_DIR, DATA_DIR, DB_PATH, FROZEN, LOG_DIR  # noqa: E402

APP_NAME = "Evo"
# 同一个数据文件夹只能运行一个 Evo（防止同一局被记两遍）；数据文件夹不同（比如测试用的临时文件夹）互不影响
_INSTANCE_TAG = hashlib.sha1(str(DATA_DIR).lower().encode("utf-8")).hexdigest()[:12]
MUTEX_NAME = f"Local\\EvoTracker-{_INSTANCE_TAG}"
RETRY_AFTER_ERROR = 60  # 记录出错后，至少等这么多秒再重新开始，免得反复出错
COLLECT_EXIT_WAIT = 100  # 记录子进程存战绩 合成录像 更新和搬家最多等旧 Evo 120 秒
PANEL_PORTS = range(5000, 5020)
HOTKEY_SETTING = hotkey.SETTING_KEY
HOTKEY_ENV = hotkey.ENV_NAME
HOTKEY_WAIT = 3


def hotkey_combo():
    """打开面板的快捷键：默认关闭，优先读环境变量 EVO_HOTKEY，再读 settings.json 的 open_hotkey；置空即关闭。"""
    if HOTKEY_ENV in os.environ:
        return os.environ[HOTKEY_ENV].strip()
    raw = app_settings.get(HOTKEY_SETTING)
    return raw.strip() if isinstance(raw, str) else ""


def _async_hotkey_action(action, log=None):
    """把快捷键动作转到守护线程执行并做防重入合并，避免阻塞 Win32 消息循环或连按堆积线程。"""
    lock = threading.Lock()
    state = {"running": False, "pending": False}

    def run():
        while True:
            try:
                action()
            except Exception as e:
                if log is not None:
                    log(f"打开面板的快捷键：按下去要做的动作出错了（{type(e).__name__}: {e}）")
            with lock:
                if not state["pending"]:
                    state["running"] = False
                    return
                state["pending"] = False

    def trigger():
        with lock:
            if state["running"]:
                state["pending"] = True
                return
            state["running"] = True
        try:
            threading.Thread(target=run, name="hotkey-show", daemon=True).start()
        except Exception:
            with lock:
                state["running"] = False
                state["pending"] = False
            raise

    return trigger


def _panel_menu_text(key):
    """托盘菜单第一项文案：未启用快捷键时保持打开 Evo，启用后显示组合键与失败状态。"""
    if key is None:
        return "打开 Evo"
    return f"打开面板 {key.text}" + ("（快捷键没注册上）" if key.error else "")


def _wait_and_report_hotkey(key, wait_seconds, log, notify, update_menu, stopped):
    """等待快捷键注册结果：成功记日志，明确失败才弹托盘通知，超时仍在启动时只记日志不误报失败。"""
    if key.wait(wait_seconds):
        log(f"打开面板的快捷键：{key.text}")
        return
    if stopped.is_set():
        return
    if not key.error:
        log(f"打开面板的快捷键 {key.text} 等了 {wait_seconds} 秒还没完成注册，先不提示失败")
        return
    log(f"打开面板的快捷键 {key.text} 没注册上：{key.error}")
    notify(
        f"快捷键 {key.text} 没注册上（{key.error}）。还可以双击桌面图标、或者右键托盘图标打开 Evo。",
        APP_NAME,
    )
    update_menu()


# ---------- 运行记录 ----------

_LEVEL_LABELS = {
    logging.DEBUG: "DEBUG",
    logging.INFO: "INFO",
    logging.WARNING: "WARN",
    logging.ERROR: "ERROR",
    logging.CRITICAL: "ERROR",
}
_WARN_GLYPH = re.compile(r"^(\[\d{2}:\d{2}:\d{2}\] | {11})?⚠\s*")


class _EvoFormatter(logging.Formatter):
    """落盘与控制台统一输出 [INFO]/[WARN]/[ERROR]，不修改全局 logging 级别名。"""

    def __init__(self):
        super().__init__("%(asctime)s [%(evo_level)s] %(message)s", "%Y-%m-%d %H:%M:%S")

    def format(self, record):
        # 此处有意为之 仅在输出格式化阶段映射 WARN 避免改全局 addLevelName 影响单测对 WARNING 的断言
        record.evo_level = _LEVEL_LABELS.get(record.levelno, record.levelname)
        return super().format(record)


class _QueueLogHandler(logging.Handler):
    """把子进程里写进 evo 日志器的记录带真实级别转发回托盘主进程。"""

    def __init__(self, queue):
        super().__init__(logging.INFO)
        self.queue = queue
        self.setFormatter(logging.Formatter("%(message)s"))

    def emit(self, record):
        try:
            self.queue.put(("log", record.levelno, self.format(record)))
        except Exception:  # noqa: BLE001 子进程日志转发失败不能反向打断主业务
            pass


def _emit_log(logger, msg, level=None):
    """单点分级写入：带显式级别直写，否则自动识别行首 ⚠ 告警（落盘去重 ⚠）和 Traceback 错误。"""
    text = str(msg)
    if level is None:
        if "Traceback (most recent call last):" in text:
            level = logging.ERROR
        elif _WARN_GLYPH.match(text) or any(_WARN_GLYPH.match(line) for line in text.splitlines()[1:]):
            # 此处有意为之 多行块内子行带告警标记时整块升档 WARN 保证按级别筛选不漏总结页异常明细
            level = logging.WARNING
        else:
            level = logging.INFO
    if level == logging.WARNING and _WARN_GLYPH.match(text):
        # 此处有意为之 仅在落盘入口剥离行首 ⚠ 避免与 [WARN] 重复 且不破坏单测内存回调断言
        text = _WARN_GLYPH.sub(lambda m: m.group(1) or "", text, count=1)
    logger.log(level, "%s", text)


def _make_log(logger):
    """生成兼容普通单参 log(msg) 回调且支持显式级别路由的日志函数。"""
    def emit(msg, level=None):
        _emit_log(logger, msg, level)

    emit._emit_level = emit
    return emit


def _write_log(log, msg, level=None):
    """优先走带级别路由的日志入口，单测传入普通 list.append 时原样回退单参调用。"""
    if level is not None and hasattr(log, "_emit_level"):
        log._emit_level(msg, level)
    else:
        log(msg)


def _startup_env_summary():
    """启动时拼一行紧凑环境指纹，排查单份 evo.log 时即可看到系统、分辨率与核心开关。"""
    import pc_info

    parts = [f"Windows {platform.release()} ({platform.version()})" if platform.system() == "Windows"
             else platform.platform()]
    try:
        monitors = pc_info.monitors()
        primary = next((m for m in monitors if m.get("primary")), monitors[0] if monitors else None)
        if primary and len(primary.get("rect", ())) == 4:
            left, top, right, bottom = primary["rect"]
            scale = primary.get("scale")
            dpi = f" {scale}%" if scale else ""
            hdr = " HDR" if primary.get("hdr") == "开" else ""
            parts.append(f"主屏 {right - left}×{bottom - top}{dpi}{hdr}")
    except Exception:  # noqa: BLE001 此处有意为之 启动环境指纹读屏失败时降级省略主屏项 避免阻断主程序启动
        pass
    capture_label = "只抓窗口" if game_window.capture_choice() == game_window.CAPTURE_WINDOW else "全屏"
    parts.append(f"截屏 {capture_label}")
    cfg = app_settings.load()
    if cfg.get("recording_enabled"):
        strategy = cfg.get("recording_strategy") or "evo"
        codec = cfg.get("recording_codec") or "h264"
        parts.append(f"录像 开({strategy}/{codec})")
    else:
        parts.append("录像 关")
    parts.append(f"语言 {cfg.get('game_language') or 'auto'}")
    parts.append(f"比例 {cfg.get('game_aspect') or 'auto'}")
    return "环境：" + "｜".join(parts)


def setup_logging():
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("evo")
    logger.setLevel(logging.INFO)
    formatter = _EvoFormatter()
    handler = RotatingFileHandler(LOG_DIR / "evo.log", maxBytes=1_000_000, backupCount=3, encoding="utf-8")
    handler.setFormatter(formatter)
    logger.addHandler(handler)
    if sys.stdout is not None:  # 用源码运行时同时打印到终端；打包后没有终端
        stream = logging.StreamHandler(sys.stdout)
        stream.setFormatter(formatter)
        logger.addHandler(stream)
    return logger


# ---------- 只运行一个 ----------

_mutex = None  # 保持引用，程序退出前一直占着


def already_running():
    global _mutex
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.restype = ctypes.c_void_p
    _mutex = kernel32.CreateMutexW(None, False, MUTEX_NAME)
    return ctypes.get_last_error() == 183  # ERROR_ALREADY_EXISTS


# 给安装程序认的（2026-11-30）：名字固定，不分数据文件夹。tools/evo.iss 的 AppMutex 写的是同一个名字，
# Evo 开着时安装、卸载会先请玩家退出 Evo（上面那个按数据文件夹起名，安装程序不知道叫什么）
APP_MUTEX_NAME = "Local\\EvoTrackerApp"
_app_mutex = None


def hold_app_mutex():
    global _app_mutex
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.restype = ctypes.c_void_p
    _app_mutex = kernel32.CreateMutexW(None, False, APP_MUTEX_NAME)


SHOW_EVENT_NAME = f"Local\\EvoTrackerShow-{_INSTANCE_TAG}"  # 再次双击 Evo 时，用这个信号让已经在运行的 Evo 弹出窗口
_k32 = ctypes.WinDLL("kernel32", use_last_error=True)
_k32.CreateEventW.restype = _k32.OpenEventW.restype = ctypes.c_void_p
_k32.CreateEventW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
_k32.OpenEventW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
_k32.SetEvent.argtypes = _k32.CloseHandle.argtypes = [ctypes.c_void_p]
_k32.WaitForSingleObject.argtypes = [ctypes.c_void_p, wintypes.DWORD]
_user32 = ctypes.WinDLL("user32")
_user32.AllowSetForegroundWindow.argtypes = [wintypes.DWORD]
_user32.PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
_user32.PostThreadMessageW.restype = wintypes.BOOL
WM_QUIT = 0x0012


def ask_running_evo_to_show():
    """Evo 已经在运行：通知它把窗口弹出来。成功返回 True；对方是不认识这个信号的旧版时返回 False。"""
    handle = _k32.OpenEventW(0x0002, False, SHOW_EVENT_NAME)  # EVENT_MODIFY_STATE
    if not handle:
        return False
    # 双击启动的进程有前台权限，但命名事件不带托盘或窗口的进程号。
    _user32.AllowSetForegroundWindow(-1)  # ASFW_ANY：许可在用户下一次操作时失效
    _k32.SetEvent(handle)
    _k32.CloseHandle(handle)
    return True


def listen_for_show(callback):
    """在后台一直等"弹出窗口"的信号（用户又双击了 Evo），收到就调用 callback。"""
    handle = _k32.CreateEventW(None, False, False, SHOW_EVENT_NAME)  # 自动复位：收到一次就清掉

    def loop():
        while True:
            if _k32.WaitForSingleObject(handle, 1000) == 0:  # WAIT_OBJECT_0：收到信号
                callback()

    threading.Thread(target=loop, name="show-signal", daemon=True).start()


UPDATE_FIRST_DELAY = 15  # 秒：启动后等一会儿再检查新版本，不和打开窗口抢
UPDATE_FIRST_DELAY_BACKGROUND = 120  # 开机自启（--background）时：刚开机网络可能还没连上，等久一点
UPDATE_EVERY = 8 * 3600  # 之后每 8 小时检查一次


def start_update_checker(log, notify, stop, first_delay=UPDATE_FIRST_DELAY):
    """用户同意了自动检查新版本（设置 update_auto）才联网：启动 15 秒（开机自启时 2 分钟）后查一次，之后每 8 小时一次。
    发现新版本时用托盘通知提醒，同一个版本只提醒一次；窗口顶部的提示条由面板根据检查结果显示。"""

    def loop():
        if stop.wait(first_delay):
            return
        last_error = None
        while True:
            if app_settings.get("update_auto") is True:
                import update_check

                result = update_check.check(attempts=2)  # 网不好时隔几秒再试一次
                if not result["ok"]:
                    if result["error"] != last_error:
                        _write_log(log, f"检查新版本：没查到（{result['error']}）", logging.WARNING)
                    last_error = result["error"]
                else:
                    last_error = None
                    if result["newer"]:
                        version = result["latest"]["version"]
                        log(f"检查新版本：发现 {version}" + (f"（{result['note']}）" if result.get("note") else ""))
                        # 点过"以后再说"的版本、已经提醒过的版本都不再弹通知
                        if update_check.available() and app_settings.get("update_notified") != version:
                            notify(f"发现 Evo 新版本 {version}，打开 Evo 查看更新内容。", "Evo 有新版本")
                            import messages  # 消息中心也记一条（2026-12-05）

                            messages.add("update", f"Evo 新版本 {version}", "打开 Evo 查看更新内容、一键更新。", link="/settings",
                                         key=f"update:{version}")
                            app_settings.set_value("update_notified", version)
            if stop.wait(UPDATE_EVERY):
                return

    threading.Thread(target=loop, name="update-check", daemon=True).start()


NOTICE_FIRST_DELAY = 20  # 秒：启动后等一会儿再读公告，排在检查新版本后面
NOTICE_FIRST_DELAY_BACKGROUND = 125  # 开机自启时：等网络连上
NOTICE_EVERY = 30 * 60  # 之后每 30 分钟读一次（2026-11-01 用户决定）
NOTICE_AGAIN = 5 * 60  # 打开窗口时，上次读过了 5 分钟就再读一次
NOTICE_GAME_WAIT = 60  # 有重要公告要提醒、Apex 开着：每分钟看一次游戏关了没有
NOTICE_ERROR_WAIT = 60  # 检查公告时出错：等一会儿再来，免得出错时空转


def thread_error(prefix, e, said):
    """后台线程出错时写进日志的那句：带上错误类型和内容（OSError 的 repr 不带文件名，查不到是哪个文件），
    同样的错第一次出现时附上出错位置。返回 (要写的那句或 None, 新的 said)：和上次一样就不再写。"""
    problem = f"{prefix}（{type(e).__name__}: {e}）"
    if problem == said:
        return None, said
    return problem + "\n" + traceback.format_exc().rstrip(), problem


def start_notice_checker(log, notify, stop, game_running, first_delay=NOTICE_FIRST_DELAY):
    """开发者公告（notice_check.py）："自动检查新版本"开着才联网：启动 20 秒（开机自启时约 2 分钟）后读一次，
    之后每 30 分钟一次；打开窗口时（notice_check.wake）上次读过了 5 分钟也读一次。
    重要公告用托盘通知提醒一次，Apex 开着时不弹（游戏画面上不盖东西），等关了游戏再弹。
    日志只在结果变了的时候写（读到的公告变了、读不到了、又读到了），免得每半小时写一行。"""
    import notice_check

    def loop():
        if stop.wait(first_delay):
            return
        next_check, said, failed = 0.0, None, None
        shown = set()  # 这次运行里已经弹过的公告：settings.json 写不进去时 mark_notified 会抛，不能每分钟再弹一次
        while not stop.is_set():
            try:
                if time.monotonic() >= next_check:
                    next_check = time.monotonic() + NOTICE_EVERY
                    result = notice_check.check()
                    if result is not None:
                        if result["ok"]:
                            ids = "、".join(n["id"] for n in result["notices"])
                            text = f"公告：现在有 {len(result['notices'])} 条（{ids}）" if ids else "公告：现在没有公告"
                            if result.get("via") == "relay":
                                text += "（evotracker.cn 连不上，经国内备用线路读的）"
                            import messages  # 公告也记进消息中心（2026-12-05），每条只记一次

                            for n in notice_check.visible():
                                messages.add("notice", "重要公告" if n["level"] == "important" else "公告", n["text"],
                                             link=n.get("link"), key=f"notice:{n['id']}")
                        else:
                            text = f"公告：没读到（{result['error']}）"
                        if text != said:
                            log(text)
                            said = text
                pending = [n for n in notice_check.to_notify() if n["id"] not in shown]
                if pending and not game_running():
                    for notice in pending:
                        shown.add(notice["id"])  # 先记下再弹：后面记"已提醒"失败了也不会再弹
                        notify(notice["text"], "Evo 公告")
                        notice_check.mark_notified(notice["id"])
                        log(f"公告：用托盘通知提醒了 {notice['id']}")
                    pending = []
                wait = NOTICE_GAME_WAIT if pending else max(1.0, next_check - time.monotonic())
                if notice_check.wake.wait(wait):
                    notice_check.wake.clear()
                    if notice_check.due(NOTICE_AGAIN):
                        next_check = 0.0
                failed = None
            except Exception as e:  # noqa: BLE001 线程里抛出去就一辈子不会再检查公告了，而且看不出来（2026-12-06）
                text, failed = thread_error("公告：检查时出错，过一会儿再试", e, failed)
                if text:
                    log(text)
                if stop.wait(NOTICE_ERROR_WAIT):
                    return

    threading.Thread(target=loop, name="notice-check", daemon=True).start()


FOLLOW_FIRST_DELAY = 30  # 秒：启动后等一会儿再查关注的主播，排在检查新版本、读公告后面
FOLLOW_FIRST_DELAY_BACKGROUND = 135  # 开机自启时：等网络连上
FOLLOW_EVERY = 5 * 60  # 之后每 5 分钟查一次（2026-11-20 用户定的）
FOLLOW_GAME_WAIT = 60  # Apex 开着（不查）：每分钟看一次游戏关了没有，关了马上查一次


def start_follow_checker(log, notify, stop, game_running, first_delay=FOLLOW_FIRST_DELAY, every=FOLLOW_EVERY,
                         game_wait=FOLLOW_GAME_WAIT):
    """关注的主播开播通知（follow_alerts.py；2026-11-20 用户要的）：玩家在电竞页关注了人、打开了"开播时通知我"才联网
    （第一次关注时页面问过），每 5 分钟问一次直播平台，只问关注的那几位；谁刚开播用托盘通知提醒一次。
    **Apex 开着时不查也不弹**（用户定的：不占打游戏时的网络，游戏画面上不盖东西），关了游戏马上查一次，
    游戏开着那段时间里开播、现在还在播的补一条。关注的名单、开关改了（follow_alerts.wake）马上重新看一遍。
    日志只在提醒了、没查到的原因变了的时候写。"""
    import follow_alerts

    def loop():
        if stop.wait(first_delay):
            return
        tracker, said, held = follow_alerts.Tracker(), None, None  # held：Apex 开着没查，是从哪一刻起的
        while not stop.is_set():
            wait = every
            if not follow_alerts.wanted():
                tracker.forget()
                held = None
            elif game_running():
                held = time.time() if held is None else held
                wait = game_wait
            else:
                try:
                    started, problem = follow_alerts.check(tracker, since_after=held), None
                except Exception as e:  # noqa: BLE001  这次没查成：只记一笔，下次再查
                    started, problem = [], f"关注：没查成谁在播（{type(e).__name__}: {e}）"
                held = None
                if started:
                    body, title = follow_alerts.text(started)
                    notify(body, title)
                    import messages  # 消息中心也记一条（2026-12-05）

                    messages.add("live", title, body, link="/esports")
                    log("关注：" + "、".join(player["name"] for player, _ in started) + " 开播了，用托盘通知提醒了")
                if problem != said:
                    if problem:
                        log(problem)
                    said = problem
            if follow_alerts.wake.wait(wait):
                follow_alerts.wake.clear()

    threading.Thread(target=loop, name="follow-check", daemon=True).start()


STATS_FIRST_DELAY = 60  # 秒：启动后等一会儿再发匿名统计，排在检查新版本后面
STATS_FIRST_DELAY_BACKGROUND = 180  # 开机自启时：等网络连上
STATS_EVERY = 3600  # 之后每小时一次（没有要发的就不联网；2026-10-22 用户决定，原来是 8 小时）


def start_telemetry(log, stop, first_delay=STATS_FIRST_DELAY):
    """用户同意了匿名统计（telemetry.py）才联网：启动 1 分钟（开机自启时 3 分钟）后发一次，之后每小时一次。
    没同意时什么都不做；没有要发的也不联网。发了什么、没发出去都写进日志。"""

    def loop():
        if stop.wait(first_delay):
            return
        failed = None
        last_error = None
        while True:
            try:
                import telemetry

                result = telemetry.send()
                if result is not None and not result["ok"]:
                    if result["error"] != last_error:
                        _write_log(log, f"匿名统计：没发出去（{result['error']}），下次再发", logging.WARNING)
                    last_error = result["error"]
                elif result is not None:
                    last_error = None
                    if result["matches"] or result["ping"]:
                        log(f"匿名统计：发送了 {result['matches']} 局" + ("和今天的日活" if result["ping"] else ""))
                failed = None
            except Exception as e:  # noqa: BLE001 线程里抛出去就再也不会发了，开关还显示"开"，玩家看不出来（2026-12-06）
                text, failed = thread_error("匿名统计：发送时出错，下次再试", e, failed)
                if text:
                    _write_log(log, text, logging.ERROR)
            if stop.wait(STATS_EVERY):
                return

    threading.Thread(target=loop, name="telemetry", daemon=True).start()


SOURCE_BACKUPS = 5  # 源码运行前的数据库备份留最近几份


def backup_before_source_run(log):
    """用源码运行、战绩记进安装版的数据库时，先备份一份（正在改的代码万一写坏了正式数据，还能找回来）。
    备份放在数据库旁边，叫 evo.db.bak-source-时间，只留最近几份。返回备份文件（没有数据库时返回 None）。"""
    if not DB_PATH.is_file():
        return None
    import sqlite3

    backup = DB_PATH.with_name(f"{DB_PATH.name}.bak-source-{time.strftime('%Y%m%d-%H%M%S')}")
    conn = sqlite3.connect(DB_PATH)  # 不用 storage.connect：它会先升级表结构，备份要留升级前的样子
    try:
        storage.backup_db(conn, backup)
    finally:
        conn.close()
    for old in sorted(DB_PATH.parent.glob(f"{DB_PATH.name}.bak-source-*"))[:-SOURCE_BACKUPS]:
        old.unlink(missing_ok=True)
    log(f"用源码运行：战绩记进安装版的数据库，启动前已备份到 {backup.name}；截图全部存进项目 {CAPTURES_DIR}")
    return backup


def tell_user(text):
    """打包后没有终端，用弹窗告诉用户；用源码运行时打印到终端。"""
    if FROZEN:
        ctypes.windll.user32.MessageBoxW(None, text, APP_NAME, 0x40)
    else:
        print(text)


# ---------- 图标 ----------

def load_icons():
    """三种状态的图标：等待游戏、正在记录（右下角小红点）、已暂停（变灰）。"""
    base, _ = base_icon(64)

    custom_rec = ASSETS_DIR / "icon" / "evo-recording.png"
    if custom_rec.is_file():
        recording = Image.open(custom_rec).convert("RGBA").resize((64, 64), Image.LANCZOS)
    else:
        recording = base.copy()
        d = ImageDraw.Draw(recording)
        d.ellipse((38, 38, 63, 63), fill=(255, 255, 255, 255))  # 白边：和图标的深色底分开
        d.ellipse((42, 42, 59, 59), fill=(230, 40, 40, 255))

    gray = ImageOps.grayscale(base.convert("RGB")).convert("RGBA")
    gray.putalpha(base.getchannel("A").point(lambda a: a * 0.6))
    return {"waiting": base, "recording": recording, "paused": gray}


# ---------- 后台记录 ----------

class _QueueStatus(dict):
    """子程序里用：记下的局数一变，就通过队列告诉托盘程序。"""

    def __init__(self, queue):
        super().__init__(saved=0)
        self.queue = queue

    def __setitem__(self, key, value):
        if self.get(key) != value:
            self.queue.put(("status", key, value))
        super().__setitem__(key, value)


def collect_process(stop, queue):
    """子程序的入口：在单独的进程里截屏、识别、记录。游戏关掉后整个进程退出，识别模型占的内存全部还给系统。"""
    # numpy 用的 OpenBLAS 一加载就给每个 CPU 线程预订约 32 MB（16 线程约 500 MB 提交的内存，从来不用）；
    # 识别用不到它的多线程（OpenCV、onnxruntime 也都只用 1 个线程），限成 1 个。
    # 它只在第一次加载 numpy 时读这个变量，所以要在 import live_collect 之前设。
    os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
    evo_logger = logging.getLogger("evo")
    old_level, old_propagate = evo_logger.level, evo_logger.propagate
    q_handler = _QueueLogHandler(queue)
    evo_logger.setLevel(logging.INFO)
    evo_logger.propagate = False
    evo_logger.addHandler(q_handler)
    try:
        import live_collect
        import match_recording
        from capture import NeedRestart

        match_recording.register_recording_saved_listener(lambda p: queue.put(("recording_saved", str(p))))
        try:
            live_collect.collect(stop=stop, log=_make_log(evo_logger), status=_QueueStatus(queue),
                                 usage_root=os.getppid())  # 对局中的占用：从托盘程序算起（连同窗口）
        except NeedRestart as e:  # 刚把 Evo 设成「节能」（capture.py）：新开的记录程序才生效
            queue.put(("restart", str(e)))
    except Exception:  # noqa: BLE001 把出错信息交给托盘程序写进日志
        import traceback

        queue.put(("error", traceback.format_exc()))
    finally:
        evo_logger.removeHandler(q_handler)
        evo_logger.setLevel(old_level)
        evo_logger.propagate = old_propagate


class Recorder:
    """在后台管理记录：游戏在运行、没暂停时启动记录子程序；游戏关掉、暂停或退出时让它安全停下。"""

    def __init__(self, log, game_names=GAME_PROCESSES, check_seconds=5, on_change=None):
        self.log, self.game_names, self.check_seconds = log, game_names, check_seconds
        self.on_change = on_change or (lambda: None)
        self.paused = False
        self.held = False  # 正在搬数据文件夹（data_move.py）：不开始记录，正在记录的也停下
        self.state = "waiting"  # waiting 等待游戏 / recording 正在记录 / paused 已暂停
        self.saved_before = 0  # 之前几段记录一共记下的局数
        self.status = {"saved": 0}  # 当前这一段记录记下的局数（子程序实时告诉我们）
        self._wake, self._quit = threading.Event(), threading.Event()
        self._stop, self._proc, self._loop_thread = None, None, None
        self._last_error = 0.0
        self._restarted = False  # 记录程序要求过马上重来（capture.NeedRestart）：只马上重来一次，再要就按出错等一会儿
        self.screen = game_window.ScreenWatch(log)  # Apex 的窗口挪到副屏、挪回主显示器时写日志（Evo 只截主显示器）
        self._screen_failed = False  # 看窗口在哪块显示器上出了没想到的错：这次游戏开着时不再看

    @property
    def saved(self):
        return self.saved_before + self.status["saved"]

    def start(self):
        self._loop_thread = threading.Thread(target=self._loop, name="recorder", daemon=True)
        self._loop_thread.start()

    def toggle_pause(self):
        self.paused = not self.paused
        self.log(f"点了{'暂停' if self.paused else '继续'}记录")
        self._wake.set()

    def hold(self, on):
        """搬数据文件夹时按住记录（data_move.py）：on=True 不开始记录、正在记录的停下；on=False 恢复。"""
        self.held = on
        self._wake.set()

    def quit(self):
        self._quit.set()
        self._wake.set()
        if self._loop_thread is not None:
            # 外层不能比 _stop_collect 先结束 否则主进程退出会提前杀掉正在合成录像的子进程
            self._loop_thread.join(timeout=COLLECT_EXIT_WAIT + 5)
            if self._loop_thread.is_alive():
                self.log("退出时等待记录线程超时，继续关闭面板")

    def _recording(self):
        return self._proc is not None and self._proc.is_alive()

    def _loop(self):
        while not self._quit.is_set():
            game = game_running(self.game_names)
            want = (game and not self.paused and not self.held
                    and time.monotonic() - self._last_error > RETRY_AFTER_ERROR)
            if want and not self._recording():
                self.log("检测到游戏在运行，开始记录")
                self._start_collect()
            elif not want and self._recording():
                self.log("停止记录：" + ("已暂停" if self.paused else "游戏已关闭"))
                self._stop_collect()
            self._set_state("paused" if self.paused else ("recording" if self._recording() else "waiting"))
            self._watch_screen(game)
            self._wake.wait(self.check_seconds)
            self._wake.clear()
        self._stop_collect()

    def _watch_screen(self, game):
        """游戏开着时看一眼它的窗口在不在主显示器上（只在变了时写日志，见 game_window.ScreenWatch）；关了就从头算。"""
        if not game:
            self.screen.reset()
            self._screen_failed = False
            return
        if self._screen_failed:
            return
        try:
            self.screen.check(self.game_names)
        except Exception:  # noqa: BLE001 只是写日志用的，出什么错都不能让记录停下；这次游戏开着时不再看（免得每 5 秒写一遍）
            self._screen_failed = True
            logging.getLogger("evo").exception("看 Apex 的窗口在哪块显示器上时出错（这次游戏开着时不再看）")

    def _start_collect(self):
        ctx = multiprocessing.get_context("spawn")
        self.saved_before = self.saved
        self.status = {"saved": 0}
        self._stop, queue = ctx.Event(), ctx.Queue()
        # 名字不要改：设置页删截图时靠它认出"正在记录"，不动正在记录的文件夹（screenshots.recording_folder）
        self._proc = ctx.Process(target=collect_process, args=(self._stop, queue), name="evo-collect", daemon=True)
        self._proc.start()
        evo_usage.mark(self._proc.pid, "record")  # 总览页的「Evo 占用」分开显示
        threading.Thread(target=self._read, args=(self._proc, queue, self.status), name="collect-reader",
                         daemon=True).start()

    def _read(self, proc, queue, status):
        """把子程序发来的日志写进日志文件，局数更新到 status。子程序结束、消息读完就退出。"""
        while proc.is_alive() or not queue.empty():
            try:
                kind, *rest = queue.get(timeout=0.5)
            except Empty:
                continue
            if kind == "log":
                if len(rest) >= 2 and isinstance(rest[0], int):
                    _write_log(self.log, rest[1], rest[0])
                else:
                    self.log(rest[0])
            elif kind == "status":
                status[rest[0]] = rest[1]
                self.on_change()
            elif kind == "recording_saved":
                try:
                    import panel_review_room

                    panel_review_room.on_recording_saved(rest[0])
                except Exception as exc:  # noqa: BLE001 复盘房自动剪辑联动失败不能影响主记录
                    _write_log(self.log, f"复盘房自动剪辑触发失败：{exc}", logging.WARNING)
            elif kind == "restart":
                if self._restarted:
                    self._last_error = time.monotonic()
                    _write_log(self.log, f"{rest[0]}；刚才已经马上重来过一次，{RETRY_AFTER_ERROR} 秒后重试", logging.WARNING)
                else:
                    self._restarted = True
                    _write_log(self.log, f"{rest[0]}，马上重新开始记录", logging.WARNING)
            elif kind == "error":
                self._last_error = time.monotonic()
                _write_log(self.log, f"记录出错，{RETRY_AFTER_ERROR} 秒后重试：\n{rest[0]}", logging.ERROR)
        self._wake.set()

    def _stop_collect(self):
        if self._recording():
            self._stop.set()
            # 等它把没存完的局存好再退出。以前只等 60 秒就强杀，正好把"转 MP4、剪高光"砍在半路，
            # 留下 .part 或半截 MP4（2026-12-06 改成 300 秒）。
            # 但自动审查提醒：一键更新那边 `updater.OLD_EXIT_WAIT = 120`——新版本最多等旧 Evo 退出 120 秒，
            # 这里要真等到 300 秒，安装会被判超时。所以改成 100 秒：比原来的 60 秒多留 40 秒给合成和剪辑，
            # 又不越过 120 秒那条线。要真想等满子程序的 300 秒，得先把 OLD_EXIT_WAIT 一起调大——
            # 那会让"点安装要等好几分钟"，是产品决定，留给维护者定
            self._proc.join(timeout=COLLECT_EXIT_WAIT)
            if self._proc.is_alive():
                _write_log(self.log, f"记录子程序 {COLLECT_EXIT_WAIT} 秒内没有停下（可能还在转 MP4 或剪高光），强制结束", logging.ERROR)
                self._proc.terminate()

    def _set_state(self, state):
        if state != self.state:
            self.state = state
            self.on_change()


# ---------- 面板 ----------

def port_free(port):
    with socket.socket() as s:
        s.settimeout(0.2)
        return s.connect_ex(("127.0.0.1", port)) != 0  # 跳过已有监听者；能不能绑定要等服务器确认


def window_process(url, focus, queue):
    """兼容旧入口与测试：委托轻量模块 webview2.run_window，避免窗口子进程重导托盘模块。"""
    return webview2.run_window(url, focus, queue)


MAX_BROKEN_BACKUPS = 2


def _broken_sort_key(path):
    """把 broken-YYYYMMDD-HHMMSS[-N] 拆成按时间与数字序号递增的排序键。"""
    parts = path.name.split("-")
    stamp = "-".join(parts[1:3]) if len(parts) >= 3 else path.name
    seq = int(parts[3]) if len(parts) >= 4 and parts[3].isdigit() else 0
    return stamp, seq, path.name


def _quarantine_webview_cache(cache_dir, log, *, keep=MAX_BROKEN_BACKUPS):
    """WebView2 首次初始化失败时把窗口缓存子项移入 broken 子目录，保留 webview 单一根目录并限制历史份数。"""
    cache = Path(cache_dir)
    if not cache.is_dir():
        return False
    items = [p for p in cache.iterdir() if p.name not in ("app-shell", "runtime") and not p.name.startswith("broken-")]
    if not items:
        return False
    stamp = time.strftime("%Y%m%d-%H%M%S")
    same_sec = [p for p in cache.iterdir() if p.is_dir() and (p.name == f"broken-{stamp}" or p.name.startswith(f"broken-{stamp}-"))]
    if same_sec:
        next_seq = max(_broken_sort_key(p)[1] for p in same_sec) + 1
        backup = cache / f"broken-{stamp}-{next_seq}"
    else:
        backup = cache / f"broken-{stamp}"
    moved = 0
    try:
        backup.mkdir(parents=True, exist_ok=True)
        for item in items:
            item.replace(backup / item.name)
            moved += 1
    except OSError as exc:
        if moved == 0:
            shutil.rmtree(backup, ignore_errors=True)
        _write_log(log, f"隔离旧 WebView2 缓存失败（{exc}），继续重试", logging.WARNING)
        return False
    if moved:
        log(f"已隔离可能损坏的 WebView2 缓存到 webview/{backup.name}")
    others = sorted(
        (p for p in cache.iterdir() if p.is_dir() and p.name.startswith("broken-") and p != backup),
        key=_broken_sort_key,
    )
    keep_old = max(0, keep - 1)
    stale = others[:-keep_old] if keep_old > 0 else others
    for old in stale:
        shutil.rmtree(old, ignore_errors=True)
    return moved > 0


class PanelServer:
    """第一次点"打开面板"时，在本程序里启动面板（只接受本机访问），然后在单独的进程里打开 Evo 窗口。
    窗口已经开着，就把它调到最前面；窗口打不开或没有 WebView2 时，优先改用本机 Edge/Chrome 独立应用窗口，
    实在没有 Chromium 浏览器才退回系统默认浏览器。"""

    def __init__(self, log, on_window_closed=None):
        self.log, self.url, self._server = log, None, None
        self._window, self._focus = None, None
        self._shell = None
        self._lock = threading.Lock()
        self.on_window_closed = on_window_closed or (lambda: None)
        self._closing = False
        self._no_webview2 = False
        self._webview_retried = False
        self._webview_broken = False
        self._opening_fallback = False

    def warm(self):
        """后台预热本地面板服务（与托盘初始化并行，减少冷启动等面板首开的时间）。"""
        def run():
            with self._lock:
                if not self._closing:
                    self._start_server()

        threading.Thread(target=run, name="panel-warm", daemon=True).start()

    def _spawn_window(self, url):
        with self._lock:
            if self._closing:
                return
            if self._window is not None and self._window.is_alive():
                return
            ctx = multiprocessing.get_context("spawn")
            focus, queue = ctx.Event(), ctx.Queue()
            proc = ctx.Process(target=webview2.run_window, args=(url, focus, queue), name="evo-window", daemon=True)
            proc.start()
            self._window, self._focus = proc, focus
        evo_usage.mark(proc.pid, "window")
        threading.Thread(target=self._watch_window, args=(proc, queue, url), name="window-watch", daemon=True).start()

    def _watch_shell(self, shell):
        def wait():
            shell.wait_closed()
            with self._lock:
                still_current = self._shell is shell
                if still_current:
                    self._shell = None
                notify = still_current and not self._closing
            if notify:
                self.on_window_closed()

        threading.Thread(target=wait, name="shell-watch", daemon=True).start()

    def _open_fallback(self, url, *, request_notice=False):
        with self._lock:
            if self._closing or self._opening_fallback:
                return
            existing = self._shell
            self._opening_fallback = True
        try:
            if existing is not None and existing.is_alive():
                if existing.focus():
                    return
            if request_notice:
                import notice_center

                notice_center.request_open()
            shell = app_shell.launch_app_window(url, DATA_DIR / "webview" / "app-shell")
            if shell is not None:
                with self._lock:
                    closing_now = self._closing
                    if not closing_now:
                        self._shell = shell
                if closing_now:
                    shell.close()
                    return
                self.log(f"已改用独立应用窗口打开面板（{shell.name}）")
                self._watch_shell(shell)
                return
            webbrowser.open(url)
        finally:
            with self._lock:
                self._opening_fallback = False

    def open(self, window=True):
        raise_existing = None
        use_fallback = False
        old_shell = None
        with self._lock:
            if self._closing:
                return None
            url = self._start_server()
            if url is None or not window:
                return url
            if self._window is not None and self._window.is_alive():
                raise_existing = (self._window.pid, self._focus)
            else:
                sim = webview2.simulated()
                use_fallback = (
                    (sim == "shell")
                    or self._webview_broken
                    or (self._no_webview2 and not webview2.available())
                )
                if not use_fallback and self._shell is not None:
                    old_shell, self._shell = self._shell, None
        if raise_existing is not None:
            pid, focus = raise_existing
            _user32.AllowSetForegroundWindow(pid)
            focus.set()
            return url
        if old_shell is not None:
            old_shell.close()
        if use_fallback:
            self._open_fallback(url, request_notice=True)
            return url
        import notice_center

        notice_center.request_open()
        self._spawn_window(url)
        return url

    def _watch_window(self, proc, queue, url):
        problem = None
        while True:
            try:
                kind, detail = queue.get(timeout=1)
            except Empty:
                if proc.is_alive():
                    continue
                break
            if kind == "installed":
                self.log(detail)
            elif kind == "log":
                levelno, text = detail
                _write_log(self.log, text, levelno)
            else:
                problem = kind, detail
        if problem is None:
            if not self._closing:
                self.on_window_closed()
            return
        kind, detail = problem
        if kind == "webview2-timeout":
            # 此处有意为之 慢盘冷启动超时不挪动玩家现有缓存 避免误清登录态 直接切独立窗口兜底
            with self._lock:
                self._no_webview2 = True
                self._webview_broken = True
            _write_log(self.log, f"WebView2 初始化超时（{detail}），保留现有缓存并改用独立应用窗口或浏览器打开面板", logging.WARNING)
            self._open_fallback(url)
            return
        if kind == "webview2-failed":
            has_runtime = webview2.portable_runtime_dir() is not None or webview2.installed_version() is not None
            with self._lock:
                should_retry = (
                    not self._closing
                    and not self._webview_retried
                    and not webview2.simulated()
                    and has_runtime
                )
                if should_retry:
                    self._webview_retried = True
                else:
                    self._no_webview2 = True
                    self._webview_broken = True
            if should_retry:
                _write_log(self.log, f"WebView2 初始化失败（{detail}），清理窗口缓存后重试一次", logging.WARNING)
                _quarantine_webview_cache(DATA_DIR / "webview", self.log)
                self._spawn_window(url)
                return
            _write_log(self.log, f"WebView2 初始化失败（{detail}），改用独立应用窗口或浏览器打开面板", logging.ERROR)
            self._open_fallback(url)
            return
        if kind == "no-webview2":
            with self._lock:
                self._no_webview2 = True
            _write_log(self.log, f"电脑上没有 WebView2（{detail}），改用独立应用窗口或浏览器打开面板", logging.WARNING)
        else:
            _write_log(self.log, f"Evo 窗口打不开，改用独立应用窗口或浏览器打开面板。原因：\n{detail}", logging.ERROR)
        self._open_fallback(url)

    def _start_server(self):
        if self._server is None:
            import panel_app  # 用到时才加载
            from werkzeug.serving import make_server

            for port in PANEL_PORTS:
                if not port_free(port):
                    continue
                try:
                    self._server = make_server("127.0.0.1", port, panel_app.app, threaded=True)
                except SystemExit as exc:
                    if exc.code != 1 or not isinstance(exc.__context__, OSError):
                        raise
                    _write_log(self.log, f"面板端口 {port} 无法监听：{exc.__context__}", logging.WARNING)
                else:
                    break
            else:
                _write_log(self.log, "打开面板失败：本机端口 5000–5019 均无法监听", logging.ERROR)
                return None
            threading.Thread(target=self._server.serve_forever, name="panel", daemon=True).start()
            threading.Thread(target=panel_app.warm_templates, name="panel-templates", daemon=True).start()
            self.url = f"http://127.0.0.1:{self._server.server_port}/"
            self.log(f"面板已启动：{self.url}")
        return self.url

    def close(self):
        with self._lock:
            if self._closing:
                return
            self._closing = True
            win, self._window = self._window, None
            shell, self._shell = self._shell, None
            srv = self._server
        if win is not None and win.is_alive():
            win.terminate()
        if shell is not None:
            shell.close()
        if srv is not None:
            srv.shutdown()
            srv.server_close()
            from panel_recordings import recording_test

            recording_test.close()


# ---------- 自检 ----------

def check_images(paths, log):
    """识别几张截图，把结果写进日志。打包后用来确认识别模型和配置都在；以后排查问题也能用。
    每张图各认一次游戏语言（screens.GameScreens），按认出的语言读（英文截图也能自检）。"""
    import game_lang
    from eliminated import read_eliminated
    from hud import TOP_FIELDS, TOP_LABELS, Hud
    from lobby import LobbyReader, describe
    from match_start import read_match_start
    from ocr import SMALL_CROP_PARAMS, create_engine, load_config, load_image
    from player_name import PlayerNameReader
    from screens import GameScreens
    from summary_page import is_champion, read_summary, show
    from xp_page import read_xp

    engine = create_engine(SMALL_CROP_PARAMS)
    detector = GameScreens(engine)
    hud = Hud(engine)
    if detector.missing or hud.missing:
        log(f"自检：这些画面没有参照图（config/templates/）：{'、'.join(detector.missing + hud.missing)}")
    for path in paths:
        try:
            img = load_image(path)
        except ValueError:
            log(f"自检 {path}：打不开这张图片")
            continue
        detector = GameScreens(engine)  # 每张图重新认语言（几张图可能是不同语言的）
        screen, lang = detector.detect(img), detector.lang
        cfg = load_config("summary.json", lang)
        if hud.lang != lang:
            hud.use_language(lang)
        problems = []
        if len(detector.detectors) > 1 and screen is not None:
            log(f"自检 {Path(path).name}：游戏语言 {game_lang.label(lang)}")
        if screen == "summary":
            results, problems = read_summary(engine, img, cfg)
            v = {k: show(r["value"]) for k, r in results.items()}
            name = PlayerNameReader(engine, load_config("player_name.json", lang)).read(img, "summary")
            text = (f"总结页 第 {v['placement']} 名，击杀/助攻/击倒 {v['kda']}，伤害 {v['damage']}，生存 {v['survival_time']}，"
                    f"玩家名 {name[0] if name else '没读到'}{'，捍卫者（冠军）' if is_champion(engine, img, cfg) else ''}")
        elif screen == "xp":
            r, problems = read_xp(engine, img, load_config("xp.json", lang))
            text = f"经验值页 RP {r['rp_delta']}，第 {r['placement']} 名，段位 {r['rank_tier']} {r['rank_division']} {r['rank_progress']}"
        elif screen == "match_start":
            r = read_match_start(engine, img, load_config("match_start.json", lang))
            text = f"开局画面 模式 {r['mode']}，地图 {r['map']}"
        elif screen == "eliminated":
            text = f"淘汰画面 第 {read_eliminated(engine, img, load_config('eliminated.json', lang))['placement']} 名"
        elif screen == "champion":
            text = "冠军横幅（捍卫者）"
        elif screen == "squad_out":
            text = "返回大厅按钮（小队已淘汰）"
        elif screen == "lobby":
            text = f"大厅 {describe(LobbyReader(engine, load_config('lobby.json', lang)).read(img))}"
        elif hud.own_legend(img) is not None:
            values, _, _ = hud.read_top(hud.top_snip(img))
            mates = [hud.legends.name(k) if k else "-" for k in hud.mate_legends(img)]
            top = "，".join(f"{TOP_LABELS[k]} {'-' if values[k] is None else values[k]}" for k in TOP_FIELDS)
            text = (f"对局中 自己 {hud.legends.name(hud.own_legend(img))}{'（倒地）' if hud.knocked(img) else ''}，"
                    f"队友 {'、'.join(mates)}；右上角 {top}")
        else:
            text = "观战（成盒以后）" if hud.spectating(img) else "没认出是哪个画面"
        log(f"自检 {Path(path).name}：{text}" + "".join(f"\n    ⚠ {p}" for p in problems))


# ---------- 托盘 ----------

class TrayShutdown:
    """托盘、更新和搬家共用一次退出。Win32 菜单回调只发起退出，不能在消息循环里等子进程。"""

    CLEANUP_WAIT = COLLECT_EXIT_WAIT + 10
    STOP_WAIT = 3
    QUIT_WAIT = 3

    def __init__(self, icon, recorder, panel, wake, logger):
        self.icon, self.recorder, self.panel = icon, recorder, panel
        self.wake, self.logger = wake, logger
        self.hotkey = None  # main 里建好快捷键后填上
        self.stopping = threading.Event()
        self._lock = threading.Lock()
        self._can_exit = threading.Event()  # 收尾完成 或已等到上限
        self._loop_done = threading.Event()
        self._tray_thread = threading.get_native_id()  # main 里创建 和 icon.run 同一个线程

    def request(self, reason):
        with self._lock:
            if self.stopping.is_set():
                return
            self.stopping.set()
        threading.Thread(target=self._watch, name="exit-watch", daemon=True).start()
        threading.Thread(target=self._close, args=(reason,), name="exit-cleanup", daemon=True).start()

    def _close(self, reason):
        self.logger.info(reason)
        self.wake.set()  # 读公告的线程在等它 不用等满半小时
        try:
            self.icon.visible = False  # 收尾期间不再弹出右键菜单
        except Exception:
            self.logger.exception("退出时隐藏托盘图标失败")
        steps = (("注销快捷键", self._stop_hotkey), ("停止记录", self.recorder.quit), ("关闭面板", self.panel.close))
        for name, close in steps:
            try:
                close()
            except Exception:
                self.logger.exception("退出时%s失败", name)
        self._can_exit.set()
        if not self._loop_done.is_set():
            try:
                self.icon.stop()
            except Exception:
                self.logger.exception("退出时停止托盘消息循环失败")

    def _stop_hotkey(self):
        if self.hotkey is not None:
            self.hotkey.stop()

    def _watch(self):
        # stop 可能阻塞 也可能已把 _running 置 False 却没退出 只认 icon.run 实际返回
        if not self._can_exit.wait(self.CLEANUP_WAIT):
            self.logger.error("退出收尾超过 %s 秒，停止等待", self.CLEANUP_WAIT)
            self._can_exit.set()
        if self._loop_done.wait(self.STOP_WAIT):
            return
        self.logger.warning("托盘消息循环未退出，向托盘线程发送 WM_QUIT")
        if not _user32.PostThreadMessageW(self._tray_thread, WM_QUIT, 0, 0):
            self.logger.error("向托盘线程发送 WM_QUIT 失败")
        if not self._loop_done.wait(self.QUIT_WAIT):
            self.logger.error("托盘消息循环仍未退出，强制结束 Evo")
            os._exit(1)

    def loop_finished(self):
        self._loop_done.set()
        if self.stopping.is_set():
            self._can_exit.wait(self.CLEANUP_WAIT)  # 系统提前结束消息循环时 也要留时间给录像收尾


def main():
    multiprocessing.freeze_support()  # 打包成 exe 后，子程序要靠这一行才能正常启动
    parser = argparse.ArgumentParser(description="Evo：托盘图标 + 后台自动记录")
    parser.add_argument("--game", nargs="+", default=sorted(GAME_PROCESSES),
                        help="把哪些进程当作游戏（测试用，默认 Apex 的进程名）")
    parser.add_argument("--check-seconds", type=float, default=5, help="多久看一次游戏有没有在运行（默认 5）")
    parser.add_argument("--background", action="store_true",
                        help="启动时不弹窗口，只待在托盘里（开机自启时用）")
    parser.add_argument("--no-window", action="store_true", help="启动时只启动面板服务，不弹窗口（测试用）")
    parser.add_argument("--check-image", type=Path, nargs="+", metavar="截图",
                        help="自检：识别这些截图，把结果写进日志后退出")
    # 一键更新时，旧的 Evo 用这几个参数打开新版本的 Evo.exe，让它把自己装进程序文件夹（见 updater.py）
    parser.add_argument("--apply-update", type=Path, metavar="程序文件夹", help=argparse.SUPPRESS)
    # 一键更新装好后、数据文件夹搬好后（data_move.py），新打开的 Evo 先等旧的退出
    parser.add_argument("--wait-pid", type=int, help=argparse.SUPPRESS)
    parser.add_argument("--from-version", default="", help=argparse.SUPPRESS)
    args = parser.parse_args()

    if args.apply_update:
        import updater

        updater.apply_update(args.apply_update, args.wait_pid, args.from_version)
        return

    if args.check_image:
        log = setup_logging().info
        log(f"Evo {storage.APP_VERSION} 自检")
        check_images(args.check_image, log)
        return

    if args.wait_pid:
        import updater

        updater.wait_exit(args.wait_pid, data_move.OLD_EXIT_WAIT)

    if already_running():
        # 再次双击 Evo：让已经在运行的那个把窗口弹出来，自己安静退出
        if INSTALLED_DATA is not None:
            print("安装版 Evo 正在运行（和源码版用同一个数据文件夹，只能开一个），已让它弹出窗口。")
            print("要用源码记录：先右键托盘图标 → 退出安装版，再运行 python code/evo_app.py")
            ask_running_evo_to_show()
        elif not ask_running_evo_to_show():
            tell_user("Evo 已经在运行了，请看任务栏右下角的托盘图标。")
        return

    hold_app_mutex()
    logger = setup_logging()
    log = _make_log(logger)
    # 后台线程里没接住的错误也写进日志（打包后没有终端窗口，出了问题只能看日志）
    threading.excepthook = lambda a: logger.error(f"后台线程 {a.thread.name if a.thread else ''} 出错",
                                                  exc_info=(a.exc_type, a.exc_value, a.exc_traceback))
    log(f"Evo {storage.APP_VERSION} 启动{'（源码运行）' if not FROZEN else ''}。数据文件夹：{DATA_DIR}；"
        f"把这些进程当作游戏：{'、'.join(args.game)}" + ("；只进托盘、不弹窗口（--background）" if args.background else ""))
    try:
        log(_startup_env_summary())
    except Exception as e:  # noqa: BLE001 启动环境摘要异常不阻断启动
        logger.warning("启动环境摘要采集失败：%s: %s", type(e).__name__, e)
    if INSTALLED_DATA is not None:
        backup_before_source_run(log)
    data_move.after_start(log)  # 刚搬过数据文件夹：删掉旧位置里搬走的东西，窗口顶部说一次
    import old_data

    old_data.scan(log)  # 数据文件夹里还没有战绩：找这台电脑上以前的战绩，窗口顶部问要不要接着用（要在写指路文件之前）
    data_move.remember_location(log)  # 数据文件夹记进 C 盘的指路文件：装了安装版、换了程序文件夹也找得到
    import installed
    import updater

    if FROZEN:
        just_updated = updater.after_start(log)  # 刚一键更新过：结果写进日志、窗口顶部显示一次；过一会儿删掉装过的版本

        def update_install_state():
            if just_updated:
                installed.after_update(log)  # 压缩包版一键更新以后原地变成安装版（2026-11-30 用户定的）
            installed.sync_registry(log)  # 安装版："应用和功能"里的版本号跟着一键更新改；记下数据文件夹给卸载程序用

        # 小安装程序被杀毒软件卡住时最多等 2 分钟：放在后台，不耽误托盘图标出来
        threading.Thread(target=update_install_state, name="install-state", daemon=True).start()
        webview2.unblock(log)  # 用 Windows 自带的解压缩解开的：去掉 DLL 上"从网上下载的"标记，不然窗口打不开
    autostart.after_start(log)  # 开机自启：程序换了位置、装了安装版就跟着改；状态写进日志

    icons = load_icons()
    tips = {"waiting": "等待 Apex 启动", "recording": "正在记录", "paused": "已暂停记录"}
    icon = pystray.Icon(APP_NAME, icons["waiting"], f"{APP_NAME} · {tips['waiting']}")

    def window_closed():
        """第一次关掉窗口时提示一下：Evo 没有退出，还在托盘里。只提示这一次。"""
        if not shutdown.stopping.is_set() and not app_settings.get("tray_tip_shown"):
            icon.notify("Evo 还在后台运行，打游戏时会自动记录。右键托盘图标可以退出。", APP_NAME)
            app_settings.set_value("tray_tip_shown", True)
            log("第一次关掉窗口：已提示 Evo 还在后台运行")

    panel = PanelServer(log, on_window_closed=window_closed)

    def refresh():
        if shutdown.stopping.is_set():
            return
        state = recorder.state
        text = tips[state] + (f"（已记 {recorder.saved} 局）" if recorder.saved else "")
        icon.icon = icons[state]
        icon.title = f"{APP_NAME} · {text}"
        icon.update_menu()

    recorder = Recorder(log, game_names=set(args.game), check_seconds=args.check_seconds, on_change=refresh)

    def toggle_pause(_icon, _item):
        if not shutdown.stopping.is_set():
            recorder.toggle_pause()

    import notice_check

    shutdown = TrayShutdown(icon, recorder, panel, notice_check.wake, logger)
    stop_update_checker = shutdown.stopping

    def show_window():
        if shutdown.stopping.is_set():
            return
        notice_check.wake.set()  # 上次读公告过了 5 分钟就再读一次
        panel.open()

    combo = hotkey_combo()
    key = hotkey.Hotkey(combo, _async_hotkey_action(show_window, log=log), log=log) if combo else None
    shutdown.hotkey = key  # 退出时先注销快捷键 收尾期间不再弹窗口

    def quit_app(_icon, _item):  # 托盘菜单的"退出"（pystray 只接受 0–2 个参数的函数）
        shutdown.request("正在退出……")

    # 一键更新：Apex 开着时不能安装；安装时新版本跑起来以后，让托盘程序像点了"退出"一样退出
    updater.connect(game_running=lambda: game_running(recorder.game_names),
                    quit_app=lambda: shutdown.request("一键更新：新版本已经开始安装，正在退出……"), log=log)
    # 搬数据文件夹：Apex 开着时不搬；搬的时候按住记录；搬好后打开新的 Evo，自己像点了"退出"一样退出
    data_move.connect(game_running=lambda: game_running(recorder.game_names), hold=recorder.hold,
                      quit_app=lambda: shutdown.request("数据文件夹搬好了，正在退出，新位置的 Evo 马上打开……"),
                      relaunch=data_move.relaunch)

    icon.menu = pystray.Menu(
        pystray.MenuItem(lambda _i=None: _panel_menu_text(key), lambda _i, _m: show_window(), default=True),
        pystray.MenuItem(lambda _m: "继续记录" if recorder.paused else "暂停记录", toggle_pause),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("退出", quit_app),
    )

    def setup(ic):
        try:
            ic.visible = True
            if shutdown.stopping.is_set():
                return
            recorder.start()
            listen_for_show(show_window)  # 再次双击 Evo 时弹出窗口
            if key is not None:
                key.start()
                threading.Thread(
                    target=_wait_and_report_hotkey,
                    args=(key, HOTKEY_WAIT, log, icon.notify, icon.update_menu, stop_update_checker),
                    name="hotkey-tell",
                    daemon=True,
                ).start()
            if not args.background and not shutdown.stopping.is_set():
                panel.open(window=not args.no_window)  # 先弹出窗口，其余低优后台检查随后并行启动
            if shutdown.stopping.is_set():
                return
            import panel_review_room

            if not panel_review_room.PRIVATE_DISABLE_OFFICIAL_UPDATES:
                start_update_checker(log, icon.notify, stop_update_checker,  # 用户同意了才联网检查新版本
                                     UPDATE_FIRST_DELAY_BACKGROUND if args.background else UPDATE_FIRST_DELAY)
            start_notice_checker(log, icon.notify, stop_update_checker,  # 公告：和检查新版本共用一个开关
                                 lambda: game_running(recorder.game_names),
                                 NOTICE_FIRST_DELAY_BACKGROUND if args.background else NOTICE_FIRST_DELAY)
            start_follow_checker(log, icon.notify, stop_update_checker,  # 关注的主播开播通知：玩家打开了才联网
                                 lambda: game_running(recorder.game_names),
                                 FOLLOW_FIRST_DELAY_BACKGROUND if args.background else FOLLOW_FIRST_DELAY)
            start_telemetry(log, stop_update_checker,  # 用户同意了才发匿名统计
                            STATS_FIRST_DELAY_BACKGROUND if args.background else STATS_FIRST_DELAY)
            try:  # 绑定了微信小程序才联网，定时上传战绩（cloud_sync.py）。打包时可以去掉它
                import cloud_sync  # （tools/evo.spec 的 WITH_CLOUD，小程序上线前的 0.4.x 就是这样）：没有就不同步
            except ImportError:
                cloud_sync = None
            if cloud_sync is not None:
                cloud_sync.start(log, stop_update_checker, background=args.background)
            import cloud_backup  # 登录了 Evo 账户才联网：Apex 没开时隔几个小时把数据库备份到云端（cloud_backup.py）

            cloud_backup.start(log, stop_update_checker, background=args.background)
            import match_sync

            match_sync.start(log, stop_update_checker)
            import pool_leftovers  # 0.8.1–0.8.4 素材池自动上传没传的截图：删掉（Evo 不再自动上传，2026-12-08）
            import squad_leftovers  # 0.8.3–0.8.5 组队大厅留下的几个小文件、设置、消息：删掉（组队大厅下线了，2026-12-10）

            def clean_then_move():  # 先删完再看要不要自动搬数据文件夹，免得搬到一半文件没了
                pool_leftovers.clean(log)
                squad_leftovers.clean(log)
                data_move.watch_auto_move(log, stop_update_checker)  # 数据还在 C 盘旧的默认位置：Apex 没开时自动搬到程序旁边

            threading.Thread(target=clean_then_move, name="pool-leftovers", daemon=True).start()
        except Exception:  # noqa: BLE001  打包后没有终端窗口：出错要写进日志，不然什么都看不到
            logger.exception("启动时出错")

    if not args.background:
        panel.warm()
    try:
        icon.run(setup=setup)
    finally:
        shutdown.loop_finished()
    if key is not None:
        key.stop()  # 可重复调 系统直接结束消息循环时也要注销
    log("Evo 已退出")


if __name__ == "__main__":
    main()
