"""本地面板：用浏览器查看和修正战绩。只在本机（127.0.0.1）运行；会联网的只有"检查更新"和公告（update_check.py、
notice_check.py，共用一个开关，可以关掉）、你点了才下载的一键更新（updater.py）、你同意了才发送的匿名统计（telemetry.py），
和你打开"电竞"页（0.6.0、0.6.1 里叫"赛事"）时下载的赛程、查名单里的直播间在不在播（esports_data.py、live_status.py，不发送任何战绩），
以及你在设置页点了才发送的日志（send_logs.py）。

运行：python code/panel_app.py                    读正式数据库 data/evo.db
演示：python code/panel_app.py --db data/demo.db   读伪数据（先运行 python tools/demo_data.py 生成）
启动前先看端口：不带 --port 时从 5000 起在 5000–5019 里挑一个空闲的（被占用就往后，全占满时打印一句人话退出）；
用 --port 指定的端口被占用时直接报错退出，不硬绑（Windows 上 SO_REUSEADDR 会让绑定"成功"却收不到请求，浏览器白屏）。
启动后会自动打开浏览器，打开的是真正用上的那个端口；在终端按 Ctrl+C 关闭面板。

这个文件只留应用本身（安全检查、每页都有的东西、启动）；每一页各在一个 panel_*.py 里（在下面注册）：总览 panel_overview.py、
战绩 panel_matches.py、数据 panel_stats.py、分享卡片 panel_share.py，设置页、提示音、数据文件夹、检查更新、游戏账号等也各是一个。
几页共用的小函数在 panel_common.py、范围和模式在 panel_ranges.py、一局显示的文字在 panel_rows.py、统计和表格在 panel_charts.py
（见 docs/面板.md 开头）。
"""

import argparse
import base64
import functools
import hashlib
import io
import mimetypes
import os
import re
import secrets
import socket
import threading
import time
import webbrowser
from pathlib import Path
from urllib.parse import urlparse

from flask import (Flask, Response, abort, flash, g, jsonify, request, session,
                   url_for)

import app_settings
import autostart
import data_move
import evo_usage
import game_accounts
import installed
import messages
import notice_center
import old_data
import panel_account
import panel_common
import panel_data
import panel_esports
import panel_feedback
import panel_game_accounts
import panel_packs
import panel_promo
import panel_recordings
import panel_review_room
import panel_seasons
import panel_matches
import panel_messages
import panel_overview
import panel_settings
import panel_share
import panel_sounds
import panel_stats
import panel_tools
import panel_ui_calibration
import panel_update
import platform_account
import storage
import telemetry
import update_check
import updater
try:  # 账户页"微信小程序"一块（2026-12-01 以前在设置页）。打包时可以去掉它（tools/evo.spec 的 WITH_CLOUD，小程序上线前的 0.4.x 就是这样）
    import panel_cloud  # ：没有就不显示这一块
except ImportError:
    panel_cloud = None
from panel_common import NAV, account_view, autosave, back_to_page, db, db_path, is_demo_db, time_text
from panel_ranges import DEFAULT_RANGE
from panel_settings import FEEDBACK_GROUP, season_countdown, sidebar_auto_seconds
from panel_update import notice_center_view
from paths import PANEL_DIR
from ui_calibration import state as ui_cal_state

# 面板文件的类型写死：Flask 按 Windows 注册表判断文件类型，有的软件会把 .css 改成 text/plain，
# WebView2 和浏览器就不用这个样式表，面板只剩一堆没排好的文字
for _type, _ext in (("text/css", ".css"), ("text/javascript", ".js"), ("text/javascript", ".mjs"), ("font/woff2", ".woff2"),
                    ("image/webp", ".webp"), ("image/png", ".png"), ("image/jpeg", ".jpg")):
    mimetypes.add_type(_type, _ext)

# "你是从哪儿知道 Evo 的"的选项（2026-11-30 用户定的；值见 telemetry.SOURCES，顺序就是页面上的顺序）
SOURCE_LABELS = (("bilibili", "B站"), ("douyin", "抖音"), ("xiaoheihe", "小黑盒"), ("qq", "QQ群"), ("friend", "朋友"),
                 ("other", "其他"))


