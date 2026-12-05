# -*- coding: utf-8 -*-
"""Direct 1080p Chromium Kiosk launcher for original Roon Web Display (RPi4 moOde / Linux / Windows / macOS)."""

import json
import os
import platform
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import time
import urllib.parse

from sood import discover_cores, parse_core_endpoint


def build_display_url(raw_host="", default_port=9330, discovered_host=None, discovered_port=None):
    """Build exact Roon Web Display URL (http://<host>:<port>/display/) preserving custom paths."""
    raw = (raw_host or "").strip()
    if raw and "://" in raw:
        parsed = urllib.parse.urlparse(raw)
        if parsed.hostname:
            port = parsed.port or int(default_port or 9330)
            path = parsed.path or "/display/"
            if path == "/":
                path = "/display/"
            scheme = parsed.scheme if parsed.scheme in ("http", "https") else "http"
            url = f"{scheme}://{parsed.hostname}:{port}{path}"
            if parsed.query:
                url += f"?{parsed.query}"
            return url

    host, port = parse_core_endpoint(raw, default_port)
    if host:
        return f"http://{host}:{port}/display/"

    if discovered_host and discovered_port:
        return f"http://{discovered_host}:{int(discovered_port)}/display/"

    return ""


def resolve_display_url(
    manual_host="",
    manual_port=9330,
    auto_discover=True,
    state_path=None,
    timeout=3.5,
    logger=None,
):
    """Resolve the Roon Web Display URL using manual config, SOOD auto-discovery, or saved cache."""
    log = logger or (lambda msg, level="info": None)

    direct = build_display_url(manual_host, manual_port)
    if direct:
        return direct

    saved = {}
    if state_path and os.path.isfile(state_path):
        try:
            with open(state_path, "r", encoding="utf-8") as fh:
                saved = json.load(fh) or {}
        except (OSError, ValueError):
            saved = {}

    if auto_discover:
        log("Searching for Roon Core via SOOD (UDP 9003) for Kiosk URL...", "info")
        cores = discover_cores(timeout=timeout)
        if cores:
            chosen = cores[0]
            paired_id = saved.get("paired_core_id")
            if paired_id:
                for c in cores:
                    if c.unique_id == paired_id:
                        chosen = c
                        break
            log(f"SOOD found Roon Core '{chosen.name}' at {chosen.host}:{chosen.port}", "info")
            _save_last_core(state_path, saved, chosen.host, chosen.port)
            return build_display_url(discovered_host=chosen.host, discovered_port=chosen.port)

    if saved.get("last_host") and saved.get("last_port"):
        log(f"Using cached Roon Core {saved['last_host']}:{saved['last_port']}", "info")
        return build_display_url(
            discovered_host=saved["last_host"],
            discovered_port=saved["last_port"],
        )

    return ""


def _save_last_core(state_path, existing, host, port):
    if not state_path:
        return
    try:
        data = dict(existing or {})
        data["last_host"] = host
        data["last_port"] = int(port)
        os.makedirs(os.path.dirname(state_path), exist_ok=True)
        tmp = state_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2)
        os.replace(tmp, state_path)
    except OSError:
        pass


def detect_browser_binary(custom_path=""):
    """Locate Chromium / Chrome / Edge binary across RPi4 moOde, Linux, Windows, and macOS."""
    custom = (custom_path or "").strip()
    if custom:
        found = shutil.which(custom) or (custom if os.path.isfile(custom) else None)
        if found:
            return found

    system = platform.system().lower()
    if system == "linux":
        candidates = [
            "chromium",
            "chromium-browser",
            "/usr/bin/chromium",
            "/usr/bin/chromium-browser",
            "google-chrome",
            "google-chrome-stable",
            "/usr/bin/google-chrome",
            "brave-browser",
        ]
        for cand in candidates:
            if os.path.isabs(cand):
                if os.path.isfile(cand) and os.access(cand, os.X_OK):
                    return cand
            else:
                path = shutil.which(cand)
                if path:
                    return path
        return None

    if system == "windows":
        candidates = [
            "msedge",
            "chrome",
            "chromium",
            r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        ]
        for cand in candidates:
            if os.path.isabs(cand):
                if os.path.isfile(cand):
                    return cand
            else:
                path = shutil.which(cand)
                if path:
                    return path
        return None

    if system == "darwin":
        candidates = [
            "/Applications/Chromium.app/Contents/MacOS/Chromium",
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
        ]
        for cand in candidates:
            if os.path.isfile(cand):
                return cand
        return None

    return None


