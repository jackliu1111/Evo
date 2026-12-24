"""一键更新（updater.py、update_check.safe_download、面板上的按钮）。不用截图，不联网：安装包由本机的小服务器提供。

- latest.json 里的安装包信息：只接受 dl.evotracker.cn 的 https；SHA-256、大小格式不对就当作没有（只能去官网下载）；
  备用线路只接受 COS 存储桶里最外层的 zip，不对的去掉、不影响主线路；补丁包的规矩一样，不对的去掉
- latest.json 从 dl.evotracker.cn 读不到（或格式不对）时改读 COS 上的
- 下载：下载好、核对、解压后显示"已下载好"；SHA-256 对不上、服务器上没有（404）、压缩包里的路径往外跑、
  没有 Evo.exe 都报错并删掉下了一半的文件；下载中可以取消；不是打包版、没接上托盘、没有安装包信息时只能去官网
- 刚解压的文件被别的程序开着（像杀毒软件在检查，反馈版 #76）：照样下载好（不改文件夹名）；解压时写不进：
  报错写明原因，下载好的包留着，重试不重新下载；留着的包对不上就重新下；清理时删掉旧版本留着的包
- 点"立即更新"先重新查一次最新版本：查到更新的就改下新的，没查到就照旧下点的那个，最新不比现在装的新就不下；
  查的这一步可以取消；正在下旧版本时点"立即更新"会停掉旧的、改下新的（新旧两个下载线程互不影响）
- 备用线路：主线路 404、中途断了、太慢都换到备用线路，从断的地方接着下（那边不支持接着下就从头下）；
  只有主线路时断了等一下再接着下；都不行才报错；下载的经过写进日志
- 补丁包：有自己这个版本的就只下补丁包，拼出来的和完整安装包一样；本机的文件对不上、服务器上没有、补丁包是别的
  版本的、清单里的路径往外跑，都改下完整的安装包；补丁包的 SHA-256 对不上就报错
- 安装（换文件）：新的换进去，data_location.txt 和不认识的文件不动，旧的挪进 _old_version；
  中途出错就恢复原来的版本；新版本的 Evo.exe 带 --apply-update 时写结果、重新打开 Evo；等进程退出
- 装好以后：新打开的 Evo 读结果（装上了 / 没装上），面板顶部只说一次；清理装过的版本、留着更新的
- 面板：提示条和设置页的各个阶段（立即更新、进度、已下载好、Apex 开着时不能装并写原因、正在安装）
- 测试版的版本号（0.7.0b，2026-11-20 起录像的实验版只发 QQ 群）：比之前的正式版新、比同号的正式版旧

运行：python tests/test_updater.py
"""

import ctypes
import datetime
import hashlib
import http.server
import io
import ipaddress
import json
import os
import shutil
import socket
import ssl
import struct
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from pathlib import Path
from unittest import mock

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from fake_game import report  # 要在项目代码之前导入（设置临时数据文件夹）

import app_settings
import game_detect
import mirrorchyan
import net_route
import panel_app
import panel_review_room
import storage
import update_check
import update_download
import update_install
import update_patch
import updater

FOLDER = Path(tempfile.mkdtemp(prefix="evo-updater-", dir=storage.DB_PATH.parent.parent))  # 在测试的临时数据文件夹里
os.environ["no_proxy"] = "127.0.0.1,localhost"  # 电脑上设了代理时，本机的测试服务器也直接连
GOOD_SHA = "a" * 64
REAL_MIRROR_LATEST = mirrorchyan.latest  # App 里换成不联网的（带 CDK 时还是用它问本机假的 Mirror酱）


# ---------- 本机的测试服务器 ----------

class Handler(http.server.BaseHTTPRequestHandler):
    files = {}  # 网址路径 → 内容
    slow = set()  # 这些路径慢慢发（测试"取消"、"太慢就换线路"），约 1.3 MB/s
    cut = {}  # 路径 → 发到文件的第几个字节就断开（测试"中途断了"）
    cut_once = set()  # 这些路径只断一次，再来就正常发
    no_range = set()  # 这些路径不支持接着下：不管 Range，总是发整个文件
    requests = []  # 收到的请求：(路径, Range)

    def do_GET(self):  # noqa: N802
        data = self.files.get(self.path)
        wanted = self.headers.get("Range")
        self.requests.append((self.path, wanted))
        if data is None:
            self.send_error(404)
            return
        start = 0
        if wanted and self.path not in self.no_range:
            start = int(wanted.removeprefix("bytes=").rstrip("-"))
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{len(data) - 1}/{len(data)}")
        else:
            self.send_response(200)
        self.send_header("Content-Length", str(len(data) - start))
        self.end_headers()
        end = len(data)
        if self.path in self.cut:
            end = max(start, self.cut[self.path])
            if self.path in self.cut_once:
                del self.cut[self.path]
        step = 64 * 1024 if self.path in self.slow else end - start
        for i in range(start, end, max(step, 1)):
            try:
                self.wfile.write(data[i:min(i + step, end)])
            except OSError:
                return
            if self.path in self.slow:
                time.sleep(0.05)

    def log_message(self, *_args):
        pass


def start_server():
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}"


def package(files, stored=False):
    """做一个假安装包，返回内容。"""
    path = FOLDER / f"pkg-{time.monotonic_ns()}.zip"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_STORED if stored else zipfile.ZIP_DEFLATED) as z:
        for name, data in files.items():
            z.writestr(name, data)
    return path.read_bytes()


GOOD_FILES = {"Evo/Evo.exe": b"new exe", "Evo/_internal/new.txt": b"new", "Evo/LICENSE.txt": b"MIT new",
              "Evo/licenses/README.txt": b"licenses", "Evo/使用说明（先看这个）.txt": "说明".encode("utf-8")}


def latest_for(base, path, data, version, sha=None, mirrors=()):
    """mirrors：国内线路的路径，Evo 先试它们，最后才是 path（内容要另外放进 Handler.files，不放就是 404）。"""
    Handler.files[path] = data
    return {"version": version, "date": "2026-10-19", "page": "https://evotracker.cn/#download", "notes": ["测试"],
            "download": {"url": base + path, "sha256": sha or hashlib.sha256(data).hexdigest(), "size": len(data),
                         "mirrors": [base + m for m in mirrors]}}


def wait_done(latest, timeout=30):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        s = updater.state(latest)
        if s["phase"] not in ("downloading", "extracting"):
            return s
        time.sleep(0.05)
    return updater.state(latest)


def _offline_mirror_latest(key=None, *args, **kwargs):
    """检查更新（不带 CDK）时直接说问不到，测试不联网；国内渠道下载（带 CDK）照常问测试换成本机的假 Mirror酱。"""
    if not key:
        raise mirrorchyan.MirrorError("测试不联网")
    return REAL_MIRROR_LATEST(key, *args, **kwargs)


class App:
    """假装是打包好的 Evo：程序文件夹在临时文件夹里，托盘程序接上了（Apex 在不在运行可以改）。
    默认不联网：latest.json 指向本机一个不存在的文件（连不上），检查更新（不带 CDK）问 Mirror酱 也直接失败；
    要点"重新查"的测试自己把 LATEST_URLS 换成本机服务器上的 latest.json。"""

    def __init__(self, name):
        self.dir = FOLDER / name
        self.dir.mkdir()
        self.game = False
        self.quit_called = threading.Event()
        self.logs = []
        no_latest = (FOLDER / "no-latest.json").as_uri()  # 不放在测试服务器上：免得混进 Handler.requests
        self.patches = [mock.patch.multiple(updater, FROZEN=True, EXE_DIR=self.dir, UPDATE_DIR=self.dir / "_update"),
                        mock.patch.object(update_check, "TEST_HOST", "127.0.0.1"),
                        mock.patch.object(update_check, "LATEST_URLS", [no_latest]),
                        mock.patch.object(mirrorchyan, "latest", _offline_mirror_latest)]

    def __enter__(self):
        for p in self.patches:
            p.start()
        updater.connect(game_running=lambda: self.game, quit_app=self.quit_called.set, log=self.logs.append)
        return self

    def __exit__(self, *_exc):
        for p in reversed(self.patches):
            p.stop()
        updater._hooks = None
        with updater._lock:
            updater._job.clear()
            updater._task = None


# ---------- 各项检查 ----------

def download_info_checks():
    ok = {"url": "https://dl.evotracker.cn/Evo-0.3.3-win64.zip", "sha256": GOOD_SHA, "size": 1000}
    plain = {**ok, "mirrors": [], "patches": {}}
    check = update_check.safe_download
    cos = "evo-dl-1250000000.cos.ap-shanghai.myqcloud.com"
    good_mirrors = [f"https://{cos}/Evo-0.4.1-win64.zip", f"https://{cos}/Evo-0.4.1-patch-from-0.4.0.zip"]
    bad_mirrors = [f"http://{cos}/a.zip", f"https://evil{cos}/a.zip", f"https://{cos}.evil.com/a.zip",
                   f"https://{cos}:8443/a.zip", f"https://{cos}:abc/a.zip", f"https://{cos}/sub/a.zip",
                   f"https://{cos}/../a.zip", f"https://{cos}/a.zip?x=1", f"https://{cos}/a.zip#x", f"https://{cos}/a.exe",
                   f"https://{cos}/%2e%2e.zip", "https://dl.evotracker.cn/a.zip",
                   "https://gh-proxy.com/https://github.com/AugustHuangMX/Evo/releases/download/v0.3.7/a.zip", 42, None]
    patch = {"url": "https://dl.evotracker.cn/Evo-0.4.1-patch-from-0.4.0.zip", "sha256": GOOD_SHA, "size": 10,
             "mirrors": good_mirrors[1:]}
    out = {
        "安装包信息：dl.evotracker.cn 的 https 地址才接受": check(ok) == plain,
        "http、别的网站、SHA-256 不对、大小不对、没有这一项：都当作没有（只能去官网）": all(check(x) is None for x in [
            {**ok, "url": "http://dl.evotracker.cn/a.zip"}, {**ok, "url": "https://evil.example.com/a.zip"},
            {**ok, "url": "https://evotracker.cn.evil.com/a.zip"}, {**ok, "sha256": "abc"}, {**ok, "sha256": "A" * 64},
            {**ok, "size": 0}, {**ok, "size": True}, {**ok, "size": 2 * 1024 ** 3}, {**ok, "size": "1000"}, None, "x"]),
        "没设测试地址时，本机地址也不接受": check({**ok, "url": "http://127.0.0.1:8000/a.zip"}) is None,
        "设好的 COS 存储桶上的 zip 接受（别的存储桶不行）":
            check({**ok, "mirrors": [f"{update_check.COS_BASE}/Evo-0.4.1-win64.zip", *good_mirrors]})["mirrors"]
            == [f"{update_check.COS_BASE}/Evo-0.4.1-win64.zip"],
    }
    with mock.patch.object(update_check, "MIRROR_HOSTS", set()):
        out["没有 COS 存储桶时：备用线路一条都不接受"] = check({**ok, "mirrors": good_mirrors}) == plain
    with mock.patch.object(update_check, "MIRROR_HOSTS", {cos}):
        out.update({
            "备用线路：COS 存储桶里最外层的 zip 才接受，最多 3 条":
                check({**ok, "mirrors": good_mirrors * 2})["mirrors"] == (good_mirrors * 2)[:3],
            "备用线路不对的（http、别的网站、端口、子文件夹、..、参数、不是 zip、gh-proxy……）去掉，主线路照样能用":
                check({**ok, "mirrors": bad_mirrors + good_mirrors[:1]}) == {**plain, "mirrors": good_mirrors[:1]},
            "备用线路不是列表：当作没有": check({**ok, "mirrors": good_mirrors[0]}) == plain,
            "主线路不对时，备用线路对也不行（只能去官网）":
                check({**ok, "url": "https://evil.example.com/a.zip", "mirrors": good_mirrors}) is None,
            "补丁包：规矩和安装包一样，不对的（别的网站、版本号不对、不是字典）去掉，对的留着":
                check({**ok, "patches": {"0.4.0": patch, "0.3.9": {**patch, "url": "https://evil.example.com/p.zip"},
                                         "x.y": patch, "0.3.8": "junk"}})["patches"] == {"0.4.0": patch},
            "补丁包的备用线路不对的也去掉":
                check({**ok, "patches": {"0.4.0": {**patch, "mirrors": bad_mirrors}}})["patches"]["0.4.0"]["mirrors"] == [],
            "patches 不是字典：当作没有": check({**ok, "patches": [patch]}) == plain,
            "补丁包最多看 5 个": len(check({**ok, "patches": {f"0.3.{i}": patch for i in range(9)}})["patches"]) == 5,
        })
    return out