# ---- 设置页 ----


# 右上角"Evo 官方合作小程序：派圈助手"（2026-10-28 用户要求，0.4.3 起；先只放总览页，用户觉得突兀，改成每一页都有）：
# 点了弹出派圈助手的小程序码，用手机微信扫
# （电脑上没有能直接打开小程序的链接）。图片是从微信公众平台"小程序码及线下物料下载"下载的；没有这张图时不显示按钮
PARTNER_QR = "partner/paiquan.png"
PARTNER_ICON = "partner/paiquan-icon.png"  # 按钮前面的派圈助手图标（用户给的 2048 像素原图裁掉空边、缩成 64 像素）


def partner_qr():
    """派圈助手的小程序码（panel/static 里的路径）；没有这张图返回 None。"""
    return PARTNER_QR if (PANEL_DIR / "static" / PARTNER_QR).is_file() else None

# ---- 多账号 ----
SIMILAR_NAME = 0.6  # 新名字和某个账号的名字这么像，弹窗里提示"名字很像"（可能是识别误差，也可能是改名）

app = Flask(__name__, template_folder=str(PANEL_DIR / "templates"), static_folder=str(PANEL_DIR / "static"))
app.secret_key = secrets.token_hex(16)  # 每次启动随机生成，用于页面上的提示消息
app.config["TOKEN"] = secrets.token_urlsafe(16)  # 修改、删除时要带上的口令
app.config["DB"] = storage.DB_PATH
panel_common.app = app
if panel_cloud is not None:
    app.register_blueprint(panel_cloud.bp)  # 账户页"微信小程序"：绑定、解绑、立即同步（panel_cloud.py）
app.register_blueprint(panel_seasons.bp)  # 数据页的「赛季」标签：录入历史赛季数据（panel_seasons.py）
app.register_blueprint(panel_packs.bp)  # 开箱流水、凭证和火花保底进度
app.register_blueprint(panel_account.bp)  # 账户页：Evo 账户、云备份、游戏账号、换头像（panel_account.py；从侧边栏的账户块进）
app.register_blueprint(panel_promo.bp)  # 赞助位：侧边栏小卡、总览页卡片（panel_promo.py；清单空着时不显示，promo_data.py）
app.register_blueprint(panel_esports.bp)  # "电竞"页面：赛事列表，从这里进看直播页（panel_esports.py）
app.register_blueprint(panel_feedback.bp)  # "反馈"页面：反馈版，玩家发反馈、顶、举报（panel_feedback.py）
app.register_blueprint(panel_recordings.bp)  # "录像"页面：整局录像的列表和播放（panel_recordings.py；内测中）
app.register_blueprint(panel_review_room.bp)  # "复盘"页面：私房多人复盘房与录像盘缓存（panel_review_room.py）
app.register_blueprint(panel_tools.bp)  # "工具"页面：一页卡片，点进各个小工具（第一个是启动项；panel_tools.py）
app.register_blueprint(panel_ui_calibration.bp)
app.register_blueprint(panel_ui_calibration.api)
app.register_blueprint(panel_messages.bp)  # "消息"页面：消息中心（公告、开播、新版本、电脑；panel_messages.py，记录在 messages.py）
app.register_blueprint(panel_settings.bp)  # "设置"页面和页面上的大部分开关（panel_settings.py）
app.register_blueprint(panel_sounds.bp)  # 设置页"提示音"一栏（panel_sounds.py）
app.register_blueprint(panel_data.bp)  # 设置页"数据"一节：搬数据文件夹、截图、清空、导出、传到手机（panel_data.py）
app.register_blueprint(panel_update.bp)  # 检查更新、一键更新、公告卡片（panel_update.py）
app.register_blueprint(panel_game_accounts.bp)  # 多账号：新玩家名弹窗、切换账号、游戏账号的改名合并删除（panel_game_accounts.py）
# 总览、战绩、数据三页和分享卡片（2026-12-11 从这个文件拆出去的；端点名不加前缀，模板里的 url_for 不变，见 panel_common.Routes）
panel_overview.routes.register(app)  # 总览页（panel_overview.py）
panel_matches.routes.register(app)  # 战绩页：列表、修正、删除、识别截图（panel_matches.py）
panel_stats.routes.register(app)  # 数据页"我的""全体玩家"、六维图（panel_stats.py）
panel_share.routes.register(app)  # 分享战绩的卡片图片（panel_share.py）


