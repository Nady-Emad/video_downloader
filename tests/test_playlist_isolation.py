"""Playlist state isolation and multi-playlist queueing (Tests A-E of the specification, at logic level).

The Qt window itself cannot run in this sandbox; what is tested here is everything it relies on: analysis request
identity, private copies of cached metadata, queue snapshots, persistence and per-task track selection."""
import json
import sqlite3
import threading

from tests import qt_stub

qt_stub.install()

from core.analysis_gate import RequestGate  # noqa: E402
from core.cookie_manager import CookieConfig
from core.download_history import DownloadHistory
from core.download_queue import DownloadQueue, TaskStatus
from core.download_worker import _INFO_CACHE, _cached_info, _store_info
from core.quality_manager import build_spec
from core.task_runner import TaskRunner
from engines.base_engine import CancelToken, MediaInfo, PlaylistEntry
from tests.helpers import FakeEngine, FakeFfmpeg
from tests.test_manager_stubbed import env, wait_idle  # noqa: E402,F401  (fixture reused)
from tests.test_runner import SETTINGS, Recorder


def playlist(name, ids, uid="u"):
    entries = [PlaylistEntry(i, f"{name} track {tid}", f"https://soundcloud.com/{uid}/{name}-{tid}", True, tid)
               for i, tid in enumerate(ids, 1)]
    return MediaInfo(url=f"https://soundcloud.com/{uid}/sets/{name}", title=name, id=f"id-{name}",
                     thumbnail=f"https://img/{name}.jpg", is_playlist=True, entries=entries)


def snapshot_for(info, picked, whole=False):
    chosen = set(picked)
    return {"version": 1, "url": info.url, "title": info.title, "id": info.id, "thumbnail": info.thumbnail,
            "whole": whole, "total": len(info.entries),
            "selected": [{"index": e.index, "id": e.id, "url": e.url, "title": e.title}
                         for e in info.entries if e.index in chosen]}


SPEC = build_spec("audio", "mp4", 192)


# ------------------------------------------------------------------ Test A / B: analysis identity
def test_only_the_latest_analysis_is_current():
    gate = RequestGate()
    a = gate.begin("https://soundcloud.com/u/sets/a")
    b = gate.begin("https://soundcloud.com/u/sets/b")           # user switched before A finished
    assert not gate.is_current(a) and gate.is_current(b)
    assert not gate.is_current(b, "https://soundcloud.com/u/sets/a")


def test_invalidate_makes_every_running_request_stale():
    gate = RequestGate()
    ids = [gate.begin(f"u{i}") for i in range(3)]
    gate.invalidate()
    assert not any(gate.is_current(i) for i in ids)
    assert gate.url == ""
    fresh = gate.begin("u9")
    assert gate.is_current(fresh) and gate.current == fresh


def test_gate_is_safe_when_workers_finish_in_any_order_from_threads():
    gate = RequestGate()
    first = gate.begin("A")
    second = gate.begin("B")
    results = {}
    def finish(name, rid):
        results[name] = gate.is_current(rid)
    threads = [threading.Thread(target=finish, args=("A", first)), threading.Thread(target=finish, args=("B", second))]
    for t in reversed(threads):
        t.start()
    for t in threads:
        t.join()
    assert results == {"A": False, "B": True}


def test_cached_metadata_is_a_private_copy_for_every_analysis():
    _INFO_CACHE.clear()
    original = playlist("a", ["1", "2"])
    _store_info("https://x/a", original)
    original.entries[0].title = "mutated after storing"          # e.g. the resolver of the first analysis
    first = _cached_info("https://x/a")
    assert first.entries[0].title == "a track 1"
    first.entries[1].status = "loading"                          # the second analysis changes its own object
    second = _cached_info("https://x/a")
    assert second is not first and second.entries[1].status != "loading"


# ------------------------------------------------------------------ Test C / D / E: queue integrity
def test_three_playlists_stay_separate_in_the_queue(tmp_path):
    queue = DownloadQueue(tmp_path / "q.db")
    infos = [playlist("a", ["1", "2", "3", "4"]), playlist("b", ["5", "6", "7"]), playlist("c", ["8", "9"])]
    picks = [[1, 3], [2], [1, 2]]
    tasks = []
    for info, pick in zip(infos, picks):
        snap = snapshot_for(info, pick, whole=len(pick) == len(info.entries))
        tasks.append(queue.add(info.url, SPEC, str(tmp_path / "dl"), 0, ",".join(map(str, pick)),
                               snapshot=json.dumps(snap), title=info.title))
    assert [t.title for t in queue.tasks()] == ["a", "b", "c"]
    assert len({t.id for t in queue.tasks()}) == 3
    for task, info, pick in zip(queue.tasks(), infos, picks):
        snap = json.loads(task.snapshot)
        assert snap["url"] == info.url and snap["id"] == info.id and snap["thumbnail"] == info.thumbnail
        assert [s["index"] for s in snap["selected"]] == pick
        assert all(s["url"].startswith("https://soundcloud.com/u/" + info.title) for s in snap["selected"])


def test_queued_playlist_is_unaffected_by_later_changes_on_screen(tmp_path):
    queue = DownloadQueue(tmp_path / "q.db")
    info = playlist("a", ["1", "2", "3"])
    snap = snapshot_for(info, [1, 2])
    task = queue.add(info.url, SPEC, str(tmp_path), 0, "1,2", snapshot=json.dumps(snap), title="a")
    info.entries.clear()                                          # the screen moves on to something else
    info.title = "something else"
    snap["selected"].clear()
    assert json.loads(queue.get(task.id).snapshot)["title"] == "a"
    assert len(json.loads(queue.get(task.id).snapshot)["selected"]) == 2


