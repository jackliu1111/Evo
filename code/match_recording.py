"""录像接进记录程序（live_collect）：看设置开没开，一局开始开录，记事件，一局结束在后台拼成 MP4（见 docs/录像.md）。

记录程序每截一张调用一次 update(画面, in_match, 时刻)，停止记录时调用 close()。
设置（settings.json）的 recording_enabled 默认关：只在可能是新的一局开始时看一眼，关着时什么都不做，记录程序和以前一样。
- 开始：看到开局画面，或第一次看到自己的界面（Evo 中途才打开、开局画面没认出来的也录上；靶场没有开局画面，也先录着）。
  设置页"从哪里开始录"（recorder.start_point，2026-12-01 用户要的）：跳伞时（默认）看到开局画面不开录、记下时刻，认出左下角
  你的传奇才开录（不录选传奇那一段）；开局画面以后 drop_fallback_seconds 秒（2 分钟）还没认出来就照样开录，日志里说一句；
  选传奇时就是以前那样，看到开局画面就开录
- 靶场不留（2026-11-30 用户定的，玩家反馈"不要录靶场"）：这一段既没看到开局画面、也没看到结算画面（和战绩一样的规则，
  见 in_match._hand_over）就当作靶场，录完不拼 MP4、直接删掉（用 OBS 录的连 OBS 那边的文件一起删）。
  靶场里直接排进了一局（没回大厅，看到开局画面）：靶场那段到此为止（删掉），这一局重新开录
- 事件（.json 的 events，时刻是 MP4 里的位置）：倒地 knocked、被扶起 revived、成盒 dead、被复活 respawned、冠军 champion
  看的是 InMatchWatcher 记下的状态（in_match.py）；击倒对手 knock 看画面中间那一行的"击倒"（hud.knock，只比外观，
  录像开着时才看）：rearm_seconds 没看到才算下一次，还在显示时左右挪了 moved 以上（换了名字）也算。"击倒"左边有
  "助攻，"的是助攻击倒 assist_knock（hud.knock_assist；2026-11-21 分开标，以前都算成击倒）。
  成盒（死亡）以后不再看：观战时中间那一行是被观战的人打的（队友，或全队被淘汰后的杀手），见 should_watch_knock；
  被复活以后恢复
- 右上角每变一次记一个时刻（.json 的 hud_changes）
- 击杀 kill、助攻 assist（.json 里还带 kills / assists = 这一下之后的数、count = 一下多了几个；助攻 2026-11-20 加的）：
  和 Evo 一贯的"对局中只存、赛后才读"一样。对局中右上角击杀 / 助攻那一行里击杀数、助攻数那两格（hud.kp_cells：先找骷髅、
  握手图标）有一格变了，存下这一行（hud.kp_snip）和时刻（只比外观）；回到大厅后每截一张读几块（hud.read_kp，用识别引擎），
  比前一块大就是一次（count_events：读错的不标），写进那一局的 .json。不解码录像，时刻精确到截图的间隔（0.3 秒）。
  大厅里每截一张读 read_seconds 秒（至少一块），一局读完接着读下一局。停止记录时（游戏关了）不让 Windows 降频、
  最多读 close_seconds 秒，还没读完的几局存到数据文件夹的 recording_pending 里，下次记录时回到大厅接着读、接着剪高光
  （2026-12-01 反馈版 #35、#43：一局打完不回大厅、直接排下一局的玩家，以前每张大厅截图只读 2 块，读不完的越攒越多；
  关游戏时要一口气读完，托盘等 100 秒就强制结束记录程序，最后几局的高光没剪、整局留着）
- 停：这一局结束（结算画面、回到大厅、停止记录）以后再录 tail_seconds 秒，拼 MP4 在后台线程里做，不耽误读结算画面
- 录制模式"只录高光"（highlights.py，2026-11-21）：照样录整局；击杀、助攻读完（没有要读的就是 MP4 拼好）以后在后台
  切出高光、删掉整局（一个勾了的事件都没有也删，2026-12-01 用户改的；切不成：整局留着）。和画质一样，每局开录时读设置
- 录哪些模式（设置页的三个勾：排位 / 匹配 / 外卡，recorder.wanted_modes；2026-12-04 网友 PR #39 加的，比如只录排位；
  没设过 = 全录）。这一局是什么模式看 _match_mode：开局横幅读到的（PostMatch.info，live_collect 给的 mode）、右上角的
  外卡圆标。认不出模式的（横幅没读出来、混战等横幅上不是这三种的、Evo 中途才打开没看到横幅）照常录
  （2026-12-05 维护者定的：读不出来的正常录）。开录时已经知道是没勾的模式就不开录；
  录的途中才认出来（选传奇时开录：开录那一张横幅还没读；中途打开的看到外卡圆标）就停下、删掉录了的这一段。
  认出是勾了的模式以后就不再看（免得下一局的横幅算到这一局头上）。和画质一样，每局开录时读设置
- 设置里录不了（找不到 ffmpeg、没有硬件编码器、抓不到画面）：日志里说一次，每局开始时再试
- 录制策略"OBS"（obs_control.py，2026-11-29）：用玩家自己的 OBS 录（obs_control.ObsRecording，用法和内置 OBS 的
  一样，事件照样记）。记录程序一开始（看到 Apex 启动）OBS 没开着就帮玩家打开（缩在托盘里），开局时就准备好了
- 录制策略"Evo"用 Evo 带的精简 OBS 录（obs_engine.py，2026-11-30 用户定的；以前 Evo 自己用 ffmpeg 抓画面、编码）：
  obs_engine.EmbeddedRecording，用法一样。第一次认出大厅时（或开始记录 WARM_UP_SECONDS 秒后）在后台先探一遍这台电脑的
  OBS 能用哪些编码器（不在 Apex 刚启动、显卡正忙时探；探的结果靠不住时开录时再探，见 obs_engine.unsure）；
  第一次开录前在后台把上次 Evo 崩了时 OBS 录到一半的文件转成 MP4（obs_engine.recover_leftovers）
"""

import inspect
import json
import os
import threading
import time
from pathlib import Path

import numpy as np

import app_settings
import game_detect
import highlights
import modes
import obs_control
import obs_engine
import process_info
import recorder
from hud import Snip
from in_match import END_SCREENS, STATE_ALIVE, STATE_DEAD, STATE_KNOCKED
from layout import Mapping
from paths import DATA_DIR

SETTING = "recording_enabled"
DEFAULT_LIMIT_GB = 30
PENDING_DIR = "recording_pending"  # 数据文件夹里：停止记录时还没读完击杀的几局（下次记录时接着读，见 _save_pending）
CLOSE_SECONDS = 30  # 停止记录时最多读多久（config 的 kills.close_seconds；托盘等记录程序 100 秒就强制结束它）
POLL_SECONDS = 1.0  # 多久看一次 ffmpeg 还在不在录
# 内置 OBS 在后台先探编码器：第一次认出大厅时探，开始记录这么久还没认出大厅也探。以前一开始记录（看到 Apex 启动）就探：
# 那几秒显卡正忙，N 卡插件的检测程序（只等 2.5 秒）会超时（2026-12-02 反馈版 #71，见 obs_engine.UNSURE_NVENC）
WARM_UP_SECONDS = 60
MIN_REVIVE_SECONDS = 3.2  # 倒地后不足此秒数即回存活按误判撤回 低于普通 5 秒与支援位 3.75 秒及直布罗陀护盾内 3.33 秒扶起下限
BANNER = object()  # 在开局画面试过开录、还不知道是哪一局（见 _new_match）
TRANSITIONS = {  # (之前的状态, 现在的状态) → 事件
    (STATE_ALIVE, STATE_KNOCKED): "knocked",
    (STATE_KNOCKED, STATE_ALIVE): "revived",
    (STATE_ALIVE, STATE_DEAD): "dead",
    (STATE_KNOCKED, STATE_DEAD): "dead",
    (STATE_DEAD, STATE_ALIVE): "respawned",
    (STATE_DEAD, STATE_KNOCKED): "respawned",
}


