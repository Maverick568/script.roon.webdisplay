# -*- coding: utf-8 -*-
"""Zero-dependency RFC 6455 WebSocket client tailored for Roon MOO/1 binary transport."""

import base64
import hashlib
import os
import socket
import struct
import threading
import time

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

OPCODE_CONT = 0x0
OPCODE_TEXT = 0x1
OPCODE_BINARY = 0x2
OPCODE_CLOSE = 0x8
OPCODE_PING = 0x9
OPCODE_PONG = 0xA


class WebSocketError(Exception):
    """Raised on WebSocket handshake or protocol errors."""


def _mask_bytes(data, mask_key):
    """Apply RFC 6455 4-byte XOR mask cleanly and quickly."""
    if not data:
        return b""
    out = bytearray(data)
    m0, m1, m2, m3 = mask_key[0], mask_key[1], mask_key[2], mask_key[3]
    n = len(out)
    # Fast 4-byte stride slicing using Python C-level loops via slice stepping
    out[0:n:4] = bytes(b ^ m0 for b in out[0:n:4])
    if n > 1:
        out[1:n:4] = bytes(b ^ m1 for b in out[1:n:4])
    if n > 2:
        out[2:n:4] = bytes(b ^ m2 for b in out[2:n:4])
    if n > 3:
        out[3:n:4] = bytes(b ^ m3 for b in out[3:n:4])
    return bytes(out)


def encode_client_frame(opcode, payload=b"", fin=True):
    """Encode a masked RFC 6455 client-to-server WebSocket frame."""
    if isinstance(payload, str):
        payload = payload.encode("utf-8")
    elif not isinstance(payload, (bytes, bytearray)):
        payload = bytes(payload)

    b0 = (0x80 if fin else 0x00) | (opcode & 0x0F)
    length = len(payload)
    header = bytearray([b0])
    if length < 126:
        header.append(0x80 | length)
    elif length <= 0xFFFF:
        header.append(0x80 | 126)
        header.extend(struct.pack("!H", length))
    else:
        header.append(0x80 | 127)
        header.extend(struct.pack("!Q", length))

    mask_key = os.urandom(4)
    header.extend(mask_key)
    masked = _mask_bytes(payload, mask_key)
    return bytes(header) + masked


