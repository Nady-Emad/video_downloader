"""Per-track queue tasks (Downloader & Queue redesign, tests A-H at logic level) + queue_view helpers.
The Qt widgets cannot run here; everything they call (manager, queue, pure view logic) is tested."""
import threading

from tests import qt_stub

qt_stub.install()

from core import queue_view as qv  # noqa: E402
from core.download_queue import DownloadQueue, TaskStatus  # noqa: E402
from core.quality_manager import build_spec  # noqa: E402
from engines.base_engine import MediaInfo, PlaylistEntry  # noqa: E402
from tests.helpers import FakeEngine  # noqa: E402
from tests.test_manager_stubbed import env, wait_idle  # noqa: E402,F401

SPEC = build_spec("720", "mp4", 192)
PL = {"title": "Big List", "id": "pl1", "url": "https://soundcloud.com/u/sets/big", "thumbnail": "https://img/p.jpg",
      "platform": "SoundCloud"}


def tracks(n, start=1):
    return [{"index": i, "id": f"t{i}", "url": f"https://soundcloud.com/u/big-{i}", "title": f"Song {i}",
             "thumbnail": f"https://img/{i}.jpg", "duration": 100 + i, "size": None, "max_height": None,
             "uploader": "u"} for i in range(start, start + n)]


def _drain(env, timeout=10):
    import time
    end = time.time() + timeout
    while env.manager.active_count and time.time() < end:
        time.sleep(0.02)
    assert env.manager.active_count == 0


def queue_100(env):
    env.manager.pause_queue()
    return env.manager.add_playlist_tracks(PL, tracks(100), SPEC, None, 0)


def test_b_playlist_of_100_becomes_100_independent_tasks(env):
    added, skipped = queue_100(env)
    assert (added, skipped) == (100, 0)
    tasks = env.queue.tasks()
    assert len(tasks) == 100 and len({t.id for t in tasks}) == 100
    assert [t.title for t in tasks] == [f"Song {i}" for i in range(1, 101)]          # original order kept
    assert len({t.url for t in tasks}) == 100
    assert all(qv.is_track(t) for t in tasks)
    assert len({id(t.quality) for t in tasks}) == 100                                  # no shared mutable spec
    assert qv.summarize(tasks)["total"] == 100 and qv.summarize(tasks)["waiting"] == 100


def test_adding_the_same_playlist_twice_creates_no_duplicates(env):
    queue_100(env)
    assert env.manager.add_playlist_tracks(PL, tracks(100), SPEC, None, 0) == (0, 100)
    assert len(env.queue.tasks()) == 100


def test_c_quality_is_independent_per_video(env):
    queue_100(env)
    t1, t2, t3 = env.queue.tasks()[:3]
    assert env.manager.change_quality(t1.id, qv.spec_for_key(t1, "1080")) == "changed"
    assert env.manager.change_quality(t2.id, qv.spec_for_key(t2, "480")) == "changed"
    assert env.queue.get(t1.id).quality.key == "1080"
    assert env.queue.get(t2.id).quality.key == "480"
    assert env.queue.get(t3.id).quality.key == "720"
    assert all(t.quality.key == "720" for t in env.queue.tasks()[2:])


def test_quality_options_follow_what_the_source_supports():
    q = DownloadQueue()
    sc = q.add("https://soundcloud.com/u/x", SPEC, "/tmp/x", 0, "", snapshot='{"version":2,"kind":"track",'
               '"playlist":{"platform":"SoundCloud"},"track":{"index":1,"max_height":null}}')
    assert {k for _, k in qv.quality_options(sc)} >= {"audio"}
    assert all(not k.isdigit() or k == sc.quality.key for _, k in qv.quality_options(sc))
    yt = q.add("https://youtu.be/abc", SPEC, "/tmp/x", 0, "", snapshot='{"version":2,"kind":"track",'
               '"playlist":{"platform":"YouTube"},"track":{"index":1,"max_height":720}}')
    heights = [int(k) for _, k in qv.quality_options(yt) if k.isdigit()]
    assert heights and max(heights) <= 720


