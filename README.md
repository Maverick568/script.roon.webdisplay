# Roon Web Display for Kodi

Show Roon's Now Playing screen on the device running Kodi. The add-on offers two 1080p display modes.

- **Original Roon Page** opens Roon's built-in Web Display in a full-screen Chromium kiosk.
- **Native Kodi UI** renders the display inside Kodi. It can show album art, artist photos, waveforms and timed lyrics when available.

## Install

1. Download the [Kodi installation ZIP](https://github.com/Maverick568/script.roon.webdisplay/releases/download/v1.2.1/script.roon.webdisplay-1.2.1.zip) from the release assets.
2. In Kodi, open **Add-ons → Install from zip file** and select the ZIP. If Kodi prompts you, enable **Unknown sources** under **Settings → System → Add-ons**, then return to the installer. [Kodi installation guide](https://kodi.wiki/view/Archive:Install_add-ons_from_zip_files)
3. Open **Roon Web Display** from **Program add-ons**. Choose your preferred **Display Mode** in the add-on settings.

## Connect to Roon

Keep Kodi and Roon Server on the same local network for automatic discovery. If discovery fails, copy the Web Display link from **Roon → Settings → Displays** and paste it into **Roon Core IP or Web Display URL** in Kodi. You can also enter the server's IP address and set **Roon Core Display Port** separately. If you enter the full Web Display URL, include the `/display/` path.

- **Original Roon Page** requires an installed browser. The add-on looks for Chromium, Chrome or Edge, depending on the platform. You can set **Browser Executable Path** manually. Once the kiosk opens, choose the web display from the Roon playback zone's **Displays** menu. [Roon Displays guide](https://help.roonlabs.com/portal/en/kb/articles/displays)
- **Native Kodi UI** runs without a browser. Select the display in Roon or press **OK** in Kodi to choose a playback zone. The default display name is **Kodi (1080p)**.

## Chromium on Linux and moOde

When Kodi runs as a regular Linux user, Chromium runs under the same account. If Kodi runs as `root`, the add-on uses the owner of Kodi's `HOME` directory when that directory is a non-root user's registered home. To select a different local non-root account, set **Connection → Linux Chromium account** in the add-on settings. The selected account needs a writable home directory. This launch path uses `sudo` to switch accounts and keeps Chromium's sandbox enabled.

On a standalone Raspberry Pi 4 setup using GBM/DRM, **RPi4 GBM Mode** temporarily closes Kodi so `xinit` can start X11 and open the kiosk. On the moOde setup with `kodi22.service`, systemd brings Kodi back when the kiosk closes. The generic GBM handoff uses **Kodi Relaunch Command**. Root-run GBM setups also need `xhost` to grant the Chromium account access to the temporary X11 session.

## Troubleshooting

- **The kiosk opens, but no track appears.** Start playback in Roon and select the web display for that playback zone.
- **Kodi comes back immediately.** Check the Kodi log and, for the GBM handoff on Linux, `/tmp/roon_kiosk_xinit.log`. Confirm that the browser is installed and that the configured Linux account can write to its home directory.

## License

[MIT](LICENSE.txt)
