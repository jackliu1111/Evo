"""内置 OBS 录像（code/obs_engine.py，录制策略"Evo"的新录法，2026-11-30）。

不用真的 OBS 的：
- 找精简版 OBS 的文件夹；从 OBS 日志里读能用的编码器、N 卡驱动太旧时要哪一版；按顺序挑编码器（AV1 编不了改 H.264、一个都没有）
- 设置文件的锁：一个进程用着时另一个等（等不到也照样往下做）
- 打包（tools/build.py 的 add_obs）：精简版 OBS 放进 Evo\\obs，不带 config；许可证说明写上 OBS 的版本；
  控制接口那个位置是 OBS 原来的 obs-websocket（会监听网络）时不打包；小插件的源码改过了、dist/obs 没重做（指纹对不上、没有指纹）时停下
- Evo 崩了以后：OBS 录到一半的文件转成 MP4（"_未完成"），空文件删掉，这一局正在写的不动
- 编码器的设置照 Evo 自己给 ffmpeg 的（码率、最高 1.5 倍、每 2 秒一个关键帧、B 帧按厂家）
- 设置页的画质、声音翻译成 OBS 的：1080p / 原画面、窗口采集为主显示器采集藏着、只录 Apex / 电脑上所有的声音 / 麦克风（音轨怎么分）
- 写出来的 OBS 设置文件（画布、帧数、编码器、音轨名、录到哪；不放托盘图标）；窗口名里的 # 和 : 转义
- 启动 OBS 的环境变量：代理是不通的（内置 OBS 不联网）、带着控制插件的管道名；Evo 自己的代理设置不带进去
- 控制插件的管道：连不上、连上了一直不回，都在限时内报错，不卡死
- 记录程序：录制策略"Evo"用内置 OBS 录、录像开着时一开始在后台先探编码器、第一次开录后收拾上次没录完的；录制策略 OBS 不受影响
用真的精简版 OBS（dist/obs，tools/obs_lite.py 做的；没有、或者这台电脑没有显卡编码器就跳过）：
- 录整个主显示器 2 秒：MP4 在保存位置的月份文件夹里，H.264 1920×1080 60 帧；.json 写着内置 OBS、编码器、码率、事件时刻；
  全程没有 OBS 的窗口；内置 OBS 不连外网（只试过那个不通的代理）；录完 OBS 关掉，临时文件夹清空，没有崩溃报告
- 录到一半 OBS 没了（崩了、被结束）：问状态时发现，日志说一次，录到的那段照常收（最后两三秒还没写进文件，丢了），不卡住
- 测试麦克风（MicCheck）：先 starting、再 recording（有剩几秒、音量），录完 done、文件里有一条声音

运行：python tests/test_obs_engine.py
"""

import ctypes
import ctypes.wintypes as wt
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from fake_game import report  # 要在项目代码之前导入（设置临时数据文件夹）

import match_recording
import obs_engine
import recorder

SAMPLE_LOG = """20:10:47.879: ---------------------------------
20:10:47.879: Available Encoders:
20:10:47.879:   Video Encoders:
20:10:47.879: \t- ffmpeg_svt_av1 (SVT-AV1)
20:10:47.879: \t- h264_texture_amf (AMD HW H.264 (AVC))
20:10:47.879: \t- obs_nvenc_h264_tex (NVIDIA NVENC H.264)
20:10:47.879: \t- obs_x264 (x264)
20:10:47.879:   Audio Encoders:
20:10:47.879: \t- ffmpeg_aac (FFmpeg AAC)
20:10:47.879: ==== Startup complete ===============================================
"""

# 驱动太旧的电脑上探编码器时 OBS 33.0.1 日志里的样子（obs-nvenc.dll 的"[NVENC] Test process failed: %s"，
# 原因是 obs-nvenc-test.exe 回的 reason=outdated_driver；编码器是反馈版 #28 那份 evo.log 里 OBS 列出的）
OLD_DRIVER_LOG = """20:10:47.512: [NVENC] Test process failed: outdated_driver
20:10:47.512: NVENC not supported
20:10:47.513: Failed to initialize module 'obs-nvenc.dll'
20:10:47.879: Available Encoders:
20:10:47.879:   Video Encoders:
20:10:47.879: 	- ffmpeg_svt_av1 (SVT-AV1)
20:10:47.879: 	- ffmpeg_aom_av1 (AOM AV1)
20:10:47.879: 	- obs_x264 (x264)
20:10:47.879:   Audio Encoders:
20:10:47.879: 	- ffmpeg_aac (FFmpeg AAC)
20:10:47.879: ==== Startup complete ===============================================
"""


def unit_checks(tmp):
    out = {}
    rules = recorder.load_rules()
    fake = tmp / "fakeobs"
    (fake / "bin" / "64bit").mkdir(parents=True)
    (fake / "bin" / "64bit" / "obs64.exe").write_bytes(b"")
    out["找精简版 OBS 先看 EVO_OBS_DIR"] = obs_engine.find_dir({"EVO_OBS_DIR": str(fake)}) == fake
    old = ("[obs-nvenc] NVENC version: 13.0 (compiled) / 12.1 (driver)\n"
           "[obs-nvenc] Current driver version does not support this NVENC version, please upgrade your driver")
    out["N 卡驱动太旧：从 OBS 日志里认出来，按它编译用的 NVENC 13.0 换算成要 570 以上；没说太旧是 None"] = (
        obs_engine.nvenc_driver_needed(old) == "570.0" and obs_engine.nvenc_driver_needed(SAMPLE_LOG) is None
        and obs_engine.nvenc_driver_needed("NVENC version: 14.0 (compiled)\nOutdatedDriver") == "新版")
    # 反馈版 #28（GTX 1650 Ti 笔记本，0.7.6 用 ffmpeg 还能录）：探编码器时驱动太旧，N 卡插件的测试程序只回"outdated_driver"，
    # 日志里没有"NVENC version: … (compiled)"那一行，OBS 也不列 N 卡的编码器（他那份 evo.log 里 OBS 列的就是下面这三个）
    outdated = OLD_DRIVER_LOG
    out["探编码器时驱动太旧（测试程序回 outdated_driver）：认出来，按内置 OBS 的 NVENC 13.0 换算成要 570 以上"] = (
        obs_engine.nvenc_driver_needed(outdated) == "570.0" and obs_engine.nvenc_failure(outdated) == "outdated_driver"
        and obs_engine.parse_encoders(outdated) == ["ffmpeg_svt_av1", "ffmpeg_aom_av1", "obs_x264"])
    no_nv = OLD_DRIVER_LOG.replace("outdated_driver", "no_devices")
    out["N 卡插件别的原因（如没有 N 卡 no_devices）：不说驱动太旧，原因照样认出来写日志；测试程序崩了也认得；正常的日志没有原因"] = (
        obs_engine.nvenc_driver_needed(no_nv) is None and obs_engine.nvenc_failure(no_nv) == "no_devices"
        and obs_engine.nvenc_failure("[NVENC] Seems the NVENC test subprocess crashed. Better there than here I guess.")
        == "test_crashed" and obs_engine.nvenc_failure(SAMPLE_LOG) is None)
    found = obs_engine.parse_encoders(SAMPLE_LOG)
    out[f"从 OBS 日志里读能用的视频编码器，音频编码器不算（{found}）"] = found == [
        "ffmpeg_svt_av1", "h264_texture_amf", "obs_nvenc_h264_tex", "obs_x264"]
    out["挑编码器：N 卡优先；只有 A 卡用 A 卡；AV1 编不了改 H.264；只有软件编码的（x264）算没有"] = (
        obs_engine.pick_encoder(rules, "h264", found) == ("h264", "obs_nvenc_h264_tex")
        and obs_engine.pick_encoder(rules, "h264", ["h264_texture_amf", "obs_x264"]) == ("h264", "h264_texture_amf")
        and obs_engine.pick_encoder(rules, "av1", found) == ("h264", "obs_nvenc_h264_tex")
        and obs_engine.pick_encoder(rules, "av1", ["obs_nvenc_av1_tex", "obs_nvenc_h264_tex"]) == ("av1", "obs_nvenc_av1_tex")
        and obs_engine.pick_encoder(rules, "h264", ["obs_x264", "ffmpeg_svt_av1"])[1] is None)
    # H.265（2026-12-09 加的）：三家都能挑到；显卡编不了时和 AV1 一样改回 H.264，不要整局不录
    out["挑编码器：H.265 三家都能挑到（N 卡 / A 卡 / Intel），显卡编不了时改回 H.264"] = (
        obs_engine.pick_encoder(rules, "hevc", ["obs_nvenc_hevc_tex", "h264_texture_amf"]) == ("hevc", "obs_nvenc_hevc_tex")
        and obs_engine.pick_encoder(rules, "hevc", ["h265_texture_amf", "obs_x264"]) == ("hevc", "h265_texture_amf")
        and obs_engine.pick_encoder(rules, "hevc", ["obs_qsv11_hevc"]) == ("hevc", "obs_qsv11_hevc")
        and obs_engine.pick_encoder(rules, "hevc", found) == ("h264", "obs_nvenc_h264_tex")
        and obs_engine.pick_encoder(rules, "hevc", ["obs_x264"])[1] is None)
    hevc_nv = obs_engine.encoder_settings(rules, "obs_nvenc_hevc_tex", 4200)
    hevc_amd = obs_engine.encoder_settings(rules, "h265_texture_amf", 4200)
    hevc_intel = obs_engine.encoder_settings(rules, "obs_qsv11_hevc", 4200)
    custom_hevc = obs_engine.encoder_settings({"b_frames": {"nvenc": 3}, "b_frames_hevc": {"nvenc": 2}}, "obs_nvenc_hevc_tex", 4200)
    out["H.265 的编码器设置：B 帧由 config 的 b_frames_hevc 覆盖（N 卡设为 0 兼容 GTX 900/10 系，A 卡仍为 2、Intel 为 0）"] = (
        hevc_nv["preset"] == "p4" and hevc_nv["bf"] == 0 and hevc_nv["max_bitrate"] == 6300
        and hevc_amd["preset"] == "balanced" and hevc_amd["bf"] == 2
        and hevc_intel["bf"] == 0 and custom_hevc["bf"] == 2)
    h264_rate = recorder.bitrate(rules, 1920, 1080, 60, "h264", "standard")
    hevc_rate = recorder.bitrate(rules, 1920, 1080, 60, "hevc", "standard")
    out[f"H.265 的码率系数 0.75：同样画质 {hevc_rate / 1e6:.1f} Mbps，是 H.264 {h264_rate / 1e6:.1f} Mbps 的四分之三"] = (
        hevc_rate == int(1920 * 1080 * 60 * 0.045 * 0.75) and abs(hevc_rate / h264_rate - 0.75) < 1e-9)
    amd_only = ["h264_texture_amf", "h265_texture_amf", "obs_x264"]  # 反馈版 #102：N 卡驱动太旧，OBS 只列出核显的 AMF
    out["挑编码器跟着 OBS 用的显卡（#102）：OBS 在 N 卡上时不用核显的 AMD、Intel 编码器；OBS 在 A 卡 / Intel 上照用；"
        "N 卡编码器哪种都用；不知道 OBS 用哪块时照旧"] = (
        obs_engine.pick_encoder(rules, "h264", amd_only, "nvenc") == ("h264", None)
        and obs_engine.pick_encoder(rules, "av1", amd_only, "nvenc") == ("av1", None)
        and obs_engine.pick_encoder(rules, "h264", ["obs_qsv11_v2"], "nvenc")[1] is None
        and obs_engine.pick_encoder(rules, "h264", amd_only, "amf") == ("h264", "h264_texture_amf")
        and obs_engine.pick_encoder(rules, "h264", ["obs_qsv11_v2", "h264_texture_amf"], "qsv") == ("h264", "obs_qsv11_v2")
        and obs_engine.pick_encoder(rules, "h264", found, "amf") == ("h264", "obs_nvenc_h264_tex")
        and obs_engine.pick_encoder(rules, "h264", found, "nvenc") == ("h264", "obs_nvenc_h264_tex")
        and obs_engine.pick_encoder(rules, "h264", amd_only, None) == ("h264", "h264_texture_amf")
        and obs_engine.skipped_encoders(amd_only, "nvenc") == ["h264_texture_amf", "h265_texture_amf"]
        and obs_engine.skipped_encoders(amd_only, "amf") == [] and obs_engine.skipped_encoders(amd_only, None) == [])
    old_amd = {"encoders": amd_only, "driver": "570.0", "started": True, "nvenc": "outdated_driver", "retry": False}
    old_amd_text = obs_engine.no_encoder_text(old_amd, "nvenc")
    out[f"#102 那种（N 卡驱动太旧、只有核显 AMF、OBS 在 N 卡上）录不了的原因：说驱动要 570，也说没用核显的 AMF（{old_amd_text}）"] = (
        old_amd_text.startswith("NVIDIA 显卡驱动太旧，内置 OBS 要 570.0 以上") and "没用 h264_texture_amf, h265_texture_amf" in old_amd_text
        and "没用" not in obs_engine.no_encoder_text(old_amd, None))
    nv = obs_engine.encoder_settings(rules, "obs_nvenc_h264_tex", 5600)
    amd = obs_engine.encoder_settings(rules, "h264_texture_amf", 5600)
    intel = obs_engine.encoder_settings(rules, "obs_qsv11_v2", 5600)
    out[f"编码器的设置照 Evo 给 ffmpeg 的：N 卡 VBR preset p4（OBS 33 读 preset 不读 preset2）、前瞻关、AQ 默认关、最高 1.5 倍、"
        f"每 2 秒一个关键帧、B 帧取 config 的 b_frames.nvenc（私房分支为 0）；A 卡 B 帧 2；Intel 不开（{nv}）"] = (
        nv["rate_control"] == "VBR" and nv["preset"] == "p4" and nv["preset2"] == "p4" and nv["lookahead"] is False
        and nv["adaptive_quantization"] is False and "psycho_aq" not in nv
        and nv["bitrate"] == 5600 and nv["max_bitrate"] == 8400
        and nv["keyint_sec"] == 2 and nv["bf"] == rules["b_frames"]["nvenc"] and amd["bf"] == 2 and amd["preset"] == "balanced" and intel["bf"] == 0)
    # AMF 的额外参数走 ffmpeg_opts 字符串（2026-12-09，照 OBS 33 的 texture-amf.cpp 和 amf-options wiki）：
    # 顶层只认 rate_control / bitrate / cqp / preset / keyint_sec / pre_analysis / profile / bf；
    # 其余参数放进 ffmpeg_opts，键名是全小写下划线（enforce_hrd=true vbaq=true），且不传 usage=transcoding（OBS 已设过，
    # 再设会把码率、帧数、关键帧冲回默认值）；驼峰顶层键会被当 AMF 原生属性透传、回 AMF_INVALID_ARG。profile_tier 只有 H.265 认。
    amf_h264 = obs_engine.encoder_settings(rules, "h264_texture_amf", 5600, quality="high")
    amf_h265 = obs_engine.encoder_settings(rules, "h265_texture_amf", 5600, quality="high")
    out["AMF 参数走 ffmpeg_opts（小写下划线且不含 usage=transcoding）：H.265 多拼 profile_tier，H.264 不传；不再有驼峰顶层键"] = (
        "enforce_hrd=true" in amf_h264["ffmpeg_opts"] and "vbaq=true" in amf_h264["ffmpeg_opts"]
        and "usage=" not in amf_h264["ffmpeg_opts"] and "profile_tier" not in amf_h264["ffmpeg_opts"]
        and "profile_tier=main" in amf_h265["ffmpeg_opts"] and "usage=" not in amf_h265["ffmpeg_opts"]
        and "ffmpeg_opts_hevc" not in amf_h265 and "ffmpeg_opts_hevc" not in amf_h264
        and not any(k in amf_h265 for k in ("EnableVBAQ", "HevcEnableVBAQ", "Tier"))
        and amf_h265["preset"] == "quality")
    amf_best = obs_engine.encoder_settings(rules, "h265_texture_amf", 5600, quality="best")
    amf_best_h264 = obs_engine.encoder_settings(rules, "h264_texture_amf", 5600, quality="best")
    out["AMF 很高档试 Pre-Analysis 只给 H.265：走 ffmpeg_opts 的 HevcEnablePreAnalysis（顶层 pre_analysis 会让编码器 "
        "AMF_NOT_INITIALIZED、整段 0 帧），H.264 不串这个键；PA 和 VBAQ 互斥，所以那档 vbaq=false"] = (
        "HevcEnablePreAnalysis=true" in amf_best["ffmpeg_opts"] and "vbaq=false" in amf_best["ffmpeg_opts"]
        and "profile_tier=main" in amf_best["ffmpeg_opts"] and amf_best["pre_analysis"] is False
        and "HevcEnablePreAnalysis" not in amf_best_h264["ffmpeg_opts"]
        and amf_h265["pre_analysis"] is False and "vbaq=true" in amf_h265["ffmpeg_opts"]
        and all("usage=" not in obs_engine.encoder_settings(rules, enc, 5600, quality=q)["ffmpeg_opts"]
                for enc in ("h264_texture_amf", "h265_texture_amf") for q in ("small", "standard", "high", "best", "custom")))
    av1_amf_by_q = {q: obs_engine.encoder_settings(rules, "av1_texture_amf", 5600, quality=q)
                    for q in ("small", "standard", "high", "best", "custom")}
    out[f"AMF AV1 全 5 档仅传 enforce_hrd，不传 usage 与 AVC/HEVC 专用键且不泄漏内部键（{av1_amf_by_q['best']}）"] = all(
        s.get("ffmpeg_opts") == "enforce_hrd=true"
        and not any(bad in s["ffmpeg_opts"] for bad in ("usage", "vbaq", "filler_data", "me_quarter_pel", "profile_tier", "HevcEnablePreAnalysis"))
        and "ffmpeg_opts_av1" not in s and "ffmpeg_opts_hevc" not in s
        for s in av1_amf_by_q.values())
    aq_by_q = {q: obs_engine.encoder_settings(rules, "obs_nvenc_h264_tex", 5600, quality=q)["adaptive_quantization"]
               for q in ("small", "standard", "high", "best", "custom")}
    out[f"N 卡 adaptive_quantization 按画质预设覆盖：标准/省空间/自定义关，高/很高开（{aq_by_q}）"] = (
        aq_by_q == {"small": False, "standard": False, "high": True, "best": True, "custom": False})
    # 老配置只有 preset2 / psycho_aq（旧插件的键）：兼容映射到 preset / adaptive_quantization；新键优先
    legacy = obs_engine.encoder_settings(
        {"obs_encoder_settings": {"nvenc": {"rate_control": "VBR", "preset2": "p4", "psycho_aq": False}}},
        "obs_nvenc_h264_tex", 5600)
    prefer = obs_engine.encoder_settings(
        {"obs_encoder_settings": {"nvenc": {"preset": "p4", "preset2": "p6", "adaptive_quantization": False, "psycho_aq": True}}},
        "obs_nvenc_h264_tex", 5600)
    out[f"N 卡旧键兼容与新键优先：legacy=({legacy.get('preset')}, {legacy.get('adaptive_quantization')})，"
        f"prefer=({prefer.get('preset')}, {prefer.get('adaptive_quantization')})"] = (
        legacy["preset"] == "p4" and legacy["adaptive_quantization"] is False
        and prefer["preset"] == "p4" and prefer["adaptive_quantization"] is False)
    out["窗口名里的 # 和 : 照 OBS 的规矩换成 #22、#3A"] = (
        obs_engine.window_spec("Apex: #1", "Respawn001", "r5apex_dx12.exe") == "Apex#3A #221:Respawn001:r5apex_dx12.exe")

    window = {"mode": "window", "spec": "Apex Legends:Respawn001:r5apex_dx12.exe", "size": (2560, 1440), "monitor_id": "MON"}
    opts = recorder.Options(size="1080p", fps=60, quality="standard", audio=True, audio_source="game", mic=True, mic_volume=50)
    plan = obs_engine.make_plan(rules, opts, "obs_nvenc_h264_tex", window, tmp / "rec")
    kinds = [(s["kind"], s.get("visible", True), s.get("mixers")) for s in plan["sources"]]
    out[f"1080p、只录 Apex + 麦克风：画布 1920×1080；窗口采集为主、显示器采集藏着；第 1 条混好的，原声各一条（{kinds}）"] = (
        plan["canvas"] == (1920, 1080) and plan["output"] == (1920, 1080) and plan["audio_tracks"] == ["mix", "game", "mic"]
        and plan["tracks"] == 7 and kinds == [("window_capture", True, None), ("monitor_capture", False, None),
                                              ("wasapi_process_output_capture", True, 3), ("wasapi_input_capture", True, 5)]
        and plan["sources"][3]["volume"] == 0.5 and plan["track_names"] == {1: "混音", 2: "游戏", 3: "麦克风"}
        and plan["encoder_settings"]["preset"] == "p4" and plan["encoder_settings"]["lookahead"] is False
        and plan["encoder_settings"]["adaptive_quantization"] is False
        and obs_engine.make_plan(rules, recorder.Options(quality="high"), "obs_nvenc_h264_tex", window, tmp / "rec")["encoder_settings"]["adaptive_quantization"] is True
        and plan["bitrate"] == recorder.bitrate(rules, 1920, 1080, 60, "h264", "standard"))
    native = obs_engine.make_plan(rules, recorder.Options(size="native", audio=True, audio_source="system"), "obs_nvenc_h264_tex",
                                  {**window, "size": (2561, 1441)}, tmp / "rec")
    out["原画面：画布是窗口的大小（凑成双数）；电脑上所有的声音用桌面音频，一条音轨"] = (
        native["canvas"] == (2560, 1440) and native["audio_tracks"] == ["system"] and native["tracks"] == 1
        and [s["kind"] for s in native["sources"]][-1] == "wasapi_output_capture" and native["sources"][-1]["mixers"] == 1)
    # 游戏不是 16:9（反馈版 #6、#23，2026-12-01 用户定的）：画布按这一档的高度、宽度跟着游戏的比例，没有黑边
    shapes = {(2560, 1600): (1728, 1080), (1440, 1080): (1440, 1080), (3440, 1440): (2580, 1080), (1920, 1079): (1920, 1080)}
    got = {s: obs_engine.make_plan(rules, opts, "obs_nvenc_h264_tex", {**window, "size": s}, tmp / "rec")["canvas"] for s in shapes}
    narrow = obs_engine.make_plan(rules, opts, "obs_nvenc_h264_tex", {**window, "size": (1440, 1080)}, tmp / "rec")
    out[f"画布跟着游戏的比例（1080p 档）：16:10 → 1728×1080、4:3 → 1440×1080、21:9 → 2580×1080，差一点点的照旧 1920×1080（{got}）；"
        f"码率按画布算"] = (got == shapes and narrow["bitrate"] == recorder.bitrate(rules, 1440, 1080, 60, "h264", "standard"))
    # 电脑上所有的声音录哪个播放设备（2026-12-02 用户要的：NGENUITY 把语音分到别的设备，默认那个录不到队友）
    picked = obs_engine.make_plan(rules, recorder.Options(audio=True, audio_source="system", audio_device="{dev-headset}"),
                                  "obs_nvenc_h264_tex", window, tmp / "rec")
    dev_of = lambda plan: [s["settings"]["device_id"] for s in plan["sources"] if s["kind"] == "wasapi_output_capture"]
    chosen = recorder.options_from({"recording_audio_device": {"id": "{dev-headset}", "name": "耳机 (HyperX Cloud III)"}}, rules)
    junk = [recorder.options_from({"recording_audio_device": v}, rules).audio_device for v in ("耳机", {"id": 3}, {"name": "x"}, None)]
    out[f"电脑上所有的声音：录设置里选的播放设备（{dev_of(picked)}），没选录默认（{dev_of(native)}）；设置读得对，乱的当没选（{junk}）"] = (
        dev_of(picked) == ["{dev-headset}"] and dev_of(native) == ["default"]
        and (chosen.audio_device, chosen.audio_device_name) == ("{dev-headset}", "耳机 (HyperX Cloud III)") and junk == ["", "", "", ""])
    logs = []
    rec = obs_engine.EmbeddedRecording("ffmpeg.exe", recorder.Options(audio=True, audio_source="system", audio_device="{dev-headset}",
                                                                    audio_device_name="耳机 (HyperX Cloud III)"),
                                       tmp / "rec", log=logs.append, rules=rules, obs_dir=fake)
    real_devices = obs_engine.playback_devices
    try:
        obs_engine.playback_devices = lambda: [{"id": "{dev-headset}", "name": "耳机 (HyperX Cloud III)", "default": False}]
        rec._check_device(rec.options)
        kept = rec.options.audio_device
        obs_engine.playback_devices = lambda: []  # 读不出设备列表：照设置的录
        rec._check_device(rec.options)
        unknown = rec.options.audio_device
        obs_engine.playback_devices = lambda: [{"id": "{dev-spatial}", "name": "NGENUITY - 8 Channel Spatial", "default": True}]
        rec._check_device(rec.options)  # 耳机拔了
    finally:
        obs_engine.playback_devices = real_devices
    out[f"开录时选的播放设备还在：照它录；读不出列表：照设置；没连着（耳机拔了）：这一局录默认，日志说一句（{logs}）"] = (
        kept == "{dev-headset}" and unknown == "{dev-headset}" and rec.options.audio_device == ""
        and len(logs) == 1 and "耳机 (HyperX Cloud III)" in logs[0] and "没连着" in logs[0])
    # 录哪个麦克风（反馈版 #19，2026-12-05：有几个麦克风时，Windows 默认的不一定是玩家说话用的那个）
    mic_of = lambda plan: [s["settings"]["device_id"] for s in plan["sources"] if s["kind"] == "wasapi_input_capture"]
    with_mic = obs_engine.make_plan(rules, recorder.Options(audio=True, mic=True, mic_device="{mic-headset}"),
                                    "obs_nvenc_h264_tex", window, tmp / "rec")
    default_mic = obs_engine.make_plan(rules, recorder.Options(audio=True, mic=True), "obs_nvenc_h264_tex", window, tmp / "rec")
    no_mic = obs_engine.make_plan(rules, recorder.Options(audio=True, mic=False, mic_device="{mic-headset}"),
                                  "obs_nvenc_h264_tex", window, tmp / "rec")
    chosen = recorder.options_from({"recording_mic_device": {"id": "{mic-headset}", "name": "麦克风 (HyperX Cloud III)"}}, rules)
    junk = [recorder.options_from({"recording_mic_device": v}, rules).mic_device for v in ("麦克风", {"id": 3}, {"name": "x"}, None)]
    out[f"麦克风：录设置里选的（{mic_of(with_mic)}），没选录默认（{mic_of(default_mic)}），不录麦克风时没有（{mic_of(no_mic)}）；"
        f"设置读得对、和播放设备分开，乱的当没选（{junk}）"] = (
        mic_of(with_mic) == ["{mic-headset}"] and mic_of(default_mic) == ["default"] and mic_of(no_mic) == []
        and (chosen.mic_device, chosen.mic_device_name) == ("{mic-headset}", "麦克风 (HyperX Cloud III)")
        and chosen.audio_device == "" and junk == ["", "", "", ""])
    out[f"测试麦克风：录选的那个（{mic_of(obs_engine.mic_plan(tmp, '{mic-headset}'))}），没选录默认（{mic_of(obs_engine.mic_plan(tmp))}）"] = (
        mic_of(obs_engine.mic_plan(tmp, "{mic-headset}")) == ["{mic-headset}"] and mic_of(obs_engine.mic_plan(tmp)) == ["default"])
    logs = []
    rec = obs_engine.EmbeddedRecording("ffmpeg.exe", recorder.Options(audio=True, mic=True, mic_device="{mic-headset}",
                                                                    mic_device_name="麦克风 (HyperX Cloud III)"),
                                       tmp / "rec", log=logs.append, rules=rules, obs_dir=fake)
    real_mics, real_devices = obs_engine.microphones, obs_engine.playback_devices
    try:
        obs_engine.playback_devices = lambda: (_ for _ in ()).throw(AssertionError("没选播放设备，不该去读"))
        obs_engine.microphones = lambda: [{"id": "{mic-headset}", "name": "麦克风 (HyperX Cloud III)", "default": False}]
        rec._check_device(rec.options)
        kept = rec.options.mic_device
        obs_engine.microphones = lambda: []  # 读不出设备列表：照设置的录
        rec._check_device(rec.options)
        unknown = rec.options.mic_device
        obs_engine.microphones = lambda: [{"id": "{mic-ngenuity}", "name": "NGENUITY - Microphone", "default": True}]
        rec._check_device(rec.options)  # 耳机拔了
    finally:
        obs_engine.microphones, obs_engine.playback_devices = real_mics, real_devices
    out[f"开录时选的麦克风还在：照它录；读不出列表：照设置；没连着（耳机拔了）：这一局录默认，日志说一句（{logs}）"] = (
        kept == "{mic-headset}" and unknown == "{mic-headset}" and rec.options.mic_device == ""
        and len(logs) == 1 and "麦克风 (HyperX Cloud III)" in logs[0] and "没连着" in logs[0])
    found = obs_engine.microphones()
    out[f"读得出这台电脑的麦克风列表（{len(found)} 个，最多一个是默认，每个都有 ID 和名字）"] = (
        isinstance(found, list) and sum(1 for d in found if d["default"]) <= 1
        and all(d["id"] and d["name"] for d in found))
    silent = obs_engine.make_plan(rules, recorder.Options(audio=False), "obs_nvenc_h264_tex",
                                  {"mode": "monitor", "spec": None, "size": (1920, 1200), "monitor_id": "MON"}, tmp / "rec")
    out["不录声音、录整个屏幕：只有显示器采集（亮着），没有声音源"] = (
        [s["kind"] for s in silent["sources"]] == ["monitor_capture"] and silent["sources"][0].get("visible", True)
        and silent["audio_tracks"] == [] and silent["tracks"] == 1)

    obs_engine.write_config(fake, {**plan, "adapter": 2})
    with_gpu = (obs_engine.config_dir(fake) / "user.ini").read_text(encoding="utf-8")
    found = [(0, "核显", [111]), (1, "N 卡", [222, 333])]
    out["用哪块显卡（#4、#10）：找接着游戏那块显示器的显卡，写进 user.ini 的 [Video] AdapterIdx；找不到不写（让 OBS 自己定）"] = (
        obs_engine.adapter_for(333, found) == (1, "N 卡") and obs_engine.adapter_for(999, found) == (None, None)
        and obs_engine.adapter_for(None, found) == (None, None) and "[Video]\nAdapterIdx=2" in with_gpu)
    found = [(0, "AMD 610M", [111], 0x1002), (1, "RTX 4070", [222], 0x10DE), (2, "Arc", [333], 0x8086),
             (3, "Microsoft Basic Render Driver", [], 0x1414)]
    out["显卡的厂家（#102）：DXGI 的厂家编号换成这家的编码器 N 卡 nvenc / AMD amf / Intel qsv，认不出、找不到是 None"] = (
        obs_engine.gpu_for(222, found) == (1, "RTX 4070", "nvenc") and obs_engine.gpu_for(111, found)[2] == "amf"
        and obs_engine.gpu_for(333, found)[2] == "qsv" and obs_engine.gpu_for(999, found) == (None, None, None)
        and obs_engine.gpu_for(None, found) == (None, None, None) and obs_engine.adapter_for(222, found) == (1, "RTX 4070"))
    obs_engine.write_config(fake, plan)
    conf = obs_engine.config_dir(fake)
    ini = (conf / "basic" / "profiles" / "Evo" / "basic.ini").read_text(encoding="utf-8")
    enc = json.loads((conf / "basic" / "profiles" / "Evo" / "recordEncoder.json").read_text(encoding="utf-8"))
    scene = json.loads((conf / "basic" / "scenes" / "Evo.json").read_text(encoding="utf-8"))
    items = scene["sources"][-1]["settings"]["items"]
    user = (conf / "user.ini").read_text(encoding="utf-8")
    rec_dir = str(tmp / "rec").replace("\\", "\\\\")
    out["写出来的 OBS 设置：画布和输出、60 帧、编码器、录到哪（混合 MP4）、三条音轨的名字；画面等比放进画布；不放托盘图标、不弹向导"] = (
        "BaseCX=1920" in ini and "OutputCY=1080" in ini and "FPSInt=60" in ini and "RecEncoder=obs_nvenc_h264_tex" in ini
        and f"RecFilePath={rec_dir}" in ini and "RecFormat2=hybrid_mp4" in ini and "RecTracks=7" in ini
        and "Track3Name=麦克风" in ini and enc["bf"] == rules["b_frames"]["nvenc"] and items[0]["bounds_type"] == 2 and items[0]["bounds"] == {"x": 1920.0, "y": 1080.0}
        and items[1]["visible"] is False and "SysTrayEnabled=false" in user and "FirstRun=true" in user and "AdapterIdx" not in user
        and not (conf / "plugin_config" / "obs-websocket").exists())

    plan120 = obs_engine.make_plan(rules, recorder.Options(size="1080p", fps=120, quality="standard", audio=False),
                                   "obs_nvenc_h264_tex", {"mode": "monitor", "spec": None, "size": (1920, 1080), "monitor_id": "M"}, tmp / "rec")
    obs_engine.write_config(fake, plan120)
    ini120 = (conf / "basic" / "profiles" / "Evo" / "basic.ini").read_text(encoding="utf-8")
    out["120 帧选项：内置 OBS 写出 FPSType=1 和 FPSInt=120，码率按 120 帧算"] = (
        "FPSType=1" in ini120 and "FPSInt=120" in ini120 and plan120["bitrate"] == plan["bitrate"] * 2)

    env = obs_engine.launch_env("evo-obs-test", {"PATH": "x", "HTTPS_PROXY": "http://corp:8080", "EVO_OBS_PIPE": "old"})
    out[f"启动 OBS 的环境变量：代理换成不通的（内置 OBS 不联网），玩家自己的代理不带进去，带着这次的管道名"] = (
        env["https_proxy"] == env["http_proxy"] == env["all_proxy"] == obs_engine.NO_NETWORK_PROXY
        and "HTTPS_PROXY" not in env and env["EVO_OBS_PIPE"] == "evo-obs-test" and env["PATH"] == "x"
        and "EVO_OBS_PIPE" not in obs_engine.launch_env(None, {"EVO_OBS_PIPE": "old"}))
    game = obs_engine.launch_env("p", {"EVO_OBS_GAME_WINDOW": "1"}, game_window=0x1A2B)
    out["启动 OBS 时把游戏窗口告诉控制插件（前台被拿走时 OBS 自己还给它）；没有游戏窗口就不带，旧的不带进去"] = (
        game["EVO_OBS_GAME_WINDOW"] == str(0x1A2B)
        and "EVO_OBS_GAME_WINDOW" not in obs_engine.launch_env("p", {"EVO_OBS_GAME_WINDOW": "1"}))
    said = [obs_engine.focus_text(s) for s in (
        {"fg_taken": 0}, {"fg_taken": 1, "fg_returned": 1}, {"fg_taken": 2, "fg_returned": 1, "fg_failed": 3},
        {"fg_taken": 1, "fg_failed": 4}, {})]
    out[f"日志：控制插件说前台被 OBS 拿走了才写，写清楚还回去没有（{said}）"] = (
        said[0] is None and said[4] is None and "还给了游戏（1 次）" in said[1] and "拿走了前台（1 次）" in said[1]
        and "还给了游戏 1 次，还有 3 次没还成" in said[2] and "没还成（4 次）" in said[3])
    return out


