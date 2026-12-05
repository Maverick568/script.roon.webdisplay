# -*- coding: utf-8 -*-
"""Native 1080p Kodi WindowXML controller for Roon Web Display."""

import os
import threading
import time

import xbmc
import xbmcaddon
import xbmcgui
import xbmcvfs

from image_cache import ImageCacheManager
from kiosk import launch_kiosk, resolve_display_url
from kiosk_remote import read_kodi_rpc_config, wait_for_kiosk_with_remote
from lyrics import compute_lyrics_state
from roon_display import RoonWebDisplayClient
from waveform import WaveformRenderer

ADDON_ID = "script.roon.webdisplay"

# Control IDs in roon_display.xml
CTRL_FOCUS_BUTTON = 10
CTRL_PROGRESS_LIGHT = 305
CTRL_PROGRESS_DARK = 306
CTRL_WAVEFORM_IMAGE = 310

# Kodi Action IDs (explicit fallbacks ensure compatibility across Kodi 19/20/21/22)
ACTION_MOVE_LEFT = getattr(xbmcgui, "ACTION_MOVE_LEFT", 1)
ACTION_MOVE_RIGHT = getattr(xbmcgui, "ACTION_MOVE_RIGHT", 2)
ACTION_MOVE_UP = getattr(xbmcgui, "ACTION_MOVE_UP", 3)
ACTION_MOVE_DOWN = getattr(xbmcgui, "ACTION_MOVE_DOWN", 4)
ACTION_SELECT_ITEM = getattr(xbmcgui, "ACTION_SELECT_ITEM", 7)
ACTION_PREVIOUS_MENU = getattr(xbmcgui, "ACTION_PREVIOUS_MENU", 10)
ACTION_SHOW_INFO = getattr(xbmcgui, "ACTION_SHOW_INFO", 11)
ACTION_PAUSE = getattr(xbmcgui, "ACTION_PAUSE", 12)
ACTION_STOP = getattr(xbmcgui, "ACTION_STOP", 13)
ACTION_NEXT_ITEM = getattr(xbmcgui, "ACTION_NEXT_ITEM", 14)
ACTION_PREV_ITEM = getattr(xbmcgui, "ACTION_PREV_ITEM", 15)
ACTION_SHOW_OSD = getattr(xbmcgui, "ACTION_SHOW_OSD", 24)
ACTION_PLAYER_PLAY = getattr(xbmcgui, "ACTION_PLAYER_PLAY", 79)
ACTION_NAV_BACK = getattr(xbmcgui, "ACTION_NAV_BACK", 92)
ACTION_MOUSE_LEFT_CLICK = getattr(xbmcgui, "ACTION_MOUSE_LEFT_CLICK", 100)
ACTION_CONTEXT_MENU = getattr(xbmcgui, "ACTION_CONTEXT_MENU", 117)
ACTION_PLAYER_PLAYPAUSE = getattr(xbmcgui, "ACTION_PLAYER_PLAYPAUSE", 229)


