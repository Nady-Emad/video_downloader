"""Primary engine: yt-dlp."""
from __future__ import annotations

import shutil
import threading
from collections import OrderedDict
from typing import Any, Callable, Dict, List, Optional, Tuple

from core import cookie_manager
from core.platform_detector import SOUNDCLOUD, VIMEO, detect_platform, is_youtube
from core.quality_manager import QualitySpec, available_heights, pick_height, ytdlp_format, ytdlp_sort
from engines.base_engine import (
    TEMP_STEM, BaseEngine, CancelToken, DownloadCancelled, DownloadRequest, DownloadResult, EngineError,
    FormatInfo, LogCallback, MediaInfo, MissingDependencyError, PlaylistEntry, ProgressCallback,
    ProgressInfo, find_output_file,
)
from utils import network
from utils.network import classify_error
from utils.rate_limiter import backoff_with_jitter, limiter_for
from utils.system_info import js_runtime_path, module_available

_DELETED_TITLES = ("[private video]", "[deleted video]", "[unavailable video]")


class _YtdlpLogger:
    """Routes yt-dlp's own messages into the application log (warnings/errors only)."""

    def __init__(self, log_cb: LogCallback) -> None:
        self._log = log_cb

    def debug(self, msg: str) -> None:
        if msg.startswith("[debug]"):
            self._log("DEBUG", msg)

    def info(self, msg: str) -> None:
        pass

    def warning(self, msg: str) -> None:
        self._log("WARNING", f"yt-dlp: {msg}")

    def error(self, msg: str) -> None:
        self._log("DEBUG", f"yt-dlp: {msg}")  # the exception itself is reported by the caller


def _int(value: Any) -> Optional[int]:
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _effective_height(fmt: Dict[str, Any]) -> Optional[int]:
    """Short side of the frame, matching how yt-dlp's `res` sort field and resolution labels work."""
    height, width = _int(fmt.get("height")), _int(fmt.get("width"))
    if height and width:
        return min(height, width)
    return height


def _impersonation_target() -> Any:
    """Browser impersonation (needs the optional curl_cffi package); None when unavailable."""
    if not module_available("curl_cffi"):
        return None
    try:
        from yt_dlp.networking.impersonate import ImpersonateTarget  # type: ignore
        return ImpersonateTarget.from_str("chrome")
    except Exception:
        return None


def _wants_impersonation(url: str) -> bool:
    """Browser impersonation helps sites that reject plain requests (TikTok...). It is NOT used for YouTube,
    SoundCloud or Vimeo, which do not need it (and it uses its own certificate store, see SSL fallback)."""
    return detect_platform(url) not in (SOUNDCLOUD, VIMEO) and not is_youtube(url)


def _throttle_key(url: str) -> str:
    return "soundcloud" if detect_platform(url) == SOUNDCLOUD else "default"


def run_with_ssl_fallback(call: Callable[[Dict[str, Any]], Any], opts: Dict[str, Any], log_cb: LogCallback) -> Any:
    """Run `call(opts)`. If the browser-impersonation HTTP client cannot verify the site's certificate, retry once
    with yt-dlp's normal HTTP client (which also uses the system/certifi store). Verification is never disabled."""
    try:
        return call(opts)
    except Exception as exc:
        if "impersonate" in opts and classify_error(exc).kind == network.SSL_CERT:
            log_cb("WARNING", "Certificate problem with the browser-impersonation client; retrying with the "
                              "standard client (certificate checking stays on).")
            retry_opts = {k: v for k, v in opts.items() if k != "impersonate"}
            return call(retry_opts)
        raise


def _entry_url(entry: Dict[str, Any]) -> str:
    for key in ("webpage_url", "url"):
        value = entry.get(key)
        if isinstance(value, str) and value.startswith(("http://", "https://")):
            return value
    ident = entry.get("id")
    if ident and str(entry.get("ie_key", "")).lower() == "youtube":
        return f"https://www.youtube.com/watch?v={ident}"
    return ""


