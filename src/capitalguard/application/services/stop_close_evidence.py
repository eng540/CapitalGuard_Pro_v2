"""Close-conditioned stop: deterministic check that the post itself states the condition (pure, no I/O).

The AI reading may say the stop works on a candle CLOSE ("stop_close": "1d"). That value changes how a trade is
simulated (exit at the actual close, no stop on an intraday touch), so it is accepted only when the post carries
BOTH a close word and the timeframe the reading names. Anything else is dropped and flagged for review: the value is
never inferred and never silently turned into a plain touch stop.
"""
from __future__ import annotations

import re
from typing import Any, Optional

_CLOSE_WORD = re.compile(r"(?<![A-Za-z])clos(?:e|es|ed|ing)(?![A-Za-z])|إغلاق|اغلاق|اقفال|إقفال|يغلق|تغلق|اغلاقه|إغلاقه", re.IGNORECASE)

# timeframe token -> patterns that state it in the post
_TF_WORDS = {
    "1d": r"(?<![A-Za-z0-9])(?:1\s*d|d1|daily|1\s*day|day)(?![A-Za-z0-9])|يومي|يومية|اليومي|اليومية|يوم",
    "4h": r"(?<![A-Za-z0-9])(?:4\s*h|h4|4\s*hours?|4h)(?![A-Za-z0-9])|4\s*ساعات|اربع\s*ساعات|أربع\s*ساعات",
    "2h": r"(?<![A-Za-z0-9])(?:2\s*h|h2|2\s*hours?)(?![A-Za-z0-9])|2\s*ساعتين|ساعتين",
    "1h": r"(?<![A-Za-z0-9])(?:1\s*h|h1|hourly|1\s*hour)(?![A-Za-z0-9])|ساعة|ساعه|1\s*ساعة",
    "30m": r"(?<![A-Za-z0-9])(?:30\s*m|30\s*min(?:ute)?s?|m30)(?![A-Za-z0-9])|30\s*دقيقة",
    "15m": r"(?<![A-Za-z0-9])(?:15\s*m|15\s*min(?:ute)?s?|m15)(?![A-Za-z0-9])|15\s*دقيقة",
}
_TF_SHAPE = re.compile(r"^(\d{1,3})([mhd])$")
_TF_REVERSED = re.compile(r"^([mhd])(\d{1,3})$")


def normalize_stop_close(value: Any) -> Optional[str]:
    """The ONE stop-close timeframe normalizer for every path (text, image,
    zone, replay, presentation): '1D'/'D1'/' 4h '/'H4'/'H1'/'1h' -> '1d'/'4h'/'1h'.
    A dict reading ({"value": "H4"}) is unwrapped. Anything else -> None:
    an unresolved stated condition is named by the caller, never silently
    turned into a plain touch stop."""
    if isinstance(value, dict):
        value = value.get("value")
    text = str(value or "").strip().lower().replace(" ", "")
    m = _TF_SHAPE.match(text)
    if m:
        return f"{int(m.group(1))}{m.group(2)}" if int(m.group(1)) > 0 else None
    m = _TF_REVERSED.match(text)
    if m:
        return f"{int(m.group(2))}{m.group(1)}" if int(m.group(2)) > 0 else None
    return None


def stop_close_seconds(value: Any) -> Optional[int]:
    """Seconds of a normalized frame that divides the UTC day, else None."""
    tf = normalize_stop_close(value)
    if tf is None:
        return None
    seconds = int(tf[:-1]) * {"m": 60, "h": 3600, "d": 86400}[tf[-1]]
    return seconds if 0 < seconds <= 86400 and 86400 % seconds == 0 else None


def stop_close_evidence(frame: Any, side: Any, level: Any, *,
                        verified_at: Any = None, exit_price: Any = None) -> Optional[dict]:
    """The single stop-close evidence record carried by every consumer:
    frame, direction (the close must be below for LONG, above for SHORT),
    level, verification time (the candle-close boundary, never its open)
    and the actual exit price. Built only from a stated frame; MAE or any
    other measurement never creates one."""
    tf = normalize_stop_close(frame)
    direction = {"LONG": "below", "SHORT": "above"}.get(str(side or "").strip().upper())
    if tf is None or direction is None or level is None:
        return None
    return {"frame": tf, "direction": direction, "level": str(level),
            "verified_at": verified_at.isoformat() if hasattr(verified_at, "isoformat") else verified_at,
            "exit_price": str(exit_price) if exit_price is not None else None}


def stop_close_conflict(raw_text: str, value: Any) -> Optional[dict]:
    """A stated frame that differs from the reading's frame is a named
    conflict, never a silent deletion of either side. None when they agree
    or the text states no stop frame."""
    tf = normalize_stop_close(value)
    stated = stop_line_close_frames(raw_text or "")
    if stated and tf not in stated:
        return {"code": "STOP_CLOSE_FRAME_CONFLICT", "reading_frame": tf,
                "stated_frames": sorted(stated)}
    return None


_STOP_WORD = re.compile(r"(?<![A-Za-z])(?:stop(?:\s*loss)?|sl)(?![A-Za-z])|وقف|ستوب|إيقاف|ايقاف", re.IGNORECASE)
_FRAME_WORD = re.compile(r"فريم|إطار|اطار|time\s*frame|timeframe|(?<![A-Za-z])tf(?![A-Za-z])|(?<![A-Za-z])frame(?![A-Za-z])", re.IGNORECASE)
_TF_ORDER = ("4h", "2h", "1h", "30m", "15m", "1d")


def stop_frame_in_text(raw_text: str, value: Any) -> bool:
    """Owner decision (register D16): a stop stated 'on a frame' ("stop on daily timeframe", "الوقف فريم يوم") means a candle
    close beyond the stop on that frame. True when ONE line holds a stop word, a frame word and the timeframe `value`."""
    tf = normalize_stop_close(value)
    words = _TF_WORDS.get(tf) if tf else None
    if words is None or not raw_text:
        return False
    for line in str(raw_text).splitlines():
        if not _STOP_WORD.search(line):
            continue
        if _FRAME_WORD.search(line) and re.search(words, line, re.IGNORECASE):
            return True
        # "SL 0.3197 / 1D", "Stop 2.08 (4H)": the timeframe written right after the stop price with a slash or bracket
        # is the frame of that stop (same meaning as the frame word, D16).
        if re.search(r"[/(]\s*(?:" + words + r")", line, re.IGNORECASE):
            return True
    return False


def stop_frame_timeframe(raw_text: str) -> Optional[str]:
    """The timeframe of a stop stated on a frame, or None."""
    for tf in _TF_ORDER:
        if stop_frame_in_text(raw_text, tf):
            return tf
    return None


def stop_close_in_text(raw_text: str, value: Any) -> bool:
    """True when the post has a close word AND states the timeframe `value`, or states the stop on that frame."""
    tf = normalize_stop_close(value)
    if tf is None or not raw_text:
        return False
    words = _TF_WORDS.get(tf)
    if words is None:
        return False
    if bool(_CLOSE_WORD.search(raw_text)) and bool(re.search(words, raw_text, re.IGNORECASE)):
        return True
    return stop_frame_in_text(raw_text, tf)


def stop_line_close_frames(raw_text: str) -> set[str]:
    """Review check only: close/timeframe or frame notation on the stop's own line."""
    out: set[str] = set()
    for line in (raw_text or "").splitlines():
        if not _STOP_WORD.search(line):
            continue
        for tf, words in _TF_WORDS.items():
            if (_CLOSE_WORD.search(line) and re.search(words, line, re.IGNORECASE)) or stop_frame_in_text(line, tf):
                out.add(tf)
    return out