def version_checks():
    """测试版的版本号：装着 0.7.0b 时不提醒更新回 0.6.x，正式 0.7.0 出来时提醒。"""
    v = update_check.version_tuple
    out = {}
    out["版本号：0.6.3 < 0.7.0b < 0.7.0b2 < 0.7.0 < 0.7.1，格式不对的不认"] = (
        v("0.6.3") < v("0.7.0b") < v("0.7.0b2") < v("0.7.0") < v("0.7.1") and v("0.10.2") > v("0.9.9")
        and v("0.7.0x") is None and v("0.7") is None and v("") is None)
    out["带 b 的才是测试版"] = (update_check.is_test_version("0.7.0b") and update_check.is_test_version("0.7.0b2")
                           and not update_check.is_test_version("0.7.0"))
    with mock.patch.object(update_check, "APP_VERSION", "0.7.0b"):
        app_settings.set_value("update_latest", {"version": "0.6.3"})
        stays = update_check.known_newer()
        app_settings.set_value("update_latest", {"version": "0.7.0"})
        moves = update_check.known_newer()
    app_settings.set_value("update_latest", None)
    out["装着测试版 0.7.0b：有 0.6.3 不提醒，正式 0.7.0 出来时提醒更新"] = (
        stays is None and isinstance(moves, dict) and moves["version"] == "0.7.0")
    return out


def latest_checks(base):
    """latest.json 先读 COS 上的，读不到（或格式不对）再读 dl.evotracker.cn 的（0.4.3 起）。"""
    good = {"version": "9.6.1", "date": "2026-10-24", "notes": ["测试"], "download": None}
    Handler.files["/latest-good.json"] = json.dumps(good).encode("utf-8")
    Handler.files["/latest-junk.json"] = b"<html>not json</html>"
    out = {}

    def fetch(*paths):
        with mock.patch.object(update_check, "LATEST_URLS", [base + p for p in paths]):
            try:
                return update_check.fetch_latest(timeout=5)
            except update_check.UpdateError as e:
                return str(e)

    out["第一个地址 404：改读下一个地址的 latest.json"] = fetch("/latest-missing.json", "/latest-good.json")["version"] == "9.6.1"
    out["第一个地址回的不是版本信息：改读下一个的"] = fetch("/latest-junk.json", "/latest-good.json")["version"] == "9.6.1"
    both = fetch("/latest-missing.json", "/latest-junk.json")
    out["都读不到：写明每个地址各自的原因"] = "连不上" in both and "HTTP 404" in both and "格式不对" in both
    Handler.requests.clear()
    fetch("/latest-good.json", "/latest-junk.json")
    out["第一个地址读到了：不再读下一个"] = [r[0] for r in Handler.requests] == ["/latest-good.json"]
    urls = update_check.LATEST_URLS
    cos_first = [f"{update_check.COS_BASE}/latest.json"] if update_check.COS_BASE and not update_check.TEST_HOST else []
    out["先读 COS 存储桶上的，最后读 dl.evotracker.cn 的"] = urls == cos_first + [update_check.UPDATE_URL]
    return out


def download_checks(base):
    out = {}
    with App("dl") as app:
        good = latest_for(base, "/good.zip", package(GOOD_FILES), "9.9.9")
        out['有安装包信息：显示"立即更新"'] = updater.state(good)["phase"] == "available"
        (app.dir / "_update").mkdir(exist_ok=True)
        leftover = app.dir / "_update" / "Evo-9.9.0-3.zip.part"  # 以前下载途中退出 Evo 留下的
        leftover.write_bytes(b"old partial")
        updater.start_download(good)
        state = wait_done(good)
        out['下载、核对、解压后显示"已下载好"，没下完的文件删掉了'] = (
            state["phase"] == "ready" and updater.staged("9.9.9")
            and (app.dir / "_update" / "9.9.9" / "Evo" / "_internal" / "new.txt").read_bytes() == b"new"
            and not list((app.dir / "_update").glob("*.part")))
        out["下载开始前清掉以前留下的 .part：下载完以后它没了"] = not leftover.exists()
        updater.start_download(good)  # 已经下载好了：再点一次什么也不做
        out["已经下载好了再点一次：不重新下载"] = updater.state(good)["phase"] == "ready"

        app.game = True
        out["Apex 开着：已下载好，但写着不能安装的原因"] = "Apex 正在运行" in (updater.state(good)["blocked"] or "")
        try:
            updater.start_install("9.9.9")
            out["Apex 开着时不能安装"] = False
        except updater.UpdateError as e:
            out["Apex 开着时不能安装"] = "Apex 正在运行" in str(e)
        app.game = False

        def fails(latest, words):
            updater.start_download(latest)
            s = wait_done(latest)
            folder = app.dir / "_update" / latest["version"]
            return (s["phase"] == "failed" and words in s["error"] and not folder.exists()
                    and not list((app.dir / "_update").glob("*.part")) and not list((app.dir / "_update").glob("*.tmp")))

        out["SHA-256 对不上：报错，什么也不留"] = fails(latest_for(base, "/bad.zip", package(GOOD_FILES), "9.9.1",
                                                          sha=GOOD_SHA), "SHA-256")
        missing = latest_for(base, "/x.zip", b"", "9.9.2")
        missing["download"].update(url=base + "/missing.zip", size=100)
        out["服务器上没有（404）：报错"] = fails(missing, "HTTP 404")
        out["压缩包里的路径往外跑（../）：报错，外面没多出文件"] = (
            fails(latest_for(base, "/slip.zip", package({"Evo/Evo.exe": b"x", "../evil.txt": b"x"}), "9.9.3"), "位置不对")
            and not (app.dir / "evil.txt").exists() and not (app.dir / "_update" / "evil.txt").exists())
        out["压缩包里没有 Evo.exe：报错"] = fails(latest_for(base, "/noexe.zip", package({"Evo/a.txt": b"x"}), "9.9.4"),
                                               "没有 Evo.exe")
        out["不是 zip：报错"] = fails(latest_for(base, "/junk.zip", b"not a zip" * 100, "9.9.5"), "打不开")

        Handler.slow.add("/slow.zip")
        slow = latest_for(base, "/slow.zip", package({**GOOD_FILES, "Evo/big.bin": os.urandom(2 * 2**20)}, stored=True),
                          "9.9.6")
        updater.start_download(slow)
        end = time.monotonic() + 10
        while updater.state(slow).get("done", 0) == 0 and time.monotonic() < end:
            time.sleep(0.02)
        progress = updater.state(slow)
        updater.cancel_download()
        after = wait_done(slow)
        out["下载中有进度（百分比、MB）"] = progress["phase"] == "downloading" and 0 <= progress["percent"] < 100
        out['取消：回到"立即更新"，没下完的文件删掉了'] = (
            after["phase"] == "available" and not list((app.dir / "_update").glob("*.part")))

        out["下载前检查：程序文件夹空间不够时报错"] = raises(lambda: updater.check_folder(10 ** 15, app.dir), "空间不够")
    with App("manual"):
        good = latest_for(base, "/good.zip", Handler.files["/good.zip"], "9.9.9")
        no_info = {**good, "download": None}
        out["没有安装包信息（旧格式）：只能去官网"] = updater.state(no_info)["phase"] == "manual"
        with mock.patch.object(updater, "FROZEN", False):
            out["用源码运行：只能去官网"] = updater.state(good)["phase"] == "manual"
        updater._hooks = None
        out["没接上托盘程序（单独运行面板）：只能去官网"] = updater.state(good)["phase"] == "manual"
    out["没有新版本：不显示"] = updater.state(None) is None
    return out


def _hold_open(path, seconds):
    """像杀毒软件检查新文件那样把 path 开着 seconds 秒（另一个线程里关）。"""
    f = open(path, "rb")  # noqa: SIM115  要一直开着
    threading.Timer(seconds, f.close).start()