def is_open_source_chromium(binary_path):
    """Return True for open-source Chromium builds where --load-extension works reliably."""
    name = os.path.basename(binary_path or "").lower()
    return "chromium" in name


def build_chromium_command(
    browser_bin,
    url,
    profile_dir,
    extension_dir=None,
    width=1920,
    height=1080,
    extra_args="",
):
    """Build exact 1080p fullscreen kiosk command-line list for Chromium/Chrome/Edge."""
    name = os.path.basename(browser_bin).lower()
    cmd = [browser_bin]

    if "msedge" in name:
        cmd.extend(["--kiosk", url, "--edge-kiosk-type=fullscreen"])
    else:
        cmd.append("--kiosk")

    cmd.extend(
        [
            f"--window-size={int(width)},{int(height)}",
            "--window-position=0,0",
            "--force-device-scale-factor=1",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-infobars",
            "--disable-session-crashed-bubble",
            "--disable-features=TranslateUI",
            "--overscroll-history-navigation=0",
            "--autoplay-policy=no-user-gesture-required",
            "--check-for-update-interval=31536000",
            "--enable-features=OverlayScrollbar",
            f"--user-data-dir={profile_dir}",
        ]
    )

    if extension_dir and os.path.isdir(extension_dir) and is_open_source_chromium(browser_bin):
        cmd.append(f"--load-extension={extension_dir}")
        cmd.append(f"--disable-extensions-except={extension_dir}")

    if extra_args and extra_args.strip():
        try:
            cmd.extend(shlex.split(extra_args))
        except ValueError:
            cmd.extend(extra_args.split())

    if "msedge" not in name:
        cmd.append(url)

    return cmd


def detect_linux_display_env(env=None):
    """Detect whether X11 or Wayland is currently active on Linux/RPi4.

    Returns:
        ('x11', display_str) | ('wayland', wayland_str) | ('gbm', None)
    """
    env = os.environ if env is None else env
    if env.get("WAYLAND_DISPLAY"):
        return "wayland", env["WAYLAND_DISPLAY"]
    if env.get("DISPLAY"):
        return "x11", env["DISPLAY"]
    # On moOde audio RPi4, localdisplay.service often runs X11 on :0 even if Kodi's env lacks DISPLAY
    if os.path.exists("/tmp/.X11-unix/X0"):
        return "x11", ":0"
    return "gbm", None


def terminate_kiosk_process(proc, timeout=2.5):
    """Terminate a launched Chromium/Edge process cleanly (including POSIX process group)."""
    if proc is None or proc.poll() is not None:
        return
    try:
        if os.name == "posix":
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
            except Exception:
                proc.terminate()
        else:
            proc.terminate()
        proc.wait(timeout=timeout)
    except Exception:
        try:
            if os.name == "posix":
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                except Exception:
                    proc.kill()
            else:
                proc.kill()
            proc.wait(timeout=1.5)
        except Exception:
            pass


def resolve_linux_browser_account(configured_user):
    import pwd

    name = (configured_user or "").strip()
    if name:
        try:
            account = pwd.getpwnam(name)
        except KeyError:
            raise ValueError(f"Unknown Linux Chromium account: {name}")
    else:
        home = os.environ.get("HOME") or "/root"
        try:
            account = pwd.getpwuid(os.stat(home).st_uid)
        except (KeyError, OSError):
            account = None
        if not account or account.pw_uid == 0 or not os.path.isdir(account.pw_dir) or not os.path.samefile(home, account.pw_dir):
            raise ValueError("Set the Linux Chromium account in the add-on settings.")
    if account.pw_uid == 0 or not os.path.isabs(account.pw_dir) or not os.path.isdir(account.pw_dir):
        raise ValueError("Chromium requires a non-root account with an existing home directory.")
    return account


