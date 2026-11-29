"""Playlist helpers: folder naming, per-entry filenames and completion tracking."""
from __future__ import annotations

import json
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional

from engines.base_engine import MediaInfo, PlaylistEntry
from utils import file_manager


@dataclass
class PlaylistProgress:
    total: int = 0
    done: int = 0       # downloaded or already present
    failed: int = 0
    skipped: int = 0    # unavailable entries

    @property
    def processed(self) -> int:
        return self.done + self.failed + self.skipped

    @property
    def percent(self) -> float:
        return (self.processed / self.total * 100.0) if self.total else 0.0

    def summary(self) -> str:
        return f"{self.done}/{self.total} downloaded, {self.failed} failed, {self.skipped} unavailable"


def playlist_folder(info: MediaInfo, base_dir: Path) -> Path:
    """`<base>/<sanitised playlist title>` (created on demand by the caller)."""
    title = info.title or info.id or "Playlist"
    return Path(base_dir) / file_manager.sanitize_filename(title, fallback="Playlist")


def entry_stem(template: str, entry: PlaylistEntry, total: int, playlist_title: str) -> str:
    """Filename (no extension) for a playlist entry, prefixed with its zero-padded index."""
    return file_manager.render_filename(
        template, title=entry.title, index=entry.index, total=total,
        media_id=entry.id, playlist=playlist_title,
    )


_MANIFEST = ".vd_done.json"
_MANIFEST_LOCK = threading.Lock()      # several track tasks of one playlist finish in the same folder


def _load_manifest(folder: Path) -> dict:
    try:
        data = json.loads((Path(folder) / _MANIFEST).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def finished_file(folder: Path, key: str) -> Optional[Path]:
    """The file a previous run saved for this playlist item (looked up by the item's id, not its title - titles are
    often unknown when a task restarts), or None when it was never finished or the file was deleted."""
    name = _load_manifest(folder).get(str(key or ""))
    if not name:
        return None
    path = Path(folder) / str(name)
    return path if path.is_file() and path.stat().st_size > 0 else None


def mark_finished(folder: Path, key: str, file_path: Path) -> None:
    """Remember that this item is done, so Pause/Resume, a restart or Retry continues instead of starting over."""
    if not key:
        return
    with _MANIFEST_LOCK:
        data = _load_manifest(folder)
        data[str(key)] = Path(file_path).name
        try:
            tmp = Path(folder) / (_MANIFEST + ".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=0), encoding="utf-8")
            tmp.replace(Path(folder) / _MANIFEST)
        except OSError:
            pass                  # progress tracking is a convenience; never fail a download because of it


def already_downloaded(folder: Path, stem: str) -> bool:
    return file_manager.find_existing(folder, stem) is not None


def downloadable_entries(info: MediaInfo) -> List[PlaylistEntry]:
    return [e for e in info.entries if e.available]