def silent_pipe(name, stop):
    """一个只接受连接、从不回答的命名管道（模拟 OBS 卡住）。"""
    k32 = ctypes.windll.kernel32
    k32.CreateNamedPipeW.restype = wt.HANDLE
    handle = k32.CreateNamedPipeW(rf"\\.\pipe\{name}", 3, 0, 1, 4096, 4096, 0, None)

    def run():
        k32.ConnectNamedPipe(handle, None)
        stop.wait(10)
        k32.CloseHandle(handle)
    threading.Thread(target=run, daemon=True).start()


def pipe_checks():
    out = {}
    t0 = time.monotonic()
    try:
        obs_engine.pipe_request("evo-obs-nobody-here", "status", timeout=0.5)
        nobody = "回答了"
    except obs_engine.PipeError as e:
        nobody = str(e)
    took1 = time.monotonic() - t0
    stop = threading.Event()
    silent_pipe("evo-obs-test-silent", stop)
    time.sleep(0.2)
    t0 = time.monotonic()
    try:
        obs_engine.pipe_request("evo-obs-test-silent", "status", timeout=1)
        hung = "回答了"
    except obs_engine.PipeError as e:
        hung = str(e)
    took2 = time.monotonic() - t0
    stop.set()
    out[f"控制插件的管道：没人开着（{nobody}，{took1:.1f} 秒）、连上了一直不回（{hung}，{took2:.1f} 秒）都在限时内报错，不卡死"] = (
        "连不上" in nobody and took1 < 1.5 and "没有回答" in hung and took2 < 2.5)
    return out


class FakeEngineRec:
    made = []

    def __init__(self, ffmpeg, options, out_dir, log=print, rules=None):
        self.out_dir, self.events, self.hud_changes = out_dir, [], []
        FakeEngineRec.made.append(self)

    def start(self, pid):
        pass


# 反馈版 #71 那台电脑（RTX 4060 Ti）在 Apex 刚启动时探编码器的 OBS 日志：N 卡插件的检测程序 2.5 秒超时，不写原因
TIMEOUT_LOG = OLD_DRIVER_LOG.replace("outdated_driver", "unknown")


def probe_checks(tmp):
    """探编码器（obs_engine.probe）：结果靠不住（N 卡插件检测超时）时不记住、要用时再探，最多 PROBE_TRIES 次；
    确定的结果（探到了、驱动太旧）记住，不再启动 OBS。用假的 launch：每启动一次写一份 OBS 日志。"""
    out = {}
    real = (obs_engine.launch, obs_engine.quit_obs, obs_engine.write_config)
    real_gpu_for = obs_engine.gpu_for
    launched = []

    def run(name, texts, calls, fresh=False):
        """在一个新的 OBS 文件夹里探 calls 次（每次启动 OBS 依次写 texts 里的日志），返回 (每次的结果, 日志, 启动了几次)。"""
        obs_dir = tmp / f"probe_{name}"
        logs_dir = obs_engine.config_dir(obs_dir) / "logs"
        queue, lines, start = list(texts), [], len(launched)

        def fake_launch(folder, pipe=None, game_window=None):
            logs_dir.mkdir(parents=True, exist_ok=True)
            n = len(launched)
            launched.append(n)
            (logs_dir / f"2026-12-02 13-59-{n:02d}.txt").write_text(queue.pop(0) if queue else texts[-1], encoding="utf-8")
            return SimpleNamespace(poll=lambda: None, pid=0)

        obs_engine.launch, obs_engine.quit_obs = fake_launch, lambda proc, wait=None: None
        obs_engine.write_config = lambda folder, plan: None
        results = [obs_engine.probe(obs_dir, log=lines.append, timeout=5, fresh=fresh) for _ in range(calls)]
        return results, lines, len(launched) - start

    try:
        got, lines, n = run("timeout_then_ok", [TIMEOUT_LOG, SAMPLE_LOG], 3)
        text = "\n".join(lines)
        out[f"探编码器：第一次 N 卡检测超时（只有 x264）不记住、说开局时再探，第二次探到 N 卡就记住，第三次不再启动 OBS"
            f"（启动 {n} 次；{lines}）"] = (
            n == 2 and got[0]["retry"] and got[0]["nvenc"] == "unknown" and "obs_nvenc_h264_tex" not in got[0]["encoders"]
            and "检测程序超时了" in text and "开局时再探一次" in text
            and "obs_nvenc_h264_tex" in got[1]["encoders"] and not got[1]["retry"] and got[2] is got[1]
            and "又探了一次编码器（第 2 次）" in text)

        got, lines, n = run("always_timeout", [TIMEOUT_LOG], 5)
        out[f"探编码器：一直超时时一次记录最多探 {obs_engine.PROBE_TRIES} 次，之后照最后一次的记住、不再启动 OBS（启动 {n} 次）"] = (
            n == obs_engine.PROBE_TRIES and [r["retry"] for r in got[:3]] == [True, True, False] and got[4] is got[2]
            and any(f"已经探了 {obs_engine.PROBE_TRIES} 次" in line for line in lines))

        got, lines, n = run("old_driver", [OLD_DRIVER_LOG], 3)
        old_text = obs_engine.no_encoder_text(got[0])
        out[f"探编码器：驱动太旧是确定的，探一次就记住（启动 {n} 次）；录不了的原因写驱动要 570、N 卡插件的原因，不说再探（{old_text}）"] = (
            n == 1 and not got[0]["retry"] and not obs_engine.unsure(got[0]) and "570.0" in old_text
            and "N 卡插件：outdated_driver" in old_text and "再探" not in old_text)

        got, lines, n = run("fresh", [TIMEOUT_LOG], 2, fresh=True)
        out[f"探编码器：设置页重新检测（fresh）每次都探（启动 {n} 次），不说开局时再探（日志它自己写）"] = (
            n == 2 and not any("开局时再探" in line for line in lines))

        timeout_result = run("unsure_text", [TIMEOUT_LOG], 1)[0][0]
        unsure_text = obs_engine.no_encoder_text(timeout_result)
        out[f"录不了的原因：检测超时时写上 N 卡插件的原因和下一局再探（{unsure_text}）"] = (
            "N 卡插件：unknown，检测程序超时了" in unsure_text and unsure_text.endswith("下一局开局时再探一次")
            and "obs_x264" in unsure_text)
        out["结果靠不住的判断：探到显卡编码器的不算；OBS 没启动好、N 卡检测超时 / 崩了算；没有 N 卡、驱动太旧不算"] = (
            not obs_engine.unsure({"encoders": ["obs_nvenc_h264_tex"], "started": True, "nvenc": "unknown"})
            and obs_engine.unsure({"encoders": [], "started": False, "nvenc": None})
            and obs_engine.unsure({"encoders": ["obs_x264"], "started": True, "nvenc": "test_crashed"})
            and not obs_engine.unsure({"encoders": ["obs_x264"], "started": True, "nvenc": "no_devices"})
            and not obs_engine.unsure({"encoders": ["obs_x264"], "started": True, "nvenc": "outdated_driver"}))
        out["结果靠不住的判断（#102 以后）：N 卡检测超时、只探到核显的 AMF 也算靠不住（OBS 在 N 卡上时核显的不用）；"
            "驱动太旧、只有 AMF 是确定的；A 卡电脑（没有 N 卡）只有 AMF 不算"] = (
            obs_engine.unsure({"encoders": ["h264_texture_amf", "obs_x264"], "started": True, "nvenc": "unknown"})
            and not obs_engine.unsure({"encoders": ["h264_texture_amf"], "started": True, "nvenc": "outdated_driver"})
            and not obs_engine.unsure({"encoders": ["h264_texture_amf"], "started": True, "nvenc": "no_devices"})
            and not obs_engine.unsure({"encoders": ["h264_texture_amf"], "started": True, "nvenc": None}))

        rec_dir = tmp / "probe_start_rec"
        run("start", [TIMEOUT_LOG], 0)  # 只为装好假的 launch（写到 probe_start 的日志文件夹）
        rec = obs_engine.EmbeddedRecording("ffmpeg.exe", match_recording.options_from({}), rec_dir, log=lambda s: None,
                                           obs_dir=tmp / "probe_start")
        try:
            rec.start()
            why = "没报错"
        except recorder.RecordingUnavailable as e:
            why = str(e)
        out[f"开录时探到的只有 x264（N 卡检测超时）：录不了，原因里写着 N 卡插件超时、下一局再探（{why}）"] = (
            "N 卡插件：unknown" in why and "下一局开局时再探一次" in why)

        amd_log = OLD_DRIVER_LOG.replace("\t- obs_x264 (x264)", "\t- h264_texture_amf (AMD HW H.264 (AVC))\n"
                                         "20:10:47.879: \t- h265_texture_amf (AMD HW H.265 (HEVC))\n20:10:47.879: \t- obs_x264 (x264)")
        why = {}
        for gpu in ("nvenc", "amf"):
            run(f"start_102_{gpu}", [amd_log], 0)
            obs_engine.gpu_for = lambda monitor, found=None, gpu=gpu: (0, "显卡", gpu)
            rec = obs_engine.EmbeddedRecording("ffmpeg.exe", match_recording.options_from({}), tmp / f"rec_102_{gpu}",
                                               log=lambda s: None, obs_dir=tmp / f"probe_start_102_{gpu}")
            rec._check_device = lambda opts: (_ for _ in ()).throw(  # 挑好编码器后的下一步：到这里就停，不启动 OBS
                recorder.RecordingUnavailable("到这里就算挑好了编码器"))
            try:
                rec.start()
                why[gpu] = "没报错"
            except recorder.RecordingUnavailable as e:
                why[gpu] = str(e)
            finally:
                obs_engine.gpu_for = real_gpu_for
        out[f"开录（#102）：N 卡驱动太旧、只有核显 AMF，OBS 在 N 卡上 → 录不了，说驱动要 570、没用 AMF（{why['nvenc']}）；"
            f"OBS 就在 A 卡上 → 用 AMF 往下录（{why['amf']}）"] = (
            "驱动太旧，内置 OBS 要 570.0 以上" in why["nvenc"] and "没用 h264_texture_amf" in why["nvenc"]
            and why["amf"] == "到这里就算挑好了编码器")
    finally:
        obs_engine.launch, obs_engine.quit_obs, obs_engine.write_config = real
        obs_engine.gpu_for = real_gpu_for
    return out