def options_from(settings, rules=None):
    """设置 → recorder.Options（没设过的、配置里已经没有的那一档用默认，见 recorder.options_from）。"""
    return recorder.options_from(settings, rules)


def should_watch_knock(state):
    """还看不看中间那一行的"击倒"（state：InMatchWatcher 的状态）。

    存活、倒地时看（那是自己击倒的对手）。成盒以后不看：成盒是认出顶部"观战"标签那一张，从这一张起画面就是观战，
    中间那一行是被观战的人打的（队友；全队被淘汰后是杀手），记下来就成了自己的击倒（2026-12-02、12-06 的真实录像：
    成盒以后中间那一行还在报"击倒"，4 个录像 5 次；11-10 本机录像：全队被淘汰、观战杀手的第一张就挂着杀手的"击倒"）。
    自己的击倒一定先出现在自己的界面上（那时还是存活 / 倒地），所以成盒那一刻起不看不会漏。被复活以后恢复看。"""
    return state != STATE_DEAD


COUNTERS = {"kills": ("kill", "击杀"), "assists": ("assist", "助攻")}  # 右上角的哪一项 → (事件, 显示名)


def count_events(values, max_jump=5):
    """[(时刻, 击杀数或助攻数或 None)]（按时间排好）→ [(时刻, 这一下之后的数, 多了几个)]。这两个数只会变多：
    读不出的跳过；比前一个大才算一次；一下子多出 max_jump 以上、或者紧接着的下一块读到的比它小，当作这一块读错了，
    不标（原则 4：宁可少标，不标错）。"""
    known = [(t, k) for t, k in values if k is not None]
    out, prev = [], 0
    for i, (t, k) in enumerate(known):
        if k <= prev or k - prev > max_jump:
            continue
        if i + 1 < len(known) and known[i + 1][1] < k:
            continue
        out.append((t, k, k - prev))
        prev = k
    return out


kill_events = count_events  # 以前的名字


