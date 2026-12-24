"""复盘房原生自动战斗剪辑引擎（M2）：音轨智能判断、ONNX 原生推理、FFmpeg 原画切片与后台入队上传。

核心设计：
- 彻底替代浏览器 WASM/WebCodecs 剪辑，不写 C 盘 OPFS、不撞 Chromium `.crswap` 文件锁
- 优先读取 Evo 录像旁路 `.json` 中的 `audio.tracks`（如 ["mix", "game", "mic"]）：
  * AI 战斗推理优先使用纯 `game` 轨（彻底排除麦克风/语音干扰），依次降级 `system` → `mix` → 首条非麦音轨
  * 复盘切片导出默认保留 `mix` 轨（听见队内沟通，可切换为纯 `game` 轨）
- 复用 Evo 内置 `onnxruntime`（限 2 线程、推理完立即释放 session）与 `ffmpeg -c copy`（低优先级）
- 模型 `fmn10-tf256.onnx` 不进 Git，首次开启时按需从复盘房服务端下载并核对 SHA-256 缓存到本地数据目录
"""

from __future__ import annotations

import bisect
import hashlib
import json
import logging
import math
import os
import queue
import re
import subprocess
import sys
import threading
import time
import urllib.request
from datetime import datetime
from pathlib import Path

from paths import CONFIG_DIR, DATA_DIR
from review_room_cache import retry_fs_op

log = logging.getLogger("evo.review_room.autocut")

GUNSHOT_CLASSES = ("Gunshot, gunfire", "Machine gun")
GRENADE_CLASSES = ("Explosion", "Boom", "Artillery fire")

SAMPLE_RATE = 16000
WINDOW_SECONDS = 10
STRIDE_SECONDS = 5
FRAME_SECONDS = 0.04
FRAMES_PER_WINDOW = 250
HOP_FRAMES = 125
DEFAULT_THRESHOLD = 0.2

CANDIDATE_PADDING_SECONDS = 5.0
CANDIDATE_GAP_SECONDS = 5.0
MIN_EDIT_DURATION_SECONDS = 0.48
EDIT_BRIDGE_SECONDS = 12.0
SEGMENT_GAP_SECONDS = 20.0
GRENADE_WEIGHT = 1.4
CONFIDENCE_BOOST = 0.35

MAX_STEM_UTF8_BYTES = 80
JOB_HISTORY_LIMIT = 40

_AUDIO_STREAM_RE = re.compile(r"Stream\s+#0:(\d+)(?:\[[^\]]*\])?(?:\([^)]*\))?:\s*Audio:", re.I)
# ffmpeg -i 在每条音频流下打印的元数据：Evo 的 MP4 是 `handler_name : 混音` + `name : ...`，别的封装器可能是 `title : ...`
_TITLE_LINE_RE = re.compile(r"^\s*(title|handler_name|name)\s*:\s*(.+)$", re.I)
# MP4 封装器给每条音轨写的通用 handler 名，不代表轨道用途；不能拿来判角色，更不能盖掉真正的 name / title
_GENERIC_TRACK_LABELS = frozenset({
    "soundhandler", "audiohandler", "soundmediahandler", "audiomediahandler",
    "coremediaaudio", "isomedia", "mp4audiohandler", "mp4soundhandler", "mediahandler", "videohandler",
})
_EVO_START_NAME_RE = re.compile(r"^(\d{4})-(\d\d)-(\d\d)_(\d\d)(\d\d)(\d\d)(?:_|$)")
_BAD_FS_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def safe_stem(name: str, max_bytes: int = MAX_STEM_UTF8_BYTES) -> str:
    base = Path(str(name or "")).stem
    cleaned = _BAD_FS_CHARS_RE.sub("_", base)
    while len(cleaned.encode("utf-8")) > max_bytes:
        cleaned = cleaned[:-1]
    cleaned = cleaned.rstrip(". ")
    return cleaned or "Recording"


def _classify_track_role(label: str) -> str:
    low = str(label or "").strip().lower()
    if low in ("game", "游戏"):
        return "game"
    if low in ("mix", "混音"):
        return "mix"
    if low in ("system", "电脑上所有的声音", "desktop", "桌面"):
        return "system"
    if low in ("mic", "麦克风", "microphone"):
        return "mic"
    if "游戏" in low or "game" in low:
        return "game"
    if "混音" in low or "mix" in low:
        return "mix"
    if "麦" in low or "mic" in low:
        return "mic"
    if "系统" in low or "所有" in low or "system" in low or "desktop" in low:
        return "system"
    return "unknown"


def _is_generic_track_label(label: str) -> bool:
    return re.sub(r"[\s_\-]+", "", str(label or "")).lower() in _GENERIC_TRACK_LABELS


