"""检查更新、一键更新和公告卡片的路由（update_check.py、updater.py、notice_center.py）。2026-12-10 从 panel_app.py 拆出来（地址不变）。
页面顶部的"要不要自动检查"提问、新版本提示条、设置页"检查更新"一栏、公告卡片里的按钮都提交到这里。
"""

import threading

from flask import Blueprint, flash, jsonify, redirect, render_template, request, url_for

import app_settings
import mirrorchyan
import notice_center
import notice_check
import panel_review_room
import storage
import update_check
import updater
from panel_common import back_to_page, setting_saved, switch_saved

bp = Blueprint("updates", __name__)


@bp.post("/update/auto")
def update_auto():
    """要不要自动检查新版本：第一次打开时的提问，和设置页的开关。"""
    on = request.form.get("auto") == "1"
    app_settings.set_value("update_auto", on)
    if on:
        # 马上在后台查一次新版本、读一次公告（最多几秒），页面不用等；托盘程序之后每 8 小时查新版本、每 30 分钟读公告
        threading.Thread(target=check_now, name="update-check-now", daemon=True).start()
        text = "已开启自动检查：Evo 开着时每 8 小时检查一次新版本、每 30 分钟看一次有没有公告。"
    else:
        text = "已关闭自动检查，也不再显示公告。需要时可以在设置页手动检查更新。"
    return switch_saved(text, on)


def check_now():
    update_check.check()
    notice_check.check()


def notice_center_view(name_question_open):
    """公告卡片要的东西（notice_center.view）。新开窗口时正好在问"是不是同一个人"（name-dialog）：这次先不取走
    "新开窗口"，等回答完换到下一页再弹，两个弹窗不叠在一起。"""
    return notice_center.view(new_window=not name_question_open and notice_center.take_open_request())


@bp.get("/notice-center/log")
def notice_center_log():
    """公告卡片里"更新日志"那一栏：打开这一栏时页面的脚本来取（不联网，读 CHANGELOG.md）。"""
    return render_template("_notice_log.html", log=notice_center.changelog(), version=storage.APP_VERSION)


@bp.post("/notice-center/seen")
def notice_center_seen():
    """公告卡片里看了哪一栏（页面的脚本悄悄发）：公告 → 这几条不再标"新"、不再用托盘提醒；更新日志 → 这一版看过了。"""
    if request.form.get("what") == "log":
        notice_center.mark_log_seen()
    else:
        notice_check.mark_seen(request.form.get("ids", "").split(",")[:notice_check.MAX_NOTICES])
    return "", 204


@bp.post("/notice-center/closed")
def notice_center_closed():
    """公告卡片底下的"在新版本更新之前保持关闭"（关卡片时勾着没有）。"""
    notice_center.set_closed(request.form.get("keep") == "1")
    return "", 204


@bp.post("/update/check")
def check_update():
    """设置页的"检查更新"按钮：现在就查一次（最多等几秒），结果显示在页面顶部。"""
    if panel_review_room.PRIVATE_DISABLE_OFFICIAL_UPDATES:
        flash("当前为私房复盘分支，已关闭官方自动更新以防覆盖复盘功能。", "ok")
        return redirect(url_for("settings.page"))
    result = update_check.check()
    if not result["ok"]:
        flash(f"没查到版本信息：{result['error']}。稍后再试一次。", "error")
    elif result["newer"]:
        version = result["latest"]["version"]
        app_settings.set_value("update_dismissed", None)  # 你主动查的：之前点过"以后再说"也重新显示
        app_settings.set_value("update_notified", version)  # 你已经看到了，托盘不用再弹通知
        # 以前写的是"点「下载」去官网下载"，但页面上没有叫"下载"的按钮：能一键更新时是"立即更新"，
        # 不能一键更新时是"去官网下载"，玩家照着点不到（2026-12-06 玩家反馈）。
        # 现在不点名，指到「更新」一栏，并把官网地址写出来（和页面上的"去官网下载"是同一个地址）。
        # 和别的结果一样回到页面顶部：跳到 #h-update 的话，顶部这条提示就看不到了
        flash(f"发现新版本 {version}。在下面的「更新」一栏里更新；不能一键更新时去官网下载："
              f"{update_check.DEFAULT_PAGE}", "ok")
    else:
        flash(f"已经是最新版本（{storage.APP_VERSION}）。", "ok")
    return redirect(url_for("settings.page"))