IGPU, DGPU = ("AMD Radeon(TM) Graphics", "1002:1638"), ("NVIDIA GeForce GTX 1650", "10de:1f9d")
LOW, HIGH = 85099, 72253  # 两块显卡的 LUID（编的）：「节能」是核显，「高性能」是 N 卡
# Evo 这个进程里 DXGI 列出来的（adapters 的样子）：屏幕（HMONITOR 111）接在核显上
ADAPTERS = [(0, IGPU[0], [111], 0x1002, LOW, 0x1638), (1, DGPU[0], [], 0x10DE, HIGH, 0x1F9D)]
TEST_GPU_KEY = r"Software\Evo-test-gpu-obs"  # 图形设置写在测试用的位置，跑完删掉


def adapter_log(first, second, loaded=0):
    """像内置 OBS 33 启动时写的显卡那几行（照反馈版 #117 那份的格式：显示器都列在第 0 块下面），后面接上编码器列表。
    first、second = (名字, PCI ID)，按 OBS 列的顺序；loaded：用的编号。"""
    lines = ["12:00:00.000: Initializing D3D11...", "12:00:00.000: Available Video Adapters: "]
    for i, (name, pci) in enumerate((first, second)):
        lines += [f"12:00:00.001: \tAdapter {i}: {name}", "12:00:00.001: \t  Dedicated VRAM: 4129292288 (3.8 GiB)",
                  f"12:00:00.001: \t  PCI ID:         {pci}"]
        if i == 0:
            lines += ["12:00:00.001: \t  output 0:", "12:00:00.001: \t    name=显示器", "12:00:00.001: \t  output 1:"]
    lines.append(f"12:00:00.002: Loading up D3D11 on adapter {(first, second)[loaded][0]} ({loaded})")
    return "\n".join(lines) + "\n" + SAMPLE_LOG


def remove_gpu_key():
    import winreg

    try:
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, TEST_GPU_KEY)
    except FileNotFoundError:
        pass


def adapter_checks(tmp):
    """内置 OBS 跑错显卡（反馈版 #117、#137，2026-12-05 方案 A）：读 OBS 日志里用的哪块、和接屏幕的那块比，对不上时在
    Windows 图形设置里给 obs64.exe 选接屏幕的那块、再启动一次；之后照这个设置，不写 AdapterIdx、先用那块显卡的编码器。
    用假的 OBS（每启动一次写一份日志：图形设置是「节能」时用核显，不然用 N 卡）、假的控制插件。"""
    import capture

    out = {}
    screen = obs_engine.gpu_by_luid(LOW, ADAPTERS)
    wrong, right = adapter_log(DGPU, IGPU), adapter_log(IGPU, DGPU)
    out[f"OBS 日志里用的显卡：编号、名字、PCI ID（{obs_engine.loaded_adapter(wrong)}）；还没写到那一行是 None"] = (
        obs_engine.loaded_adapter(wrong) == {"index": 0, "name": DGPU[0], "pci": DGPU[1]}
        and obs_engine.loaded_adapter(adapter_log(DGPU, IGPU, 1))["pci"] == IGPU[1]
        and obs_engine.loaded_adapter(SAMPLE_LOG) is None and obs_engine.loaded_adapter("") is None)
    out[f"接屏幕的显卡按 LUID 找（{screen}），PCI ID 写法和 OBS 日志一样；找不到是 None"] = (
        screen == {"luid": LOW, "name": IGPU[0], "vendor": 0x1002, "pci": IGPU[1]}
        and obs_engine.gpu_by_luid(12345, ADAPTERS) is None and obs_engine.gpu_by_luid(None, ADAPTERS) is None)
    out["是不是同一块：有 PCI ID 比 PCI ID（名字一样也不算），没有比名字"] = (
        obs_engine.same_gpu({"name": IGPU[0], "pci": IGPU[1]}, screen)
        and not obs_engine.same_gpu({"name": IGPU[0], "pci": DGPU[1]}, screen)
        and obs_engine.same_gpu({"name": IGPU[0], "pci": None}, screen)
        and not obs_engine.same_gpu({"name": DGPU[0], "pci": None}, screen))
    out["图形设置选哪项：屏幕接在「节能」那块选 1、「高性能」那块选 2；只有一块显卡、都不是、查不出来不选"] = (
        obs_engine.wanted_preference(LOW, LOW, HIGH) == "1" and obs_engine.wanted_preference(HIGH, LOW, HIGH) == "2"
        and obs_engine.wanted_preference(LOW, LOW, LOW) is None and obs_engine.wanted_preference(7, LOW, HIGH) is None
        and obs_engine.wanted_preference(None, LOW, HIGH) is None and obs_engine.wanted_preference(LOW, None, None) is None)
    used_wrong, used_right = obs_engine.loaded_adapter(wrong), obs_engine.loaded_adapter(right)
    verdicts = {
        "对得上": obs_engine.adapter_check(used_right, screen, LOW, HIGH, None),
        "OBS 在 N 卡上": obs_engine.adapter_check(used_wrong, screen, LOW, HIGH, None),
        "选过节能还不对": obs_engine.adapter_check(used_wrong, screen, LOW, HIGH, "1"),
        "只有一块能选": obs_engine.adapter_check(used_wrong, screen, LOW, LOW, None),
        "日志里没写": obs_engine.adapter_check(obs_engine.loaded_adapter(SAMPLE_LOG), screen, LOW, HIGH, None),
        "查不出屏幕": obs_engine.adapter_check(used_wrong, None, LOW, HIGH, None),
    }
    out[f"开录前的检查：对得上、看不出来什么都不做；OBS 在没接屏幕的 N 卡上 → 选「节能」再启动；选过了还不对、"
        f"只有一块能选 → 换不了（{verdicts}）"] = (
        verdicts["对得上"][0] == "ok" and verdicts["OBS 在 N 卡上"] == ("switch", "1", DGPU[0])
        and verdicts["选过节能还不对"] == ("stuck", "1", DGPU[0]) and verdicts["只有一块能选"] == ("stuck", None, DGPU[0])
        and verdicts["日志里没写"][0] == "ok" and verdicts["查不出屏幕"][0] == "ok")
    rules = recorder.load_rules()
    both = ["obs_nvenc_h264_tex", "h264_texture_amf", "obs_qsv11_v2"]
    out["挑编码器：prefer 那家排到最前（OBS 照图形设置跑在 A 卡核显上先用 AMF），不给照 config 的顺序（N 卡先）"] = (
        obs_engine.pick_encoder(rules, "h264", both, "amf", "amf") == ("h264", "h264_texture_amf")
        and obs_engine.pick_encoder(rules, "h264", both, "amf") == ("h264", "obs_nvenc_h264_tex")
        and obs_engine.pick_encoder(rules, "h264", ["obs_nvenc_h264_tex"], "amf", "amf") == ("h264", "obs_nvenc_h264_tex")
        and obs_engine.pick_encoder(rules, "h264", both, "nvenc", "nvenc") == ("h264", "obs_nvenc_h264_tex"))

    real = {name: getattr(obs_engine, name) for name in (
        "probe", "adapters", "gpu_luids", "screen_luid", "monitor_of", "primary_monitor", "monitor_device", "launch",
        "quit_obs", "calm_obs_windows", "window_info", "find_dir")}
    real_rec = (recorder.find_window, recorder.window_capture_has_border)
    real_key = capture.GPU_PREFS_KEY
    capture.GPU_PREFS_KEY = TEST_GPU_KEY
    remove_gpu_key()
    found = {"encoders": both, "started": True, "nvenc": None, "driver": None, "retry": False}
    launched, quits = [], []

    def record(name, obs_dir, source="desktop", screen_luid=LOW):
        """在 obs_dir 里用假的 OBS 录一局（只到开始录），返回 (rec, 日志, 这一局启动了几次 OBS)。"""
        logs_dir = obs_engine.config_dir(obs_dir) / "logs"
        start = len(launched)

        def fake_launch(folder, pipe=None, game_window=None):
            logs_dir.mkdir(parents=True, exist_ok=True)
            conf = obs_engine.config_dir(folder)
            user = (conf / "user.ini").read_text(encoding="utf-8")
            ini = (conf / "basic" / "profiles" / "Evo" / "basic.ini").read_text(encoding="utf-8")
            n = len(launched)
            launched.append({"adapter_idx": "AdapterIdx" in user, "encoder": re.search(r"RecEncoder=(\S+)", ini).group(1),
                             "started": False})
            on_igpu = obs_engine.obs_preference(folder) == "1"
            (logs_dir / f"2026-12-05 12-00-{n:02d}.txt").write_text(
                adapter_log(IGPU, DGPU) if on_igpu else adapter_log(DGPU, IGPU), encoding="utf-8")
            return SimpleNamespace(poll=lambda: None, pid=0)

        def fake_ask(command, timeout=2.0):
            me = launched[-1]
            if command.startswith("size "):  # 窗口采集出画面了
                return {"width": 1920, "height": 1080}
            if command == "start":
                me["started"] = True
                return {"ok": True}
            return {"ready": True, "active": True, "started_at": time.time()} if me["started"] else {"ready": True}

        obs_engine.launch = fake_launch
        obs_engine.screen_luid = screen_luid if callable(screen_luid) else lambda monitor: screen_luid
        lines = []
        rec = obs_engine.EmbeddedRecording("ffmpeg.exe", recorder.Options(source=source, audio=False), tmp / f"rec_{name}",
                                           log=lines.append, rules=rules, obs_dir=obs_dir,
                                           find_pid_name=lambda pid: "r5apex_dx12.exe")
        rec._ask = fake_ask
        rec.start()
        return rec, lines, len(launched) - start

    try:
        obs_engine.probe = lambda *a, **k: found
        obs_engine.adapters = lambda: ADAPTERS
        obs_engine.gpu_luids = lambda: (LOW, HIGH)
        obs_engine.monitor_of = lambda hwnd=None: 111
        obs_engine.primary_monitor = lambda: ("MON", 1920, 1080)
        obs_engine.monitor_device = lambda hmonitor: ("MON", 1920, 1080) if hmonitor == 111 else (None, None, None)
        obs_engine.quit_obs = lambda proc, wait=None: quits.append(len(launched))
        obs_engine.calm_obs_windows = lambda *a, **k: {}
        obs_dir = tmp / "obs_wrong_gpu"
        rec, lines, n = record("switch", obs_dir)
        first, second = launched[-2:] if n == 2 else (launched[-1], {})
        text = "\n".join(lines)
        out[f"OBS 跑在没接屏幕的 N 卡上（录整个屏幕）：没开始录就关掉，obs64.exe 设成「节能」，再启动一次（启动 {n} 次，"
            f"第一次{'没' if not first['started'] else ''}开始录）；日志说了为什么、改了什么（{[l for l in lines if '显卡' in l][:1]}）"] = (
            n == 2 and not first["started"] and second.get("started") and quits == [1]
            and obs_engine.obs_preference(obs_dir) == "1" and "不是接着屏幕的那块" in text
            and "obs64.exe 设成「节能」（原来是没设过" in text and "重新启动它" in text)
        out[f"再启动的那次：不写 AdapterIdx（第一次写了：{first['adapter_idx']}），先用核显自己的编码器（{first['encoder']} → "
            f"{second.get('encoder')}），开录日志里的显卡是核显（{rec.gpu}）"] = (
            first["adapter_idx"] and not second.get("adapter_idx") and first["encoder"] == "obs_nvenc_h264_tex"
            and second.get("encoder") == "h264_texture_amf" and rec.encoder == "h264_texture_amf" and rec.gpu == IGPU[0]
            and any(f"显卡 {IGPU[0]}" in l for l in lines))

        rec, lines, n = record("again", obs_dir)
        out[f"下一局：照着图形设置，OBS 一启动就在核显上，只启动一次、不写 AdapterIdx、用 AMF，不再说换显卡（启动 {n} 次）"] = (
            n == 1 and not launched[-1]["adapter_idx"] and launched[-1]["encoder"] == "h264_texture_amf"
            and not any("不是接着屏幕" in l for l in lines))

        rec, lines, n = record("external", obs_dir, screen_luid=HIGH)  # 屏幕其实接在 N 卡上（外接显示器）：要选「高性能」
        out[f"图形设置选错了（屏幕接在 N 卡上）：改成「高性能」再启动一次（启动 {n} 次，现在 {obs_engine.obs_preference(obs_dir)}）"] = (
            n == 2 and obs_engine.obs_preference(obs_dir) == "2" and any("设成「高性能」（原来是节能" in l for l in lines))

        def boom(monitor):
            raise ctypes.ArgumentError("某台电脑上想不到的错")

        rec, lines, n = record("boom", tmp / "obs_boom", screen_luid=boom)
        said = [l for l in lines if "检查内置 OBS 用的显卡时出错" in l]
        out[f"兜底：检查显卡时出了想不到的错，当作对得上、照常录，日志说一句（启动 {n} 次，{said}）"] = (
            n == 1 and launched[-1]["started"] and len(said) == 1 and "照常录" in said[0]
            and obs_engine.obs_preference(tmp / "obs_boom") is None)
        capture.set_preference(obs_engine.exe_path(tmp / "obs_boom"), "1")
        obs_engine.gpu_luids = lambda: (_ for _ in ()).throw(ctypes.ArgumentError("又一个想不到的错"))
        fallback = obs_engine.obs_gpu(tmp / "obs_boom", 111, ADAPTERS)
        obs_engine.gpu_luids = lambda: (LOW, HIGH)
        out[f"兜底：查图形设置选的哪块显卡出错时，照以前的做法找接屏幕的那块（{fallback}）"] = (
            fallback == {"adapter": 0, "gpu": "amf", "prefer": None})

        # 查显卡分三步、不堆在一起（2026-12-05 用户定的）。①：看到 Apex 启动时只问 Windows，不开 OBS
        obs_engine.find_dir = lambda: tmp / "obs_look"
        obs_engine.screen_luid = lambda monitor: LOW
        remove_gpu_key()
        said, before_look = [], len(launched)
        looks = {"两块、录整个屏幕": obs_engine.look_at_gpus(said.append, whole_screen=True),
                 "两块、只抓窗口": obs_engine.look_at_gpus(said.append, whole_screen=False)}
        obs_engine.gpu_luids = lambda: (LOW, LOW)
        looks["只有一块"] = obs_engine.look_at_gpus(said.append, whole_screen=True)
        obs_engine.gpu_luids = lambda: (None, None)
        looks["Windows 太旧"] = obs_engine.look_at_gpus(said.append, whole_screen=True)
        obs_engine.gpu_luids = lambda: (LOW, HIGH)
        obs_engine.adapters = lambda: (_ for _ in ()).throw(ctypes.ArgumentError("想不到的错"))
        looks["出错"] = obs_engine.look_at_gpus(said.append, whole_screen=True)
        obs_engine.adapters = lambda: ADAPTERS
        obs_engine.find_dir = lambda: None
        looks["没有内置 OBS"] = obs_engine.look_at_gpus(said.append, whole_screen=True)
        out[f"① 看到 Apex 启动时只问 Windows、不开 OBS（启动了 {len(launched) - before_look} 次）：两块显卡、录整个屏幕 → "
            f"探编码器时顺便看；只抓窗口、只有一块、没有内置 OBS 不看；查不出几块照录不录整个屏幕；出错只说一句（{looks}）；"
            f"日志写一行（{said[:1]}）"] = (
            looks == {"两块、录整个屏幕": True, "两块、只抓窗口": False, "只有一块": False, "Windows 太旧": True, "出错": True,
                      "没有内置 OBS": False}
            and len(launched) == before_look and len(said) == 5 and f"屏幕接在 {IGPU[0]} 上" in said[0]
            and f"「节能」是 {IGPU[0]}、「高性能」是 {DGPU[0]}" in said[0] and "obs64.exe 的图形设置：没设过" in said[0]
            and "顺便看" in said[0] and "录的是游戏窗口" in said[1] and f"只有一块（{IGPU[0]}）" in said[2]
            and "节能" not in said[3] and "看显卡时出错" in said[4])

        # ②：在后台探编码器那次启动顺便看（不多开一次 OBS），对不上就改图形设置、不重启；下一局开录时 OBS 一启动就对
        probes = []

        def fake_probe(obs_dir, log=print, adapter=None, **k):
            """假的探编码器：记下写的 AdapterIdx；图形设置是「节能」时 OBS 用核显，不然用 N 卡（和 record 的假 OBS 一样）。"""
            probes.append(adapter)
            on_igpu = obs_engine.obs_preference(obs_dir) == "1"
            return {**found, "loaded": obs_engine.loaded_adapter(adapter_log(IGPU, DGPU) if on_igpu else adapter_log(DGPU, IGPU))}

        obs_engine.probe = fake_probe
        lobby_dir = tmp / "obs_lobby"
        obs_engine.find_dir = lambda: lobby_dir
        remove_gpu_key()
        said = []
        obs_engine.warm_up(said.append, check_gpu=True)
        lobby_probes, lobby_pref = list(probes), obs_engine.obs_preference(lobby_dir)
        rec, lines, n = record("after_lobby", lobby_dir)
        out[f"② 在后台探编码器时顺便看（写和开录时一样的 AdapterIdx：{lobby_probes}）：OBS 在没接屏幕的 N 卡上 → 设成「节能」、"
            f"不重启（{[l for l in said if '显卡' in l][:1]}）；下一局开录只启动一次、不写 AdapterIdx、用核显的编码器（启动 {n} 次）"] = (
            lobby_probes == [0] and lobby_pref == "1" and n == 1 and launched[-1]["started"]
            and any("设成「节能」（原来是没设过" in l and "下一局开录时它就用这块显卡" in l for l in said)
            and not launched[-1]["adapter_idx"] and launched[-1]["encoder"] == "h264_texture_amf"
            and not any("不是接着屏幕" in l for l in lines))

        probes.clear()
        said = []
        obs_engine.find_dir = lambda: tmp / "obs_lobby_ok"
        obs_engine.screen_luid = lambda monitor: HIGH  # 屏幕接在 N 卡上，OBS 也在 N 卡上：对得上
        obs_engine.warm_up(said.append, check_gpu=True)
        obs_engine.screen_luid = lambda monitor: LOW
        obs_engine.find_dir = lambda: tmp / "obs_lobby_skip"
        obs_engine.warm_up(said.append, check_gpu=False)  # ① 说不用看（只有一块显卡、只抓窗口）：OBS 在 N 卡上也不管
        obs_engine.screen_luid = boom
        obs_engine.find_dir = lambda: tmp / "obs_lobby_boom"
        obs_engine.warm_up(said.append, check_gpu=True)
        obs_engine.screen_luid = lambda monitor: LOW
        prefs = [obs_engine.obs_preference(tmp / name) for name in ("obs_lobby_ok", "obs_lobby_skip", "obs_lobby_boom")]
        out[f"② 对得上什么都不改；① 说不用看时不写 AdapterIdx、不看；看显卡出错只说一句，编码器照探（写的 AdapterIdx：{probes}，"
            f"图形设置：{prefs}，{[l for l in said if '出错' in l]}）"] = (
            probes == [0, None, 0] and prefs == [None, None, None] and not any("设成" in l for l in said)
            and len(said) == 1 and "在后台看内置 OBS 用的显卡时出错" in said[0] and "不影响录像" in said[0])
        obs_engine.probe = lambda *a, **k: found

        remove_gpu_key()
        recorder.find_window = lambda pid: 999
        recorder.window_capture_has_border = lambda: False
        obs_engine.window_info = lambda hwnd: ("Apex Legends", "Respawn001", 1920, 1080)
        rec, lines, n = record("window", tmp / "obs_window", source="window")
        out[f"只抓游戏窗口（Windows 11）不查显卡：窗口采集跨显卡也抓得到，OBS 在 N 卡上也照常录（启动 {n} 次，{rec.capture_mode}）"] = (
            n == 1 and rec.capture_mode == "window" and launched[-1]["started"] and obs_engine.obs_preference(tmp / "obs_window") is None
            and not any("不是接着屏幕" in l for l in lines))
        desk_rec = obs_engine.EmbeddedRecording("ffmpeg.exe", recorder.Options(source="desktop", audio=True, audio_source="game"),
                                                tmp / "rec_desk_audio", log=lambda *_: None, rules=rules,
                                                obs_dir=tmp / "obs_window", find_pid_name=lambda pid: "r5apex_dx12.exe")
        desk_cap = desk_rec._capture(apex_pid=1234)
        desk_plan = obs_engine.make_plan(rules, desk_rec.options, "obs_nvenc_h264_tex", desk_cap, tmp / "rec_desk_audio")
        desk_kinds = [s["kind"] for s in desk_plan["sources"]]
        out[f"录整个屏幕时仍带上游戏窗口 spec，不丢「只录游戏声音」音轨（{desk_cap.get('mode')}，{desk_kinds}）"] = (
            desk_cap["mode"] == "monitor" and desk_cap["spec"] == "Apex Legends:Respawn001:r5apex_dx12.exe"
            and "wasapi_process_output_capture" in desk_kinds and desk_plan["audio_tracks"] == ["game"])

        # 录整个屏幕录游戏所在的那块（PR #96 原来录主显示器：Apex 开在副屏上就录错屏）
        monitors = {111: ("MON", 1920, 1080), 222: ("MON2", 2560, 1440)}
        obs_engine.monitor_of = lambda hwnd=None: 222 if hwnd else 111  # 游戏在副屏 222 上，主显示器是 111
        obs_engine.monitor_device = lambda hmonitor: monitors.get(hmonitor, (None, None, None))
        side = desk_rec._capture(apex_pid=1234)
        side_plan = obs_engine.make_plan(rules, desk_rec.options, "obs_nvenc_h264_tex", side, tmp / "rec_desk_audio")
        side_id = side_plan["sources"][0]["settings"]["monitor_id"]
        win_rec = obs_engine.EmbeddedRecording("ffmpeg.exe", recorder.Options(source="window", audio=False),
                                               tmp / "rec_side_window", log=lambda *_: None, rules=rules,
                                               obs_dir=tmp / "obs_window", find_pid_name=lambda pid: "r5apex_dx12.exe")
        side_win = win_rec._capture(apex_pid=1234)
        side_win_plan = obs_engine.make_plan(rules, win_rec.options, "obs_nvenc_h264_tex", side_win, tmp / "rec_side_window")
        hidden_id = side_win_plan["sources"][1]["settings"]["monitor_id"]
        obs_engine.monitor_device = lambda hmonitor: (None, None, None)  # 读不到游戏那块
        unreadable = desk_rec._capture(apex_pid=1234)
        recorder.find_window = lambda pid: None  # 找不到游戏窗口
        obs_engine.monitor_device = lambda hmonitor: monitors.get(hmonitor, (None, None, None))
        no_window = desk_rec._capture(apex_pid=1234)
        recorder.find_window = lambda pid: 999
        obs_engine.monitor_of = lambda hwnd=None: 111
        out[f"Apex 开在副屏上：录整个屏幕录副屏（{side['monitor_id']}，{side['size']}，显卡按 {side['hmonitor']} 找），"
            f"只抓窗口时藏着的显示器采集也是副屏（{hidden_id}）；读不到那块（{unreadable['monitor_id']}）、找不到窗口"
            f"（{no_window['monitor_id']}）才录主显示器"] = (
            side["mode"] == "monitor" and side["monitor_id"] == "MON2" and side["size"] == (2560, 1440)
            and side["hmonitor"] == 222 and side_id == "MON2"
            and side_win["mode"] == "window" and side_win["hmonitor"] == 222 and hidden_id == "MON2"
            and unreadable["monitor_id"] == "MON" and unreadable["hmonitor"] == 111 and unreadable["size"] == (1920, 1080)
            and no_window["monitor_id"] == "MON" and no_window["hmonitor"] == 111 and no_window["spec"] is None)

        remove_gpu_key()
        capture.set_preference(obs_engine.exe_path(tmp / "obs_set"), "2")
        got = obs_engine.obs_gpu(tmp / "obs_set", 111, ADAPTERS)
        plain = obs_engine.obs_gpu(tmp / "obs_plain", 111, ADAPTERS)
        out[f"OBS 用哪块显卡：图形设置选过「高性能」→ 不写 AdapterIdx、用 N 卡的编码器（{got}）；没选过照旧找接屏幕的那块（{plain}）"] = (
            got == {"adapter": None, "gpu": "nvenc", "prefer": "nvenc"}
            and plain == {"adapter": 0, "gpu": "amf", "prefer": None})

        # H.265 开录失败自动改用 H.264 再试一次（免得整局没录上）：第一次 OBS 收到 start 后马上 stopped_at 停掉，
        # _begin 立刻报错并回退到 H.264（重算码率与 bf 取 config 的 b_frames.nvenc），第二次成功开录
        obs_engine.probe = lambda *a, **k: {
            "encoders": ["obs_nvenc_hevc_tex", "obs_nvenc_h264_tex", "obs_x264"],
            "started": True, "nvenc": None, "driver": None, "retry": False,
        }
        fb_dir = tmp / "obs_hevc_fallback"
        fb_logs_dir = obs_engine.config_dir(fb_dir) / "logs"
        fb_runs = []

        def fb_launch(folder, pipe=None, game_window=None):
            fb_logs_dir.mkdir(parents=True, exist_ok=True)
            conf = obs_engine.config_dir(folder)
            ini = (conf / "basic" / "profiles" / "Evo" / "basic.ini").read_text(encoding="utf-8")
            enc_json = json.loads((conf / "basic" / "profiles" / "Evo" / "recordEncoder.json").read_text(encoding="utf-8"))
            fb_runs.append({"encoder": re.search(r"RecEncoder=(\S+)", ini).group(1), "bf": enc_json["bf"], "stopped": False, "started": False})
            (fb_logs_dir / f"2026-12-11 10-00-{len(fb_runs):02d}.txt").write_text(SAMPLE_LOG, encoding="utf-8")
            return SimpleNamespace(poll=lambda: None, pid=0)

        def fb_ask(command, timeout=2.0):
            me = fb_runs[-1]
            if command.startswith("size "):
                return {"width": 1920, "height": 1080}
            if command == "start":
                if me["encoder"] == "obs_nvenc_hevc_tex":
                    me["stopped"] = True
                else:
                    me["started"] = True
                return {"ok": True}
            if me["stopped"]:
                return {"ready": True, "active": False, "started_at": 0, "stopped_at": time.time()}
            return {"ready": True, "active": True, "started_at": time.time()} if me["started"] else {"ready": True}

        obs_engine.launch = fb_launch
        fb_lines = []
        fb_rec = obs_engine.EmbeddedRecording("ffmpeg.exe", recorder.Options(source="window", codec="hevc", audio=False),
                                              tmp / "rec_hevc_fb", log=fb_lines.append, rules=rules, obs_dir=fb_dir,
                                              find_pid_name=lambda pid: "r5apex_dx12.exe")
        fb_rec._ask = fb_ask
        fb_rec.start()
        out[f"H.265 开录失败时自动改用 H.264 再试一次（{[r['encoder'] for r in fb_runs]}，bf={[r['bf'] for r in fb_runs]}）"] = (
            len(fb_runs) == 2
            and fb_runs[0]["encoder"] == "obs_nvenc_hevc_tex" and fb_runs[0]["bf"] == 0
            and fb_runs[1]["encoder"] == "obs_nvenc_h264_tex" and fb_runs[1]["bf"] == rules["b_frames"]["nvenc"]
            and fb_rec.options.codec == "h264" and fb_rec.encoder == "obs_nvenc_h264_tex"
            and fb_rec.plan["bitrate"] == recorder.bitrate(rules, 1920, 1080, 60, "h264", "standard")
            and any("hevc 开录失败" in l and "改用 h264 再试一次" in l for l in fb_lines))
        # 若回退后的 H.264 也失败，不再死循环，正常抛 RecordingUnavailable；若 OBS 根本打不开（OSError），不空跑二次重试
        always_fail_runs = []

        def fail_launch(folder, pipe=None, game_window=None):
            always_fail_runs.append(1)
            return SimpleNamespace(poll=lambda: None, pid=0)

        obs_engine.launch = fail_launch
        fail_rec = obs_engine.EmbeddedRecording("ffmpeg.exe", recorder.Options(source="window", codec="hevc", audio=False),
                                                tmp / "rec_hevc_both_fail", log=lambda *_: None, rules=rules, obs_dir=fb_dir,
                                                find_pid_name=lambda pid: "r5apex_dx12.exe")
        fail_rec._ask = lambda cmd, timeout=2.0: {"ready": True, "active": False, "stopped_at": time.time()} if cmd == "status" else {"ok": True}
        try:
            fail_rec.start()
            both_failed_err = ""
        except recorder.RecordingUnavailable as e:
            both_failed_err = str(e)
        os_err_runs = []

        def oserr_launch(folder, pipe=None, game_window=None):
            os_err_runs.append(1)
            raise OSError("打不开")

        obs_engine.launch = oserr_launch
        os_rec = obs_engine.EmbeddedRecording("ffmpeg.exe", recorder.Options(source="window", codec="hevc", audio=False),
                                              tmp / "rec_hevc_oserr", log=lambda *_: None, rules=rules, obs_dir=fb_dir,
                                              find_pid_name=lambda pid: "r5apex_dx12.exe")
        try:
            os_rec.start()
            os_err = ""
        except recorder.RecordingUnavailable as e:
            os_err = str(e)
        out[f"H.265 与 H.264 均失败时正常报错不死循环（启动 {len(always_fail_runs)} 次）；OBS 打不开时不空跑重试（启动 {len(os_err_runs)} 次）"] = (
            len(always_fail_runs) == 2 and "开始录失败" in both_failed_err
            and len(os_err_runs) == 1 and "打不开" in os_err)
    finally:
        for name, value in real.items():
            setattr(obs_engine, name, value)
        recorder.find_window, recorder.window_capture_has_border = real_rec
        remove_gpu_key()
        capture.GPU_PREFS_KEY = real_key
    return out


