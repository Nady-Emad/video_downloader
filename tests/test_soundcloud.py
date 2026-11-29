"""SoundCloud playlists: discovery, metadata resolution, rate limiting, audio validation, engine routing, SSL.

yt-dlp is replaced by a scripted fake, so these tests are repeatable and never contact SoundCloud.
They prove OUR logic. Pagination itself is performed by yt-dlp's own extractor (not re-implemented here)."""
import shutil
import subprocess
import sys
import types
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime

import pytest

from core.cookie_manager import CookieConfig
from core.download_history import STATUS_COMPLETED
from core.download_queue import DownloadQueue, TaskStatus
from core.fallback_manager import FallbackManager, expects_video
from core.ffmpeg_manager import FfmpegManager
from core.platform_detector import SOUNDCLOUD, TIKTOK, YOUTUBE, detect_platform
from core.quality_manager import build_spec
from core.task_runner import TaskRunner
from engines import ytdlp_engine
from engines.base_engine import CancelToken, EngineError, MediaInfo, PlaylistEntry
from engines.gallery_dl_engine import GalleryDlEngine
from engines.youget_engine import YouGetEngine
from engines.ytdlp_engine import YtdlpEngine, run_with_ssl_fallback
from tests.helpers import FakeEngine, FakeFfmpeg
from tests.test_runner import SETTINGS, Recorder
from utils import network
from utils.rate_limiter import (
    HostRateLimiter, backoff_with_jitter, parse_retry_after, retry_after_from_exception,
)

SHORT_URL = "https://on.soundcloud.com/ye9oFScFRRYIEX0P7d"
SET_URLS = [
    SHORT_URL,
    "https://soundcloud.com/christian-library/sets/tasbe7a-kiahk_thu-anba-rafa2el",
    "https://soundcloud.com/martina-nader-2/sets/otu7uc7gb17o",
    "https://soundcloud.com/peter-bassem/sets/urkjog3s49pu",
]


# ----------------------------------------------------------------------------- fakes
class FakeClock:
    def __init__(self):
        self.now = 1000.0
        self.slept = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.slept += seconds
        self.now += seconds


def fake_limiter(clock, interval=0.0, workers=1):
    return HostRateLimiter(interval, workers, clock=clock, sleep=clock.sleep)


class HttpError(Exception):
    def __init__(self, text, headers=None):
        super().__init__(text)
        self.headers = headers or {}


def install_fake_ytdlp(monkeypatch, flat, resolver=None, playlist_count=None, limiter=None):
    """Replace yt_dlp. `flat` = entries of the flat playlist; `resolver(url)` returns/raises per track."""
    calls = {"flat": [], "resolve": []}

    class FakeYDL:
        def __init__(self, opts):
            self.opts = opts

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def extract_info(self, url, download=False, process=True):
            if self.opts.get("extract_flat"):
                calls["flat"].append(url)
                data = {"_type": "playlist", "title": "Set", "entries": flat}
                if playlist_count is not None:
                    data["playlist_count"] = playlist_count
                return data
            calls["resolve"].append(url)
            return resolver(url)

    monkeypatch.setitem(sys.modules, "yt_dlp", types.SimpleNamespace(YoutubeDL=FakeYDL))
    monkeypatch.setattr(YtdlpEngine, "_META_CACHE", type(YtdlpEngine._META_CACHE)())
    if limiter is not None:
        monkeypatch.setattr(ytdlp_engine, "limiter_for", lambda *a, **k: limiter)
    return calls


def flat_track(i, **extra):
    item = {"id": str(i), "url": f"https://soundcloud.com/u/track-{i}", "ie_key": "Soundcloud"}
    item.update(extra)
    return item


def discover(engine=None, url=SHORT_URL):
    logs = []
    info = (engine or YtdlpEngine()).fetch_info(url, CookieConfig(), False, lambda lvl, msg: logs.append((lvl, msg)))
    return info, logs


def resolve(info, **kw):
    updates = []
    counts = YtdlpEngine().resolve_entries(info, CookieConfig(), lambda *a: None, updates.append, **kw)
    return counts, updates


def detail(i):
    return {"title": f"Track {i} real title", "thumbnail": f"https://i1.sndcdn.com/artworks-{i}-large.jpg",
            "duration": 60 + i, "uploader": "Artist"}


