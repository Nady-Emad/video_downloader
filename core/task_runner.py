"""Executes one queue task (single video or playlist). Qt-free so it can be tested without a GUI.

Callbacks are invoked from the worker thread; the Qt wrapper turns them into signals.
"""
from __future__ import annotations

import json
import traceback
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Sequence, Tuple

from core import playlist_manager, thumbnail_tools
from core.cookie_manager import CookieConfig
from core.download_history import STATUS_COMPLETED, STATUS_FAILED, DownloadHistory, HistoryRecord
from core.download_queue import QueueTask, TaskStatus
from core.fallback_manager import DownloadFailed, FallbackManager
from core.ffmpeg_manager import FfmpegManager
from core.platform_detector import YOUTUBE, detect_platform, is_playlist_url, playlist_target
from engines.base_engine import (
    BaseEngine, CancelToken, DownloadCancelled, DownloadResult, MediaInfo, PlaylistEntry, ProgressInfo,
)
from utils import file_manager
from utils.logger import get_logger
from utils import network
from utils.network import classify_error
from utils.validators import validate_url

log = get_logger("runner")

# Message used when a download paused itself because the connection dropped (manager matches on it).
WAITING_NETWORK_MESSAGE = "Interrupted: connection lost - progress saved. Resumes automatically when the network is back."


class TaskCallbacks:
    """Bundle of optional callbacks (all default to no-ops)."""

    def __init__(self) -> None:
        self.log: Callable[[str, str], None] = lambda level, msg: None
        self.progress: Callable[[ProgressInfo], None] = lambda info: None
        self.status: Callable[[str, str], None] = lambda status, detail: None
        self.playlist: Callable[[int, int, int], None] = lambda done, total, failed: None
        self.item: Callable[[int, str], None] = lambda index, status: None     # playlist item index, status
        self.engine: Callable[[str], None] = lambda name: None
        self.title: Callable[[str], None] = lambda title: None
        self.thumbnail: Callable[[str], None] = lambda url: None
        self.history_changed: Callable[[], None] = lambda: None