def _parse_audio_tracks_from_ffmpeg_stderr(text: str) -> list[str]:
    """从 `ffmpeg -i` 的 stderr 里按音频流顺序取角色：读 title / name / handler_name，忽略通用 handler 名。"""
    roles: list[str] = []
    in_audio = False
    for line in (text or "").splitlines():
        if _AUDIO_STREAM_RE.search(line):
            roles.append("unknown")
            in_audio = True
            continue
        if in_audio:
            if line.strip().startswith("Stream #"):
                in_audio = False
                continue
            tm = _TITLE_LINE_RE.match(line)
            if tm and roles and roles[-1] == "unknown":
                label = tm.group(2).strip()
                if not _is_generic_track_label(label):
                    roles[-1] = _classify_track_role(label)
    return roles


def _probe_audio_tracks_ffmpeg(video_path: Path, ffmpeg_path: str | Path) -> list[str]:
    try:
        kwargs = {}
        if sys.platform == "win32":
            kwargs["creationflags"] = 0x08000000  # CREATE_NO_WINDOW
        proc = subprocess.run(
            [str(ffmpeg_path), "-hide_banner", "-i", str(video_path)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=False,
            **kwargs,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    return _parse_audio_tracks_from_ffmpeg_stderr(proc.stderr)


def select_audio_tracks(
    video_path: Path | str,
    *,
    export_mode: str = "mix",
    ffmpeg_path: str | Path | None = None,
) -> dict:
    """智能选择分析音轨与复盘导出音轨。

    优先读取 Evo 录像旁路 `.json` 中的 `audio.tracks`（如 ["mix", "game", "mic"]）；
    无旁路时用 ffmpeg 探测音轨标题。
    - 分析轨（AI 战斗检测）：game > system > mix > 首个非 mic 轨 > 0
    - 导出轨（复盘观看）：export_mode=="game" 时 game > system > mix > 0；否则 mix > game > system > 0
    """
    vpath = Path(video_path)
    tracks: list[str] = []
    source = "default"
    sidecar = vpath.with_suffix(".json")
    if sidecar.is_file():
        try:
            meta = json.loads(sidecar.read_text(encoding="utf-8"))
            raw_tracks = (meta.get("audio") or {}).get("tracks")
            if isinstance(raw_tracks, list) and raw_tracks:
                tracks = [_classify_track_role(str(t)) for t in raw_tracks]
                source = "sidecar"
        except (OSError, ValueError, TypeError):
            pass

    if not tracks and ffmpeg_path:
        tracks = _probe_audio_tracks_ffmpeg(vpath, ffmpeg_path)
        if tracks:
            source = "ffmpeg"

    if not tracks:
        return {
            "analysis_index": 0,
            "analysis_role": "unknown",
            "export_index": 0,
            "export_role": "unknown",
            "tracks": [],
            "source": "default",
        }

    def pick(order: tuple[str, ...]) -> int:
        for role in order:
            if role in tracks:
                return tracks.index(role)
        for idx, role in enumerate(tracks):
            if role != "mic":
                return idx
        return 0

    analysis_idx = pick(("game", "system", "mix"))
    export_order = ("game", "system", "mix") if export_mode == "game" else ("mix", "game", "system")
    export_idx = pick(export_order)
    return {
        "analysis_index": analysis_idx,
        "analysis_role": tracks[analysis_idx],
        "export_index": export_idx,
        "export_role": tracks[export_idx],
        "tracks": tracks,
        "source": source,
    }


def _finite_pos(v: float) -> float:
    return v if math.isfinite(v) and v > 0 else 0.0


def _median3(a: float, b: float, c: float) -> float:
    a, b, c = _finite_pos(a), _finite_pos(b), _finite_pos(c)
    if a > b:
        a, b = b, a
    if b > c:
        b = c
        if a > b:
            b = a
    return b


def denoise_combat_runs(
    runs: list[dict],
    *,
    min_edit_duration: float = MIN_EDIT_DURATION_SECONDS,
    edit_bridge: float = EDIT_BRIDGE_SECONDS,
) -> list[dict]:
    """一维二状态 Viterbi/Potts 最小编辑距离去噪（与 site/candidate-ranges.mjs 严格一致）。"""
    valid = [
        r for r in (runs or [])
        if r and math.isfinite(r.get("start", -1)) and math.isfinite(r.get("end", -1)) and r["end"] > r["start"]
    ]
    valid.sort(key=lambda r: (r["start"], r["end"]))
    count = len(valid)
    if not count:
        return []
    beta = max(0.0, float(min_edit_duration))
    bridge = max(0.0, float(edit_bridge))
    if beta <= 0:
        return [
            {
                "start": r["start"],
                "end": r["end"],
                "activeSeconds": float(r.get("activeSeconds", r["end"] - r["start"])),
                "editWeight": float(r.get("editWeight", r["end"] - r["start"])),
            }
            for r in valid
        ]

    alpha = (beta / bridge) if bridge > 0 else math.inf
    off = [0.0] * count
    on = [0.0] * count
    off_from_on = [0] * count
    on_mode = [0] * count

    def run_weight(r: dict) -> float:
        fb = max(0.0, r["end"] - r["start"])
        w = r.get("editWeight")
        return max(0.0, float(w)) if isinstance(w, (int, float)) and math.isfinite(w) else fb

    def run_active(r: dict) -> float:
        fb = max(0.0, r["end"] - r["start"])
        a = r.get("activeSeconds")
        return max(0.0, float(a)) if isinstance(a, (int, float)) and math.isfinite(a) else fb

    off[0] = run_weight(valid[0])
    on[0] = beta
    on_mode[0] = 0
    running_end = valid[0]["end"]

    for k in range(1, count):
        gap = max(0.0, valid[k]["start"] - running_end)
        running_end = max(running_end, valid[k]["end"])
        prev_off = off[k - 1]
        prev_on = on[k - 1]
        prev_on_wins = prev_on <= prev_off
        prev_best = prev_on if prev_on_wins else prev_off

        off_from_on[k] = 1 if prev_on_wins else 0
        off[k] = prev_best + run_weight(valid[k])

        start_cost = prev_best + beta
        cont_cost = (prev_on + alpha * gap) if math.isfinite(alpha) else math.inf
        if cont_cost <= start_cost:
            on[k] = cont_cost
            on_mode[k] = 2
        else:
            on[k] = start_cost
            on_mode[k] = 1 if prev_on_wins else 0

    exchanges: list[dict] = []
    state = 1 if on[count - 1] <= off[count - 1] else 0
    cur_start: float | None = None
    cur_end: float | None = None
    cur_active = 0.0
    cur_weight = 0.0

    for k in range(count - 1, -1, -1):
        if state == 1:
            r = valid[k]
            cur_end = r["end"] if cur_end is None else max(cur_end, r["end"])
            cur_start = r["start"] if cur_start is None else min(cur_start, r["start"])
            cur_active += run_active(r)
            cur_weight += run_weight(r)
            mode = on_mode[k]
            if mode == 2:
                state = 1
            else:
                exchanges.append({
                    "start": cur_start,
                    "end": cur_end,
                    "activeSeconds": cur_active,
                    "editWeight": cur_weight,
                })
                cur_start = cur_end = None
                cur_active = cur_weight = 0.0
                state = 1 if mode == 1 else 0
        else:
            state = off_from_on[k]

    exchanges.reverse()
    return exchanges


def segment_combat_exchanges(exchanges: list[dict], *, segment_gap: float = SEGMENT_GAP_SECONDS) -> list[dict]:
    valid = [
        e for e in (exchanges or [])
        if e and math.isfinite(e.get("start", -1)) and math.isfinite(e.get("end", -1)) and e["end"] > e["start"]
    ]
    valid.sort(key=lambda e: (e["start"], e["end"]))
    max_gap = max(0.0, float(segment_gap))
    regions: list[dict] = []
    for ex in valid:
        if regions and ex["start"] - regions[-1]["end"] <= max_gap:
            regions[-1]["end"] = max(regions[-1]["end"], ex["end"])
            regions[-1]["activeSeconds"] += float(ex.get("activeSeconds", ex["end"] - ex["start"]))
            regions[-1]["editWeight"] += float(ex.get("editWeight", ex["end"] - ex["start"]))
        else:
            regions.append({
                "start": ex["start"],
                "end": ex["end"],
                "activeSeconds": float(ex.get("activeSeconds", ex["end"] - ex["start"])),
                "editWeight": float(ex.get("editWeight", ex["end"] - ex["start"])),
            })
    return regions


def merge_candidate_ranges(candidates: list[dict], gap_seconds: float = CANDIDATE_GAP_SECONDS) -> list[dict]:
    merged: list[dict] = []
    for cand in sorted(candidates, key=lambda c: (c["start"], c["end"])):
        if merged and cand["start"] - merged[-1]["end"] <= gap_seconds:
            merged[-1]["end"] = max(merged[-1]["end"], cand["end"])
        else:
            merged.append({"start": cand["start"], "end": cand["end"]})
    return merged


def detect_combat_regions(
    *,
    gunshot_scores,
    grenade_scores,
    frame_count: int,
    duration: float,
    frame_seconds: float = FRAME_SECONDS,
    threshold: float = DEFAULT_THRESHOLD,
) -> list[dict]:
    """两阶段战斗区间检测（3 帧中值滤波 + Viterbi 去噪 + 20s 战局合并 + 前后 5s 缓冲）。"""
    if frame_count <= 0 or frame_seconds <= 0 or duration <= 0:
        return []
    length = min(frame_count, max(1, math.ceil((duration - 1e-9) / frame_seconds)))
    has_gun = gunshot_scores is not None and len(gunshot_scores) >= 2
    has_gre = grenade_scores is not None and len(grenade_scores) >= 1
    if not has_gun and not has_gre:
        return []
    gun_max = (len(gunshot_scores) // 2) - 1 if has_gun else -1
    gre_max = len(grenade_scores) - 1 if has_gre else -1
    denom = 1.0 - threshold

    runs: list[dict] = []
    start_t: float | None = None
    end_t = 0.0
    active_s = 0.0
    edit_w = 0.0

    for i in range(length + 1):
        hit = False
        fw = 0.0
        if i < length:
            prev = i - 1 if i > 0 else 0
            nxt = i + 1 if i + 1 < length else length - 1
            gun_s = 0.0
            if has_gun:
                p, c, n = min(prev, gun_max), min(i, gun_max), min(nxt, gun_max)
                g0 = _median3(float(gunshot_scores[p * 2]), float(gunshot_scores[c * 2]), float(gunshot_scores[n * 2]))
                g1 = _median3(float(gunshot_scores[p * 2 + 1]), float(gunshot_scores[c * 2 + 1]), float(gunshot_scores[n * 2 + 1]))
                gun_s = max(g0, g1)
            gre_s = 0.0
            if has_gre:
                p, c, n = min(prev, gre_max), min(i, gre_max), min(nxt, gre_max)
                gre_s = _median3(float(grenade_scores[p]), float(grenade_scores[c]), float(grenade_scores[n]))
            peak = max(gun_s, gre_s)
            if peak > threshold:
                hit = True
                excess = min(1.0, max(0.0, (peak - threshold) / denom)) if denom > 1e-6 else 0.0
                conf_factor = 1.0 + CONFIDENCE_BOOST * excess
                class_factor = GRENADE_WEIGHT if gre_s > threshold else 1.0
                fw = conf_factor * class_factor

        if hit:
            t0 = i * frame_seconds
            t1 = min((i + 1) * frame_seconds, duration)
            dt = max(0.0, t1 - t0)
            if dt > 0:
                if start_t is None:
                    start_t = t0
                end_t = t1
                active_s += dt
                edit_w += dt * fw
        elif start_t is not None:
            if end_t > start_t:
                runs.append({"start": start_t, "end": end_t, "activeSeconds": active_s, "editWeight": edit_w})
            start_t = None
            end_t = 0.0
            active_s = 0.0
            edit_w = 0.0

    if not runs:
        return []
    exchanges = denoise_combat_runs(runs)
    if not exchanges:
        return []
    regions = segment_combat_exchanges(exchanges)
    padded = [
        {
            "start": max(0.0, r["start"] - CANDIDATE_PADDING_SECONDS),
            "end": min(duration, r["end"] + CANDIDATE_PADDING_SECONDS),
        }
        for r in regions
        if r["end"] > r["start"]
    ]
    return merge_candidate_ranges(padded, CANDIDATE_GAP_SECONDS)


def load_model_manifest() -> dict:
    path = CONFIG_DIR / "review_room_model.json"
    return json.loads(path.read_text(encoding="utf-8"))


def load_frontend_config() -> dict:
    path = CONFIG_DIR / "review_room_frontend.json"
    return json.loads(path.read_text(encoding="utf-8"))


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fp:
        while True:
            buf = fp.read(1024 * 1024)
            if not buf:
                break
            h.update(buf)
    return h.hexdigest()


def ensure_model_file(server_url: str, data_dir: Path | str = DATA_DIR,
                      manifest: dict | None = None, cancel: threading.Event | None = None) -> Path:
    """按需下载并校验 `fmn10-tf256.onnx`，已缓存且 SHA-256 一致时直接复用。"""
    mf = manifest or load_model_manifest()
    model_file = str(mf["modelFile"])
    expected_sha = str(mf["sha256"]).lower()
    expected_bytes = int(mf["bytes"])
    dest = Path(data_dir) / "models" / "efficientsed" / model_file
    if dest.is_file() and dest.stat().st_size == expected_bytes:
        if _file_sha256(dest).lower() == expected_sha:
            return dest

    base = str(server_url or "").rstrip("/")
    if not base:
        raise RuntimeError("尚未配置复盘房服务端地址，无法按需下载战斗识别模型")
    url = f"{base}/assets/efficientsed/{model_file}"
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    h = hashlib.sha256()
    received = 0
    try:
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=60) as resp, open(part, "wb") as fp:
            while True:
                if cancel is not None and cancel.is_set():
                    raise RuntimeError("模型下载已取消")
                chunk = resp.read(256 * 1024)
                if not chunk:
                    break
                fp.write(chunk)
                h.update(chunk)
                received += len(chunk)
        if received != expected_bytes:
            raise RuntimeError(f"模型文件大小不匹配：{received} != {expected_bytes}")
        if h.hexdigest().lower() != expected_sha:
            raise RuntimeError("模型文件 SHA-256 校验失败")
        retry_fs_op(os.replace, part, dest)
        return dest
    except Exception:
        try:
            part.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def compute_sed_mel(waveform, frontend_cfg: dict):
    """NumPy 实现与 site/efficientsed-frontend.mjs 完全一致的 128-band Kaldi Mel 频谱。"""
    import numpy as np

    samples = int(frontend_cfg["samples"])
    fft_size = int(frontend_cfg["fftSize"])
    hop = int(frontend_cfg["hop"])
    frames = int(frontend_cfg["frames"])
    log_floor = float(frontend_cfg["logFloor"])
    window = np.asarray(frontend_cfg["window"], dtype=np.float32)
    mel = np.asarray(frontend_cfg["mel"], dtype=np.float64)  # (128, 257)

    wf = np.asarray(waveform, dtype=np.float32)
    if wf.shape[0] != samples:
        raise ValueError(f"EfficientSED 需要 {samples} 个采样点，实际 {wf.shape[0]}")

    emphasized = wf[1:] - np.float32(0.97) * wf[:-1]
    pad = fft_size // 2
    # Reflect padding matching: index < 0 -> -index; index >= N -> 2*N - index - 2
    padded = np.pad(emphasized, (pad, pad), mode="reflect")
    # Extract (frames, fft_size) matrix
    starts = np.arange(frames, dtype=np.int64) * hop
    idx = starts[:, None] + np.arange(fft_size, dtype=np.int64)[None, :]
    framed = (padded[idx] * window[None, :]).astype(np.float64)
    spec = np.fft.rfft(framed, n=fft_size, axis=1)
    power = (spec.real * spec.real + spec.imag * spec.imag)  # (frames, 257)
    mel_energy = power @ mel.T  # (frames, 128)
    mel_log = (np.log(np.maximum(mel_energy, log_floor)) + 4.5) / 5.0
    return mel_log.T.astype(np.float32)  # (128, 1000)


def extract_audio_16k_mono(ffmpeg_path: str | Path, video_path: Path | str, track_index: int = 0):
    """用内置 FFmpeg 抽取指定音轨为 16kHz 单声道 float32 波形（低优先级、无黑框）。"""
    import numpy as np

    cmd = [
        str(ffmpeg_path),
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        str(video_path),
        "-map",
        f"0:a:{int(track_index)}",
        "-vn",
        "-ac",
        "1",
        "-ar",
        str(SAMPLE_RATE),
        "-f",
        "s16le",
        "pipe:1",
    ]
    kwargs = {}
    if sys.platform == "win32":
        kwargs["creationflags"] = 0x08000000 | 0x00004000  # CREATE_NO_WINDOW | BELOW_NORMAL_PRIORITY_CLASS
    proc = subprocess.run(cmd, capture_output=True, timeout=300, check=False, **kwargs)
    if proc.returncode != 0 or not proc.stdout:
        err = (proc.stderr or b"").decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"FFmpeg 抽取音轨 0:a:{track_index} 失败：{err or proc.returncode}")
    pcm = np.frombuffer(proc.stdout, dtype="<i2")
    return (pcm.astype(np.float32) / 32768.0)


def detect_combat_segments(
    video_path: Path | str,
    *,
    ffmpeg_path: str | Path,
    server_url: str,
    data_dir: Path | str = DATA_DIR,
    threshold: float = DEFAULT_THRESHOLD,
    export_mode: str = "mix",
    on_progress=None,
    cancel: threading.Event | None = None,
) -> dict:
    """运行原生 ONNX 推理并返回选轨信息与战斗候选区间列表。"""
    import numpy as np
    import onnxruntime as ort

    vpath = Path(video_path)
    tracks = select_audio_tracks(vpath, export_mode=export_mode, ffmpeg_path=ffmpeg_path)
    if on_progress:
        on_progress("extracting", 10)
    waveform = extract_audio_16k_mono(ffmpeg_path, vpath, tracks["analysis_index"])
    duration = len(waveform) / float(SAMPLE_RATE)
    if duration <= 0.2:
        return {"tracks": tracks, "duration": duration, "candidates": []}

    manifest = load_model_manifest()
    frontend_cfg = load_frontend_config()
    if on_progress:
        on_progress("model", 15)
    model_path = ensure_model_file(server_url, data_dir=data_dir, manifest=manifest, cancel=cancel)

    classes = list(manifest["classes"])
    class_count = len(classes)
    gun_indices = [classes.index(c) for c in GUNSHOT_CLASSES]
    gre_indices = [classes.index(c) for c in GRENADE_CLASSES if c in classes]

    frame_count = max(1, math.ceil((duration - 1e-9) / FRAME_SECONDS))
    windows = math.ceil(max(0.0, duration - WINDOW_SECONDS) / STRIDE_SECONDS) + 1
    win_samples = WINDOW_SECONDS * SAMPLE_RATE
    hop_samples = STRIDE_SECONDS * SAMPLE_RATE

    gunshot_scores = np.zeros(frame_count * 2, dtype=np.float32)
    grenade_scores = np.zeros(frame_count, dtype=np.float32)

    opts = ort.SessionOptions()
    opts.intra_op_num_threads = 2
    opts.inter_op_num_threads = 1
    session = ort.InferenceSession(str(model_path), sess_options=opts, providers=["CPUExecutionProvider"])
    try:
        input_name = session.get_inputs()[0].name
        cursor = 0
        pending = None
        for idx in range(windows):
            if cancel is not None and cancel.is_set():
                raise RuntimeError("自动剪辑分析已取消")
            start_s = idx * hop_samples
            seg = waveform[start_s:start_s + win_samples]
            if len(seg) < win_samples:
                padded = np.zeros(win_samples, dtype=np.float32)
                padded[:len(seg)] = seg
                seg = padded
            mel = compute_sed_mel(seg, frontend_cfg)
            inp = mel[None, None, :, :]
            out = session.run(None, {input_name: inp})[0]
            probs = np.asarray(out, dtype=np.float32).reshape(FRAMES_PER_WINDOW, class_count)

            is_last = (idx + 1 == windows)
            emit_n = min(FRAMES_PER_WINDOW if is_last else HOP_FRAMES, frame_count - cursor)
            block = probs[:emit_n].copy()
            if pending is not None:
                ov = min(emit_n, HOP_FRAMES)
                block[:ov] = (block[:ov] + pending[:ov]) * 0.5
            for f in range(emit_n):
                dst = (cursor + f) * 2
                gunshot_scores[dst] = block[f, gun_indices[0]]
                gunshot_scores[dst + 1] = block[f, gun_indices[1]]
                if gre_indices:
                    grenade_scores[cursor + f] = float(np.max(block[f, gre_indices]))
            cursor += emit_n
            pending = None if is_last else probs[HOP_FRAMES:].copy()
            if on_progress:
                pct = 20 + int(60 * (idx + 1) / max(1, windows))
                on_progress("analyzing", min(80, pct))
    finally:
        # 推理结束立即释放 ONNX 会话，避免在 16 GiB 机器上长期占内存
        del session

    candidates = detect_combat_regions(
        gunshot_scores=gunshot_scores,
        grenade_scores=grenade_scores,
        frame_count=frame_count,
        duration=duration,
        threshold=threshold,
    )
    return {"tracks": tracks, "duration": duration, "candidates": candidates}


def _clock_tag(seconds: float) -> str:
    sec = max(0, int(math.floor(seconds)))
    return f"{sec // 3600:02d}-{(sec // 60) % 60:02d}-{sec % 60:02d}"


def snap_start_to_keyframe(start: float, keys: list[float] | None) -> float:
    if not keys:
        return max(0.0, float(start))
    pos = bisect.bisect_right(keys, start + 1e-6) - 1
    return max(0.0, float(keys[pos])) if pos >= 0 else max(0.0, float(keys[0]))


def slice_combat_clips(
    ffmpeg_path: str | Path,
    video_path: Path | str,
    candidates: list[dict],
    *,
    export_track_index: int = 0,
    output_root: Path | str | None = None,
    keys: list[float] | None = None,
    cancel: threading.Event | None = None,
) -> dict:
    """用 FFmpeg `-c copy` 原画切片到 `<recording_root>/ApexLocalCut/<YYYY-MM-DD>/<stem>/`。"""
    import highlights
    import recorder

    vpath = Path(video_path)
    if not candidates:
        return {"output_dir": None, "clips": []}
    if keys is None:
        keys = highlights.keyframes(str(ffmpeg_path), vpath)

    base_root = Path(output_root) if output_root else (vpath.parent.parent / "ApexLocalCut")
    day_dir = base_root / datetime.now().strftime("%Y-%m-%d")
    stem = safe_stem(vpath.name)
    out_dir = day_dir / stem
    ver = 2
    while out_dir.exists() and ver <= 999:
        out_dir = day_dir / f"{stem}__v{ver:02d}"
        ver += 1
    out_dir.mkdir(parents=True, exist_ok=True)

    clips_out: list[dict] = []
    for idx, cand in enumerate(candidates, 1):
        if cancel is not None and cancel.is_set():
            raise RuntimeError("自动剪辑切片已取消")
        req_start = max(0.0, float(cand["start"]))
        req_end = float(cand["end"])
        if req_end <= req_start:
            continue
        actual_start = snap_start_to_keyframe(req_start, keys)
        clip_name = f"{stem}__F{idx:02d}__{_clock_tag(actual_start)}_{_clock_tag(req_end)}.mp4"
        dest = out_dir / clip_name
        part = dest.with_name(dest.name + ".part")
        args = [
            "-y",
            "-loglevel",
            "error",
            "-ss",
            f"{actual_start:.6f}",
            "-to",
            f"{req_end:.6f}",
            "-i",
            str(vpath),
            "-map",
            "0:v:0",
            "-map",
            f"0:a:{int(export_track_index)}?",
            "-c",
            "copy",
            "-movflags",
            "+faststart",
            "-f",
            "mp4",
            str(part),
        ]
        code, err = recorder.run_ffmpeg(str(ffmpeg_path), args, timeout=300)
        if code != 0 or not part.exists() or part.stat().st_size == 0:
            part.unlink(missing_ok=True)
            last_line = next((x for x in reversed((err or "").splitlines()) if x.strip()), str(code))
            raise RuntimeError(f"FFmpeg 切片第 {idx} 段失败：{last_line}")
        retry_fs_op(os.replace, part, dest)
        clips_out.append({
            "index": idx,
            "name": dest.name,
            "path": str(dest),
            "bytes": dest.stat().st_size,
            "requestedStart": round(req_start, 3),
            "requestedEnd": round(req_end, 3),
            "actualStart": round(actual_start, 3),
            "actualEnd": round(req_end, 3),
            "exportMode": "copy",
        })

    manifest = {
        "source": vpath.name,
        "exportTrackIndex": int(export_track_index),
        "strategy": "evo-native-ffmpeg-copy-v1",
        "clips": clips_out,
    }
    (out_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"output_dir": str(out_dir), "clips": clips_out}


def parse_recording_start_ms(video_path: Path | str) -> int | None:
    """录像开始时刻（Unix 毫秒）：优先旁路 .json 的 `started`（本机本地时间），其次 Evo 文件名 `YYYY-MM-DD_HHMMSS[_...]`。"""
    vpath = Path(video_path)
    started = None
    try:
        meta = json.loads(vpath.with_suffix(".json").read_text(encoding="utf-8"))
        if isinstance(meta, dict) and isinstance(meta.get("started"), str):
            started = datetime.fromisoformat(meta["started"].strip())
    except (OSError, ValueError, TypeError):
        started = None
    if started is None:
        m = _EVO_START_NAME_RE.match(vpath.stem)
        if m:
            try:
                started = datetime(*(int(x) for x in m.groups()))
            except ValueError:
                started = None
    if started is None:
        return None
    try:
        return int(round(started.timestamp() * 1000))
    except (OverflowError, OSError, ValueError):
        return None


def build_autocut_upload_meta(
    video_path: Path | str,
    clip: dict,
    *,
    source_start_ms: int | None = None,
    offset_minutes: int | None = None,
) -> dict | None:
    """生成上传片段登记时的 `autoCut` + `recordingTime`（与复盘房服务端 auto_cut.go / arrangement.go 对齐）。

    - startMs / endMs：片段在整局录像里的起止（毫秒，startMs 为关键帧吸附后的实际起点）；requestedStartMs / requestedEndMs 为 AI 原始区间
    - offsetMinutes：本机相对 UTC 的偏移分钟，东八区为 +480（服务端 `FixedZone(offset*60)`）
    - recordingTime.at = 录像开始时刻 + startMs，source = "filename_start"，服务端 `origin = at - startMs` 即还原录像开始时刻
    取不到录像开始时刻时返回 None（照常上传，只是不参与自动分组）。
    """
    if source_start_ms is None:
        source_start_ms = parse_recording_start_ms(video_path)
    if source_start_ms is None:
        return None
    start_ms = int(round(float(clip["actualStart"]) * 1000))
    end_ms = int(round(float(clip["actualEnd"]) * 1000))
    if start_ms < 0 or end_ms <= start_ms:
        return None
    at = int(source_start_ms) + start_ms
    if offset_minutes is None:
        try:
            offset = datetime.fromtimestamp(at / 1000).astimezone().utcoffset()
            offset_minutes = int(round(offset.total_seconds() / 60)) if offset is not None else 0
        except (OverflowError, OSError, ValueError):
            offset_minutes = 0
    auto_cut = {
        "startMs": start_ms,
        "endMs": end_ms,
        "offsetMinutes": int(offset_minutes),
    }
    if clip.get("requestedStart") is not None and clip.get("requestedEnd") is not None:
        req_start = max(start_ms, int(round(float(clip["requestedStart"]) * 1000)))
        req_end = min(end_ms, int(round(float(clip["requestedEnd"]) * 1000)))
        if req_end > req_start:
            auto_cut["requestedStartMs"] = req_start
            auto_cut["requestedEndMs"] = req_end
    return {"autoCut": auto_cut, "recordingTime": {"at": at, "source": "filename_start"}}


class AutoCutController:
    """后台串行自动剪辑队列：接收 Evo 录屏完成事件或手动触发，切片后自动入队上传复盘房。"""

    def __init__(self, service, *, ffmpeg_finder, recording_dir_getter, data_dir: Path | str = DATA_DIR):
        self._service = service
        self._ffmpeg_finder = ffmpeg_finder
        self._recording_dir_getter = recording_dir_getter
        self._data_dir = Path(data_dir)
        self._lock = threading.RLock()
        self._enabled = True
        self._export_mode = "mix"
        self._jobs: list[dict] = []
        self._queue: queue.Queue[dict] = queue.Queue()
        self._cancel = threading.Event()
        self._worker = threading.Thread(target=self._loop, name="rr-autocut", daemon=True)
        self._worker.start()

    def configure(self, *, enabled: bool | None = None, export_mode: str | None = None) -> dict:
        with self._lock:
            if enabled is not None:
                self._enabled = bool(enabled)
            if export_mode in ("mix", "game"):
                self._export_mode = export_mode
            return self.status()

    def on_recording_saved(self, video_path: Path | str) -> dict | None:
        with self._lock:
            if not self._enabled:
                return None
        sess = (self._service.state_view() or {}).get("session")
        if not sess:
            return None
        return self.enqueue(video_path, trigger="evo-recording")

    def enqueue(self, video_path: Path | str, *, trigger: str = "manual") -> dict:
        vpath = Path(video_path).resolve()
        if not vpath.is_file():
            raise ValueError("待自动剪辑的录像文件不存在")
        job = {
            "id": f"ac-{int(time.time() * 1000)}-{vpath.stem[:16]}",
            "video": vpath.name,
            "path": str(vpath),
            "trigger": trigger,
            "stage": "queued",
            "percent": 0,
            "tracks": None,
            "clips_count": 0,
            "uploaded_count": 0,
            "elapsed_s": 0.0,
            "error": "",
            "created_at": time.time(),
        }
        with self._lock:
            self._jobs.append(job)
            if len(self._jobs) > JOB_HISTORY_LIMIT:
                self._jobs = self._jobs[-JOB_HISTORY_LIMIT:]
        self._queue.put(job)
        return dict(job)

    def _update(self, job: dict, **fields) -> None:
        with self._lock:
            job.update(fields)

    def _loop(self) -> None:
        while True:
            job = self._queue.get()
            started = time.perf_counter()
            try:
                self._run_job(job)
            except Exception as exc:
                self._update(job, stage="failed", error=str(exc), elapsed_s=round(time.perf_counter() - started, 2))
                log.warning("复盘房自动剪辑失败（%s）：%s", job.get("video"), exc)
            else:
                self._update(job, elapsed_s=round(time.perf_counter() - started, 2))
            finally:
                self._queue.task_done()

    def _run_job(self, job: dict) -> None:
        sess = (self._service.state_view() or {}).get("session")
        if not sess:
            raise RuntimeError("当前未加入复盘房，已跳过自动剪辑")
        ffmpeg = self._ffmpeg_finder() if callable(self._ffmpeg_finder) else None
        if not ffmpeg:
            raise RuntimeError("未找到 Evo 内置 ffmpeg.exe，无法自动剪辑")
        with self._lock:
            export_mode = self._export_mode

        def on_prog(stage: str, pct: int) -> None:
            self._update(job, stage=stage, percent=pct)

        det = detect_combat_segments(
            job["path"],
            ffmpeg_path=ffmpeg,
            server_url=sess["server_url"],
            data_dir=self._data_dir,
            export_mode=export_mode,
            on_progress=on_prog,
            cancel=self._cancel,
        )
        tracks = det["tracks"]
        candidates = det["candidates"]
        self._update(job, tracks=tracks, clips_count=len(candidates))
        if not candidates:
            self._update(job, stage="empty", percent=100)
            return

        self._update(job, stage="cutting", percent=82)
        out_root = Path(self._recording_dir_getter()) / "ApexLocalCut"
        sliced = slice_combat_clips(
            ffmpeg,
            job["path"],
            candidates,
            export_track_index=tracks["export_index"],
            output_root=out_root,
            cancel=self._cancel,
        )
        clips = sliced["clips"]
        self._update(job, stage="uploading", percent=90, clips_count=len(clips))
        uploaded = 0
        source_start_ms = parse_recording_start_ms(job["path"])
        for item in clips:
            extra_meta = build_autocut_upload_meta(job["path"], item, source_start_ms=source_start_ms)
            if extra_meta:
                self._service.upload_local_file(item["path"], extra_meta=extra_meta)
            else:
                self._service.upload_local_file(item["path"])
            uploaded += 1
            self._update(job, uploaded_count=uploaded)
        self._update(job, stage="done", percent=100)

    def status(self) -> dict:
        with self._lock:
            return {
                "enabled": self._enabled,
                "export_mode": self._export_mode,
                "jobs": [dict(j) for j in reversed(self._jobs[-12:])],
            }