# ----------------------------------------------------------------------------- 1-4 discovery
def test_short_and_set_urls_are_soundcloud_and_passed_to_ytdlp_unchanged(monkeypatch):
    for url in SET_URLS:
        assert detect_platform(url) == SOUNDCLOUD
    calls = install_fake_ytdlp(monkeypatch, [flat_track(1)])
    discover(url=SHORT_URL)
    assert calls["flat"] == [SHORT_URL]        # yt-dlp's own extractor resolves the short link


def test_whole_playlist_is_returned_without_any_item_limit(monkeypatch):
    install_fake_ytdlp(monkeypatch, [flat_track(i, title=f"T{i}") for i in range(1, 251)], playlist_count=250)
    info, logs = discover()
    assert len(info.entries) == 250 and info.expected_count == 250
    assert [e.index for e in info.entries] == list(range(1, 251))          # order preserved
    assert not any(level == "WARNING" for level, _ in logs)


def test_incomplete_pagination_is_reported_not_hidden(monkeypatch):
    install_fake_ytdlp(monkeypatch, [flat_track(i, title="x") for i in range(1, 101)], playlist_count=120)
    info, logs = discover()
    assert len(info.entries) == 100                                         # nothing invented
    assert any("reports 120" in msg for level, msg in logs if level == "WARNING")


def test_duplicates_are_removed_but_original_positions_are_kept(monkeypatch):
    install_fake_ytdlp(monkeypatch, [flat_track(1, title="a"), flat_track(2, title="b"),
                                     flat_track(2, title="b"), flat_track(3, title="c")])
    info, _ = discover()
    assert [e.id for e in info.entries] == ["1", "2", "3"]
    assert [e.index for e in info.entries] == [1, 2, 4] and info.duplicates_removed == 1


def test_missing_titles_are_never_replaced_by_fake_names(monkeypatch):
    install_fake_ytdlp(monkeypatch, [flat_track(i) for i in range(1, 14)])
    info, _ = discover()
    assert all(e.title == "" and e.status == "loading" and e.needs_metadata for e in info.entries)
    assert not any("Video" in e.title for e in info.entries)


def test_deleted_private_and_linkless_tracks_stay_visible_with_a_status(monkeypatch):
    flat = [flat_track(1, title="ok"), None, flat_track(3, title="[Deleted video]"),
            flat_track(4, title="[Private video]"), {"id": "5", "title": "no link"}]
    install_fake_ytdlp(monkeypatch, flat)
    info, _ = discover()
    assert len(info.entries) == 5
    assert [e.status for e in info.entries] == ["ok", "unavailable", "deleted", "private", "unavailable"]
    assert [e.available for e in info.entries] == [True, False, False, False, False]
    assert info.entries[2].error and info.entries[4].error


# ----------------------------------------------------------------------------- 5 resolution
def test_existing_metadata_is_used_first_no_extra_requests(monkeypatch):
    flat = [flat_track(i, title=f"T{i}", thumbnail=f"https://x/{i}.jpg") for i in (1, 2, 3)]
    calls = install_fake_ytdlp(monkeypatch, flat, resolver=lambda u: pytest.fail("must not be requested"))
    info, _ = discover()
    counts, updates = resolve(info)
    assert calls["resolve"] == [] and updates == [] and counts["resolved"] == 0


def test_missing_titles_thumbnails_and_durations_are_resolved_in_order(monkeypatch):
    clock = FakeClock()
    install_fake_ytdlp(monkeypatch, [flat_track(i) for i in range(1, 7)],
                       resolver=lambda u: detail(int(u.rsplit("-", 1)[1])), limiter=fake_limiter(clock))
    info, _ = discover()
    progress = []
    counts, updates = resolve(info, on_progress=lambda d, t: progress.append((d, t)))
    assert counts == {"resolved": 6, "unavailable": 0, "unresolved": 0}
    assert [e.title for e in info.entries] == [f"Track {i} real title" for i in range(1, 7)]
    assert all(e.thumbnail.endswith("-large.jpg") and e.duration and e.uploader == "Artist" for e in info.entries)
    assert all(e.status == "ok" for e in info.entries) and len(updates) == 6
    assert progress[-1] == (6, 6)


def test_resolved_metadata_is_cached_so_reanalysis_makes_no_new_requests(monkeypatch):
    clock = FakeClock()
    calls = install_fake_ytdlp(monkeypatch, [flat_track(1), flat_track(2)],
                               resolver=lambda u: detail(int(u.rsplit("-", 1)[1])), limiter=fake_limiter(clock))
    info, _ = discover()
    resolve(info)
    first = len(calls["resolve"])
    info2, _ = discover()
    resolve(info2)
    assert first == 2 and len(calls["resolve"]) == 2 and info2.entries[0].title == "Track 1 real title"