def build_gbm_xinit_handoff_script(
    chromium_cmd,
    kodi_relaunch_cmd="kodi-standalone",
    force_1080p=True,
    disable_blanking=True,
    kodi_rpc_config=None,
    browser_user=None,
):
    """Generate a bash script that waits for Kodi to exit, runs 1080p Chromium via xinit + Yatse bridge, then relaunches Kodi."""
    quoted_chromium = " ".join(shlex.quote(arg) for arg in chromium_cmd)
    blanking_block = (
        "xset s off 2>/dev/null || true\n"
        "xset -dpms 2>/dev/null || true\n"
        "xset s noblank 2>/dev/null || true\n"
        if disable_blanking
        else ""
    )
    xrandr_block = (
        'if command -v xrandr >/dev/null 2>&1; then\n'
        '    OUT=$(xrandr --query | awk \'/ connected/{print $1; exit}\')\n'
        '    [ -n "$OUT" ] && xrandr --output "$OUT" --mode 1920x1080 2>/dev/null || true\n'
        'fi\n'
        if force_1080p
        else ""
    )

    grant_display = f"xhost {shlex.quote('+SI:localuser:' + browser_user)} || exit 1\n" if browser_user else ""
    inner_xinit = (
        "#!/bin/bash\n"
        f"{blanking_block}"
        f"{xrandr_block}"
        f"{grant_display}"
        f"exec {quoted_chromium}\n"
    )

    rpc = kodi_rpc_config or {}
    bridge_script = rpc.get("bridge_script") or ""
    http_port = int(rpc.get("http_port", 8080) or 8080)
    es_port = int(rpc.get("es_port", 9777) or 9777)
    rpc_user = rpc.get("username") or ""
    rpc_pass = rpc.get("password") or ""

    if bridge_script:
        bridge_cmd = " ".join(
            shlex.quote(x)
            for x in [
                "python3",
                bridge_script,
                "--http-port",
                str(http_port),
                "--es-port",
                str(es_port),
                "--user",
                rpc_user,
                "--password",
                rpc_pass,
                "--pid-file",
            ]
        )
        bridge_start = (
            'PID_FILE="/tmp/roon_kiosk_xinit.pid"\n'
            'rm -f "$PID_FILE"\n'
            f'{bridge_cmd} "$PID_FILE" >/tmp/roon_yatse_bridge.log 2>&1 &\n'
            'BRIDGE_PID=$!\n'
        )
        bridge_stop = (
            'kill "$BRIDGE_PID" 2>/dev/null || true\n'
            'wait "$BRIDGE_PID" 2>/dev/null || true\n'
            'rm -f "$PID_FILE"\n'
        )
        xinit_run = (
            'setsid xinit "$INNER_SCRIPT" -- :0 -nocursor >/tmp/roon_kiosk_xinit.log 2>&1 &\n'
            'XINIT_PID=$!\n'
            'echo "$XINIT_PID" > "$PID_FILE"\n'
            'wait "$XINIT_PID" || true\n'
        )
    else:
        bridge_start = ""
        bridge_stop = ""
        xinit_run = 'xinit "$INNER_SCRIPT" -- :0 -nocursor 2>/tmp/roon_kiosk_xinit.log || true\n'

    handoff_script = (
        "#!/bin/bash\n"
        "# Generated by script.roon.webdisplay for RPi4 moOde GBM <-> X11 Chromium Kiosk handoff\n"
        "set -u\n"
        "INNER_SCRIPT=\"$1\"\n"
        "RELAUNCH_CMD=\"$2\"\n"
        "\n"
        "# Wait for Kodi to release DRM/HDMI and JSON-RPC port\n"
        "for _ in $(seq 1 40); do\n"
        "    if ! pgrep -x kodi.bin >/dev/null 2>&1 && ! pgrep -f '/kodi-gbm' >/dev/null 2>&1; then\n"
        "        break\n"
        "    fi\n"
        "    sleep 0.25\n"
        "done\n"
        "sleep 0.4\n"
        "\n"
        f"{bridge_start}"
        "# Run 1080p Chromium Kiosk inside minimal X11 via xinit\n"
        f"{xinit_run}"
        f"{bridge_stop}"
        "\n"
        "# Cleanly relaunch Kodi after user presses Esc/Back or Yatse Back/Home/Stop\n"
        "sleep 0.4\n"
        "if [ -n \"$RELAUNCH_CMD\" ]; then\n"
        "    nohup bash -lc \"$RELAUNCH_CMD\" >/dev/null 2>&1 &\n"
        "elif command -v kodi-standalone >/dev/null 2>&1; then\n"
        "    nohup kodi-standalone >/dev/null 2>&1 &\n"
        "elif command -v kodi >/dev/null 2>&1; then\n"
        "    nohup kodi >/dev/null 2>&1 &\n"
        "fi\n"
    )
    return handoff_script, inner_xinit


