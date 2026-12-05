# -*- coding: utf-8 -*-
"""Synchronized LRC lyrics parser and timing engine matching Roon Web Display."""

from dataclasses import dataclass
import re

LRC_TIMESTAMP_RE = re.compile(r"\[(\d{1,3}):(\d{2})(?:\.(\d{1,3}))?\]")


@dataclass
class LyricEntry:
    """Single timed lyric line or intro countdown marker."""

    time: float
    text: str
    countdown_target: float = None
    fadeout: bool = False


@dataclass
class LyricsDisplayState:
    """Computed 5-line rolling lyrics window and countdown state for the UI."""

    has_lyrics: bool = False
    visible: bool = False
    countdown_active: bool = False
    countdown_step: int = 0  # 3, 2, 1 (0 = inactive)
    prev2: str = ""
    prev1: str = ""
    current: str = ""
    next1: str = ""
    next2: str = ""


def parse_lrc(lrc_text):
    """Parse LRC text into sorted LyricEntry list, including Roon's 3-2-1 intro countdown."""
    if not lrc_text or not isinstance(lrc_text, str):
        return []

    raw_entries = []
    for raw_line in lrc_text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        matches = list(LRC_TIMESTAMP_RE.finditer(line))
        if not matches:
            continue
        # Extract lyric text after the last timestamp tag on the line
        text = line[matches[-1].end() :].strip()
        for m in matches:
            minutes = int(m.group(1))
            seconds = int(m.group(2))
            frac_str = m.group(3)
            if not frac_str:
                frac = 0.0
            elif len(frac_str) == 1:
                frac = int(frac_str) / 10.0
            elif len(frac_str) == 2:
                frac = int(frac_str) / 100.0
            else:
                frac = int(frac_str) / 1000.0
            timestamp = minutes * 60.0 + seconds + frac
            raw_entries.append(LyricEntry(time=timestamp, text=text))

    if not raw_entries:
        return []

    raw_entries.sort(key=lambda e: e.time)

    # Mirror Roon display_ui.js countdown and fadeout rules
    first = raw_entries[0]
    last = raw_entries[-1]
    if first.time < 3.0:
        raw_entries.insert(0, LyricEntry(time=0.0, text=""))
    else:
        raw_entries.insert(0, LyricEntry(time=first.time, text=""))
        raw_entries.insert(
            0,
            LyricEntry(
                time=max(0.0, first.time - 4.0),
                text="",
                countdown_target=first.time,
            ),
        )
    if last.text == "":
        last.fadeout = True

    return raw_entries


def find_lyric_index(entries, seek_time):
    """Binary search for the active lyric index at seek_time (Roon display_ui.js algorithm)."""
    if not entries:
        return -1

    low = 0
    high = len(entries) - 1
    while low <= high:
        mid = (low + high) // 2
        if entries[mid].time > seek_time:
            high = mid - 1
        else:
            low = mid + 1

    if high < 0:
        return -1

    # Skip blank spacer lines unless index 0 or explicit fadeout marker
    idx = high
    if idx == 0 or entries[idx].text != "" or entries[idx].fadeout:
        return idx
    while idx > 0:
        idx -= 1
        if idx == 0 or entries[idx].text != "" or entries[idx].fadeout:
            return idx
    return 0


def compute_lyrics_state(entries, seek_position, enabled=True, lookahead=0.7):
    """Compute the current visible 5-line lyrics window and optional 3-2-1 countdown."""
    if not entries:
        return LyricsDisplayState(has_lyrics=False, visible=False)

    if not enabled or seek_position is None:
        return LyricsDisplayState(has_lyrics=True, visible=False)

    idx = find_lyric_index(entries, seek_position + lookahead)
    if idx < 0:
        return LyricsDisplayState(has_lyrics=True, visible=False)

    current_entry = entries[idx]
    if current_entry.fadeout:
        return LyricsDisplayState(has_lyrics=True, visible=False)

    # Countdown before first lyric line
    if current_entry.countdown_target is not None:
        seconds_left = int(current_entry.countdown_target - (seek_position + 0.2))
        step = seconds_left if 1 <= seconds_left <= 3 else 0
        # Only show countdown window while within 4s of vocals
        return LyricsDisplayState(
            has_lyrics=True,
            visible=True,
            countdown_active=True,
            countdown_step=step,
        )

    # Collect non-empty surrounding text lines for clean 5-line rolling view
    def _neighbor(start_idx, direction, count):
        found = []
        cursor = start_idx + direction
        while 0 <= cursor < len(entries) and len(found) < count:
            txt = entries[cursor].text
            if txt:
                found.append(txt)
            cursor += direction
        while len(found) < count:
            found.append("")
        return found

    prev_lines = _neighbor(idx, -1, 2)
    next_lines = _neighbor(idx, +1, 2)

    if not current_entry.text and not any(prev_lines) and not any(next_lines):
        return LyricsDisplayState(has_lyrics=True, visible=False)

    return LyricsDisplayState(
        has_lyrics=True,
        visible=bool(current_entry.text),
        countdown_active=False,
        countdown_step=0,
        prev2=prev_lines[1],
        prev1=prev_lines[0],
        current=current_entry.text,
        next1=next_lines[0],
        next2=next_lines[1],
    )