def test_deleted_track_on_resolve_is_permanent_and_not_retried(monkeypatch):
    clock = FakeClock()
    def resolver(url):
        if url.endswith("track-2"):
            raise HttpError("ERROR: [soundcloud] 2: HTTP Error 404: Not Found")
        if url.endswith("track-3"):
            raise HttpError("ERROR: This track is private")
        return detail(int(url.rsplit("-", 1)[1]))
    calls = install_fake_ytdlp(monkeypatch, [flat_track(i) for i in (1, 2, 3, 4)], resolver=resolver,
                               limiter=fake_limiter(clock))
    info, _ = discover()
    counts, _ = resolve(info)
    assert [e.status for e in info.entries] == ["ok", "deleted", "private", "ok"]
    assert counts["unavailable"] == 2 and counts["resolved"] == 2
    assert calls["resolve"].count("https://soundcloud.com/u/track-2") == 1          # never retried
    assert len(info.entries) == 4 and info.entries[1].error                          # entries kept, reason shown


# ----------------------------------------------------------------------------- 8-10 rate limiting
def test_http_429_pauses_all_workers_and_retries_then_succeeds(monkeypatch):
    clock = FakeClock()
    limiter = fake_limiter(clock)
    seen = {}
    def resolver(url):
        seen[url] = seen.get(url, 0) + 1
        if seen[url] == 1:
            raise HttpError("ERROR: [soundcloud] HTTP Error 429: Too Many Requests")
        return detail(1)
    install_fake_ytdlp(monkeypatch, [flat_track(1)], resolver=resolver, limiter=limiter)
    info, _ = discover()
    counts, _ = resolve(info)
    assert counts["resolved"] == 1 and info.entries[0].status == "ok"
    assert clock.slept >= 1.0                         # it really waited before the retry instead of hammering


def test_retry_after_header_is_honoured(monkeypatch):
    clock = FakeClock()
    seen = {}
    def resolver(url):
        seen[url] = seen.get(url, 0) + 1
        if seen[url] == 1:
            raise HttpError("HTTP Error 429: Too Many Requests", headers={"Retry-After": "45"})
        return detail(1)
    install_fake_ytdlp(monkeypatch, [flat_track(1)], resolver=resolver, limiter=fake_limiter(clock))
    info, _ = discover()
    resolve(info)
    assert clock.slept >= 45.0


def test_persistent_429_keeps_partial_results_and_retry_only_touches_unresolved(monkeypatch):
    clock = FakeClock()
    state = {"blocked": True}
    def resolver(url):
        if url.endswith("track-2") and state["blocked"]:
            raise HttpError("HTTP Error 429: Too Many Requests", headers={"Retry-After": "1"})
        return detail(int(url.rsplit("-", 1)[1]))
    calls = install_fake_ytdlp(monkeypatch, [flat_track(i) for i in (1, 2, 3)], resolver=resolver,
                               limiter=fake_limiter(clock))
    info, _ = discover()
    counts, _ = resolve(info, max_attempts=2)
    assert [e.status for e in info.entries] == ["ok", "rate_limited", "ok"]       # 1 and 3 are preserved
    assert counts["unresolved"] == 1 and info.entries[1].retryable
    state["blocked"] = False
    before = len(calls["resolve"])
    counts, _ = resolve(info, indexes=[e.index for e in info.entries if e.retryable])
    assert counts["resolved"] == 1 and info.entries[1].title == "Track 2 real title"
    assert len(calls["resolve"]) - before == 1                                      # only track 2 was requested


def test_exponential_backoff_with_jitter_and_cap():
    assert backoff_with_jitter(1, base=2, rng=lambda: 1.0) == 2
    assert backoff_with_jitter(2, base=2, rng=lambda: 1.0) == 4
    assert backoff_with_jitter(3, base=2, rng=lambda: 1.0) == 8
    assert backoff_with_jitter(3, base=2, rng=lambda: 0.0) == 4                    # jitter: 50-100 %
    assert backoff_with_jitter(20, base=2, rng=lambda: 1.0) == 120                 # capped