def add_events(video, events, log=None):
    """往录像旁边的 .json 里加事件（时刻是从开始录算起的秒数，换成 MP4 里的位置），按时间排好。成功返回 True。

    写不进去（.json 被谁占着、盘满、权限）返回 False、日志里说一行（log 不给就只返回 False）：以前 write_sidecar
    抛的 PermissionError 没人接，记录程序整个停下、60 秒后才重启（2026-12-06 维护者反映的）。"""
    sidecar = Path(video).with_suffix(".json")
    try:
        meta = json.loads(sidecar.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    first = meta.get("first_frame") or 0
    added = [{**e, "t": round(e["t"] - first, 3)} for e in events]
    if (meta.get("obs") or {}).get("stopped_early") and meta.get("duration"):  # OBS 中途被停了：文件只到那一刻，后面的不要
        added = [e for e in added if e["t"] <= meta["duration"]]
        if not added:
            return False
    meta["events"] = sorted(meta.get("events", []) + added, key=lambda e: e["t"])
    try:
        recorder.write_sidecar(video, meta)  # 设成隐藏（#12）；已经隐藏的照样写得进
    except OSError as e:  # 重试几次还是换不过去（见 recorder._replace）：这一局少标几件事，不带走记录程序
        if log is not None:
            log(f"录像：往 .json 里加事件写不进去（{e!r}），这一局少标几件事，接着记录")
        return False
    return True


def snip_state(snip):
    """一块 hud.Snip（存下的击杀那一行）存到硬盘上要记的（图另外存，见 MatchRecorder._save_pending）；不是 Snip 的返回 None。
    换算（layout.Mapping）存的是算好的几个数：读的时候不再按当时游戏的画面比例重算。"""
    if not isinstance(snip, Snip):
        return None
    return {"box": [float(v) for v in snip.box], "base": [float(v) for v in snip.base], "x0": int(snip.x0),
            "y0": int(snip.y0), "map": {k: float(v) for k, v in vars(snip.map).items()}}


def snip_from(state, img):
    """snip_state 记的 + 图 → 和原来一样能读的 hud.Snip。"""
    mapping = Mapping.__new__(Mapping)
    mapping.__dict__.update(state["map"])
    snip = Snip.__new__(Snip)
    snip.map, snip.sx, snip.box, snip.base = mapping, mapping.sx, state["box"], state["base"]
    snip.x0, snip.y0, snip.img = state["x0"], state["y0"], img
    snip._thumb = None  # 不走 __init__，缓存的缩略图也要补上，不然调 thumb() 会报错
    return snip


def apex_pid():
    for pid, name in game_detect.processes():
        if name in game_detect.GAME_PROCESSES:
            return pid
    return None


def _rec_now(rec):
    clock = getattr(rec, "clock", None)
    return clock() if callable(clock) else time.time()


def _start_recording(rec, pid, cancel):
    try:
        params = inspect.signature(rec.start).parameters
    except (TypeError, ValueError):
        params = {}
    if "cancel" in params or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return rec.start(pid, cancel=cancel)
    return rec.start(pid)


_RECORDING_SAVED_LISTENERS = []


def register_recording_saved_listener(callback):
    """注册整局录像拼装完成后的只读通知回调（供复盘房自动剪辑等扩展使用）。"""
    if callable(callback) and callback not in _RECORDING_SAVED_LISTENERS:
        _RECORDING_SAVED_LISTENERS.append(callback)


def _notify_recording_saved(path, log):
    for cb in list(_RECORDING_SAVED_LISTENERS):
        try:
            cb(path)
        except Exception as exc:  # noqa: BLE001 扩展回调异常不得阻断录像主流程
            log(f"录像：扩展回调执行失败（{exc}）")


class MatchRecorder:
    """settings()：读设置（字典）；clock：time.monotonic（测试换）；
    obs_factory：录制策略是 OBS 时建 obs_control.ObsRecording；obs：找 OBS、看开没开、打开它（obs_control，测试换成假的）；
    factory：录制策略"Evo"时建的（内置 OBS 录：obs_engine.EmbeddedRecording）；engine：探编码器、收拾上次没录完的（obs_engine）；
    mode()：开局横幅读到的这一局的模式（PostMatch.info 的 mode，没读到是 None；不给 = 不知道，见 _match_mode）；
    place()：这一局的名次（1 = 吃鸡，PostMatch.place，没读到是 None），拼 MP4 时写进 .json 的 match.place，
    按条件删整局之前和 champion 事件互相核对（highlights.keep_verdict）。"""

    def __init__(self, log, settings=app_settings.load, data_dir=DATA_DIR, factory=obs_engine.EmbeddedRecording,
                 clock=time.monotonic, find_pid=apex_pid, obs_factory=obs_control.ObsRecording, obs=obs_control,
                 engine=obs_engine, mode=None, account=None, place=None):
        self.log, self.settings, self.data_dir = log, settings, Path(data_dir)
        self.factory, self.clock, self.find_pid = factory, clock, find_pid
        self.obs_factory, self.obs = obs_factory, obs
        self.engine = engine
        self.mode = mode
        self.account = account
        self.place = place
        self.match_account = None
        self.match_place = None
        self.rec = None
        self.rules = None
        self.covered = None  # 已经录过（或正在录）的那一局：InMatchWatcher.started，或开局画面的 "start"
        self.state = None
        self.top = None  # 右上角最近一块（看它变没变）
        self.stop_at = None  # 这一局结束了：到这个时刻停
        self.next_poll = 0.0
        self.said = set()  # 日志里已经说过的"录不了"的原因（每种说一次）
        self.workers = []  # 后台拼 MP4 的线程
        self._lock = threading.Lock()
        self._starting = None  # 后台开录状态字典 仅在 _lock 下读写
        self.knock_event = None
        self.knocked_event = None  # 最近一次待核实的自己倒地事件 供短时误判撤回用
        self.knocked_at = None  # 最近一次自己倒地的时钟时刻
        self._poll_inflight = False
        self._poll_worker = None
        self.legend_name = None
        self.recovered = False  # 上次没拼完的已经拼过了（每次记录只做一次）
        self.kp_snips, self.kp_last = [], {}  # 这一局击杀 / 助攻那一行变了的时候存下的 (时刻, 小块)；{项: 上一块存下时那一格的白字}
        self.pending = []  # 录完了、还没读击杀数的几局（回到大厅后读，见 _read_kills；上次没读完的先读，见 _load_pending）
        self.hud = None  # 读击杀数用（InMatchWatcher 的 hud，停止记录时还要用）
        self.keep_only = None  # 这一局的录制模式是"只录高光"时：勾了哪些事件、前后几秒（highlights.choices）
        self.keep_rules = None  # 整局录像开启了按条件保留时：规则字典（highlights.keep_rules），否则 None
        self.genuine = False  # 正在录的这一段看到过开局画面或结算画面（是正式的一局）；都没看到的多半是靶场，录完不留
        self.banner_at = None  # 录制起点是"跳伞时"：这一局看到开局画面的时刻（等认出左下角再开录，到时候没认出就兜底开录）
        self.fallback = False  # 这一次开录是兜底的（开局画面以后很久没认出左下角）
        self.warm_at = None  # 内置 OBS：到这个时刻（或第一次认出大厅）在后台先探编码器（_warm_up）；None = 不用探了
        self.check_gpu = False  # 内置 OBS：在后台探编码器时顺便看它用的显卡对不对（录整个屏幕、几块显卡能选，_look_at_gpus）
        self.wanted = set(modes.MODES)  # 这一局开录时设置里勾了哪些模式（recorder.wanted_modes）
        self.mode_ok = False  # 正在录的这一局已经认出是勾了的模式（不再看模式）
        self.mode_said = False  # 这一局"没勾这种模式、不录"已经在日志里说过了（看到新的开局画面、回到大厅时清掉）
        self._load_pending()
        settings = self.settings()
        if settings.get(SETTING, False) and obs_control.strategy(settings) == "obs":
            self._ensure_obs(settings)  # 记录程序是看到 Apex 启动才开的：这时打开 OBS，开局时就准备好了
        elif settings.get(SETTING, False):  # 内置 OBS：先探编码器（约 1–6 秒），开局时就不用等；等到大厅再探（_warm_up）
            self.warm_at = self.clock() + WARM_UP_SECONDS
            # 查内置 OBS 用的显卡分三步、不堆在一起（obs_engine「内置 OBS 跑在哪块显卡上」）：现在只问 Windows（不开 OBS）
            whole = options_from(settings).source != "window" or recorder.window_capture_has_border()
            self.check_gpu = whole  # 看完显卡再定（只有一块显卡就不用看）；还没看完就到了大厅，照录不录整个屏幕
            threading.Thread(target=self._look_at_gpus, args=(whole,), name="内置 OBS 看显卡", daemon=True).start()

    # ---------- 记录程序调用的 ----------

    def update(self, screen, in_match, frame=None):
        """frame：这一张截图（认"击倒"用；不给就不认）。"""
        tick = self.clock()
        self.hud = in_match.hud
        self._warm_up(screen, tick)
        self._drain_start()
        if self.rec is not None:
            if screen == "match_start" and not self.genuine:  # 靶场里直接排进了一局：靶场那段收尾（不留），这一局重新开录
                self._finish()
            else:
                self.genuine = self.genuine or in_match.saw_start or screen in END_SCREENS
        if self.rec is not None and not self.mode_ok and self.stop_at is None:
            if self._check_mode(in_match) is False:  # 录的途中才认出是没勾的模式：停下、删掉
                return
        if self.rec is None:
            if screen == "lobby":
                self.mode_said = False
            if self.pending and screen == "lobby":  # 回到大厅：读上一局存下的击杀那一行（每截一张读一会儿）
                self._read_for(self.rules["kills"].get("read_seconds", 0.3))
            if self._new_match(screen, in_match):
                self._start(in_match, screen)
            return
        self._follow(screen, in_match, frame)
        # 中间那一行的"击倒"只在不是成盒观战的时候记（成盒以后那是被观战的人的，见 should_watch_knock）；
        # 成盒观战时也看一眼，只记住"那一行还在、在哪儿"：刚从成盒被复活时队友那一行要是还挂着，
        # 不能当成新的一次记下来（下一张就到存活了，见 _track_knock）
        if frame is not None and screen is None:
            hud = in_match.hud
            if should_watch_knock(in_match.state):
                x = hud.knock(frame)
                self._watch_knock(x, x is not None and hud.knock_assist(frame, x), hud.cfg.get("knock") or {}, tick)
            else:
                self._track_knock(hud.knock(frame), tick)
        if self.stop_at is not None and in_match.pending and in_match.active and screen is None:
            self.stop_at = None
        if self.stop_at is None and (in_match.done or screen in END_SCREENS or screen == "lobby"):
            self.stop_at = tick + self.rules.get("tail_seconds", 3)
        if self.stop_at is not None:
            self.note_place()
        if self.stop_at is not None and tick >= self.stop_at:
            self._finish()
            return
        if self._starting is None and tick >= self.next_poll:
            self.next_poll = tick + POLL_SECONDS
            self._poll(self.rec)

    def tick_tail(self):
        """整屏暂停识别期间仅推进已进入尾录倒计时的停录 不截桌面帧也不开新录"""
        if self.rec is not None and self.stop_at is not None:
            self.note_place()
            if self.clock() >= self.stop_at:
                self._finish()

    def close(self, wait=300):
        """停止记录时：还在录的这一局拼完；等后台拼 MP4 的线程做完（最多 wait 秒）。还没读的击杀那一行现在读
        （游戏关了，不让 Windows 降频），最多读到 close_seconds 秒；读不完的存到硬盘上，下次记录时接着读（_save_pending）。"""
        kills = (self.rules or {}).get("kills", {})
        deadline = time.monotonic() + kills.get("close_seconds", CLOSE_SECONDS)
        self._drain_start()
        if self.rec is not None:
            self._finish()
        else:
            self._cancel_pending_start()
        for worker in list(self.workers):
            worker.join(wait)
        with self._lock:
            poll_worker = self._poll_worker
        if poll_worker is not None and poll_worker.is_alive():
            poll_worker.join(wait)
        if self.pending and self.hud is not None:
            full = process_info.set_full_speed(True)  # 笔记本上降了频读得慢十几倍（反馈版 #35 那台约 0.3 秒一块）
            try:
                while self.pending and time.monotonic() < deadline:
                    job = self.pending[0]
                    self._read_for(deadline - time.monotonic())
                    if self.pending and self.pending[0] is job and job["next"] >= len(job["snips"]):
                        self.pending.pop(0)  # 那一局的 MP4 没拼成（拼的线程还没做完）：不读了
            finally:
                if full:
                    process_info.set_full_speed(False)
        self._save_pending()
        for worker in list(self.workers):  # 读完以后开的（只录高光时剪高光）
            worker.join(wait)

    # ---------- 里面的 ----------

    def _new_match(self, screen, in_match):
        """可能是新的一局开始：开局画面（这一局的横幅还没试过），或看到了自己的界面、而这一局还没录过。
        一局最多试两次（横幅一次、看到自己的界面一次）：录不了的电脑上每试一次要启动一次内置 OBS，不能每截一张都试。"""
        if self.covered is BANNER and (screen == "lobby" or screen in END_SCREENS or in_match.done):
            # 横幅试过、这一局没看到自己的界面就结束了：下一局的横幅再试。结算画面也算（反馈版 #15：一直认不出自己界面的
            # 玩家 in_match.done 不会变，打完不回大厅直接排下一局，以前只认大厅，第二局起一局都不录）
            self.covered, self.banner_at = None, None
        if screen == "match_start":
            fresh = self.covered is not BANNER and (in_match.started is None or in_match.started != self.covered)
            if fresh:
                self.mode_said = False  # 新的一局
            if fresh and recorder.start_point(self.settings()) == "drop":
                # 跳伞时才开录：记下这一局的开局画面（covered 记成 BANNER，横幅还在屏幕上的那几秒不再看设置），
                # 等认出左下角你的传奇（下面最后一行），或者到时候兜底
                self.covered, self.banner_at = BANNER, self.clock()
                return False
            return fresh
        if (self.banner_at is not None and screen is None and not in_match.done
                and self.clock() - self.banner_at >= self._fallback_seconds()):
            self.banner_at, self.fallback = None, True  # 开局画面以后很久没认出左下角：照样开录（只试这一次）
            return True
        return in_match.pending and in_match.active and in_match.started != self.covered

    def _fallback_seconds(self):
        self.rules = self.rules or recorder.load_rules()
        return float(self.rules.get("drop_fallback_seconds", 120))

    def note_place(self):
        """在结算或收尾清空 PostMatch 前锁存本局有效名次 防止退回大厅后丢失。"""
        if self.rec is None or not callable(self.place) or self.match_place == 1:
            return
        try:
            place = self.place()
        except Exception as e:  # noqa: BLE001 名次取不到不拖垮录像
            self.log(f"录像：获取本局名次出错（{type(e).__name__}: {e}），不影响录像")
            return
        if isinstance(place, int) and not isinstance(place, bool) and place >= 1:
            self.match_place = place

    def _match_mode(self, in_match):
        """这一局是什么模式（modes 里的值），不知道返回 None：
        1. 开局横幅读到的（self.mode：排位、匹配、外卡）
        2. 右上角的模式圆标（外卡；InMatchWatcher 连着认出几次才算）
        都没有（横幅没读出来、混战等横幅上不是这几种的、Evo 中途才打开没看到横幅）：不知道，照常录
        （2026-12-05 维护者定的：读不出来的正常录，不当作"其他"删掉）。"""
        found = self.mode() if self.mode is not None else None
        if found is None and getattr(in_match, "badge_votes", 0) >= getattr(in_match, "VOTES", float("inf")):
            found = in_match.badge_mode
        return found

    def _check_mode(self, in_match):
        """录哪些模式（开录时、录的途中调用）：认出是勾了的模式 → True（这一局不再看）；认出是没勾的 → False
        （正在录的停下、删掉录了的这一段；日志里每局说一次）；还不知道 → None（照样录）。"""
        found = self._match_mode(in_match)
        if found is None:
            return None
        if modes.group(found) in self.wanted:
            self.mode_ok = True
            return True
        if not self.mode_said:
            self.mode_said = True
            done = "停下、删掉录了的这一段" if self.rec is not None else "不录"
            self.log(f"录像：这一局是{modes.label(found)}，设置里没勾这种模式，{done}")
        if self.rec is not None:
            # covered 不动：这一局不再开录（开局画面上开录的，covered 还是 BANNER：认出左下角时 _start 再看一次，照样不录）
            with self._lock:
                rec, self.rec = self.rec, None
                self.kp_snips, self.knock_event = [], None
                self.knocked_event, self.knocked_at = None, None
            self.kp_last = {}
            self.legend_name, self.stop_at, self.match_account, self.match_place = None, None, None, None
            if not self._cancel_pending_start(rec):
                self._background(lambda: self._abort_after_poll(rec), "录像删掉没勾的模式")
        return False

    def _warm_up(self, screen, tick):
        """内置 OBS：在后台先探编码器（约 1–6 秒），开局时就不用等。等第一次认出大厅、或开始记录 WARM_UP_SECONDS 秒以后才探，
        不在看到 Apex 启动那一刻探（2026-12-02 反馈版 #71：那几秒显卡正忙，N 卡插件的检测程序超时，只探出 x264）。
        只探一次；已经试过开录（开录时自己会探）、或者录像关了、换成了录制策略 OBS，就不探了。
        check_gpu 时同一次启动顺便看内置 OBS 用的显卡对不对，对不上就改 Windows 图形设置（不多开一次 OBS，见 obs_engine.warm_up）。"""
        if self.warm_at is None or (screen != "lobby" and tick < self.warm_at):
            return
        self.warm_at = None
        settings = self.settings()
        if not settings.get(SETTING, False) or obs_control.strategy(settings) == "obs":
            return
        threading.Thread(target=self.engine.warm_up, kwargs={"log": self.log, "check_gpu": self.check_gpu},
                         name="内置 OBS 探编码器", daemon=True).start()

    def _look_at_gpus(self, whole_screen):
        """看到 Apex 启动时在后台看一眼显卡（只问 Windows，几十毫秒，obs_engine.look_at_gpus）：只有一块显卡、只抓游戏窗口时，
        探编码器时就不用顺便看内置 OBS 用的哪块了。"""
        self.check_gpu = self.engine.look_at_gpus(log=self.log, whole_screen=whole_screen)

    def _say_once(self, text):
        with self._lock:
            if text in self.said:
                return
            self.said.add(text)
        self.log(text)

    def _ensure_obs(self, settings):
        """录制策略是 OBS：OBS 开着返回 "running"；没开着就帮玩家打开（缩在托盘里），打开了返回 "launched"（要等它启动好），
        没找到、打不开返回 None（日志里说一次）。"""
        if self.obs.running():
            return "running"
        exe = self.obs.find_exe(settings)  # 便携版 OBS："从 OBS 读取"时记下的位置
        if exe is None:
            self._say_once("录像：录制策略选的是 OBS，但这台电脑上没找到 OBS")
        elif self.obs.launch(exe):
            self.log("录像：录制策略是 OBS，帮你打开了 OBS（缩在托盘里）")
            return "launched"
        else:
            self._say_once(f"录像：打不开 OBS（{exe}）")
        return None

    def _snapshot_account(self):
        if not callable(self.account):
            return None
        try:
            data = self.account()
        except Exception:  # noqa: BLE001 归属信息取不到不拖垮录像
            return None
        return dict(data) if isinstance(data, dict) and data else None

    def _start(self, in_match, screen=None):
        settings = self.settings()
        self.warm_at = None  # 开录时内置 OBS 自己会探编码器，后台不用再先探
        fallback, self.fallback, self.banner_at = self.fallback, False, None
        # 这一局试过了：开局画面时还不知道是哪一局（BANNER），看到自己的界面以后在 _follow 里换成 InMatchWatcher.started
        self.covered = BANNER if in_match.started is None else in_match.started
        if not settings.get(SETTING, False):
            return
        self.wanted = recorder.wanted_modes(settings)
        self.mode_ok = False
        # 录哪些模式：已经认出是没勾的就不开录。在开局画面上开录（选传奇时）的那一张不看：横幅还没读（下一张才读），
        # 手上的可能还是上一局的模式；开录以后每张再看（update → _check_mode）
        if screen != "match_start" and self._check_mode(in_match) is False:
            return
        self.rules = self.rules or recorder.load_rules()
        ffmpeg = recorder.find_ffmpeg(self.data_dir)
        out_dir = Path(settings.get("recording_dir") or self.data_dir / "recordings")
        if obs_control.strategy(settings) == "obs":
            ready = self._ensure_obs(settings)
            if ready != "running":  # 开局时 OBS 才打开（中途换成了 OBS、或者玩家把它关了）：这一局来不及
                if ready == "launched":
                    self.log("录像：OBS 刚打开，这一局来不及录，下一局开始用 OBS 录")
                return
            rec = self.obs_factory(ffmpeg, options_from(settings), out_dir, log=self.log, rules=self.rules, settings=settings)
        else:  # 录制策略"Evo"：内置 OBS 录
            rec = self.factory(ffmpeg, options_from(settings), out_dir, log=self.log, rules=self.rules)
        cutoff = time.time()  # 这以后还在写的是这一局：收拾上次没录完的时候不动它
        if self.rec is not None:
            self._cancel_pending_start(self.rec)
        with self._lock:
            self.rec = rec
            self.knock_event = None
            self.knocked_event, self.knocked_at = None, None
            self.kp_snips = []
        self.state, self.top, self.stop_at = in_match.state, None, None
        self.match_account = self._snapshot_account()
        self.match_place = None
        self.genuine = bool(in_match.saw_start)  # 从开局画面开录的（看到自己的界面才开录的，要等开局画面、结算画面）
        self.knock_seen, self.knock_x = None, None
        self.kp_last = {}
        self.limit = float(settings.get("recording_limit_gb", DEFAULT_LIMIT_GB)) * 2 ** 30
        # 只录高光：这一局结束、击杀读完以后剪（勾哪些事件、前后几秒也按开录时的设置）
        if highlights.mode(settings) == "highlights":
            self.keep_only = highlights.choices(settings, self.rules)
            self.keep_rules = None
        else:
            self.keep_only = None
            kr = highlights.keep_rules(settings)
            self.keep_rules = kr if kr["enabled"] else None
        self.next_poll = self.clock() + POLL_SECONDS
        if fallback:
            self.log(f"录像：开局画面以后 {self._fallback_seconds():.0f} 秒还没认出左下角你的传奇，先开始录了（设置里选的是跳伞时开始录）")
        if not self.recovered and ffmpeg:  # 上次 Evo 崩了没拼完的：这次第一次开录时在后台拼好
            self.recovered = True
            self._background(lambda: self.engine.recover_leftovers(ffmpeg, out_dir, log=self.log, before=cutoff),
                             "录像拼回上次的")
        cancel = threading.Event()
        job = {"rec": rec, "done": threading.Event(), "cancel": cancel, "ok": False, "cancelled": False,
               "error": None, "events": [], "hud_changes": [], "kp_snips": []}
        with self._lock:
            self._starting = job

        def run_start():
            if cancel.is_set():
                with self._lock:
                    job["done"].set()
                rec.abort()
                return
            try:
                _start_recording(rec, self.find_pid(), cancel)
            except recorder.RecordingUnavailable as e:
                with self._lock:
                    cancelled = job["cancelled"] or cancel.is_set()
                    if not cancelled:
                        job["error"] = ("unavailable", f"录像：录不了（{e}）")
                    job["done"].set()
                if cancelled:
                    rec.abort()
                return
            except Exception as e:  # noqa: BLE001 后台开录意外异常不挂死状态机
                with self._lock:
                    cancelled = job["cancelled"] or cancel.is_set()
                    if not cancelled:
                        job["error"] = ("error", f"录像：后台开录出错（{type(e).__name__}: {e}）")
                    job["done"].set()
                if cancelled:
                    rec.abort()
                return
            while True:
                with self._lock:
                    if job["cancelled"] or cancel.is_set():
                        job["done"].set()
                        cancelled = True
                        break
                    pending_events = list(job["events"])
                    job["events"].clear()
                    pending_hud = list(job["hud_changes"])
                    job["hud_changes"].clear()
                    pending_kp = list(job["kp_snips"])
                    job["kp_snips"].clear()
                    if not pending_events and not pending_hud and not pending_kp:
                        job["ok"] = True
                        job["done"].set()
                        cancelled = False
                        break
                self._flush_early(rec, pending_events, pending_hud, pending_kp)
            if cancelled:
                rec.abort()

        self._background(run_start, "录像后台开录")

    def _drain_start(self):
        cleared = False
        error = None
        with self._lock:
            job = self._starting
            if job is None or not job["done"].is_set():
                return
            self._starting = None
            error = job["error"]
            if not job["ok"] and self.rec is job["rec"]:
                self.rec = None
                self.kp_snips = []
                self.knock_event = None
                self.knocked_event, self.knocked_at = None, None
                cleared = True
        if error is not None:
            kind, msg = error
            if kind == "unavailable":
                self._say_once(msg)
            else:
                self.log(msg)
        if cleared:
            self.state = None
            self.top = None
            self.stop_at = None
            self.legend_name = None
            self.match_account = None
            self.match_place = None
            self.kp_last = {}
            self.knock_seen, self.knock_x = None, None

    def _cancel_pending_start(self, rec=None):
        cancel = None
        result = None
        with self._lock:
            job = self._starting
            if job is not None and (rec is None or job["rec"] is rec):
                if not job["done"].is_set():
                    job["cancelled"] = True
                    cancel = job["cancel"]
                    self._starting = None
                    result = "cancelled"
                else:
                    self._starting = None
                    if not job["ok"]:
                        result = "failed"
        if cancel is not None:
            cancel.set()
        return result

    def _flush_early(self, rec, events, hud_changes, kp_snips):
        has_t0 = hasattr(rec, "t0")
        ev_list = getattr(rec, "events", None)
        hud_list = getattr(rec, "hud_changes", None)
        for ts, ev in events:
            with self._lock:
                if ev.get("kind") is None:
                    continue
                snap = dict(ev)
            if has_t0 and isinstance(ev_list, list):
                marked = {"t": round(max(0.0, ts - rec.t0), 3), **snap}
                with self._lock:
                    # 后台回填前再次核对撤回标记 与主线程 _unmark_knocked 共享锁避免竞态漏撤
                    if ev.get("kind") is None:
                        continue
                    if ev.get("kind") != snap["kind"]:
                        marked["kind"] = ev["kind"]
                    ev_list.append(marked)
                    ev_list.sort(key=lambda item: item.get("t", 0.0))
                    if self.rec is rec and self.knock_event is ev:
                        self.knock_event = marked
                    if self.rec is rec and self.knocked_event is ev:
                        self.knocked_event = marked
            else:
                before_len = len(ev_list) if isinstance(ev_list, list) else 0
                marked = rec.mark(snap["kind"], **{k: v for k, v in snap.items() if k != "kind"})
                if marked is not None:
                    with self._lock:
                        if ev.get("kind") is None:
                            if isinstance(ev_list, list):
                                # 仅在本次 rec.mark 新追加区间回滚 兼容返回浅拷贝的实现且不误删旧事件
                                for idx in range(len(ev_list) - 1, before_len - 1, -1):
                                    if ev_list[idx] is marked or ev_list[idx] == marked:
                                        del ev_list[idx]
                                        break
                            continue
                        if ev.get("kind") != snap["kind"]:
                            marked["kind"] = ev["kind"]
                        if self.rec is rec and self.knock_event is ev:
                            self.knock_event = marked
                        if self.rec is rec and self.knocked_event is ev:
                            self.knocked_event = marked
        for ts in hud_changes:
            if has_t0 and isinstance(hud_list, list):
                hud_list.append(round(max(0.0, ts - rec.t0), 2))
            else:
                rec.hud_change()
        for idx, ts, snip in kp_snips:
            t = max(0.0, ts - rec.t0) if has_t0 else max(0.0, rec.since_t0())
            with self._lock:
                if self.rec is rec and idx < len(self.kp_snips) and self.kp_snips[idx][1] is snip:
                    self.kp_snips[idx] = (t, snip)

    def _mark(self, kind, *, track_knocked=False, **info):
        rec = self.rec
        ts = _rec_now(rec)
        with self._lock:
            job = self._starting
            if job is not None and job["rec"] is rec and not job["ok"]:
                if job["done"].is_set():
                    if track_knocked:
                        self.knocked_event, self.knocked_at = None, None
                    return None
                ev = {"kind": kind, **info}
                job["events"].append((ts, ev))
                if track_knocked:
                    # 同一锁内原子绑定待核实倒地事件 避免后台 _flush_early 抢先出队改绑时漏更新
                    self.knocked_event, self.knocked_at = ev, self.clock()
                return ev
        ev = rec.mark(kind, **info)
        if track_knocked:
            with self._lock:
                self.knocked_event = ev
                self.knocked_at = self.clock() if ev is not None else None
        return ev

    def _unmark_knocked(self):
        """撤回尚未跨过物理扶起下限的待核实自己倒地事件，兼容后台开录暂存与在途回填。"""
        with self._lock:
            ev = self.knocked_event
            self.knocked_event, self.knocked_at = None, None
            if ev is None:
                return False
            # 标空 kind 通知正在后台 _flush_early 迁移的同一对象放弃落盘
            ev["kind"] = None
            job = self._starting
            if job is not None and job["rec"] is self.rec and not job["ok"]:
                for idx in range(len(job["events"]) - 1, -1, -1):
                    if job["events"][idx][1] is ev:
                        del job["events"][idx]
                        return True
            events = getattr(self.rec, "events", None)
            if isinstance(events, list):
                for idx in range(len(events) - 1, -1, -1):
                    if events[idx] is ev:
                        del events[idx]
                        return True
        return False

    def _has_event(self, kind):
        with self._lock:
            job = self._starting
            if job is not None and job["rec"] is self.rec and not job["ok"]:
                if job["done"].is_set():
                    return False
                if any(ev["kind"] == kind for _, ev in job["events"]):
                    return True
            return any(e["kind"] == kind for e in getattr(self.rec, "events", ()))

    def _hud_change(self):
        rec = self.rec
        ts = _rec_now(rec)
        with self._lock:
            job = self._starting
            if job is not None and job["rec"] is rec and not job["ok"]:
                if job["done"].is_set():
                    return
                job["hud_changes"].append(ts)
                return
        rec.hud_change()

    def _poll(self, rec):
        with self._lock:
            if self._poll_inflight:
                return
            self._poll_inflight = True

        def run_poll():
            try:
                rec.poll()
            except Exception as e:  # noqa: BLE001 后台轮询异常不带走记录程序
                self.log(f"录像：后台检查状态出错（{type(e).__name__}: {e}）")
            finally:
                with self._lock:
                    self._poll_inflight = False

        worker = self._background(run_poll, "录像检查状态")
        with self._lock:
            self._poll_worker = worker

    def _wait_poll(self):
        with self._lock:
            worker = self._poll_worker
        if worker is not None and worker is not threading.current_thread():
            worker.join()

    def _abort_after_poll(self, rec):
        self._wait_poll()
        rec.abort()

    def _background(self, job, name):
        worker = threading.Thread(target=job, name=name)
        worker.start()
        self.workers = [w for w in self.workers if w.is_alive()] + [worker]
        return worker

    def _follow(self, screen, in_match, frame=None):
        """对局中：从 InMatchWatcher 记下的状态里看出事件。"""
        if self.covered in (None, BANNER) and in_match.started is not None:
            self.covered = in_match.started
        if in_match.state != self.state:
            event = TRANSITIONS.get((self.state, in_match.state))
            if event == "knocked":
                self._mark("knocked", track_knocked=True)
            elif event == "revived":
                with self._lock:
                    knocked_at = self.knocked_at
                # 此处有意为之 倒地后不足物理最快扶起时间即回存活按误判撤回 避免时间轴刷满假标记
                if knocked_at is not None and self.clock() - knocked_at < MIN_REVIVE_SECONDS:
                    self._unmark_knocked()
                else:
                    with self._lock:
                        self.knocked_event, self.knocked_at = None, None
                    self._mark("revived")
            else:
                with self._lock:
                    self.knocked_event, self.knocked_at = None, None
                if event:
                    self._mark(event)
            self.state = in_match.state
        if screen == "champion" and not self._has_event("champion"):
            self._mark("champion")
        top = in_match.tops[-1] if in_match.tops else None
        if top is not None and top is not self.top:
            self.top = top
            self._hud_change()
            if frame is not None:  # InMatchWatcher 刚存了一块右上角（自己的界面、右上角变了）：看击杀那一行变没变
                self._watch_kp(in_match.hud, in_match.hud.kp_snip(frame))
        if in_match.legend is not None:
            self.legend_name = in_match.hud.legends.name(in_match.legend)

    def _watch_knock(self, x, assist, cfg, tick):
        """中间那一行的"击倒"：刚出现、或者隔了 rearm_seconds 又出现、或者还在显示但左右挪了（换了名字）→ 记一次。
        "击倒"左边有"助攻，"（assist）记助攻击倒 assist_knock，没有记击倒 knock。同一行还在显示时后面哪一帧看出是助攻击倒，
        就把刚记的那一次改过来（文字滑进来的那一帧可能还看不清）。"""
        if x is None:
            return
        fresh = (self.knock_seen is None or tick - self.knock_seen > cfg.get("rearm_seconds", 0.6)
                 or abs(x - self.knock_x) > cfg.get("moved", 20))
        if fresh:
            ev = self._mark("assist_knock" if assist else "knock")
            with self._lock:
                self.knock_event = ev
        elif assist:
            with self._lock:
                if self.knock_event is not None and self.knock_event["kind"] == "knock":
                    self.knock_event["kind"] = "assist_knock"
        self.knock_seen, self.knock_x = tick, x

    def _track_knock(self, x, tick):
        """成盒观战时不记"击倒"，但记住那一行还在、在哪儿（见 should_watch_knock、update）：
        刚从成盒被复活时，队友那一行要是还挂在画面中间，下一张不能当新的一次记下来（2026-12-06 06:13 那局的
        339.4 秒就是这么来的：成盒期间队友打倒了人，1 秒多以后被复活，那一行还没消失）。
        knock_event 清掉：那一行不是自己的，复活后看出它带"助攻"时不能拿去改成盒前自己那一次（见 _watch_knock）。"""
        if x is not None:
            self.knock_seen, self.knock_x = tick, x
        with self._lock:
            self.knock_event = None

    def _watch_kp(self, hud, snip):
        """击杀数、助攻数那两格（骷髅、握手图标右边的数字）的白字各自和上一块存下的比，有一格变了 change 以上就存下这一行
        和时刻，一局结束后读。不看整行：这一行背后是半透明的底，跟着画面一直变（2026-11-20 那局几乎每帧都算变了）。
        这一行没显示（击杀、助攻都是 0）时两格都是 None，不存。"""
        cfg = self.rules["kills"]
        changed = False
        for name, cell in hud.kp_cells(snip).items():
            if cell is None:
                continue
            mask = cell >= cfg["level"]
            last = self.kp_last.get(name)
            if last is None or mask.shape != last.shape or np.count_nonzero(mask != last) / mask.size >= cfg["change"]:
                self.kp_last[name] = mask
                changed = True
        if changed and len(self.kp_snips) < cfg["max_snips"]:
            rec = self.rec
            ts = _rec_now(rec)
            with self._lock:
                job = self._starting
                if job is not None and job["rec"] is rec and not job["ok"]:
                    if job["done"].is_set():
                        return
                    idx = len(self.kp_snips)
                    self.kp_snips.append((0.0, snip))
                    job["kp_snips"].append((idx, ts, snip))
                    return
            t = rec.since_t0()
            with self._lock:
                self.kp_snips.append((t, snip))

    def _read_for(self, seconds):
        """读存下的击杀那一行，读 seconds 秒（至少一块）：一局读完接着读下一局。"""
        until = time.monotonic() + seconds
        while self.pending:
            job = self.pending[0]
            self._read_kills(until)
            if (self.pending and self.pending[0] is job) or time.monotonic() >= until:
                return  # 这一局没读完（没时间了），或者 MP4 还没拼好

    def _read_kills(self, until):
        """读最早那一局存下的击杀 / 助攻那一行，读到 until（time.monotonic 的时刻）为止、至少读一块；
        读完了、MP4 也拼好了，算出每次击杀、助攻写进 .json。"""
        job = self.pending[0]
        first = True
        while job["next"] < len(job["snips"]) and (first or time.monotonic() < until):
            first = False
            t, snip = job["snips"][job["next"]]
            try:
                value = self.hud.read_kp(snip)
            except Exception:  # noqa: BLE001 读一块出错不影响别的（也不影响记录）
                value = {}
            job["values"].append((t, value))
            job["next"] += 1
        if job["next"] < len(job["snips"]) or not job["finished"].is_set():
            return
        self.pending.pop(0)
        self._drop_saved(job)
        if job["path"] is None or not Path(job["path"]).exists():  # MP4 没拼成，或者玩家已经在录像页删了
            return
        events, said = [], []
        for key, (kind, label) in COUNTERS.items():
            found = count_events([(t, value.get(key)) for t, value in job["values"]], self.rules["kills"]["max_jump"])
            events += [{"t": t, "kind": kind, key: k, "count": n} for t, k, n in found]
            if found:
                said.append(f"{len(found)} 次{label}")
        marked = True
        if events:
            marked = add_events(job["path"], events, log=self.log)
            if marked:
                self.log(f"录像：标上了 {'、'.join(said)}（读了 {len(job['values'])} 块右上角）")
        if not marked:
            # 事件没写进 .json：这时候**不能**剪高光、也不能按条件删整局——这两步都读硬盘上的 .json，
            # 里面没有击杀/助攻，这一局会被当成"没满足条件"整局删掉（复核 2026-12-06）。整局留着，
            # 下次清理还有机会（.json 在，事件就没有）。
            self.log("录像：事件没写进 .json，这一局先不剪高光、也不按条件删（整局留着）")
            self._notify_if_kept(job)
        elif job["keep_only"] is not None:  # 只录高光：击杀、助攻都标上了，现在剪（几秒，放后台）
            self._background(lambda: self._keep_only(job), "录像剪高光")
        elif job.get("keep_rules") is not None:  # 整局按条件保留：击杀、助攻读完以后看留不留
            # value 是 read_kp 一块的结果 {kills, assists}：读不出时该项是 None，整块出错时是 {}。
            # 已经读到满足条件的（吃鸡、击杀达标、击倒、助攻）就直接按 .json 里的事件判，不用管个别读不出的块；
            # 一件都没满足、又有块读不出来时才判断不了，整局留着（原则 4：读不出来不当作 0）
            rules = job["keep_rules"]
            unsure = False
            if not highlights.matches_keep(events, rules):
                wanted = set(rules.get("events") or ()) & {"kill", "assist"}
                keys = [key for key, name in (("kills", "kill"), ("assists", "assist")) if name in wanted]
                unsure = bool(keys) and any(
                    not value or any(value.get(key) is None for key in keys)
                    for _, value in job["values"]
                )
            if unsure:
                self.log("录像：这一局有几次击杀 / 助攻没读出来，保留条件判断不了，整局留着")
                self._notify_if_kept(job)
            else:
                self._background(lambda: self._prune_unmatched(job), "录像按条件清理")

    # ---------- 停止记录时没读完的：存到硬盘上，下次接着读 ----------

    def _pending_dir(self):
        return self.data_dir / PENDING_DIR

    def _save_pending(self):
        """还没读完击杀的几局存到 recording_pending（每局一个 .npz：没读的那几块图、已经读出来的、剪高光要的设置），
        下次记录时 _load_pending 读回来，回到大厅接着读、接着剪。MP4 没拼成的、不是 Snip 的（测试）不存。"""
        saved = 0
        for job in self.pending:
            if job["path"] is None or not job["finished"].is_set() or not Path(job["path"]).exists():
                self._drop_saved(job)
                continue
            rest = job["snips"][job["next"]:]
            states = [snip_state(snip) for _, snip in rest]
            if any(s is None for s in states):
                continue
            meta = {"version": 1, "path": str(job["path"]), "keep_only": job["keep_only"],
                    "keep_rules": job.get("keep_rules"),
                    "ffmpeg": None if job["ffmpeg"] is None else str(job["ffmpeg"]), "out_dir": str(job["out_dir"]),
                    "limit": job["limit"], "values": [[t, v] for t, v in job["values"]],
                    "snips": [{"t": t, **s} for (t, _), s in zip(rest, states)]}
            target = self._pending_dir() / (Path(job["path"]).stem + ".npz")
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                part = target.with_name(target.name + ".part")
                with open(part, "wb") as f:  # 给文件对象：np.savez 不会自己在名字后面加 .npz
                    np.savez_compressed(f, meta=np.array(json.dumps(meta, ensure_ascii=False)),
                                        **{f"img{i}": snip.img for i, (_, snip) in enumerate(rest)})
                os.replace(part, target)
                saved += 1
            except OSError as e:
                self.log(f"录像：没读完的击杀存不下（{e}），这一局的高光不剪了")
        if saved:
            self.log(f"录像：还有 {saved} 局的击杀没读完，下次打开游戏回到大厅时接着读"
                     + ("（只录高光的到时再剪）" if any(j["keep_only"] is not None for j in self.pending) else ""))

    def _load_pending(self):
        """上次停止记录时没读完的几局（_save_pending 存的）放回 pending 最前面。录像已经删了的、读不了的文件删掉。"""
        folder = self._pending_dir()
        files = sorted(folder.glob("*.npz")) if folder.is_dir() else []
        for f in files:
            try:
                with np.load(f, allow_pickle=False) as data:
                    meta = json.loads(data["meta"].item())
                    snips = [(s["t"], snip_from(s, data[f"img{i}"])) for i, s in enumerate(meta["snips"])]
            except (OSError, ValueError, KeyError, TypeError) as e:
                self.log(f"录像：上次没读完的击杀读不回来（{f.name}：{e}），删掉")
                f.unlink(missing_ok=True)
                continue
            path = Path(meta["path"])
            if not path.exists():  # 玩家在录像页删了
                f.unlink(missing_ok=True)
                continue
            finished = threading.Event()
            finished.set()
            self.pending.append({"snips": snips, "next": 0, "values": [(t, v) for t, v in meta["values"]], "path": path,
                                 "finished": finished, "keep_only": meta["keep_only"],
                                 "keep_rules": meta.get("keep_rules"), "ffmpeg": meta["ffmpeg"],
                                 "out_dir": Path(meta["out_dir"]), "limit": meta["limit"], "saved": f})
        if self.pending:
            self.rules = self.rules or recorder.load_rules()
            self.log(f"录像：上次还有 {len(self.pending)} 局的击杀没读完，回到大厅时接着读")

    def _drop_saved(self, job):
        if job.get("saved"):
            Path(job["saved"]).unlink(missing_ok=True)
            job["saved"] = None

    def _notify_if_kept(self, job):
        """带了只录高光 / 按条件保留的一局，整局 MP4 要等这两步判完才知道留不留：
        留下的才通知扩展回调（避免自动剪辑撞上正在被删的整局文件）；没带这两项的在拼好时已通知过。"""
        if job.get("keep_only") is None and job.get("keep_rules") is None:
            return
        path = job.get("path")
        if path is not None and Path(path).exists():
            _notify_recording_saved(path, self.log)

    def _keep_only(self, job):
        highlights.keep_only(job["ffmpeg"], job["path"], job["keep_only"], log=self.log)
        self._notify_if_kept(job)
        recorder.enforce_limit(job["out_dir"], job["limit"], log=self.log)

    def _prune_unmatched(self, job):
        highlights.prune_unmatched(job["path"], job["keep_rules"], log=self.log)
        self._notify_if_kept(job)
        recorder.enforce_limit(job["out_dir"], job["limit"], log=self.log)

    def _finish(self):
        self.note_place()
        with self._lock:
            rec, self.rec = self.rec, None
            self.knock_event = None
            self.knocked_event, self.knocked_at = None, None
            snips, self.kp_snips = self.kp_snips, []
        if self.covered is BANNER:  # 这一局录完了：下一局的横幅再录（结算画面都在收尾的几秒里也不怕，反馈版 #15）
            self.covered = None
        cancelled = self._cancel_pending_start(rec)
        if cancelled:
            if cancelled == "cancelled":
                self.log("录像：这一局在开录完成前就结束了，没录上")
            self.legend_name, self.stop_at, self.match_account, self.match_place = None, None, None, None
            self.kp_last = {}
            return
        info = {"legend": self.legend_name} if self.legend_name else {}
        if self.match_place is not None:
            info["place"] = self.match_place
        acct = self.match_account
        latest = self._snapshot_account()
        if acct is None:
            acct = latest
        elif isinstance(latest, dict):
            same_ident = (
                not acct.get("identity_short")
                or not latest.get("identity_short")
                or latest.get("identity_short") == acct.get("identity_short")
            )
            if acct.get("id") is None and same_ident:
                # 开录时平台身份尚暂挂或识别关闭未拿到编号，录完时用最新完整信息补齐 id 与脱敏标记
                acct = {**acct, **{k: v for k, v in latest.items() if v is not None}}
            elif latest.get("id") == acct.get("id") and same_ident:
                merged = dict(acct)
                for key in ("player_name", "platform", "identity_short"):
                    if not merged.get(key) and latest.get(key):
                        merged[key] = latest[key]
                acct = merged
        if acct:
            info["account"] = acct
        self.legend_name, self.stop_at, self.match_account, self.match_place = None, None, None, None
        if not self.genuine:  # 没看到开局画面、也没看到结算画面：多半是靶场，不留（不拼 MP4，在后台停下、删掉）
            self.kp_last = {}
            self.log("录像：这一段没看到开局画面、也没看到结算画面（多半是靶场），不留")
            self._background(lambda: self._abort_after_poll(rec), "录像删掉靶场")
            return
        job = {"snips": snips, "next": 0, "values": [], "path": None, "finished": threading.Event(),
               "keep_only": self.keep_only, "keep_rules": self.keep_rules, "ffmpeg": getattr(rec, "ffmpeg", None),
               "out_dir": rec.out_dir, "limit": self.limit}
        self.kp_last = {}
        if job["snips"]:
            self.pending.append(job)

        def work():
            try:
                self._wait_poll()
                job["path"] = path = rec.finish(info)
                if path is not None:
                    # 整局要不要留，得等 keep_only / prune_unmatched 判完：先通知会让自动剪辑撞上随后被删的文件。
                    # 没带这两项的整局一定留着，拼好就通知；带了的在判完后只通知还在的（有要读的击杀时在 _read_kills 之后）
                    if job["keep_only"] is None and job["keep_rules"] is None:
                        _notify_recording_saved(path, self.log)
                    elif job["keep_only"] is not None and not job["snips"]:  # 只录高光、没有要读的击杀：拼好就剪
                        highlights.keep_only(job["ffmpeg"], path, job["keep_only"], log=self.log)
                        self._notify_if_kept(job)
                    elif job["keep_rules"] is not None and not job["snips"]:  # 整局按条件保留、没有要读的击杀：拼好就判
                        highlights.prune_unmatched(path, job["keep_rules"], log=self.log)
                        self._notify_if_kept(job)
                    recorder.enforce_limit(job["out_dir"], job["limit"], log=self.log)
            finally:
                job["finished"].set()

        self._background(work, "录像拼 MP4")