def test_d_pausing_one_video_leaves_the_others_untouched(env):
    queue_100(env)
    t1, t2 = env.queue.tasks()[:2]
    assert env.manager.pause_task(t1.id)
    assert env.queue.get(t1.id).status == TaskStatus.PAUSED
    assert env.queue.get(t2.id).status == TaskStatus.PENDING
    assert sum(1 for t in env.queue.tasks() if t.status == TaskStatus.PAUSED) == 1
    assert env.manager.resume_task(t1.id)
    assert env.queue.get(t1.id).status == TaskStatus.PENDING


def test_e_f_pause_all_holds_everything_and_resume_all_has_no_duplicates(env):
    queue_100(env)
    env.manager.add_task("https://soundcloud.com/u/solo", SPEC, None, 0)
    before = {t.id for t in env.queue.tasks()}
    env.manager.pause_all()
    assert env.manager.is_paused() and env.manager.active_count == 0
    env.manager.pump()
    assert env.manager.active_count == 0                                    # waiting tasks do not start
    assert {t.id for t in env.queue.tasks()} == before
    env.manager.resume_all()
    assert not env.manager.is_paused()
    assert {t.id for t in env.queue.tasks()} == before and len(env.queue.tasks()) == 101
    assert env.manager.active_count <= int(env.manager.settings.get("max_concurrent"))   # concurrency limit respected
    env.manager.pause_all()                          # do not leave worker threads running into other tests
    _drain(env)


def test_g_delete_one_keeps_the_rest(env):
    queue_100(env)
    third = env.queue.tasks()[2]
    assert env.manager.delete_task(third.id)
    left = env.queue.tasks()
    assert len(left) == 99 and third.id not in {t.id for t in left}
    assert [t.title for t in left[:3]] == ["Song 1", "Song 2", "Song 4"]


def test_h_unfinished_tracks_survive_a_restart(env):
    queue_100(env)
    env.manager.pause_task(env.queue.tasks()[0].id)
    reopened = DownloadQueue(env.tmp / "h.db")
    tasks = reopened.tasks()
    assert len(tasks) == 100 and len({t.id for t in tasks}) == 100
    assert tasks[0].status == TaskStatus.PAUSED
    assert all(qv.is_track(t) and qv.track_meta(t)["id"].startswith("t") for t in tasks)
    assert tasks[5].title == "Song 6" and qv.playlist_caption(tasks[5])


def test_each_track_downloads_as_its_own_task_and_completes(env):
    engine = FakeEngine("yt-dlp", info=None)
    env.engines["engines"] = [engine]
    env.manager.pause_queue()
    env.manager.add_playlist_tracks(PL, tracks(4), SPEC, None, 0)
    env.manager.start_queue()
    wait_idle(env, 20)
    assert [s for _, s, _ in env.finished] == [TaskStatus.COMPLETED] * 4
    assert sorted(r.url.rsplit("-", 1)[-1] for r in engine.calls) == ["1", "2", "3", "4"]
    assert len(env.history.search()) == 4


def test_summary_counts_and_labels_are_honest():
    q = DownloadQueue()
    ts = [q.add(f"https://youtu.be/{i}", SPEC, "/tmp/x", 0) for i in range(5)]
    q.set_status(ts[0].id, TaskStatus.DOWNLOADING)
    q.set_status(ts[1].id, TaskStatus.PAUSED)
    q.set_status(ts[2].id, TaskStatus.COMPLETED)
    q.set_status(ts[3].id, TaskStatus.FAILED)
    c = qv.summarize(q.tasks()) if ts[2].status != TaskStatus.COMPLETED else None
    live = [q.get(t.id) or t for t in ts]
    c = qv.summarize([t for t in live])
    assert c["downloading"] == 1 and c["paused"] == 1 and c["failed"] == 1 and c["waiting"] == 1
    waiting = live[4]
    assert qv.progress_text(waiting) == (None, "")                           # no invented speed / ETA
    assert qv.status_label(waiting) == "Waiting"