def match_checks(tmp):
    out = {}
    warmed, recovered, looked = [], [], []
    # look_at_gpus（看到 Apex 启动时只问 Windows）说要看显卡：在后台探编码器时带上 check_gpu
    engine = SimpleNamespace(warm_up=lambda log=print, check_gpu=False: warmed.append(check_gpu),
                             look_at_gpus=lambda log=print, whole_screen=True: looked.append(whole_screen) or True,
                             recover_leftovers=lambda ffmpeg, out_dir, log=print, before=None: recovered.append(before))
    FakeEngineRec.made = []
    settings = {"recording_enabled": True}
    real_find, real_border = recorder.find_ffmpeg, recorder.window_capture_has_border
    recorder.find_ffmpeg = lambda *a, **k: "ffmpeg.exe"
    recorder.window_capture_has_border = lambda: False  # Windows 11：只抓游戏窗口
    now = [1000.0]
    clock = lambda: now[0]  # noqa: E731
    try:
        t0 = time.time()
        mr = match_recording.MatchRecorder(lambda s: None, settings=lambda: settings, data_dir=tmp, factory=FakeEngineRec,
                                           engine=engine, find_pid=lambda: 1, clock=clock)
        time.sleep(0.1)
        mr._warm_up(None, now[0])  # 刚开始记录（看到 Apex 启动）、还没认出大厅：不探
        early = list(warmed)
        mr._warm_up("lobby", now[0])  # 第一次认出大厅：在后台探
        mr._warm_up("lobby", now[0])  # 只探一次
        time.sleep(0.2)
        mr._start(SimpleNamespace(started=1, state="alive", saw_start=True))
        mr._start(SimpleNamespace(started=2, state="alive", saw_start=True))
        for w in mr.workers:
            w.join(5)
        late_warmed = []
        late = match_recording.MatchRecorder(lambda s: None, settings=lambda: settings, data_dir=tmp, factory=FakeEngineRec,
                                             engine=SimpleNamespace(warm_up=lambda log=print, **k: late_warmed.append(now[0]),
                                                                    look_at_gpus=lambda **k: False),
                                             find_pid=lambda: 1, clock=clock)
        start_at = now[0]
        now[0] = start_at + match_recording.WARM_UP_SECONDS - 1
        late._warm_up(None, now[0])  # 一直没认出大厅：开始记录 WARM_UP_SECONDS 秒以后才探
        now[0] = start_at + match_recording.WARM_UP_SECONDS + 1
        late._warm_up(None, now[0])
        time.sleep(0.2)
        first_warmed = []
        first = match_recording.MatchRecorder(lambda s: None, settings=lambda: settings, data_dir=tmp, factory=FakeEngineRec,
                                              engine=SimpleNamespace(warm_up=lambda log=print, **k: first_warmed.append("不该探"),
                                                                     look_at_gpus=lambda **k: False,
                                                                     recover_leftovers=lambda *a, **k: []),
                                              find_pid=lambda: 1, clock=clock)
        first._start(SimpleNamespace(started=3, state="alive", saw_start=True))  # 先开录了（开录时自己会探）：后台不再探
        first._warm_up("lobby", now[0] + 999)
        for w in first.workers:
            w.join(5)
        time.sleep(0.1)
        off = match_recording.MatchRecorder(lambda s: None, settings=lambda: {}, data_dir=tmp, factory=FakeEngineRec,
                                            engine=SimpleNamespace(warm_up=lambda log=print: warmed.append("不该探")),
                                            find_pid=lambda: 1)
        off._warm_up("lobby", time.monotonic() + 999)
        obs_settings = {"recording_enabled": True, "recording_strategy": "obs"}
        fake_obs = SimpleNamespace(running=lambda: True, find_exe=lambda *a: None, launch=lambda exe: False)
        picked = []

        class ObsRec(FakeEngineRec):
            def __init__(self, *a, settings=None, **k):
                picked.append("obs")
                super().__init__(*a, **k)

        mr3 = match_recording.MatchRecorder(lambda s: None, settings=lambda: obs_settings, data_dir=tmp, factory=FakeEngineRec,
                                            obs_factory=ObsRec, obs=fake_obs, find_pid=lambda: 1,
                                            engine=SimpleNamespace(warm_up=lambda log=print: warmed.append("不该探"),
                                                                   recover_leftovers=lambda *a, **k: []))
        mr3._ensure_obs = lambda settings=None: "running"
        mr3._start(SimpleNamespace(started=1, state="alive", saw_start=True))
        mr3._warm_up("lobby", time.monotonic() + 999)
        time.sleep(0.1)
        whole = {}
        for name, extra, border in (("录整个屏幕", {"recording_source": "desktop"}, False), ("Windows 10", {}, True)):
            seen, probed = [], []
            recorder.window_capture_has_border = lambda b=border: b
            one = match_recording.MatchRecorder(
                lambda s: None, settings=lambda e=extra: {"recording_enabled": True, **e}, data_dir=tmp, factory=FakeEngineRec,
                engine=SimpleNamespace(warm_up=lambda log=print, check_gpu=False, p=probed: p.append(check_gpu),
                                       look_at_gpus=lambda log=print, whole_screen=True, s=seen: s.append(whole_screen) or False),
                find_pid=lambda: 1, clock=clock)
            time.sleep(0.1)
            one._warm_up("lobby", now[0])
            time.sleep(0.1)
            whole[name] = (seen, probed)
    finally:
        recorder.find_ffmpeg, recorder.window_capture_has_border = real_find, real_border
    out[f"记录程序：录制策略'Evo'用内置 OBS 录；录像开着时第一次认出大厅才在后台先探编码器、只探一次（{early} → {warmed}），"
        f"关着不探；第一次开录后收拾上次没录完的、只收拾这一局开录前的（{len(recovered)} 次）；录制策略 OBS 照旧用玩家的 OBS"] = (
        early == [] and warmed == [True] and len(FakeEngineRec.made) == 4 and picked == ["obs"] and off.rec is None
        and len(recovered) == 1 and recovered[0] is not None and t0 <= recovered[0] <= time.time())
    out[f"记录程序：一直没认出大厅时，开始记录 {match_recording.WARM_UP_SECONDS} 秒以后才在后台探（{late_warmed}）；"
        f"先开录了就不再在后台探（{first_warmed}）（反馈版 #71：不在 Apex 刚启动、显卡正忙时探）"] = (
        late_warmed == [start_at + match_recording.WARM_UP_SECONDS + 1] and first_warmed == [])
    out[f"记录程序：看到 Apex 启动时在后台看一眼显卡（只问 Windows），告诉它开录时录不录整个屏幕（Windows 11 只抓窗口 {looked}；"
        f"{ {k: v[0] for k, v in whole.items()} }）；它说要看，在后台探编码器时顺便看内置 OBS 用的显卡（{warmed}），"
        f"说不用看（只有一块显卡）就不看（{ {k: v[1] for k, v in whole.items()} }）"] = (
        looked == [False] and warmed == [True]
        and whole == {"录整个屏幕": ([True], [False]), "Windows 10": ([True], [False])})
    return out


def packaging_checks(tmp):
    """打包：tools/build.py 的 add_obs（用一个假的小 OBS 文件夹，不复制真的 99 MB）；小插件的源码改过了、dist/obs 没重做时停下
    （obs_lite.stale 对 dist/obs 里记的指纹，源码用临时复制的几份，不碰真的）。"""
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
    import build
    import obs_lite
    out = {}
    sources = tmp / "fake_sources"
    sources.mkdir()
    copies = []
    for f in obs_lite.FINGERPRINT_FILES:
        shutil.copy(f, sources / Path(f).name)
        copies.append(sources / Path(f).name)
    fake = tmp / "fake_obs_build"
    for rel, data in (("bin/64bit/obs64.exe", b"exe"), ("core/obs-websocket/obs-websocket.dll", b"x" * 16384),
                      ("config/obs-studio/global.ini", b"[General]"), ("BUILD.txt", "OBS Studio 33.0.1.0，从……".encode())):
        (fake / rel).parent.mkdir(parents=True, exist_ok=True)
        (fake / rel).write_bytes(data)
    real = build.OBS_BUILD, build.DIST, obs_lite.FINGERPRINT_FILES

    def pack():
        """打一次，返回停下的原因（打成了是 None）。"""
        shutil.rmtree(build.DIST / "obs", ignore_errors=True)
        try:
            build.add_obs()
            return None
        except SystemExit as e:
            return str(e)
    try:
        build.OBS_BUILD, build.DIST = fake, tmp / "pack" / "Evo"
        obs_lite.FINGERPRINT_FILES = copies
        (fake / obs_lite.FINGERPRINT_NAME).write_text(json.dumps({"files": obs_lite.fingerprint()}), encoding="utf-8")
        (build.DIST / "licenses").mkdir(parents=True)
        (build.DIST / "licenses" / "README.txt").write_text("", encoding="utf-8")
        first = pack()
        packed = build.DIST / "obs"
        note = (build.DIST / "licenses" / "README.txt").read_text(encoding="utf-8")
        copied = ((packed / "bin/64bit/obs64.exe").exists() and not (packed / "config").exists()
                  and (packed / "BUILD.txt").exists())
        with open(copies[1], "a", encoding="utf-8") as f:  # 改了控制插件的源码，忘了重做 dist/obs
            f.write("\n/* 改了一行 */\n")
        edited = pack()
        (fake / obs_lite.FINGERPRINT_NAME).unlink()  # 旧的精简版：没有指纹
        old = pack()
        (fake / obs_lite.FINGERPRINT_NAME).write_text(json.dumps({"files": obs_lite.fingerprint()}), encoding="utf-8")
        redone = pack()  # 重做以后（指纹又对上了）照常打
        (fake / "core/obs-websocket/obs-websocket.dll").write_bytes(b"x" * 1_200_000)  # OBS 原来的控制接口
        original = pack()
    finally:
        build.OBS_BUILD, build.DIST, obs_lite.FINGERPRINT_FILES = real
    out[f"打包：内置 OBS 放进 Evo\\obs，不带 config；许可证说明写上 OBS 33.0.1、GPL、源码地址（{first or '打成了'}）"] = (
        first is None and copied and "OBS Studio 33.0.1" in note and "GPL" in note and "github.com/obsproject/obs-studio" in note)
    out[f"打包：小插件的源码改过了、dist/obs 没重做就停下（{edited}）；没有指纹的旧精简版也停下（{old}）；"
        f"重做以后照常打；控制接口是 OBS 原来的就不打包（{original[:30] if original else original}…）"] = (
        edited is not None and "obs_evo_control.c" in edited and "python tools/obs_lite.py" in edited
        and old is not None and "没有记源码的指纹" in old and redone is None
        and original is not None and "不是 Evo 的控制插件" in original)
    return out


