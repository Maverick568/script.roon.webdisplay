# -*- coding: utf-8 -*-
"""Fast pure-Python 1080p paletted PNG renderer for Roon audio waveforms."""

import os
import struct
import zlib

# Palette colors: (unplayed_rgba, played_rgba)
THEME_COLORS = {
    "light": ((70, 68, 68, 95), (35, 33, 33, 245)),
    "dark": ((170, 175, 185, 90), (255, 255, 255, 245)),
}


def _png_chunk(chunk_type, data):
    return (
        struct.pack(">I", len(data))
        + chunk_type
        + data
        + struct.pack(">I", zlib.crc32(chunk_type + data) & 0xFFFFFFFF)
    )


def compute_bar_heights(waveform, width=1075, height=44, step=4, bar_width=2):
    """Precompute vertical half-heights per X column for a Roon waveform array."""
    if not waveform:
        return None
    n = len(waveform)
    if n == 0:
        return None

    half_heights = [0] * width
    max_half = max(1, (height // 2) - 1)
    for x in range(0, width, step):
        idx = int(round((x / float(width)) * n))
        if idx >= n:
            idx = n - 1
        try:
            val = float(waveform[idx])
        except (TypeError, ValueError):
            val = 0.0
        if val < 0.0:
            val = 0.0
        elif val > 1.0:
            val = 1.0
        bar_h = max(2, int(round(val * (height - 2))))
        half = min(max_half, max(1, bar_h // 2))
        for dx in range(bar_width):
            px = x + dx
            if px < width:
                half_heights[px] = half
    return half_heights


def render_waveform_png_bytes(
    bar_half_heights,
    progress_fraction,
    width=1075,
    height=44,
    theme="light",
):
    """Render an 8-bit paletted transparent PNG (PLTE + tRNS) in ~2-3ms."""
    if not bar_half_heights:
        return b""

    frac = max(0.0, min(1.0, float(progress_fraction)))
    split_x = int(round(width * frac))

    unplayed_rgba, played_rgba = THEME_COLORS.get(theme, THEME_COLORS["light"])
    cy = height // 2

    # Build filtered scanlines (filter type 0 per row)
    row_stride = width + 1
    raw = bytearray(row_stride * height)
    for y in range(height):
        dist = abs(y - cy)
        row_offset = y * row_stride + 1
        for x in range(width):
            bh = bar_half_heights[x]
            if bh > 0 and dist <= bh:
                raw[row_offset + x] = 2 if x < split_x else 1

    compressed = zlib.compress(bytes(raw), level=1)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 3, 0, 0, 0)
    plte = bytes(
        [
            0,
            0,
            0,
            unplayed_rgba[0],
            unplayed_rgba[1],
            unplayed_rgba[2],
            played_rgba[0],
            played_rgba[1],
            played_rgba[2],
        ]
    )
    trns = bytes([0, unplayed_rgba[3], played_rgba[3]])

    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"PLTE", plte)
        + _png_chunk(b"tRNS", trns)
        + _png_chunk(b"IDAT", compressed)
        + _png_chunk(b"IEND", b"")
    )


class WaveformRenderer:
    """Manages cached track bar geometry and double-buffered PNG output for Kodi."""

    def __init__(self, cache_dir, width=1075, height=44):
        self.cache_dir = cache_dir
        self.width = width
        self.height = height
        self._waveform_id = None
        self._bar_heights = None
        self._last_split_px = -1
        self._last_theme = None
        self._last_path = ""
        self._toggle = 0

    def reset(self):
        self._waveform_id = None
        self._bar_heights = None
        self._last_split_px = -1
        self._last_theme = None
        self._last_path = ""

    def render_if_needed(self, waveform, waveform_id, progress_fraction, theme="light"):
        """Return path to waveform PNG (regenerating only if track/theme/pixel moved)."""
        if not waveform:
            return ""

        if waveform_id != self._waveform_id or self._bar_heights is None:
            self._bar_heights = compute_bar_heights(
                waveform, width=self.width, height=self.height
            )
            self._waveform_id = waveform_id
            self._last_split_px = -1

        if not self._bar_heights:
            return ""

        frac = max(0.0, min(1.0, float(progress_fraction)))
        # Quantize to 2px steps (matching bar width) to avoid unnecessary writes
        split_px = (int(round(self.width * frac)) // 2) * 2
        if split_px == self._last_split_px and theme == self._last_theme and self._last_path:
            return self._last_path

        png_bytes = render_waveform_png_bytes(
            self._bar_heights,
            frac,
            width=self.width,
            height=self.height,
            theme=theme,
        )
        if not png_bytes:
            return ""

        os.makedirs(self.cache_dir, exist_ok=True)
        self._toggle = 1 - self._toggle
        out_path = os.path.join(self.cache_dir, f"waveform_{self._toggle}.png")
        tmp_path = out_path + ".tmp"
        try:
            with open(tmp_path, "wb") as fh:
                fh.write(png_bytes)
            os.replace(tmp_path, out_path)
            self._last_split_px = split_px
            self._last_theme = theme
            self._last_path = out_path
            return out_path
        except OSError:
            return self._last_path