class TaskRunner:
    def __init__(self, task: QueueTask, settings: Dict[str, Any], cookies: CookieConfig,
                 ffmpeg: FfmpegManager, engines: Sequence[BaseEngine], history: DownloadHistory,
                 callbacks: TaskCallbacks, cancel: CancelToken) -> None:
        self.task = task
        self.settings = settings
        self.cookies = cookies
        self.ffmpeg = ffmpeg
        self.engines = list(engines)
        self.history = history
        self.cb = callbacks
        self.cancel = cancel
        self.fallback = FallbackManager(
            self.engines, ffmpeg, max_retries=int(settings.get("max_retries", 5)),
            connections=int(settings.get("download_connections", 8)), use_aria2c=bool(settings.get("use_aria2c", False)),
            rate_limit_kbps=int(settings.get("speed_limit_kbps", 0)),
            retry_delay=float(settings.get("retry_delay", 3)), conflict_policy=str(settings.get("conflict_policy", "rename")),
        )

    def _snapshot(self) -> dict:
        try:
            data = json.loads(self.task.snapshot) if self.task.snapshot else {}
            return data if isinstance(data, dict) else {}
        except ValueError:
            return {}

    def _select_entries(self, info: MediaInfo, wanted: set) -> list:
        """The tracks this task owns. The selection saved when the task was queued (track ids / urls) wins over
        positions, so a playlist that was re-ordered or grew meanwhile still yields exactly the chosen tracks."""
        snap = self._snapshot()
        chosen = [t for t in snap.get("selected", []) if isinstance(t, dict)] if not snap.get("whole", True) else []
        if chosen:
            ids = {str(t["id"]) for t in chosen if t.get("id")}
            urls = {str(t["url"]) for t in chosen if t.get("url")}
            matched = [e for e in info.entries if (e.id and str(e.id) in ids) or (e.url and e.url in urls)]
            if matched:
                if len(matched) != len(chosen):
                    self.cb.log("WARNING", f"{len(chosen) - len(matched)} of the {len(chosen)} tracks chosen when this "
                                           "playlist was queued are no longer in it.")
                return matched
            self.cb.log("WARNING", "The tracks chosen when this playlist was queued were not found; "
                                   "using the saved positions instead.")
        return [e for e in info.entries if not wanted or e.index in wanted]

    @staticmethod
    def _finished_by_prefix(folder: Path, template: str, entry: Any, total: int, playlist: str) -> bool:
        """Folders downloaded before the progress file existed: a finished track is recognised by its number prefix."""
        if (Path(folder) / ".vd_done.json").exists():
            return False               # the progress file is authoritative; a number prefix could belong to another playlist
        marker = "TITLEMARK"
        rendered = file_manager.render_filename(template, title=marker, index=entry.index, total=total,
                                                media_id=entry.id, playlist=playlist)
        prefix = rendered.split(marker)[0] if marker in rendered else ""
        if not prefix.strip():
            return False
        try:
            return any(c.is_file() and c.name.startswith(prefix) and c.suffix.lower() in file_manager.MEDIA_SUFFIXES
                       and c.stat().st_size > 0 for c in Path(folder).iterdir())
        except OSError:
            return False

    def _keep_partials(self) -> bool:
        return bool(self.settings.get("preserve_partials", True))

    def _after_download(self, file_path: Path, thumbnail: str) -> None:
        thumbnail_tools.process(self.settings, self.ffmpeg, Path(file_path), thumbnail, self.cb.log)

    # ------------------------------------------------------------------ entry point
    def run(self) -> Tuple[str, str]:
        """Run the task. Returns (final TaskStatus, message)."""
        try:
            return self._run()
        except DownloadCancelled:
            if self.cancel.reason == "pause":
                self.cb.log("INFO", "Download paused. Progress is saved; press Resume to continue.")
                return TaskStatus.PAUSED, ""
            self.cb.log("WARNING", "Download cancelled by the user.")
            return TaskStatus.CANCELLED, ""
        except DownloadFailed as failed:
            return TaskStatus.FAILED, failed.info.message
        except Exception as exc:  # unexpected thread exception: never crash the application
            log.error("Unexpected error in task %s:\n%s", self.task.id, traceback.format_exc())
            info = classify_error(exc)
            self.cb.log("ERROR", f"Unexpected error: {info.message}")
            return TaskStatus.FAILED, info.message

    # ------------------------------------------------------------------ helpers
    def _dest(self) -> Path:
        return Path(self.task.dest_dir).expanduser()

    def _record(self, title: str, url: str, platform: str, status: str, folder: Path,
                result: Optional[DownloadResult] = None, error: str = "", thumbnail: str = "") -> None:
        spec = self.task.quality
        self.history.add(HistoryRecord(
            title=title or url, url=url, platform=platform,
            file_path=str(result.file_path) if result else "",
            file_size=result.size if result else 0,
            resolution=(result.resolution if result and result.resolution else spec.label),
            format=(result.container if result and result.container else spec.container),
            engine=result.engine if result else "", status=status, error=error,
            spec_json=json.dumps(spec.to_dict()), dest_dir=str(folder), thumbnail=thumbnail,
        ))
        self.cb.history_changed()

    def _find_info_engine(self) -> Optional[BaseEngine]:
        return next((e for e in self.engines if e.name == "yt-dlp" and e.is_installed()), None)

    def _fetch_info(self, platform: str) -> Optional[MediaInfo]:
        engine = self._find_info_engine()
        if engine is None:
            self.cb.log("WARNING", "yt-dlp is not available; metadata extraction skipped.")
            return None
        noplaylist = platform == YOUTUBE and not is_playlist_url(self.task.url)
        try:
            info = engine.fetch_info(playlist_target(self.task.url), self.cookies, noplaylist, self.cb.log)
        except DownloadCancelled:
            raise
        except Exception as exc:
            error = classify_error(exc)
            if error.stops_chain:
                self.cb.log("ERROR", error.message)
                raise DownloadFailed(error, [(engine.name, error)]) from exc
            self.cb.log("WARNING", f"Metadata extraction failed ({error.message}); trying the download engines directly.")
            return None
        self.cancel.raise_if_cancelled()
        return info

    def _name_factory(self, info: Optional[MediaInfo]) -> Callable[[str], str]:
        template = str(self.settings.get("filename_template", "{title}"))

        def name_for(title: str) -> str:
            return file_manager.render_filename(
                template, title=title or (info.title if info else "") or "video",
                media_id=info.id if info else "", uploader=info.uploader if info else "",
                date=info.upload_date if info else "",
            )
        return name_for

    # ------------------------------------------------------------------ flow
    def _run(self) -> Tuple[str, str]:
        task = self.task
        self.cb.status(TaskStatus.EXTRACTING, "")
        try:
            url = validate_url(task.url)
        except ValueError as exc:
            self.cb.log("ERROR", str(exc))
            self._record(task.url, task.url, "", STATUS_FAILED, self._dest(), error=str(exc))
            return TaskStatus.FAILED, str(exc)

        platform = detect_platform(url)
        self.cb.log("INFO", f"Platform detected: {platform}.")
        self.cb.log("INFO", f"Authentication: {self.cookies.describe()}.")
        track_info = self._track_as_playlist_info(url)
        if track_info is not None:         # one track of a playlist, queued as its own task: no extra lookup needed
            self.cb.title(track_info.entries[0].title)
            if track_info.entries[0].thumbnail:
                self.cb.thumbnail(track_info.entries[0].thumbnail)
            self.cb.status(TaskStatus.DOWNLOADING, "")
            return self._run_playlist(url, platform, track_info,
                                      numbering_total=int(self._snapshot().get("playlist", {}).get("total") or 1))
        info = self._fetch_info(platform)
        if info and info.title:
            self.cb.title(info.title)
        if info and info.thumbnail:
            self.cb.thumbnail(info.thumbnail)
        self.cancel.raise_if_cancelled()
        self.cb.status(TaskStatus.DOWNLOADING, "")
        if info is None and platform == YOUTUBE and is_playlist_url(url):
            raise DownloadFailed(classify_error(RuntimeError("The playlist could not be read. Check the link and "
                                                             "your connection, then retry.")), [])
        if info and info.is_playlist:
            return self._run_playlist(url, platform, info)
        return self._run_single(url, platform, info)

    def _run_single(self, url: str, platform: str, info: Optional[MediaInfo]) -> Tuple[str, str]:
        previous = self.history.find_completed(url)
        if previous:
            self.cb.log("WARNING", f"This URL was downloaded before: {previous.file_path}")
        title = info.title if info else ""
        noplaylist = platform == YOUTUBE and not is_playlist_url(url)
        try:
            result = self.fallback.run(
                url, platform, self.task.quality, self.cookies, self._dest(), self._name_factory(info),
                self.cb.progress, self.cb.log, self.cancel, self.cb.engine, title_hint=title, noplaylist=noplaylist,
                resume_key=self.task.id if self._keep_partials() else "",
            )
        except DownloadFailed as failed:
            if failed.resumable:       # network dropped: keep the task, resume later (not a final failure)
                return TaskStatus.INTERRUPTED, WAITING_NETWORK_MESSAGE
            self._record(title, url, platform, STATUS_FAILED, self._dest(), error=failed.info.message,
                         thumbnail=info.thumbnail if info else "")
            raise
        self._after_download(result.file_path, info.thumbnail if info else "")
        self._record(result.title or title, url, platform, STATUS_COMPLETED, self._dest(), result,
                     thumbnail=info.thumbnail if info else "")
        return TaskStatus.COMPLETED, ""

    def _track_as_playlist_info(self, url: str) -> Optional[MediaInfo]:
        """For a task created from one playlist track: a one-entry playlist built from the saved snapshot. The track is
        then downloaded exactly like inside a full playlist run (same folder, same numbering, same progress file)."""
        snap = self._snapshot()
        if snap.get("kind") != "track":
            return None
        playlist, track = snap.get("playlist") or {}, snap.get("track") or {}
        entry = PlaylistEntry(index=int(track.get("index") or 1), title=str(track.get("title") or ""),
                              url=str(track.get("url") or url), available=True, id=str(track.get("id") or ""),
                              thumbnail=str(track.get("thumbnail") or ""), duration=track.get("duration"),
                              uploader=str(track.get("uploader") or ""))
        return MediaInfo(url=str(playlist.get("url") or url), title=str(playlist.get("title") or ""),
                         id=str(playlist.get("id") or ""), thumbnail=str(playlist.get("thumbnail") or ""),
                         is_playlist=True, entries=[entry])

    def _run_playlist(self, url: str, platform: str, info: MediaInfo, numbering_total: int = 0) -> Tuple[str, str]:
        folder = file_manager.ensure_dir(playlist_manager.playlist_folder(info, self._dest()))
        wanted = {int(p) for p in self.task.playlist_items.split(",") if p.strip().isdigit()}
        entries = self._select_entries(info, wanted)
        wanted = wanted or ({e.index for e in entries} if len(entries) != len(info.entries) else set())
        total = len(entries)
        numbering_total = numbering_total or len(info.entries)   # file numbers keep the item's position in the playlist
        progress = playlist_manager.PlaylistProgress(total=total)
        template = str(self.settings.get("playlist_filename_template", "{index} - {title}"))
        if "{index" not in template:
            template = "{index} - " + template
        picked = f"{total} of {numbering_total} items selected" if wanted else f"{total} items"
        self.cb.log("INFO", f"Playlist detected: {info.title or 'Untitled'} ({picked}). Folder: {folder.name}")
        self.cb.playlist(0, total, 0)

        for position, entry in enumerate(entries, 1):
            self.cancel.raise_if_cancelled()
            where = f"{position}/{total} (#{entry.index} in the playlist)"
            if not entry.available or not entry.url:
                progress.skipped += 1
                self.cb.item(entry.index, "Unavailable")
                self.cb.log("WARNING", f"Item {where} is unavailable and was skipped: "
                                       f"{entry.title or entry.error or 'no title'}")
                self.cb.playlist(progress.done, total, progress.failed + progress.skipped)
                continue
            def stem_for(title: str, _entry=entry) -> str:
                # A track whose title is not known yet is named from the title the download itself reports.
                return file_manager.render_filename(
                    template, title=_entry.title or title or f"Track {_entry.index:03d}", index=_entry.index,
                    total=numbering_total, media_id=_entry.id, playlist=info.title)

            stem = stem_for(entry.title)
            item_key = entry.id or entry.url
            done_file = playlist_manager.finished_file(folder, item_key)
            if (done_file is not None or (entry.title and playlist_manager.already_downloaded(folder, stem))
                    or self._finished_by_prefix(folder, template, entry, numbering_total, info.title)):
                progress.done += 1
                self.cb.item(entry.index, "Skipped (already downloaded)")
                self.cb.log("INFO", f"Item {where} already downloaded, skipping: {done_file.name if done_file else stem}")
                self.cb.playlist(progress.done, total, progress.failed + progress.skipped)
                continue
            if entry.title:
                self.cb.title(entry.title)
            if entry.thumbnail:                 # the item's own picture; the playlist cover is never used for tracks
                self.cb.thumbnail(entry.thumbnail)
            self.cb.item(entry.index, "Downloading")
            self.cb.log("INFO", f"Playlist item {where}: {entry.title or entry.url}")
            entry_platform = detect_platform(entry.url)
            try:
                result = self.fallback.run(
                    entry.url, entry_platform, self.task.quality, self.cookies, folder,
                    stem_for, self.cb.progress, self.cb.log, self.cancel,
                    self.cb.engine, title_hint=entry.title, noplaylist=True,
                    resume_key=f"{self.task.id}-{entry.index}" if self._keep_partials() else "",
                )
            except DownloadFailed as failed:
                if failed.resumable:   # connection lost: stop the playlist here, finished items are kept
                    self.cb.item(entry.index, "Interrupted")
                    self.cb.log("WARNING", f"Playlist paused at item {where}: {progress.summary()}.")
                    return TaskStatus.INTERRUPTED, WAITING_NETWORK_MESSAGE
                progress.failed += 1
                if failed.info.kind == network.RATE_LIMIT:
                    # The site refused further requests even after long waits: going on would only fail every
                    # remaining track too. Stop here; finished tracks are kept and Retry continues the rest.
                    self.cb.item(entry.index, "Rate limited")
                    left = total - position
                    progress.skipped += left
                    self.cb.log("ERROR", f"Stopped at item {where}: the site's rate limit is still active. "
                                         f"{left} item(s) were not attempted. Wait about 10 minutes, then use Retry - "
                                         "finished tracks are skipped.")
                    self._record(entry.title, entry.url, entry_platform, STATUS_FAILED, folder,
                                 error=failed.info.message, thumbnail=entry.thumbnail)
                    self.cb.playlist(progress.done, total, progress.failed + progress.skipped)
                    break
                self.cb.item(entry.index, "Failed")
                self.cb.log("ERROR", f"Item {where} failed: {failed.info.message}. Continuing with the next item.")
                self._record(entry.title, entry.url, entry_platform, STATUS_FAILED, folder, error=failed.info.message,
                             thumbnail=entry.thumbnail)
            else:
                progress.done += 1
                self.cb.item(entry.index, "Done")
                own_thumb = entry.thumbnail or result.thumbnail      # each track keeps its own artwork
                if own_thumb and not entry.thumbnail:
                    self.cb.thumbnail(own_thumb)
                self._after_download(result.file_path, own_thumb)
                playlist_manager.mark_finished(folder, item_key, result.file_path)
                self._record(result.title or entry.title, entry.url, entry_platform, STATUS_COMPLETED, folder, result,
                             thumbnail=own_thumb)
            self.cb.playlist(progress.done, total, progress.failed + progress.skipped)

        summary = progress.summary()
        self.cb.log("INFO", f"Playlist finished: {summary}.")
        if total and progress.done == 0:
            return TaskStatus.FAILED, f"No item could be downloaded ({summary})."
        if progress.failed or progress.skipped:
            self.cb.log("WARNING", "Some items were not downloaded. Failed items are listed in History and can be retried.")
            return TaskStatus.COMPLETED, f"Completed with problems: {summary}."
        self.cb.log("SUCCESS", f"Playlist completed: {summary}.")
        return TaskStatus.COMPLETED, ""