def lock_checks(tmp):
    """设置文件的锁：一个用着时另一个等；超时返回 False，调用方按 fail-closed 放弃操作；释放后别的能拿到。"""
    out = {}
    fake = tmp / "lockobs"
    box = {}
    with obs_engine.config_lock(fake, timeout=1) as first:
        def other():
            t0 = time.monotonic()
            with obs_engine.config_lock(fake, timeout=0.4) as got:
                box["got"], box["took"] = got, time.monotonic() - t0
        worker = threading.Thread(target=other)
        worker.start()
        worker.join(3)
    with obs_engine.config_lock(fake, timeout=0.4) as later:
        pass
    out[f"设置文件的锁：一个用着时另一个超时返回 False（等了 {box.get('took', 0):.1f} 秒）由调用方安全中止；用完了别的能拿到"] = (
        first is True and box.get("got") is False and 0.3 < box.get("took", 0) < 1.5 and later is True)
    return out


def poll_diag_checks(tmp):
    """异常自停诊断契约测试：poll() 采集 OBS 会话日志尾部报错并覆盖边界容错与幂等性。"""
    out = {}
    rules = recorder.load_rules()
    obs_dir = tmp / "obs_poll_diag"
    logs_dir = obs_engine.config_dir(obs_dir) / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)

    # 契约测试 1：异常自停日志采集（NVENC / VRAM / AMF / 磁盘错误 + 去重裁剪 + 回退找最新日志 + 重试更新 log_path）
    old_log = logs_dir / "2026-12-16 10-00-00.txt"
    old_log.write_text(SAMPLE_LOG, encoding="utf-8")
    session_log = logs_dir / "2026-12-16 10-05-00.txt"
    session_log.write_text(
        SAMPLE_LOG
        + "20:11:01.000: Loading up D3D11 on adapter NVIDIA GeForce RTX 4070\n"
        + "20:11:50.100: [obs-nvenc] nvEncEncodePicture failed: 10 (NV_ENC_ERR_OUT_OF_MEMORY)\n"
        + "20:11:51.200: [AMF] failed to allocate VRAM surface\n"
        + "20:11:52.300: [AMF] failed to allocate VRAM surface\n"
        + "20:11:53.400: [ffmpeg muxer] write failed: No space left on device\n",
        encoding="utf-8",
    )
    fake_mkv = tmp / "rec_diag" / obs_engine.TEMP_DIR_NAME / "clip.mkv"
    fake_mkv.parent.mkdir(parents=True, exist_ok=True)
    fake_mkv.write_bytes(b"data")

    captured_logs = []
    rec = obs_engine.EmbeddedRecording(
        "ffmpeg.exe", recorder.Options(source="window", codec="h264", audio=False),
        tmp / "rec_diag", log=captured_logs.append, rules=rules, obs_dir=obs_dir,
    )
    # 模拟未显式捕获 log_path 时仅在启动后新增日志中回退查找
    rec._logs_before = {old_log}
    rec.proc = SimpleNamespace(poll=lambda: None)
    rec._next_status = 0
    rec._ask = lambda cmd, timeout=2.0: {"active": False, "path": str(fake_mkv)}
    diag = rec.poll()

    # 模拟 _log_text 在启动期记录会话日志路径，且重开前重置
    track_rec = obs_engine.EmbeddedRecording(
        "ffmpeg.exe", recorder.Options(source="window", codec="h264", audio=False),
        tmp / "rec_track", log=lambda *_: None, rules=rules, obs_dir=obs_dir,
    )
    before = {old_log}
    track_rec._log_text(logs_dir, before)
    tracked_path = getattr(track_rec, "log_path", None)

    diag_ok = (
        isinstance(diag, dict)
        and diag == getattr(rec, "lost_reason", None)
        and diag.get("reason") == "内置 OBS 自己停了"
        and diag.get("log_path") == str(session_log)
        and isinstance(diag.get("errors"), list)
        and len(diag["errors"]) == 3
        and any("NV_ENC_ERR_OUT_OF_MEMORY" in e for e in diag["errors"])
        and any("VRAM" in e and "AMF" in e for e in diag["errors"])
        and any("No space left on device" in e for e in diag["errors"])
        and rec.lost is True
        and rec.lost_path == fake_mkv
        and len(captured_logs) == 1
        and "OBS 日志：" in captured_logs[0]
        and "No space left on device" in captured_logs[0]
        and tracked_path == session_log
    )
    out[f"异常自停日志采集：poll 返回结构化原因、写入 lost_reason 并在告警日志附带去重后的尾部报错（{diag}）"] = diag_ok

    # 契约测试 2：边界容错与幂等性（日志缺失、非法 UTF-8、无报错关键词、重复 poll、PipeError 分支）
    # 2a. 重复调用 poll 幂等：返回 None 且不重复写日志
    rec._next_status = 0
    second_poll = rec.poll()
    idempotent_ok = second_poll is None and len(captured_logs) == 1

    # 2b. 日志文件缺失：不抛异常、回退默认文案
    missing_logs = []
    rec_missing = obs_engine.EmbeddedRecording(
        "ffmpeg.exe", recorder.Options(source="window", codec="h264", audio=False),
        tmp / "rec_missing", log=missing_logs.append, rules=rules, obs_dir=tmp / "no_obs_dir",
    )
    rec_missing.log_path = tmp / "nonexistent_obs_log.txt"
    rec_missing.proc = SimpleNamespace(poll=lambda: None)
    rec_missing._next_status = 0
    rec_missing._ask = lambda cmd, timeout=2.0: {"active": False}
    diag_missing = rec_missing.poll()
    missing_ok = (
        isinstance(diag_missing, dict)
        and diag_missing.get("reason") == "内置 OBS 自己停了"
        and diag_missing.get("errors") == []
        and len(missing_logs) == 1
        and "内置 OBS 自己停了" in missing_logs[0]
        and "OBS 日志：" not in missing_logs[0]
    )

    # 2c. 日志含非法 UTF-8 字节：不抛 UnicodeDecodeError 且照常提取尾部报错
    bad_utf8_log = logs_dir / "2026-12-16 10-06-00.txt"
    bad_utf8_log.write_bytes(
        b"20:12:00.000: \xff\xfe\x80[obs-nvenc] encoding overloaded: failed to encode frame\n"
    )
    bad_logs = []
    rec_bad = obs_engine.EmbeddedRecording(
        "ffmpeg.exe", recorder.Options(source="window", codec="h264", audio=False),
        tmp / "rec_bad_utf8", log=bad_logs.append, rules=rules, obs_dir=obs_dir,
    )
    rec_bad.log_path = bad_utf8_log
    rec_bad.proc = SimpleNamespace(poll=lambda: None)
    rec_bad._next_status = 0
    rec_bad._ask = lambda cmd, timeout=2.0: {"active": False}
    diag_bad = rec_bad.poll()
    bad_utf8_ok = (
        isinstance(diag_bad, dict)
        and len(diag_bad.get("errors") or []) == 1
        and "encoding overloaded" in diag_bad["errors"][0]
        and len(bad_logs) == 1
        and "OBS 日志：" in bad_logs[0]
    )

    # 2d. 日志无报错关键词（仅正常启动与 D3D11 加载行）：不伪造原因
    clean_log = logs_dir / "2026-12-16 10-07-00.txt"
    clean_log.write_text(
        SAMPLE_LOG + "20:13:00.000: Loading up D3D11 on adapter NVIDIA GeForce RTX 4070\n"
        + "20:13:05.000: ==== Recording Start ====\n",
        encoding="utf-8",
    )
    clean_logs = []
    rec_clean = obs_engine.EmbeddedRecording(
        "ffmpeg.exe", recorder.Options(source="window", codec="h264", audio=False),
        tmp / "rec_clean", log=clean_logs.append, rules=rules, obs_dir=obs_dir,
    )
    rec_clean.log_path = clean_log
    rec_clean.proc = SimpleNamespace(poll=lambda: None)
    rec_clean._next_status = 0
    rec_clean._ask = lambda cmd, timeout=2.0: {"active": False}
    diag_clean = rec_clean.poll()
    clean_ok = (
        isinstance(diag_clean, dict)
        and diag_clean.get("reason") == "内置 OBS 自己停了"
        and diag_clean.get("errors") == []
        and len(clean_logs) == 1
        and "内置 OBS 自己停了" in clean_logs[0]
        and "OBS 日志：" not in clean_logs[0]
    )

    # 2e. PipeError 退出分支同样采集日志尾部报错
    pipe_logs = []
    rec_pipe = obs_engine.EmbeddedRecording(
        "ffmpeg.exe", recorder.Options(source="window", codec="h264", audio=False),
        tmp / "rec_pipe_err", log=pipe_logs.append, rules=rules, obs_dir=obs_dir,
    )
    rec_pipe.log_path = session_log
    rec_pipe.proc = SimpleNamespace(poll=lambda: 1, kill=lambda: None, wait=lambda *a, **k: 1)
    rec_pipe._next_status = 0

    def raise_pipe(cmd, timeout=2.0):
        raise obs_engine.PipeError("管道断开")

    rec_pipe._ask = raise_pipe
    diag_pipe = rec_pipe.poll()
    pipe_ok = (
        isinstance(diag_pipe, dict)
        and diag_pipe.get("reason") == "内置 OBS 退出了"
        and len(diag_pipe.get("errors") or []) == 3
        and len(pipe_logs) == 1
        and "内置 OBS 退出了；OBS 日志：" in pipe_logs[0]
    )

    out[f"异常自停边界容错与幂等性：缺失日志({missing_ok})、非法 UTF-8({bad_utf8_ok})、"
        f"无报错日志({clean_ok})、重复 poll({idempotent_ok})、PipeError({pipe_ok})"] = (
        missing_ok and bad_utf8_ok and clean_ok and idempotent_ok and pipe_ok
    )

    # 契约测试 3：logs 目录只有启动前的旧日志（含旧报错）且本次未生成新日志时，poll 不误读旧日志
    old_only_obs = tmp / "obs_old_only"
    old_only_logs_dir = obs_engine.config_dir(old_only_obs) / "logs"
    old_only_logs_dir.mkdir(parents=True, exist_ok=True)
    old_err_log = old_only_logs_dir / "2026-12-15 23-00-00.txt"
    old_err_log.write_text(
        SAMPLE_LOG + "23:05:00.000: [obs-nvenc] nvEncEncodePicture failed: 10 (NV_ENC_ERR_OUT_OF_MEMORY)\n",
        encoding="utf-8",
    )
    old_only_said = []
    rec_old_only = obs_engine.EmbeddedRecording(
        "ffmpeg.exe", recorder.Options(source="window", codec="h264", audio=False),
        tmp / "rec_old_only", log=old_only_said.append, rules=rules, obs_dir=old_only_obs,
    )
    real_write, real_launch, real_calm = obs_engine.write_config, obs_engine.launch, obs_engine.calm_obs_windows
    try:
        obs_engine.write_config = lambda *a, **k: None
        obs_engine.launch = lambda *a, **k: SimpleNamespace(poll=lambda: None, pid=0)
        obs_engine.calm_obs_windows = lambda *a, **k: {}
        opened_active = [True]
        rec_old_only._ask = lambda cmd, timeout=2.0: (
            {"ready": True, "active": opened_active[0], "started_at": 100.0}
            if cmd == "status" else {"ok": True}
        )
        rec_old_only._open(old_only_logs_dir, None, None, None)
        opened_active[0] = False
        rec_old_only._next_status = 0
        diag_old_only = rec_old_only.poll()
    finally:
        obs_engine.write_config, obs_engine.launch, obs_engine.calm_obs_windows = real_write, real_launch, real_calm
    old_only_ok = (
        isinstance(diag_old_only, dict)
        and diag_old_only.get("reason") == "内置 OBS 自己停了"
        and diag_old_only.get("errors") == []
        and diag_old_only.get("log_path") is None
        and len(old_only_said) == 1
        and "OBS 日志：" not in old_only_said[0]
    )
    out[f"旧日志隔离：logs 里只有启动前的旧日志时 poll 不误读旧报错（{diag_old_only}）"] = old_only_ok

    # 精简版内置 OBS 启动噪声隔离 跳过空壳插件 缺语言包 删钩子与禁网代理行 仅采运行期真实报错
    startup_noise = (
        SAMPLE_LOG
        + "20:10:01.000: Failed to initialize module 'obs-browser.dll'\n"
        + "20:10:01.010: Failed to initialize module 'aja.dll'\n"
        + "20:10:01.020: Failed to load 'zh-CN' text for module: 'obs-websocket.dll'\n"
        + "20:10:01.030: [win-capture] update_hook_file: source graphics-hook64.dll missing\n"
        + "20:10:02.000: ==== Startup complete ===============================================\n"
        + "20:10:03.000: ==== Recording Start ===============================================\n"
        + "20:10:04.000: [rtmp-services] Failed to connect to 127.0.0.1 port 9: Connection refused\n"
        + "20:10:04.100: [win-capture] remote update failed via proxy 127.0.0.1:9\n"
    )
    noise_only_ok = obs_engine.extract_obs_errors(startup_noise) == []
    real_plus_noise = obs_engine.extract_obs_errors(
        startup_noise + "20:11:00.000: [obs-nvenc] nvEncEncodePicture failed: 10 (NV_ENC_ERR_OUT_OF_MEMORY)\n"
    )
    only_real_ok = (
        len(real_plus_noise) == 1 and "NV_ENC_ERR_OUT_OF_MEMORY" in real_plus_noise[0]
    )
    out["精简版 OBS 启动噪声隔离：空壳插件与禁网代理不误报 单条真实报错不掺杂启动行"] = (
        noise_only_ok and only_real_ok
    )

    # 空文件 超长日志尾部截断 定长裁剪 与取消启动清理会话日志状态
    empty_log = logs_dir / "2026-12-16 10-08-00.txt"
    empty_log.write_bytes(b"")
    big_log = logs_dir / "2026-12-16 10-09-00.txt"
    big_log.write_text(
        "20:00:00.000: [obs-nvenc] old error before 32KB\n"
        + ("20:00:01.000: normal padding line for tail truncation test\n" * 900)
        + "20:20:00.000: [ffmpeg muxer] write failed: " + ("X" * 300) + "\n",
        encoding="utf-8",
    )
    empty_ok = obs_engine._read_log_tail(empty_log) == ""
    big_tail = obs_engine._read_log_tail(big_log, max_bytes=32768)
    big_errs = obs_engine.extract_obs_errors(big_tail, max_lines=3, max_chars=240)
    big_ok = (
        "old error before 32KB" not in big_tail
        and len(big_errs) == 1
        and len(big_errs[0]) <= 240
        and big_errs[0].endswith("...")
    )
    cancel_ev = threading.Event()
    cancel_ev.set()
    rec_cancel = obs_engine.EmbeddedRecording(
        "ffmpeg.exe", recorder.Options(source="window", codec="h264", audio=False),
        tmp / "rec_cancel_log", log=lambda *_: None, rules=rules, obs_dir=obs_dir,
    )
    rec_cancel.log_path = session_log
    rec_cancel._logs_before = {old_log}
    st_cancel, _ = rec_cancel._open(logs_dir, None, None, None, cancel=cancel_ev)
    cancel_clear_ok = (
        st_cancel.get("cancelled") is True
        and rec_cancel.log_path is None
        and rec_cancel._logs_before is None
    )
    out["日志尾部边界与取消清理：空文件安全 超 32KB 仅扫尾部且定长 取消启动清空旧日志路径"] = (
        empty_ok and big_ok and cancel_clear_ok
    )
    return out


