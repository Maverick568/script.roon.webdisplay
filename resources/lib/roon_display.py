# -*- coding: utf-8 -*-
"""Native Roon Web Display client speaking Roon's exact zonedisplay:1 + transport:2 protocol."""

from dataclasses import dataclass, field
import json
import os
import threading
import time
import urllib.parse
import uuid

from lyrics import parse_lrc
from moo import MooSession
from sood import discover_cores, parse_core_endpoint
from websocket_client import WebSocketClient

SVC_REGISTRY = "com.roonlabs.registry:1"
SVC_TRANSPORT = "com.roonlabs.transport:2"
SVC_IMAGE = "com.roonlabs.image:1"
SVC_PAIRING = "com.roonlabs.pairing:1"
SVC_PING = "com.roonlabs.ping:1"
SVC_ZONEDISPLAY = "com.roonlabs.zonedisplay:1"


@dataclass
class ZoneExtraData:
    """Supplemental real-time state per zone (waveform, lyrics, seek interpolation)."""

    seek_position: float = None
    seek_updated_at: float = 0.0
    waveform: list = None
    waveform_id: int = 0
    lrc_key: str = None
    lrc_text: str = None
    lyrics_entries: list = field(default_factory=list)
    lyrics_view_reported: bool = False


class RoonWebDisplayClient:
    """Connects directly to Roon Core as a native Roon Web Display (com.roonlabs.display_zone)."""

    def __init__(
        self,
        state_path,
        display_name="Kodi (1080p)",
        auto_discover=True,
        manual_host="",
        manual_port=9330,
        auto_follow_playing=True,
        lyrics_default=True,
        on_state_change=None,
        logger=None,
    ):
        self.state_path = state_path
        self.display_name = display_name or "Kodi (1080p)"
        self.auto_discover = bool(auto_discover)
        self.manual_host = manual_host or ""
        self.manual_port = int(manual_port or 9330)
        self.auto_follow_playing = bool(auto_follow_playing)
        self.lyrics_default = bool(lyrics_default)
        self.on_state_change = on_state_change
        self._log = logger or (lambda msg, level="info": None)

        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._reconnect_event = threading.Event()
        self._worker_thread = None

        # Connection state
        self.connection_status = "searching"  # searching, connecting, paired, not_found, disconnected
        self.core_host = None
        self.core_port = None
        self.core_id = None
        self.core_name = ""
        self.core_version = ""

        # Persistent display state
        self.display_key = None
        self.paired_core_id = None
        self.tokens = {}
        self.active_zone_id = None
        self.display_settings = {"enable_lyrics": self.lyrics_default}
        self.last_host = None
        self.last_port = None
        self._load_state()

        # Live Roon state
        self.zones = {}
        self.extra_data = {}
        self._ws = None
        self._moo = None
        self._pairing_subs = {}
        self._display_subs = {}

    # ------------------------------------------------------------------
    # Persistence
    # ------------------------------------------------------------------
    def _load_state(self):
        data = {}
        if self.state_path and os.path.isfile(self.state_path):
            try:
                with open(self.state_path, "r", encoding="utf-8") as fh:
                    data = json.load(fh) or {}
            except (OSError, ValueError):
                data = {}

        self.display_key = data.get("display_key") or str(uuid.uuid4())
        self.paired_core_id = data.get("paired_core_id")
        self.tokens = data.get("tokens") if isinstance(data.get("tokens"), dict) else {}
        self.active_zone_id = data.get("active_zone_id")
        saved_settings = data.get("display_settings")
        if isinstance(saved_settings, dict):
            self.display_settings = saved_settings
        else:
            self.display_settings = {"enable_lyrics": self.lyrics_default}
        self.last_host = data.get("last_host")
        self.last_port = data.get("last_port")

        if not data.get("display_key"):
            self._save_state()

    def _save_state(self):
        if not self.state_path:
            return
        payload = {
            "display_key": self.display_key,
            "paired_core_id": self.paired_core_id,
            "tokens": self.tokens,
            "active_zone_id": self.active_zone_id,
            "display_settings": self.display_settings,
            "last_host": self.last_host,
            "last_port": self.last_port,
        }
        try:
            parent = os.path.dirname(self.state_path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            tmp_path = self.state_path + ".tmp"
            with open(tmp_path, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, indent=2)
            os.replace(tmp_path, self.state_path)
        except OSError as exc:
            self._log(f"Failed saving state: {exc}", "warning")

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    def start(self):
        """Start background discovery and connection manager thread."""
        if self._worker_thread and self._worker_thread.is_alive():
            return
        self._stop_event.clear()
        self._worker_thread = threading.Thread(
            target=self._connection_loop,
            name="RoonDisplayClient",
            daemon=True,
        )
        self._worker_thread.start()

    def stop(self):
        """Disconnect cleanly and stop background threads."""
        self._stop_event.set()
        self._reconnect_event.set()
        ws = self._ws
        if ws is not None:
            ws.close()
        if self._worker_thread and self._worker_thread.is_alive():
            self._worker_thread.join(timeout=3.0)

    def update_config(
        self,
        display_name=None,
        auto_discover=None,
        manual_host=None,
        manual_port=None,
        auto_follow_playing=None,
        reconnect=False,
    ):
        """Update client settings at runtime and optionally reconnect."""
        name_changed = False
        with self._lock:
            if display_name is not None and display_name != self.display_name:
                self.display_name = display_name or "Kodi (1080p)"
                name_changed = True
            if auto_discover is not None:
                self.auto_discover = bool(auto_discover)
            if manual_host is not None:
                self.manual_host = manual_host
            if manual_port is not None:
                self.manual_port = int(manual_port or 9330)
            if auto_follow_playing is not None:
                self.auto_follow_playing = bool(auto_follow_playing)

        if name_changed and not reconnect:
            self._broadcast_display_changed()
        if reconnect:
            self.trigger_reconnect()
        else:
            self._emit_change("config")

    def trigger_reconnect(self):
        """Force immediate disconnect and reconnection attempt."""
        self._reconnect_event.set()
        ws = self._ws
        if ws is not None:
            ws.close()

    def _emit_change(self, reason="update"):
        if self.on_state_change:
            try:
                self.on_state_change(reason)
            except Exception as exc:
                self._log(f"on_state_change error: {exc}", "error")

    # ------------------------------------------------------------------
    # Discovery & Connection Loop
    # ------------------------------------------------------------------
    def _resolve_target(self):
        """Determine (host, port) via manual config, SOOD discovery, or cached last core."""
        manual_host, manual_port = parse_core_endpoint(self.manual_host, self.manual_port)
        if manual_host:
            return manual_host, manual_port

        if self.auto_discover:
            with self._lock:
                self.connection_status = "searching"
            self._emit_change("status")
            self._log("Running SOOD UDP discovery for Roon Core...", "info")
            cores = discover_cores(timeout=3.5, stop_event=self._stop_event)
            if cores:
                # Prefer previously paired core if multiple are on the network
                chosen = cores[0]
                if self.paired_core_id:
                    for c in cores:
                        if c.unique_id == self.paired_core_id:
                            chosen = c
                            break
                self._log(
                    f"SOOD discovered {chosen.name} at {chosen.host}:{chosen.port}",
                    "info",
                )
                return chosen.host, chosen.port

        if self.last_host and self.last_port:
            self._log(f"Retrying last known Roon Core {self.last_host}:{self.last_port}", "info")
            return self.last_host, int(self.last_port)

        return None, None

    def _connection_loop(self):
        backoff = 2.0
        while not self._stop_event.is_set():
            self._reconnect_event.clear()
            host, port = self._resolve_target()
            if self._stop_event.is_set():
                break

            if not host:
                with self._lock:
                    self.connection_status = "not_found"
                self._emit_change("status")
                self._reconnect_event.wait(timeout=5.0)
                continue

            with self._lock:
                self.core_host = host
                self.core_port = port
                self.connection_status = "connecting"
            self._emit_change("status")

            disconnected_evt = threading.Event()
            try:
                self._connect_once(host, port, disconnected_evt)
                backoff = 2.0
                # Wait until connection drops or stop/reconnect requested
                while not self._stop_event.is_set() and not disconnected_evt.is_set():
                    if self._reconnect_event.wait(timeout=0.5):
                        break
            except Exception as exc:
                self._log(f"Connection to {host}:{port} failed: {exc}", "warning")
            finally:
                ws = self._ws
                self._ws = None
                if ws is not None:
                    ws.close()
                if self._moo is not None:
                    self._moo.clear_pending()
                    self._moo = None
                with self._lock:
                    self._pairing_subs.clear()
                    self._display_subs.clear()
                    if not self._stop_event.is_set():
                        self.connection_status = "disconnected"
                self._emit_change("status")

            if self._stop_event.is_set():
                break
            if not self._reconnect_event.is_set():
                self._reconnect_event.wait(timeout=backoff)
                backoff = min(backoff * 1.5, 10.0)

    def _connect_once(self, host, port, disconnected_evt):
        ws = WebSocketClient(
            host=host,
            port=port,
            path="/api",
            on_close=disconnected_evt.set,
            on_error=lambda exc: self._log(f"WebSocket error: {exc}", "warning"),
        )
        moo = MooSession(ws, on_request=self._handle_core_request)
        ws.on_message = moo.handle_raw_message
        ws.on_open = lambda: self._start_registration(moo, host, port)

        self._ws = ws
        self._moo = moo
        self._log(f"Connecting to ws://{host}:{port}/api", "info")
        ws.connect()

    # ------------------------------------------------------------------
    # Roon Registration & Pairing Handshake
    # ------------------------------------------------------------------
    def _start_registration(self, moo, host, port):
        self._log("WebSocket open; querying com.roonlabs.registry:1/info", "info")

        def _on_info(pkt):
            if pkt is None or pkt.verb != "COMPLETE":
                return
            info = pkt.body or {}
            core_id = info.get("core_id")
            reg_info = {
                "extension_id": "com.roonlabs.display_zone",
                "display_name": "Roon API Display Zone",
                "display_version": "1.0.0",
                "publisher": "Roon Labs, LLC",
                "email": "contact@roonlabs.com",
                "required_services": [SVC_TRANSPORT, SVC_IMAGE],
                "optional_services": [],
                "provided_services": [SVC_ZONEDISPLAY, SVC_PAIRING, SVC_PING],
            }
            with self._lock:
                saved_token = self.tokens.get(core_id) if core_id else None
            if saved_token:
                reg_info["token"] = saved_token

            moo.send_request(
                f"{SVC_REGISTRY}/register",
                reg_info,
                callback=lambda reg_pkt: self._on_register(moo, host, port, reg_pkt),
            )

        moo.send_request(f"{SVC_REGISTRY}/info", callback=_on_info)

    def _on_register(self, moo, host, port, pkt):
        if pkt is None:
            return
        if pkt.name != "Registered":
            self._log(f"Registration status: {pkt.verb} {pkt.name}", "info")
            return

        body = pkt.body or {}
        core_id = body.get("core_id")
        token = body.get("token")

        with self._lock:
            self.core_id = core_id
            self.core_name = body.get("display_name") or "Roon Core"
            self.core_version = body.get("display_version") or ""
            self.last_host = host
            self.last_port = port
            if core_id and token:
                self.tokens[core_id] = token
            if not self.paired_core_id and core_id:
                self.paired_core_id = core_id
            should_pair = (core_id == self.paired_core_id) or (self.paired_core_id is None)
            self._save_state()

        self._log(
            f"Registered with Roon Core '{self.core_name}' ({self.core_version})",
            "info",
        )
        self._broadcast_pairing_changed()

        if should_pair:
            self._on_paired(moo)

    def _on_paired(self, moo):
        with self._lock:
            self.connection_status = "paired"
        self._emit_change("paired")
        self._subscribe_zones(moo)

    # ------------------------------------------------------------------
    # Incoming Core -> Display Requests (ping, pairing, zonedisplay)
    # ------------------------------------------------------------------
    def _display_zone_dict(self):
        with self._lock:
            return {
                "display_key": self.display_key,
                "auto_name": self.display_name,
                "active_zone_id": self.active_zone_id,
            }

    def _broadcast_pairing_changed(self):
        with self._lock:
            subs = list(self._pairing_subs.values())
            paired_id = self.paired_core_id
        for req in subs:
            try:
                req.send_continue("Changed", {"paired_core_id": paired_id})
            except Exception:
                pass

    def _broadcast_display_changed(self):
        with self._lock:
            subs = list(self._display_subs.values())
        dz = self._display_zone_dict()
        for req in subs:
            try:
                req.send_continue("Changed", {"displays_changed": [dz]})
            except Exception:
                pass

    def _handle_core_request(self, req):
        service = req.service
        name = req.name
        body = req.body or {}

        if service == SVC_PING:
            if name == "ping":
                req.send_complete("Success")
            else:
                req.send_complete("InvalidRequest")
            return

        if service == SVC_PAIRING:
            if name == "get_pairing":
                req.send_complete("Success", {"paired_core_id": self.paired_core_id})
            elif name == "subscribe_pairing":
                sub_key = str(body.get("subscription_key", ""))
                with self._lock:
                    self._pairing_subs[sub_key] = req
                req.send_continue("Subscribed", {"paired_core_id": self.paired_core_id})
            elif name == "unsubscribe_pairing":
                sub_key = str(body.get("subscription_key", ""))
                with self._lock:
                    self._pairing_subs.pop(sub_key, None)
                req.send_complete("Unsubscribed")
            elif name == "pair":
                with self._lock:
                    if self.core_id:
                        self.paired_core_id = self.core_id
                        self._save_state()
                self._broadcast_pairing_changed()
                req.send_complete("Success")
                if self._moo is not None:
                    self._on_paired(self._moo)
            else:
                req.send_complete("InvalidRequest")
            return

        if service == SVC_ZONEDISPLAY:
            if name == "get_displays":
                req.send_complete("Success", {"displays": [self._display_zone_dict()]})
            elif name == "subscribe_displays":
                sub_key = str(body.get("subscription_key", ""))
                with self._lock:
                    self._display_subs[sub_key] = req
                req.send_continue("Subscribed", {"displays": [self._display_zone_dict()]})
            elif name == "unsubscribe_displays":
                sub_key = str(body.get("subscription_key", ""))
                with self._lock:
                    self._display_subs.pop(sub_key, None)
                req.send_complete("Unsubscribed")
            elif name == "activate":
                key = body.get("display_key")
                zone_id = body.get("zone_id")
                settings = body.get("settings")
                if key != self.display_key:
                    req.send_complete("InvalidKey")
                    return
                with self._lock:
                    self.active_zone_id = zone_id
                    if isinstance(settings, dict):
                        self.display_settings = dict(settings)
                    self._save_state()
                self._log(f"Roon activated display for zone_id={zone_id}", "info")
                req.send_complete("Success")
                self._broadcast_display_changed()
                self._emit_change("activate")
            elif name == "deactivate":
                key = body.get("display_key")
                if key != self.display_key:
                    req.send_complete("InvalidKey")
                    return
                with self._lock:
                    self.active_zone_id = None
                    self._save_state()
                self._log("Roon deactivated display", "info")
                req.send_complete("Success")
                self._broadcast_display_changed()
                self._emit_change("deactivate")
            elif name == "update_settings":
                key = body.get("display_key")
                settings = body.get("settings")
                if key != self.display_key:
                    req.send_complete("InvalidKey")
                    return
                with self._lock:
                    if isinstance(settings, dict):
                        self.display_settings = dict(settings)
                        self._save_state()
                self._log(f"Roon updated display settings: {settings}", "info")
                req.send_complete("Success")
                self._emit_change("settings")
            else:
                req.send_complete("InvalidRequest")
            return

        req.send_complete("InvalidRequest", {"error": f"Unknown service {service}"})

    # ------------------------------------------------------------------
    # Transport Subscriptions (Zones, Seek, Waveform, Lyrics)
    # ------------------------------------------------------------------
    def _get_extra_locked(self, zone_id):
        ed = self.extra_data.get(zone_id)
        if ed is None:
            ed = ZoneExtraData()
            self.extra_data[zone_id] = ed
        return ed

    def _subscribe_zones(self, moo):
        def _on_zones(pkt):
            if pkt is None:
                return
            body = pkt.body or {}
            now = time.monotonic()
            reason = None

            with self._lock:
                if pkt.name == "Subscribed":
                    self.zones = {}
                    for z in body.get("zones", []):
                        zid = z.get("zone_id")
                        if zid:
                            self.zones[zid] = z
                            ed = self._get_extra_locked(zid)
                            np = z.get("now_playing")
                            if np and np.get("seek_position") is not None:
                                ed.seek_position = float(np["seek_position"])
                                ed.seek_updated_at = now
                    reason = "zones"

                elif pkt.name == "Changed":
                    for z in body.get("zones_removed", []):
                        zid = z.get("zone_id") if isinstance(z, dict) else z
                        if zid:
                            self.zones.pop(zid, None)
                    for z in body.get("zones_added", []):
                        zid = z.get("zone_id")
                        if zid:
                            self.zones[zid] = z
                            ed = self._get_extra_locked(zid)
                            np = z.get("now_playing")
                            if np and np.get("seek_position") is not None:
                                ed.seek_position = float(np["seek_position"])
                                ed.seek_updated_at = now
                    for z in body.get("zones_changed", []):
                        zid = z.get("zone_id")
                        if zid:
                            self.zones[zid] = z
                            ed = self._get_extra_locked(zid)
                            np = z.get("now_playing")
                            if np and np.get("seek_position") is not None:
                                ed.seek_position = float(np["seek_position"])
                                ed.seek_updated_at = now
                            elif np is None:
                                ed.seek_position = None
                                ed.waveform = None
                                ed.lrc_key = None
                                ed.lrc_text = None
                                ed.lyrics_entries = []
                    for s in body.get("zones_seek_changed", []):
                        zid = s.get("zone_id")
                        if not zid:
                            continue
                        seek_pos = s.get("seek_position")
                        ed = self._get_extra_locked(zid)
                        if seek_pos is not None:
                            ed.seek_position = float(seek_pos)
                            ed.seek_updated_at = now
                        z = self.zones.get(zid)
                        if z is not None:
                            if z.get("now_playing") is not None and seek_pos is not None:
                                z["now_playing"]["seek_position"] = seek_pos
                            if "queue_time_remaining" in s:
                                z["queue_time_remaining"] = s["queue_time_remaining"]
                    if body.get("zones_added") or body.get("zones_changed") or body.get("zones_removed"):
                        reason = "zones"
                    elif body.get("zones_seek_changed"):
                        reason = "seek"

                elif pkt.name == "WaveformChanged":
                    zid = body.get("zone_id")
                    if zid:
                        ed = self._get_extra_locked(zid)
                        ed.waveform = body.get("waveform")
                        ed.waveform_id += 1
                        reason = "waveform"

                elif pkt.name == "LyricsChanged":
                    zid = body.get("zone_id")
                    if zid:
                        ed = self._get_extra_locked(zid)
                        new_key = body.get("key")
                        new_lrc = body.get("lrc")
                        if ed.lrc_key != new_key or (ed.lrc_key is None and new_key is None and ed.lrc_text != new_lrc):
                            ed.lrc_key = new_key
                            ed.lrc_text = new_lrc
                            ed.lyrics_entries = parse_lrc(new_lrc)
                            ed.lyrics_view_reported = False
                            reason = "lyrics"

                elif pkt.name == "Unsubscribed":
                    self.zones = {}
                    reason = "zones"

            if reason:
                self._emit_change(reason)

        moo.subscribe(SVC_TRANSPORT, "zones", _on_zones)

    # ------------------------------------------------------------------
    # Public Helpers for Kodi GUI
    # ------------------------------------------------------------------
    def get_zones_list(self):
        """Return list of all known Roon zones sorted with playing zones first."""
        with self._lock:
            zones = list(self.zones.values())
        order = {"playing": 0, "loading": 1, "paused": 2, "stopped": 3}
        zones.sort(key=lambda z: (order.get(z.get("state", "stopped"), 9), z.get("display_name", "").lower()))
        return zones

    def get_effective_zone_id(self):
        """Return currently displayed zone_id (explicit active zone or auto-followed playing zone)."""
        with self._lock:
            if self.active_zone_id and self.active_zone_id in self.zones:
                return self.active_zone_id
            if not self.auto_follow_playing:
                return None
            # Prefer a playing/loading zone, then a paused zone with now_playing
            paused_candidate = None
            for z in self.zones.values():
                state = z.get("state")
                if state in ("playing", "loading") and z.get("now_playing"):
                    return z.get("zone_id")
                if state == "paused" and z.get("now_playing") and paused_candidate is None:
                    paused_candidate = z.get("zone_id")
            return paused_candidate

    def get_active_snapshot(self):
        """Thread-safe snapshot of everything the 1080p GUI needs to render."""
        with self._lock:
            zid = self.get_effective_zone_id()
            zone = self.zones.get(zid) if zid else None
            ed = self.extra_data.get(zid) if zid else None

            seek_pos = None
            if zone is not None:
                np = zone.get("now_playing") or {}
                base_seek = ed.seek_position if (ed and ed.seek_position is not None) else np.get("seek_position")
                if base_seek is not None:
                    seek_pos = float(base_seek)
                    if zone.get("state") == "playing" and ed and ed.seek_updated_at > 0:
                        elapsed = max(0.0, time.monotonic() - ed.seek_updated_at)
                        # Cap local extrapolation to avoid runaway on stalled stream
                        seek_pos += min(elapsed, 2.5)
                    length = np.get("length")
                    if length is not None:
                        seek_pos = min(seek_pos, float(length))

            return {
                "status": self.connection_status,
                "core_host": self.core_host,
                "core_port": self.core_port,
                "core_name": self.core_name,
                "display_name": self.display_name,
                "explicit_zone_id": self.active_zone_id,
                "zone_id": zid,
                "zone": dict(zone) if zone else None,
                "seek_position": seek_pos,
                "waveform": ed.waveform if ed else None,
                "waveform_id": ed.waveform_id if ed else 0,
                "lyrics_entries": ed.lyrics_entries if ed else [],
                "lrc_key": ed.lrc_key if ed else None,
                "lyrics_view_reported": ed.lyrics_view_reported if ed else False,
                "lyrics_enabled": bool(self.display_settings.get("enable_lyrics", self.lyrics_default)),
            }

    def select_zone_local(self, zone_id):
        """Select a zone locally from Kodi (or pass None to return to auto-follow/idle)."""
        with self._lock:
            self.active_zone_id = zone_id
            self._save_state()
        self._broadcast_display_changed()
        self._emit_change("local_zone")

    def toggle_lyrics_local(self):
        """Toggle lyrics visibility locally and return the new boolean value."""
        with self._lock:
            current = bool(self.display_settings.get("enable_lyrics", self.lyrics_default))
            self.display_settings["enable_lyrics"] = not current
            self._save_state()
            new_val = self.display_settings["enable_lyrics"]
        self._emit_change("settings")
        return new_val

    def mark_lyrics_viewed(self, zone_id, lrc_key):
        """Notify Roon Core that timed lyrics were rendered (com.roonlabs.transport:2/report_lrc_viewed)."""
        if not zone_id or not lrc_key:
            return
        with self._lock:
            ed = self.extra_data.get(zone_id)
            if ed is None or ed.lyrics_view_reported or ed.lrc_key != lrc_key:
                return
            ed.lyrics_view_reported = True
            moo = self._moo
        if moo is not None:
            try:
                moo.send_request(f"{SVC_TRANSPORT}/report_lrc_viewed", {"key": lrc_key})
            except Exception:
                pass

    def send_transport_control(self, control, zone_id=None):
        """Send playpause, play, pause, next, previous, or stop to Roon Core."""
        with self._lock:
            zid = zone_id or self.get_effective_zone_id()
            moo = self._moo
        if not zid or moo is None:
            return False
        try:
            moo.send_request(
                f"{SVC_TRANSPORT}/control",
                {"zone_or_output_id": zid, "control": control},
            )
            return True
        except Exception as exc:
            self._log(f"Transport control '{control}' failed: {exc}", "debug")
            return False

    def build_image_url(self, image_key, **params):
        """Build a Roon Core /api/image/<key> HTTP URL for artwork or artist photos."""
        if not image_key or not self.core_host or not self.core_port:
            return ""
        base = f"http://{self.core_host}:{self.core_port}/api/image/{image_key}"
        filtered = {k: v for k, v in params.items() if v is not None}
        if filtered:
            return base + "?" + urllib.parse.urlencode(filtered)
        return base
