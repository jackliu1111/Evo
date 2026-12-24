"""Evo 窗口左边的侧边栏（_side.html、base.html，2026-11-19 用户要求，代替原来顶部那一行）。不用截图，不开浏览器（Flask 自带的测试客户端）。

- 每一页都有侧边栏：EVO 标志、导航（总览、战绩、录像、复盘、数据、开箱、电竞、工具、反馈、设置）、「Evo 占用」、展开 / 收起按钮
- 「赛季」页 2026-12-03 并进数据页（数据页最上面的「赛季」标签）：侧边栏里没有「赛季」，在赛季页时「数据」算选中（"当前一组"）；
  赛季倒计时同一天从侧边栏挪到总览页（给侧边栏的赞助位腾地方）
- 导航每一项有图标和文字；这一页的那一项写着 aria-current，垫着底色（nav-pill）
- 从别的页面点过来：底色带着"从第几项过来"，脚本按实际位置量出滑多远；同一页里的操作不滑
- 主题按钮两个（展开时在标志右边、收起时在最下面），都能切换；展开 / 收起按钮控制侧边栏
- 收没收起：画页面之前就按 localStorage 的 evo-side 加上 side-collapsed（换页不闪）
- 收起时只有图标、不写文字（2026-11-19 用户要求）：名字留给读屏软件，每个只有图标的地方都有 data-tip（指上去在右边显示）
- 账户块（2026-12-01）一直在侧边栏里；有两个游戏账号时下面一行写正在看的，菜单里能切换
- 看直播页没有侧边栏
- 样式：内容区"变成一列"按内容区自己的宽度算（@container page），不按整个窗口算

运行：python tests/test_side.py
"""

import re
import tempfile
import threading
import time
from pathlib import Path
from unittest import mock

from fake_game import report  # 要在项目代码之前导入（设置临时数据文件夹）
from _bootstrap import panel_css

import calibration
import panel_app
import panel_common
import seasons
import app_settings
import storage
import watch_proxy

ROOT = Path(__file__).resolve().parent.parent
FOLDER = Path(tempfile.mkdtemp(prefix="evo-side-", dir=storage.DB_PATH.parent.parent))
PAGES = {"/": "总览", "/matches": "战绩", "/recordings": "录像", "/review-room": "复盘", "/stats": "数据", "/packs": "开箱",
         "/esports": "电竞", "/tools": "工具", "/feedback": "反馈", "/settings": "设置"}


def side_of(html):
    found = re.findall(r'<header class="side" id="side">.*?</header>', html, re.S)
    return found[0] if found else ""


def text(html):
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html)).strip()


