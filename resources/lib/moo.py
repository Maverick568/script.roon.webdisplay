# -*- coding: utf-8 -*-
"""Roon MOO/1 RPC framing protocol over WebSockets."""

from dataclasses import dataclass, field
import json
import threading


@dataclass
class MooPacket:
    """Parsed MOO/1 protocol message."""

    verb: str
    name: str
    request_id: str
    service: str = ""
    headers: dict = field(default_factory=dict)
    content_type: str = ""
    content_length: int = 0
    body: object = None


def build_moo_message(verb, target, request_id, body=None, content_type="application/json"):
    """Serialize a MOO/1 message (REQUEST, CONTINUE, or COMPLETE) to bytes."""
    body_bytes = None
    if body is not None:
        if isinstance(body, (bytes, bytearray)):
            body_bytes = bytes(body)
        else:
            body_bytes = json.dumps(body, separators=(",", ":")).encode("utf-8")
            content_type = content_type or "application/json"

    lines = [
        f"MOO/1 {verb} {target}",
        f"Request-Id: {request_id}",
    ]
    if body_bytes is not None:
        lines.append(f"Content-Length: {len(body_bytes)}")
        lines.append(f"Content-Type: {content_type}")

    header_bytes = ("\n".join(lines) + "\n\n").encode("utf-8")
    if body_bytes is not None:
        return header_bytes + body_bytes
    return header_bytes


def parse_moo_message(data):
    """Parse a raw MOO/1 frame payload into a MooPacket, or None if malformed."""
    if not data:
        return None
    if isinstance(data, str):
        data = data.encode("utf-8")

    # Locate blank line separating headers from body (\n\n or \r\n\r\n)
    sep_idx = data.find(b"\n\n")
    sep_len = 2
    crlf_idx = data.find(b"\r\n\r\n")
    if crlf_idx != -1 and (sep_idx == -1 or crlf_idx < sep_idx):
        sep_idx = crlf_idx
        sep_len = 4
    if sep_idx == -1:
        return None

    header_text = data[:sep_idx].decode("utf-8", errors="replace")
    body_raw = data[sep_idx + sep_len :]
    lines = [line.rstrip("\r") for line in header_text.split("\n")]
    if not lines:
        return None

    first = lines[0]
    if not first.startswith("MOO/"):
        return None
    parts = first.split(" ", 2)
    if len(parts) < 3:
        return None
    verb = parts[1]
    target = parts[2]

    service = ""
    name = target
    if verb == "REQUEST":
        if "/" not in target:
            return None
        service, name = target.split("/", 1)

    headers = {}
    request_id = None
    content_type = ""
    content_length = 0

    for line in lines[1:]:
        if ":" not in line:
            continue
        k, v = line.split(":", 1)
        k = k.strip()
        v = v.strip()
        if k == "Request-Id":
            request_id = v
        elif k == "Content-Type":
            content_type = v
        elif k == "Content-Length":
            try:
                content_length = int(v)
            except ValueError:
                return None
        else:
            headers[k] = v

    if request_id is None:
        return None

    body = None
    if content_length > 0:
        payload = body_raw[:content_length]
        if content_type == "application/json":
            try:
                body = json.loads(payload.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                return None
        else:
            body = payload

    return MooPacket(
        verb=verb,
        name=name,
        request_id=request_id,
        service=service,
        headers=headers,
        content_type=content_type,
        content_length=content_length,
        body=body,
    )


class IncomingMooRequest:
    """Wrapper passed to local service handlers for responding to Core requests."""

    def __init__(self, moo, packet):
        self.moo = moo
        self.packet = packet
        self.request_id = packet.request_id
        self.service = packet.service
        self.name = packet.name
        self.body = packet.body or {}

    def send_continue(self, name, body=None, content_type="application/json"):
        raw = build_moo_message("CONTINUE", name, self.request_id, body, content_type)
        self.moo.send_raw(raw)

    def send_complete(self, name, body=None, content_type="application/json"):
        raw = build_moo_message("COMPLETE", name, self.request_id, body, content_type)
        self.moo.send_raw(raw)


class MooSession:
    """Manages MOO/1 request/response multiplexing over a WebSocketClient."""

    def __init__(self, ws_client, on_request=None):
        self.ws = ws_client
        self.on_request = on_request
        self._lock = threading.Lock()
        self._req_id = 0
        self._sub_key = 0
        self._pending = {}

    def send_raw(self, raw_bytes):
        self.ws.send_binary(raw_bytes)

    def send_request(self, target, body=None, callback=None, content_type="application/json"):
        """Send a MOO/1 REQUEST and register an optional response callback(packet)."""
        with self._lock:
            req_id = str(self._req_id)
            self._req_id += 1
            if callback is not None:
                self._pending[req_id] = callback

        raw = build_moo_message("REQUEST", target, req_id, body, content_type)
        self.ws.send_binary(raw)
        return req_id

    def subscribe(self, service, req_name, callback, args=None):
        """Send a MOO/1 subscribe_<req_name> request and return its subscription_key."""
        with self._lock:
            sub_key = str(self._sub_key)
            self._sub_key += 1

        payload = dict(args) if args else {}
        payload["subscription_key"] = sub_key
        self.send_request(f"{service}/subscribe_{req_name}", payload, callback=callback)
        return sub_key

    def handle_raw_message(self, raw_bytes):
        """Process one WebSocket payload from the Roon Core."""
        packet = parse_moo_message(raw_bytes)
        if packet is None:
            return

        if packet.verb == "REQUEST":
            req = IncomingMooRequest(self, packet)
            if self.on_request:
                self.on_request(req)
            else:
                req.send_complete("InvalidRequest", {"error": "no request handler"})
            return

        if packet.verb in ("CONTINUE", "COMPLETE"):
            with self._lock:
                cb = self._pending.get(packet.request_id)
                if packet.verb == "COMPLETE":
                    self._pending.pop(packet.request_id, None)
            if cb:
                cb(packet)

    def clear_pending(self):
        """Notify pending callbacks of disconnect (None packet) and clear table."""
        with self._lock:
            callbacks = list(self._pending.values())
            self._pending.clear()
        for cb in callbacks:
            try:
                cb(None)
            except Exception:
                pass
