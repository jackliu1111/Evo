"""Evo 窗口各个页面共用的小函数（2026-12-10 从 panel_app.py 拆出来；不注册路由，panel_app 和各个 panel_*.py 都可以直接导入）：
- 数据库连接（每次网页请求打开一次，panel_app 在请求结束时关掉）、数据库文件在哪
- 设置页"改了就存"的回法（autosave、setting_saved）、页面顶部的按钮点完跳回原来的页面（back_to_page）
- 多账号：现在看的是哪个账号（account_view）、账号的展示名
- 几个显示用的小函数（时间、正负号、文件大小、屏幕分辨率）和传奇头像
"""

import json
import threading
from datetime import date, datetime, timedelta

from flask import flash, g, jsonify, redirect, request, session, url_for

import account_store
import app_settings
import calibration
import game_window
import panel_account
import storage
from paths import CONFIG_DIR, PANEL_DIR


# 侧边栏的导航：(页面, 显示名)。顺序也决定切换页面时，选中标签的底色从哪边滑过来。
# 「赛季」页 2026-12-03 并进数据页（数据页最上面的「赛季」标签，地址还是 /seasons；用户定的，给侧边栏的赞助位腾地方）
NAV = (("overview", "总览"), ("matches", "战绩"), ("recordings.page", "录像"), ("review_room.page", "复盘"), ("stats", "数据"),
       ("packs.page", "开箱"), ("esports.page", "电竞"), ("tools.page", "工具"), ("feedback.page", "反馈"), ("settings.page", "设置"))
# 页面上的按钮点完以后可以跳回去的页面：导航里的，加上不在导航里的赛季页
BACK_PAGES = tuple(endpoint for endpoint, _ in NAV) + ("seasons.page",)
# 多账号：账号的展示名存在设置里，按数据库文件名分开（演示数据不会串到正式数据）
ACCOUNT_DISPLAY_NAMES_KEY = "account_display_names"
ACCOUNT_DISPLAY_NAME_MAX = 32
app = None  # panel_app 设：面板的 Flask 应用（db_path 在网页请求以外也会用到，比如账户页的云备份、测试）


class Routes:
    """总览、战绩、数据页用的路由登记（2026-12-11 从 panel_app.py 拆到 panel_overview / panel_matches / panel_stats 等时加的）：
    写法和 Blueprint 一样（@routes.route、@routes.get、@routes.post、@routes.template_global()），但端点名不加前缀，
    模板里的 url_for("matches")、url_for("stats") 和以前一样。panel_app 里调 routes.register(app) 登记到应用上。"""

    def __init__(self):
        self.rules = []  # (网址, 函数, 参数)
        self.globals = []  # 模板里能直接用的函数

    def route(self, rule, **options):
        def add(func):
            self.rules.append((rule, func, options))
            return func
        return add

    def get(self, rule, **options):
        return self.route(rule, methods=["GET"], **options)

    def post(self, rule, **options):
        return self.route(rule, methods=["POST"], **options)

    def template_global(self):
        def add(func):
            self.globals.append(func)
            return func
        return add

    def register(self, flask_app):
        for rule, func, options in self.rules:
            flask_app.add_url_rule(rule, func.__name__, func, **options)
        for func in self.globals:
            flask_app.add_template_global(func)


# ---------- 数据库连接：每次网页请求打开一次，请求结束时关闭（panel_app.close_db） ----------

_CLEARED = set()  # 已经取消过旧的大厅校准待确认、补过段位的数据库（每个进程每个数据库只做一次）
_CLEARING = {}  # db_key -> threading.Event：同库并发首访时单飞，锁内仅纯内存操作禁 IO
_CLEARED_LOCK = threading.Lock()


def _ensure_calibrated(conn, db_key):
    while True:
        with _CLEARED_LOCK:
            if db_key in _CLEARED:
                return
            waiter = _CLEARING.get(db_key)
            if waiter is None:
                waiter = threading.Event()
                _CLEARING[db_key] = waiter
                owner = True
            else:
                owner = False
        if not owner:
            waiter.wait()
            continue
        ok = False
        try:
            calibration.clear_old_flags(conn)
            calibration.drop_misreads(conn)  # 以前读错的大厅读数（前后一样、夹在中间不一样的）：删掉
            calibration.fix_rps(conn)  # 以前的局：每一小段只缺一局 RP 的，按前后的段位补上、改过来（见 calibration.py）
            calibration.fill_ranks(conn)  # 以前没有段位的局：用前后的大厅、经验值页和各局 RP 补上
            ok = True
        finally:
            with _CLEARED_LOCK:
                if ok:
                    _CLEARED.add(db_key)
                _CLEARING.pop(db_key, None)
            waiter.set()
        return