def test_retry_after_parsing_numbers_dates_and_exception_chain():
    assert parse_retry_after("30") == 30 and parse_retry_after("nonsense") is None and parse_retry_after(None) is None
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    assert parse_retry_after(format_datetime(now + timedelta(seconds=90), usegmt=True), now=now) == 90
    inner = HttpError("429", headers={"Retry-After": "12"})
    outer = Exception("wrapper")
    outer.exc_info = (type(inner), inner, None)                                     # how yt-dlp wraps HTTP errors
    assert retry_after_from_exception(outer) == 12
    assert retry_after_from_exception(Exception("HTTP Error 429, Retry-After: 8")) == 8
    info = network.classify_error(inner.__class__("HTTP Error 429: Too Many Requests"))
    assert info.kind == network.RATE_LIMIT and info.transient


def test_shared_limiter_spaces_requests_and_one_429_blocks_everyone():
    clock = FakeClock()
    limiter = fake_limiter(clock, interval=0.5, workers=2)
    starts = []
    for _ in range(3):
        with limiter.acquire():
            starts.append(clock.now)
    assert starts[1] - starts[0] >= 0.5 and starts[2] - starts[1] >= 0.5
    limiter.penalize(10)
    with limiter.acquire():
        assert clock.now - starts[2] >= 10


def test_limiter_stops_waiting_when_cancelled():
    clock = FakeClock()
    limiter = fake_limiter(clock)
    limiter.penalize(100)
    with limiter.acquire(should_stop=lambda: True) as ok:
        assert ok is False


def test_fallback_manager_honours_retry_after_for_429(tmp_path):
    attempts = []
    def behavior(request, attempt, cancel):
        attempts.append(attempt)
        if attempt == 1:
            try:
                raise HttpError("HTTP Error 429", headers={"Retry-After": "30"})
            except HttpError as cause:
                raise EngineError("HTTP Error 429: Too Many Requests", network.RATE_LIMIT) from cause
    engine = FakeEngine("yt-dlp", behavior)
    manager = FallbackManager([engine], FakeFfmpeg(), max_retries=1, retry_delay=0)
    slept = []
    import core.fallback_manager as fm_module
    monkey_sleep = fm_module.interruptible_sleep
    fm_module.interruptible_sleep = lambda seconds, event: slept.append(seconds) or True
    try:
        manager.run("https://soundcloud.com/u/t", SOUNDCLOUD, build_spec("audio", "mp4", 192), CookieConfig(),
                    tmp_path, lambda t: t, lambda p: None, lambda l, m: None, CancelToken())
    finally:
        fm_module.interruptible_sleep = monkey_sleep
    assert attempts == [1, 2] and slept and slept[0] >= 30.0                        # Retry-After honoured


# ----------------------------------------------------------------------------- 11 SSL
def test_ssl_certificate_errors_are_classified_with_an_actionable_message():
    text = "curl: (60) SSL certificate OpenSSL verify result: unable to get local issuer certificate (20)"
    info = network.classify_error(Exception(text))
    assert info.kind == network.SSL_CERT and "never turned off" in info.message
    assert not info.transient


def test_ssl_failure_of_impersonation_client_retries_with_standard_client_and_keeps_verification():
    seen = []
    def call(opts):
        seen.append(dict(opts))
        if "impersonate" in opts:
            raise Exception("curl: (60) SSL certificate OpenSSL verify result: unable to get local issuer certificate")
        return "ok"
    logs = []
    assert run_with_ssl_fallback(call, {"impersonate": object(), "quiet": True}, lambda l, m: logs.append(m)) == "ok"
    assert len(seen) == 2 and "impersonate" not in seen[1]
    assert not any(o.get("nocheckcertificate") or o.get("no_check_certificate") for o in seen)   # never disabled
    with pytest.raises(Exception):                                                  # other errors are not swallowed
        run_with_ssl_fallback(lambda o: (_ for _ in ()).throw(Exception("HTTP Error 500")), {"impersonate": 1},
                              lambda l, m: None)


def test_impersonation_is_not_used_for_soundcloud_youtube_but_is_for_tiktok():
    assert not ytdlp_engine._wants_impersonation(SHORT_URL)
    assert not ytdlp_engine._wants_impersonation("https://www.youtube.com/watch?v=abc")
    assert ytdlp_engine._wants_impersonation("https://www.tiktok.com/@u/video/1")
    assert detect_platform("https://www.tiktok.com/@u/video/1") == TIKTOK