def _best_thumbnail(raw: Dict[str, Any]) -> str:
    """Prefer the widest JPEG/PNG (Qt always decodes those); fall back to the `thumbnail` field."""
    best, best_width = "", -1
    for thumb in raw.get("thumbnails") or []:
        url = str(thumb.get("url") or "")
        if not url.startswith(("http://", "https://")):
            continue
        path = url.split("?")[0].lower()
        if not path.endswith((".jpg", ".jpeg", ".png")):
            continue
        width = _int(thumb.get("width")) or _int(thumb.get("preference")) or 0
        if width > best_width:
            best, best_width = url, width
    return best or str(raw.get("thumbnail") or "")


class YtdlpEngine(BaseEngine):
    name = "yt-dlp"
    supports_resume = True      # continues .part / fragment files left in the work folder

    def is_installed(self) -> bool:
        return module_available("yt_dlp")

    def supports(self, platform: str, quality: QualitySpec, cookies: Any) -> Tuple[bool, str]:
        if not self.is_installed():
            return False, "yt-dlp is not installed"
        return True, ""

    # ------------------------------------------------------------------ metadata
    def _base_opts(self, cookies: Any, log_cb: LogCallback, url: str = "", impersonate: bool = True) -> Dict[str, Any]:
        opts: Dict[str, Any] = {
            "quiet": True, "no_warnings": False, "noprogress": True, "logger": _YtdlpLogger(log_cb),
            "socket_timeout": 30, "retries": 0, "fragment_retries": 3, "extractor_retries": 0,
            "windowsfilenames": True, "ignoreconfig": True,
        }
        opts.update(cookie_manager.ytdlp_options(cookies))
        # yt-dlp enables only Deno by default; hand it whichever supported runtime is installed (Deno/Node/Bun).
        runtime = js_runtime_path()
        if runtime:
            opts["js_runtimes"] = {runtime[0]: {"path": runtime[1]}}
        if impersonate and url and _wants_impersonation(url):
            target = _impersonation_target()
            if target is not None:
                opts["impersonate"] = target     # TikTok, Instagram... reject requests that do not look like a browser
        return opts

    @staticmethod
    def _speed_options(opts: Dict[str, Any], request: Any, log_cb: LogCallback) -> None:
        """Faster transfers: parallel fragments, 10 MB range requests (avoids per-connection throttling) and,
        optionally, aria2c with several connections per file."""
        connections = max(1, min(16, int(getattr(request, "connections", 8))))
        opts["concurrent_fragment_downloads"] = connections
        limit = int(getattr(request, "rate_limit_kbps", 0) or 0)
        if limit > 0:
            opts["ratelimit"] = limit * 1024
        opts["file_access_retries"] = 15          # Windows: antivirus/indexers may hold a freshly written file
        opts["http_chunk_size"] = 10 * 1024 * 1024
        if getattr(request, "use_aria2c", False):
            if shutil.which("aria2c"):
                opts["external_downloader"] = {"default": "aria2c"}
                opts["external_downloader_args"] = {"aria2c": [
                    f"-x{connections}", f"-s{connections}", "-k1M", "--file-allocation=none", "--summary-interval=1"]
                    + ([f"--max-overall-download-limit={limit}K"] if limit > 0 else [])}
                log_cb("INFO", f"Using aria2c with {connections} connections.")
            else:
                log_cb("WARNING", "aria2c is not installed; using the built-in downloader instead.")

    def fetch_info(self, url: str, cookies: Any, noplaylist: bool, log_cb: LogCallback) -> Optional[MediaInfo]:
        """Stage A - discovery: one (flat) extraction. yt-dlp itself resolves short links and follows the
        site's pagination, so the full entry list comes back in order. Per-track details are NOT fetched here
        (see resolve_entries) - that keeps discovery to a handful of requests."""
        try:
            import yt_dlp  # type: ignore
        except ImportError as exc:
            raise MissingDependencyError("yt-dlp is not installed. Run: pip install yt-dlp") from exc
        opts = self._base_opts(cookies, log_cb, url)
        opts.update({"extract_flat": "in_playlist", "noplaylist": noplaylist, "skip_download": True})
        limiter = limiter_for(_throttle_key(url))

        def extract(run_opts: Dict[str, Any]) -> Any:
            with limiter.acquire():
                with yt_dlp.YoutubeDL(run_opts) as ydl:
                    return ydl.extract_info(url, download=False)

        try:
            raw = run_with_ssl_fallback(extract, opts, log_cb)
        except Exception as exc:  # yt-dlp raises DownloadError/ExtractorError and others
            info_err = classify_error(exc)
            if info_err.kind == network.RATE_LIMIT:
                limiter.penalize(info_err.retry_after or 30.0)
            raise EngineError(str(exc), info_err.kind) from exc
        if not raw:
            return None
        info = self._to_media_info(url, raw)
        if info.is_playlist:
            log_cb("INFO", f"Playlist discovery: {len(info.entries)} entries"
                           + (f" of {info.expected_count} reported by the site" if info.expected_count else "")
                           + (f"; {info.duplicates_removed} duplicate(s) removed" if info.duplicates_removed else "") + ".")
            if info.expected_count and len(info.entries) + info.duplicates_removed < info.expected_count:
                log_cb("WARNING", f"The site reports {info.expected_count} tracks but only "
                                  f"{len(info.entries) + info.duplicates_removed} were returned. "
                                  "Use Retry to try again; entries already found are kept.")
        return info

    # ------------------------------------------------------------------ stage B: metadata resolution
    _META_CACHE: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()
    _META_CACHE_MAX = 3000
    _meta_lock = threading.Lock()
    PERMANENT_STATUS = {network.DELETED: "deleted", network.PRIVATE: "private", network.RESTRICTED: "unavailable",
                        network.UNSUPPORTED: "unavailable", network.INVALID_URL: "unavailable"}

    @classmethod
    def _cache_get(cls, key: str) -> Optional[Dict[str, Any]]:
        with cls._meta_lock:
            value = cls._META_CACHE.get(key)
            if value is not None:
                cls._META_CACHE.move_to_end(key)
            return value

    @classmethod
    def _cache_put(cls, key: str, value: Dict[str, Any]) -> None:
        with cls._meta_lock:
            cls._META_CACHE[key] = value
            while len(cls._META_CACHE) > cls._META_CACHE_MAX:
                cls._META_CACHE.popitem(last=False)

    @staticmethod
    def _apply_metadata(entry: PlaylistEntry, data: Dict[str, Any]) -> None:
        title = str(data.get("title") or "").strip()
        if title:
            entry.title = title
        entry.thumbnail = _best_thumbnail(data) or entry.thumbnail
        entry.duration = _int(data.get("duration")) or entry.duration
        entry.size = _int(data.get("filesize") or data.get("filesize_approx")) or entry.size
        entry.uploader = str(data.get("uploader") or data.get("channel") or entry.uploader or "")
        heights = [_int(f.get("height")) or 0 for f in (data.get("formats") or []) if isinstance(f, dict)]
        entry.max_height = max(heights + [_int(data.get("height")) or 0]) or entry.max_height
        entry.status, entry.error = "ok", ""

    def resolve_entries(self, info: MediaInfo, cookies: Any, log_cb: LogCallback,
                        on_update: Callable[[PlaylistEntry], None],
                        should_stop: Callable[[], bool] = lambda: False,
                        indexes: Optional[List[int]] = None, workers: int = 2, min_interval: Optional[float] = None,
                        max_attempts: int = 4,
                        on_progress: Callable[[int, int], None] = lambda done, total: None) -> Dict[str, int]:
        """Stage B: complete the metadata of entries that lack a title or thumbnail.

        * metadata already returned by discovery is used as is; the cache avoids repeat requests;
        * every request goes through the shared per-site rate limiter; a 429 pauses ALL workers
          (Retry-After is honoured, otherwise exponential back-off with jitter);
        * deleted/private tracks stay in the list with an explicit status; failures never stop the others.
        Returns counts: resolved, unavailable, unresolved (retryable)."""
        import concurrent.futures
        try:
            import yt_dlp  # type: ignore
        except ImportError as exc:
            raise MissingDependencyError("yt-dlp is not installed. Run: pip install yt-dlp") from exc

        wanted = set(indexes) if indexes else None
        todo = [e for e in info.entries if e.needs_metadata and (wanted is None or e.index in wanted)]
        counts = {"resolved": 0, "unavailable": 0, "unresolved": 0}
        counts_lock = threading.Lock()
        total = len(todo)
        progress = {"done": 0}
        if not todo:
            return counts
        sample_url = todo[0].url
        limiter = limiter_for(_throttle_key(sample_url), min_interval=min_interval,
                              max_concurrent=max(1, int(workers)))
        base_opts = self._base_opts(cookies, log_cb, sample_url)
        base_opts.update({"extract_flat": False, "noplaylist": True, "skip_download": True, "no_warnings": True})
        local = threading.local()
        log_cb("INFO", f"Resolving details of {total} playlist item(s)...")

        def ydl() -> Any:
            if not hasattr(local, "ydl"):
                local.ydl = yt_dlp.YoutubeDL(dict(base_opts))     # one per thread: its login/client state is reused
            return local.ydl

        def finish(entry: PlaylistEntry, key: str) -> None:
            with counts_lock:
                counts[key] += 1
                progress["done"] += 1
                done = progress["done"]
            on_update(entry)
            on_progress(done, total)

        def resolve(entry: PlaylistEntry) -> None:
            cache_key = entry.id or entry.url
            cached = self._cache_get(cache_key)
            if cached is not None:
                self._apply_metadata(entry, cached)
                finish(entry, "resolved")
                return
            for attempt in range(1, max_attempts + 1):
                if should_stop():
                    return
                try:
                    with limiter.acquire(should_stop) as go:
                        if not go:
                            return
                        data = ydl().extract_info(entry.url, download=False, process=False)
                except Exception as exc:                      # noqa: BLE001 - classified below
                    err = classify_error(exc)
                    status = self.PERMANENT_STATUS.get(err.kind)
                    if status:                                 # permanent: keep the entry, explain, never retry
                        entry.status, entry.error = status, err.message
                        entry.available = False
                        finish(entry, "unavailable")
                        return
                    if err.kind == network.RATE_LIMIT:
                        wait = max(err.retry_after or 0.0, backoff_with_jitter(attempt))
                        limiter.penalize(wait)                 # every worker pauses, not just this one
                        log_cb("WARNING", f"Rate limited by the site; pausing {wait:.0f}s "
                                          f"(item {entry.index}, attempt {attempt}/{max_attempts}).")
                    elif err.transient:
                        limiter.penalize(backoff_with_jitter(attempt, base=1.0, cap=30.0))
                    last_error = err
                    if attempt == max_attempts or not (err.transient or err.kind == network.RATE_LIMIT):
                        entry.status = "rate_limited" if err.kind == network.RATE_LIMIT else "failed"
                        entry.error = last_error.message
                        finish(entry, "unresolved")
                        return
                    continue
                if not data:
                    entry.status, entry.error = "failed", "The site returned no information for this track."
                    finish(entry, "unresolved")
                    return
                self._cache_put(cache_key, {k: data.get(k) for k in
                                            ("title", "thumbnail", "thumbnails", "duration", "filesize",
                                             "filesize_approx", "uploader", "channel")})
                self._apply_metadata(entry, data)
                finish(entry, "resolved")
                return

        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, int(workers))) as pool:
            list(pool.map(resolve, todo))
        with counts_lock:
            counts["unresolved"] += sum(1 for e in todo if e.status == "loading")   # interrupted by should_stop
        log_cb("INFO", f"Details resolved: {counts['resolved']}, unavailable: {counts['unavailable']}, "
                       f"to retry: {counts['unresolved']}.")
        return counts

    @staticmethod
    def _to_media_info(url: str, raw: Dict[str, Any]) -> MediaInfo:
        info = MediaInfo(
            url=url, title=str(raw.get("title") or ""), id=str(raw.get("id") or ""),
            uploader=str(raw.get("uploader") or raw.get("channel") or ""),
            duration=_int(raw.get("duration")), upload_date=str(raw.get("upload_date") or ""),
            thumbnail=_best_thumbnail(raw),
        )
        if raw.get("_type") in ("playlist", "multi_video") or raw.get("entries") is not None:
            info.is_playlist = True
            info.expected_count = _int(raw.get("playlist_count") or raw.get("n_entries")) or 0
            index = 0
            seen = set()
            for entry in raw.get("entries") or []:
                index += 1                       # original position in the playlist (kept even for gaps/duplicates)
                if not entry:
                    info.entries.append(PlaylistEntry(index, "", "", False, status="unavailable",
                                                      error="The site did not return this item (deleted or private)."))
                    continue
                ident = str(entry.get("id") or "")
                entry_url = _entry_url(entry)
                key = ident or entry_url
                if key and key in seen:          # the same track returned twice (e.g. overlapping pages)
                    info.duplicates_removed += 1
                    continue
                if key:
                    seen.add(key)
                title = str(entry.get("title") or "").strip()      # empty = still to be resolved, never a fake name
                gone = title.lower() in _DELETED_TITLES
                available = bool(entry_url) and not gone
                status = "ok" if (title or not available) else "loading"
                error = ""
                if gone:
                    status, error = ("private" if "private" in title.lower() else "deleted"), "Removed or private."
                elif not entry_url:
                    status, error = "unavailable", "The site gave no link for this track (deleted or private)."
                info.entries.append(PlaylistEntry(
                    index, title, entry_url, available, ident, _best_thumbnail(entry), _int(entry.get("duration")),
                    _int(entry.get("filesize") or entry.get("filesize_approx")),
                    str(entry.get("uploader") or entry.get("channel") or ""), status, error))
            return info
        for fmt in raw.get("formats") or []:
            if not isinstance(fmt, dict) or fmt.get("format_note") == "storyboard" or fmt.get("ext") == "mhtml":
                continue
            info.formats.append(FormatInfo(
                format_id=str(fmt.get("format_id", "")), ext=str(fmt.get("ext") or ""),
                height=_effective_height(fmt), fps=fmt.get("fps"),
                vcodec=str(fmt.get("vcodec") or "none"), acodec=str(fmt.get("acodec") or "none"),
                filesize=_int(fmt.get("filesize") or fmt.get("filesize_approx")), abr=fmt.get("abr"),
            ))
        return info

    # ------------------------------------------------------------------ download
    def download(self, request: DownloadRequest, progress_cb: ProgressCallback,
                 log_cb: LogCallback, cancel: CancelToken) -> DownloadResult:
        try:
            import yt_dlp  # type: ignore
        except ImportError as exc:
            raise MissingDependencyError("yt-dlp is not installed. Run: pip install yt-dlp") from exc

        quality, ffmpeg = request.quality, request.ffmpeg
        ffmpeg_ok = ffmpeg.available
        state = {"stage": "downloading", "title": ""}

        def hook(data: Dict[str, Any]) -> None:
            cancel.raise_if_cancelled()
            status = data.get("status")
            if status == "downloading":
                total = _int(data.get("total_bytes") or data.get("total_bytes_estimate")) or 0
                done = _int(data.get("downloaded_bytes")) or 0
                percent = (done / total * 100.0) if total else -1.0
                progress_cb(ProgressInfo(
                    percent=min(percent, 100.0), speed=float(data.get("speed") or 0.0),
                    eta=_int(data.get("eta")), downloaded=done, total=total, stage="downloading",
                    engine=self.name, title=state["title"], filename=str(data.get("filename", "")),
                ))
            elif status == "finished":
                progress_cb(ProgressInfo(percent=100.0, stage="finished", engine=self.name, title=state["title"]))

        def pp_hook(data: Dict[str, Any]) -> None:
            cancel.raise_if_cancelled()
            if data.get("status") == "started":
                stage = "converting" if data.get("postprocessor") == "ExtractAudio" else "merging"
                progress_cb(ProgressInfo(percent=-1.0, stage=stage, engine=self.name, title=state["title"]))

        opts = self._base_opts(request.cookies, log_cb, request.url)
        opts.update({
            "format": ytdlp_format(quality, ffmpeg_ok),
            "format_sort": ytdlp_sort(quality),
            "outtmpl": str(request.work_dir / f"{TEMP_STEM}.%(ext)s"),
            "noplaylist": request.noplaylist,
            "progress_hooks": [hook], "postprocessor_hooks": [pp_hook],
            "continuedl": True, "writethumbnail": False,
        })
        self._speed_options(opts, request, log_cb)
        if ffmpeg_ok:
            opts["ffmpeg_location"] = ffmpeg.location
            if not quality.is_audio:
                opts["merge_output_format"] = quality.container
            elif quality.audio_format == "mp3":
                opts["postprocessors"] = [{
                    "key": "FFmpegExtractAudio", "preferredcodec": "mp3",
                    "preferredquality": str(quality.audio_bitrate or 0),
                }]
        elif quality.is_audio and quality.audio_format == "mp3":
            log_cb("WARNING", "FFmpeg not found: MP3 conversion skipped; the original audio format will be saved.")
        if not ffmpeg_ok and not quality.is_audio:
            log_cb("WARNING", "FFmpeg not found: downloading single-file streams only (quality may be limited).")

        limiter = limiter_for(_throttle_key(request.url))
        holder: Dict[str, Any] = {}

        def run_download(run_opts: Dict[str, Any]) -> None:
            with yt_dlp.YoutubeDL(run_opts) as ydl:
                # process=False returns the raw extraction (formats not yet selected), which is
                # yt-dlp's documented pattern for inspecting info before calling process_ie_result.
                with limiter.acquire():
                    raw_info = ydl.extract_info(request.url, download=False, process=False)
                holder["raw"] = raw_info
                if raw_info:
                    state["title"] = str(raw_info.get("title") or "")
                    self._check_resolution(raw_info, quality, log_cb)
                    cancel.raise_if_cancelled()
                    ydl.process_ie_result(raw_info, download=True)
                else:
                    ydl.download([request.url])

        try:
            run_with_ssl_fallback(run_download, opts, log_cb)
            raw = holder.get("raw")
        except DownloadCancelled:
            raise
        except Exception as exc:
            if cancel.is_cancelled:
                raise DownloadCancelled() from exc
            if isinstance(exc, EngineError):
                raise
            if "requested format is not available" in str(exc).lower() and not ffmpeg_ok and not quality.is_audio:
                raise EngineError(
                    "No single-file stream exists for this video (YouTube serves separate video and audio "
                    "streams). Install FFmpeg to download it - see Settings > FFmpeg.", "unsupported") from exc
            err = classify_error(exc)
            if err.kind == network.RATE_LIMIT:
                limiter.penalize(err.retry_after or 30.0)       # all workers back off together
            raise EngineError(str(exc), err.kind) from exc

        output = find_output_file(request.work_dir)
        if output is not None and (request.work_dir / (output.name + ".part")).exists():
            output = None
        if output is None:
            raise EngineError("yt-dlp finished but produced no output file.", "corrupted")
        height = None
        if raw:
            heights = [h for h in (_effective_height(f) for f in raw.get("formats") or []) if h]
            height = _int(raw.get("height")) or (pick_height(heights, quality.max_height) if heights else None)
        return DownloadResult(
            file_path=output, engine=self.name, title=state["title"],
            resolution=f"{height}p" if height and not quality.is_audio else ("audio" if quality.is_audio else ""),
            container=output.suffix.lstrip("."), size=output.stat().st_size,
            thumbnail=_best_thumbnail(raw) if raw and raw.get("_type") != "playlist" else "",
        )

    @staticmethod
    def _check_resolution(raw: Dict[str, Any], quality: QualitySpec, log_cb: LogCallback) -> None:
        """Refuse to exceed the requested maximum resolution (closest lower one is used if present)."""
        if quality.is_audio or not quality.max_height or raw.get("_type") == "playlist":
            return
        formats = [FormatInfo(format_id="x", height=_effective_height(f), vcodec=str(f.get("vcodec") or "none"))
                   for f in raw.get("formats") or [] if isinstance(f, dict)]
        heights = available_heights(formats)
        if not heights:
            return
        chosen = pick_height(heights, quality.max_height)
        if chosen is None:
            raise EngineError(
                f"No resolution at or below {quality.max_height}p is available (lowest is {min(heights)}p).",
                "unsupported",
            )
        if chosen < quality.max_height:
            log_cb("INFO", f"{quality.max_height}p is not available; using the closest lower resolution ({chosen}p).")