def main():
    print("侧边栏（导航、展开 / 收起、主题、账户块）")
    out = {}
    db = FOLDER / "evo.db"
    conn = storage.connect(db)
    storage.insert_match(conn, {"player_name": "ImperialHzd", "ended_at": "2026-11-15 20:00:00", "mode": "ranked"})
    conn.close()
    panel_app.app.config["DB"] = db
    client = panel_app.app.test_client()

    pages = {url: client.get(url).get_data(as_text=True) for url in PAGES}
    desktop = client.get("/", headers={"User-Agent": "EvoApp/test"}).get_data(as_text=True)
    out["手柄脚本只在 Evo 桌面窗口加载"] = (
        "/static/gamepad.js" in desktop and all("/static/gamepad.js" not in html for html in pages.values())
        and client.get("/static/gamepad.js").status_code == 200)
    sides = {url: side_of(html) for url, html in pages.items()}
    out["每一页都有侧边栏：标志、导航、Evo 占用、展开 / 收起按钮"] = all(
        'class="brand"' in s and '<nav class="nav"' in s and 'id="usage-top"' in s and 'id="side-toggle"' in s
        for s in sides.values())
    nav = re.findall(r'<nav class="nav".*?</nav>', sides["/"], re.S)[0]
    links = re.findall(r"<a .*?</a>", nav, re.S)
    out["导航按总览、战绩、录像、复盘、数据、开箱、电竞、工具、反馈、设置排序，每一项一个图标"] = (
        text(nav).replace("开箱 测试", "开箱").split() == list(PAGES.values()) and all('class="nav-icon"' in a for a in links))
    css = panel_css(lambda name: client.get(f"/static/{name}").get_data(as_text=True))
    out["开箱入口有图标和页面样式，组队大厅路由和评分卡样式已移除"] = (
        '<path d="M12 3 21 7.5v9' in next(link for link in links if 'href="/packs"' in link)
        and ".packs-top" in css and ".packs-shot-dialog" in css and ".sq-rate-card" not in css
        and client.get("/squad").status_code == 404)
    out["只有「开箱」后面带「测试」标签，收起时写在悬停提示里"] = (
        nav.count('class="nav-tag"') == 1 and [text(a) for a in links if "nav-tag" in a] == ["开箱 测试"]
        and 'data-tip="开箱（测试）"' in nav and ".side-collapsed .nav-tag { display: none; }" in css)
    out["\"反馈\"\"设置\"推到最下面：\"反馈\"上有 nav-end，只有它（2026-11-30 加的反馈）"] = (
        [text(a) for a in links if "nav-end" in a] == ["反馈"])
    current_ok = True
    for url, label in PAGES.items():
        here = re.findall(r'<a [^>]*aria-current="page"[^>]*>.*?</a>', sides[url], re.S)
        current_ok &= len(here) == 1 and text(here[0]).split()[0] == label and 'class="active' in here[0] and "nav-pill" in here[0]
    out["这一页的那一项：aria-current、active、垫着底色（每一页只有一项）"] = current_ok

    seasons_page = client.get("/seasons").get_data(as_text=True)
    group = re.findall(r'<a [^>]*class="active[^"]*"[^>]*>.*?</a>', side_of(seasons_page), re.S)
    tabs = re.findall(r'<nav class="seg stats-tabs".*?</nav>', seasons_page, re.S)
    out["赛季页（并进数据页）：侧边栏「数据」选中、念\"当前一组\"；最上面三个标签，「赛季」是这一页"] = (
        len(group) == 1 and text(group[0]) == "数据" and 'aria-current="true"' in group[0] and "nav-pill" in group[0]
        and 'aria-current="page"' not in side_of(seasons_page)
        and len(tabs) == 1 and text(tabs[0]).split() == ["我的", "全体玩家", "赛季"]
        and re.search(r'<a href="/seasons" class="on" aria-current="page">赛季</a>', tabs[0]) is not None)
    stats_tabs = re.findall(r'<nav class="seg stats-tabs".*?</nav>', pages["/stats"], re.S)
    out["数据页\"我的\"也有「赛季」标签，「我的」是这一页"] = (
        len(stats_tabs) == 1 and '<a href="/seasons" class="">赛季</a>' in stats_tabs[0]
        and re.search(r'class="on" aria-current="page">我的</a>', stats_tabs[0]) is not None)
    out["侧边栏里没有赛季倒计时了，总览页左列有赛季倒计时卡片（每页都有的只剩 Evo 占用、素材池）"] = (
        all("season-cd" not in s for s in sides.values())
        and ('id="season-cd"' in pages["/"]) == (seasons.countdown_card() is not None))

    came = client.get("/", headers={"Referer": "http://localhost/settings"}).get_data(as_text=True)
    same = client.get("/", headers={"Referer": "http://localhost/"}).get_data(as_text=True)
    out["从设置回总览时底色跨 9 项滑动，同一页不滑"] = (
        re.search(r'class="nav-pill slide" data-shift="9"', came) is not None
        and "nav-pill slide" not in same and "getBoundingClientRect().top - here.getBoundingClientRect().top" in came)
    fixed = re.findall(r'<div class="nav-fixed">(.*?)</div>', nav, re.S)
    main = re.findall(r'<div class="nav-main">(.*?)</div>', nav, re.S)
    out["「反馈」「设置」在不滚动的 nav-fixed 里，别的几项在会滚的 nav-main 里（2026-12-11：窗口矮时不再被挤掉）"] = (
        len(fixed) == 1 and text(fixed[0]).split() == ["反馈", "设置"]
        and len(main) == 1 and "复盘" in text(main[0]) and "反馈" not in text(main[0]) and "设置" not in text(main[0])
        and 'main.classList.toggle("more-below"' in came)

    home = pages["/"]
    head = home.split("</head>")[0]
    out["画页面之前就按 evo-side 收起（在样式表之前）"] = (
        'localStorage.getItem("evo-side") === "collapsed"' in head and "side-collapsed" in head
        and head.find("evo-side") < head.find("style.css"))
    themes = re.findall(r"<button [^>]*data-theme-toggle[^>]*>", sides["/"])
    out["主题按钮两个（标志右边、最下面），脚本给每个都绑上"] = (
        len(themes) == 2 and "side-theme-top" in themes[0] and "side-theme-bottom" in themes[1]
        and sum('id="theme-toggle"' in t for t in themes) == 1
        and 'querySelectorAll("[data-theme-toggle]")' in home)
    out["展开 / 收起按钮控制侧边栏，状态记在 evo-side、写进 aria-expanded"] = (
        re.search(r'id="side-toggle" aria-controls="side"', sides["/"]) is not None
        and 'localStorage.setItem("evo-side", "collapsed")' in home and '"aria-expanded"' in home)
    tipped = re.findall(r'<(?:a|button) [^>]*>', sides["/"])
    out["收起时不写文字：导航文字只留给读屏软件；导航、主题、展开 / 收起、Evo 占用都有提示，有放提示的那一块"] = (
        all(f'data-tip="{label}' in sides["/"] for label in PAGES.values())
        and all("data-tip=" in t for t in tipped if "data-theme-toggle" in t or 'id="usage-open"' in t)
        and 'id="side-tip"' in sides["/"] and "toggle.dataset.tip = label" in home
        and re.search(r"\.side-collapsed \.nav-label, \.side-collapsed \.pill-text \{\s*position: absolute; width: 1px",
                      panel_css()) is not None)
    one = sides["/"]
    out["账户块一直都在（导航上面）；只有一个游戏账号：没有下面那行小字、菜单里没有切换游戏账号"] = (
        'id="acct-chip"' in one and one.find('id="acct-chip"') < one.find('<nav class="nav"')
        and 'class="acct-chip-sub' not in one and 'id="acct-menu-games"' not in one
        and 'href="/account"' in one and 'id="account-select"' not in one)
    out["没登录（2026-12-08 用户定的：左上角不放登录）：账户块写游戏账号名、不写\"未登录\"，菜单里没有登录那一块"] = (
        'class="acct-chip-name">ImperialHzd<' in one and "未登录" not in one and "用邮箱登录" not in one
        and 'class="acct-menu-head"' not in one and "关闭登录提示" not in one and 'aria-label="账户：ImperialHzd"' in one)
    with mock.patch.object(panel_app, "christmas_until", return_value=1798416000000):
        holiday = client.get("/").get_data(as_text=True)
        holiday_sides = [side_of(client.get(url).get_data(as_text=True)) for url in PAGES]
    with mock.patch.object(panel_app, "christmas_until", return_value=0):
        ordinary = client.get("/").get_data(as_text=True)
    with mock.patch.object(panel_app.time, "strftime", side_effect=["20261222", "20261223", "20261227", "20261228", "20271225"]):
        out["圣诞装扮只在 2026 年 12 月 23 至 27 日显示，过期不再轮询"] = (
            [bool(panel_app.christmas_until()) for _ in range(5)] == [False, True, True, False, False]
            and all(mark not in ordinary for mark in ("christmas-", "side-holiday-lights", "/esports/game", "acct-chip-hat")))
    out["圣诞帽只放在账户按钮的头像旁边，对读屏软件隐藏"] = all(
        s.count('class="acct-chip-hat"') == 1
        and re.search(r'id="acct-chip"[^>]*>\s*<span class="acct-chip-avatar" aria-hidden="true">', s)
        for s in holiday_sides)
    out["总览显示圣诞雪景，侧栏彩灯跟随系统动效设置"] = (
        'class="christmas-greeting"' in holiday and 'christmas-scene.webp' in holiday
        and 'class="christmas-background" aria-hidden="true"' in holiday
        and '/esports/game' in holiday and "running === false && canSnow()" in holiday
        and holiday.count('data-light="') == 7 and 'prefers-reduced-motion: no-preference' in holiday
        and 'holiday-light-glow' in panel_css() and 'christmas-fall' in panel_css())

    conn = storage.connect(db)
    storage.insert_match(conn, {"player_name": "AltAccount", "ended_at": "2026-11-16 20:00:00", "mode": "ranked"})
    storage.answer_name(conn, "AltAccount")
    conn.close()
    two = side_of(client.get("/matches").get_data(as_text=True))
    out["两个游戏账号、没登录：账户块写正在看的游戏账号（下面那行小字不再重复），菜单里能切换（打勾的是正在看的）"] = (
        'class="acct-chip-name">AltAccount<' in two and 'class="acct-chip-sub' not in two
        and 'id="acct-menu-games"' in two and two.count('role="menuitemradio"') == 3
        and re.search(r'value="all" class="acct-menu-item" role="menuitemradio" aria-checked="false"', two) is not None
        and 'aria-label="账户：AltAccount"' in two and "未登录" not in two and "用邮箱登录" not in two)

    css = panel_css()
    media = re.findall(r"@media \(max-width: (\d+)px\)", css)
    out["内容区按自己的宽度变成一列（@container page）；按窗口宽度的只剩外框留白和看直播页"] = (
        "container: page / inline-size" in css and css.count("@container page") >= 10 and sorted(media) == ["560", "900"])
    endpoint = "/settings/sidebar"
    token = panel_app.app.config["TOKEN"]
    out["自动收起默认关闭，提交必须带正确 token"] = (
        panel_app.sidebar_auto_seconds() == 0 and client.post(endpoint, data={"seconds": "5"}).status_code == 403)
    saved = client.post(endpoint, data={"token": token, "seconds": "5"})
    out["等待秒数保存在本地设置，并在其他页面和设置页恢复"] = (
        saved.status_code == 302 and app_settings.get("sidebar_auto_seconds") == 5
        and 'var autoSeconds = 5' in client.get("/matches").get_data(as_text=True)
        and 'value="5" aria-describedby="sidebar-auto-desc sidebar-auto-status"' in client.get("/settings").get_data(as_text=True))
    out["拒绝非法秒数，不覆盖已保存的设置"] = all(
        client.post(endpoint, data={"token": token, "seconds": value}).status_code == 400
        and app_settings.get("sidebar_auto_seconds") == 5
        for value in ("-1", "601", "1.5", "abc", ""))
    fetch = {"X-Evo-Fetch": "1"}
    quick = client.post(endpoint, data={"token": token, "seconds": "9"}, headers=fetch)
    bad = client.post(endpoint, data={"token": token, "seconds": "601"}, headers=fetch)
    out["设置页改了就存（X-Evo-Fetch）：回 JSON 带新的秒数（侧边栏马上按它算），不合法回 400 和原因、不覆盖"] = (
        quick.status_code == 200 and quick.get_json() == {"ok": True, "text": "已保存", "reload": False, "seconds": 9}
        and bad.status_code == 400 and bad.get_json()["text"] == "没保存：要填 0 到 600 之间的整数"
        and app_settings.get("sidebar_auto_seconds") == 9
        and "window.evoSetAutoSeconds = function" in client.get("/matches").get_data(as_text=True))
    # 2026-11-28 用户要的：设置页去掉"保存"按钮，改了就存（没开脚本时 <noscript> 里还有）
    page = client.get("/settings").get_data(as_text=True)
    shown = re.sub(r"<noscript>.*?</noscript>", "", page, flags=re.S)
    out["设置页看得见的地方没有'保存'按钮；侧边栏、游戏语言、画面比例、更新渠道都是改了就存，结果写在那一行下面"] = (
        ">保存</button>" not in shown
        and all(re.search(rf'id="{form}"[^>]*data-autosave', page) for form in
                ("sidebar-auto-form", "language-form", "aspect-form", "channel-form"))
        and page.count("data-autosave-status") >= 4 and 'form[data-autosave]' in page)
    client.post(endpoint, data={"token": token, "seconds": "0"})
    out["0 秒关闭自动收起；旧设置损坏时安全回到关闭"] = panel_app.sidebar_auto_seconds() == 0
    for invalid in (None, "5", True, -1, 601, {}):
        app_settings.set_value("sidebar_auto_seconds", invalid)
        out["0 秒关闭自动收起；旧设置损坏时安全回到关闭"] &= panel_app.sidebar_auto_seconds() == 0
    out["窗口矮时只有上面几项（nav-main）自己滚、能滚的一边渐隐，「反馈」「设置」和底栏展开按钮一直看得见，应用内隐藏右侧原生滚动条"] = (
        ".side-head, .acct-anchor, .side-foot { flex: none; }" in css
        and re.search(r"\.nav-main \{[^}]*min-height: 0;[^}]*overflow-y: auto;", css) is not None
        and re.search(r"\.nav \{[^}]*\}", css) is not None and "overflow" not in re.search(r"\.nav \{[^}]*\}", css).group(0)
        and ".nav-fixed { flex: none; margin-top: auto;" in css and ".nav-main.more-below {" in css
        and re.search(r"\.in-app body \{[^}]*scrollbar-width: none;", css) is not None
        and ".in-app body::-webkit-scrollbar { display: none; }" in css)
    tag = panel_app.ASSET_TAG
    bundled = client.get(f"/static/style.css?v={tag}")
    html_resp = client.get("/settings")
    html_text = html_resp.get_data(as_text=True)
    out["版本化样式表合并单发且长期缓存，动态页禁止 BFCache 滞留，隐藏弹窗图懒加载"] = (
        bundled.status_code == 200 and "@import url(" not in bundled.get_data(as_text=True)
        and "immutable" in bundled.headers.get("Cache-Control", "")
        and "no-store" in html_resp.headers.get("Cache-Control", "")
        and f'style.css?v={tag}' in html_text
        and 'wechat-pay.jpg" alt="开发者的微信收款码" width="276" height="375" loading="lazy"' in html_text)
    settings_js = client.get(f"/static/settings.js?v={tag}")
    settings_js_text = settings_js.get_data(as_text=True)
    panel_app.warm_templates()
    out["侧栏展开与收起垂直几何一致零偏移，设置页脚本外置缓存并启用视口水波；设置卡片不用 content-visibility（刷新会停错栏）"] = (
        ".side-collapsed .side { gap: 8px;" not in css
        and ".side-collapsed .nav a { justify-content: center; padding: 0; }" in css
        and ".side-collapsed .acct-chip { justify-content: center; min-height: 48px; padding: 6px 0;" in css
        and "content-visibility" not in css
        and f'settings.js?v={tag}' in html_text
        and settings_js.status_code == 200
        and "immutable" in settings_js.headers.get("Cache-Control", "")
        and "IntersectionObserver" in settings_js_text
        and "scheduleSpy();" in settings_js_text)
    es_tpl = (panel_app.PANEL_DIR / "templates" / "esports.html").read_text(encoding="utf-8")
    out["离开设置页自动恢复侧栏走平滑过渡（关了动画效果时直接展开），导航点击带即时反馈（只留最后一项、20 秒自己清掉），"
        "电竞页去重 live 请求并启用主播卡片懒加载（卡片不用 content-visibility：会裁掉焦点框）"] = (
        'window.__evoSideRestore = !window.matchMedia("(prefers-reduced-motion: reduce)").matches;' in html_text
        and "pendingTimer = setTimeout(" in html_text
        and 'window.addEventListener("load", runRestore, { once: true })' in html_text
        and "if (collapsed()) setCollapsed(false).then(armAutoCollapse);" in html_text
        and "::view-transition { background: var(--bg); }" in css
        and "nav-pending" in html_text and ".nav a.nav-pending" in css
        and "url_for('esports.live_stream')" in es_tpl
        and 'img.loading = "lazy";' in es_tpl
        and "createDocumentFragment()" in es_tpl
        and ".es-st-grid > li { min-width: 0; position: relative; }" in css)
    app_settings.set_value("sidebar_auto_seconds", 0)

    # 后端去重与按需查询契约：同页单次 accounts、非设置页不读直播代理、全部账号无 N+1、/stats/<part> 跳过无关查询、首次校准单飞
    acc_calls, proxy_calls = [], []
    real_accounts, real_proxy_view = storage.accounts, watch_proxy.view
    with mock.patch.object(storage, "accounts", side_effect=lambda *a, **kw: (acc_calls.append(1), real_accounts(*a, **kw))[1]), \
            mock.patch.object(watch_proxy, "view", side_effect=lambda *a, **kw: (proxy_calls.append(1), real_proxy_view(*a, **kw))[1]):
        client.get("/")
        home_acc, home_proxy = len(acc_calls), len(proxy_calls)
        settings_html = client.get("/settings").get_data(as_text=True)
        settings_proxy = len(proxy_calls) - home_proxy
    out[f"name_question 复用 account_view（单页只查 1 次 accounts：{home_acc}）且 _follow_context 仅设置页注入（首页 {home_proxy} / 设置页 {settings_proxy}）"] = (
        home_acc == 1 and home_proxy == 0 and settings_proxy == 1 and 'id="esports-proxy-url"' in settings_html)

    all_client = panel_app.app.test_client()
    with all_client.session_transaction() as s:
        s["account"] = "all"
    all_matches_calls = []
    real_all_matches = storage.all_matches
    with mock.patch.object(storage, "all_matches", side_effect=lambda *a, **kw: (all_matches_calls.append(1), real_all_matches(*a, **kw))[1]):
        all_client.get("/")
    out[f"总览页全部账号模式 predator_inputs 复用内存数据消除 N+1 查库（all_matches={len(all_matches_calls)} 次）"] = (
        len(all_matches_calls) == 1)

    mates_calls, weapon_calls = [], []
    real_mates, real_weapons = storage.all_teammates, storage.all_weapon_holds
    with mock.patch.object(storage, "all_teammates", side_effect=lambda *a, **kw: (mates_calls.append(1), real_mates(*a, **kw))[1]), \
            mock.patch.object(storage, "all_weapon_holds", side_effect=lambda *a, **kw: (weapon_calls.append(1), real_weapons(*a, **kw))[1]):
        resp_leg = client.get("/stats/legends?range=all")
    out[f"/stats/legends 跳过无关队友与武器表查询（status={resp_leg.status_code}, mates={len(mates_calls)}, weapons={len(weapon_calls)}）"] = (
        resp_leg.status_code == 200 and len(mates_calls) == 0 and len(weapon_calls) == 0)

    panel_common._CLEARED.discard(db)
    cal_calls = []
    real_clear = calibration.clear_old_flags

    def slow_clear(conn):
        cal_calls.append(1)
        time.sleep(0.03)
        return real_clear(conn)

    barrier = threading.Barrier(4)

    def first_visit():
        with panel_app.app.test_request_context("/"):
            barrier.wait()
            panel_common.db()

    with mock.patch.object(calibration, "clear_old_flags", side_effect=slow_clear):
        threads = [threading.Thread(target=first_visit) for _ in range(4)]
        for th in threads:
            th.start()
        for th in threads:
            th.join()
    out[f"panel_common.db 并发首访单飞初始化，4 线程仅校准 1 次（calls={len(cal_calls)}）"] = len(cal_calls) == 1
    return report(out)


if __name__ == "__main__":
    raise SystemExit(0 if main() else 1)