def async_match_recorder_checks(tmp):
    """契约测试：MatchRecorder.update 不被阻塞的 start / poll 拖慢，支持开录中取消与安全收尾。"""
    out = {}
    main_tid = threading.get_ident()
    quiet = SimpleNamespace(
        warm_up=lambda *a, **k: None,
        look_at_gpus=lambda *a, **k: False,
        recover_leftovers=lambda *a, **k: [],
    )
    real_find, real_border = recorder.find_ffmpeg, recorder.window_capture_has_border
    recorder.find_ffmpeg = lambda *a, **k: "ffmpeg.exe"
    recorder.window_capture_has_border = lambda: False

    class SlowFakeRec:
        made = []

        def __init__(self, ffmpeg, options, out_dir, log=None, rules=None):
            self.ffmpeg, self.options, self.out_dir = ffmpeg, options, Path(out_dir)
            self.events, self.hud_changes = [], []
            self.started = threading.Event()
            self.poll_started = threading.Event()
            self.poll_done = threading.Event()
            self.in_poll = 0
            self.max_concurrent_polls = 0
            self.poll_count = 0
            self.poll_tids = []
            self.start_tid = None
            self.abort_tid = None
            self.finished = None
            self.aborted = False
            self._plock = threading.Lock()
            SlowFakeRec.made.append(self)

        def start(self, pid=None):
            self.start_tid = threading.get_ident()
            time.sleep(0.5)
            self.t0 = time.time()
            self.started.set()

        def since_t0(self):
            return max(0.0, time.time() - self.t0)

        def mark(self, kind, **info):
            self.events.append({"t": round(self.since_t0(), 3), "kind": kind, **info})
            return self.events[-1]

        def hud_change(self):
            self.hud_changes.append(round(self.since_t0(), 2))

        def poll(self):
            with self._plock:
                self.in_poll += 1
                self.max_concurrent_polls = max(self.max_concurrent_polls, self.in_poll)
                self.poll_count += 1
                self.poll_tids.append(threading.get_ident())
            self.poll_started.set()
            try:
                time.sleep(0.5)
            finally:
                with self._plock:
                    self.in_poll -= 1
                self.poll_done.set()

        def finish(self, info):
            self.finished = info
            return None

        def abort(self):
            self.abort_tid = threading.get_ident()
            self.aborted = True

    def make_in_match():
        hud = SimpleNamespace(
            legends=SimpleNamespace(name=lambda idx: "恶灵"),
            knock=lambda frame: None,
            knock_assist=lambda frame, x: False,
            cfg={},
        )
        return SimpleNamespace(
            hud=hud, started=None, active=False, pending=False, done=False,
            state=None, tops=[], legend=None, saw_start=False, badge_votes=0, VOTES=3, badge_mode=None,
        )

    try:
        # 场景一：阻塞 0.5s 的 start 和 poll 都不阻塞 update，事件照常记录，单飞 poll 不重入，close 干净收尾
        SlowFakeRec.made = []
        now = [100.0]
        settings = {"recording_enabled": True, "recording_start": "select"}
        mr = match_recording.MatchRecorder(
            lambda *_: None, settings=lambda: dict(settings), data_dir=tmp / "async_ok",
            factory=SlowFakeRec, clock=lambda: now[0], find_pid=lambda: 1, engine=quiet,
        )
        im = make_in_match()
        im.saw_start = True
        update_times = []

        def timed_update(screen):
            t0 = time.monotonic()
            mr.update(screen, im)
            update_times.append(time.monotonic() - t0)

        timed_update("match_start")
        rec = SlowFakeRec.made[-1]
        im.started, im.active, im.pending, im.state = 1, True, True, match_recording.STATE_ALIVE
        now[0] += 0.3
        timed_update(None)
        im.state = match_recording.STATE_KNOCKED
        im.tops = ["top1"]
        now[0] += 0.3
        timed_update(None)
        started_ok = rec.started.wait(3.0)
        now[0] += match_recording.MIN_REVIVE_SECONDS + 0.5
        im.state = match_recording.STATE_ALIVE
        timed_update(None)
        # 触发后台 poll，并在 poll 阻塞期间再次跨过 POLL_SECONDS 验证单飞保护
        now[0] += match_recording.POLL_SECONDS + 0.5
        timed_update(None)
        poll_entered = rec.poll_started.wait(2.0)
        now[0] += match_recording.POLL_SECONDS + 0.5
        timed_update(None)
        mr.close(wait=5)
        all_joined = not any(w.is_alive() for w in mr.workers)
        kinds = [e["kind"] for e in rec.events]
        max_dt = max(update_times) if update_times else 99.0
        out[f"异步开录与轮询：阻塞 0.5s 时每次 update < 0.05s（最慢 {max_dt * 1000:.1f}ms），"
            f"早期与后续事件完整（{kinds}），poll 单飞且在后台执行，close 收尾干净"] = (
            max_dt < 0.05 and started_ok and poll_entered and all_joined
            and rec.start_tid != main_tid and rec.poll_count == 1 and rec.max_concurrent_polls == 1
            and rec.poll_tids == [rec.poll_tids[0]] and rec.poll_tids[0] != main_tid
            and kinds == ["knocked", "revived"] and len(rec.hud_changes) >= 1 and rec.finished is not None
        )

        # 场景二：开录尚未完成时提前结束 / 模式不符，均不阻塞捕获线程且在后台调用 abort，close 回收全部线程
        SlowFakeRec.made = []
        now = [200.0]
        cancel_logs = []
        mr2 = match_recording.MatchRecorder(
            cancel_logs.append, settings=lambda: {"recording_enabled": True, "recording_start": "select"},
            data_dir=tmp / "async_cancel", factory=SlowFakeRec, clock=lambda: now[0], find_pid=lambda: 1, engine=quiet,
        )
        im2 = make_in_match()
        im2.saw_start = True
        t0 = time.monotonic()
        mr2.update("match_start", im2)
        t_start = time.monotonic() - t0
        rec2 = SlowFakeRec.made[-1]
        im2.done = True
        now[0] += 0.3
        t0 = time.monotonic()
        mr2.update("summary", im2)
        now[0] += 4.0
        mr2.update("summary", im2)
        t_end = time.monotonic() - t0
        mr2.close(wait=5)
        cancel_joined = not any(w.is_alive() for w in mr2.workers)

        SlowFakeRec.made = []
        now = [300.0]
        mode_box = [None]
        mr3 = match_recording.MatchRecorder(
            lambda *_: None,
            settings=lambda: {"recording_enabled": True, "recording_start": "select", "recording_modes": ["ranked"]},
            data_dir=tmp / "async_mode", factory=SlowFakeRec, clock=lambda: now[0], find_pid=lambda: 1,
            engine=quiet, mode=lambda: mode_box[0],
        )
        im3 = make_in_match()
        im3.saw_start = True
        mr3.update("match_start", im3)
        rec3 = SlowFakeRec.made[-1]
        mode_box[0] = "pubs"
        now[0] += 0.3
        t0 = time.monotonic()
        mr3.update(None, im3)
        t_mode = time.monotonic() - t0
        mr3.close(wait=5)
        mode_joined = not any(w.is_alive() for w in mr3.workers)
        out[f"开录未完成时提前结束或模式被拒：不阻塞捕获线程（{t_start * 1000:.1f}ms / {t_end * 1000:.1f}ms / {t_mode * 1000:.1f}ms），"
            f"在后台 abort、写提示日志并由 close 干净回收（{cancel_logs}）"] = (
            t_start < 0.05 and t_end < 0.05 and t_mode < 0.05
            and cancel_joined and rec2.aborted and rec2.finished is None and rec2.abort_tid != main_tid
            and any("开录完成前就结束了" in line for line in cancel_logs)
            and mode_joined and rec3.aborted and rec3.finished is None and rec3.abort_tid != main_tid
        )

        # 场景三：后台 start() 在 _drain_start() 之后、_follow() 之前失败时，_watch_kp() 不抛 AttributeError，且随后清空 self.rec
        import numpy as np

        class FailWindowRec:
            made = []

            def __init__(self, ffmpeg, options, out_dir, log=None, rules=None):
                self.ffmpeg, self.options, self.out_dir = ffmpeg, options, Path(out_dir)
                self.events, self.hud_changes = [], []
                self.entered = threading.Event()
                self.fail_now = threading.Event()
                FailWindowRec.made.append(self)

            def start(self, pid=None):
                self.entered.set()
                self.fail_now.wait(5.0)
                raise recorder.RecordingUnavailable("模拟后台开录失败")

            def since_t0(self):
                return max(0.0, time.time() - self.t0)

            def mark(self, kind, **info):
                if not hasattr(self, "t0"):
                    return None
                self.events.append({"t": round(self.since_t0(), 3), "kind": kind, **info})
                return self.events[-1]

            def hud_change(self):
                if hasattr(self, "t0"):
                    self.hud_changes.append(round(self.since_t0(), 2))

            def poll(self):
                pass

            def finish(self, info):
                return None

            def abort(self):
                pass

        now = [400.0]
        mr4 = match_recording.MatchRecorder(
            lambda *_: None, settings=lambda: {"recording_enabled": True, "recording_start": "select"},
            data_dir=tmp / "async_fail_window", factory=FailWindowRec, clock=lambda: now[0], find_pid=lambda: 1,
            engine=quiet,
        )
        im4 = make_in_match()
        im4.saw_start = True
        im4.hud.kp_snip = lambda frame: "kp_snip_1"
        im4.hud.kp_cells = lambda snip: {"kills": np.full((4, 4), 255, dtype=np.uint8)}
        mr4.update("match_start", im4)
        rec4 = FailWindowRec.made[-1]
        entered_fail = rec4.entered.wait(2.0)
        job4 = mr4._starting
        orig_drain = mr4._drain_start

        def drain_then_fail():
            orig_drain()
            mr4._drain_start = orig_drain
            rec4.fail_now.set()
            job4["done"].wait(2.0)

        mr4._drain_start = drain_then_fail
        im4.started, im4.active, im4.pending, im4.state = 1, True, True, match_recording.STATE_KNOCKED
        im4.tops = ["top_after_fail"]
        now[0] += 0.3
        window_exc = None
        try:
            mr4.update(None, im4, frame=object())
        except Exception as e:  # noqa: BLE001
            window_exc = e
        now[0] += 0.3
        mr4.update(None, im4)
        cleared_after_fail = mr4.rec is None and mr4.kp_snips == []
        mr4.close(wait=5)
        out[f"后台开录在 _drain_start 后 _follow 前失败：update 不抛异常（exc={window_exc!r}），"
            f"且随后清空 self.rec（cleared={cleared_after_fail}）"] = (
            entered_fail and window_exc is None and cleared_after_fail
            and not any(w.is_alive() for w in mr4.workers)
        )
    finally:
        recorder.find_ffmpeg, recorder.window_capture_has_border = real_find, real_border
    return out


def fail_closed_lock_and_probe_checks(tmp):
    """契约测试：config_lock 超时 fail-closed 不改写配置不启动 OBS；probe 在 IO 期间不持有 _probe_lock 且合并并发探测。"""
    out = {}
    real_write = obs_engine.write_config
    real_launch = obs_engine.launch
    real_quit = obs_engine.quit_obs
    real_lock = obs_engine.config_lock
    real_start_sec = obs_engine.START_SECONDS
    real_probe_sec = obs_engine.PROBE_SECONDS
    real_gpu_for = obs_engine.gpu_for
    real_find_window = recorder.find_window
    real_border = recorder.window_capture_has_border
    wrote = []
    launched = []

    try:
        obs_engine.START_SECONDS = 0.2
        obs_engine.PROBE_SECONDS = 0.2
        obs_engine.config_lock = lambda folder, timeout=0.2: real_lock(folder, timeout=min(timeout, 0.2))
        obs_engine.write_config = lambda *a, **k: wrote.append(1)
        obs_engine.launch = lambda *a, **k: launched.append(1) or SimpleNamespace(poll=lambda: None, pid=0)
        obs_engine.quit_obs = lambda *a, **k: None
        obs_engine.gpu_for = lambda *a, **k: (0, "GPU", "nvenc")
        recorder.find_window = lambda *a, **k: None
        recorder.window_capture_has_border = lambda: False

        busy_dir = tmp / "busy_obs"
        busy_key = str(busy_dir.resolve())
        obs_engine._probed.pop(busy_key, None)
        obs_engine._probe_tries.pop(busy_key, None)
        probe_logs = []

        with real_lock(busy_dir, timeout=1) as held:
            probe_res = obs_engine.probe(busy_dir, log=probe_logs.append, timeout=0.2)
            # 冷缓存开录应 fail-closed
            rec_cold = obs_engine.EmbeddedRecording(
                "ffmpeg.exe", match_recording.options_from({}), tmp / "rec_cold",
                log=lambda *_: None, obs_dir=busy_dir,
            )
            try:
                rec_cold.start()
                cold_err = ""
            except recorder.RecordingUnavailable as e:
                cold_err = str(e)
            # 即使编码器已缓存，开录抢不到 config_lock 也必须 fail-closed
            obs_engine._probed[busy_key] = {
                "encoders": ["obs_nvenc_h264_tex", "obs_x264"], "driver": None,
                "started": True, "nvenc": None, "retry": False, "loaded": None,
            }
            rec_warm = obs_engine.EmbeddedRecording(
                "ffmpeg.exe", match_recording.options_from({}), tmp / "rec_warm",
                log=lambda *_: None, obs_dir=busy_dir,
            )
            rec_warm._check_device = lambda opts: None
            try:
                rec_warm.start()
                warm_err = ""
            except recorder.RecordingUnavailable as e:
                warm_err = str(e)
            # MicCheck 抢不到 config_lock 也必须 fail-closed
            mic = obs_engine.MicCheck(busy_dir, tmp / "mic_busy", 0.5)
            mic.run()
        obs_engine._probed.pop(busy_key, None)
        out[f"config_lock 超时 fail-closed：probe / EmbeddedRecording.start / MicCheck 均不写配置不启动 OBS"
            f"（wait={obs_engine.LOCK_SECONDS}s, wrote={len(wrote)}, launched={len(launched)}, cold={cold_err!r}, warm={warm_err!r}, mic={mic.state}）"] = (
            held is True and obs_engine.LOCK_SECONDS >= max(real_probe_sec, real_start_sec)
            and not hasattr(obs_engine, "LOCK_WAIT_SECONDS")
            and wrote == [] and launched == []
            and probe_res["started"] is False and probe_res["encoders"] == [] and probe_res.get("busy") is True
            and bool(cold_err) and bool(warm_err) and mic.state == "error" and bool(mic.error)
        )

        # 验证持锁 >5s 但 <60s 后释放时，probe() 与 EmbeddedRecording.start() 均能排队拿到锁并正常执行
        obs_engine.config_lock = real_lock
        obs_engine.START_SECONDS = real_start_sec
        obs_engine.PROBE_SECONDS = real_probe_sec
        wait_probe_dir = tmp / "wait_probe_obs"
        wait_start_dir = tmp / "wait_start_obs"
        wait_probe_key = str(wait_probe_dir.resolve())
        wait_start_key = str(wait_start_dir.resolve())
        obs_engine._probed.pop(wait_probe_key, None)
        obs_engine._probe_tries.pop(wait_probe_key, None)
        obs_engine._probed[wait_start_key] = {
            "encoders": ["obs_nvenc_h264_tex", "obs_x264"], "driver": None,
            "started": True, "nvenc": None, "retry": False, "loaded": None,
        }
        wait_logs_dir = obs_engine.config_dir(wait_probe_dir) / "logs"

        def wait_launch(folder, pipe=None, game_window=None):
            wait_logs_dir.mkdir(parents=True, exist_ok=True)
            (wait_logs_dir / "2026-12-16 10-00-00.txt").write_text(SAMPLE_LOG, encoding="utf-8")
            return SimpleNamespace(poll=lambda: None, pid=0)

        obs_engine.launch = wait_launch
        both_held = threading.Event()
        wait_res = {"probe": None, "probe_dt": 0.0, "start_err": None, "start_dt": 0.0}

        def hold_over_5s():
            with real_lock(wait_probe_dir, timeout=1) as h1, real_lock(wait_start_dir, timeout=1) as h2:
                if h1 and h2:
                    both_held.set()
                    time.sleep(5.2)

        def run_wait_probe():
            t0 = time.monotonic()
            wait_res["probe"] = obs_engine.probe(wait_probe_dir, log=lambda *_: None, timeout=5)
            wait_res["probe_dt"] = time.monotonic() - t0

        rec_wait = obs_engine.EmbeddedRecording(
            "ffmpeg.exe", match_recording.options_from({}), tmp / "rec_wait",
            log=lambda *_: None, obs_dir=wait_start_dir,
        )
        rec_wait._capture = lambda pid: {
            "mode": "monitor", "spec": None, "size": (1920, 1080), "monitor_id": "MON", "gpu": "nvenc", "prefer": None,
        }
        rec_wait._check_device = lambda opts: None
        rec_wait._open = lambda logs, front, game, check: ({"started_at": time.time()}, set())
        rec_wait._version = lambda logs, before: "33.0"
        rec_wait._check_window = lambda: None
        rec_wait._log_load = lambda: None
        rec_wait._note_focus = lambda status: None

        def run_wait_start():
            t0 = time.monotonic()
            try:
                rec_wait.start()
                wait_res["start_err"] = ""
            except Exception as e:  # noqa: BLE001
                wait_res["start_err"] = str(e)
            wait_res["start_dt"] = time.monotonic() - t0

        th_hold = threading.Thread(target=hold_over_5s)
        th_probe = threading.Thread(target=run_wait_probe)
        th_start = threading.Thread(target=run_wait_start)
        th_hold.start()
        locked_both = both_held.wait(2.0)
        th_probe.start()
        th_start.start()
        th_hold.join(10)
        th_probe.join(15)
        th_start.join(15)
        obs_engine._probed.pop(wait_probe_key, None)
        obs_engine._probed.pop(wait_start_key, None)
        out[f"config_lock 持锁 >5s 后释放：probe（{wait_res['probe_dt']:.1f}s）与 EmbeddedRecording.start（{wait_res['start_dt']:.1f}s）"
            f"均排队成功且不误报占用（err={wait_res['start_err']!r}）"] = (
            locked_both and wait_res["probe_dt"] >= 5.0 and wait_res["start_dt"] >= 5.0
            and wait_res["probe"] is not None and wait_res["probe"]["started"] is True
            and not wait_res["probe"].get("busy")
            and "obs_nvenc_h264_tex" in wait_res["probe"]["encoders"]
            and wait_res["start_err"] == "" and hasattr(rec_wait, "t0")
        )

        # 验证 probe 在 OBS IO 期间不持有 _probe_lock，且并发进程内 probe 合并为一次启动
        obs_engine.config_lock = real_lock
        conc_dir = tmp / "conc_obs"
        conc_key = str(conc_dir.resolve())
        obs_engine._probed.pop(conc_key, None)
        obs_engine._probe_tries.pop(conc_key, None)
        logs_dir = obs_engine.config_dir(conc_dir) / "logs"
        in_io = threading.Event()
        release_io = threading.Event()
        conc_launches = []
        lock_free = []

        def slow_launch(folder, pipe=None, game_window=None):
            conc_launches.append(1)
            got_lock = obs_engine._probe_lock.acquire(blocking=False)
            lock_free.append(got_lock)
            if got_lock:
                obs_engine._probe_lock.release()
            in_io.set()
            release_io.wait(3.0)
            logs_dir.mkdir(parents=True, exist_ok=True)
            (logs_dir / "2026-12-15 10-00-00.txt").write_text(SAMPLE_LOG, encoding="utf-8")
            return SimpleNamespace(poll=lambda: None, pid=0)

        obs_engine.launch = slow_launch
        results = [None, None]
        t1 = threading.Thread(target=lambda: results.__setitem__(0, obs_engine.probe(conc_dir, log=lambda *_: None, timeout=5)))
        t2 = threading.Thread(target=lambda: results.__setitem__(1, obs_engine.probe(conc_dir, log=lambda *_: None, timeout=5)))
        t1.start()
        entered = in_io.wait(2.0)
        t2.start()
        time.sleep(0.05)
        release_io.set()
        t1.join(5)
        t2.join(5)
        out[f"probe 在 OBS IO 期间释放 _probe_lock 且并发探测单飞合并"
            f"（entered={entered}, lock_free={lock_free}, launches={len(conc_launches)}）"] = (
            entered and lock_free == [True] and len(conc_launches) == 1
            and results[0] is not None and results[1] is not None
            and "obs_nvenc_h264_tex" in results[0]["encoders"]
            and results[0]["encoders"] == results[1]["encoders"]
        )
    finally:
        obs_engine.write_config = real_write
        obs_engine.launch = real_launch
        obs_engine.quit_obs = real_quit
        obs_engine.config_lock = real_lock
        obs_engine.START_SECONDS = real_start_sec
        obs_engine.PROBE_SECONDS = real_probe_sec
        obs_engine.gpu_for = real_gpu_for
        recorder.find_window = real_find_window
        recorder.window_capture_has_border = real_border
    return out


def recover_checks(tmp, ffmpeg, sample):
    """Evo 崩了以后：_recording_obs 里 OBS 录到一半的文件。sample：一段真的 MP4（真录那段）。"""
    out = {}
    out_dir = tmp / "收尾"
    left = out_dir / obs_engine.TEMP_DIR_NAME
    left.mkdir(parents=True)
    old = left / "2026-11-29 22-10-05.mp4"
    shutil.copy2(sample, old)
    empty = left / "2026-11-29 23-00-00.mp4"
    empty.write_bytes(b"")
    os.utime(old, (time.time() - 3600, time.time() - 3600))
    os.utime(empty, (time.time() - 3600, time.time() - 3600))
    cutoff = time.time()
    time.sleep(0.1)  # Windows 记文件时间的钟约 15 毫秒走一格：紧接着写的文件可能记得比 cutoff 还早（真录时 OBS 要启动一两秒才写）
    current = left / "2026-11-30 21-00-00.mp4"  # 这一局正在写的（开录以后才改过）
    shutil.copy2(sample, current)
    os.utime(current, None)  # copy2 连修改时间一起复制了：改成现在
    logs = []
    done = obs_engine.recover_leftovers(ffmpeg, out_dir, log=logs.append, before=cutoff)
    made = out_dir / "2026-11" / "2026-11-29_221005_未完成.mp4"
    meta = json.loads(made.with_suffix(".json").read_text(encoding="utf-8")) if made.exists() else {}
    out[f"Evo 崩了以后：上次录到一半的转成 MP4（{[p.name for p in done]}），名字照开始的时刻加'_未完成'，有 .json、缩略图；"
        f"空文件删掉；这一局正在写的不动（{logs}）"] = (
        done == [made] and made.exists() and meta.get("obs", {}).get("unfinished") is True and meta.get("duration")
        and made.with_suffix(".jpg").exists() and not old.exists() and not empty.exists() and current.exists())
    return out


def mic_checks(tmp):
    """测试麦克风（真用内置 OBS 录 1 秒默认麦克风；没有麦克风也照样录一段没声音的）。"""
    out = {}
    obs_dir = obs_engine.find_dir()
    seen = []
    check = obs_engine.MicCheck(obs_dir, tmp / "mic", 1.0)
    check.start()
    t0 = time.monotonic()
    while check.is_alive() and time.monotonic() - t0 < 30:
        seen.append(check.status()["state"])
        time.sleep(0.05)
    check.join(5)
    states = [s for i, s in enumerate(seen) if i == 0 or s != seen[i - 1]]
    info = recorder.run_ffmpeg(recorder.find_ffmpeg(), ["-i", str(check.path)])[1] if check.path else ""
    out[f"测试麦克风：先在准备（OBS 启动）、再录、录完（{states}），文件里有一条声音（{check.error or 'MP4'}）"] = (
        states[:1] == ["starting"] and "recording" in states and check.state == "done" and check.path is not None
        and len(re.findall(r"Stream #0:\d+.*?: Audio", info)) == 1)
    return out


def outside_connections(pid):
    """这个进程连过的不是本机的地址（netstat）。"""
    text = subprocess.run(["netstat", "-ano"], capture_output=True, text=True, errors="replace").stdout
    addrs = [line.split()[2] for line in text.splitlines() if line.strip().endswith(f" {pid}") and len(line.split()) >= 5]
    return [a for a in addrs if not a.startswith(("127.0.0.1", "[::1]", "0.0.0.0", "[::]", "*"))]


HIDDEN_WINDOWS = r"""
import ctypes, ctypes.wintypes as wt, sys, time
u = ctypes.windll.user32
u.CreateWindowExW.restype = wt.HWND
u.CreateWindowExW.argtypes = [wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                              ctypes.c_int, wt.HWND, wt.HMENU, wt.HINSTANCE, wt.LPVOID]
a = u.CreateWindowExW(0x40000, "STATIC", "OBS 33.0.1 - 便携模式 - 配置文件: Evo - 场景: Evo", 0x00CF0000, 0, 0, 300, 200,
                      None, None, None, None)
b = u.CreateWindowExW(0x40000, "STATIC", "别的窗口", 0x00CF0000, 0, 0, 300, 200, None, None, None, None)
print(a, b, flush=True)
msg = wt.MSG()
end = time.monotonic() + 20
while time.monotonic() < end:  # 像 OBS（Qt）一样处理窗口消息；argv[1] 是 busy 时不处理（像 OBS 加载时主线程忙）
    while sys.argv[1] != "busy" and u.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):
        u.DispatchMessageW(ctypes.byref(msg))
    time.sleep(0.01)
"""


