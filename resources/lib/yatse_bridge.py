# -*- coding: utf-8 -*-
"""Lightweight Kodi JSON-RPC + EventServer bridge so Yatse/Kore can exit RPi4 GBM Kiosk mode.

When Kodi on Raspberry Pi 4 (moOde audio) temporarily quits in GBM/DRM mode to hand HDMI
over to xinit + Chromium Kiosk, this zero-dependency bridge listens on Kodi's HTTP JSON-RPC
port (default 8080) and EventServer UDP port (default 9777) until either:
  1. Yatse / Kore sends Back, Home, Stop, Close, or GUI.ActivateWindow -> signals exit callback / kills target PID.
  2. Chromium exits on its own -> bridge shuts down cleanly so Kodi can reclaim ports on relaunch.
"""

import argparse
import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import signal
import socket
import threading
import time

EXIT_METHODS = {
    "input.back",
    "input.home",
    "player.stop",
    "gui.activatewindow",
}

EXIT_ACTIONS = {
    "back",
    "previousmenu",
    "close",
    "stop",
    "parentdir",
    "escape",
    "home",
}

UDP_EXIT_TOKENS = (
    b"back",
    b"escape",
    b"stop",
    b"previousmenu",
    b"close",
    b"home",
    b"browser_back",
)


def handle_jsonrpc_call(req_obj, on_exit):
    """Evaluate a single Kodi JSON-RPC 2.0 request object and return (response_dict, triggered_exit)."""
    if not isinstance(req_obj, dict):
        return None, False

    req_id = req_obj.get("id")
    method = str(req_obj.get("method") or "")
    method_low = method.lower()
    params = req_obj.get("params")
    triggered = False

    if method_low == "jsonrpc.ping":
        result = "pong"
    elif method_low == "jsonrpc.version":
        result = {"version": {"major": 13, "minor": 5, "patch": 0}}
    elif method_low == "application.getproperties":
        result = {
            "name": "Kodi",
            "version": {"major": 21, "minor": 0, "tag": "stable"},
            "volume": 100,
            "muted": False,
        }
    elif method_low == "system.getproperties":
        result = {
            "canshutdown": False,
            "canhibernate": False,
            "cansuspend": False,
            "canreboot": False,
        }
    elif method_low == "player.getactiveplayers":
        result = []
    elif method_low == "gui.getproperties":
        result = {
            "currentwindow": {"id": 10000, "label": "Roon Web Display"},
            "currentcontrol": {"label": ""},
            "fullscreen": True,
        }
    elif method_low == "xbmc.getinfolabels":
        labels = []
        if isinstance(params, dict):
            labels = params.get("labels") or []
        elif isinstance(params, list) and params:
            labels = params[0] if isinstance(params[0], list) else params
        result = {
            str(lbl): ("Roon Web Display" if "name" in str(lbl).lower() else "")
            for lbl in labels
        }
    elif method_low in EXIT_METHODS:
        triggered = True
        result = "OK"
    elif method_low == "input.executeaction":
        action_name = ""
        if isinstance(params, dict):
            action_name = str(params.get("action") or "").lower()
        elif isinstance(params, list) and params:
            action_name = str(params[0] or "").lower()
        if action_name in EXIT_ACTIONS:
            triggered = True
        result = "OK"
    elif method_low == "input.sendtext":
        text = ""
        if isinstance(params, dict):
            text = str(params.get("text") or "").strip().lower()
        elif isinstance(params, list) and params:
            text = str(params[0] or "").strip().lower()
        if text in ("exit", "quit", "back", "q"):
            triggered = True
        result = "OK"
    else:
        result = "OK"

    if triggered and on_exit:
        on_exit(f"jsonrpc:{method}")

    if req_id is None:
        return None, triggered
    return {"jsonrpc": "2.0", "id": req_id, "result": result}, triggered


def is_eventserver_exit_packet(data):
    """Check if a raw Kodi EventServer UDP packet (header 'XBMC') carries a Back/Stop/Home command."""
    if not data or len(data) < 32 or data[:4] != b"XBMC":
        return False
    # Kodi EventServer header is 32 bytes; packet type is big-endian uint16 at bytes 6..8
    pkt_type = (data[6] << 8) | data[7]
    # PT_BUTTON = 0x03, PT_ACTION = 0x0A
    if pkt_type not in (0x03, 0x0A):
        return False
    payload_low = data[32:].lower()
    return any(tok in payload_low for tok in UDP_EXIT_TOKENS)


class _ReusableHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