@bp.post("/update/dismiss")
def dismiss_update():
    """提示条上的"以后再说"：这个版本不再提示（出了更新的版本会再提示）。"""
    app_settings.set_value("update_dismissed", request.form.get("version", ""))
    return back_to_page()


@bp.post("/update/download")
def download_update():
    """"立即更新"（和下载失败后的"重试"）：在后台下载新版本，页面上显示进度（updater.start_download）。
    channel=global：国内渠道没下成，玩家点了"这次改用国际渠道下载"（只这一次，不改设置）。"""
    if panel_review_room.PRIVATE_DISABLE_OFFICIAL_UPDATES:
        flash("当前为私房复盘分支，已禁用官方一键更新以防覆盖复盘功能。", "error")
        return back_to_page()
    channel = "global" if request.form.get("channel") == "global" else None
    try:
        updater.start_download(update_check.known_newer(), channel)
    except updater.UpdateError as e:
        flash(str(e), "error")
    return back_to_page()


@bp.post("/update/channel")
def update_channel():
    """设置页"更新渠道"（2026-11-04 用户决定，见 mirrorchyan.py）：国际渠道 / 国内渠道（Mirror酱，要 CDK）。
    选国内渠道时可以同时填 CDK：填了就问 Mirror酱 核对一次，结果写在输入框下面；留空就保留原来填的。
    clear=1：清除 CDK。CDK 只存在本机的设置里，不写进日志、不放回网页。
    设置页改了就存（单选一改、CDK 粘贴或填完按回车 / 点到别处）：存了 CDK、清除了 CDK 时页面重新打开（下面那行状态、
    "清除 CDK"按钮跟着变），只换渠道不用。"""
    choice = "cn" if request.form.get("channel") == "cn" else "global"
    app_settings.set_value(mirrorchyan.CHANNEL_KEY, choice)
    typed = request.form.get("cdk", "").strip()
    if request.form.get("clear") == "1":
        app_settings.set_value(mirrorchyan.CDK_KEY, None)
        app_settings.set_value(mirrorchyan.CHECK_KEY, None)
        return setting_saved("已清除 Mirror酱 CDK", anchor="#h-update", reload=True)
    if choice == "cn" and typed:
        key = mirrorchyan.clean_cdk(typed)
        if key is None:
            return setting_saved("没有保存：CDK 的格式不对（不能有空格，最长 128 个字符）", error=True, anchor="#h-update")
        app_settings.set_value(mirrorchyan.CDK_KEY, key)
        result = mirrorchyan.check_cdk(key)
        if result["ok"]:
            return setting_saved("已改用国内渠道，CDK 有效" + (f"，到 {result['expires']} 到期" if result["expires"] else ""),
                                 anchor="#h-update", reload=True)
        return setting_saved(f"CDK 已保存，但没核对通过：{result['error']}", error=True, anchor="#h-update", reload=True)
    return setting_saved("已改用国内渠道（Mirror酱）" if choice == "cn" else "已改用国际渠道", anchor="#h-update")


@bp.post("/update/mirror-notice-off")
def mirror_notice_off():
    """点"国内渠道"时弹出的说明里点了"不再提示"（页面上的脚本发的，不刷新页面）。"""
    app_settings.set_value(mirrorchyan.NOTICE_KEY, True)
    return "", 204


@bp.post("/update/cancel")
def cancel_update():
    """下载中点了"取消"。"""
    updater.cancel_download()
    return back_to_page()


@bp.post("/update/install")
def install_update():
    """"安装并重新启动"：新版本跑起来后 Evo 自己退出，装好后重新打开（updater.start_install）。Apex 开着时不装。"""
    latest = update_check.known_newer()
    if latest is None:
        flash("已经是最新版本，不用安装", "ok")
        return back_to_page()
    try:
        updater.start_install(latest["version"])
    except updater.UpdateError as e:
        flash(str(e), "error")
        return back_to_page()
    flash(f"正在安装 {latest['version']}：Evo 会关闭几秒钟，装好后自动重新打开。", "ok")
    return back_to_page()


@bp.get("/update/progress")
def update_progress():
    """页面每半秒问一次下载进度（base.html 里的脚本）；阶段变了，页面就重新打开一次。"""
    return jsonify(updater.state(update_check.known_newer()) or {"phase": "none"})