# ---------- 数据库连接：每次网页请求打开一次，请求结束时关闭 ----------


@app.teardown_appcontext
def close_db(_exc):
    conn = g.pop("db", None)
    if conn is not None:
        conn.close()


_STYLE_IMPORT_RE = re.compile(r'^@import\s+url\("([^"]+)"\);[^\n]*\r?\n?', re.M)


def _build_style_bundle():
    """把 panel/static/style.css 的同目录 @import 拼成单份字节并算版本指纹：
    页面带 ?v=<指纹> 请求时一次拿到整份且可长期缓存，裸 /static/style.css 保持原样不破坏测试与外部引用。"""
    static_dir = PANEL_DIR / "static"
    entry = static_dir / "style.css"
    try:
        raw = entry.read_text(encoding="utf-8")
    except OSError:
        return b"", storage.APP_VERSION

    def inline(match):
        name = match.group(1)
        if "/" in name or "\\" in name or ".." in name or not name.endswith(".css"):
            return match.group(0)
        part = static_dir / name
        if not part.is_file():
            return match.group(0)
        return part.read_text(encoding="utf-8") + "\n"

    bundled = _STYLE_IMPORT_RE.sub(inline, raw).encode("utf-8")
    digest = hashlib.sha256(storage.APP_VERSION.encode("utf-8") + b"\0" + bundled).hexdigest()[:10]
    return bundled, digest


_STYLE_BUNDLE, ASSET_TAG = _build_style_bundle()
# 此处有意为之 写入 jinja globals 使未带 with context 的宏也能读到 asset_tag
app.jinja_env.globals["asset_tag"] = ASSET_TAG


@app.after_request
def cache_fonts(response):
    """静态资源缓存与防旧页滞留：
    - 字体和带当前版本指纹 ?v=<ASSET_TAG> 的静态资源长期缓存，切页不反复 304 阻塞渲染或闪图标
    - 动态 HTML 加 no-store，避免无后退按钮的 WebView2 窗口把历史页面留在 BFCache 里抬高内存"""
    if request.method == "POST" and request.endpoint in ("settings.autostart_setting", "settings.autostart_remind"):
        invalidate_autostart_cache()
    versioned = request.args.get("v") == ASSET_TAG and (
        request.path.startswith("/static/") or request.path == "/app-icon.png"
    )
    static_img = request.path.startswith("/static/") and request.path.lower().endswith(
        (".svg", ".png", ".jpg", ".jpeg", ".webp")
    )
    if (request.path.startswith("/static/fonts/") or versioned) and response.status_code in (200, 304):
        response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    elif static_img and response.status_code in (200, 304):
        response.headers["Cache-Control"] = "public, max-age=600"
    elif response.mimetype == "text/html":
        response.headers.setdefault("Cache-Control", "no-store")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Content-Security-Policy", "frame-ancestors 'none'")
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    return response


# ---------- 安全检查 ----------

