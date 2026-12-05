# -*- coding: utf-8 -*-
"""Kodi modal remote-capture window & JSON-RPC setting reader for Yatse/Kore/CEC Kiosk exit."""

import json
import os
import threading

import xbmc
import xbmcgui

from kiosk import terminate_kiosk_process

ACTION_PREVIOUS_MENU = getattr(xbmcgui, "ACTION_PREVIOUS_MENU", 10)
ACTION_STOP = getattr(xbmcgui, "ACTION_STOP", 13)
ACTION_NAV_BACK = getattr(xbmcgui, "ACTION_NAV_BACK", 92)


def read_kodi_rpc_config(addon_path):
    """Query Kodi's active HTTP web server & EventServer settings for the RPi4 GBM Yatse bridge."""
    config = {
        "http_port": 8080,
        "es_port": 9777,
        "username": "",
        "password": "",
        "bridge_script": os.path.join(addon_path, "resources", "lib", "yatse_bridge.py"),
    }

    def _get_setting(setting_name, default):
        try:
            raw = xbmc.executeJSONRPC(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "method": "Settings.GetSettingValue",
                        "params": {"setting": setting_name},
                        "id": 1,
                    }
                )
            )
            parsed = json.loads(raw or "{}")
            val = (parsed.get("result") or {}).get("value")
            return default if val is None else val
        except Exception:
            return default

    try:
        config["http_port"] = int(_get_setting("services.webserverport", 8080))
    except (TypeError, ValueError):
        config["http_port"] = 8080

    try:
        config["es_port"] = int(_get_setting("services.esport", 9777))
    except (TypeError, ValueError):
        config["es_port"] = 9777

    config["username"] = str(_get_setting("services.webserverusername", "") or "")
    config["password"] = str(_get_setting("services.webserverpassword", "") or "")
    return config


class KioskRemoteWindow(xbmcgui.WindowDialog):
    """Modal Kodi dialog active behind Chromium Kiosk so Yatse/Kore/CEC Back/Home/Stop closes Chromium."""

    def __init__(self, proc):
        super().__init__()
        self._proc = proc
        self._stop_evt = threading.Event()
        self._watcher = threading.Thread(target=self._watch_process, name="RoonKioskWatch", daemon=True)

    def start_watching(self):
        self._watcher.start()

    def _watch_process(self):
        monitor = xbmc.Monitor()
        while not self._stop_evt.is_set() and not monitor.abortRequested():
            if self._proc.poll() is not None:
                self._stop_evt.set()
                try:
                    self.close()
                except Exception:
                    pass
                return
            self._stop_evt.wait(timeout=0.15)

        if monitor.abortRequested():
            terminate_kiosk_process(self._proc)
            try:
                self.close()
            except Exception:
                pass

    def onAction(self, action):
        aid = action.getId()
        if aid in (ACTION_NAV_BACK, ACTION_PREVIOUS_MENU, ACTION_STOP):
            self._stop_evt.set()
            terminate_kiosk_process(self._proc)
            self.close()

    def stop(self):
        self._stop_evt.set()
        terminate_kiosk_process(self._proc)


def wait_for_kiosk_with_remote(proc):
    """Keep Kodi listening for Yatse/Kore/CEC Back/Home/Stop while Chromium Kiosk runs."""
    win = KioskRemoteWindow(proc)
    win.start_watching()
    try:
        win.doModal()
    finally:
        win.stop()
        del win