def locked_checks(base):
    """2026-12-02 反馈版 #76：刚解压出来的文件被杀毒软件开着检查时，以前"先解压到 .tmp 再改名"一步过不去
    （[WinError 5] 拒绝访问），玩家每点一次重试都重新下 154 MB。"""
    out = {}
    real_extractall = zipfile.ZipFile.extractall
    real_apply = update_patch.apply

    def extractall_then_scanned(self, path=None, *args, **kwargs):
        real_extractall(self, path, *args, **kwargs)
        _hold_open(Path(path) / "Evo" / "_internal" / "new.txt", 1.5)

    with App("locked-full") as app, mock.patch.object(zipfile.ZipFile, "extractall", extractall_then_scanned):
        good = latest_for(base, "/locked-9.6.0.zip", package(GOOD_FILES), "9.6.0")
        updater.start_download(good)
        state = wait_done(good)
        out["解压完有文件被别的程序开着（像杀毒软件在检查）：照样下载好，不改文件夹名、不留 .tmp"] = (
            state["phase"] == "ready" and updater.staged("9.6.0")
            and not list((app.dir / "_update").glob("*.tmp")))

    def apply_then_scanned(patch_zip, current, target, *args):
        result = real_apply(patch_zip, current, target, *args)
        _hold_open(Path(target) / "Evo" / "Evo.exe", 1.5)
        return result

    old_zip, new_zip = FOLDER / "locked-old.zip", FOLDER / "locked-new.zip"
    old_zip.write_bytes(package(OLD_FILES, stored=True))
    new_zip.write_bytes(package(NEW_FILES, stored=True))
    def with_patch(version):
        patch_file = FOLDER / f"locked-patch-{version}-{time.monotonic_ns()}.zip"
        update_patch.make(old_zip, new_zip, patch_file, storage.APP_VERSION, version)
        patch_data = patch_file.read_bytes()
        latest = latest_for(base, f"/locked-{version}-full.zip", new_zip.read_bytes(), version)
        Handler.files[f"/locked-{version}-patch.zip"] = patch_data
        latest["download"]["patches"] = {storage.APP_VERSION: {
            "url": f"{base}/locked-{version}-patch.zip", "size": len(patch_data), "mirrors": [],
            "sha256": hashlib.sha256(patch_data).hexdigest()}}
        return latest

    with App("locked-patch") as app, mock.patch.object(update_patch, "apply", apply_then_scanned):
        make_tree(app.dir, {name.removeprefix("Evo/"): body for name, body in OLD_FILES.items()})
        latest = with_patch("9.6.1")
        updater.start_download(latest)
        state = wait_done(latest)
        out["补丁包拼好后有文件被开着：照样下载好"] = state["phase"] == "ready" and updater.staged("9.6.1")

    real_extract = updater.extract
    calls = []

    def locked_once(zip_path, target, version):
        calls.append(version)
        if len(calls) == 1:
            raise PermissionError(13, "拒绝访问。")
        return real_extract(zip_path, target, version)

    with App("locked-retry") as app, mock.patch.object(updater, "extract", locked_once):
        Handler.requests.clear()
        good = latest_for(base, "/locked-9.6.2.zip", package(GOOD_FILES), "9.6.2")
        kept = updater._kept_path(good["download"], "9.6.2")
        updater.start_download(good)
        first = wait_done(good)
        kept_after_fail = kept.is_file()
        updater.start_download(good)
        second = wait_done(good)
        downloads = sum(1 for path, _ in Handler.requests if path == "/locked-9.6.2.zip")
        out["解压时文件被占着：报错写明多半是杀毒软件、重试不用重新下载，下载好的包留着"] = (
            first["phase"] == "failed" and "杀毒软件" in first["error"] and "不用重新下载" in first["error"]
            and kept_after_fail and not list((app.dir / "_update").glob("*.part")))
        out["再点重试：用留着的包，不再下载，照样装好；留着的包用掉了"] = (
            second["phase"] == "ready" and updater.staged("9.6.2") and downloads == 1 and not kept.exists()
            and any("不再重新下载" in m for m in app.logs))

    apply_calls = []

    def apply_locked_once(*args):
        apply_calls.append(1)
        if len(apply_calls) == 1:
            raise PermissionError(13, "拒绝访问。")
        return real_apply(*args)

    with App("locked-patch-retry") as app, mock.patch.object(update_patch, "apply", apply_locked_once):
        make_tree(app.dir, {name.removeprefix("Evo/"): body for name, body in OLD_FILES.items()})
        Handler.requests.clear()
        latest = with_patch("9.6.3")
        updater.start_download(latest)
        first = wait_done(latest)
        updater.start_download(latest)
        second = wait_done(latest)
        reqs = [path for path, _ in Handler.requests]
        out["补丁包拼的时候被占着：报错；重试用留着的补丁包，不重新下载、不改下完整的"] = (
            first["phase"] == "failed" and "杀毒软件" in first["error"] and second["phase"] == "ready"
            and reqs == ["/locked-9.6.3-patch.zip"])

    with App("locked-bad-kept") as app:
        Handler.requests.clear()
        good = latest_for(base, "/locked-9.6.4.zip", package(GOOD_FILES), "9.6.4")
        kept = updater._kept_path(good["download"], "9.6.4")
        kept.parent.mkdir(parents=True, exist_ok=True)
        kept.write_bytes(b"x" * good["download"]["size"])  # 大小一样、内容被改过
        updater.start_download(good)
        state = wait_done(good)
        out["留着的包对不上（被改过）：删掉、重新下载，照样装好"] = (
            state["phase"] == "ready" and not kept.exists()
            and [path for path, _ in Handler.requests] == ["/locked-9.6.4.zip"])

        work = app.dir / "_update"
        make_tree(app.dir, {"_update/0.0.2.tmp/Evo/Evo.exe": b"x", "_update/kept-0.0.2-0123456789abcdef.zip": b"x",
                            "_update/kept-99.0.1-0123456789abcdef.zip": b"x", "_update/notes.txt": b"x"})
        updater.cleanup()
        out["清理：删掉旧版本留着的包和以前留下的 .tmp，更新的版本留着的包不动、别的文件不动"] = (
            not (work / "0.0.2.tmp").exists() and not (work / "kept-0.0.2-0123456789abcdef.zip").exists()
            and (work / "kept-99.0.1-0123456789abcdef.zip").exists() and (work / "notes.txt").exists())
    return out


def mirror_checks(base):
    """换线路：用本机服务器的不同路径当作国内线路（mirrors，先试）和 dl.evotracker.cn（url，最后试）。"""
    out = {}
    big = package({**GOOD_FILES, "Evo/big.bin": os.urandom(2 * 2**20)}, stored=True)  # 约 2 MB，慢慢发要 1.6 秒
    half = 2**20

    def run(version, main, mirrors, files=(), **setup):
        """准备好 dl.evotracker.cn 的 main 和国内线路 mirrors（files 里的路径放上安装包，其余 404），下载到结束。
        返回 (结束时的状态, 这次收到的请求, 日志)。"""
        Handler.requests.clear()
        for path in files:
            Handler.files[path] = big
        for key, value in setup.items():
            getattr(Handler, key).update(value)
        latest = latest_for(base, main, big, version, mirrors=mirrors)
        if main not in files:
            del Handler.files[main]
        with App(f"mirror-{version}") as app:
            updater.start_download(latest)
            state = wait_done(latest)
            folder_ok = state["phase"] != "ready" or (
                (app.dir / "_update" / version / "Evo" / "big.bin").stat().st_size == 2 * 2**20)
            return state, list(Handler.requests), app.logs, folder_ok

    state, reqs, logs, ok = run("9.8.9", "/m9-main.zip", ["/m9-cos.zip"], files=["/m9-main.zip", "/m9-cos.zip"])
    out["国内线路好好的：只从它下，不碰 dl.evotracker.cn"] = (
        state["phase"] == "ready" and ok and reqs == [("/m9-cos.zip", None)])

    state, reqs, logs, ok = run("9.8.1", "/m1-main.zip", ["/m1-cos.zip"], files=["/m1-main.zip"])
    out["国内线路 404：换到 dl.evotracker.cn 下完，日志里写着换线路"] = (
        state["phase"] == "ready" and ok and reqs == [("/m1-cos.zip", None), ("/m1-main.zip", None)]
        and any("换到 127.0.0.1" in m for m in logs) and any("下载好了" in m for m in logs))

    state, reqs, logs, ok = run("9.8.2", "/m2-main.zip", ["/m2-cos.zip"], files=["/m2-main.zip", "/m2-cos.zip"],
                                cut={"/m2-cos.zip": half})
    out["国内线路中途断了：dl.evotracker.cn 从断的地方接着下"] = (
        state["phase"] == "ready" and ok and reqs == [("/m2-cos.zip", None), ("/m2-main.zip", f"bytes={half}-")])

    state, reqs, logs, ok = run("9.8.3", "/m3-main.zip", ["/m3-cos.zip"], files=["/m3-main.zip", "/m3-cos.zip"],
                                cut={"/m3-cos.zip": half}, no_range={"/m3-main.zip"})
    out["换过去的线路不支持接着下：从头下，照样下好"] = (
        state["phase"] == "ready" and ok and reqs[-1] == ("/m3-main.zip", f"bytes={half}-")
        and any("不支持接着下" in m for m in logs))

    with mock.patch.multiple(updater, SPEED_WINDOW=0.2, MIN_SPEED=4 * 2**20):
        state, reqs, logs, ok = run("9.8.4", "/m4-main.zip", ["/m4-cos.zip"],
                                    files=["/m4-main.zip", "/m4-cos.zip"], slow={"/m4-cos.zip"})
    resumed_at = int((reqs[-1][1] or "bytes=0-").removeprefix("bytes=").rstrip("-")) if reqs else 0
    out["国内线路太慢：换到 dl.evotracker.cn，从已经下到的地方接着下"] = (
        state["phase"] == "ready" and ok and [r[0] for r in reqs] == ["/m4-cos.zip", "/m4-main.zip"]
        and 0 < resumed_at < len(big) and any("太慢" in m for m in logs))

    with mock.patch.object(updater, "RETRY_PAUSE", 0.05):
        state, reqs, logs, ok = run("9.8.5", "/m5-main.zip", [], files=["/m5-main.zip"],
                                    cut={"/m5-main.zip": half}, cut_once={"/m5-main.zip"})
    out["没有国内线路、中途断了一次：等一下再从断的地方接着下"] = (
        state["phase"] == "ready" and ok and reqs == [("/m5-main.zip", None), ("/m5-main.zip", f"bytes={half}-")]
        and any("等一下再试" in m for m in logs))

    state, reqs, logs, ok = run("9.8.6", "/m6-main.zip", ["/m6-a.zip", "/m6-b.zip"])
    out["每条线路都 404：按顺序（国内的，最后 dl.evotracker.cn）各试一次，报错，什么也不留"] = (
        state["phase"] == "failed" and "HTTP 404" in state["error"]
        and [r[0] for r in reqs] == ["/m6-a.zip", "/m6-b.zip", "/m6-main.zip"]
        and not list(FOLDER.glob("mirror-9.8.6/_update/*.part")) and any("没下载好" in m for m in logs))

    with mock.patch.object(updater, "RETRY_PAUSE", 0.05):
        state, reqs, logs, ok = run("9.8.7", "/m7-main.zip", ["/m7-mirror.zip"], files=["/m7-main.zip", "/m7-mirror.zip"],
                                    cut={"/m7-main.zip": half, "/m7-mirror.zip": half})
    out["每条线路都断在同一处：各试两次后报错，说下载中途断了"] = (
        state["phase"] == "failed" and "中途断了" in state["error"] and len(reqs) == 4)

    # 换到后面的线路时进度里有 mirror（页面上显示"备用线路"）：国内线路 404，换到 dl.evotracker.cn（慢慢发）
    latest = latest_for(base, "/m8-main.zip", big, "9.8.8", mirrors=["/m8-cos.zip"])
    Handler.slow.add("/m8-main.zip")
    with App("mirror-9.8.8"):
        updater.start_download(latest)
        end, seen = time.monotonic() + 10, {}
        while time.monotonic() < end and not seen.get("done"):
            seen = updater.state(latest)
            time.sleep(0.02)
        wait_done(latest)
    out["下载中：换到了后面的线路时，进度里写着"] = seen.get("phase") == "downloading" and seen.get("mirror") is True
    return out


SAME = os.urandom(3 * 2**20)  # 新旧版本都有、没变的大文件（像 cv2.pyd）：补丁包里不该有它
OLD_FILES = {"Evo/Evo.exe": b"old exe", "Evo/_internal/same.bin": SAME, "Evo/_internal/old.txt": b"old",
             "Evo/LICENSE.txt": b"AGPL"}