def format_seconds(seconds):
    """Format seconds as M:SS or H:MM:SS (exact match to Roon display_ui.js)."""
    if seconds is None:
        return ""
    total = max(0, int(seconds))
    secs = total % 60
    mins = (total // 60) % 60
    hours = total // 3600
    if hours > 0:
        return f"{hours}:{mins:02d}:{secs:02d}"
    return f"{mins}:{secs:02d}"


def _kodi_log(message, level="info"):
    level_map = {
        "debug": xbmc.LOGDEBUG,
        "info": xbmc.LOGINFO,
        "warning": xbmc.LOGWARNING,
        "error": xbmc.LOGERROR,
    }
    xbmc.log(f"[{ADDON_ID}] {message}", level_map.get(level, xbmc.LOGINFO))


def _translate_path(path):
    if hasattr(xbmcvfs, "translatePath"):
        return xbmcvfs.translatePath(path)
    return xbmc.translatePath(path)


class RoonDisplayWindow(xbmcgui.WindowXML):
    """Fullscreen native 1920x1080 Roon Web Display window."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.addon = xbmcaddon.Addon(ADDON_ID)
        self.profile_dir = _translate_path(self.addon.getAddonInfo("profile"))
        self.cache_dir = os.path.join(self.profile_dir, "cache")
        os.makedirs(self.cache_dir, exist_ok=True)

        self._stop_event = threading.Event()
        self._dirty_event = threading.Event()
        self._ui_lock = threading.Lock()
        self._ui_thread = None
        self._initialized = False
        self._screensaver_inhibited = False
        self._dialog_open = False

        # Runtime settings
        self.theme = "light"
        self.metadata_lines = 2
        self.show_artist_art = True
        self.show_waveform = True
        self.show_zone_badge = True
        self.show_idle_clock = True
        self.inhibit_screensaver = True
        self.artist_slideshow_sec = 23
        self._load_settings()

        # Render caches
        self._props_cache = {}
        self._toast_expires_at = 0.0
        self._current_album_key = None
        self._current_artist_keys = []
        self._artist_index = 0
        self._next_artist_switch_at = 0.0
        self._pending_album_art = None
        self._pending_artist_art = None
        self._wf_seq = 0
        self._wf_files = []
        self._wf_last_rendered_key = None

        self.waveform_renderer = WaveformRenderer(self.cache_dir, width=1075, height=44)
        self.image_cache = ImageCacheManager(self.cache_dir, logger=_kodi_log)
        self.client = RoonWebDisplayClient(
            state_path=os.path.join(self.profile_dir, "state.json"),
            display_name=self.addon.getSettingString("display_name") or "Kodi (1080p)",
            auto_discover=self.addon.getSettingBool("auto_discover"),
            manual_host=self.addon.getSettingString("core_host"),
            manual_port=self._safe_int_setting("core_port", 9330),
            auto_follow_playing=self.addon.getSettingBool("auto_follow_playing"),
            lyrics_default=self.addon.getSettingBool("lyrics_default"),
            on_state_change=self._on_roon_state_change,
            logger=_kodi_log,
        )

    # ------------------------------------------------------------------
    # Settings & Localization Helpers
    # ------------------------------------------------------------------
    def _tr(self, msg_id):
        return self.addon.getLocalizedString(msg_id)

    def _safe_int_setting(self, key, default):
        try:
            return int(self.addon.getSettingInt(key))
        except Exception:
            try:
                return int(self.addon.getSetting(key) or default)
            except Exception:
                return default

    def _load_settings(self):
        self.theme = "dark" if self._safe_int_setting("theme", 0) == 1 else "light"
        self.metadata_lines = 3 if self._safe_int_setting("metadata_lines", 0) == 1 else 2
        self.show_artist_art = self.addon.getSettingBool("show_artist_art")
        self.show_waveform = self.addon.getSettingBool("show_waveform")
        self.show_zone_badge = self.addon.getSettingBool("show_zone_badge")
        self.show_idle_clock = self.addon.getSettingBool("show_idle_clock")
        self.inhibit_screensaver = self.addon.getSettingBool("inhibit_screensaver")
        self.artist_slideshow_sec = max(5, self._safe_int_setting("artist_slideshow_sec", 23))

    def _set_prop(self, key, value):
        val = "" if value is None else str(value)
        if self._props_cache.get(key) == val:
            return
        self._props_cache[key] = val
        try:
            self.setProperty(key, val)
        except Exception:
            pass

    def _show_toast(self, text, duration=2.5):
        with self._ui_lock:
            self._toast_expires_at = time.monotonic() + duration
        self._set_prop("ToastText", text)
        self._dirty_event.set()

    # ------------------------------------------------------------------
    # Kodi WindowXML Lifecycle
    # ------------------------------------------------------------------
    def onInit(self):
        if self._initialized:
            return
        self._initialized = True
        self._apply_static_props()
        self._set_prop("Mode", "idle")
        self._set_prop("IdleTitle", self._tr(32100))
        self._set_prop("IdleSubtitle", "")
        self._set_prop("ControlsHint", self._tr(32136))

        self.image_cache.start()
        self.client.start()

        self._ui_thread = threading.Thread(
            target=self._render_loop,
            name="RoonDisplayUI",
            daemon=True,
        )
        self._ui_thread.start()

    def _apply_static_props(self):
        self._set_prop("Theme", self.theme)
        self._set_prop("LayoutLines", str(self.metadata_lines))
        self._set_prop("ZoneBadgeVisible", "true" if self.show_zone_badge else "false")
        self._set_prop("ClockVisible", "true" if self.show_idle_clock else "false")

    def close(self):
        self._stop_event.set()
        self._dirty_event.set()
        self._set_screensaver_inhibit(False)
        self.client.stop()
        self.image_cache.stop()
        if self._ui_thread and self._ui_thread.is_alive():
            self._ui_thread.join(timeout=2.0)
        self._cleanup_waveform_files()
        super().close()

    def _set_screensaver_inhibit(self, inhibit):
        target = bool(inhibit) and self.inhibit_screensaver
        if target == self._screensaver_inhibited:
            return
        self._screensaver_inhibited = target
        try:
            xbmc.executebuiltin(f"InhibitScreensaver({'true' if target else 'false'})")
        except Exception:
            pass

    def _on_roon_state_change(self, _reason):
        self._dirty_event.set()

    # ------------------------------------------------------------------
    # Remote Control & Keyboard Handlers
    # ------------------------------------------------------------------
    def onClick(self, control_id):
        if control_id == CTRL_FOCUS_BUTTON:
            self._open_action_menu()

    def onAction(self, action):
        aid = action.getId()
        if aid in (ACTION_PREVIOUS_MENU, ACTION_NAV_BACK):
            self.close()
            return
        if aid in (ACTION_CONTEXT_MENU, ACTION_SHOW_OSD, ACTION_MOUSE_LEFT_CLICK):
            self._open_action_menu()
            return
        if aid == ACTION_SHOW_INFO:
            enabled = self.client.toggle_lyrics_local()
            self._show_toast(self._tr(32134) if enabled else self._tr(32135))
            return
        if aid in (ACTION_MOVE_UP, ACTION_MOVE_DOWN):
            self._open_zone_selector()
            return
        if aid in (ACTION_PAUSE, ACTION_PLAYER_PLAYPAUSE, ACTION_PLAYER_PLAY):
            self.client.send_transport_control("playpause")
            return
        if aid in (ACTION_NEXT_ITEM, ACTION_MOVE_RIGHT):
            self.client.send_transport_control("next")
            return
        if aid in (ACTION_PREV_ITEM, ACTION_MOVE_LEFT):
            self.client.send_transport_control("previous")
            return
        if aid == ACTION_STOP:
            snap = self.client.get_active_snapshot()
            if snap["zone"] and snap["zone"].get("state") in ("playing", "loading"):
                self.client.send_transport_control("stop")
            else:
                self.close()

    def _open_zone_selector(self):
        if self._dialog_open:
            return
        self._dialog_open = True
        try:
            self._open_zone_selector_inner()
        finally:
            self._dialog_open = False

    def _open_zone_selector_inner(self):
        zones = self.client.get_zones_list()
        if not zones:
            self._show_toast(self._tr(32132))
            return

        state_labels = {
            "playing": self._tr(32108),
            "paused": self._tr(32107),
            "loading": self._tr(32109),
            "stopped": self._tr(32110),
        }
        items = [self._tr(32133)]
        zone_ids = [None]

        current_explicit = self.client.active_zone_id
        for z in zones:
            zid = z.get("zone_id")
            name = z.get("display_name") or zid
            st = state_labels.get(z.get("state", "stopped"), z.get("state", ""))
            np = z.get("now_playing") or {}
            track = (np.get("one_line") or {}).get("line1") or ""
            marker = "● " if zid == current_explicit else ""
            label = f"{marker}{name}  [{st}]" + (f"  —  {track}" if track else "")
            items.append(label)
            zone_ids.append(zid)

        idx = xbmcgui.Dialog().select(self._tr(32121), items)
        if idx >= 0:
            chosen_id = zone_ids[idx]
            self.client.select_zone_local(chosen_id)
            if chosen_id is None:
                self._show_toast(self._tr(32133))
            else:
                z_name = next((z.get("display_name", "") for z in zones if z.get("zone_id") == chosen_id), "")
                if z_name:
                    self._show_toast(z_name)

    def _open_action_menu(self):
        if self._dialog_open:
            return
        self._dialog_open = True
        try:
            self._open_action_menu_inner()
        finally:
            self._dialog_open = False

    def _open_action_menu_inner(self):
        snap = self.client.get_active_snapshot()
        lyrics_label = (
            f"{self._tr(32122)}  ({'ON' if snap['lyrics_enabled'] else 'OFF'})"
        )
        theme_label = (
            f"{self._tr(32123)}  ({'Dark' if self.theme == 'dark' else 'Classic'})"
        )
        lines_label = f"{self._tr(32124)}  ({self.metadata_lines})"
        artist_label = (
            f"{self._tr(32125)}  ({'ON' if self.show_artist_art else 'OFF'})"
        )

        options = [
            (self._tr(32121), "zones"),
            (lyrics_label, "lyrics"),
            (theme_label, "theme"),
            (lines_label, "lines"),
            (artist_label, "artist"),
            (self._tr(32126), "playpause"),
            (self._tr(32127), "next"),
            (self._tr(32128), "previous"),
            (self._tr(32140), "open_kiosk"),
            (self._tr(32129), "reconnect"),
            (self._tr(32130), "settings"),
            (self._tr(32131), "exit"),
        ]

        choice = xbmcgui.Dialog().select(
            self._tr(32120), [label for label, _ in options]
        )
        if choice < 0:
            return
        action = options[choice][1]

        if action == "zones":
            self._open_zone_selector_inner()
        elif action == "lyrics":
            enabled = self.client.toggle_lyrics_local()
            self._show_toast(self._tr(32134) if enabled else self._tr(32135))
        elif action == "theme":
            self.theme = "dark" if self.theme == "light" else "light"
            try:
                self.addon.setSettingInt("theme", 1 if self.theme == "dark" else 0)
            except Exception:
                pass
            self._wf_last_rendered_key = None
            self._apply_static_props()
            self._dirty_event.set()
        elif action == "lines":
            self.metadata_lines = 3 if self.metadata_lines == 2 else 2
            try:
                self.addon.setSettingInt("metadata_lines", 1 if self.metadata_lines == 3 else 0)
            except Exception:
                pass
            self._apply_static_props()
            self._dirty_event.set()
        elif action == "artist":
            self.show_artist_art = not self.show_artist_art
            try:
                self.addon.setSettingBool("show_artist_art", self.show_artist_art)
            except Exception:
                pass
            self._dirty_event.set()
        elif action in ("playpause", "next", "previous"):
            self.client.send_transport_control(action)
        elif action == "open_kiosk":
            self._launch_kiosk_from_gui()
        elif action == "reconnect":
            self.client.trigger_reconnect()
        elif action == "settings":
            self._open_settings_and_reload()
        elif action == "exit":
            self.close()

    def _launch_kiosk_from_gui(self):
        snap = self.client.get_active_snapshot()
        url = ""
        if snap["core_host"] and snap["core_port"]:
            url = f"http://{snap['core_host']}:{snap['core_port']}/display/"
        else:
            url = resolve_display_url(
                manual_host=self.addon.getSettingString("core_host"),
                manual_port=self._safe_int_setting("core_port", 9330),
                auto_discover=self.addon.getSettingBool("auto_discover"),
                state_path=os.path.join(self.profile_dir, "state.json"),
                logger=_kodi_log,
            )
        if not url:
            self._show_toast(self._tr(32141))
            return

        addon_path = self.addon.getAddonInfo("path")
        ext_dir = os.path.join(addon_path, "resources", "kiosk_ext")
        ok, status, detail = launch_kiosk(
            url=url,
            profile_dir=self.profile_dir,
            extension_dir=ext_dir,
            custom_browser=self.addon.getSettingString("kiosk_browser_path"),
            extra_args=self.addon.getSettingString("kiosk_extra_args"),
            inhibit_blanking=self.inhibit_screensaver,
            linux_browser_user=self.addon.getSettingString("kiosk_linux_user"),
            gbm_handoff=self.addon.getSettingBool("kiosk_gbm_handoff"),
            kodi_relaunch_cmd=self.addon.getSettingString("kiosk_relaunch_cmd") or "kodi-standalone",
            kodi_rpc_config=read_kodi_rpc_config(addon_path),
            wait_callback=wait_for_kiosk_with_remote,
            on_quit_kodi=lambda: (self.close(), xbmc.executebuiltin("Quit")),
            logger=_kodi_log,
        )
        if not ok:
            self._show_toast(detail or status)

    def _open_settings_and_reload(self):
        prev_host = self.addon.getSettingString("core_host")
        prev_port = self._safe_int_setting("core_port", 9330)
        prev_auto = self.addon.getSettingBool("auto_discover")

        self.addon.openSettings()
        self._load_settings()
        self._wf_last_rendered_key = None
        self._apply_static_props()

        new_host = self.addon.getSettingString("core_host")
        new_port = self._safe_int_setting("core_port", 9330)
        new_auto = self.addon.getSettingBool("auto_discover")
        needs_reconnect = (new_host != prev_host) or (new_port != prev_port) or (new_auto != prev_auto)

        self.client.update_config(
            display_name=self.addon.getSettingString("display_name") or "Kodi (1080p)",
            auto_discover=new_auto,
            manual_host=new_host,
            manual_port=new_port,
            auto_follow_playing=self.addon.getSettingBool("auto_follow_playing"),
            reconnect=needs_reconnect,
        )
        self._dirty_event.set()

    # ------------------------------------------------------------------
    # Async Artwork & Slideshow Callbacks
    # ------------------------------------------------------------------
    def _on_album_art_ready(self, image_key, cover_path, bg_path):
        with self._ui_lock:
            self._pending_album_art = (image_key, cover_path, bg_path)
        self._dirty_event.set()

    def _on_artist_art_ready(self, result):
        with self._ui_lock:
            self._pending_artist_art = result
        self._dirty_event.set()

    def _request_artist_at_index(self, keys, index):
        if not keys:
            self._set_prop("ArtistVisible", "false")
            return
        idx = index % len(keys)
        self._artist_index = idx
        self._next_artist_switch_at = time.monotonic() + self.artist_slideshow_sec
        self.image_cache.request_artist_art(
            self.client, keys[idx], self._on_artist_art_ready
        )

    # ------------------------------------------------------------------
    # Waveform Direct Rendering (Zero Cache Collision)
    # ------------------------------------------------------------------
    def _cleanup_waveform_files(self):
        for path in self._wf_files:
            try:
                if os.path.isfile(path):
                    os.remove(path)
            except OSError:
                pass
        self._wf_files.clear()

    def _update_waveform_control(self, waveform, waveform_id, progress_frac):
        """Render 1080p waveform PNG to a rolling filename and push to ControlImage 310."""
        frac = max(0.0, min(1.0, float(progress_frac)))
        split_px = (int(round(1075 * frac)) // 2) * 2
        cache_key = (waveform_id, split_px, self.theme)
        if cache_key == self._wf_last_rendered_key:
            return True

        from waveform import compute_bar_heights, render_waveform_png_bytes

        if self.waveform_renderer._waveform_id != waveform_id or self.waveform_renderer._bar_heights is None:
            self.waveform_renderer._bar_heights = compute_bar_heights(waveform, width=1075, height=44)
            self.waveform_renderer._waveform_id = waveform_id

        png_bytes = render_waveform_png_bytes(
            self.waveform_renderer._bar_heights,
            frac,
            width=1075,
            height=44,
            theme=self.theme,
        )
        if not png_bytes:
            return False

        self._wf_seq += 1
        out_path = os.path.join(self.cache_dir, f"wf_{self._wf_seq}.png")
        tmp_path = out_path + ".tmp"
        try:
            with open(tmp_path, "wb") as fh:
                fh.write(png_bytes)
            os.replace(tmp_path, out_path)
            ctrl = self.getControl(CTRL_WAVEFORM_IMAGE)
            ctrl.setImage(out_path, False)
            self._wf_last_rendered_key = cache_key
            self._wf_files.append(out_path)
            while len(self._wf_files) > 2:
                stale = self._wf_files.pop(0)
                try:
                    if os.path.isfile(stale):
                        os.remove(stale)
                except OSError:
                    pass
            return True
        except Exception as exc:
            _kodi_log(f"Waveform render failed: {exc}", "debug")
            return False

    # ------------------------------------------------------------------
    # 10 Hz Render Loop (Smooth Lyrics + Waveform + Slideshow + Clock)
    # ------------------------------------------------------------------
    def _render_loop(self):
        monitor = xbmc.Monitor()
        while not self._stop_event.is_set() and not monitor.abortRequested():
            try:
                self._render_frame()
            except Exception as exc:
                _kodi_log(f"Render frame error: {exc}", "warning")
            # Wake immediately on Roon events, otherwise tick at 10 Hz for smooth lyrics
            self._dirty_event.wait(timeout=0.10)
            self._dirty_event.clear()

        if monitor.abortRequested() and not self._stop_event.is_set():
            try:
                super().close()
            except Exception:
                pass

    def _render_frame(self):
        now = time.monotonic()

        # Expire transient toast
        with self._ui_lock:
            if self._toast_expires_at > 0 and now >= self._toast_expires_at:
                self._toast_expires_at = 0.0
                self._set_prop("ToastText", "")

            album_ready = self._pending_album_art
            self._pending_album_art = None
            artist_ready = self._pending_artist_art
            self._pending_artist_art = None

        if album_ready is not None:
            img_key, cover_path, bg_path = album_ready
            if img_key == self._current_album_key:
                self._set_prop("AlbumArt", cover_path or "album_default.png")
                self._set_prop("BgAlbumArt", bg_path or "")

        if artist_ready is not None:
            if self.show_artist_art and artist_ready.main_path:
                if artist_ready.is_portrait_or_4by3:
                    self._set_prop("ArtistPortrait", "true")
                    self._set_prop("ArtistArtBlur", artist_ready.blurred_path or "")
                    self._set_prop("ArtistArtFit", artist_ready.main_path)
                else:
                    self._set_prop("ArtistPortrait", "false")
                    self._set_prop("ArtistArtWide", artist_ready.main_path)
                self._set_prop("ArtistVisible", "true")
            else:
                self._set_prop("ArtistVisible", "false")

        snap = self.client.get_active_snapshot()
        zone = snap["zone"]
        np = (zone.get("now_playing") if zone else None) or None

        if snap["status"] != "paired" or zone is None or np is None:
            self._render_idle(snap, zone)
            return

        # Active playback / now playing
        self._set_prop("Mode", "playing")
        is_active = zone.get("state") in ("playing", "loading")
        self._set_screensaver_inhibit(is_active)

        # Metadata lines (Roon 2-line and 3-line support)
        two_line = np.get("two_line") or {}
        three_line = np.get("three_line") or {}
        if self.metadata_lines == 3 and three_line:
            line1 = three_line.get("line1") or two_line.get("line1") or ""
            line2 = three_line.get("line2") or two_line.get("line2") or ""
            line3 = three_line.get("line3") or ""
        else:
            line1 = two_line.get("line1") or three_line.get("line1") or ""
            line2 = two_line.get("line2") or three_line.get("line2") or ""
            line3 = ""

        self._set_prop("Line1", line1)
        self._set_prop("Line2", line2)
        self._set_prop("Line3", line3)

        # Zone + State badge
        state_map = {
            "playing": self._tr(32108),
            "paused": self._tr(32107),
            "loading": self._tr(32109),
            "stopped": self._tr(32110),
        }
        zone_name = zone.get("display_name") or ""
        state_label = state_map.get(zone.get("state", ""), "")
        badge = f"{zone_name}  •  {state_label}" if (zone_name and state_label) else zone_name
        self._set_prop("ZoneBadge", badge)

        # Album Art update
        album_key = np.get("image_key")
        if album_key != self._current_album_key:
            self._current_album_key = album_key
            if album_key:
                self.image_cache.request_album_art(
                    self.client, album_key, self._on_album_art_ready
                )
            else:
                self._set_prop("AlbumArt", "album_default.png")
                self._set_prop("BgAlbumArt", "")

        # Artist Photo Slideshow
        artist_keys = list(np.get("artist_image_keys") or [])
        if not self.show_artist_art or not artist_keys:
            if self._current_artist_keys:
                self._current_artist_keys = []
            self._set_prop("ArtistVisible", "false")
        else:
            if artist_keys != self._current_artist_keys:
                self._current_artist_keys = artist_keys
                self._request_artist_at_index(artist_keys, 0)
            elif len(artist_keys) > 1 and now >= self._next_artist_switch_at:
                self._request_artist_at_index(artist_keys, self._artist_index + 1)

        # Progress & Waveform
        seek_pos = snap["seek_position"]
        length = np.get("length")
        self._set_prop("ElapsedTime", format_seconds(seek_pos))
        self._set_prop("TotalTime", format_seconds(length))

        pct = 0.0
        if seek_pos is not None and length and float(length) > 0:
            pct = max(0.0, min(100.0, (float(seek_pos) / float(length)) * 100.0))

        waveform = snap["waveform"]
        if self.show_waveform and waveform and length:
            rendered = self._update_waveform_control(
                waveform, snap["waveform_id"], pct / 100.0
            )
            self._set_prop("WaveformVisible", "true" if rendered else "false")
            self._set_prop("ProgressVisible", "false" if rendered else "true")
        else:
            self._set_prop("WaveformVisible", "false")
            has_progress = seek_pos is not None and length is not None and float(length) > 0
            self._set_prop("ProgressVisible", "true" if has_progress else "false")
            if has_progress:
                try:
                    ctrl_id = CTRL_PROGRESS_DARK if self.theme == "dark" else CTRL_PROGRESS_LIGHT
                    self.getControl(ctrl_id).setPercent(pct)
                except Exception:
                    pass

        # Synchronized LRC Lyrics
        lstate = compute_lyrics_state(
            snap["lyrics_entries"],
            seek_pos,
            enabled=snap["lyrics_enabled"],
        )
        self._set_prop("LyricsVisible", "true" if lstate.visible else "false")
        self._set_prop("LyricsCountdown", "true" if lstate.countdown_active else "false")
        self._set_prop("CountdownStep", str(lstate.countdown_step) if lstate.countdown_step else "")
        self._set_prop("LyricPrev2", lstate.prev2)
        self._set_prop("LyricPrev1", lstate.prev1)
        self._set_prop("LyricCurrent", lstate.current)
        self._set_prop("LyricNext1", lstate.next1)
        self._set_prop("LyricNext2", lstate.next2)
        hint_visible = snap["lyrics_enabled"] and lstate.has_lyrics and not lstate.visible
        self._set_prop("LyricsHintIcon", "true" if hint_visible else "false")

        if lstate.visible and snap["lrc_key"] and not snap["lyrics_view_reported"]:
            self.client.mark_lyrics_viewed(snap["zone_id"], snap["lrc_key"])

    def _render_idle(self, snap, zone):
        self._set_prop("Mode", "idle")
        self._set_prop("LyricsVisible", "false")
        self._set_prop("LyricsHintIcon", "false")
        self._set_screensaver_inhibit(False)

        status = snap["status"]
        if status in ("searching", "connecting", "disconnected", "not_found"):
            self._current_album_key = None
            self._current_artist_keys = []
            self._wf_last_rendered_key = None
        if status == "searching":
            title = self._tr(32100)
            subtitle = ""
        elif status == "connecting":
            title = self._tr(32101).format(snap["core_host"] or "", snap["core_port"] or "")
            subtitle = ""
        elif status == "not_found":
            title = self._tr(32104)
            subtitle = ""
        elif status == "disconnected":
            title = self._tr(32105)
            subtitle = ""
        elif zone is not None:
            title = self._tr(32106).format(zone.get("display_name") or "Roon")
            subtitle = self._tr(32103).format(snap["display_name"])
        else:
            title = self._tr(32102).format(snap["core_name"] or "Roon Core")
            subtitle = self._tr(32103).format(snap["display_name"])

        self._set_prop("IdleTitle", title)
        self._set_prop("IdleSubtitle", subtitle)


def run_display():
    """Create and run the modal 1080p Roon Web Display WindowXML."""
    addon = xbmcaddon.Addon(ADDON_ID)
    addon_path = addon.getAddonInfo("path")
    window = RoonDisplayWindow(
        "roon_display.xml",
        addon_path,
        "Default",
        "1080i",
    )
    try:
        window.doModal()
    finally:
        del window