@app.before_request
def security_checks():
    # 只接受用本机地址访问（防止恶意网页通过"DNS 重绑定"冒充本机来读数据）
    if request.host.split(":")[0] not in ("127.0.0.1", "localhost"):
        abort(403)
    if request.headers.get("Sec-Fetch-Site") == "cross-site":
        abort(403)
    if request.method == "POST" and request.blueprint in ("ui_calibration", "ui_calibration_api"):
        # 读取表单口令前限制请求大小，给截图之外的表单字段留出空间。
        limit = panel_ui_calibration.MAX_IMAGE_BYTES if request.endpoint == "ui_calibration.upload" else 0
        request.max_content_length = limit + 1024 * 1024
    if request.method in ("GET", "HEAD") and request.path == "/static/style.css" and request.args.get("v") == ASSET_TAG and _STYLE_BUNDLE:
        return Response(_STYLE_BUNDLE, mimetype="text/css; charset=utf-8")
    # 修改、删除必须带上口令（防止别的网页偷偷替你提交）
    if request.method == "POST" and not secrets.compare_digest(
        str(request.form.get("token") or "").encode(), app.config["TOKEN"].encode()
    ):
        abort(403)
    # 正在搬数据文件夹（data_move.py）：这时改的东西会留在旧位置、被删掉，所以先不让改。
    # 页面在后台报的使用时长（匿名统计）、读赞助位清单不提示，悄悄丢掉
    if request.method == "POST" and data_move.busy() and request.endpoint in ("settings.telemetry_activity", "promo.refresh"):
        return "", 204
    if request.method == "POST" and data_move.busy():
        text = "正在搬数据文件夹，搬完 Evo 会重新打开，到时候再改。"
        if autosave():  # 设置页改了就存：写在那一行下面
            return jsonify({"ok": False, "text": "没保存：" + text, "error": "没保存：" + text}), 409
        flash(text, "error")
        return back_to_page()


def nav_items():
    """侧边栏的导航。录像页常驻（2026-12-01 用户要的；以前只在设置里打开了录像、或者已经有录像时才显示）：
    没开过录像的玩家点进去看到试验阶段的提示（recordings.html）。"""
    return NAV


def christmas_until():
    """只在本机 2026 年圣诞期间返回装扮截止时间（毫秒）。"""
    if "20261223" <= time.strftime("%Y%m%d") < "20261228":
        return int(time.mktime((2026, 12, 28, 0, 0, 0, 0, 0, -1))) * 1000
    return 0


@app.context_processor
def template_globals():
    private_no_update = bool(panel_review_room.PRIVATE_DISABLE_OFFICIAL_UPDATES)
    offer = None if private_no_update else update_check.available()
    # 找到了以前的战绩（old_data.py）：比别的提问都先问，别的等它回答了再问（改用以后 Evo 重新打开，读的是那份里的设置）
    ask_old = old_data.offer()
    ask_update = False if private_no_update else (not ask_old and app_settings.get("update_auto") is None)
    ask_start = not ask_old and not ask_update and ask_autostart()
    ask_desk = not ask_old and not ask_update and not ask_start and installed.ask_desktop()
    ask_stats = (not ask_old and not ask_update and not ask_start and not ask_desk
                 and telemetry.consent() is None)
    ask_src = (request.endpoint == "overview" and not ask_old and not ask_update and not ask_start
               and not ask_desk and not ask_stats and telemetry.ask_source())
    ask_platform = (not ask_old and not ask_update and not ask_start and not ask_desk
                    and not ask_stats and not ask_src and platform_account.needs_prompt())
    return {
        # 在 Evo 自己的窗口里打开（app_window.py 会在 User-Agent 里带上 EvoApp）：显示自定义标题栏
        "in_app": "EvoApp/" in request.headers.get("User-Agent", ""),
        "asset_tag": ASSET_TAG,
        "christmas_until": christmas_until(),
        "token": app.config["TOKEN"],
        "cal_onboarding": _calibration_status_cached(),
        "sidebar_auto_seconds": sidebar_auto_seconds(),
        "is_demo": is_demo_db(),
        "db_name": db_path().name,
        "nav": nav_items(),
        "switch": page_switch(),
        "default_range": DEFAULT_RANGE,  # 范围按钮：默认的那个不写进网址（_range.html）
        # 新的 Evo 用的是还没有战绩的数据文件夹、这台电脑上找到了以前的战绩：顶部问要不要接着用（2026-12-02 反馈版 #63）
        "ask_old_data": ask_old,
        # 检查更新：还没问过要不要自动检查 → 页面顶部问一次；已知有新版本 → 顶部提示条（一键更新的各个阶段见 updater.state）
        "ask_update": ask_update,
        # 开机自启：没开着时在首页（总览）问（2026-12-02 用户定的）；回答了上面那个以后才问，后面几个提问等它回答了再问
        "ask_autostart": ask_start if request.endpoint == "overview" else None,
        # 压缩包版一键更新以后原地变成了安装版：问一次要不要桌面快捷方式（2026-11-30 用户定的；见 installed.py）
        "ask_desktop": ask_desk,
        # 匿名统计：前面的都回答了以后再问（默认不发；见 telemetry.py）
        "ask_telemetry": ask_stats,
        # 自动识别本机 Steam 与 EA 账号 默认关闭 首次打开询问一次
        "ask_platform_account": ask_platform,
        # "你是从哪儿知道 Evo 的"（2026-11-30）：开了匿名统计、还没答过的，在总览页顶部问一次（前面的提问都答完了才问）
        "ask_source": ask_src,
        "source_options": SOURCE_LABELS,
        # 匿名统计开着、在 Evo 窗口里：页面在后台报这一页在前台的秒数（base.html 的脚本；telemetry.add_activity）
        "activity_page": activity_page(),
        "update_offer": offer,
        "update_job": updater.state(offer),
        "update_result": updater.take_result(),  # 刚一键更新过：顶部说一次"已更新到 x.y.z"或"没装上"
        # 公告卡片（notice_center.py，2026-12-07 取代顶部的公告提示条）：base.html 里调一次；托盘新开窗口以后的第一页才可能弹
        "notice_center": notice_center_view,
        # 搬数据文件夹（data_move.py）：正在搬时顶部显示进度；刚搬好时顶部说一次搬到了哪里
        "move_job": data_move.state(),
        "move_result": data_move.take_result(),
        "version": storage.APP_VERSION,
        # 多账号：认出了新的玩家名 → 弹窗问"是不是同一个人"；有 2 个以上账号时，右上角切换账号
        "name_question": name_question(),
        "account_view": account_view(),
        # 侧边栏的账户块和菜单（_side.html）：登录了的 Evo 账户和头像（panel_account.me_view；不联网）
        "me": panel_account.me_view(),
        # 侧边栏的铃铛（消息中心，2026-12-05）：没读的消息有几条（只读本机文件，还没有消息时是 0）
        "unread_messages": _unread_messages_cached(),
        # 侧边栏下面的「Evo 占用」（_usage.html，每一页都有）、总览页的「赛季倒计时」（_season_countdown.html）：用到时才算
        "usage_card": usage_card,
        "season_countdown": season_countdown,
        # "Evo 官方合作小程序：派圈助手"（总览页"关注我"那一栏、设置页鸣谢卡片）：没有小程序码图片时是 None，不显示
        "partner": partner_qr(),
        "partner_icon": PARTNER_ICON,
        # QQ 群号：设置页"关于 Evo"、反馈页连不上时写
        "feedback_group": FEEDBACK_GROUP,
    }