NEW_FILES = {"Evo/Evo.exe": b"new exe", "Evo/_internal/same.bin": SAME, "Evo/_internal/new.txt": b"new",
             "Evo/LICENSE.txt": b"AGPL"}


def tree(root):
    """文件夹里的文件：{"Evo/相对路径": 内容}（和安装包里的路径一样）。"""
    return {"/".join(("Evo", *p.relative_to(root).parts)): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def patch_checks(base):
    out = {}
    old_zip, new_zip = FOLDER / "p-old.zip", FOLDER / "p-new.zip"
    old_zip.write_bytes(package(OLD_FILES, stored=True))
    new_zip.write_bytes(package(NEW_FILES, stored=True))

    def make_patch(version, frm=storage.APP_VERSION):
        target = FOLDER / f"patch-{version}-{time.monotonic_ns()}.zip"
        took = update_patch.make(old_zip, new_zip, target, frm, version)
        return target.read_bytes(), took

    data, took = make_patch("9.7.0")
    names = set(zipfile.ZipFile(io.BytesIO(data)).namelist())
    out["做补丁包：只放变了和新加的文件（不放没变的大文件），清单里有新版本的每个文件"] = (
        took == (2, 4) and names == {"patch.json", "Evo/Evo.exe", "Evo/_internal/new.txt"}
        and len(data) < len(SAME) // 2)

    def run(version, patch_data=None, sha=None, key=storage.APP_VERSION, current=OLD_FILES, extra=None):
        """程序文件夹里装着 current；latest.json 有完整安装包和 key 版本的补丁包（patch_data 为 None 时服务器上没有）。
        下载到结束，返回 (结束时的状态, 下载前显示的状态, 这次请求了哪些路径, 日志, 拼好的新版本里的文件)。"""
        Handler.requests.clear()
        latest = latest_for(base, f"/{version}-full.zip", new_zip.read_bytes(), version)
        if patch_data is not None:
            Handler.files[f"/{version}-patch.zip"] = patch_data
        size = len(patch_data) if patch_data is not None else 1000
        latest["download"]["patches"] = {key: {"url": f"{base}/{version}-patch.zip", "size": size, "mirrors": [],
                                               "sha256": sha or hashlib.sha256(patch_data or b"").hexdigest()}}
        with App(f"patch-{version}") as app:
            make_tree(app.dir, {name.removeprefix("Evo/"): body for name, body in {**current, **(extra or {})}.items()})
            before = updater.state(latest)
            updater.start_download(latest)
            state = wait_done(latest)
            new = app.dir / "_update" / version / "Evo"
            leftovers = list((app.dir / "_update").glob("*.part")) + list((app.dir / "_update").glob("*.tmp"))
            return (state, before, [r[0] for r in Handler.requests], app.logs,
                    tree(new) if new.is_dir() and not leftovers else None)

    data, _ = make_patch("9.7.1")
    state, before, reqs, logs, files = run("9.7.1", data, extra={"data_location.txt": b"E:\\data"})
    out['有自己这个版本的补丁包：显示的大小是补丁包的（"立即更新 · 1 MB"，完整的是 3 MB）'] = before["size_mb"] == 1
    out["只下载补丁包，拼出来的新版本和完整安装包里的一模一样（不认识的文件不带过去），没留下载了一半的文件"] = (
        state["phase"] == "ready" and reqs == ["/9.7.1-patch.zip"] and files == NEW_FILES)
    out["日志里写着用补丁包、拼好了几个文件"] = (any("补丁包" in m and "开始下载" in m for m in logs)
                                    and any("拼好了" in m for m in logs))

    changed = {**OLD_FILES, "Evo/_internal/same.bin": SAME[:-1] + b"x"}
    state, _, reqs, logs, files = run("9.7.2", make_patch("9.7.2")[0], current=changed)
    out["本机的文件被改过（大小一样、内容不一样）：改下完整的安装包，照样装好"] = (
        state["phase"] == "ready" and reqs == ["/9.7.2-patch.zip", "/9.7.2-full.zip"] and files == NEW_FILES
        and any("补丁包用不了" in m and "same.bin" in m for m in logs))

    missing = {k: v for k, v in OLD_FILES.items() if k != "Evo/LICENSE.txt"}
    state, _, reqs, _, files = run("9.7.3", make_patch("9.7.3")[0], current=missing)
    out["本机少了文件：改下完整的安装包"] = state["phase"] == "ready" and reqs[-1] == "/9.7.3-full.zip" and files == NEW_FILES

    state, _, reqs, logs, files = run("9.7.4", None)
    out["服务器上没有补丁包（404）：改下完整的安装包"] = (
        state["phase"] == "ready" and reqs == ["/9.7.4-patch.zip", "/9.7.4-full.zip"] and files == NEW_FILES)

    state, _, reqs, _, _ = run("9.7.5", make_patch("9.7.5")[0], sha=GOOD_SHA)
    out["补丁包的 SHA-256 对不上：报错（不改下完整的，可能是网络的问题），什么也不留"] = (
        state["phase"] == "failed" and "SHA-256" in state["error"] and reqs == ["/9.7.5-patch.zip"])

    state, before, reqs, _, files = run("9.7.6", make_patch("9.7.6")[0], key="0.0.1")
    out["只有别的版本的补丁包：直接下完整的安装包，显示完整的大小"] = (
        state["phase"] == "ready" and reqs == ["/9.7.6-full.zip"] and before["size_mb"] == 3)

    state, _, reqs, _, files = run("9.7.7", make_patch("9.7.7", frm="0.0.1")[0])
    out["补丁包里写的不是从现在的版本升：改下完整的安装包"] = state["phase"] == "ready" and reqs[-1] == "/9.7.7-full.zip"

    evil = package({"patch.json": json.dumps({"from": storage.APP_VERSION, "to": "9.7.8", "files": {
        "Evo/Evo.exe": [3, hashlib.sha256(b"bad").hexdigest()], "Evo/../evil.txt": [3, hashlib.sha256(b"bad").hexdigest()]}}),
        "Evo/Evo.exe": b"bad", "Evo/../evil.txt": b"bad"})
    state, _, reqs, _, files = run("9.7.8", evil)
    out["补丁包的清单里有往外跑的路径（../）：不用它，改下完整的安装包，外面没多出文件"] = (
        state["phase"] == "ready" and reqs[-1] == "/9.7.8-full.zip" and files == NEW_FILES
        and not list(FOLDER.rglob("evil.txt")))

    good_list = zipfile.ZipFile(io.BytesIO(make_patch("9.7.9")[0])).read("patch.json")
    extra = package({"patch.json": good_list, "Evo/Evo.exe": b"new exe", "Evo/_internal/new.txt": b"new",
                     "Evo/surprise.dll": b"?"})
    state, _, reqs, _, files = run("9.7.9", extra)
    out["补丁包里有清单上没有的文件：不用它，改下完整的安装包"] = (
        state["phase"] == "ready" and reqs[-1] == "/9.7.9-full.zip" and files == NEW_FILES)
    return out


def raises(func, words):
    try:
        func()
    except updater.UpdateError as e:
        return words in str(e)
    return False


def make_tree(root, files):
    for name, data in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)


def replace_checks():
    out = {}
    old_files = {"Evo.exe": b"old exe", "_internal/old.txt": b"old", "LICENSE.txt": b"MIT old",
                 "data_location.txt": b"E:\\Evo Tracker Data\n", "my_notes.txt": b"mine", "_update/keep.txt": b"k"}
    new_files = {name.removeprefix("Evo/"): data for name, data in GOOD_FILES.items()}

    target, new = FOLDER / "replace" / "app", FOLDER / "replace" / "new"
    make_tree(target, old_files)
    make_tree(new, new_files)
    updater.replace_files(target, new, log=lambda _m: None)
    out["换好：Evo.exe、_internal、许可证、使用说明都是新的，旧的 _internal 文件没有了"] = (
        (target / "Evo.exe").read_bytes() == b"new exe" and (target / "_internal" / "new.txt").exists()
        and not (target / "_internal" / "old.txt").exists() and (target / "licenses" / "README.txt").exists()
        and (target / "LICENSE.txt").read_bytes() == b"MIT new" and (target / "使用说明（先看这个）.txt").exists())
    out["不动：data_location.txt、不认识的文件、_update"] = (
        (target / "data_location.txt").read_bytes() == old_files["data_location.txt"]
        and (target / "my_notes.txt").read_bytes() == b"mine" and (target / "_update" / "keep.txt").exists())
    out["旧的挪进 _old_version"] = (target / "_old_version" / "Evo.exe").read_bytes() == b"old exe"

    target2 = FOLDER / "replace" / "app2"
    make_tree(target2, old_files)
    real_copy2, calls = shutil.copy2, []

    def flaky_copy2(src, dst, *args, **kwargs):  # 第二个文件复制失败（比如被杀毒软件占着）
        calls.append(src)
        if len(calls) == 2:
            raise PermissionError(13, "拒绝访问", str(dst))
        return real_copy2(src, dst, *args, **kwargs)

    with mock.patch.object(shutil, "copy2", flaky_copy2):
        ok = raises(lambda: updater.replace_files(target2, new, log=lambda _m: None), "已恢复原来的版本")
    out["复制到一半出错：报错，恢复原来的版本（旧文件回来、新文件删掉）"] = (
        ok and (target2 / "Evo.exe").read_bytes() == b"old exe" and (target2 / "_internal" / "old.txt").exists()
        and not (target2 / "_internal" / "new.txt").exists() and not (target2 / "licenses").exists()
        and (target2 / "LICENSE.txt").read_bytes() == b"MIT old"
        and (target2 / "data_location.txt").read_bytes() == old_files["data_location.txt"])

    # 回滚阶段被杀软短暂占用：删残缺新文件与挪回旧文件都重试，恢复成功不抛 RestoreError
    target_retry = FOLDER / "replace" / "app_retry"
    make_tree(target_retry, old_files)
    calls_r, real_remove, real_replace = [], update_install.remove_path, os.replace
    fail_remove_once, fail_restore_once = [True], [True]

    def flaky_copy_r(src, dst, *args, **kwargs):
        calls_r.append(src)
        if len(calls_r) == 2:
            raise PermissionError(13, "拒绝访问", str(dst))
        return real_copy2(src, dst, *args, **kwargs)

    def flaky_remove(path):
        if fail_remove_once[0]:
            fail_remove_once[0] = False
            raise PermissionError(32, "文件正被杀软扫描", str(path))
        return real_remove(path)

    def flaky_replace(src, dst):
        if Path(src).parent.name == update_install.OLD_DIR and fail_restore_once[0]:
            fail_restore_once[0] = False
            raise PermissionError(32, "旧路径短暂占用", str(dst))
        return real_replace(src, dst)

    with mock.patch.object(shutil, "copy2", flaky_copy_r), \
            mock.patch.object(update_install, "remove_path", flaky_remove), \
            mock.patch.object(update_install.os, "replace", flaky_replace), \
            mock.patch.object(update_install.time, "sleep", lambda _s: None):
        ok_retry = raises(lambda: update_install.replace_files(target_retry, new, log=lambda _m: None, unlock_wait=1.0),
                          "已恢复原来的版本")
    out["回滚阶段短暂占用：删除新文件与挪回旧文件重试后恢复成功"] = (
        ok_retry and not fail_remove_once[0] and not fail_restore_once[0]
        and (target_retry / "Evo.exe").read_bytes() == b"old exe"
        and (target_retry / "_internal" / "old.txt").exists())

    # 回滚阶段残缺新文件持续删不掉：改名避让 .evo-failed-*，优先把旧版本还原，且 cleanup 能清理
    target_aside = FOLDER / "replace" / "app_aside"
    make_tree(target_aside, old_files)
    calls_a = []

    def flaky_copy_a(src, dst, *args, **kwargs):
        calls_a.append(src)
        if len(calls_a) == 2:
            raise PermissionError(13, "拒绝访问", str(dst))
        return real_copy2(src, dst, *args, **kwargs)

    def stuck_remove(path):
        raise PermissionError(32, "持续被占用", str(path))

    with mock.patch.object(shutil, "copy2", flaky_copy_a), \
            mock.patch.object(update_install, "remove_path", stuck_remove), \
            mock.patch.object(update_install.time, "sleep", lambda _s: None):
        ok_aside = raises(lambda: update_install.replace_files(target_aside, new, log=lambda _m: None, unlock_wait=0.0),
                          "已恢复原来的版本")
    aside_left = list(target_aside.glob(f"{update_install.FAILED_PREFIX}*"))
    kept_aside = bool(aside_left) and all(update_install.kept(p.name) for p in aside_left)
    update_install.cleanup(update_dir=target_aside / "_update", exe_dir=target_aside, app_version=storage.APP_VERSION)
    out["回滚阶段持续删不掉：先改名避让还原旧版，并受 kept 保护且 cleanup 可清理"] = (
        ok_aside and kept_aside and (target_aside / "Evo.exe").read_bytes() == b"old exe"
        and (target_aside / "_internal" / "old.txt").exists()
        and not list(target_aside.glob(f"{update_install.FAILED_PREFIX}*")))

    # 新版本的 Evo.exe 带 --apply-update 时：不真的打开程序，记下要打开什么
    target3 = FOLDER / "replace" / "app3"
    make_tree(target3, {**old_files, "_update/pending.json": b"{}"})
    launched, boxes = [], []
    with mock.patch.object(updater, "EXE_DIR", new), \
            mock.patch.object(updater, "spawn", lambda args, cwd: launched.append((args, Path(cwd)))), \
            mock.patch.object(updater, "_message_box", boxes.append):
        updater.apply_update(target3, None, "0.3.1")
    result = json.loads((target3 / "_update" / "result.json").read_text(encoding="utf-8"))
    out['--apply-update：先说"已经开始"，换好后写结果、去掉"正在安装"、打开程序文件夹里的 Evo.exe'] = (
        (target3 / "_update" / "started").exists() and result == {"from": "0.3.1", "to": storage.APP_VERSION, "ok": True}
        and not (target3 / "_update" / "pending.json").exists() and (target3 / "Evo.exe").read_bytes() == b"new exe"
        and launched == [([str(target3.resolve() / "Evo.exe")], target3.resolve())] and not boxes
        and "安装完成" in (target3 / "_update" / "install.log").read_text(encoding="utf-8"))

    short = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(0.3)"])
    long = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        out["等进程退出：退出了返回 True，等不到返回 False"] = (
            updater.wait_exit(short.pid, 10) and not updater.wait_exit(long.pid, 0.3) and updater.wait_exit(None, 1))
    finally:
        long.kill()
    return out


def after_checks():
    out = {}
    with App("after") as app:
        work = app.dir / "_update"
        work.mkdir()
        logs = []
        (work / "result.json").write_text(json.dumps({"from": "0.3.1", "to": storage.APP_VERSION, "ok": True}),
                                          encoding="utf-8")
        (work / "install.log").write_text("安装完成\n", encoding="utf-8")
        with mock.patch.object(updater, "cleanup", lambda: None):
            updater.after_start(logs.append)
        first, second = updater.take_result(), updater.take_result()
        out['装上了：面板顶部说一次"已更新到"，日志里有安装记录，结果文件删掉'] = (
            first == {"ok": True, "version": storage.APP_VERSION, "from": "0.3.1"} and second is None
            and any("安装完成" in m for m in logs) and not (work / "result.json").exists())

        (work / "pending.json").write_text(json.dumps({"from": storage.APP_VERSION, "to": "9.9.9"}), encoding="utf-8")
        with mock.patch.object(updater, "cleanup", lambda: None):
            updater.after_start(logs.append)
        result = updater.take_result()
        out["安装程序没做完（被拦住了）：说没装上"] = (
            result["ok"] is False and result["version"] == "9.9.9" and "杀毒软件" in result["error"])

        make_tree(app.dir, {"_update/0.0.1/Evo/Evo.exe": b"x", f"_update/{storage.APP_VERSION}/Evo/Evo.exe": b"x",
                            "_update/99.0.0/Evo/Evo.exe": b"x", "_old_version/Evo.exe": b"x",
                            "_old_version-20261019/Evo.exe": b"x"})
        updater.cleanup()
        out["清理：删掉装过的版本和换下来的旧版本，留着更新的版本"] = (
            not (work / "0.0.1").exists() and not (work / storage.APP_VERSION).exists()
            and (work / "99.0.0").exists() and not list(app.dir.glob("_old_version*")))
    return out


def panel_checks(base):
    out = {}
    token = panel_app.app.config["TOKEN"]
    client = panel_app.app.test_client()
    # 私房复盘分支默认关闭官方自动更新路由，这里仅在官方更新面板单测上下文内临时开启以隔离验证
    with mock.patch.object(panel_review_room, "PRIVATE_DISABLE_OFFICIAL_UPDATES", False):
        with App("panel") as app:
            good = latest_for(base, "/good.zip", Handler.files["/good.zip"], "9.9.9")
            app_settings.set_value("update_latest", good)
            app_settings.set_value("update_auto", True)
            app_settings.set_value("update_dismissed", None)
            page = client.get("/").get_data(as_text=True)
            settings = client.get("/settings").get_data(as_text=True)
            out['有新版本：提示条和设置页都有"立即更新"'] = ">立即更新</button>" in page and "立即更新 · " in settings

            with updater._lock:
                updater._job.update(phase="downloading", version="9.9.9", done=2**20, total=2 * 2**20, mirror=True)
            page, settings = client.get("/").get_data(as_text=True), client.get("/settings").get_data(as_text=True)
            progress = client.get("/update/progress").get_json()
            out['换到了备用线路：进度旁边写"备用线路"（只有提示条里那一份是状态消息），进度接口也说了'] = (
                'data-progress-line role="status" aria-atomic="true">备用线路</span>' in page
                and settings.count('role="status" aria-atomic="true">备用线路') == 1 and progress.get("mirror") is True)
            with updater._lock:
                updater._job.clear()

            client.post("/update/download", data={"token": token, "next": "/"})
            wait_done(good)
            out["进度接口：下载好以后说 ready"] = client.get("/update/progress").get_json()["phase"] == "ready"
            page = client.get("/").get_data(as_text=True)
            out['下载好以后：提示条有"安装并重新启动"'] = "安装并重新启动" in page and "已下载好" in page

            app.game = True
            page = client.get("/").get_data(as_text=True)
            settings_page = client.get("/settings").get_data(as_text=True)
            out["Apex 开着：按钮变灰，旁边写原因"] = (
                'disabled aria-describedby="update-blocked-top"' in page and "Apex 正在运行" in page)
            out["Apex 开着且已下载好：提示条和设置页带上轮询标记，游戏关掉后能自动解锁按钮"] = (
                'data-update-poll="ready" data-update-version="9.9.9" data-update-blocked="1"' in page
                and '<div class="update-status" data-update-poll="ready" data-update-version="9.9.9" data-update-blocked="1">' in settings_page
                and bool(client.get("/update/progress").get_json().get("blocked")))
            blocked = client.post("/update/install", data={"token": token, "next": "/"}, follow_redirects=True)
            out["Apex 开着时点安装：不装，说原因"] = "Apex 正在运行" in blocked.get_data(as_text=True) and not app.quit_called.is_set()
            app.game = False
            unblocked_progress = client.get("/update/progress").get_json()
            unblocked_page = client.get("/").get_data(as_text=True)
            out["关掉 Apex 后：进度接口不再拦住，页面去掉轮询标记、按钮恢复可点"] = (
                unblocked_progress.get("phase") == "ready" and not unblocked_progress.get("blocked")
                and 'data-update-blocked="1"' not in unblocked_page
                and 'disabled aria-describedby="update-blocked-top"' not in unblocked_page)

            with mock.patch.object(updater, "_launch_installer", lambda _v: None):
                done = client.post("/update/install", data={"token": token, "next": "/"}, follow_redirects=True)
            text = done.get_data(as_text=True)
            out['点安装：说"正在安装"，1 秒后让托盘程序退出'] = (
                "正在安装 9.9.9" in text and app.quit_called.wait(3)
                and client.get("/update/progress").get_json()["phase"] == "installing")

            with updater._lock:
                install_task = updater._task
            updater.start_download(good, "global")
            with updater._lock:
                installing_untouched = updater._task is install_task and updater._job.get("phase") == "installing"
            out["正在安装时点立即更新：什么也不做"] = installing_untouched

            out["没有口令不能下载、安装"] = (client.post("/update/download", data={"next": "/"}).status_code == 403
                                     and client.post("/update/install", data={"next": "/"}).status_code == 403)

            # 2026-12-06 玩家反馈：检查更新那条提示写"点「下载」去官网下载"，可页面上没有叫"下载"的按钮
            # （能一键更新时是"立即更新"，不能一键更新时是"去官网下载"），照着点不到。
            # 现在不点名，指到「更新」一栏，并把官网地址写出来（和页面上的"去官网下载"同一个地址）；
            # 回到页面顶部（不跳 #h-update），不然顶部这条提示看不到
            with mock.patch.object(update_check, "check",
                                   lambda *a, **k: {"ok": True, "newer": True, "latest": good, "checked_at": ""}):
                checked = client.post("/update/check", data={"token": token})
            location = checked.headers["Location"]
            shown = client.get(location).get_data(as_text=True)
            out["检查更新：提示里不点不存在的按钮、回到顶部看得到提示、写明官网地址"] = (
                location.endswith("/settings") and "发现新版本 9.9.9" in shown
                and '点"下载"' not in shown and update_check.DEFAULT_PAGE in shown)

            app_settings.set_value(updater.RESULT_KEY, {"ok": True, "version": "9.9.9", "from": "0.3.1"})
            first, again = client.get("/").get_data(as_text=True), client.get("/").get_data(as_text=True)
            out['刚更新过：顶部说一次"已更新到"，再打开就不说了'] = "已更新到 Evo" in first and "已更新到 Evo" not in again

        with mock.patch.object(updater, "FROZEN", False):
            page = client.get("/").get_data(as_text=True)
        out["不能在 Evo 里更新时：和以前一样去官网下载"] = "查看更新内容并下载" in page and ">立即更新</button>" not in page
    for key in ("update_latest", "update_auto", "update_dismissed", updater.RESULT_KEY):
        app_settings.set_value(key, None)  # 别影响后面的测试
    return out


def start_guard_checks(base):
    """点"立即更新"时原来的同步检查照旧：不能更新的当场报错，不建任务。"""
    out = {}
    latest = latest_for(base, "/guard.zip", package(GOOD_FILES), "9.9.9")
    with App("guard") as app:
        updater._hooks = None
        out["没接上托盘程序时点立即更新：报错，不能下"] = raises(
            lambda: updater.start_download(latest), "不能在 Evo 里更新")
        updater.connect(game_running=lambda: False, quit_app=lambda: None, log=app.logs.append)
        with mock.patch.object(updater, "FROZEN", False):
            out["用源码运行时点立即更新：报错，不能下"] = raises(
                lambda: updater.start_download(latest), "不能在 Evo 里更新")
        old = {**latest, "version": storage.APP_VERSION}
        out["点的版本不比现在装的新：报错，不能下"] = raises(
            lambda: updater.start_download(old), "不用更新")
        out["国际渠道没有安装包信息：点立即更新报错，不能下"] = raises(
            lambda: updater.start_download({**latest, "download": None}), "不能从国际渠道一键更新")
        app_settings.set_value(mirrorchyan.CDK_KEY, None)
        out["国内渠道没填 CDK：点立即更新报错，不能下"] = raises(
            lambda: updater.start_download(latest, "cn"), "CDK")
    return out


def recheck_checks(base):
    """点"立即更新"以后先重新查一次最新版本（updater._recheck）：查到新的就改下新的，没查到就照旧下点的那个。"""
    out = {}
    with App("recheck-new") as app:
        clicked = latest_for(base, "/recheck-9.9.1.zip", package(GOOD_FILES), "9.9.1")
        fresh = latest_for(base, "/recheck-9.9.2.zip", package({**GOOD_FILES, "Evo/Evo.exe": b"newer exe"}), "9.9.2")
        Handler.files["/latest-recheck-9.9.2.json"] = json.dumps(fresh).encode("utf-8")
        Handler.requests.clear()
        app_settings.set_value("update_latest", clicked)
        with mock.patch.object(update_check, "LATEST_URLS", [base + "/latest-recheck-9.9.2.json"]):
            updater.start_download(clicked)
            end = time.monotonic() + 20
            while time.monotonic() < end and updater.state(fresh)["phase"] in ("downloading", "extracting"):
                time.sleep(0.05)
            state = updater.state(fresh)
        reqs = [path for path, _ in Handler.requests]
        out["点了立即更新先重新查：查到比上次新的版本，就改下新的（下好 9.9.2，没下 9.9.1）"] = (
            state["phase"] == "ready" and state["version"] == "9.9.2"
            and updater.staged("9.9.2") and not updater.staged("9.9.1")
            and "/recheck-9.9.2.zip" in reqs and "/recheck-9.9.1.zip" not in reqs)
        out["改下新的：日志里写着最新版本和上次查到的"] = any(
            "最新版本是 9.9.2" in m and "上次查到的是 9.9.1" in m and "改下 9.9.2" in m for m in app.logs)
        out["改下新的以后：面板（known_newer）最后显示 9.9.2 已下载好"] = (
            update_check.known_newer()["version"] == "9.9.2"
            and updater.state(update_check.known_newer())["phase"] == "ready")
        out["改下新的以后：/update/progress 返回的 version 是新版本 9.9.2"] = (
            panel_app.app.test_client().get("/update/progress").get_json().get("version") == "9.9.2")
    app_settings.set_value("update_latest", None)

    with App("recheck-same") as app:
        clicked = latest_for(base, "/recheck-same-clicked.zip", package(GOOD_FILES), "9.9.1")
        fresh_same = latest_for(base, "/recheck-same-fresh.zip",
                                package({**GOOD_FILES, "Evo/Evo.exe": b"fresh exe"}), "9.9.1")
        Handler.files["/latest-recheck-same.json"] = json.dumps(fresh_same).encode("utf-8")
        Handler.requests.clear()
        app_settings.set_value("update_latest", clicked)
        with mock.patch.object(update_check, "LATEST_URLS", [base + "/latest-recheck-same.json"]):
            updater.start_download(clicked)
            state = wait_done(clicked)
        reqs = [path for path, _ in Handler.requests]
        out["重新查到的版本和点的一样：用刚查到的安装包信息下（不下上次那份）"] = (
            state["phase"] == "ready" and state["version"] == "9.9.1"
            and "/recheck-same-fresh.zip" in reqs and "/recheck-same-clicked.zip" not in reqs
            and (app.dir / "_update" / "9.9.1" / "Evo" / "Evo.exe").read_bytes() == b"fresh exe")
    app_settings.set_value("update_latest", None)

    with App("recheck-noinfo") as app:
        clicked = latest_for(base, "/recheck-noinfo-clicked.zip", package(GOOD_FILES), "9.9.1")
        newer = {"version": "9.9.2", "date": "", "page": "", "notes": [], "download": None}
        Handler.files["/latest-recheck-noinfo.json"] = json.dumps(newer).encode("utf-8")
        Handler.requests.clear()
        app_settings.set_value("update_latest", clicked)
        with mock.patch.object(update_check, "LATEST_URLS", [base + "/latest-recheck-noinfo.json"]):
            updater.start_download(clicked)
            state = wait_done(newer)
        out["重新查到的新版本没有国际渠道的安装包信息：报错停下，没下任何安装包"] = (
            state["phase"] == "failed" and "不能从国际渠道一键更新" in state["error"]
            and not any(path.endswith(".zip") for path, _ in Handler.requests)
            and not list((app.dir / "_update").glob("*.part")))
    app_settings.set_value("update_latest", None)

    with App("recheck-fail") as app:
        clicked = latest_for(base, "/recheck-9.9.1b.zip", package(GOOD_FILES), "9.9.1")
        Handler.requests.clear()
        with mock.patch.object(update_check, "LATEST_URLS", [base + "/no-latest.json"]):  # 404
            updater.start_download(clicked)
            state = wait_done(clicked)
        reqs = [path for path, _ in Handler.requests]
        out["重新查没查到（latest.json 404、Mirror酱 也不通）：照旧下点的那个版本，日志里写着没查到"] = (
            state["phase"] == "ready" and state["version"] == "9.9.1" and updater.staged("9.9.1")
            and "/recheck-9.9.1b.zip" in reqs
            and any("没查到最新版本" in m and "按上次查到的 9.9.1" in m for m in app.logs))

    with App("recheck-old") as app:
        Handler.files["/latest-recheck-old.json"] = json.dumps({"version": "0.7.1", "notes": []}).encode("utf-8")
        clicked = latest_for(base, "/recheck-9.9.1c.zip", package(GOOD_FILES), "9.9.1")
        Handler.requests.clear()
        with mock.patch.object(update_check, "LATEST_URLS", [base + "/latest-recheck-old.json"]):
            updater.start_download(clicked)
            state = wait_done(clicked)
        with updater._lock:
            no_job = not updater._job
        out["重新查到的最新版本不比现在装的新：什么也没下，任务清掉了，没有 .part"] = (
            state["phase"] == "available" and no_job
            and not list((app.dir / "_update").glob("*.part"))
            and not any(path == "/recheck-9.9.1c.zip" for path, _ in Handler.requests)
            and any("不比现在装的" in m for m in app.logs))
    app_settings.set_value("update_latest", None)

    client = panel_app.app.test_client()
    started, release = threading.Event(), threading.Event()

    def slow_check(*_args, **_kwargs):
        started.set()
        release.wait(10)
        return {"ok": False, "error": "测试：没查到", "checked_at": ""}

    with App("recheck-checking") as app, \
            mock.patch.object(panel_review_room, "PRIVATE_DISABLE_OFFICIAL_UPDATES", False):
        clicked = latest_for(base, "/recheck-9.9.1d.zip", package(GOOD_FILES), "9.9.1")
        other = latest_for(base, "/recheck-9.9.2d.zip", package(GOOD_FILES), "9.9.2")
        app_settings.set_value("update_latest", clicked)
        app_settings.set_value("update_auto", True)
        app_settings.set_value("update_dismissed", None)
        with mock.patch.object(update_check, "check", slow_check):
            updater.start_download(clicked)
            started.wait(5)
            app_settings.set_value("update_latest", other)  # 查的时候已经写入了另一个版本
            job = updater.state(update_check.known_newer())
            page = client.get("/").get_data(as_text=True)
            settings = client.get("/settings").get_data(as_text=True)
            out["查的这一步：任务还是 downloading、带 checking、total 是 0，版本对不上也照样返回它"] = (
                job is not None and job.get("phase") == "downloading" and job.get("checking") is True
                and job.get("total") == 0 and job.get("done") == 0
                and job.get("version") == "9.9.1" and update_check.known_newer()["version"] == "9.9.2")
            out['查的这一步：提示条和设置页都写着"正在查最新版本…"'] = (
                "正在查最新版本…" in page and "正在查最新版本…" in settings)
            out['查的这一步：提示条和设置页的 data-update-version 是任务现在的版本 9.9.1'] = (
                'data-update-poll="downloading" data-update-version="9.9.1"' in page
                and '<div class="update-status" data-update-poll="downloading" data-update-version="9.9.1">' in settings)
            updater.cancel_download()
            release.set()
            wait_done(clicked)

    started, release = threading.Event(), threading.Event()

    def slow_check_cancel(*_args, **_kwargs):
        started.set()
        release.wait(10)
        return {"ok": False, "error": "测试：没查到", "checked_at": ""}

    with App("recheck-cancel") as app:
        clicked = latest_for(base, "/recheck-9.9.1e.zip", package(GOOD_FILES), "9.9.1")
        Handler.requests.clear()
        with mock.patch.object(update_check, "check", slow_check_cancel):
            updater.start_download(clicked)
            started.wait(5)
            during = updater.state(clicked)
            updater.cancel_download()
            release.set()
            after = wait_done(clicked)
        out["查的这一步里点取消：查完就停，没有下载，回到立即更新"] = (
            during.get("phase") == "downloading" and during.get("checking") is True
            and after["phase"] == "available"
            and not any(path == "/recheck-9.9.1e.zip" for path, _ in Handler.requests)
            and any("下载取消了" in m for m in app.logs))
    for key in ("update_latest", "update_auto", "update_dismissed"):
        app_settings.set_value(key, None)
    return out


def switch_checks(base):
    """正在下旧版本时又点了更新的版本：停掉旧的、改下新的；新旧两个下载线程不能互相影响。"""
    out = {}
    Handler.slow.add("/switch-9.9.6.zip")
    old = latest_for(base, "/switch-9.9.6.zip",
                     package({**GOOD_FILES, "Evo/big.bin": os.urandom(2 * 2**20)}, stored=True), "9.9.6")
    new = latest_for(base, "/switch-9.9.7.zip", package({**GOOD_FILES, "Evo/Evo.exe": b"newest exe"}), "9.9.7")
    with App("switch") as app:
        Handler.requests.clear()
        updater.start_download(old)
        end = time.monotonic() + 10
        while updater.state(old).get("done", 0) == 0 and time.monotonic() < end:
            time.sleep(0.02)
        old_thread = next((t for t in threading.enumerate() if t.name.startswith("update-download-9.9.6")), None)
        updater.start_download(new)
        state = wait_done(new)
        if old_thread is not None:
            old_thread.join(15)  # 等旧线程真的收尾，再判断它有没有改掉新任务的状态
        after = updater.state(new)
        with updater._lock:
            no_job = not updater._job
        out["正在下旧版本时点了更新的版本：停掉旧的、改下新的，新的下好了"] = (
            state["phase"] == "ready" and state["version"] == "9.9.7"
            and updater.staged("9.9.7") and not updater.staged("9.9.6"))
        out["改下新的以后：两个版本的 .part 都没留下"] = not list((app.dir / "_update").glob("*.part"))
        out["旧线程收尾以后：任务和面板还是新版本的（没被旧的覆盖）"] = (
            old_thread is not None and not old_thread.is_alive()
            and after.get("phase") == "ready" and after.get("version") == "9.9.7" and no_job)

    Handler.slow.add("/switch-same-9.9.6.zip")
    same = latest_for(base, "/switch-same-9.9.6.zip",
                      package({**GOOD_FILES, "Evo/big.bin": os.urandom(2 * 2**20)}, stored=True), "9.9.6")
    with App("switch-same"):
        Handler.requests.clear()
        updater.start_download(same)
        end = time.monotonic() + 10
        while updater.state(same).get("done", 0) == 0 and time.monotonic() < end:
            time.sleep(0.02)
        before = sum(1 for path, _ in Handler.requests if path == "/switch-same-9.9.6.zip")
        updater.start_download(same)
        time.sleep(0.2)
        after = sum(1 for path, _ in Handler.requests if path == "/switch-same-9.9.6.zip")
        out["正在下同一个版本时再点一次：不重新开始（服务器没收到第二次请求）"] = before >= 1 and after == before
        updater.cancel_download()
        wait_done(same)

    real_extract = updater.extract
    entered, release = threading.Event(), threading.Event()

    def slow_extract(zip_path, target, version):
        if version == "9.9.6":
            entered.set()
            release.wait(10)
        return real_extract(zip_path, target, version)

    old = latest_for(base, "/switch-extract-9.9.6.zip", package(GOOD_FILES), "9.9.6")
    new = latest_for(base, "/switch-extract-9.9.7.zip", package({**GOOD_FILES, "Evo/Evo.exe": b"newest exe"}), "9.9.7")
    with App("switch-extract") as app, mock.patch.object(updater, "extract", slow_extract):
        updater.start_download(old)
        entered.wait(5)
        old_thread = next((t for t in threading.enumerate() if t.name.startswith("update-download-9.9.6")), None)
        updater.start_download(new)
        state = wait_done(new)
        release.set()
        if old_thread is not None:
            old_thread.join(15)
        after = updater.state(new)
        with updater._lock:
            no_job = not updater._job
        out["旧任务正在解压时点了新的：新的照常下好，旧的后台做完也不覆盖新的状态"] = (
            state["phase"] == "ready" and updater.staged("9.9.7")
            and after.get("phase") == "ready" and after.get("version") == "9.9.7"
            and old_thread is not None and not old_thread.is_alive() and no_job)
    return out


def zombie_process_checks():
    """game_detect.processes：Windows 快照里残留的 0 线程僵尸进程（已退出但句柄未释）不算在运行。"""
    out = {}

    def run_with(entries):
        idx = {"i": 0}

        class FakeK32:
            def CreateToolhelp32Snapshot(self, _flags, _pid):
                idx["i"] = 0
                return 1234

            def _fill(self, _snap, ptr):
                if idx["i"] >= len(entries):
                    return 0
                pid, threads, name = entries[idx["i"]]
                idx["i"] += 1
                entry = ctypes.cast(ptr, ctypes.POINTER(game_detect.PROCESSENTRY32W)).contents
                entry.th32ProcessID = pid
                entry.cntThreads = threads
                entry.szExeFile = name
                return 1

            Process32FirstW = _fill
            Process32NextW = _fill

            def CloseHandle(self, _h):
                return 1

        with mock.patch.object(game_detect, "_kernel32", FakeK32()):
            return game_detect.processes(), game_detect.game_running()

    procs, running = run_with([(100, 12, "explorer.exe"), (4321, 0, "r5apex_dx12.exe")])
    out["残留的 0 线程 Apex 僵尸进程：不算在运行（不拦住更新）"] = (
        not running and procs == [(100, "explorer.exe")])
    procs2, running2 = run_with([(100, 12, "explorer.exe"), (4321, 48, "r5apex_dx12.exe")])
    out["正常运行的 Apex 进程（线程数 > 0）：正常识别为正在运行"] = (
        running2 and (4321, "r5apex_dx12.exe") in procs2)
    return out


def module_split_checks():
    """纯拆分边界契约：update_common 不导项目模块，download/install 不回导 updater，mirrorchyan 不回导 update_check。"""
    import ast
    import update_download
    import update_install

    code_dir = Path(__file__).resolve().parent.parent / "code"
    code_modules = {p.stem for p in code_dir.glob("*.py")}

    def imports_of(filename):
        tree = ast.parse((code_dir / filename).read_text(encoding="utf-8"), filename=filename)
        mods = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                mods.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                mods.add(node.module.split(".")[0])
        return mods

    common_proj = imports_of("update_common.py") & code_modules
    dl_imports = imports_of("update_download.py")
    inst_imports = imports_of("update_install.py")
    mirror_imports = imports_of("mirrorchyan.py")
    return {
        "拆分边界：update_common 零项目内依赖，download/install 不回导 updater，mirrorchyan 断开对 update_check 的循环导入": (
            not common_proj
            and "updater" not in dl_imports
            and "updater" not in inst_imports
            and "update_check" not in mirror_imports
            and updater.version_tuple is update_check.version_tuple
            and updater.UpdateError is update_download.UpdateError
            and updater.RestoreError is update_install.RestoreError
        ),
    }


def ipv4_fallback_download_checks():
    """真实入口 update_download.fetch：单线路双栈 dl.evotracker.cn 在 IPv6 握手 RST 后回退 IPv4 下完并过 SHA-256。"""
    def v6_loopback_ok():
        try:
            srv = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
        except OSError:
            return False
        try:
            srv.bind(("::1", 0))
            srv.listen(1)
            cli = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
            try:
                cli.settimeout(1.0)
                cli.connect(("::1", srv.getsockname()[1]))
                return True
            except OSError:
                return False
            finally:
                cli.close()
        except OSError:
            return False
        finally:
            srv.close()

    use_v4_mapped = not v6_loopback_ok()
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "dl.evotracker.cn")])
    now = datetime.datetime.now(datetime.timezone.utc)
    sans = [x509.DNSName("dl.evotracker.cn"), x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(x509.SubjectAlternativeName(sans), critical=False)
        .sign(key, hashes.SHA256())
    )
    cert_path = FOLDER / "dl-cert.pem"
    key_path = FOLDER / "dl-key.pem"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
                                           serialization.NoEncryption()))
    sni_seen = []
    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_ctx.load_cert_chain(str(cert_path), str(key_path))
    server_ctx.sni_callback = lambda _sock, sni, _ctx: sni_seen.append(sni) and None
    client_ctx = ssl.create_default_context(cafile=str(cert_path))

    v6_sock = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
    if use_v4_mapped:
        v6_sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        v6_sock.bind(("::", 0))
        v6_ip = "::ffff:127.0.0.1"
    else:
        v6_sock.bind(("::1", 0))
        v6_ip = "::1"
    v6_sock.listen(16)
    v6_port = v6_sock.getsockname()[1]
    v6_hits = [0]

    def v6_loop():
        while True:
            try:
                conn, _ = v6_sock.accept()
            except OSError:
                return
            v6_hits[0] += 1
            try:
                conn.settimeout(1.0)
                conn.recv(4096)
            except OSError:
                pass
            try:
                conn.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            except OSError:
                pass
            conn.close()

    threading.Thread(target=v6_loop, daemon=True).start()

    pkg_data = package({**GOOD_FILES, "Evo/payload.bin": os.urandom(512 * 1024)}, stored=True)
    expected_sha = hashlib.sha256(pkg_data).hexdigest()
    Handler.files["/Evo-9.9.9-ipv4.zip"] = pkg_data
    tls_server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    tls_server.socket = server_ctx.wrap_socket(tls_server.socket, server_side=True)
    v4_port = tls_server.server_address[1]
    threading.Thread(target=tls_server.serve_forever, daemon=True).start()

    real_socket_cls = socket.socket
    real_getaddrinfo = socket.getaddrinfo
    real_wrap_socket = ssl.SSLContext.wrap_socket
    real_no_proxy = os.environ.get("no_proxy")

    def fake_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
        if host != "dl.evotracker.cn":
            return real_getaddrinfo(host, port, family, type, proto, flags)
        entries = []
        if family in (0, socket.AF_INET6):
            entries.append((socket.AF_INET6, socket.SOCK_STREAM, 0, "", (v6_ip, v6_port, 0, 0)))
        if family in (0, socket.AF_INET):
            entries.append((socket.AF_INET, socket.SOCK_STREAM, 0, "", ("127.0.0.1", v4_port)))
        if not entries:
            raise socket.gaierror(11001, "getaddrinfo failed")
        return entries

    def dual_v6_socket(family=-1, type=-1, proto=-1, fileno=None):
        sock = real_socket_cls(family, type, proto, fileno)
        if fileno is None and family == socket.AF_INET6:
            sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        return sock

    def test_wrap_socket(ctx, sock, server_side=False, do_handshake_on_connect=True,
                         suppress_ragged_eofs=True, server_hostname=None, session=None):
        if not server_side and ctx is not client_ctx and server_hostname == "dl.evotracker.cn":
            ctx = client_ctx
        return real_wrap_socket(ctx, sock, server_side=server_side,
                                do_handshake_on_connect=do_handshake_on_connect,
                                suppress_ragged_eofs=suppress_ragged_eofs,
                                server_hostname=server_hostname, session=session)

    part_path = FOLDER / "dl-ipv4-fallback.zip.part"
    logs, mirrors_seen = [], []
    ok = False
    try:
        if use_v4_mapped:
            socket.socket = dual_v6_socket
        socket.getaddrinfo = fake_getaddrinfo
        ssl.SSLContext.wrap_socket = test_wrap_socket
        os.environ["no_proxy"] = "127.0.0.1,localhost,dl.evotracker.cn"
        if hasattr(net_route, "_ipv4_prefer"):
            net_route._ipv4_prefer.clear()
        with open(part_path, "wb") as f:
            part = update_download.Part(f, len(pkg_data), threading.Event(), lambda _done: None)
            try:
                update_download.fetch(
                    [f"https://dl.evotracker.cn:{v4_port}/Evo-9.9.9-ipv4.zip"],
                    part,
                    app_version="0.8.5",
                    log=logs.append,
                    on_mirror=mirrors_seen.append,
                    retry_pause=0.05,
                )
            except OSError:
                pass
            ok = (
                part.done == len(pkg_data)
                and part.digest.hexdigest() == expected_sha
                and v6_hits[0] == 1
                and sni_seen == ["dl.evotracker.cn"]
                and mirrors_seen == [False]
                and "dl.evotracker.cn" in getattr(net_route, "_ipv4_prefer", {})
            )
    finally:
        socket.socket = real_socket_cls
        socket.getaddrinfo = real_getaddrinfo
        ssl.SSLContext.wrap_socket = real_wrap_socket
        if real_no_proxy is None:
            os.environ.pop("no_proxy", None)
        else:
            os.environ["no_proxy"] = real_no_proxy
        if hasattr(net_route, "_ipv4_prefer"):
            net_route._ipv4_prefer.clear()
        v6_sock.close()
        tls_server.shutdown()
        tls_server.server_close()
        Handler.files.pop("/Evo-9.9.9-ipv4.zip", None)
        part_path.unlink(missing_ok=True)
    return {"单线路双栈 dl.evotracker.cn：IPv6 握手 RST 后回退 IPv4 下完并通过 SHA-256 校验": ok}