def db():
    if "db" not in g:
        target = db_path()
        db_key = target
        g.db = storage.connect(target)
        if db_key not in _CLEARED:  # 以前大厅校准对不上标的待确认：取消（现在战绩页显示校准行）
            _ensure_calibrated(g.db, db_key)
    return g.db


def db_path():
    """返回当前请求实际使用的数据库绝对路径 跟随登录的 Evo 账户自动隔离"""
    try:
        if "db_path" in g:
            return g.db_path
    except RuntimeError:
        return account_store.active_db(app.config["DB"]).resolve()
    resolved = account_store.active_db(app.config["DB"]).resolve()
    g.db_path = resolved
    return resolved


def is_demo_db():
    return account_store.is_demo_db(db_path())


# ---------- 设置页改了就存、按钮点完跳回原来的页面 ----------

def autosave():
    """设置页改了就存（2026-11-28 用户要的：去掉"保存"按钮）：页面脚本带 X-Evo-Fetch: 1 提交，回 JSON、不刷新页面，
    结果写在那一行下面（settings.html 的 data-autosave）。不带的（没开脚本）照旧提示 + 跳回设置页。"""
    return request.headers.get("X-Evo-Fetch") == "1"


def setting_saved(text, error=False, anchor="", reload=False, page="settings.page", **extra):
    """一项设置存完（或没存上）：自动保存时回 {ok, text, reload}（reload：页面上别处也要跟着变，脚本重新打开这一页，
    结果照样写在那一行下面）；不然照旧把 text 放在页面最上面，跳回 page（默认设置页）的 anchor。"""
    if autosave():
        return jsonify({"ok": not error, "text": text, "reload": reload, **extra}), (400 if error else 200)
    flash(text, "error" if error else "ok")
    return redirect(url_for(page) + anchor)


def switch_saved(text, on, error=False, redirect_to=None, **extra):
    """设置页开关无刷新保存时回 JSON 给顶部浮动 Toast 否则照旧 flash 并跳回原页"""
    if autosave():
        return jsonify({"ok": not error, "text": text, "on": bool(on), **extra}), (400 if error else 200)
    flash(text, "error" if error else "ok")
    return redirect(redirect_to) if redirect_to is not None else back_to_page()


def back_to_page():
    """页面顶部的提问、提示条上的按钮点完后，回到原来的页面。只允许跳回本面板的几个页面。"""
    base, _, query = request.form.get("next", "").partition("?")
    if base not in [url_for(endpoint) for endpoint in BACK_PAGES]:
        return redirect(url_for("overview"))
    return redirect(base + ("?" + query if query else ""))


# ---------- 多账号 ----------

def selected_account_id(accounts, db_name):
    """纯内存计算当前请求选中的账号编号（与 account_view 同一口径，供缩略图路由零连库复用）。"""
    if len(accounts) < 2:
        return None
    choice = session.get("account")
    if choice is None:
        choice = panel_account.default_view_for(db_name)
    if choice == "all":
        return None
    current = next((a for a in accounts if a["id"] == choice), None) or max(accounts, key=lambda a: a["last"])
    return current["id"]


def account_view():
    """现在看的是哪个账号（每次网页请求算一次）。返回字典：
    accounts（所有账号）、current（看的账号；None = 不分账号）、all（选了"全部账号"）、
    names（筛选对局用的玩家名；None = 不按账号筛选）。
    只有 1 个账号（或还没认出过玩家名）时不分账号，和以前一样显示全部（包括还没认出玩家名的局）。
    有 2 个以上时：这个窗口里选过就看选的那个；没选过（每次打开窗口）看最近玩过的账号——在小号上打完、打开 Evo 看到的就是小号。"""
    if "account_view" in g:
        return g.account_view
    everyone = display_accounts(storage.accounts(db()))
    view = {"accounts": everyone, "current": None, "all": False, "names": None, "account_id": None}
    if len(everyone) >= 2:
        choice = session.get("account")
        if choice is None:  # 这个窗口里还没选过：账户页"打开 Evo 时先看"（没设就是最近玩过的）
            choice = panel_account.default_view_for(db_path().name)
        if choice == "all":
            view["all"] = True
        else:
            target_id = selected_account_id(everyone, db_path().name)
            current = next((a for a in everyone if a["id"] == target_id), None)
            if current is not None:
                view.update(current=current, names=current["raw"], account_id=current["id"])
    g.account_view = view
    return view


def match_visible(row):
    """按当前账号视图复核这局是否可见 与列表同一规则"""
    if row is None:
        return False
    acct_id = account_view()["account_id"]
    if acct_id is None:
        return True
    try:
        return "account_id" in row.keys() and row["account_id"] == acct_id
    except (TypeError, AttributeError):
        return False


