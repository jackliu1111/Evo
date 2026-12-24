"""M2 & M3 回归测试：音轨智能判断、战斗区间后处理、Mel 前端、模型校验、轻后台内存与指标接口。"""

from __future__ import annotations

import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
CODE = ROOT / "code"
if str(CODE) not in sys.path:
    sys.path.insert(0, str(CODE))

import review_room_autocut as ac  # noqa: E402


class ReviewRoomAutoCutTests(unittest.TestCase):
    def test_audio_track_selection_evo_sidecar_and_fallback(self):
        with tempfile.TemporaryDirectory(prefix="evo-ac-track-") as tmp:
            v1 = Path(tmp) / "match1.mp4"
            v1.write_bytes(b"fake")
            v1.with_suffix(".json").write_text(
                json.dumps({"audio": {"tracks": ["mix", "game", "mic"]}}, ensure_ascii=False),
                encoding="utf-8",
            )
            sel_mix = ac.select_audio_tracks(v1, export_mode="mix")
            self.assertEqual(sel_mix["analysis_index"], 1)
            self.assertEqual(sel_mix["analysis_role"], "game")
            self.assertEqual(sel_mix["export_index"], 0)
            self.assertEqual(sel_mix["export_role"], "mix")
            self.assertEqual(sel_mix["source"], "sidecar")

            sel_game = ac.select_audio_tracks(v1, export_mode="game")
            self.assertEqual(sel_game["analysis_index"], 1)
            self.assertEqual(sel_game["export_index"], 1)
            self.assertEqual(sel_game["export_role"], "game")

            v2 = Path(tmp) / "match2.mp4"
            v2.write_bytes(b"fake")
            v2.with_suffix(".json").write_text(
                json.dumps({"audio": {"tracks": ["mic", "game"]}}, ensure_ascii=False),
                encoding="utf-8",
            )
            sel_no_mix = ac.select_audio_tracks(v2, export_mode="mix")
            self.assertEqual(sel_no_mix["analysis_index"], 1)
            self.assertEqual(sel_no_mix["export_index"], 1)

            v3 = Path(tmp) / "match3.mp4"
            v3.write_bytes(b"fake")
            v3.with_suffix(".json").write_text(
                json.dumps({"audio": {"tracks": ["system", "mic"]}}, ensure_ascii=False),
                encoding="utf-8",
            )
            sel_sys = ac.select_audio_tracks(v3, export_mode="mix")
            self.assertEqual(sel_sys["analysis_index"], 0)
            self.assertEqual(sel_sys["analysis_role"], "system")

            v4 = Path(tmp) / "single.mp4"
            v4.write_bytes(b"fake")
            sel_single = ac.select_audio_tracks(v4, export_mode="mix")
            self.assertEqual(sel_single["analysis_index"], 0)
            self.assertEqual(sel_single["export_index"], 0)

    def test_combat_postprocess_denoise_and_merge(self):
        # 200 秒录像，25 fps 帧率 -> 5000 帧
        duration = 200.0
        frame_count = int(duration / ac.FRAME_SECONDS)

        # 1) 孤立 0.2s 短噪声应被去噪过滤
        gun_noise = [0.0] * (frame_count * 2)
        gre_zero = [0.0] * frame_count
        for f in range(500, 505):  # 0.2 秒
            gun_noise[f * 2] = 0.95
        self.assertEqual(
            ac.detect_combat_regions(
                gunshot_scores=gun_noise,
                grenade_scores=gre_zero,
                frame_count=frame_count,
                duration=duration,
            ),
            [],
        )

        # 2) 两段相隔 10 秒的持续交火（20..26s 与 36..42s）应合并为一段并前后各补 5 秒
        # 以及 120..126s 的远距离交火应保持为独立第二段
        gun = [0.0] * (frame_count * 2)
        for start_s, end_s in ((20.0, 26.0), (36.0, 42.0), (120.0, 126.0)):
            f0 = int(start_s / ac.FRAME_SECONDS)
            f1 = int(end_s / ac.FRAME_SECONDS)
            for f in range(f0, f1):
                gun[f * 2] = 0.92
                gun[f * 2 + 1] = 0.85

        regions = ac.detect_combat_regions(
            gunshot_scores=gun,
            grenade_scores=gre_zero,
            frame_count=frame_count,
            duration=duration,
        )
        self.assertEqual(len(regions), 2)
        self.assertAlmostEqual(regions[0]["start"], 15.0, delta=0.5)
        self.assertAlmostEqual(regions[0]["end"], 47.0, delta=0.5)
        self.assertAlmostEqual(regions[1]["start"], 115.0, delta=0.5)
        self.assertAlmostEqual(regions[1]["end"], 131.0, delta=0.5)

    def test_sed_mel_frontend_shape_and_finite(self):
        try:
            import numpy as np
        except ImportError:
            self.skipTest("numpy not installed in this environment")
        cfg = ac.load_frontend_config()
        samples = int(cfg["samples"])
        t = np.arange(samples, dtype=np.float32) / float(ac.SAMPLE_RATE)
        sine = (0.25 * np.sin(2.0 * np.pi * 440.0 * t)).astype(np.float32)
        mel_sine = ac.compute_sed_mel(sine, cfg)
        mel_zero = ac.compute_sed_mel(np.zeros(samples, dtype=np.float32), cfg)
        self.assertEqual(mel_sine.shape, (128, 1000))
        self.assertEqual(mel_sine.dtype, np.float32)
        self.assertTrue(bool(np.all(np.isfinite(mel_sine))))
        self.assertGreater(float(mel_sine.mean()), float(mel_zero.mean()))

    def test_ensure_model_file_download_verify_and_tamper_rejection(self):
        payload = b"ONNX-TEST-WEIGHTS-" * 1024
        sha = hashlib.sha256(payload).hexdigest()
        hits = {"count": 0, "corrupt": False}

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def do_GET(self):
                hits["count"] += 1
                data = (b"X" * len(payload)) if hits["corrupt"] else payload
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            base = f"http://127.0.0.1:{port}"
            mf = {"modelFile": "test-model.onnx", "bytes": len(payload), "sha256": sha}
            with tempfile.TemporaryDirectory(prefix="evo-ac-model-") as tmp:
                # 校验篡改拒绝且不留 .part 残留
                hits["corrupt"] = True
                with self.assertRaises(RuntimeError):
                    ac.ensure_model_file(base, data_dir=tmp, manifest=mf)
                model_dir = Path(tmp) / "models" / "efficientsed"
                self.assertEqual(list(model_dir.glob("*.part")), [])

                # 正常下载并命中二次缓存复用
                hits["corrupt"] = False
                hits["count"] = 0
                p1 = ac.ensure_model_file(base, data_dir=tmp, manifest=mf)
                self.assertTrue(p1.is_file())
                self.assertEqual(hits["count"], 1)
                p2 = ac.ensure_model_file(base, data_dir=tmp, manifest=mf)
                self.assertEqual(p1, p2)
                self.assertEqual(hits["count"], 1)
        finally:
            server.shutdown()
            server.server_close()

    def test_keyframe_snap_and_safe_stem(self):
        keys = [0.0, 2.0, 4.0, 6.0, 8.0, 10.0, 12.0]
        self.assertEqual(ac.snap_start_to_keyframe(11.3, keys), 10.0)
        self.assertEqual(ac.snap_start_to_keyframe(0.5, keys), 0.0)
        self.assertEqual(ac.snap_start_to_keyframe(10.0, keys), 10.0)

        cleaned = ac.safe_stem('Apex: 对局<1>/测试?"*' + "长" * 40 + ".mp4")
        self.assertLessEqual(len(cleaned.encode("utf-8")), 80)
        for ch in '<>:"/\\|?*':
            self.assertNotIn(ch, cleaned)

    def test_match_recording_saved_listener_hook(self):
        try:
            import numpy  # noqa: F401 提前导入，避免 patch.dict 退出时移除 C 扩展导致后续用例重载失败
        except ImportError:
            self.skipTest("numpy not installed in this environment")
        stubs = {}
        for mod_name in ("cv2", "onnxruntime", "rapidocr", "rapidocr_onnxruntime"):
            if mod_name not in sys.modules:
                stubs[mod_name] = SimpleNamespace(RapidOCR=object, __file__=__file__)
        with mock.patch.dict(sys.modules, stubs):
            try:
                import match_recording
            except ImportError as exc:
                self.skipTest(f"match_recording dependencies not installed: {exc}")
        seen: list[str] = []
        logs: list[str] = []

        def bad_listener(_path):
            raise RuntimeError("boom")

        def good_listener(path):
            seen.append(str(path))

        match_recording.register_recording_saved_listener(bad_listener)
        match_recording.register_recording_saved_listener(good_listener)
        try:
            match_recording._notify_recording_saved(Path("/tmp/demo.mp4"), logs.append)
            self.assertEqual(seen, [str(Path("/tmp/demo.mp4"))])
            self.assertTrue(any("录像完成回调出错" in x for x in logs))
        finally:
            with match_recording._SAVED_LOCK:
                if bad_listener in match_recording._SAVED_LISTENERS:
                    match_recording._SAVED_LISTENERS.remove(bad_listener)
                if good_listener in match_recording._SAVED_LISTENERS:
                    match_recording._SAVED_LISTENERS.remove(good_listener)

    def test_app_window_deactivate_low_memory_and_live_room_no_suspend(self):
        if sys.platform != "win32":
            self.skipTest("app_window imports Win32 DLLs on Windows")
        win_state = SimpleNamespace(Normal="Normal", Minimized="Minimized", Maximized="Maximized")
        mem_level = SimpleNamespace(Low="Low", Normal="Normal")
        fake_modules = {
            "webview": SimpleNamespace(settings={}, FileDialog=SimpleNamespace(FOLDER=0, SAVE=1)),
            "System": SimpleNamespace(Action=lambda fn: fn),
            "System.Windows": SimpleNamespace(),
            "System.Windows.Forms": SimpleNamespace(FormWindowState=win_state),
            "Microsoft": SimpleNamespace(),
            "Microsoft.Web": SimpleNamespace(),
            "Microsoft.Web.WebView2": SimpleNamespace(),
            "Microsoft.Web.WebView2.Core": SimpleNamespace(CoreWebView2MemoryUsageTargetLevel=mem_level),
        }

        class FakeCore:
            def __init__(self, source):
                self.Source = source
                self.IsDocumentPlayingAudio = False
                self.IsSuspended = False
                self.MemoryUsageTargetLevel = "Normal"
                self.suspend_calls = 0

            def TrySuspendAsync(self):
                self.suspend_calls += 1
                return True

            def Resume(self):
                self.IsSuspended = False

        with mock.patch.dict(sys.modules, fake_modules):
            import app_window

            core = FakeCore("http://127.0.0.1:5000/review-room")
            wv = SimpleNamespace(CoreWebView2=core, Visible=True)
            form = SimpleNamespace(
                IsDisposed=False,
                Disposing=False,
                WindowState=win_state.Normal,
                browser=SimpleNamespace(webview=wv),
            )
            api = app_window.WindowApi("http://127.0.0.1:5000/")
            api._window = SimpleNamespace(native=form, events=SimpleNamespace(closed=threading.Event()))
            api._on_ui = lambda fn: fn()

            # 切到游戏导致窗口失焦：立刻切到 Low 水位，但不调度 TrySuspendAsync
            api._on_deactivate(None, None)
            self.assertEqual(core.MemoryUsageTargetLevel, "Low")
            self.assertIsNone(api._suspend_timer)

            # 切回 Evo 窗口：恢复 Normal 水位
            api._on_activated(None, None)
            self.assertEqual(core.MemoryUsageTargetLevel, "Normal")

            # 复盘房页最小化时仅降水位，不挂起渲染进程（保活 WebSocket）
            form.WindowState = win_state.Minimized
            api._sync_memory_target(core)
            api._cancel_suspend_timer()
            api._try_suspend_on_ui(core)
            self.assertEqual(core.MemoryUsageTargetLevel, "Low")
            self.assertEqual(core.suspend_calls, 0)

    def test_flask_autocut_config_metrics_and_nvenc_b0(self):
        # 验证私房分支 recording.json N 卡 B 帧预设为 0（16 GiB 机器省内存）
        rec_cfg = json.loads((ROOT / "config" / "recording.json").read_text(encoding="utf-8"))
        self.assertEqual(rec_cfg["b_frames"]["nvenc"], 0)

        try:
            import flask  # noqa: F401
        except ImportError:
            self.skipTest("flask not installed in this environment")

        with tempfile.TemporaryDirectory(prefix="evo-ac-flask-") as tmp:
            old_cache_env = os.environ.get("EVO_REVIEW_CACHE_DIR")
            os.environ["EVO_REVIEW_CACHE_DIR"] = str(Path(tmp) / "cache")
            try:
                import app_settings
                import panel_app
                import panel_review_room

                with mock.patch.object(app_settings, "set_value", lambda _k, _v: None):
                    panel_review_room._service = None
                    panel_review_room._autocut = None
                    client = panel_app.app.test_client()
                    tok = panel_app.app.config["TOKEN"]

                    # 配置自动剪辑与轻量后台卸载
                    r_bad = client.post(
                        "/review-room/api/autocut/config",
                        data={"token": tok, "export_mode": "invalid"},
                    )
                    self.assertEqual(r_bad.status_code, 400)

                    r_cfg = client.post(
                        "/review-room/api/autocut/config",
                        data={"token": tok, "enabled": "0", "export_mode": "game", "bg_unload": "1"},
                    )
                    self.assertEqual(r_cfg.status_code, 200)
                    body = r_cfg.get_json()
                    self.assertFalse(body["autocut"]["enabled"])
                    self.assertEqual(body["autocut"]["export_mode"], "game")

                    # 无口令拒绝 /metrics，有口令返回内存与 Range 延迟统计
                    self.assertEqual(client.get("/review-room/api/metrics").status_code, 403)
                    r_met = client.get("/review-room/api/metrics", headers={"X-Evo-Token": tok})
                    self.assertEqual(r_met.status_code, 200)
                    m = r_met.get_json()
                    self.assertTrue(m["ok"])
                    self.assertIn("memory", m)
                    self.assertIn("range_ms", m)
                    self.assertIn("webview2_mb", m["memory"])
            finally:
                if old_cache_env is None:
                    os.environ.pop("EVO_REVIEW_CACHE_DIR", None)
                else:
                    os.environ["EVO_REVIEW_CACHE_DIR"] = old_cache_env


if __name__ == "__main__":
    unittest.main(verbosity=2)
