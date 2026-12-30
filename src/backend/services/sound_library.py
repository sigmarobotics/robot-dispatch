"""Filesystem-backed sound library.

Pre-generated WAVs (robot-voice pipeline on the engineer's Mac) are scp'd to
``data/sounds/<name>.wav`` with an optional ``<name>.json`` sidecar carrying
display metadata ({label, text, langs, seconds} — all fields optional). The Pi
never generates audio; it only lists, previews and ships these files.
"""

from __future__ import annotations

import json
import os
import re
import wave
from datetime import datetime, timezone

from utils.logger import get_logger

logger = get_logger("sound_library")

SOUND_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def wav_path(sounds_dir: str, name: str) -> str | None:
    """Resolve a library sound name to its WAV path.

    Returns None for invalid names (traversal-safe: regex + containment
    check — callers may pass names straight from DB JSON) or missing files.
    """
    if not name or not SOUND_NAME_RE.match(name):
        return None
    root = os.path.realpath(sounds_dir)
    path = os.path.realpath(os.path.join(root, f"{name}.wav"))
    if not path.startswith(root + os.sep):
        return None
    return path if os.path.isfile(path) else None


def wav_seconds(path: str) -> float | None:
    try:
        with wave.open(path, "rb") as w:
            rate = w.getframerate()
            return round(w.getnframes() / rate, 1) if rate else None
    except Exception:
        return None


def list_sounds(sounds_dir: str) -> list[dict]:
    """Scan the library dir: every valid-named WAV, merged with its sidecar.

    WAV without sidecar → label falls back to the name, seconds read from the
    WAV header. Sidecar without WAV (or unparseable sidecar) is ignored.
    """
    if not os.path.isdir(sounds_dir):
        return []
    entries = []
    for fname in sorted(os.listdir(sounds_dir)):
        stem, ext = os.path.splitext(fname)
        if ext.lower() != ".wav" or not SOUND_NAME_RE.match(stem):
            continue
        path = os.path.join(sounds_dir, fname)
        meta: dict = {}
        sidecar = os.path.join(sounds_dir, f"{stem}.json")
        if os.path.isfile(sidecar):
            try:
                with open(sidecar, encoding="utf-8") as f:
                    loaded = json.load(f)
                if isinstance(loaded, dict):
                    meta = loaded
            except (json.JSONDecodeError, OSError) as exc:
                logger.warning(f"sidecar {stem}.json unreadable, ignored: {exc}")
        stat = os.stat(path)
        entries.append({
            "name": stem,
            "label": meta.get("label") or stem,
            "text": meta.get("text"),
            "langs": meta.get("langs") or [],
            "seconds": meta.get("seconds") or wav_seconds(path),
            "size_bytes": stat.st_size,
            "modified_at": datetime.fromtimestamp(
                stat.st_mtime, tz=timezone.utc).isoformat(),
        })
    return entries
