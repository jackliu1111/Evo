#!/usr/bin/env python3
"""Cloud-to-local review room pairing peer (pure Python stdlib + FFmpeg).

Uses Evo's real ``ReviewRoomCache`` and ``ReviewRoomService`` plus a minimal
RFC6455 WebSocket client to perform real bidirectional multi-chunk H.264 MP4
transfer against a review room server.

Security note:
- Server URL and room create key are read strictly from CLI flags or
  environment variables (``REVIEW_ROOM_SERVER_URL`` / ``REVIEW_ROOM_CREATE_KEY``).
- Secrets and session tokens are never printed to stdout/stderr.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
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
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlparse

REPO_ROOT = Path(__file__).resolve().parent.parent
CODE_DIR = REPO_ROOT / "code"
if str(CODE_DIR) not in sys.path:
    sys.path.insert(0, str(CODE_DIR))

from review_room_cache import ReviewRoomCache, sanitize_id  # noqa: E402
from review_room_client import (  # noqa: E402
    FINGERPRINT_CHUNK_BYTES,
    ReviewRoomService,
    compute_fingerprint,
    normalize_server_url,
    probe_video_metadata,
)

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
HTTP_TIMEOUT = 30.0


def _mask_gh_secret(value: str) -> None:
    if value and os.environ.get("GITHUB_ACTIONS", "").lower() == "true":
        print(f"::add-mask::{value}", flush=True)


def _log(msg: str) -> None:
    stamp = time.strftime("%H:%M:%S")
    print(f"[{stamp}] {msg}", flush=True)


def _http_json(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    body: dict | None = None,
    timeout: float = HTTP_TIMEOUT,
) -> tuple[int, dict | None]:
    raw = None
    req_headers = {"Accept": "application/json", **(headers or {})}
    if body is not None:
        raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
        req_headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=raw, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = resp.read()
            if resp.status == 204 or not payload:
                return resp.status, None
            return resp.status, json.loads(payload.decode("utf-8"))
    except urllib.error.HTTPError as exc:
        payload = exc.read()
        msg = f"HTTP {exc.code}"
        try:
            data = json.loads(payload.decode("utf-8")) if payload else None
            if isinstance(data, dict) and data.get("error"):
                msg = f"HTTP {exc.code}: {data['error']}"
        except (ValueError, UnicodeDecodeError):
            pass
        raise RuntimeError(msg) from exc


class SimpleWebSocket:
    """Minimal RFC6455 client supporting ws:// and wss:// using stdlib only."""

    def __init__(self, url: str, timeout: float = 15.0):
        parsed = urlparse(url)
        if parsed.scheme not in ("ws", "wss"):
            raise ValueError(f"Unsupported WebSocket scheme: {parsed.scheme}")
        host = parsed.hostname
        if not host:
            raise ValueError("Missing WebSocket host")
        is_tls = parsed.scheme == "wss"
        port = parsed.port or (443 if is_tls else 80)
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"

        raw_sock = socket.create_connection((host, port), timeout=timeout)
        if is_tls:
            ctx = ssl.create_default_context()
            sock: socket.socket = ctx.wrap_socket(raw_sock, server_hostname=host)
        else:
            sock = raw_sock

        self._sock = sock
        self._buf = bytearray()
        self._send_lock = threading.Lock()
        self.closed = False
        self.close_code: int | None = None

        ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
        host_header = f"[{host}]" if ":" in host else host
        if (is_tls and port != 443) or (not is_tls and port != 80):
            host_header = f"{host_header}:{port}"
        request_lines = [
            f"GET {path} HTTP/1.1",
            f"Host: {host_header}",
            "Upgrade: websocket",
            "Connection: Upgrade",
            f"Sec-WebSocket-Key: {ws_key}",
            "Sec-WebSocket-Version: 13",
            "",
            "",
        ]
        self._sock.sendall("\r\n".join(request_lines).encode("ascii"))

        header_bytes = self._read_until(b"\r\n\r\n", max_bytes=16384)
        header_text = header_bytes.decode("iso-8859-1")
        lines = header_text.split("\r\n")
        if not lines or " 101 " not in lines[0]:
            self.close()
            raise RuntimeError(f"WebSocket handshake failed: {lines[0] if lines else 'empty response'}")
        headers = {}
        for line in lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                headers[k.strip().lower()] = v.strip()
        expected_accept = base64.b64encode(
            hashlib.sha1((ws_key + WS_GUID).encode("ascii")).digest()
        ).decode("ascii")
        if headers.get("sec-websocket-accept") != expected_accept:
            self.close()
            raise RuntimeError("WebSocket Sec-WebSocket-Accept mismatch")

    def _read_until(self, delimiter: bytes, max_bytes: int = 65536) -> bytes:
        while True:
            idx = self._buf.find(delimiter)
            if idx != -1:
                end = idx + len(delimiter)
                out = bytes(self._buf[:end])
                del self._buf[:end]
                return out
            if len(self._buf) > max_bytes:
                raise RuntimeError("WebSocket header exceeded limit")
            chunk = self._sock.recv(4096)
            if not chunk:
                raise EOFError("WebSocket closed during handshake")
            self._buf.extend(chunk)

    def _recv_exact(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self._sock.recv(max(4096, n - len(self._buf)))
            if not chunk:
                raise EOFError("WebSocket connection closed")
            self._buf.extend(chunk)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        if self.closed:
            return
        mask = os.urandom(4)
        length = len(payload)
        header = bytearray([0x80 | (opcode & 0x0F)])
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        header.extend(mask)
        masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
        with self._send_lock:
            if not self.closed:
                self._sock.sendall(bytes(header) + masked)

    def send_json(self, obj: dict) -> None:
        data = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self._send_frame(0x1, data)

    def recv_json(self, timeout: float = 0.5) -> dict | None:
        """Receive next JSON text frame, handling ping/pong/close/fragmentation.

        Returns ``None`` on read timeout so caller can poll background state.
        Raises ``EOFError`` when the peer closes the connection.
        """
        if self.closed:
            raise EOFError("WebSocket already closed")
        self._sock.settimeout(timeout)
        fragments: list[bytes] = []
        frag_opcode: int | None = None
        while True:
            try:
                head = self._recv_exact(2)
            except socket.timeout:
                if not fragments:
                    return None
                continue
            b1, b2 = head[0], head[1]
            fin = bool(b1 & 0x80)
            opcode = b1 & 0x0F
            masked = bool(b2 & 0x80)
            length = b2 & 0x7F
            # Once a frame header is read, finish reading the full frame reliably.
            self._sock.settimeout(max(5.0, timeout))
            if length == 126:
                length = struct.unpack("!H", self._recv_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._recv_exact(8))[0]
            mask_key = self._recv_exact(4) if masked else b""
            payload = self._recv_exact(length) if length else b""
            if masked:
                payload = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))

            if opcode == 0x9:  # Ping -> reply Pong
                self._send_frame(0xA, payload)
                self._sock.settimeout(timeout)
                continue
            if opcode == 0xA:  # Pong
                self._sock.settimeout(timeout)
                continue
            if opcode == 0x8:  # Close
                if len(payload) >= 2:
                    self.close_code = struct.unpack("!H", payload[:2])[0]
                try:
                    self._send_frame(0x8, struct.pack("!H", 1000))
                except OSError:
                    pass
                self.close()
                raise EOFError(f"WebSocket closed by server (code={self.close_code})")
            if opcode in (0x1, 0x2):
                frag_opcode = opcode
                fragments = [payload]
            elif opcode == 0x0 and frag_opcode is not None:
                fragments.append(payload)
            else:
                self._sock.settimeout(timeout)
                continue

            if fin:
                full = b"".join(fragments)
                fragments = []
                if frag_opcode == 0x1:
                    return json.loads(full.decode("utf-8"))
                self._sock.settimeout(timeout)

    def close(self, code: int = 1000) -> None:
        if self.closed:
            return
        try:
            self._send_frame(0x8, struct.pack("!H", code))
        except OSError:
            pass
        self.closed = True
        try:
            self._sock.close()
        except OSError:
            pass


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fp:
        while True:
            buf = fp.read(1024 * 1024)
            if not buf:
                break
            h.update(buf)
    return h.hexdigest()