class YatseBridgeServer:
    """Runs HTTP JSON-RPC + UDP EventServer listeners in background threads."""

    def __init__(
        self,
        http_port=8080,
        es_port=9777,
        username="",
        password="",
        on_exit=None,
        bind_host="0.0.0.0",
    ):
        self.http_port = int(http_port or 8080)
        self.es_port = int(es_port or 0)
        self.username = username or ""
        self.password = password or ""
        self.on_exit = on_exit
        self.bind_host = bind_host

        self._stop_event = threading.Event()
        self._exit_triggered = threading.Event()
        self._exit_reason = ""
        self._http_server = None
        self._http_thread = None
        self._udp_sock = None
        self._udp_thread = None
        self.actual_http_port = 0
        self.actual_es_port = 0

    @property
    def exit_triggered(self):
        return self._exit_triggered.is_set()

    def _trigger_exit(self, reason):
        if self._exit_triggered.is_set():
            return
        self._exit_reason = reason
        self._exit_triggered.set()
        if self.on_exit:
            try:
                self.on_exit(reason)
            except Exception:
                pass

    def _check_auth(self, auth_header):
        if not self.username and not self.password:
            return True
        if not auth_header or not auth_header.startswith("Basic "):
            return False
        try:
            raw = base64.b64decode(auth_header[6:].strip()).decode("utf-8", "replace")
            return raw == f"{self.username}:{self.password}"
        except Exception:
            return False

    def start(self):
        bridge = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, _fmt, *_args):
                pass

            def _send_json(self, status, obj):
                body = json.dumps(obj).encode("utf-8") if obj is not None else b""
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                if body:
                    self.wfile.write(body)

            def do_GET(self):
                if not bridge._check_auth(self.headers.get("Authorization", "")):
                    self.send_response(401)
                    self.send_header("WWW-Authenticate", 'Basic realm="Kodi"')
                    self.send_header("Content-Length", "0")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    return
                if self.path.startswith("/jsonrpc"):
                    self._send_json(200, {"jsonrpc": "2.0", "id": 1, "result": "pong"})
                else:
                    body = b"<html><body>Roon Web Display Active</body></html>"
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html")
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(body)

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0") or 0)
                raw = self.rfile.read(length) if length > 0 else b""
                if not bridge._check_auth(self.headers.get("Authorization", "")):
                    self.send_response(401)
                    self.send_header("WWW-Authenticate", 'Basic realm="Kodi"')
                    self.send_header("Content-Length", "0")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    return
                try:
                    payload = json.loads(raw.decode("utf-8")) if raw else {}
                except ValueError:
                    self._send_json(
                        400,
                        {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}},
                    )
                    return

                if isinstance(payload, list):
                    responses = []
                    for item in payload:
                        resp, _ = handle_jsonrpc_call(item, bridge._trigger_exit)
                        if resp is not None:
                            responses.append(resp)
                    self._send_json(200, responses)
                else:
                    resp, _ = handle_jsonrpc_call(payload, bridge._trigger_exit)
                    self._send_json(200, resp if resp is not None else {"jsonrpc": "2.0", "result": "OK"})

        if self.http_port >= 0:
            try:
                self._http_server = _ReusableHTTPServer((self.bind_host, self.http_port), _Handler)
                self.actual_http_port = self._http_server.server_address[1]
                self._http_thread = threading.Thread(
                    target=self._http_server.serve_forever,
                    kwargs={"poll_interval": 0.2},
                    name="YatseBridge-HTTP",
                    daemon=True,
                )
                self._http_thread.start()
            except OSError:
                self._http_server = None

        if self.es_port >= 0:
            try:
                sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                sock.bind((self.bind_host, self.es_port))
                sock.settimeout(0.3)
                self._udp_sock = sock
                self.actual_es_port = sock.getsockname()[1]
                self._udp_thread = threading.Thread(
                    target=self._udp_loop,
                    name="YatseBridge-UDP",
                    daemon=True,
                )
                self._udp_thread.start()
            except OSError:
                self._udp_sock = None

    def _udp_loop(self):
        while not self._stop_event.is_set() and self._udp_sock is not None:
            try:
                data, _ = self._udp_sock.recvfrom(4096)
            except socket.timeout:
                continue
            except OSError:
                break
            if is_eventserver_exit_packet(data):
                self._trigger_exit("eventserver")
                break

    def stop(self):
        self._stop_event.set()
        if self._http_server is not None:
            try:
                self._http_server.shutdown()
                self._http_server.server_close()
            except Exception:
                pass
            self._http_server = None
        if self._udp_sock is not None:
            try:
                self._udp_sock.close()
            except OSError:
                pass
            self._udp_sock = None


def _terminate_pid_file(pid_file):
    if not pid_file or not os.path.isfile(pid_file):
        return
    try:
        with open(pid_file, "r", encoding="utf-8") as fh:
            pid = int(fh.read().strip())
    except (OSError, ValueError):
        return
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            # Prefer killing process group if xinit/chromium share a group
            try:
                os.killpg(os.getpgid(pid), sig)
            except Exception:
                os.kill(pid, sig)
        except OSError:
            break
        time.sleep(0.6)


def main():
    parser = argparse.ArgumentParser(description="Yatse/Kore bridge for RPi4 GBM Kiosk mode")
    parser.add_argument("--http-port", type=int, default=8080)
    parser.add_argument("--es-port", type=int, default=9777)
    parser.add_argument("--user", default="")
    parser.add_argument("--password", default="")
    parser.add_argument("--pid-file", default="")
    args = parser.parse_args()

    stop_evt = threading.Event()

    def _on_exit(_reason):
        _terminate_pid_file(args.pid_file)
        stop_evt.set()

    bridge = YatseBridgeServer(
        http_port=args.http_port,
        es_port=args.es_port,
        username=args.user,
        password=args.password,
        on_exit=_on_exit,
    )
    bridge.start()

    def _sig_handler(_signum, _frame):
        stop_evt.set()

    signal.signal(signal.SIGTERM, _sig_handler)
    signal.signal(signal.SIGINT, _sig_handler)

    try:
        while not stop_evt.is_set():
            stop_evt.wait(timeout=0.5)
    finally:
        bridge.stop()


if __name__ == "__main__":
    main()