class WebSocketClient:
    """Thread-safe RFC 6455 WebSocket client with Ping/Pong keepalive."""

    def __init__(
        self,
        host,
        port,
        path="/api",
        on_open=None,
        on_message=None,
        on_close=None,
        on_error=None,
        connect_timeout=8.0,
        ping_interval=10.0,
        pong_timeout=25.0,
    ):
        self.host = host
        self.port = int(port)
        self.path = path
        self.on_open = on_open
        self.on_message = on_message
        self.on_close = on_close
        self.on_error = on_error
        self.connect_timeout = connect_timeout
        self.ping_interval = ping_interval
        self.pong_timeout = pong_timeout

        self._sock = None
        self._send_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._closed_notified = False
        self._close_lock = threading.Lock()
        self._rx_buf = bytearray()
        self._last_activity = time.monotonic()
        self._recv_thread = None
        self._ping_thread = None

    @property
    def is_connected(self):
        return self._sock is not None and not self._stop_event.is_set()

    def connect(self):
        """Perform TCP connect + HTTP/1.1 WebSocket Upgrade handshake and start reader loops."""
        sock = socket.create_connection((self.host, self.port), timeout=self.connect_timeout)
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self._sock = sock

        ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
        expected_accept = base64.b64encode(
            hashlib.sha1((ws_key + WS_GUID).encode("ascii")).digest()
        ).decode("ascii")

        host_header = f"{self.host}:{self.port}"
        request = (
            f"GET {self.path} HTTP/1.1\r\n"
            f"Host: {host_header}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {ws_key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n"
            f"Origin: http://{host_header}\r\n"
            f"\r\n"
        ).encode("ascii")

        sock.sendall(request)

        # Read HTTP response headers cleanly, keeping any trailing WebSocket bytes in _rx_buf
        header_buf = bytearray()
        while b"\r\n\r\n" not in header_buf:
            chunk = sock.recv(4096)
            if not chunk:
                raise WebSocketError("Connection closed during WebSocket handshake")
            header_buf.extend(chunk)
            if len(header_buf) > 32768:
                raise WebSocketError("HTTP handshake response headers too large")

        sep_idx = header_buf.index(b"\r\n\r\n")
        raw_headers = bytes(header_buf[:sep_idx]).decode("iso-8859-1", errors="replace")
        trailing = header_buf[sep_idx + 4 :]
        if trailing:
            self._rx_buf.extend(trailing)

        lines = raw_headers.split("\r\n")
        if not lines or " 101 " not in lines[0]:
            raise WebSocketError(f"Unexpected WebSocket handshake status: {lines[0] if lines else 'empty'}")

        headers = {}
        for line in lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                headers[k.strip().lower()] = v.strip()

        if headers.get("sec-websocket-accept") != expected_accept:
            raise WebSocketError("Invalid Sec-WebSocket-Accept response header")

        sock.settimeout(1.0)
        self._last_activity = time.monotonic()

        if self.on_open:
            self.on_open()

        self._recv_thread = threading.Thread(target=self._recv_loop, name="RoonWS-Recv", daemon=True)
        self._recv_thread.start()

        if self.ping_interval and self.ping_interval > 0:
            self._ping_thread = threading.Thread(target=self._ping_loop, name="RoonWS-Ping", daemon=True)
            self._ping_thread.start()

    def send_binary(self, data):
        self._send_frame(OPCODE_BINARY, data)

    def send_text(self, text):
        self._send_frame(OPCODE_TEXT, text.encode("utf-8") if isinstance(text, str) else text)

    def send_ping(self, payload=b""):
        self._send_frame(OPCODE_PING, payload)

    def send_pong(self, payload=b""):
        self._send_frame(OPCODE_PONG, payload)

    def _send_frame(self, opcode, payload):
        frame = encode_client_frame(opcode, payload, fin=True)
        with self._send_lock:
            sock = self._sock
            if sock is None or self._stop_event.is_set():
                return
            try:
                sock.sendall(frame)
            except OSError as exc:
                self._notify_error(exc)
                self.close()

    def close(self, code=1000):
        """Close the WebSocket connection cleanly and stop background threads."""
        already_stopping = self._stop_event.is_set()
        self._stop_event.set()
        sock = self._sock
        if sock is not None and not already_stopping:
            try:
                payload = struct.pack("!H", code)
                frame = encode_client_frame(OPCODE_CLOSE, payload, fin=True)
                with self._send_lock:
                    sock.sendall(frame)
            except OSError:
                pass
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass
            self._sock = None
        self._notify_close()

    def _notify_close(self):
        with self._close_lock:
            if self._closed_notified:
                return
            self._closed_notified = True
        if self.on_close:
            try:
                self.on_close()
            except Exception:
                pass

    def _notify_error(self, exc):
        if self.on_error and not self._stop_event.is_set():
            try:
                self.on_error(exc)
            except Exception:
                pass

    def _read_exact(self, n):
        """Read exactly n bytes from internal buffer + socket, returning None on EOF/stop."""
        while len(self._rx_buf) < n:
            if self._stop_event.is_set():
                return None
            sock = self._sock
            if sock is None:
                return None
            try:
                chunk = sock.recv(max(4096, n - len(self._rx_buf)))
            except socket.timeout:
                continue
            except OSError:
                return None
            if not chunk:
                return None
            self._last_activity = time.monotonic()
            self._rx_buf.extend(chunk)
        result = bytes(self._rx_buf[:n])
        del self._rx_buf[:n]
        return result

    def _read_frame(self):
        """Read one WebSocket frame; returns (fin, opcode, payload) or None on EOF."""
        head = self._read_exact(2)
        if head is None:
            return None
        b0, b1 = head[0], head[1]
        fin = bool(b0 & 0x80)
        opcode = b0 & 0x0F
        masked = bool(b1 & 0x80)
        length = b1 & 0x7F

        if length == 126:
            ext = self._read_exact(2)
            if ext is None:
                return None
            length = struct.unpack("!H", ext)[0]
        elif length == 127:
            ext = self._read_exact(8)
            if ext is None:
                return None
            length = struct.unpack("!Q", ext)[0]

        mask_key = None
        if masked:
            mask_key = self._read_exact(4)
            if mask_key is None:
                return None

        payload = self._read_exact(length) if length > 0 else b""
        if payload is None:
            return None

        if mask_key is not None:
            payload = _mask_bytes(payload, mask_key)

        return fin, opcode, payload

    def _recv_loop(self):
        frag_opcode = None
        frag_chunks = []

        try:
            while not self._stop_event.is_set():
                frame = self._read_frame()
                if frame is None:
                    break
                fin, opcode, payload = frame

                if opcode == OPCODE_PING:
                    self.send_pong(payload)
                    continue
                if opcode == OPCODE_PONG:
                    self._last_activity = time.monotonic()
                    continue
                if opcode == OPCODE_CLOSE:
                    break

                if opcode in (OPCODE_BINARY, OPCODE_TEXT):
                    if fin:
                        self._dispatch_message(opcode, payload)
                    else:
                        frag_opcode = opcode
                        frag_chunks = [payload]
                elif opcode == OPCODE_CONT:
                    if frag_opcode is None:
                        continue
                    frag_chunks.append(payload)
                    if fin:
                        full_payload = b"".join(frag_chunks)
                        op = frag_opcode
                        frag_opcode = None
                        frag_chunks = []
                        self._dispatch_message(op, full_payload)
        except Exception as exc:
            self._notify_error(exc)
        finally:
            self.close()

    def _dispatch_message(self, opcode, payload):
        if self.on_message:
            try:
                self.on_message(payload)
            except Exception as exc:
                self._notify_error(exc)

    def _ping_loop(self):
        while not self._stop_event.wait(self.ping_interval):
            if self._stop_event.is_set():
                break
            if (time.monotonic() - self._last_activity) > self.pong_timeout:
                self._notify_error(WebSocketError("WebSocket heartbeat timeout"))
                self.close(code=1001)
                break
            self.send_ping(b"roon")
