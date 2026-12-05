# -*- coding: utf-8 -*-
"""Roon SOOD (Service Organization and Object Discovery) UDP protocol implementation."""

from dataclasses import dataclass
import socket
import struct
import time
import urllib.parse
import uuid

SOOD_PORT = 9003
SOOD_MULTICAST_IP = "239.255.90.90"
ROON_SERVICE_ID = "00720724-5143-4a9b-abac-0e50cba674bb"


@dataclass(frozen=True)
class DiscoveredCore:
    """Represents a Roon Core found on the local network."""

    host: str
    port: int
    unique_id: str
    name: str = "Roon Core"
    display_version: str = ""


def encode_sood_message(msg_type, props):
    """Encode a SOOD v2 binary datagram (msg_type is 'Q' for query or 'R' for response)."""
    if len(msg_type) != 1:
        raise ValueError("SOOD msg_type must be a 1-character string")
    buf = bytearray(b"SOOD\x02")
    buf.extend(msg_type.encode("ascii"))
    for key, val in props.items():
        key_bytes = str(key).encode("utf-8")
        if not key_bytes or len(key_bytes) > 255:
            raise ValueError("Invalid SOOD property key length")
        buf.append(len(key_bytes))
        buf.extend(key_bytes)
        if val is None:
            buf.extend(b"\xff\xff")
        else:
            val_bytes = str(val).encode("utf-8")
            if len(val_bytes) >= 0xFFFF:
                raise ValueError("SOOD property value too long")
            buf.extend(struct.pack(">H", len(val_bytes)))
            buf.extend(val_bytes)
    return bytes(buf)


def decode_sood_message(data, sender_addr=None):
    """Decode a SOOD v2 binary datagram into a dictionary, or None if invalid."""
    if not data or len(data) < 6:
        return None
    if data[:4] != b"SOOD" or data[4] != 2:
        return None
    try:
        msg_type = data[5:6].decode("ascii")
    except UnicodeDecodeError:
        return None

    pos = 6
    length = len(data)
    props = {}
    while pos < length:
        key_len = data[pos]
        pos += 1
        if key_len == 0 or pos + key_len + 2 > length:
            return None
        try:
            key = data[pos : pos + key_len].decode("utf-8")
        except UnicodeDecodeError:
            return None
        pos += key_len

        val_len = (data[pos] << 8) | data[pos + 1]
        pos += 2
        if val_len == 0xFFFF:
            val = None
        elif val_len == 0:
            val = ""
        else:
            if pos + val_len > length:
                return None
            try:
                val = data[pos : pos + val_len].decode("utf-8")
            except UnicodeDecodeError:
                return None
            pos += val_len
        props[key] = val

    from_ip = sender_addr[0] if sender_addr else ""
    from_port = sender_addr[1] if sender_addr else 0
    if "_replyaddr" in props and props["_replyaddr"]:
        from_ip = props.pop("_replyaddr")
    if "_replyport" in props and props["_replyport"]:
        try:
            from_port = int(props.pop("_replyport"))
        except ValueError:
            pass

    return {
        "type": msg_type,
        "from_ip": from_ip,
        "from_port": from_port,
        "props": props,
    }


def parse_core_endpoint(raw_host, default_port=9330):
    """Parse an IP, host:port, or full Roon Web Display URL into (host, port).

    Examples:
        '192.168.1.10' -> ('192.168.1.10', 9330)
        '192.168.1.10:9332' -> ('192.168.1.10', 9332)
        'http://192.168.1.10:9330/display/' -> ('192.168.1.10', 9330)
        'ws://192.168.1.10:9330/api' -> ('192.168.1.10', 9330)
    """
    if not raw_host:
        return None, default_port
    text = raw_host.strip()
    if not text:
        return None, default_port

    if "://" in text:
        parsed = urllib.parse.urlparse(text)
        host = parsed.hostname
        port = parsed.port or default_port
        return (host, int(port)) if host else (None, default_port)

    # Strip any path portion if user typed 192.168.1.10:9330/display/
    if "/" in text:
        text = text.split("/", 1)[0]

    # IPv6 bracket notation [::1]:9330
    if text.startswith("["):
        end = text.find("]")
        if end != -1:
            host = text[1:end]
            rest = text[end + 1 :]
            if rest.startswith(":") and rest[1:].isdigit():
                return host, int(rest[1:])
            return host, int(default_port)

    if ":" in text:
        host_part, port_part = text.rsplit(":", 1)
        if port_part.isdigit():
            return host_part.strip(), int(port_part)

    return text, int(default_port)


def discover_cores(timeout=3.5, stop_event=None, port=SOOD_PORT, multicast_ip=SOOD_MULTICAST_IP):
    """Broadcast a SOOD query and collect Roon Core responses within timeout seconds."""
    tid = str(uuid.uuid4())
    query_packet = encode_sood_message(
        "Q",
        {
            "query_service_id": ROON_SERVICE_ID,
            "_tid": tid,
        },
    )

    found = {}
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    try:
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        except OSError:
            pass
        try:
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 32)
        except OSError:
            pass
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        except OSError:
            pass

        sock.bind(("", 0))
        sock.settimeout(0.35)

        def _send_probes():
            for target in ((multicast_ip, port), ("255.255.255.255", port)):
                try:
                    sock.sendto(query_packet, target)
                except OSError:
                    pass

        _send_probes()
        deadline = time.monotonic() + timeout
        second_probe_sent = False

        while time.monotonic() < deadline:
            if stop_event is not None and stop_event.is_set():
                break
            if not second_probe_sent and (deadline - time.monotonic()) < (timeout * 0.6):
                _send_probes()
                second_probe_sent = True
            try:
                data, sender = sock.recvfrom(4096)
            except socket.timeout:
                continue
            except OSError:
                break

            msg = decode_sood_message(data, sender)
            if not msg or msg["type"] != "R":
                continue
            props = msg["props"]
            if props.get("service_id") != ROON_SERVICE_ID:
                continue
            unique_id = props.get("unique_id")
            http_port = props.get("http_port")
            if not unique_id or not http_port:
                continue
            try:
                port_int = int(http_port)
            except ValueError:
                continue

            found[unique_id] = DiscoveredCore(
                host=msg["from_ip"],
                port=port_int,
                unique_id=unique_id,
                name=props.get("name") or "Roon Core",
                display_version=props.get("display_version") or "",
            )
    finally:
        try:
            sock.close()
        except OSError:
            pass

    return list(found.values())