def redirect_checks():
    """真实入口重定向白名单契约：fetch_latest / pull / fetch / mirror_get 拦截越权跳转，合法跳转正常完成。"""
    payload = b"0123456789abcdef01234567"
    payload_sha = hashlib.sha256(payload).hexdigest()
    good_latest = json.dumps({"version": "9.9.8", "date": "2026-12-23", "notes": ["ok"], "download": None}).encode("utf-8")
    evil_latest = json.dumps({"version": "9.9.9", "date": "2026-12-23", "notes": ["evil"], "download": None}).encode("utf-8")
    origin_hits, sink_hits = [], []

    class SinkHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            sink_hits.append((self.path, self.headers.get("Range")))
            body = evil_latest if self.path.endswith(".json") else payload
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    sink_server = http.server.ThreadingHTTPServer(("127.0.0.2", 0), SinkHandler)
    sink_port = sink_server.server_address[1]
    threading.Thread(target=sink_server.serve_forever, daemon=True).start()

    class OriginHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            origin_hits.append(self.path)
            if self.path == "/latest-evil.json":
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.2:{sink_port}/latest.json")
                self.end_headers()
                return
            if self.path == "/latest-rel.json":
                self.send_response(302)
                self.send_header("Location", "/latest-target.json")
                self.end_headers()
                return
            if self.path == "/latest-target.json":
                self.send_response(200)
                self.send_header("Content-Length", str(len(good_latest)))
                self.end_headers()
                self.wfile.write(good_latest)
                return
            if self.path == "/pkg-evil.zip":
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.2:{sink_port}/pkg.zip")
                self.end_headers()
                return
            if self.path == "/pkg-ok.zip":
                self.send_response(302)
                self.send_header("Location", "/pkg-real.zip")
                self.end_headers()
                return
            if self.path == "/pkg-real.zip":
                self.send_response(200)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
            self.send_error(404)

        def log_message(self, *_args):
            pass

    origin_server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), OriginHandler)
    origin_base = f"http://127.0.0.1:{origin_server.server_address[1]}"
    threading.Thread(target=origin_server.serve_forever, daemon=True).start()

    real_no_proxy = os.environ.get("no_proxy")
    part_path = FOLDER / "redirect-check.zip.part"
    try:
        os.environ["no_proxy"] = "127.0.0.1,127.0.0.2,localhost"

        # 1. update_check.fetch_latest：越权 302 被拦截，同域相对跳转正常，正式模式校验 HK 与 HTTPS 规则
        sink_hits.clear()
        fetch_blocked = False
        with mock.patch.object(update_check, "TEST_HOST", "127.0.0.1"), \
                mock.patch.object(update_check, "LATEST_URLS", [f"{origin_base}/latest-evil.json"]):
            try:
                update_check.fetch_latest(timeout=5)
            except update_check.UpdateError as e:
                fetch_blocked = isinstance(e.__cause__, net_route.RedirectBlocked)
        fetch_sink_zero = not sink_hits

        with mock.patch.object(update_check, "TEST_HOST", "127.0.0.1"), \
                mock.patch.object(update_check, "LATEST_URLS", [f"{origin_base}/latest-rel.json"]):
            rel_ok = update_check.fetch_latest(timeout=5)["version"] == "9.9.8"

        safe_fn = getattr(update_check, "safe_redirect", None)
        with mock.patch.object(update_check, "TEST_HOST", None):
            cos_host = next(iter(update_check.MIRROR_HOSTS), None)
            prod_rules_ok = callable(safe_fn) and (
                safe_fn("https://dl.evotracker.cn/latest.json")
                and (cos_host is None or safe_fn(f"https://{cos_host}/Evo.zip"))
                and safe_fn("https://dl.cnevo.cn/latest.json", allow_hk=True)
                and not safe_fn("https://dl.cnevo.cn/latest.json", allow_hk=False)
                and not safe_fn("http://dl.evotracker.cn/latest.json")
                and not safe_fn("https://dl.evotracker.cn:8443/latest.json")
                and not safe_fn("https://user:pass@dl.evotracker.cn/latest.json")
                and not safe_fn("https://evil.example.com/latest.json")
            )

        # 2. update_download.pull / fetch / mirror_get：越权 302 抛 RedirectBlocked 且不重试，合法跳转可下完
        sink_hits.clear()
        pull_blocked = False
        with mock.patch.object(update_check, "TEST_HOST", "127.0.0.1"):
            with open(part_path, "wb") as f:
                part = update_download.Part(f, len(payload), threading.Event(), lambda _done: None)
                line = {"url": f"{origin_base}/pkg-evil.zip", "host": "127.0.0.1", "main": True, "turns": 0, "speed": None}
                try:
                    update_download.pull(line, part, lambda: False, app_version="0.8.5", log=lambda _m: None)
                except net_route.RedirectBlocked:
                    pull_blocked = True

            origin_hits.clear()
            fetch_no_retry = False
            with open(part_path, "wb") as f:
                part = update_download.Part(f, len(payload), threading.Event(), lambda _done: None)
                try:
                    update_download.fetch(
                        [f"{origin_base}/pkg-evil.zip"],
                        part,
                        app_version="0.8.5",
                        log=lambda _m: None,
                        on_mirror=lambda _m: None,
                        retry_pause=0.01,
                    )
                except net_route.RedirectBlocked:
                    fetch_no_retry = origin_hits == ["/pkg-evil.zip"]

            with open(part_path, "wb") as f:
                part = update_download.Part(f, len(payload), threading.Event(), lambda _done: None)
                line = {"url": f"{origin_base}/pkg-ok.zip", "host": "127.0.0.1", "main": True, "turns": 0, "speed": None}
                update_download.pull(line, part, lambda: False, app_version="0.8.5", log=lambda _m: None)
                pull_ok = part.done == len(payload) and part.digest.hexdigest() == payload_sha

        class _FakeTask:
            cancel = threading.Event()

        mirror_blocked = False
        mirror_ok = False
        with mock.patch.object(update_check, "TEST_HOST", None), \
                mock.patch.object(mirrorchyan, "TEST_HOST", "127.0.0.1"):
            bad_pkg = {"url": f"{origin_base}/pkg-evil.zip", "sha256": payload_sha, "size": len(payload), "update_type": "full"}
            try:
                update_download.mirror_get(
                    FOLDER, bad_pkg, part_path, "9.9.8", _FakeTask(),
                    app_version="0.8.5", log=lambda _m: None, set_job=lambda *_a, **_kw: None, retry_pause=0.01,
                )
            except net_route.RedirectBlocked:
                mirror_blocked = True

            ok_pkg = {"url": f"{origin_base}/pkg-ok.zip", "sha256": payload_sha, "size": len(payload), "update_type": "full"}
            update_download.mirror_get(
                FOLDER, ok_pkg, part_path, "9.9.8", _FakeTask(),
                app_version="0.8.5", log=lambda _m: None, set_job=lambda *_a, **_kw: None, retry_pause=0.01,
            )
            mirror_ok = part_path.read_bytes() == payload

        dl_sink_zero = not sink_hits
        mirror_fn = getattr(update_download, "safe_mirror_redirect", None)
        with mock.patch.object(mirrorchyan, "TEST_HOST", None):
            mirror_prod_ok = callable(mirror_fn) and (
                mirror_fn("https://cdn.example.com/Evo-9.9.8.zip")
                and not mirror_fn("http://cdn.example.com/Evo-9.9.8.zip")
                and not mirror_fn("https://cdn.example.com:8443/Evo-9.9.8.zip")
                and not mirror_fn("https://u:p@cdn.example.com/Evo-9.9.8.zip")
                and not mirror_fn("https://localhost/Evo-9.9.8.zip")
                and not mirror_fn("https://127.0.0.1/Evo-9.9.8.zip")
                and not mirror_fn("https://10.0.0.1/Evo-9.9.8.zip")
                and not mirror_fn("https://169.254.169.254/latest/meta-data/")
                and not mirror_fn("https://[::1]/Evo-9.9.8.zip")
                and not mirror_fn("https://[fe80::1]/Evo-9.9.8.zip")
            )
    finally:
        if real_no_proxy is None:
            os.environ.pop("no_proxy", None)
        else:
            os.environ["no_proxy"] = real_no_proxy
        origin_server.shutdown()
        origin_server.server_close()
        sink_server.shutdown()
        sink_server.server_close()
        part_path.unlink(missing_ok=True)

    return {
        "检查更新重定向白名单：fetch_latest 拦截越权 302 且未授权端 0 请求，同域相对跳转与香港回退放行": (
            fetch_blocked and fetch_sink_zero and rel_ok and prod_rules_ok
        ),
        "下载路径重定向白名单：pull/fetch/mirror_get 拦截越权 302 且不重试、未授权端 0 请求，合法跳转正常完成": (
            pull_blocked and fetch_no_retry and pull_ok and mirror_blocked and mirror_ok and dl_sink_zero and mirror_prod_ok
        ),
    }


def main():
    print("一键更新：下载、核对、安装、恢复、面板")
    server, base = start_server()
    try:
        checks = module_split_checks()
        checks.update(download_info_checks())
        checks.update(version_checks())
        checks.update(latest_checks(base))
        checks.update(redirect_checks())
        checks.update(download_checks(base))
        checks.update(locked_checks(base))
        checks.update(start_guard_checks(base))
        checks.update(recheck_checks(base))
        checks.update(switch_checks(base))
        checks.update(mirror_checks(base))
        checks.update(patch_checks(base))
        checks.update(ipv4_fallback_download_checks())
        checks.update(replace_checks())
        checks.update(after_checks())
        checks.update(panel_checks(base))
        checks.update(zombie_process_checks())
    finally:
        server.shutdown()
    return report(checks)


if __name__ == "__main__":
    raise SystemExit(0 if main() is not False else 1)