def activity_page():
    """这一页在匿名统计里叫什么（telemetry.PAGES）：只在 Evo 窗口里、开了匿名统计时有，别的时候是 None（页面不报时长）。"""
    if "EvoApp/" not in request.headers.get("User-Agent", "") or telemetry.consent() is not True:
        return None
    name = telemetry.page_name(request.endpoint)
    return "stats_all" if name == "stats" and request.args.get("view") == "all" else name


_AUTOSTART_CACHE_TTL = 5.0
_AUTOSTART_DEFAULT_RUN = r"Software\Microsoft\Windows\CurrentVersion\Run"
_AUTOSTART_DEFAULT_APPROVED = r"Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\Run"
_autostart_cache = None
_autostart_epoch = 0
_autostart_lock = threading.Lock()
_unread_cache = None
_unread_lock = threading.Lock()
_cal_status_cache = None
_cal_status_lock = threading.Lock()


def invalidate_autostart_cache():
    """清空开机自启提示短 TTL 缓存并递增代数防在途旧值写回"""
    global _autostart_cache, _autostart_epoch
    with _autostart_lock:
        _autostart_epoch += 1
        _autostart_cache = None


def ask_autostart():
    """首页要不要问"开机自动启动"（2026-12-02 用户定的）：没开着、没推迟、没点过"永远不再提醒我"（见 autostart.remind_state）。
    不问返回 None；要问返回 {"snoozed": 推迟过没有}。"""
    global _autostart_cache
    # 此处有意为之 重定向注册表键时直读 确保隔离测试与自定义键位实时生效
    if autostart.RUN_KEY != _AUTOSTART_DEFAULT_RUN or autostart.APPROVED_KEY != _AUTOSTART_DEFAULT_APPROVED:
        return autostart.remind_state()
    if autostart.unavailable() or app_settings.get(autostart.NEVER_KEY):
        return None
    after = app_settings.get(autostart.REMIND_KEY)
    if isinstance(after, (int, float)) and autostart.time.time() < after:
        return None
    key = (autostart.EXE, autostart.RUN_KEY, autostart.APPROVED_KEY, after is not None)
    now_mono = time.monotonic()
    with _autostart_lock:
        epoch = _autostart_epoch
        if _autostart_cache is not None and _autostart_cache[0] == key and 0 <= now_mono - _autostart_cache[1] < _AUTOSTART_CACHE_TTL:
            return dict(_autostart_cache[2]) if _autostart_cache[2] is not None else None
    result = autostart.remind_state()
    with _autostart_lock:
        if _autostart_epoch == epoch:
            _autostart_cache = (key, now_mono, dict(result) if result is not None else None)
    return result