def account_display_names():
    """当前数据库的账号编号 → 自定义展示名。按数据库文件名分开，演示数据不会串到正式数据。"""
    all_names = app_settings.get(ACCOUNT_DISPLAY_NAMES_KEY, {})
    if not isinstance(all_names, dict):
        return {}
    names = all_names.get(db_path().name, {})
    return names if isinstance(names, dict) else {}


def display_accounts(accounts):
    """给账号加 display_name 多个未自定义展示名的同名账号附带平台标签便于区分"""
    custom = account_display_names()
    base_labels = {a["id"]: custom.get(str(a["id"])) or a["name"] for a in accounts}
    counts = {}
    for label in base_labels.values():
        counts[label] = counts.get(label, 0) + 1
    label_platforms = {}
    for a in accounts:
        label = base_labels[a["id"]]
        for ident in a.get("identities") or ():
            label_platforms[(label, ident["platform"])] = label_platforms.get((label, ident["platform"]), 0) + 1
    out = []
    for a in accounts:
        label = base_labels[a["id"]]
        if counts[label] > 1 and str(a["id"]) not in custom:
            idents = a.get("identities") or []
            if idents:
                first = idents[0]
                if label_platforms.get((label, first["platform"]), 0) > 1:
                    label = f"{label}（{first['label']} · {first['short']}）"
                else:
                    label = f"{label}（{first['label']}）"
            else:
                label = f"{label}（#{a['id']}）"
        out.append({**a, "display_name": label})
    return out


def display_player_name(name, account_id=None):
    """一个识别名在界面上应显示的账号名 找不到所属账号时照原样显示"""
    if account_id is not None:
        for account in account_view()["accounts"]:
            if account["id"] == account_id:
                return account["display_name"]
    if not name:
        return name
    key = storage.name_key(name)
    for account in account_view()["accounts"]:
        if any(storage.name_key(raw) == key for raw in account["raw"]):
            return account["display_name"]
    return name


def set_account_display_name(account_id, name):
    """保存或清除当前数据库中一个账号的展示名；name 为空表示恢复识别名。"""
    all_names = app_settings.get(ACCOUNT_DISPLAY_NAMES_KEY, {})
    all_names = dict(all_names) if isinstance(all_names, dict) else {}
    db_names = all_names.get(db_path().name, {})
    db_names = dict(db_names) if isinstance(db_names, dict) else {}
    if name:
        db_names[str(account_id)] = name
    else:
        db_names.pop(str(account_id), None)
    if db_names:
        all_names[db_path().name] = db_names
    else:
        all_names.pop(db_path().name, None)
    app_settings.set_value(ACCOUNT_DISPLAY_NAMES_KEY, all_names)


# ---------- 显示用的小函数 ----------

def time_text(ended_at):
    if not ended_at:
        return "—"
    dt = datetime.strptime(ended_at, "%Y-%m-%d %H:%M:%S")
    if dt.date() == date.today():
        return f"今天 {dt:%H:%M}"
    if dt.date() == date.today() - timedelta(days=1):
        return f"昨天 {dt:%H:%M}"
    return f"{dt:%m-%d %H:%M}"


def signed(n):
    """RP 这类有正负的数：+28、−17（用真正的减号，和游戏里一样）。"""
    return f"+{n:,}" if n >= 0 else f"−{-n:,}"


def size_text(n):
    if n >= 1024 ** 3:
        return f"{n / 1024 ** 3:.1f} GB"
    if n >= 1024 ** 2:
        return f"{n / 1024 ** 2:.0f} MB"
    return f"{n / 1024:.0f} KB"


def screen_size():
    """主显示器的实际分辨率（优先使用设置页手动覆盖，否则读取硬件物理分辨率）。读不到返回 None。"""
    return game_window.effective_screen_size()


# ---- 传奇头像（战绩页、总览页）----

def load_legend_icons():
    """传奇头像：中文名 → static 里的图标（python tools/legend_icons.py 生成，文件名是 config/legends.json 的编号；
    许可各不相同，见 panel/static/legends/LICENSE.txt）。没有图标的传奇不在里面，面板上只显示名字。"""
    try:
        legends = json.loads((CONFIG_DIR / "legends.json").read_text(encoding="utf-8"))["legends"]
    except (OSError, ValueError, KeyError):
        return {}
    folder = PANEL_DIR / "static" / "legends"
    return {info["zh"]: f"legends/{key}.svg" for key, info in legends.items() if (folder / f"{key}.svg").is_file()}


LEGEND_ICONS = load_legend_icons()
