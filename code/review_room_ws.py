"""复盘房面板本地 RFC6455 WebSocket 回环桥接器（纯标准库，规避浏览器跨域 Origin 限制）。"""

from __future__ import annotations

import base64
import hashlib
import secrets
import socket
import socketserver
import ssl
import struct
import threading
import time
import urllib.parse

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
MAX_FRAME_PAYLOAD = 16 * 1024 * 1024
MAX_HTTP_HEADER_BYTES = 64 * 1024


def _xor_mask(data: bytes, mask: bytes) -> bytes:
    if not data:
        return b""
    n = len(data)
    full = (mask * ((n // 4) + 1))[:n]
    return (int.from_bytes(data, "little") ^ int.from_bytes(full, "little")).to_bytes(n, "little")


class _SockReader:
    """带预读缓冲的套接字读取器，防止 HTTP 升级包与首帧数据粘连丢失。"""

    def __init__(self, sock: socket.socket):
        self._sock = sock
        self._buf = bytearray()

    def read_until(self, marker: bytes, max_bytes: int = MAX_HTTP_HEADER_BYTES) -> bytes:
        while True:
            idx = self._buf.find(marker)
            if idx != -1:
                end = idx + len(marker)
                out = bytes(self._buf[:end])
                del self._buf[:end]
                return out
            if len(self._buf) >= max_bytes:
                raise ValueError("HTTP 请求头过大")
            chunk = self._sock.recv(4096)
            if not chunk:
                raise EOFError("连接在完整响应头到达前关闭")
            self._buf.extend(chunk)

    def read_exact(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self._sock.recv(max(4096, n - len(self._buf)))
            if not chunk:
                raise EOFError("连接提前结束")
            self._buf.extend(chunk)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out


def _read_ws_frame(reader: _SockReader, max_payload: int = MAX_FRAME_PAYLOAD) -> tuple[bool, int, bytes]:
    b1, b2 = reader.read_exact(2)
    fin = bool(b1 & 0x80)
    opcode = b1 & 0x0F
    masked = bool(b2 & 0x80)
    length = b2 & 0x7F
    if length == 126:
        length = struct.unpack("!H", reader.read_exact(2))[0]
    elif length == 127:
        length = struct.unpack("!Q", reader.read_exact(8))[0]
    if length > max_payload:
        raise ValueError(f"WebSocket 帧超出上限: {length}")
    mask_key = reader.read_exact(4) if masked else b""
    payload = reader.read_exact(length) if length > 0 else b""
    if masked and payload:
        payload = _xor_mask(payload, mask_key)
    return fin, opcode, payload


def _encode_ws_frame(fin: bool, opcode: int, payload: bytes, *, mask: bool) -> bytes:
    b1 = (0x80 if fin else 0x00) | (opcode & 0x0F)
    length = len(payload)
    mask_bit = 0x80 if mask else 0x00
    if length < 126:
        header = struct.pack("!BB", b1, mask_bit | length)
    elif length <= 0xFFFF:
        header = struct.pack("!BBH", b1, mask_bit | 126, length)
    else:
        header = struct.pack("!BBQ", b1, mask_bit | 127, length)
    if mask:
        mask_key = secrets.token_bytes(4)
        body = _xor_mask(payload, mask_key) if payload else b""
        return header + mask_key + body
    return header + payload


def _parse_http_headers(raw_head: bytes) -> tuple[str, dict[str, str]]:
    text = raw_head.decode("iso-8859-1")
    lines = text.split("\r\n")
    request_line = lines[0] if lines else ""
    headers: dict[str, str] = {}
    for line in lines[1:]:
        if not line or ":" not in line:
            continue
        k, v = line.split(":", 1)
        headers[k.strip().lower()] = v.strip()
    return request_line, headers


def _ws_accept_value(key: str) -> str:
    digest = hashlib.sha1((key + WS_GUID).encode("ascii")).digest()
    return base64.b64encode(digest).decode("ascii")


def _send_http_error(sock: socket.socket, status: int, reason: str) -> None:
    resp = (
        f"HTTP/1.1 {status} {reason}\r\n"
        "Content-Length: 0\r\n"
        "Connection: close\r\n\r\n"
    ).encode("ascii")
    try:
        sock.sendall(resp)
    except OSError:
        pass


def _close_sock(sock: socket.socket | None) -> None:
    if sock is None:
        return
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    try:
        sock.close()
    except OSError:
        pass


class _LoopbackTcpServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    daemon_threads = True
    allow_reuse_address = True


class ReviewRoomWsBridge:
    """本地 RFC6455 WebSocket 桥接服务：仅监听 127.0.0.1，用一次性票据转发到远端房间 WS。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._tickets: dict[str, tuple[str, str, float]] = {}
        bridge = self

        class Handler(socketserver.BaseRequestHandler):
            def handle(self):
                bridge._handle_connection(self.request, self.client_address)

        self._server = _LoopbackTcpServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            name="rr-ws-bridge",
            daemon=True,
        )
        self._thread.start()

    @property
    def port(self) -> int:
        return int(self._server.server_address[1])

    def issue_ticket(self, server_url: str, room_id: str, ttl_seconds: float = 30.0) -> str:
        now = time.monotonic()
        ticket = secrets.token_urlsafe(24)
        expires_at = now + max(1.0, float(ttl_seconds))
        with self._lock:
            expired = [k for k, (_, _, exp) in self._tickets.items() if exp < now]
            for k in expired:
                self._tickets.pop(k, None)
            self._tickets[ticket] = (str(server_url), str(room_id), expires_at)
        return ticket

    def _consume_ticket(self, ticket: str) -> tuple[str, str] | None:
        now = time.monotonic()
        with self._lock:
            item = self._tickets.pop(ticket, None)
        if not item:
            return None
        server_url, room_id, expires_at = item
        if now > expires_at:
            return None
        return server_url, room_id

    def close(self) -> None:
        try:
            self._server.shutdown()
        finally:
            self._server.server_close()

    def _connect_upstream(self, server_url: str, room_id: str) -> tuple[socket.socket, _SockReader] | None:
        parsed = urllib.parse.urlsplit(server_url)
        scheme = (parsed.scheme or "").lower()
        if scheme not in ("http", "https", "ws", "wss") or not parsed.hostname:
            return None
        use_tls = scheme in ("https", "wss")
        host = parsed.hostname
        port = parsed.port or (443 if use_tls else 80)
        base_path = parsed.path.rstrip("/")
        room_seg = urllib.parse.quote(room_id, safe="")
        ws_path = f"{base_path}/api/rooms/{room_seg}/socket"

        host_hdr = f"[{host}]" if ":" in host else host
        if (use_tls and port != 443) or (not use_tls and port != 80):
            host_hdr = f"{host_hdr}:{port}"

        raw_sock = socket.create_connection((host, port), timeout=15.0)
        upstream_sock: socket.socket = raw_sock
        try:
            if use_tls:
                ctx = ssl.create_default_context()
                upstream_sock = ctx.wrap_socket(raw_sock, server_hostname=host)
            ws_key = base64.b64encode(secrets.token_bytes(16)).decode("ascii")
            req = (
                f"GET {ws_path} HTTP/1.1\r\n"
                f"Host: {host_hdr}\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {ws_key}\r\n"
                "Sec-WebSocket-Version: 13\r\n"
                "\r\n"
            ).encode("ascii")
            upstream_sock.sendall(req)

            reader = _SockReader(upstream_sock)
            resp_head = reader.read_until(b"\r\n\r\n")
            status_line, resp_headers = _parse_http_headers(resp_head)
            parts = status_line.split(" ", 2)
            if len(parts) < 2 or parts[1] != "101":
                _close_sock(upstream_sock)
                return None
            expected_accept = _ws_accept_value(ws_key)
            if resp_headers.get("sec-websocket-accept", "") != expected_accept:
                _close_sock(upstream_sock)
                return None
            return upstream_sock, reader
        except (OSError, ValueError, EOFError, ssl.SSLError):
            _close_sock(upstream_sock)
            return None

    def _handle_connection(self, client_sock: socket.socket, client_address: tuple) -> None:
        upstream_sock: socket.socket | None = None
        try:
            peer_ip = str(client_address[0] if client_address else "")
            if peer_ip not in ("127.0.0.1", "::1"):
                _send_http_error(client_sock, 403, "Forbidden")
                return

            client_sock.settimeout(15.0)
            client_reader = _SockReader(client_sock)
            try:
                raw_head = client_reader.read_until(b"\r\n\r\n")
            except (OSError, ValueError, EOFError):
                return

            request_line, headers = _parse_http_headers(raw_head)
            req_parts = request_line.split(" ")
            if len(req_parts) < 2 or req_parts[0].upper() != "GET":
                _send_http_error(client_sock, 400, "Bad Request")
                return

            target = urllib.parse.urlsplit(req_parts[1])
            if target.path not in ("/", ""):
                _send_http_error(client_sock, 404, "Not Found")
                return
            query = urllib.parse.parse_qs(target.query)
            ticket = (query.get("ticket") or [""])[0]
            ticket_info = self._consume_ticket(ticket) if ticket else None
            if ticket_info is None:
                _send_http_error(client_sock, 403, "Forbidden")
                return

            client_ws_key = headers.get("sec-websocket-key", "")
            upgrade_hdr = headers.get("upgrade", "").lower()
            if not client_ws_key or upgrade_hdr != "websocket":
                _send_http_error(client_sock, 400, "Bad Request")
                return

            server_url, room_id = ticket_info
            upstream = self._connect_upstream(server_url, room_id)
            if upstream is None:
                _send_http_error(client_sock, 502, "Bad Gateway")
                return
            upstream_sock, upstream_reader = upstream

            client_accept = _ws_accept_value(client_ws_key)
            upgrade_resp = (
                "HTTP/1.1 101 Switching Protocols\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                f"Sec-WebSocket-Accept: {client_accept}\r\n"
                "\r\n"
            ).encode("ascii")
            client_sock.sendall(upgrade_resp)

            client_sock.settimeout(None)
            upstream_sock.settimeout(None)
            for s in (client_sock, upstream_sock):
                try:
                    s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                except OSError:
                    pass

            self._relay_bidirectional(client_sock, client_reader, upstream_sock, upstream_reader)
        except (OSError, ValueError, EOFError):
            pass
        finally:
            _close_sock(upstream_sock)
            _close_sock(client_sock)

    def _relay_bidirectional(
        self,
        client_sock: socket.socket,
        client_reader: _SockReader,
        upstream_sock: socket.socket,
        upstream_reader: _SockReader,
    ) -> None:
        closed = threading.Event()
        half_closed = threading.Event()
        client_send_lock = threading.Lock()
        upstream_send_lock = threading.Lock()

        def close_both() -> None:
            if not closed.is_set():
                closed.set()
            _close_sock(upstream_sock)
            _close_sock(client_sock)

        def pump(src_reader: _SockReader, dst_sock: socket.socket, dst_lock: threading.Lock, *, mask_out: bool) -> None:
            sent_close = False
            try:
                while not closed.is_set():
                    fin, opcode, payload = _read_ws_frame(src_reader)
                    frame = _encode_ws_frame(fin, opcode, payload, mask=mask_out)
                    with dst_lock:
                        dst_sock.sendall(frame)
                    if opcode == 0x8:
                        sent_close = True
                        try:
                            dst_sock.shutdown(socket.SHUT_WR)
                        except OSError:
                            pass
                        break
            except (OSError, ValueError, EOFError):
                pass
            finally:
                if sent_close and not half_closed.is_set():
                    half_closed.set()
                    closed.wait(0.15)
                close_both()

        t_up = threading.Thread(
            target=pump,
            args=(client_reader, upstream_sock, upstream_send_lock),
            kwargs={"mask_out": True},
            name="rr-ws-c2u",
            daemon=True,
        )
        t_down = threading.Thread(
            target=pump,
            args=(upstream_reader, client_sock, client_send_lock),
            kwargs={"mask_out": False},
            name="rr-ws-u2c",
            daemon=True,
        )
        t_up.start()
        t_down.start()
        t_up.join()
        t_down.join()