def test_snapshots_survive_a_restart_and_old_databases_are_migrated(tmp_path):
    db = tmp_path / "q.db"
    queue = DownloadQueue(db)
    info = playlist("a", ["1", "2"])
    queue.add(info.url, SPEC, str(tmp_path), 0, "2", snapshot=json.dumps(snapshot_for(info, [2])), title="a")
    reopened = DownloadQueue(db)
    task = reopened.tasks()[0]
    assert task.title == "a" and json.loads(task.snapshot)["selected"][0]["id"] == "2"

    old = tmp_path / "old.db"                                      # created by a version without the column
    conn = sqlite3.connect(old)
    conn.executescript("""CREATE TABLE queue_tasks (id TEXT PRIMARY KEY, seq INTEGER NOT NULL, url TEXT NOT NULL,
        spec_json TEXT NOT NULL, dest_dir TEXT NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL,
        error TEXT NOT NULL DEFAULT '', priority INTEGER NOT NULL DEFAULT 0, title TEXT NOT NULL DEFAULT '',
        playlist_items TEXT NOT NULL DEFAULT '');""")
    conn.execute("INSERT INTO queue_tasks VALUES ('x',1,'https://a','{}', 'd','Pending','2026-01-01','',0,'t','')")
    conn.commit(); conn.close()
    migrated = DownloadQueue(old)
    assert migrated.add("https://b", SPEC, str(tmp_path), 0, "", snapshot="{}").snapshot == "{}"


def test_same_playlist_with_a_different_selection_is_not_a_duplicate(tmp_path):
    queue = DownloadQueue()
    info = playlist("a", ["1", "2", "3"])
    queue.add(info.url, SPEC, "d", 0, "1")
    queue.add(info.url, SPEC, "d", 0, "2,3")
    assert len(queue.tasks()) == 2


# ------------------------------------------------------------------ Test D: each task downloads its own tracks
def run(tmp_path, info, task, engine):
    history = DownloadHistory(tmp_path / f"{task.id}.db")
    runner = TaskRunner(task, SETTINGS, CookieConfig(), FakeFfmpeg(), [engine], history, Recorder(), CancelToken())
    return runner.run()


def test_each_queued_playlist_downloads_only_its_own_selected_tracks(tmp_path):
    queue = DownloadQueue()
    a, b = playlist("a", ["1", "2", "3", "4"]), playlist("b", ["5", "6", "7"])
    ta = queue.add(a.url, SPEC, str(tmp_path / "dl"), 0, "2,3", snapshot=json.dumps(snapshot_for(a, [2, 3])))
    tb = queue.add(b.url, SPEC, str(tmp_path / "dl"), 0, "1", snapshot=json.dumps(snapshot_for(b, [1])))
    ea, eb = FakeEngine("yt-dlp", info=a), FakeEngine("yt-dlp", info=b)
    assert run(tmp_path, a, ta, ea)[0] == TaskStatus.COMPLETED
    assert run(tmp_path, b, tb, eb)[0] == TaskStatus.COMPLETED
    assert [r.url.rsplit("-", 1)[-1] for r in ea.calls] == ["2", "3"]
    assert [r.url.rsplit("-", 1)[-1] for r in eb.calls] == ["5"]
    assert (tmp_path / "dl" / "a").is_dir() and (tmp_path / "dl" / "b").is_dir()      # separate folders


def test_selection_follows_track_ids_when_the_playlist_changed_after_queueing(tmp_path):
    """Queued when the list was 1,2,3,4; at download time a new track was inserted at the front."""
    queue = DownloadQueue()
    queued = playlist("a", ["1", "2", "3", "4"])
    task = queue.add(queued.url, SPEC, str(tmp_path / "dl"), 0, "2,3", snapshot=json.dumps(snapshot_for(queued, [2, 3])))
    changed = playlist("a", ["9", "1", "2", "3", "4"])            # positions all shifted by one
    engine = FakeEngine("yt-dlp", info=changed)
    status, _ = run(tmp_path, changed, task, engine)
    assert status == TaskStatus.COMPLETED
    assert [r.url.rsplit("-", 1)[-1] for r in engine.calls] == ["2", "3"]     # the same tracks, not positions 2 and 3


class ByUrlEngine(FakeEngine):
    """Returns the right playlist for each URL, like the real extractor would."""
    def __init__(self, infos):
        super().__init__("yt-dlp")
        self.infos = {i.url: i for i in infos}

    def fetch_info(self, url, cookies, noplaylist, log_cb):
        return self.infos[url]


def test_manager_queues_three_playlists_and_processes_each_with_its_own_tracks(env):
    """Test C + D end to end: DownloadManager -> queue -> worker thread -> runner, one task after another."""
    a, b, c = playlist("a", ["1", "2", "3"]), playlist("b", ["4", "5", "6", "7"]), playlist("c", ["8", "9"])
    engine = ByUrlEngine([a, b, c])
    env.engines["engines"] = [engine]
    env.manager.pause_queue()
    spec = build_spec("audio", "mp4", 192)
    for info, pick in [(a, [1, 3]), (b, [2, 3, 4]), (c, [1, 2])]:
        whole = len(pick) == len(info.entries)
        task = env.manager.add_task(info.url, spec, None, 0, "" if whole else ",".join(map(str, pick)),
                                    snapshot_for(info, pick, whole))
        assert task is not None
    assert [t.title for t in env.queue.tasks()] == ["a", "b", "c"]            # named before they start
    env.manager.start_queue()
    wait_idle(env, 20)
    assert [s for _, s, _ in env.finished] == [TaskStatus.COMPLETED] * 3
    fetched = [r.url.rsplit("-", 1)[-1] for r in engine.calls]
    assert fetched == ["1", "3", "5", "6", "7", "8", "9"]        # sequential, each task from its own playlist
    assert len(env.history.search()) == 7