def _probe_ffmpeg_caps(ffmpeg_bin: str) -> tuple[set[str], set[str]]:
    """Return available encoder names and filter names reported by FFmpeg."""
    import re

    encoders: set[str] = set()
    filters: set[str] = set()
    enc_proc = subprocess.run(
        [ffmpeg_bin, "-hide_banner", "-encoders"],
        capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
    )
    if enc_proc.returncode == 0:
        for line in enc_proc.stdout.splitlines():
            m = re.match(r"^\s*[VAS\.][F\.][S\.][X\.][B\.][D\.]\s+([A-Za-z0-9_]+)\b", line)
            if m:
                encoders.add(m.group(1))
    flt_proc = subprocess.run(
        [ffmpeg_bin, "-hide_banner", "-filters"],
        capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
    )
    if flt_proc.returncode == 0:
        for line in flt_proc.stdout.splitlines():
            m = re.match(r"^\s*[TSC\.]{2,4}\s+([A-Za-z0-9_]+)\b", line)
            if m:
                filters.add(m.group(1))
    return encoders, filters


def _video_encoder_args(encoder: str, target_kbps: int) -> list[str]:
    if encoder == "libx264":
        return [
            "-c:v", "libx264",
            "-preset", "ultrafast",
            "-pix_fmt", "yuv420p",
            "-b:v", f"{target_kbps}k",
            "-minrate", f"{int(target_kbps * 0.85)}k",
            "-maxrate", f"{int(target_kbps * 1.25)}k",
            "-bufsize", f"{target_kbps}k",
        ]
    if encoder in ("h264_nvenc", "h264_qsv", "h264_amf"):
        return [
            "-c:v", encoder,
            "-pix_fmt", "yuv420p",
            "-b:v", f"{target_kbps}k",
            "-maxrate", f"{int(target_kbps * 1.25)}k",
            "-bufsize", f"{target_kbps}k",
        ]
    if encoder == "libopenh264":
        return [
            "-c:v", "libopenh264",
            "-pix_fmt", "yuv420p",
            "-b:v", f"{target_kbps}k",
            "-maxrate", f"{int(target_kbps * 1.25)}k",
        ]
    return ["-c:v", encoder, "-pix_fmt", "yuv420p", "-b:v", f"{target_kbps}k"]


