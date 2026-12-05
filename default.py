# -*- coding: utf-8 -*-
"""Entry point for Roon Web Display (1080p Direct Chromium Kiosk + Native Kodi WindowXML)."""

import os
import sys

import xbmc
import xbmcaddon
import xbmcgui
import xbmcvfs

ADDON_ID = "script.roon.webdisplay"
ADDON = xbmcaddon.Addon(ADDON_ID)
ADDON_PATH = ADDON.getAddonInfo("path")
LIB_PATH = os.path.join(ADDON_PATH, "resources", "lib")
if LIB_PATH not in sys.path:
    sys.path.insert(0, LIB_PATH)

from gui import run_display  # noqa: E402
from kiosk import launch_kiosk, resolve_display_url  # noqa: E402
from kiosk_remote import read_kodi_rpc_config, wait_for_kiosk_with_remote  # noqa: E402


def _log(msg, level="info"):
    lvl = {
        "debug": xbmc.LOGDEBUG,
        "info": xbmc.LOGINFO,
        "warning": xbmc.LOGWARNING,
        "error": xbmc.LOGERROR,
    }.get(level, xbmc.LOGINFO)
    xbmc.log(f"[{ADDON_ID}] {msg}", lvl)


def _translate_path(path):
    if hasattr(xbmcvfs, "translatePath"):
        return xbmcvfs.translatePath(path)
    return xbmc.translatePath(path)


def _safe_int(addon, key, default):
    try:
        return int(addon.getSettingInt(key))
    except Exception:
        try:
            return int(addon.getSetting(key) or default)
        except Exception:
            return default


def run_kiosk_mode(addon):
    """Resolve Roon Web Display URL and launch original 1080p Roon page in Chromium Kiosk."""
    profile_dir = _translate_path(addon.getAddonInfo("profile"))
    os.makedirs(profile_dir, exist_ok=True)
    state_path = os.path.join(profile_dir, "state.json")
    ext_dir = os.path.join(ADDON_PATH, "resources", "kiosk_ext")

    tr = addon.getLocalizedString
    dialog = xbmcgui.Dialog()

    while True:
        manual_host = addon.getSettingString("core_host")
        manual_port = _safe_int(addon, "core_port", 9330)
        auto_discover = addon.getSettingBool("auto_discover")

        xbmcgui.Dialog().notification(
            "Roon Web Display",
            tr(32100) if not manual_host else tr(32146),
            os.path.join(ADDON_PATH, "resources", "icon.png"),
            2500,
            False,
        )

        url = resolve_display_url(
            manual_host=manual_host,
            manual_port=manual_port,
            auto_discover=auto_discover,
            state_path=state_path,
            timeout=3.5,
            logger=_log,
        )

        if not url:
            choice = dialog.select(
                tr(32141),
                [tr(32142), tr(32143), tr(32147)],
            )
            if choice == 0:
                addon.openSettings()
                continue
            if choice == 1:
                run_display()
            return

        _log(f"Opening original Roon Web Display URL in 1080p Kiosk: {url}", "info")

        inhibit = addon.getSettingBool("inhibit_screensaver")
        if inhibit:
            try:
                xbmc.executebuiltin("InhibitScreensaver(true)")
            except Exception:
                pass

        try:
            ok, status, detail = launch_kiosk(
                url=url,
                profile_dir=profile_dir,
                extension_dir=ext_dir,
                custom_browser=addon.getSettingString("kiosk_browser_path"),
                extra_args=addon.getSettingString("kiosk_extra_args"),
                inhibit_blanking=inhibit,
                linux_browser_user=addon.getSettingString("kiosk_linux_user"),
                gbm_handoff=addon.getSettingBool("kiosk_gbm_handoff"),
                kodi_relaunch_cmd=addon.getSettingString("kiosk_relaunch_cmd") or "kodi-standalone",
                kodi_rpc_config=read_kodi_rpc_config(ADDON_PATH),
                wait_callback=wait_for_kiosk_with_remote,
                on_quit_kodi=lambda: xbmc.executebuiltin("Quit"),
                logger=_log,
            )
        finally:
            if inhibit:
                try:
                    xbmc.executebuiltin("InhibitScreensaver(false)")
                except Exception:
                    pass

        if ok:
            _log(f"Kiosk session finished ({status})", "info")
            return

        _log(f"Kiosk launch returned status={status}: {detail}", "warning")
        if status == "no_browser":
            if dialog.yesno("Roon Web Display", tr(32144)):
                run_display()
            return
        if status == "no_display_server":
            if dialog.yesno("Roon Web Display", tr(32145)):
                run_display()
            return

        dialog.notification(
            "Roon Web Display",
            detail or "Kiosk launch failed",
            xbmcgui.NOTIFICATION_ERROR,
            4000,
        )
        return


def main():
    addon = xbmcaddon.Addon(ADDON_ID)
    mode = _safe_int(addon, "display_mode", 0)
    if mode == 0:
        _log("Launching Direct Original Roon Web Display (Chromium Kiosk 1080p)", "info")
        run_kiosk_mode(addon)
    else:
        _log("Launching Native 1080p Kodi WindowXML Roon Web Display", "info")
        run_display()


if __name__ == "__main__":
    main()