def test_certificate_environment_points_at_the_bundled_certifi_file(monkeypatch):
    certifi = pytest.importorskip("certifi")
    from utils import certs
    for name in certs._ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    applied = certs.configure()
    import os
    assert os.environ["SSL_CERT_FILE"] == certifi.where() and "SSL_CERT_FILE" in applied
    monkeypatch.setenv("SSL_CERT_FILE", "/definitely/missing.pem")
    certs.configure()
    assert os.environ["SSL_CERT_FILE"] == certifi.where()                          # a broken value is repaired
    spec = open("VideoDownloader.spec", encoding="utf-8").read()
    assert 'collect_data_files("certifi")' in spec                                  # bundled inside the exe


# ----------------------------------------------------------------------------- 14 routing
def test_gallery_dl_and_you_get_are_never_used_for_soundcloud():
    spec = build_spec("720", "mp4", 192)
    for engine in (GalleryDlEngine(), YouGetEngine()):
        ok, reason = engine.supports(SOUNDCLOUD, spec, CookieConfig())
        assert not ok and "yt-dlp" in reason
        ok, _ = engine.supports(SOUNDCLOUD, build_spec("audio", "mp4", 192), CookieConfig())
        assert not ok
    assert YtdlpEngine().supports(SOUNDCLOUD, spec, CookieConfig())[0] or not YtdlpEngine().is_installed()


def test_soundcloud_failure_keeps_the_original_error_and_does_not_try_other_engines(tmp_path):
    primary = FakeEngine("yt-dlp", lambda r, a, c: (_ for _ in ()).throw(EngineError("HTTP Error 403", network.RESTRICTED)))
    gallery = FakeEngine("gallery-dl", platforms={TIKTOK})            # would be 'unsupported' for SoundCloud
    manager = FallbackManager([primary, gallery], FakeFfmpeg(), max_retries=0, retry_delay=0)
    from core.fallback_manager import DownloadFailed
    with pytest.raises(DownloadFailed) as caught:
        manager.run("https://soundcloud.com/u/t", SOUNDCLOUD, build_spec("720", "mp4", 192), CookieConfig(),
                    tmp_path, lambda t: t, lambda p: None, lambda l, m: None, CancelToken())
    assert "403" in caught.value.info.message and not gallery.calls


# ----------------------------------------------------------------------------- 12-13, 20 audio / video validation
needs_ffmpeg = pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="ffmpeg missing")