def calm_checks():
    """内置 OBS 启动收尾时让它藏着的主窗口要前台（反馈版 #26）：玩家在打游戏时 Windows 改成在任务栏上闪它，任务栏一直盖在
    无边框全屏的游戏上。calm_obs_windows 把它的主窗口设成工具窗口（任务栏上没有它）、让它别闪。用一个进程开两个藏着的窗口
    （一个标题像 OBS 的主窗口）试：只动像 OBS 主窗口的那个。"""
    base = getattr(sys, "_base_executable", sys.executable)
    child = subprocess.Popen([base, "-c", HIDDEN_WINDOWS, "pump"], stdout=subprocess.PIPE, text=True)
    busy = subprocess.Popen([base, "-c", HIDDEN_WINDOWS, "busy"], stdout=subprocess.PIPE, text=True)
    try:
        main_win, other = (int(v) for v in child.stdout.readline().split())
        busy.stdout.readline()
        result = obs_engine.calm_obs_windows(child.pid, None, seconds=1.2)
        time.sleep(0.2)
        ex_main = obs_engine._user32.GetWindowLongPtrW(main_win, obs_engine.GWL_EXSTYLE)
        ex_other = obs_engine._user32.GetWindowLongPtrW(other, obs_engine.GWL_EXSTYLE)
        quick = time.monotonic()
        obs_engine.calm_obs_windows(child.pid, None, seconds=5, alive=lambda: False)
        quick = time.monotonic() - quick
        stuck = time.monotonic()
        on_busy = obs_engine.calm_obs_windows(busy.pid, None, seconds=1.2)
        stuck = time.monotonic() - stuck
    finally:
        child.kill()
        busy.kill()
    tool = obs_engine.WS_EX_TOOLWINDOW
    return {f"任务栏别闪（#26）：像 OBS 主窗口的那个设成工具窗口、去掉'放上任务栏'，每秒让它别闪（{result}）；别的窗口不动；"
            f"OBS 退出了马上不看（{quick:.2f} 秒）；OBS 主线程忙着不处理消息时也不卡住（{stuck:.2f} 秒，{on_busy}）": (
                result["tool"] == 1 and 1 <= result["stopped"] <= 2 and result["restored"] == 0
                and ex_main & tool and not ex_main & obs_engine.WS_EX_APPWINDOW
                and not ex_other & tool and ex_other & obs_engine.WS_EX_APPWINDOW and quick < 0.5
                and stuck < 2.5 and on_busy["tool"] == 1)}


def hook_free_checks():
    """精简版 OBS 里没有"游戏采集"（注入游戏）用的文件（2026-12-01 用户定的，R-01 审核；tools/obs_lite.py 的 DROP_HOOK）：
    graphics-hook、inject-helper、get-graphics-offsets、Vulkan 层的清单。BUILD.txt 里写着去掉了。没有 dist/obs 就跳过。"""
    obs_dir = obs_engine.find_dir()
    if obs_dir is None:
        return {}
    patterns = ("graphics-hook*", "inject-helper*", "get-graphics-offsets*", "obs-vulkan*")
    found = sorted(str(p.relative_to(obs_dir)) for pattern in patterns for p in obs_dir.rglob(pattern)
                   if "config" not in p.relative_to(obs_dir).parts)
    build = (obs_dir / "BUILD.txt").read_text(encoding="utf-8") if (obs_dir / "BUILD.txt").is_file() else ""
    return {f"精简版 OBS 里没有游戏采集（注入游戏）用的文件（{found or '没有'}），BUILD.txt 写着去掉了，win-capture 本身还在": (
        found == [] and "游戏采集" in build and "graphics-hook64.dll" in build
        and (obs_dir / "core" / "win-capture" / "win-capture.dll").is_file())}


def real_checks(tmp):
    out = {}
    obs_dir = obs_engine.find_dir()
    ffmpeg = recorder.find_ffmpeg()
    if obs_dir is None or ffmpeg is None:
        print("  （没有精简版 OBS（先运行 python tools/obs_lite.py）或 ffmpeg：跳过真录的那些）")
        return out
    rules = recorder.load_rules()
    available = obs_engine.available_encoders(obs_dir, log=print)
    if obs_engine.pick_encoder(rules, "h264", available)[1] is None:
        print(f"  （这台电脑的 OBS 没有显卡编码器（{available}）：跳过真录的那些）")
        return out
    crashes = obs_engine.config_dir(obs_dir) / "crashes"
    before = set(crashes.glob("*")) if crashes.exists() else set()
    out_dir = tmp / "录像"
    logs = []
    rec = obs_engine.EmbeddedRecording(ffmpeg, recorder.Options(source="desktop", size="1080p", fps=60, audio=True,
                                                                audio_source="system", mic=True),
                                       out_dir, log=logs.append, rules=rules, obs_dir=obs_dir)
    rec.start(None)
    proc = rec.proc
    windows = obs_engine.windows_of(proc.pid, visible_only=True)
    mains = [h for h in obs_engine.windows_of(proc.pid) if obs_engine._title(h).startswith("OBS ")]
    tool = [bool(obs_engine._user32.GetWindowLongPtrW(h, obs_engine.GWL_EXSTYLE) & obs_engine.WS_EX_TOOLWINDOW) for h in mains]
    focus = rec._ask("status")
    calm = [(bool(obs_engine._user32.GetWindowLongPtrW(h, obs_engine.GWL_EXSTYLE) & 0x08000000),  # WS_EX_NOACTIVATE
             bool(obs_engine._user32.IsWindowEnabled(h))) for h in mains]
    time.sleep(0.5)
    rec.mark("knocked")
    away = outside_connections(proc.pid)
    time.sleep(1.5)
    rec.poll()
    mp4 = rec.finish({"mode": "测试"})
    meta = json.loads(mp4.with_suffix(".json").read_text(encoding="utf-8")) if mp4 else {}
    info = recorder.run_ffmpeg(ffmpeg, ["-i", str(mp4)])[1] if mp4 else ""
    video = re.search(r"Video: (\w+).*?, (\d+x\d+).*?, ([\d.]+) fps", info)
    t = (meta.get("events") or [{}])[0].get("t")
    out[f"真录整个主显示器 2 秒：MP4 在月份文件夹里（{mp4 and mp4.relative_to(out_dir)}），{video and video.groups()}，"
        f"时长 {meta.get('duration')} 秒；日志写明内置 OBS（{logs[:1]}）"] = (
        mp4 is not None and mp4.parent.parent == out_dir and video is not None and video.group(1) == "h264"
        and video.group(2) == "1920x1080" and float(video.group(3)) == 60 and 1.5 < (meta.get("duration") or 0) < 3.5
        and any("内置 OBS" in line and "开始" in line for line in logs))
    out["录好的 MP4 旁边的 .json、.jpg 是隐藏文件（反馈版 #12）"] = (
        mp4 is not None and recorder.is_hidden(mp4.with_suffix(".json")) and recorder.is_hidden(mp4.with_suffix(".jpg")))
    out[f".json：写着内置 OBS、编码器、码率、整个屏幕、三条音轨；倒地在 {t} 秒（应约 0.5）"] = (
        meta.get("options", {}).get("engine") == "obs" and meta.get("obs", {}).get("embedded") is True
        and meta.get("encoder") in rules["obs_encoders"]["h264"] and meta.get("bitrate") and t is not None and 0.3 < t < 1.2
        and meta.get("options", {}).get("source") == "desktop" and meta.get("audio") == {"tracks": ["mix", "system", "mic"]})
    audio = re.findall(r"Stream #0:\d+.*?: Audio: .*", info)
    titles = [t.strip() for t in re.findall(r"handler_name\s*: (.+)", info)[1:]]  # 第一个是画面（OBS Video Handler）
    out[f"MP4 里三条音轨写着名字（{titles}），只有第 1 条是默认（{['default' in a for a in audio]}；OBS 录的原来每条都叫"
        f" OBS Audio Handler、都是默认）"] = (
        titles == ["混音", "电脑上所有的声音", "麦克风"] and ["(default)" in a for a in audio] == [True, False, False])
    out[f"开始录时内置 OBS 藏着的主窗口已经设成工具窗口（任务栏上没有它、不会一直闪，#26；{tool}）"] = tool == [True]
    out[f"控制插件在 OBS 加载完时把主窗口设成不接受激活、禁用（要不到前台，2026-12-01 用户碰到 Apex 被切到后台；"
        f"{calm}），status 里报着拿走前台的次数（{ {k: focus.get(k) for k in ('fg_taken', 'fg_returned', 'noactivate')} }）"] = (
        calm == [(True, False)] and focus.get("noactivate") is True and "fg_taken" in focus and "fg_returned" in focus)
    want = obs_engine.adapter_for(obs_engine.monitor_of(None))
    out[f"内置 OBS 用的是接着主显示器的那块显卡（Evo 挑的 {want}，OBS 日志里 {rec.gpu}），开录日志、.json 里写着"] = (
        want[1] is not None and rec.gpu == want[1].strip() and any(f"显卡 {rec.gpu}" in line for line in logs)
        and meta.get("obs", {}).get("gpu") == rec.gpu)
    out[f"全程看不到 OBS（窗口 {windows}）；内置 OBS 不连外网（{away or '没有'}）；录完 OBS 关了、临时文件夹清空、没有崩溃报告"] = (
        windows == [] and away == [] and proc.poll() is not None
        and not list((out_dir / obs_engine.TEMP_DIR_NAME).glob("*"))
        and (set(crashes.glob("*")) if crashes.exists() else set()) == before)

    logs = []
    rec = obs_engine.EmbeddedRecording(ffmpeg, recorder.Options(source="desktop", size="720p", fps=30, audio=False),
                                       out_dir, log=logs.append, rules=rules, obs_dir=obs_dir)
    rec.start(None)
    time.sleep(7)  # OBS 每隔几秒才往文件里写一次（混合 MP4 的一段）：录 2.5 秒就没了的话文件还是空的
    rec.proc.kill()  # OBS 没了（崩了、被结束）
    rec.proc.wait(5)
    rec._next_status = 0
    t0 = time.monotonic()
    rec.poll()
    mp4 = rec.finish({})
    took = time.monotonic() - t0
    out[f"录到一半 OBS 没了：问状态时发现、日志说一次（{[l for l in logs if '不录了' in l]}），不卡住（{took:.1f} 秒），"
        f"录到的那段照常收（{mp4 and mp4.name}）"] = (
        rec.lost and sum("不录了" in line for line in logs) == 1 and took < 15 and mp4 is not None)
    if mp4:
        out.update(recover_checks(tmp, ffmpeg, mp4))
    out.update(mic_checks(tmp))
    return out


def cancellable_start_checks(tmp):
    """单测：EmbeddedRecording.start(..., cancel=event) 在 _begin() / _check_window() 等待阶段收到取消后提前退出并终止子进程。"""
    out = {}
    real_probe = obs_engine.probe
    real_write = obs_engine.write_config
    real_launch = obs_engine.launch
    real_quit = obs_engine.quit_obs
    real_start_sec = obs_engine.START_SECONDS
    real_check_sec = obs_engine.CAPTURE_CHECK_SECONDS
    try:
        obs_engine.START_SECONDS = 5.0
        obs_engine.CAPTURE_CHECK_SECONDS = 5.0
        obs_engine.probe = lambda *a, **k: {
            "encoders": ["obs_nvenc_h264_tex", "obs_x264"], "driver": None,
            "started": True, "nvenc": None, "retry": False, "loaded": None,
        }
        obs_engine.write_config = lambda *a, **k: None

        class FakeProc:
            def __init__(self):
                self.pid = 4242
                self.returncode = None

            def poll(self):
                return self.returncode

            def kill(self):
                self.returncode = 1

            def wait(self, timeout=None):
                return self.returncode

        launched = threading.Event()
        quitted = []
        proc = FakeProc()

        def fake_launch(*a, **k):
            launched.set()
            return proc

        def fake_quit(p, wait=None):
            quitted.append(p)
            if p is not None:
                p.kill()

        obs_engine.launch = fake_launch
        obs_engine.quit_obs = fake_quit

        # 1. _begin() 轮询期间取消：不等满 START_SECONDS，立即终止子进程且不写 t0
        obs_dir = tmp / "cancel_obs"
        obs_dir.mkdir(parents=True, exist_ok=True)
        logs = []
        rec = obs_engine.EmbeddedRecording(
            "ffmpeg.exe", match_recording.options_from({}), tmp / "cancel_out",
            log=logs.append, obs_dir=obs_dir,
        )
        rec._capture = lambda pid: {
            "mode": "monitor", "spec": None, "size": (1920, 1080), "monitor_id": "MON", "gpu": "nvenc", "prefer": None,
        }
        rec._check_device = lambda opts: None
        rec._ask = lambda cmd, timeout=2.0: (_ for _ in ()).throw(obs_engine.PipeError("booting"))

        cancel_ev = threading.Event()
        err = []

        def run_start():
            try:
                rec.start(None, cancel=cancel_ev)
            except Exception as e:  # noqa: BLE001
                err.append(e)

        t0 = time.monotonic()
        th = threading.Thread(target=run_start)
        th.start()
        did_launch = launched.wait(2.0)
        cancel_ev.set()
        th.join(5.0)
        dt_begin = time.monotonic() - t0
        out[f"EmbeddedRecording.start 在 _begin() 收到 cancel 后提前退出并终止子进程（{dt_begin * 1000:.1f}ms, err={err}）"] = (
            did_launch and not th.is_alive() and dt_begin < 1.0 and not err
            and proc in quitted and proc.poll() is not None and not hasattr(rec, "t0")
            and not any("开始" in line for line in logs)
        )

        # 2. _check_window() 轮询期间取消：不等满 CAPTURE_CHECK_SECONDS，立即终止子进程且不 swap
        quitted.clear()
        proc2 = FakeProc()
        rec2 = obs_engine.EmbeddedRecording(
            "ffmpeg.exe", match_recording.options_from({}), tmp / "cancel_win",
            log=lambda *_: None, obs_dir=obs_dir,
        )
        rec2.proc = proc2
        rec2.capture_mode = "window"
        swapped = []
        asked_once = threading.Event()

        def fake_ask_win(cmd, timeout=2.0):
            if cmd.startswith("size "):
                asked_once.set()
                return {"width": 0}
            if cmd.startswith("swap "):
                swapped.append(cmd)
                return {"ok": True}
            return {}

        rec2._ask = fake_ask_win
        cancel_win = threading.Event()
        t0 = time.monotonic()
        th2 = threading.Thread(target=lambda: rec2._check_window(cancel=cancel_win))
        th2.start()
        got_ask = asked_once.wait(2.0)
        cancel_win.set()
        th2.join(5.0)
        dt_win = time.monotonic() - t0
        out[f"EmbeddedRecording._check_window 收到 cancel 后提前退出并终止子进程（{dt_win * 1000:.1f}ms）"] = (
            got_ask and not th2.is_alive() and dt_win < 1.0
            and proc2 in quitted and proc2.poll() is not None and swapped == []
        )
    finally:
        obs_engine.probe = real_probe
        obs_engine.write_config = real_write
        obs_engine.launch = real_launch
        obs_engine.quit_obs = real_quit
        obs_engine.START_SECONDS = real_start_sec
        obs_engine.CAPTURE_CHECK_SECONDS = real_check_sec
    return out