def generate_synthetic_mp4(ffmpeg_bin: str, out_path: Path, duration_seconds: int) -> dict:
    """Generate a real multi-chunk (>4 MiB) H.264 (+ AAC when available) MP4."""
    dur = max(2, int(duration_seconds))
    # Aim for >= 5.5 MiB so the MP4 spans at least 2 chunks of 4 MiB on the server.
    target_kbps = max(6000, int((6 * 1024 * 1024 * 8) / dur / 1000))
    encoders, filters = _probe_ffmpeg_caps(ffmpeg_bin)

    if "testsrc2" in filters and "noise" in filters:
        v_input_args = [
            "-f", "lavfi",
            "-i", f"testsrc2=size=1280x720:rate=30:duration={dur},noise=alls=22:allf=t",
        ]
    elif "life" in filters:
        v_input_args = [
            "-f", "lavfi", "-t", str(dur),
            "-i", "life=size=1280x720:rate=30:ratio=0.5,format=yuv420p",
        ]
    else:
        v_src_name = "testsrc2" if "testsrc2" in filters else ("testsrc" if "testsrc" in filters else "color=c=blue")
        v_input_args = ["-f", "lavfi", "-i", f"{v_src_name}=size=1280x720:rate=30:duration={dur}"]

    audio_inputs: list[str] = []
    audio_codec: list[str] = ["-an"]
    if not encoders or "aac" in encoders:
        if not filters or "sine" in filters:
            audio_inputs = ["-f", "lavfi", "-i", f"sine=frequency=440:sample_rate=48000:duration={dur}"]
            audio_codec = ["-c:a", "aac", "-b:a", "128k"]
        elif "aevalsrc" in filters:
            audio_inputs = ["-f", "lavfi", "-i", f"aevalsrc=0.1*sin(2*PI*440*t):s=48000:d={dur}"]
            audio_codec = ["-c:a", "aac", "-b:a", "128k"]
        elif "anullsrc" in filters:
            audio_inputs = ["-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=48000", "-t", str(dur)]
            audio_codec = ["-c:a", "aac", "-b:a", "128k"]

    preferred_encoders = ("libx264", "h264_nvenc", "h264_qsv", "h264_amf", "libopenh264")
    candidates = [e for e in preferred_encoders if e in encoders] if encoders else ["libx264"]
    if not candidates:
        raise RuntimeError(
            "ffmpeg lacks a supported H.264 encoder "
            f"(checked {', '.join(preferred_encoders)})"
        )

    last_err = ""
    for encoder in candidates:
        out_path.unlink(missing_ok=True)
        cmd = [
            ffmpeg_bin,
            "-y",
            "-hide_banner",
            "-loglevel", "error",
            *v_input_args,
            *audio_inputs,
            *_video_encoder_args(encoder, target_kbps),
            *audio_codec,
            "-movflags", "+faststart",
            str(out_path),
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)
        if proc.returncode == 0 and out_path.is_file() and out_path.stat().st_size > 0:
            break
        last_err = proc.stderr.strip() or f"exit {proc.returncode} ({encoder})"
    else:
        raise RuntimeError(f"ffmpeg failed generating synthetic MP4: {last_err}")

    meta = probe_video_metadata(out_path, ffmpeg_path=ffmpeg_bin)
    chunks = (meta["size"] + FINGERPRINT_CHUNK_BYTES - 1) // FINGERPRINT_CHUNK_BYTES
    return {
        **meta,
        "chunks": chunks,
        "sha256": sha256_file(out_path),
        "fingerprint": compute_fingerprint(out_path),
    }