def _unread_messages_cached():
    """按消息库主文件与 WAL 指纹缓存未读数 无变化时跳过打开 SQLite"""
    global _unread_cache
    path = messages.PATH
    if not path.is_file():
        with _unread_lock:
            _unread_cache = None
        return 0
    stamp = game_accounts.file_change_stamp(str(path))
    if stamp is None:
        return messages.unread()
    key = (os.path.normcase(str(path)), stamp)
    now_mono = time.monotonic()
    with _unread_lock:
        if _unread_cache is not None and _unread_cache[0] == key and 0 <= now_mono - _unread_cache[2] < 60.0:
            return _unread_cache[1]
    count = messages.unread()
    post_stamp = game_accounts.file_change_stamp(str(path))
    if post_stamp == stamp:
        with _unread_lock:
            _unread_cache = (key, count, now_mono)
    return count


def _stat_sig(path):
    try:
        st = os.stat(path)
        return (st.st_ino, st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def _calibration_stamp():
    """按校准状态 健康记录和配置目录文件指纹生成缓存键"""
    state_path = ui_cal_state._path(None)
    cal_root = panel_ui_calibration.ProfileStore().root
    health_path = cal_root / "health.json"
    profiles_dir = cal_root / "profiles"
    entries = []
    try:
        with os.scandir(profiles_dir) as it:
            for entry in it:
                if entry.name.lower().endswith(".json"):
                    st = entry.stat(follow_symlinks=False)
                    entries.append((entry.name, st.st_ino, st.st_mtime_ns, st.st_size))
    except OSError:
        entries = None
    else:
        entries.sort()
    return (
        os.path.normcase(str(state_path)),
        _stat_sig(state_path),
        os.path.normcase(str(health_path)),
        _stat_sig(health_path),
        os.path.normcase(str(profiles_dir)),
        tuple(entries) if entries is not None else None,
    )


def _calibration_status_cached():
    """无校准文件变动时复用状态结果 避免每次切页扫描目录"""
    global _cal_status_cache
    stamp = _calibration_stamp()
    with _cal_status_lock:
        if _cal_status_cache is not None and _cal_status_cache[0] == stamp:
            return _cal_status_cache[1]
    status = panel_ui_calibration.build_calibration_status()
    post_stamp = _calibration_stamp()
    if post_stamp == stamp:
        with _cal_status_lock:
            _cal_status_cache = (stamp, status)
    return status


panel_seasons.account_names = lambda: account_view()["names"]  # "赛季"页面也只看选中的账号
panel_seasons.account_id_fn = lambda: account_view()["account_id"]
panel_packs.account_view = account_view
panel_packs.db = db


def game_account_rows():
    """账户页"游戏账号"一块：每个游戏账号加上"最近一局"的说法（原来设置页"账号"一栏用的，2026-12-01 挪到账户页）。"""
    return [{**a, "last_text": time_text(a["last"]),
             "name_stats": [{**one, "last_text": time_text(one["last"])} for one in a["name_stats"]]}
            for a in account_view()["accounts"]]


panel_account.game_accounts = game_account_rows
panel_account.db_name = lambda: db_path().name
panel_account.match_total = lambda: storage.query_matches(db(), limit=1)[1]


def name_question():
    """弹窗要问的新玩家名（最早出现的那个）和可以合并到的账号。没有要问的，或者这个窗口里点过"稍后再问"，返回 None。
    新名字的局在回答之前先单独算一个账号，不会丢。"""
    if session.get("names_later"):
        return None
    everyone = account_view()["accounts"]
    pending = [a for a in everyone if not a["confirmed"]]
    known = [a for a in everyone if a["confirmed"]]
    if not pending:
        return None
    new = pending[0]
    if not known:  # 原来的账号的局都删光了：没有可合并的，直接当作一个账号（几种写法一起）
        storage.answer_account(db(), new["id"])
        g.pop("account_view", None)
        return None
    choices = [{
        "id": a["id"],
        "name": a["display_name"],
        "games": a["games"],
        "last": time_text(a["last"]),
        "similar": max((storage.name_similarity(n, new["name"]) for n in a["names"]), default=0.0) >= SIMILAR_NAME,
        "order": a["last"],
    } for a in known]
    choices.sort(key=lambda c: (c["similar"], c["order"]), reverse=True)  # 名字很像的排在前面，其余按最近玩过的排
    return {
        "id": new["id"],
        "name": new["name"],
        "games": new["games"],
        "packs": new.get("packs", 0),
        "last": time_text(new["last"]),
        "more": len(pending) - 1,  # 后面还有几个新名字要问
        "accounts": choices,
    }


def page_switch():
    """这次是不是从另一个页面切过来的（看浏览器带来的"上一页"地址）。是的话播放切换动效：
    内容从下往上淡入（enter），侧边栏里选中那一项的底色从上一页的那一项滑过来（shift = 从下面第几项过来，负数是上面；
    滑多远由 _side.html 里的脚本按实际位置量）。
    同一页里的操作（展开某一局、筛选、保存……）不播放。"""
    came_from = urlparse(request.referrer or "").path
    if came_from == request.path:
        return {"enter": False, "shift": 0}
    paths = [url_for(endpoint) for endpoint, _ in nav_items()]  # 按显示出来的算（"录像"可能藏着）
    shift = paths.index(came_from) - paths.index(request.path) if came_from in paths and request.path in paths else 0
    return {"enter": True, "shift": shift}


# ---------- 数据页的统计 ----------


@app.template_global()
def embed(filename):
    """static 里的文件 → data: 网址，嵌进分享卡片（SVG 当图片显示时不能引用别的文件）。只用于代码里写定的文件。"""
    return _embedded(filename)


@functools.lru_cache(maxsize=64)
def _embedded(filename):
    path = Path(app.static_folder) / filename
    kind = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    return f"data:{kind};base64,{base64.b64encode(path.read_bytes()).decode()}"


@app.template_global()
def embed_icon():
    return "data:image/png;base64," + base64.b64encode(icon_png()).decode()


def usage_card():
    """右上角「Evo 占用」要的东西（evo_usage.card）：现在的，和最近几局对局中的平均。"""
    return evo_usage.card(db_path())


@app.get("/usage")
def usage_now():
    """右上角「Evo 占用」（evo_usage.py）：页面开着时每 2 秒问一次，回格式化好的文字 {"cpu", "memory", "parts"}。"""
    return jsonify(evo_usage.now_view(evo_usage.cached(max_age=1.5)))


# ---------- 设置页 ----------


# ---------- 检查更新（update_check.py） ----------


# ---------- 多账号：新玩家名的弹窗（base.html） ----------


_icon_png = None


def icon_png():
    """Evo 的图标（64×64 PNG）。和托盘、exe 用的是同一个（见 icons.py）。"""
    global _icon_png
    if _icon_png is None:
        from icons import base_icon

        buf = io.BytesIO()
        base_icon(64)[0].save(buf, "PNG")
        _icon_png = buf.getvalue()
    return _icon_png


@app.route("/app-icon.png")
def app_icon():
    """Evo 的图标（窗口标题栏、浏览器标签页用）。"""
    return Response(icon_png(), mimetype="image/png")


_WARM_TEMPLATES = (
    "overview.html", "matches.html", "recordings.html", "stats.html",
    "settings.html", "_settings_recording.html", "_finance.html", "_shots.html",
    "esports.html", "esports_scrims.html", "esports_weekly.html",
)


def warm_templates():
    """后台预编译高频模板，避免首次点进设置页等页面时同步编译卡顿。"""
    for name in _WARM_TEMPLATES:
        try:
            app.jinja_env.get_template(name)
        except Exception:  # noqa: BLE001 预热失败不影响按需编译
            pass


# ---------- 启动 ----------

# 不带 --port 时按 5000 起往后挑：和 evo_app.py 里托盘程序挑端口用的一样（同一台电脑上，源码版和托盘版不抢同一个端口）
PANEL_PORTS = range(5000, 5020)


def port_free(port):
    """本机 127.0.0.1:port 上有没有程序在听着（true = 空闲）。判据和 evo_app.port_free 一样：连一下，连不上算空闲。
    Windows 上 SO_REUSEADDR 会让 bind 在别人后面"成功"、却一个请求都收不到（浏览器白屏），所以起服务之前先探，
    不能只看 app.run 没报错。"""
    with socket.socket() as sock:
        sock.settimeout(0.2)
        return sock.connect_ex(("127.0.0.1", port)) != 0


def pick_port(start=PANEL_PORTS.start, tries=len(PANEL_PORTS)):
    """从 start 开始往后试 tries 个端口，返回第一个空闲的；都有人听着时返回 None。
    探测和真正绑定之间还有极小的空档，只有别的程序恰好在这一瞬抢到端口才会白屏，重开一次面板就好。"""
    for port in range(start, start + tries):
        if port_free(port):
            return port
    return None


def main():
    parser = argparse.ArgumentParser(description="打开本地战绩面板")
    parser.add_argument("--db", type=Path, default=storage.DB_PATH, help="数据库文件（默认 data/evo.db）")
    parser.add_argument("--port", type=int, default=None,
                        help=f"端口（默认 {PANEL_PORTS.start}；被占用时从 {PANEL_PORTS.start} 往后挑一个空闲的）")
    parser.add_argument("--no-browser", action="store_true", help="不自动打开浏览器")
    args = parser.parse_args()

    port = PANEL_PORTS.start if args.port is None else args.port
    if args.port is None:
        picked = pick_port(port)
        if picked is None:
            print(f"面板端口 {PANEL_PORTS.start}–{PANEL_PORTS.stop - 1} 都被占着："
                  f"先关掉别的 Evo 或别的程序，再启动面板。")
            return 1
        if picked != port:
            print(f"端口 {port} 被占用，改用 {picked}。")
        port = picked
    elif not port_free(port):
        # 玩家/脚本指明了端口：不硬绑，也不偷偷换（换了等于"终端说成功、实际访问不到"，就是这次要修的那个毛病）
        print(f"端口 {port} 被占用：127.0.0.1:{port} 上已经有程序在监听，面板没有启动。\n"
              f"先关掉占着它的程序；或者不带 --port 启动，面板会在 "
              f"{PANEL_PORTS.start}–{PANEL_PORTS.stop - 1} 里挑一个空闲的。")
        return 1

    app.config["DB"] = args.db
    notice_center.request_open()  # 单独打开面板也算新开窗口：第一页弹公告卡片（同从托盘打开）
    url = f"http://127.0.0.1:{port}/"
    print(f"面板地址: {url}   数据库: {args.db.resolve()}")
    print("在终端按 Ctrl+C 关闭面板。\n")
    if not args.no_browser:
        threading.Timer(1.0, webbrowser.open, [url]).start()
    try:
        app.run(host="127.0.0.1", port=port, debug=False)
    except SystemExit as exc:  # 探测完到真正绑定之间端口刚被抢走：Werkzeug 把 OSError 转成了 SystemExit(1)
        if exc.code != 1 or not isinstance(exc.__context__, OSError):
            raise
        print(f"端口 {port} 绑定失败：{exc.__context__}\n可能是刚被别的程序抢走了，重新运行面板会再挑一个空闲端口。")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