def launch_kiosk(
    url,
    profile_dir,
    extension_dir=None,
    custom_browser="",
    extra_args="",
    inhibit_blanking=True,
    gbm_handoff=True,
    kodi_relaunch_cmd="kodi-standalone",
    kodi_rpc_config=None,
    wait_callback=None,
    on_quit_kodi=None,
    logger=None,
    linux_browser_user="",
):
    """Launch original Roon Web Display in fullscreen 1080p Chromium Kiosk.

    Returns tuple (ok: bool, status_code: str, detail: str).
    status_code values:
      - 'ok': browser ran and exited cleanly back to Kodi
      - 'handoff': RPi4 GBM handoff started (Kodi should quit; script will relaunch Kodi after Chromium exits)
      - 'no_browser': Chromium/Chrome/Edge not installed
      - 'no_display_server': Linux GBM without xinit or handoff disabled
      - 'error': launch failure
    """
    log = logger or (lambda msg, level="info": None)

    browser_bin = detect_browser_binary(custom_browser)
    if not browser_bin:
        return False, "no_browser", "Chromium / Chrome / Edge binary not found"

    kiosk_profile = os.path.join(profile_dir, "kiosk_profile")
    managed_kodi = False
    account = None
    if platform.system() == "Linux" and os.geteuid() == 0:
        try:
            account = resolve_linux_browser_account(linux_browser_user)
            with open("/proc/self/cgroup", encoding="utf-8") as groups:
                managed_kodi = "/system.slice/kodi22.service" in groups.read()
            kiosk_profile = os.path.join(account.pw_dir, ".local", "share", "roon-webdisplay", "chromium")
            as_user = ["/usr/bin/sudo", "-n", "-H", "-u", account.pw_name, "--"]
            subprocess.run(as_user + ["mkdir", "-p", "-m", "700", kiosk_profile], check=True)
        except (OSError, ValueError, subprocess.CalledProcessError) as exc:
            return False, "error", str(exc)
    else:
        os.makedirs(kiosk_profile, exist_ok=True)

    cmd = build_chromium_command(
        browser_bin=browser_bin,
        url=url,
        profile_dir=kiosk_profile,
        extension_dir=extension_dir,
        width=1920,
        height=1080,
        extra_args=extra_args,
    )

    system = platform.system().lower()
    env = dict(os.environ)

    if account:
        cmd = as_user + cmd

    if system == "linux":
        disp_mode, disp_val = detect_linux_display_env(env)
        log(f"Linux display server detected: {disp_mode} ({disp_val})", "info")

        if disp_mode == "x11":
            env["DISPLAY"] = disp_val
            if inhibit_blanking:
                for xset_cmd in (["xset", "s", "off"], ["xset", "-dpms"], ["xset", "s", "noblank"]):
                    try:
                        subprocess.run(xset_cmd, env=env, timeout=2, check=False)
                    except OSError:
                        pass
            # Ensure 1920x1080 output if xrandr is available
            try:
                out = subprocess.check_output(["xrandr", "--query"], env=env, timeout=2).decode("utf-8", "replace")
                for line in out.splitlines():
                    if " connected" in line:
                        output_name = line.split()[0]
                        subprocess.run(
                            ["xrandr", "--output", output_name, "--mode", "1920x1080"],
                            env=env,
                            timeout=2,
                            check=False,
                        )
                        break
            except Exception:
                pass

        elif disp_mode == "wayland":
            if "--ozone-platform" not in " ".join(cmd):
                cmd.insert(1, "--ozone-platform=wayland")

        elif disp_mode == "gbm":
            xinit_bin = shutil.which("xinit")
            if not gbm_handoff or not xinit_bin:
                return (
                    False,
                    "no_display_server",
                    "Kodi is running in GBM/DRM mode without X11/Wayland",
                )

            handoff_text, inner_text = build_gbm_xinit_handoff_script(
                chromium_cmd=cmd,
                kodi_relaunch_cmd=kodi_relaunch_cmd or "kodi-standalone",
                force_1080p=True,
                disable_blanking=inhibit_blanking,
                kodi_rpc_config=kodi_rpc_config,
                browser_user=account.pw_name if account else None,
            )
            if managed_kodi:
                handoff_text = handoff_text.partition("# Cleanly relaunch Kodi")[0]
            handoff_path = os.path.join(profile_dir, "roon_kiosk_handoff.sh")
            inner_path = os.path.join(profile_dir, "roon_kiosk_xinit.sh")
            try:
                with open(inner_path, "w", encoding="utf-8", newline="\n") as fh:
                    fh.write(inner_text)
                with open(handoff_path, "w", encoding="utf-8", newline="\n") as fh:
                    fh.write(handoff_text)
                os.chmod(inner_path, stat.S_IRWXU | stat.S_IRGRP | stat.S_IXGRP | stat.S_IROTH | stat.S_IXOTH)
                os.chmod(handoff_path, stat.S_IRWXU | stat.S_IRGRP | stat.S_IXGRP | stat.S_IROTH | stat.S_IXOTH)
            except OSError as exc:
                return False, "error", f"Failed writing GBM handoff script: {exc}"

            log(f"Starting RPi4 GBM -> xinit Chromium Kiosk + Yatse bridge handoff for {url}", "info")
            try:
                launch = ["/bin/bash", handoff_path, inner_path, kodi_relaunch_cmd or "kodi-standalone"]
                if managed_kodi:
                    launch = [
                        "/usr/bin/systemd-run", "--no-block", "--unit=roon-webdisplay-kiosk", "--collect",
                        "--property=ExecStartPre=/usr/bin/systemctl stop kodi22.service",
                        "--property=ExecStopPost=/usr/bin/systemctl --no-block start kodi22.service",
                    ] + launch
                    subprocess.run(launch, check=True)
                    return True, "handoff", url
                subprocess.Popen(
                    launch,
                    start_new_session=True,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            except OSError as exc:
                return False, "error", f"Failed spawning handoff process: {exc}"

            if on_quit_kodi:
                on_quit_kodi()
            return True, "handoff", url

    # Direct launch (Linux X11 / Wayland / Windows / macOS)
    log(f"Launching 1080p Kiosk browser: {' '.join(cmd)}", "info")
    try:
        popen_kwargs = {"env": env}
        if os.name == "posix":
            popen_kwargs["start_new_session"] = True
        proc = subprocess.Popen(cmd, **popen_kwargs)
        if wait_callback:
            wait_callback(proc)
            terminate_kiosk_process(proc)
        else:
            proc.wait()
        return True, "ok", url
    except OSError as exc:
        return False, "error", str(exc)