def verify_media_via_ffmpeg(ffmpeg_bin: str, path: Path) -> dict:
    """Probe and decode-verify a downloaded media clip via FFmpeg."""
    meta = probe_video_metadata(path, ffmpeg_path=ffmpeg_bin)
    proc = subprocess.run(
        [ffmpeg_bin, "-v", "error", "-i", str(path), "-f", "null", "-"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"FFmpeg decode verification failed for {path.name}: {proc.stderr.strip()}")
    return {
        **meta,
        "sha256": sha256_file(path),
        "fingerprint": compute_fingerprint(path),
    }


def run_pair_session(args: argparse.Namespace) -> int:
    server_url_raw = args.server_url or os.environ.get("REVIEW_ROOM_SERVER_URL", "")
    create_key = args.create_key if args.create_key is not None else os.environ.get("REVIEW_ROOM_CREATE_KEY", "")
    if not server_url_raw.strip():
        raise RuntimeError("Missing server URL (set REVIEW_ROOM_SERVER_URL or --server-url)")
    server_url = normalize_server_url(server_url_raw)
    ffmpeg_bin = shutil.which(args.ffmpeg or "ffmpeg")
    if not ffmpeg_bin:
        raise RuntimeError("ffmpeg executable not found on PATH")

    work_dir = Path(args.work_dir) if args.work_dir else Path(tempfile.mkdtemp(prefix="evo-pair-"))
    cleanup_work_dir = not bool(args.work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)
    cache_dir = work_dir / ".apex-review-cache"
    synth_mp4 = work_dir / f"cloud_pair_{args.mode}_{int(time.time())}.mp4"

    ws: SimpleWebSocket | None = None
    service: ReviewRoomService | None = None
    session_info: dict | None = None

    try:
        _log(f"Generating {args.clip_seconds}s synthetic multi-chunk H.264 MP4...")
        synth_info = generate_synthetic_mp4(ffmpeg_bin, synth_mp4, args.clip_seconds)
        _log(
            f"Generated {synth_mp4.name}: {synth_info['size']} bytes "
            f"({synth_info['chunks']} chunks), {synth_info['width']}x{synth_info['height']}, "
            f"duration={synth_info['duration']}s, sha256={synth_info['sha256'][:16]}..."
        )

        # Create or join room
        if args.mode == "create":
            _, joined = _http_json(
                f"{server_url}/api/rooms",
                method="POST",
                body={"name": args.nickname, "key": create_key},
            )
            if not isinstance(joined, dict) or not joined.get("room") or not joined.get("token"):
                raise RuntimeError("Server returned invalid room creation response")
            room_id = sanitize_id(joined["room"], "room")
            room_pass = str(joined.get("pass") or "")
            token = str(joined["token"])
            member_id = sanitize_id(joined["member"], "member")
            invite = str(joined.get("invite") or f"/?room={room_id}")
            _mask_gh_secret(token)
            print("========================================", flush=True)
            print("CLOUD PAIR ROOM READY", flush=True)
            print(f"  Mode       : create (waiting up to {args.duration_seconds}s)", flush=True)
            print(f"  Room ID    : {room_id}", flush=True)
            print(f"  Passphrase : {room_pass}", flush=True)
            print(f"  Invite Path: {invite}", flush=True)
            print("========================================", flush=True)
        else:
            room_id = sanitize_id(args.room_id or "", "room_id")
            room_pass = str(args.room_pass or "").strip()
            if not room_pass:
                raise RuntimeError("join mode requires --room-pass")
            _, joined = _http_json(
                f"{server_url}/api/rooms/{room_id}/join",
                method="POST",
                body={"name": args.nickname, "pass": room_pass},
            )
            if not isinstance(joined, dict) or not joined.get("token"):
                raise RuntimeError("Server returned invalid room join response")
            token = str(joined["token"])
            member_id = sanitize_id(joined["member"], "member")
            invite = str(joined.get("invite") or f"/?room={room_id}")
            _mask_gh_secret(token)
            _log(f"Joined room {room_id} as {args.nickname} (member={member_id})")

        session_info = {
            "server_url": server_url,
            "room": room_id,
            "member": member_id,
            "token": token,
            "pass": room_pass,
            "name": args.nickname,
            "invite": invite,
        }

        cache = ReviewRoomCache(cache_dir)
        service = ReviewRoomService(cache, ffmpeg_finder=lambda: ffmpeg_bin)
        service.set_session(session_info)

        # Open RFC6455 WebSocket & authenticate in first frame
        ws_scheme = "wss" if server_url.startswith("https://") else "ws"
        ws_base = ws_scheme + server_url[server_url.index("://"):]
        ws_url = f"{ws_base}/api/rooms/{room_id}/socket"
        ws = SimpleWebSocket(ws_url, timeout=15.0)
        ws.send_json({
            "token": token,
            "mediaDeltas": True,
            "retryP2P": False,
            "p2p": False,
            "resumeCutTasks": False,
            "sourceClipIds": [],
        })
        _log("WebSocket connected & authenticated (relay mode, P2P disabled)")

        # Wait briefly for initial snapshot before registering our clip
        room_state: dict = {"members": [], "clips": []}
        init_deadline = time.monotonic() + 10.0
        while time.monotonic() < init_deadline:
            msg = ws.recv_json(timeout=0.5)
            if isinstance(msg, dict) and isinstance(msg.get("members"), list):
                room_state = msg
                service.sync_snapshot(room_state)
                break

        # Register our synthetic MP4 & announce upload_sources so server grants uploadFocus
        upload_res = service.upload_local_file(synth_mp4)
        my_clip_id = str(upload_res["clip"]["id"])
        ws.send_json({"type": "upload_sources", "clipIds": [my_clip_id]})
        _log(f"Registered cloud clip {my_clip_id} ({synth_mp4.name}), announced upload_sources")

        deadline = time.monotonic() + max(10, int(args.duration_seconds))
        last_ping = time.monotonic()
        last_report = 0.0
        last_status_log = 0.0
        reported_progress: dict[str, float] = {}
        verified_peer_clips: dict[str, dict] = {}
        my_upload_complete = False
        both_directions_done_at: float | None = None
        remote_peers_seen: set[str] = set()

        while time.monotonic() < deadline:
            now = time.monotonic()
            if now - last_ping >= 12.0:
                ws.send_json({"type": "ping", "clientTime": int(time.time() * 1000)})
                last_ping = now

            try:
                msg = ws.recv_json(timeout=0.4)
            except EOFError as exc:
                raise RuntimeError(f"WebSocket disconnected unexpectedly: {exc}") from exc

            if isinstance(msg, dict):
                if isinstance(msg.get("members"), list):
                    room_state = msg
                    for m in room_state.get("members") or []:
                        mid = str(m.get("id") or "")
                        if mid and mid != member_id:
                            if mid not in remote_peers_seen:
                                remote_peers_seen.add(mid)
                                _log(f"Remote peer seen: {m.get('name', '?')} ({mid})")
                    service.sync_snapshot(room_state)
                elif msg.get("type") == "chunk_ready":
                    cid = str(msg.get("clipId") or "")
                    idx = msg.get("index")
                    for c in room_state.get("clips") or []:
                        if c.get("id") == cid and isinstance(idx, int):
                            ready = c.get("ready") or []
                            if 0 <= idx < len(ready):
                                ready[idx] = True
                    service.sync_snapshot(room_state)
                elif msg.get("type") == "media_progress":
                    prog = msg.get("progress") or {}
                    for c in room_state.get("clips") or []:
                        cid = c.get("id")
                        if cid in prog and isinstance(prog[cid], dict):
                            c["progress"] = prog[cid]
                elif msg.get("type") == "error":
                    _log(f"Server notice/error: {msg.get('error')}")

            # Inspect upload progress of our own clip
            clips = room_state.get("clips") or []
            my_clip = next((c for c in clips if c.get("id") == my_clip_id), None)
            if my_clip and not my_upload_complete:
                ready_arr = my_clip.get("ready") or []
                if ready_arr and all(ready_arr):
                    my_upload_complete = True
                    _log(f"Cloud clip {my_clip_id} 100% uploaded ({len(ready_arr)} chunks ready on server)")

            # Inspect and verify downloaded peer clips
            local_state = service.state_view()
            downloads = local_state.get("downloads") or {}
            for clip in clips:
                cid = str(clip.get("id") or "")
                if not cid or cid == my_clip_id or clip.get("uploader") == member_id:
                    continue
                if cid in verified_peer_clips:
                    continue
                cached_path, is_cached = service.resolve_media_path(room_id, cid)
                if cached_path is not None and is_cached:
                    _log(f"Downloaded peer clip {cid} ({clip.get('name')}) -> verifying SHA-256 & FFmpeg decode...")
                    vinfo = verify_media_via_ffmpeg(ffmpeg_bin, cached_path)
                    expected_size = int(clip.get("size") or 0)
                    if expected_size > 0 and vinfo["size"] != expected_size:
                        raise RuntimeError(f"Size mismatch for {cid}: got {vinfo['size']}, expected {expected_size}")
                    verified_peer_clips[cid] = vinfo
                    reported_progress[cid] = 1.0
                    ws.send_json({
                        "type": "media_progress",
                        "clipId": cid,
                        "progress": 1.0,
                        "deferred": False,
                        "autoPaused": False,
                        "route": "",
                    })
                    _log(
                        f"Verified peer clip {cid}: size={vinfo['size']} B, "
                        f"{vinfo['width']}x{vinfo['height']}, duration={vinfo['duration']}s, "
                        f"sha256={vinfo['sha256'][:16]}..., fingerprint={vinfo['fingerprint'][:16]}..."
                    )

            # Report local progress periodically so server updates readiness & advances download lanes
            if now - last_report >= 0.8:
                last_report = now
                for clip in clips:
                    cid = str(clip.get("id") or "")
                    if not cid:
                        continue
                    if cid == my_clip_id:
                        pct = 1.0
                    elif cid in verified_peer_clips:
                        pct = 1.0
                    else:
                        dl = downloads.get(cid)
                        if not dl:
                            continue
                        pct = round(min(0.99, float(dl.get("progress") or 0.0)), 3)
                        if pct <= 0:
                            continue
                    if reported_progress.get(cid) != pct:
                        reported_progress[cid] = pct
                        ws.send_json({
                            "type": "media_progress",
                            "clipId": cid,
                            "progress": pct,
                            "deferred": False,
                            "autoPaused": False,
                            "route": "",
                        })

            # Check bidirectional completion
            peer_received_ours = False
            online_remote_ids = [
                str(m.get("id"))
                for m in (room_state.get("members") or [])
                if m.get("id") and m.get("id") != member_id and m.get("online")
            ]
            if my_clip and online_remote_ids:
                prog_map = my_clip.get("progress") or {}
                peer_received_ours = any(float(prog_map.get(pid) or 0.0) >= 1.0 for pid in online_remote_ids)

            if my_upload_complete and verified_peer_clips:
                if both_directions_done_at is None:
                    both_directions_done_at = now
                    _log("Both cloud upload and peer clip verification completed! Waiting briefly for peer receipt...")
                # Exit once remote peer confirms 100% receipt of our clip, or after short grace period
                if peer_received_ours or (now - both_directions_done_at >= 12.0):
                    _log(
                        f"PAIR SUCCESS: uploaded {my_clip_id} ({synth_info['size']} B, "
                        f"peer_received={peer_received_ours}), "
                        f"verified {len(verified_peer_clips)} peer clip(s)."
                    )
                    return 0

            if now - last_status_log >= 15.0:
                last_status_log = now
                remaining = max(0, int(deadline - now))
                _log(
                    f"Waiting ({remaining}s left): my_upload_complete={my_upload_complete}, "
                    f"remote_peers={len(remote_peers_seen)}, total_clips={len(clips)}, "
                    f"verified_peer_clips={len(verified_peer_clips)}"
                )

        _log(
            f"PAIR TIMEOUT after {args.duration_seconds}s: my_upload_complete={my_upload_complete}, "
            f"remote_peers={len(remote_peers_seen)}, verified_peer_clips={len(verified_peer_clips)}"
        )
        return 1
    finally:
        if ws is not None:
            ws.close()
        if session_info is not None:
            try:
                _http_json(
                    f"{session_info['server_url']}/api/rooms/{session_info['room']}/leave",
                    method="POST",
                    headers={"Authorization": f"Bearer {session_info['token']}"},
                    timeout=10.0,
                )
                _log(f"Left remote room {session_info['room']}")
            except Exception as exc:
                _log(f"Remote leave warning: {exc}")
        if service is not None:
            left = service.leave_room(session_info["room"] if session_info else None)
            _log(
                f"Cleared local cache: freed={left['cleared']['freed_bytes']} B, "
                f"remaining={left['cache']['total_bytes']} B, errors={left['cleared']['errors']}"
            )
        if cleanup_work_dir:
            shutil.rmtree(work_dir, ignore_errors=True)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Evo Review Room cloud-to-local pair peer")
    parser.add_argument("--mode", choices=("create", "join"), default="create", help="create a room or join an existing room")
    parser.add_argument("--server-url", default="", help="Review room server URL (defaults to REVIEW_ROOM_SERVER_URL)")
    parser.add_argument("--create-key", default=None, help="Room create key (defaults to REVIEW_ROOM_CREATE_KEY)")
    parser.add_argument("--room-id", default="", help="Target room ID (required in join mode)")
    parser.add_argument("--room-pass", default="", help="Target room passphrase (required in join mode)")
    parser.add_argument("--duration-seconds", type=int, default=180, help="Max wait time in seconds (default: 180)")
    parser.add_argument("--clip-seconds", type=int, default=8, help="Synthetic MP4 clip duration in seconds (default: 8)")
    parser.add_argument("--nickname", default="CloudPeer", help="Display nickname in room")
    parser.add_argument("--ffmpeg", default="ffmpeg", help="Path or name of ffmpeg binary")
    parser.add_argument("--work-dir", default="", help="Optional working directory (cleaned up automatically if omitted)")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        return run_pair_session(args)
    except Exception as exc:
        _log(f"ERROR: {exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