@pytest.fixture(scope="module")
def media(tmp_path_factory):
    d = tmp_path_factory.mktemp("sc")
    files = {"mp3": d / "t.mp3", "m4a": d / "t.m4a", "mp4": d / "v.mp4", "audio_in_mp4": d / "a.mp4"}
    sine = ["-f", "lavfi", "-i", "sine=frequency=440:duration=1"]
    video = ["-f", "lavfi", "-i", "testsrc=duration=1:size=128x72:rate=10"]
    run = lambda *a: subprocess.run(["ffmpeg", "-y", "-loglevel", "error", *a], check=True)
    run(*sine, str(files["mp3"]))
    run(*sine, "-c:a", "aac", str(files["m4a"]))
    run(*sine, "-c:a", "aac", str(files["audio_in_mp4"]))
    run(*video, *sine, "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(files["mp4"]))
    return files


@needs_ffmpeg
def test_audio_files_are_validated_as_audio_and_need_no_video_stream(media):
    fm = FfmpegManager()
    for key in ("mp3", "m4a"):
        assert fm.validate_audio_file(media[key]).ok
        assert fm.validate_media_file(media[key], "auto").ok          # audio extension -> audio rules
        assert not fm.validate_video_file(media[key]).ok              # but they are not valid VIDEOS
    assert fm.validate_video_file(media["mp4"]).ok and fm.validate_media_file(media["mp4"]).ok
    assert not fm.validate_media_file(media["audio_in_mp4"], "video").ok      # the black-video protection stays
    assert fm.validate_audio_file(media["mp3"], expected_duration=10).warnings    # much shorter than reported


def test_which_rules_apply():
    video_spec, audio_spec = build_spec("720", "mp4", 192), build_spec("audio", "mp4", 192)
    from pathlib import Path
    assert not expects_video(video_spec, SOUNDCLOUD, Path("x.mp4"))                # SoundCloud is audio content
    assert not expects_video(audio_spec, YOUTUBE, Path("x.mp3"))
    assert not expects_video(video_spec, "Other", Path("x.m4a"))                   # a real audio file from another site
    assert expects_video(video_spec, YOUTUBE, Path("x.mp4"))
    assert expects_video(video_spec, YOUTUBE, Path("x.m4a"))                       # YouTube audio-only 'video' still rejected
    assert expects_video(video_spec, "Other", Path("x.mp4"))


@needs_ffmpeg
def test_soundcloud_track_with_default_video_quality_is_accepted_as_audio(media, tmp_path):
    """The reported bug: 'The downloaded file contains no video stream (audio only)' for SoundCloud tracks."""
    engine = FakeEngine("yt-dlp", lambda request, attempt, cancel: _copy(media["m4a"], request.work_dir / "media.m4a"))
    manager = FallbackManager([engine], FfmpegManager(), max_retries=0, retry_delay=0)
    result = manager.run("https://soundcloud.com/u/t", SOUNDCLOUD, build_spec("720", "mp4", 192), CookieConfig(),
                         tmp_path, lambda t: t, lambda p: None, lambda l, m: None, CancelToken(), title_hint="Song")
    assert result.file_path.suffix == ".m4a" and result.file_path.exists()


def _copy(src, dst):
    shutil.copyfile(src, dst)
    return dst


# ----------------------------------------------------------------------------- 17-19 downloads and queue
def sc_playlist(n=5, missing_titles=()):
    entries = [PlaylistEntry(i, "" if i in missing_titles else f"Song {i}", f"https://soundcloud.com/u/track-{i}",
                             True, str(i), status="loading" if i in missing_titles else "ok")
               for i in range(1, n + 1)]
    return MediaInfo(url="u", title="Tasbe7a", is_playlist=True, entries=entries)


def run_task(tmp_path, engine, items="", url="https://soundcloud.com/u/sets/s"):
    queue = DownloadQueue()
    task = queue.add(url, build_spec("audio", "mp4", 192), str(tmp_path / "dl"), playlist_items=items)
    from core.download_history import DownloadHistory
    history = DownloadHistory(tmp_path / "h.db")
    rec = Recorder()
    runner = TaskRunner(task, SETTINGS, CookieConfig(), FakeFfmpeg(), [engine], history, rec, CancelToken())
    return runner.run(), history, rec


def test_whole_soundcloud_playlist_downloads_even_when_titles_were_not_resolved(tmp_path):
    engine = FakeEngine("yt-dlp", info=sc_playlist(5, missing_titles={2, 4}), title="Real name from download")
    (status, _), history, _ = run_task(tmp_path, engine)
    names = sorted(p.name for p in (tmp_path / "dl" / "Tasbe7a").iterdir() if not p.name.startswith("."))
    assert status == TaskStatus.COMPLETED and len(names) == 5
    assert "02 - Real name from download.mp4" in names and "01 - Song 1.mp4" in names
    assert len(history.search()) == 5


def test_selected_tracks_only_and_numbering_follows_playlist_position(tmp_path):
    engine = FakeEngine("yt-dlp", info=sc_playlist(5))
    (status, _), _, _ = run_task(tmp_path, engine, items="2,5")
    names = sorted(p.name for p in (tmp_path / "dl" / "Tasbe7a").iterdir() if not p.name.startswith("."))
    assert status == TaskStatus.COMPLETED and names == ["02 - Song 2.mp4", "05 - Song 5.mp4"]


def test_queue_continues_after_a_failed_track_and_retry_downloads_only_the_failed_one(tmp_path):
    state = {"fail": True}
    def behavior(request, attempt, cancel):
        if request.url.endswith("track-3") and state["fail"]:
            raise EngineError("HTTP Error 404: Not Found")
    engine = FakeEngine("yt-dlp", behavior, info=sc_playlist(4))
    (status, message), history, rec = run_task(tmp_path, engine)
    folder = tmp_path / "dl" / "Tasbe7a"
    assert status == TaskStatus.COMPLETED and "problems" in message                  # others were not stopped
    assert sorted(p.name for p in folder.iterdir() if not p.name.startswith('.')) == ["01 - Song 1.mp4", "02 - Song 2.mp4", "04 - Song 4.mp4"]
    state["fail"] = False
    before = len(engine.calls)
    (status, _), _, _ = run_task(tmp_path, engine)                                    # "Retry": same task again
    assert status == TaskStatus.COMPLETED
    assert len(engine.calls) - before == 1 and engine.calls[-1].url.endswith("track-3")   # only the failed track
    assert len([p for p in folder.iterdir() if not p.name.startswith('.')]) == 4


def test_unavailable_tracks_are_skipped_with_a_reason_but_listed(tmp_path):
    info = sc_playlist(3)
    info.entries[1].available, info.entries[1].status, info.entries[1].error = False, "deleted", "Removed or private."
    engine = FakeEngine("yt-dlp", info=info)
    (status, message), _, rec = run_task(tmp_path, engine)
    assert status == TaskStatus.COMPLETED and "problems" in message
    assert any("unavailable" in m.lower() and "Song 2" in m for _, m in rec.logs)


def test_fallback_backoff_for_429_without_header_is_jittered(tmp_path):
    def behavior(request, attempt, cancel):
        if attempt == 1:
            raise EngineError("HTTP Error 429: Too Many Requests", network.RATE_LIMIT)
    engine = FakeEngine("yt-dlp", behavior)
    manager = FallbackManager([engine], FakeFfmpeg(), max_retries=1, retry_delay=4)
    slept = []
    import core.fallback_manager as fm_module
    original = fm_module.interruptible_sleep
    fm_module.interruptible_sleep = lambda seconds, event: slept.append(seconds) or True
    try:
        manager.run("https://soundcloud.com/u/t", SOUNDCLOUD, build_spec("audio", "mp4", 192), CookieConfig(),
                    tmp_path, lambda t: t, lambda p: None, lambda l, m: None, CancelToken())
    finally:
        fm_module.interruptible_sleep = original
    assert 48.0 <= slept[0] <= 60.0       # SoundCloud's quota window is minutes long: first cooldown ~60 s, jittered


def test_playlist_finished_with_problems_can_be_retried_from_the_queue_but_clean_ones_cannot():
    queue = DownloadQueue()
    partial = queue.add("https://soundcloud.com/u/sets/a", build_spec("audio", "mp4", 192), "d")
    clean = queue.add("https://soundcloud.com/u/sets/b", build_spec("audio", "mp4", 192), "d")
    queue.set_status(partial.id, TaskStatus.COMPLETED, "Completed with problems: 3 downloaded, 1 failed.")
    queue.set_status(clean.id, TaskStatus.COMPLETED, "")
    assert queue.retry(partial.id) and queue.get(partial.id).status == TaskStatus.PENDING
    assert not queue.retry(clean.id)


def test_playlist_panel_has_the_selection_and_status_api():
    """The Qt panel cannot be instantiated here (no PyQt6); check the pieces the new flow relies on exist."""
    import pathlib
    source = (pathlib.Path(__file__).resolve().parent.parent / "gui" / "widgets.py").read_text(encoding="utf-8")
    for member in ("def update_entry", "def set_progress_text", "def unresolved_indexes", "retry_requested",
                   "def _selectable", "def _set_all", "def selected_indices"):
        assert member in source
    assert "Video {" not in source and 'f"Video' not in source               # no made-up titles in the list


def test_playlist_stops_cleanly_when_the_rate_limit_persists(tmp_path):
    """After the long cooldowns are exhausted the remaining tracks are not hammered one by one."""
    info = sc_playlist(4)
    def behavior(request, attempt, cancel):
        if request.url.endswith("track-2"):
            raise EngineError("HTTP Error 429: Too Many Requests", network.RATE_LIMIT)
    engine = FakeEngine("yt-dlp", behavior, info=info)
    (status, message), _, rec = run_task(tmp_path, engine)
    texts = " ".join(m for _, m in rec.logs)
    assert "rate limit is still active" in texts and "use Retry" in texts
    assert "2 item(s) were not attempted" in texts           # tracks 3 and 4 were not hammered
    assert status == TaskStatus.COMPLETED and "problems" in message      # so the queue offers Retry


def test_item_numbers_in_log_show_position_and_playlist_index(tmp_path):
    info = sc_playlist(3)
    (status, _), _, rec = run_task(tmp_path, FakeEngine("yt-dlp", info=info))
    assert any("1/3 (#1 in the playlist)" in m for _, m in rec.logs)


def test_invisible_direction_marks_are_removed_from_file_names():
    from utils.file_manager import sanitize_filename
    name = sanitize_filename("\u202bفي واحد بيحبك\u202c - \u202bفريق قلب داود")
    assert not any(ch in name for ch in "\u202b\u202c\u200f") and name.startswith("في واحد")