def hdr_sdr_white_checks(tmp):
    """HDR SDR 白点亮度同步契约测试：DisplayConfig 查询、24H2 ACM 区分、多屏匹配与 EmbeddedRecording 全路径。"""
    out = {}
    rules = recorder.load_rules()
    real_windll = ctypes.WinDLL

    class FakeUser32:
        def __init__(self, displays):
            self.displays = displays

        def GetMonitorInfoW(self, hmon, lpmi):
            key = hmon.value if hasattr(hmon, "value") else int(hmon)
            disp = self.displays.get(key)
            if not disp:
                return 0
            mi = ctypes.cast(lpmi, ctypes.POINTER(obs_engine.MONITORINFOEXW)).contents
            mi.szDevice = disp["sz_device"]
            return 1

        def GetDisplayConfigBufferSizes(self, flags, p_paths, p_modes):
            if flags != obs_engine.QDC_ONLY_ACTIVE_PATHS:
                return 87
            n = len(self.displays)
            ctypes.cast(p_paths, ctypes.POINTER(ctypes.c_uint32)).contents.value = n
            ctypes.cast(p_modes, ctypes.POINTER(ctypes.c_uint32)).contents.value = n * 2
            return 0

        def QueryDisplayConfig(self, flags, p_paths, p_path_arr, p_modes, p_mode_arr, p_topo):
            n = ctypes.cast(p_paths, ctypes.POINTER(ctypes.c_uint32)).contents.value
            arr = ctypes.cast(p_path_arr, ctypes.POINTER(obs_engine.DISPLAYCONFIG_PATH_INFO * n)).contents
            for i, disp in enumerate(self.displays.values()):
                if i >= n:
                    break
                arr[i].sourceAdapter = obs_engine.LUID(disp["src_luid"][0], disp["src_luid"][1])
                arr[i].sourceId = disp["src_id"]
                arr[i].targetAdapter = obs_engine.LUID(disp["tgt_luid"][0], disp["tgt_luid"][1])
                arr[i].targetId = disp["tgt_id"]
            return 0

        def DisplayConfigGetDeviceInfo(self, p_info):
            hdr = ctypes.cast(p_info, ctypes.POINTER(obs_engine.DISPLAYCONFIG_DEVICE_INFO_HEADER)).contents
            aid = (hdr.adapterId.LowPart, hdr.adapterId.HighPart)
            if hdr.type == obs_engine.DISPLAYCONFIG_DEVICE_INFO_GET_SOURCE_NAME:
                if hdr.size != ctypes.sizeof(obs_engine.DISPLAYCONFIG_SOURCE_DEVICE_NAME):
                    return 122
                for disp in self.displays.values():
                    if disp["src_luid"] == aid and disp["src_id"] == hdr.id:
                        src = ctypes.cast(p_info, ctypes.POINTER(obs_engine.DISPLAYCONFIG_SOURCE_DEVICE_NAME)).contents
                        src.viewGdiDeviceName = disp["view_device"]
                        return 0
                return 1168
            for disp in self.displays.values():
                if disp["tgt_luid"] != aid or disp["tgt_id"] != hdr.id:
                    continue
                if hdr.type == obs_engine.DISPLAYCONFIG_DEVICE_INFO_GET_ADVANCED_COLOR_INFO_2:
                    if hdr.size != ctypes.sizeof(obs_engine.DISPLAYCONFIG_GET_ADVANCED_COLOR_INFO_2):
                        return 122
                    if not disp.get("v2_ok", True):
                        return 50
                    c2 = ctypes.cast(p_info, ctypes.POINTER(obs_engine.DISPLAYCONFIG_GET_ADVANCED_COLOR_INFO_2)).contents
                    c2.value = disp.get("v2_value", 0)
                    c2.activeColorMode = disp.get("active_mode", 0)
                    return 0
                if hdr.type == obs_engine.DISPLAYCONFIG_DEVICE_INFO_GET_ADVANCED_COLOR_INFO:
                    if hdr.size != ctypes.sizeof(obs_engine.DISPLAYCONFIG_GET_ADVANCED_COLOR_INFO):
                        return 122
                    if not disp.get("v1_ok", True):
                        return 50
                    c1 = ctypes.cast(p_info, ctypes.POINTER(obs_engine.DISPLAYCONFIG_GET_ADVANCED_COLOR_INFO)).contents
                    c1.value = disp.get("v1_value", 0)
                    return 0
                if hdr.type == obs_engine.DISPLAYCONFIG_DEVICE_INFO_GET_SDR_WHITE_LEVEL:
                    if hdr.size != ctypes.sizeof(obs_engine.DISPLAYCONFIG_SDR_WHITE_LEVEL):
                        return 122
                    if not disp.get("white_ok", True):
                        return 50
                    w = ctypes.cast(p_info, ctypes.POINTER(obs_engine.DISPLAYCONFIG_SDR_WHITE_LEVEL)).contents
                    w.SDRWhiteLevel = disp.get("raw_white", 0)
                    return 0
            return 1168

    try:
        # 1. Win11 24H2+ HDR 开启 vs 自动颜色管理 SDR 不误判
        displays_24h2 = {
            101: {"sz_device": r"\\.\DISPLAY1", "view_device": r"\\.\DISPLAY1",
                  "src_luid": (10, 0), "src_id": 1, "tgt_luid": (10, 0), "tgt_id": 100,
                  "v2_ok": True, "v2_value": 0x23, "active_mode": 2, "raw_white": 1950},
            102: {"sz_device": r"\\.\DISPLAY2", "view_device": r"\\.\DISPLAY2",
                  "src_luid": (10, 0), "src_id": 2, "tgt_luid": (10, 0), "tgt_id": 200,
                  "v2_ok": True, "v2_value": 0x03, "active_mode": 1, "v1_value": 3, "raw_white": 1950},
        }
        ctypes.WinDLL = lambda name, *a, **k: FakeUser32(displays_24h2) if name == "user32" else real_windll(name, *a, **k)
        hdr_24h2 = obs_engine.sdr_white_level(101)
        acm_sdr = obs_engine.sdr_white_level(102)
        out[f"Win11 24H2+ HDR 识别与 ACM 防误判：HDR(1950→{hdr_24h2})，ACM SDR({acm_sdr})"] = (
            hdr_24h2 == 156 and acm_sdr is None
        )

        # 2. Win10 / Win11 <24H2 回退、钳位边界、0 值、错误与多屏大小写匹配
        displays_compat = {
            201: {"sz_device": r"\\.\DISPLAY1", "view_device": r"\\.\DISPLAY1",
                  "src_luid": (20, 0), "src_id": 1, "tgt_luid": (20, 0), "tgt_id": 10,
                  "v2_ok": False, "v1_ok": True, "v1_value": 1, "raw_white": 2000},
            202: {"sz_device": r"\\.\DISPLAY2", "view_device": r"\\.\display2",
                  "src_luid": (30, 0), "src_id": 2, "tgt_luid": (30, 0), "tgt_id": 20,
                  "v2_ok": False, "v1_ok": True, "v1_value": 3, "raw_white": 3000},
            203: {"sz_device": r"\\.\DISPLAY3", "view_device": r"\\.\DISPLAY3",
                  "src_luid": (30, 0), "src_id": 3, "tgt_luid": (30, 0), "tgt_id": 30,
                  "v2_ok": False, "v1_ok": True, "v1_value": 3, "raw_white": 1000},
            204: {"sz_device": r"\\.\DISPLAY4", "view_device": r"\\.\DISPLAY4",
                  "src_luid": (30, 0), "src_id": 4, "tgt_luid": (30, 0), "tgt_id": 40,
                  "v2_ok": False, "v1_ok": True, "v1_value": 3, "raw_white": 500},
            205: {"sz_device": r"\\.\DISPLAY5", "view_device": r"\\.\DISPLAY5",
                  "src_luid": (30, 0), "src_id": 5, "tgt_luid": (30, 0), "tgt_id": 50,
                  "v2_ok": False, "v1_ok": True, "v1_value": 3, "raw_white": 9000},
            206: {"sz_device": r"\\.\DISPLAY6", "view_device": r"\\.\DISPLAY6",
                  "src_luid": (30, 0), "src_id": 6, "tgt_luid": (30, 0), "tgt_id": 60,
                  "v2_ok": False, "v1_ok": True, "v1_value": 3, "raw_white": 0},
            207: {"sz_device": r"\\.\DISPLAY7", "view_device": r"\\.\DISPLAY7",
                  "src_luid": (30, 0), "src_id": 7, "tgt_luid": (30, 0), "tgt_id": 70,
                  "v2_ok": False, "v1_ok": True, "v1_value": 3, "white_ok": False},
        }
        ctypes.WinDLL = lambda name, *a, **k: FakeUser32(displays_compat) if name == "user32" else real_windll(name, *a, **k)
        sdr_dis = obs_engine.sdr_white_level(201)
        hdr_disp2 = obs_engine.sdr_white_level(202)
        hdr_min = obs_engine.sdr_white_level(203)
        hdr_low_clamp = obs_engine.sdr_white_level(204)
        hdr_high_clamp = obs_engine.sdr_white_level(205)
        hdr_zero = obs_engine.sdr_white_level(206)
        hdr_fail = obs_engine.sdr_white_level(207)
        luid_disp2 = obs_engine.screen_luid(202)
        falsy_none = obs_engine.sdr_white_level(0) is None and obs_engine.sdr_white_level(None) is None
        ctypes.WinDLL = lambda *a, **k: (_ for _ in ()).throw(AttributeError("non-windows"))
        attr_none = obs_engine.sdr_white_level(202) is None
        ctypes.WinDLL = lambda *a, **k: (_ for _ in ()).throw(OSError("win32-fail"))
        os_none = obs_engine.sdr_white_level(202) is None
        out[f"旧版回退、钳位与多屏匹配：DISPLAY1={sdr_dis}，DISPLAY2={hdr_disp2}(luid={luid_disp2})，"
            f"min={hdr_min}，clamp=({hdr_low_clamp},{hdr_high_clamp})，zero={hdr_zero}，fail={hdr_fail}"] = (
            sdr_dis is None and hdr_disp2 == 240 and luid_disp2 == 30
            and hdr_min == 80 and hdr_low_clamp == 80 and hdr_high_clamp == 480
            and hdr_zero is None and hdr_fail is None and falsy_none and attr_none and os_none
        )
    finally:
        ctypes.WinDLL = real_windll

    # 3. make_plan / write_config 纯函数与非法值过滤
    base_cap = {"mode": "window", "spec": "Apex:Respawn001:r5apex_dx12.exe", "size": (1920, 1080), "monitor_id": "MON"}
    opts = recorder.Options(source="window", size="1080p", fps=60, audio=False)
    invalid_vals = (True, False, 0, 79, 481, 999, "156", 156.0, None)
    invalid_ok = all(
        obs_engine.make_plan(rules, opts, "obs_nvenc_h264_tex", {**base_cap, "sdr_white_level": bad}, tmp / "inv")["sdr_white_level"] is None
        for bad in invalid_vals
    )
    bad_ini_dir = tmp / "obs_bad_white"
    obs_engine.write_config(bad_ini_dir, {**obs_engine.make_plan(rules, opts, "obs_nvenc_h264_tex", base_cap, tmp / "inv"), "sdr_white_level": True})
    bad_ini = (obs_engine.config_dir(bad_ini_dir) / "basic" / "profiles" / "Evo" / "basic.ini").read_text(encoding="utf-8")
    hdr_plan = obs_engine.make_plan(rules, opts, "obs_nvenc_h264_tex", {**base_cap, "sdr_white_level": 156}, tmp / "hdr")
    hdr_ini_dir = tmp / "obs_hdr_plan"
    obs_engine.write_config(hdr_ini_dir, hdr_plan)
    hdr_ini = (obs_engine.config_dir(hdr_ini_dir) / "basic" / "profiles" / "Evo" / "basic.ini").read_text(encoding="utf-8")
    hdr_scene = json.loads((obs_engine.config_dir(hdr_ini_dir) / "basic" / "scenes" / "Evo.json").read_text(encoding="utf-8"))
    sdr_plan = obs_engine.make_plan(rules, opts, "obs_nvenc_h264_tex", {**base_cap, "sdr_white_level": None}, tmp / "sdr")
    sdr_ini_dir = tmp / "obs_sdr_plan"
    obs_engine.write_config(sdr_ini_dir, sdr_plan)
    sdr_ini = (obs_engine.config_dir(sdr_ini_dir) / "basic" / "profiles" / "Evo" / "basic.ini").read_text(encoding="utf-8")
    out["make_plan 与 write_config：仅写 80–480 纯整数到 ColorRange=Partial 后，SDR 与非法值省略，不写 force_sdr"] = (
        invalid_ok and "SdrWhiteLevel" not in bad_ini
        and hdr_plan["sdr_white_level"] == 156
        and "ColorRange=Partial\nSdrWhiteLevel=156\n\n[Audio]" in hdr_ini
        and all("force_sdr" not in s.get("settings", {}) for s in hdr_scene.get("sources", []))
        and sdr_plan["sdr_white_level"] is None and "SdrWhiteLevel" not in sdr_ini
    )

    # 4. EmbeddedRecording.start() 全路径契约（window / desktop / Win10 回退 / HEVC→H.264 重试 / SDR 对比）
    real = {name: getattr(obs_engine, name) for name in (
        "probe", "adapters", "gpu_luids", "screen_luid", "monitor_of", "primary_monitor", "monitor_device",
        "sdr_white_level", "launch", "quit_obs", "calm_obs_windows", "window_info")}
    real_rec = (recorder.find_window, recorder.window_capture_has_border)
    try:
        obs_engine.probe = lambda *a, **k: {
            "encoders": ["obs_nvenc_hevc_tex", "obs_nvenc_h264_tex", "obs_x264"],
            "started": True, "nvenc": None, "driver": None, "retry": False, "loaded": None,
        }
        obs_engine.adapters = lambda: [(0, "RTX 4070", [111, 222], 0x10DE, 777, 0x2704)]
        obs_engine.gpu_luids = lambda: (777, 777)
        obs_engine.screen_luid = lambda monitor: 777
        obs_engine.monitor_of = lambda hwnd=None: 222 if hwnd else 111
        obs_engine.primary_monitor = lambda: ("MON1", 1920, 1080)
        obs_engine.monitor_device = lambda hmon: ("MON2", 2560, 1440) if hmon == 222 else ("MON1", 1920, 1080)
        obs_engine.window_info = lambda hwnd: ("Apex Legends", "Respawn001", 2560, 1440)
        obs_engine.quit_obs = lambda *a, **k: None
        obs_engine.calm_obs_windows = lambda *a, **k: {}
        recorder.find_window = lambda pid: 999

        def run_case(case_name, source="window", codec="h264", border=False, white_by_mon=None, hevc_fail=False):
            obs_dir = tmp / f"obs_case_{case_name}"
            logs_dir = obs_engine.config_dir(obs_dir) / "logs"
            runs = []

            def fake_launch(folder, pipe=None, game_window=None):
                logs_dir.mkdir(parents=True, exist_ok=True)
                conf = obs_engine.config_dir(folder)
                ini = (conf / "basic" / "profiles" / "Evo" / "basic.ini").read_text(encoding="utf-8")
                scene = json.loads((conf / "basic" / "scenes" / "Evo.json").read_text(encoding="utf-8"))
                enc = re.search(r"RecEncoder=(\S+)", ini).group(1)
                runs.append({"ini": ini, "scene": scene, "encoder": enc, "stopped": False, "started": False})
                (logs_dir / f"2026-12-17 10-00-{len(runs):02d}.txt").write_text(SAMPLE_LOG, encoding="utf-8")
                return SimpleNamespace(poll=lambda: None, pid=0)

            def fake_ask(cmd, timeout=2.0):
                me = runs[-1]
                if cmd.startswith("size "):
                    return {"width": 2560, "height": 1440}
                if cmd == "start":
                    if hevc_fail and "hevc" in me["encoder"]:
                        me["stopped"] = True
                    else:
                        me["started"] = True
                    return {"ok": True}
                if me["stopped"]:
                    return {"ready": True, "active": False, "started_at": 0, "stopped_at": time.time()}
                return {"ready": True, "active": True, "started_at": time.time()} if me["started"] else {"ready": True}

            recorder.window_capture_has_border = lambda: border
            obs_engine.sdr_white_level = lambda mon: (white_by_mon or {}).get(mon)
            obs_engine.launch = fake_launch
            lines = []
            rec = obs_engine.EmbeddedRecording(
                "ffmpeg.exe", recorder.Options(source=source, codec=codec, audio=False),
                tmp / f"rec_case_{case_name}", log=lines.append, rules=rules, obs_dir=obs_dir,
                find_pid_name=lambda pid: "r5apex_dx12.exe",
            )
            rec._ask = fake_ask
            rec.start(apex_pid=1234)
            return runs, lines

        r_win, l_win = run_case("hdr_win", source="window", white_by_mon={222: 156})
        r_desk, l_desk = run_case("hdr_desk", source="desktop", white_by_mon={222: 156})
        r_win10, _ = run_case("hdr_win10", source="window", border=True, white_by_mon={222: 156})
        r_hevc, _ = run_case("hdr_hevc_fb", source="window", codec="hevc", white_by_mon={222: 156}, hevc_fail=True)
        r_sdr, l_sdr = run_case("sdr_win", source="window", white_by_mon={222: None})

        def has_white_and_no_force_sdr(run, level):
            ini_ok = (f"ColorRange=Partial\nSdrWhiteLevel={level}\n" in run["ini"]
                      if level is not None else "SdrWhiteLevel" not in run["ini"])
            no_force = all("force_sdr" not in s.get("settings", {}) for s in run["scene"].get("sources", []))
            return ini_ok and no_force

        out["EmbeddedRecording 全路径：window/desktop/Win10回退/HEVC→H.264重试均写 SdrWhiteLevel=156 且无 force_sdr，SDR 省略"] = (
            len(r_win) == 1 and has_white_and_no_force_sdr(r_win[0], 156)
            and any("HDR 白点 156 nits" in line for line in l_win)
            and len(r_desk) == 1 and has_white_and_no_force_sdr(r_desk[0], 156)
            and any("HDR 白点 156 nits" in line for line in l_desk)
            and len(r_win10) == 1 and has_white_and_no_force_sdr(r_win10[0], 156)
            and len(r_hevc) == 2 and all(has_white_and_no_force_sdr(r, 156) for r in r_hevc)
            and len(r_sdr) == 1 and has_white_and_no_force_sdr(r_sdr[0], None)
            and not any("HDR 白点" in line for line in l_sdr)
        )
    finally:
        for name, value in real.items():
            setattr(obs_engine, name, value)
        recorder.find_window, recorder.window_capture_has_border = real_rec
    return out


def unlink_tombstone_checks(tmp):
    """契约测试：原文件瞬态占用重试删除，以及持久占用写 .done 墓碑防 recover_leftovers 复活与自动回收。"""
    out = {}
    rules = recorder.load_rules()
    real_run_ffmpeg = recorder.run_ffmpeg
    real_mp4_duration = recorder.mp4_duration
    real_black_video = recorder.black_video
    real_make_thumbnail = recorder.make_thumbnail
    real_unlink = Path.unlink

    def fake_run_ffmpeg(_ffmpeg, args, **_kwargs):
        src = Path(args[args.index("-i") + 1])
        dst = Path(args[-1])
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        return 0, ""

    def fake_make_thumbnail(_ffmpeg, video, _t):
        Path(video).with_suffix(".jpg").write_bytes(b"jpg")

    def make_rec(out_dir, logs, source_path):
        rec = obs_engine.EmbeddedRecording(
            "ffmpeg.exe",
            recorder.Options(source="window", codec="h264", audio=False),
            out_dir,
            log=logs.append,
            rules=rules,
            obs_dir=tmp / "fake_obs",
        )
        rec.proc = SimpleNamespace(poll=lambda: 0, wait=lambda *a, **k: 0, kill=lambda: None)
        rec.lost = True
        rec.lost_path = source_path
        rec.started = datetime(2026, 12, 18, 20, 0, 0)
        rec.version = "33.0.1"
        rec.size = (1920, 1080)
        rec.plan = {"audio_tracks": []}
        return rec

    try:
        recorder.run_ffmpeg = fake_run_ffmpeg
        recorder.mp4_duration = lambda _p: 12.5
        recorder.black_video = lambda _ff, _p, _d: {"black": False, "frames": 3}
        recorder.make_thumbnail = fake_make_thumbnail

        # 契约测试 1：瞬态占用重试删除（EmbeddedRecording.finish 与 abort 前两次抛 PermissionError 第三次成功）
        fail_counts = {}
        call_counts = {}

        def flaky_unlink(self, *args, **kwargs):
            key = str(self)
            if key in fail_counts:
                call_counts[key] = call_counts.get(key, 0) + 1
                if call_counts[key] <= fail_counts[key]:
                    raise PermissionError(13, "文件正被另一个进程使用", key)
            return real_unlink(self, *args, **kwargs)

        Path.unlink = flaky_unlink

        finish_dir = tmp / "retry_finish"
        finish_temp = finish_dir / obs_engine.TEMP_DIR_NAME
        finish_temp.mkdir(parents=True)
        finish_src = finish_temp / "2026-12-18 20-00-00.mp4"
        finish_src.write_bytes(b"video-bytes-finish")
        fail_counts[str(finish_src)] = 2
        finish_logs = []
        rec_finish = make_rec(finish_dir, finish_logs, finish_src)
        mp4 = rec_finish.finish({"mode": "测试"})

        abort_dir = tmp / "retry_abort"
        abort_temp = abort_dir / obs_engine.TEMP_DIR_NAME
        abort_temp.mkdir(parents=True)
        abort_src = abort_temp / "2026-12-18 20-05-00.mp4"
        abort_src.write_bytes(b"video-bytes-abort")
        fail_counts[str(abort_src)] = 2
        abort_logs = []
        rec_abort = make_rec(abort_dir, abort_logs, abort_src)
        rec_abort.abort()

        retry_ok = (
            mp4 is not None
            and mp4.is_file()
            and not finish_src.exists()
            and not list(finish_temp.glob("*"))
            and call_counts.get(str(finish_src)) == 3
            and not abort_src.exists()
            and not list(abort_temp.glob("*"))
            and call_counts.get(str(abort_src)) == 3
        )
        out[
            f"瞬态占用重试删除：finish/abort 前两次 PermissionError 第三次删净且不留 .done"
            f"（finish={call_counts.get(str(finish_src))}, abort={call_counts.get(str(abort_src))}）"
        ] = retry_ok

        # 契约测试 2：持久墓碑防复活、延迟清理、孤立 .done 清理与真实崩溃残留恢复
        tomb_dir = tmp / "tombstone_recover"
        tomb_temp = tomb_dir / obs_engine.TEMP_DIR_NAME
        tomb_temp.mkdir(parents=True)
        locked_src = tomb_temp / "2026-12-18 21-00-00.mp4"
        locked_src.write_bytes(b"video-bytes-locked")
        old_ts = time.time() - 3600
        os.utime(locked_src, (old_ts, old_ts))

        # 模拟原文件在 finish 期间持续被占用
        fail_counts[str(locked_src)] = 999
        tomb_logs = []
        rec_tomb = make_rec(tomb_dir, tomb_logs, locked_src)
        saved_mp4 = rec_tomb.finish({"mode": "测试"})
        marker = tomb_temp / f"{locked_src.name}.done"

        # _newest_file 不应误选 .done 或已带 .done 墓碑的历史源文件
        newest_skipped = rec_tomb._newest_file() is None

        # 模拟保留规则或用户手动删除已保存的 MP4 与 sidecar
        if saved_mp4 is not None:
            saved_mp4.unlink(missing_ok=True)
            saved_mp4.with_suffix(".json").unlink(missing_ok=True)
            saved_mp4.with_suffix(".jpg").unlink(missing_ok=True)

        # 2a. 仍被占用时 recover_leftovers 跳过转封装且保留 .done 墓碑
        cutoff = time.time()
        still_locked_logs = []
        still_locked_done = obs_engine.recover_leftovers("ffmpeg.exe", tomb_dir, log=still_locked_logs.append, before=cutoff)
        still_locked_ok = (
            still_locked_done == []
            and not list(tomb_dir.rglob(f"*{obs_engine.LEFTOVER_SUFFIX}.mp4"))
            and locked_src.exists()
            and marker.exists()
        )

        # 2b. 解除占用后 recover_leftovers 不复活并清理原文件与 .done，同时清理孤立 .done
        orphan_marker = tomb_temp / "2026-12-18 19-00-00.mp4.done"
        orphan_marker.write_text("orphan", encoding="utf-8")
        fail_counts.pop(str(locked_src), None)
        release_logs = []
        release_done = obs_engine.recover_leftovers("ffmpeg.exe", tomb_dir, log=release_logs.append, before=cutoff)
        release_ok = (
            release_done == []
            and not list(tomb_dir.rglob(f"*{obs_engine.LEFTOVER_SUFFIX}.mp4"))
            and not locked_src.exists()
            and not marker.exists()
            and not orphan_marker.exists()
        )

        # 2c. 无墓碑的真实崩溃残留照常恢复；若恢复后删除原文件失败也写入 .done 墓碑
        crash_src = tomb_temp / "2026-12-18 22-00-00.mp4"
        crash_src.write_bytes(b"video-bytes-crash")
        os.utime(crash_src, (old_ts, old_ts))
        fail_counts[str(crash_src)] = 999
        crash_logs = []
        crash_done = obs_engine.recover_leftovers("ffmpeg.exe", tomb_dir, log=crash_logs.append, before=cutoff)
        crash_expected = tomb_dir / "2026-12" / f"2026-12-18_220000{obs_engine.LEFTOVER_SUFFIX}.mp4"
        crash_marker = tomb_temp / f"{crash_src.name}.done"
        crash_ok = (
            crash_done == [crash_expected]
            and crash_expected.is_file()
            and crash_src.exists()
            and crash_marker.exists()
        )

        out[
            f"持久墓碑防复活与自动回收：写墓碑({marker.name})、_newest_file 过滤({newest_skipped})、"
            f"占用期保留({still_locked_ok})、解锁清理含孤立标记({release_ok})、无墓碑崩溃照常恢复({crash_ok})"
        ] = (
            saved_mp4 is not None
            and newest_skipped
            and still_locked_ok
            and release_ok
            and crash_ok
        )
    finally:
        Path.unlink = real_unlink
        recorder.run_ffmpeg = real_run_ffmpeg
        recorder.mp4_duration = real_mp4_duration
        recorder.black_video = real_black_video
        recorder.make_thumbnail = real_make_thumbnail
    return out


def main():
    print("内置 OBS 录像（录制策略 Evo 的新录法）")
    with tempfile.TemporaryDirectory() as folder:
        tmp = Path(folder).resolve()
        checks = unit_checks(tmp)
        checks.update(pipe_checks())
        checks.update(probe_checks(tmp))
        checks.update(adapter_checks(tmp))
        checks.update(match_checks(tmp))
        checks.update(hdr_sdr_white_checks(tmp))
        checks.update(lock_checks(tmp))
        checks.update(poll_diag_checks(tmp))
        checks.update(async_match_recorder_checks(tmp))
        checks.update(fail_closed_lock_and_probe_checks(tmp))
        checks.update(cancellable_start_checks(tmp))
        checks.update(unlink_tombstone_checks(tmp))
        checks.update(calm_checks())
        checks.update(hook_free_checks())
        checks.update(packaging_checks(tmp))
        checks.update(real_checks(tmp))
        shutil.rmtree(tmp, ignore_errors=True)
    return report(checks)


if __name__ == "__main__":
    raise SystemExit(0 if main() else 1)
