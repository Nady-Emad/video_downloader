"""Everything the download-queue cards need to know, without any Qt: labels, formatting, counters, the quality
choices that make sense for one particular video, and the quality spec after a change. Kept separate so it can be
tested without a display."""
from __future__ import annotations

import json
from typing import Dict, List, Optional, Tuple

from core.download_queue import QueueTask, TaskStatus
from core.platform_detector import SOUNDCLOUD, detect_platform
from core.quality_manager import VIDEO_QUALITY_CHOICES, QualitySpec, build_spec

# Status shown on a card (English; the GUI translates them).
STATUS_LABELS = {
    TaskStatus.PENDING: "Waiting",
    TaskStatus.EXTRACTING: "Analyzing",
    TaskStatus.DOWNLOADING: "Downloading",
    TaskStatus.PAUSED: "Paused",
    TaskStatus.COMPLETED: "Completed",
    TaskStatus.FAILED: "Failed",
    TaskStatus.CANCELLED: "Cancelled",
    TaskStatus.INTERRUPTED: "Interrupted",
}
AUDIO_ONLY_PLATFORMS = {SOUNDCLOUD}


def status_label(task: QueueTask) -> str:
    return STATUS_LABELS.get(task.status, task.status)


def summarize(tasks: List[QueueTask]) -> Dict[str, int]:
    """Counters for the header: total / downloading / waiting / paused / completed / failed (+ cancelled)."""
    counts = {"total": len(tasks), "downloading": 0, "waiting": 0, "paused": 0, "completed": 0, "failed": 0,
              "cancelled": 0}
    for task in tasks:
        if task.status in TaskStatus.ACTIVE:
            counts["downloading"] += 1
        elif task.status == TaskStatus.PENDING or task.status == TaskStatus.INTERRUPTED:
            counts["waiting"] += 1
        elif task.status == TaskStatus.PAUSED:
            counts["paused"] += 1
        elif task.status == TaskStatus.COMPLETED:
            counts["completed"] += 1
        elif task.status == TaskStatus.FAILED:
            counts["failed"] += 1
        elif task.status == TaskStatus.CANCELLED:
            counts["cancelled"] += 1
    return counts


# ----------------------------------------------------------------------------- formatting
def format_size(num: Optional[int]) -> str:
    if not num or num <= 0:
        return ""
    value = float(num)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return ""


def format_speed(bytes_per_second: float) -> str:
    return f"{format_size(int(bytes_per_second))}/s" if bytes_per_second and bytes_per_second > 0 else ""


def format_eta(seconds: Optional[int]) -> str:
    if seconds is None or seconds < 0:
        return ""
    seconds = int(seconds)
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def format_duration(seconds: Optional[int]) -> str:
    return format_eta(seconds) if seconds and seconds > 0 else ""


# ----------------------------------------------------------------------------- task data
def snapshot_of(task: QueueTask) -> dict:
    try:
        data = json.loads(task.snapshot) if task.snapshot else {}
        return data if isinstance(data, dict) else {}
    except ValueError:
        return {}


def track_meta(task: QueueTask) -> dict:
    """Metadata saved with a playlist track: index, id, url, title, thumbnail, duration, size, max_height."""
    meta = snapshot_of(task).get("track")
    return meta if isinstance(meta, dict) else {}


def is_track(task: QueueTask) -> bool:
    return snapshot_of(task).get("kind") == "track"


def playlist_caption(task: QueueTask) -> str:
    snap = snapshot_of(task)
    if snap.get("kind") != "track":
        return ""
    playlist = snap.get("playlist") or {}
    index, total = (snap.get("track") or {}).get("index"), playlist.get("total")
    where = f"#{index}/{total}" if index and total else (f"#{index}" if index else "")
    return " · ".join(part for part in (str(playlist.get("title") or ""), where) if part)


def platform_of(task: QueueTask) -> str:
    return detect_platform(task.url)


def info_line(task: QueueTask) -> str:
    """Platform · duration · size (only what is really known; nothing is invented)."""
    meta = track_meta(task)
    size = task.total_bytes or meta.get("size") or 0
    parts = [platform_of(task), format_duration(meta.get("duration")), format_size(size)]
    return " · ".join(p for p in parts if p)


def progress_text(task: QueueTask) -> Tuple[Optional[float], str]:
    """(percent or None when unknown, "speed · ETA" text that is empty unless the task is really downloading)."""
    if task.status == TaskStatus.COMPLETED:
        return 100.0, ""
    if task.status in TaskStatus.ACTIVE:
        percent = task.progress if task.progress > 0 else None
        details = " · ".join(p for p in (format_speed(task.speed), ("ETA " + format_eta(task.eta)) if format_eta(task.eta) else "")
                             if p)
        return percent, details
    return (task.progress if task.progress > 0 else None), ""


def allowed_actions(task: QueueTask, queue_active: bool) -> Dict[str, bool]:
    """Which buttons a card offers. `queue_active` is True while a worker is running this task."""
    status = task.status
    return {
        "pause": status in (TaskStatus.PENDING, TaskStatus.EXTRACTING, TaskStatus.DOWNLOADING),
        "resume": status in (TaskStatus.PAUSED, TaskStatus.INTERRUPTED),
        "retry": status in (TaskStatus.FAILED, TaskStatus.CANCELLED),
        "delete": True,
        "quality": status not in (TaskStatus.COMPLETED, TaskStatus.CANCELLED),
    }


# ----------------------------------------------------------------------------- quality per video
def quality_options(task: QueueTask) -> List[Tuple[str, str]]:
    """(label, key) choices for ONE video. Audio-only sources (SoundCloud) offer audio only; for others, heights above
    what the video really has are hidden when that is known."""
    keys = [(label, key) for label, key in VIDEO_QUALITY_CHOICES if key != "custom"]
    if platform_of(task) in AUDIO_ONLY_PLATFORMS:
        keys = [(label, key) for label, key in keys if key == "audio"]
    else:
        tallest = track_meta(task).get("max_height")
        if tallest:
            keys = [(label, key) for label, key in keys
                    if not key.isdigit() or int(key) <= int(tallest) or key == task.quality.key]
    if task.quality.key not in {key for _, key in keys}:
        keys.append((task.quality.label, task.quality.key))
    return keys


def spec_for_key(task: QueueTask, key: str) -> QualitySpec:
    """The quality spec this task would have after choosing `key`; everything else about it is kept."""
    old = task.quality
    new = build_spec(key, old.container, old.audio_bitrate or 192)
    new.codec, new.compat, new.priority = old.codec, old.compat, old.priority
    return new
