"""Analysis lifecycle: request identity, worker ownership and deletion safety, Settings API use.
The Qt window cannot run here, so the logic it relies on (core.analysis_gate) is tested directly with fake workers
that behave like QThreads whose C++ side can be deleted, plus structural checks of the window source."""
import pathlib
import re
import threading

from core.analysis_gate import RequestGate, WorkerRegistry

ROOT = pathlib.Path(__file__).resolve().parents[1]


class Sig:
    def __init__(self, deleted):
        self.connected, self._deleted = True, deleted

    def disconnect(self):
        if self._deleted():
            raise RuntimeError("wrapped C/C++ object has been deleted")
        if not self.connected:
            raise TypeError("disconnect() failed")
        self.connected = False


class FakeWorker:
    def __init__(self, url="u", running=True):
        self.url, self.running, self.stopped, self.deleted, self.waited = url, running, False, False, 0
        for n in ("entry_updated", "progress", "summary", "log_message"):
            setattr(self, n, Sig(lambda: self.deleted))

    def _guard(self):
        if self.deleted:
            raise RuntimeError("wrapped C/C++ object of type EntryResolveWorker has been deleted")

    def stop(self):
        self._guard()
        self.stopped = True

    def isRunning(self):
        self._guard()
        return self.running

    def wait(self, ms):
        self._guard()
        self.waited += 1

    def deleteLater(self):
        self.deleted = True


class Info(FakeWorker):
    pass


def registry():
    return WorkerRegistry(lambda w: getattr(w, "deleted", False))


def test_finished_worker_is_released_then_deleted_and_never_touched_again():
    reg, w = registry(), FakeWorker()
    reg.track(w, resolver=True)
    assert reg.resolver is w
    w.running = False
    assert reg.release(w) is True                    # forgotten first ...
    assert reg.resolver is None and not reg
    w.deleteLater()                                  # ... deleteLater last
    reg.stop_resolver()                              # the old crash: stop on a deleted worker -> must be silent
    reg.wait_all()
    assert not reg.running("u", FakeWorker)


def test_stop_resolver_on_an_already_deleted_worker_does_not_raise():
    reg, w = registry(), FakeWorker()
    reg.track(w, resolver=True)
    w.deleted = True                                 # Qt deleted it behind our back
    reg.stop_resolver()                              # RuntimeError before the fix
    assert reg.resolver is None
    assert reg.release(w) is False                   # and a late "finished" for it is harmless
    assert not reg


def test_new_resolver_stops_and_detaches_the_old_one_which_stays_referenced_until_finished():
    reg, old, new = registry(), FakeWorker("a"), FakeWorker("b")
    reg.track(old, resolver=True)
    reg.stop_resolver()
    assert old.stopped and not old.entry_updated.connected and not old.summary.connected
    reg.track(new, resolver=True)
    assert reg.resolver is new and bool(reg)
    assert old in reg._workers                       # strong reference while its thread winds down
    old.running = False
    assert reg.release(old) is True and reg.resolver is new      # releasing the old one never drops the new one


def test_wait_all_stops_resolver_and_waits_only_for_live_workers():
    reg, a, b = registry(), FakeWorker(), FakeWorker()
    reg.track(a, resolver=True)
    reg.track(b)
    gone = FakeWorker()
    reg.track(gone)
    gone.deleted = True
    reg.wait_all(10)
    assert a.stopped and a.waited == 1 and b.waited == 1


def test_duplicate_analysis_of_the_same_url_is_detected_but_other_urls_are_not():
    reg = registry()
    reg.track(Info("https://y/1"))
    assert reg.running("https://y/1", Info)
    assert not reg.running("https://y/2", Info)
    assert not reg.running("https://y/1", type("Other", (FakeWorker,), {}))      # a different worker kind


def test_rapid_switching_only_the_latest_request_may_update_the_screen():
    """YouTube -> SoundCloud -> playlist, Analyze clicked repeatedly, old workers finish last."""
    gate, shown = RequestGate(), []
    yt = gate.begin("https://youtube.com/watch?v=1")
    sc = gate.begin("https://soundcloud.com/a/b")
    pl = gate.begin("https://soundcloud.com/a/sets/c")
    clicks = [gate.begin("https://soundcloud.com/a/sets/c") for _ in range(5)]      # Analyze x5 = 5 refreshes
    for rid in (pl, yt, sc, *clicks[:-1], clicks[-1]):                                # old workers finish afterwards
        if gate.is_current(rid):
            shown.append(rid)
    assert shown == [clicks[-1]]


def test_invalidate_discards_results_of_a_download_reset():
    gate = RequestGate()
    rid = gate.begin("u")
    gate.invalidate()
    assert not gate.is_current(rid)


def test_registry_is_safe_with_worker_threads_finishing_while_switching():
    reg, errors = registry(), []
    workers = [FakeWorker(f"u{i}") for i in range(40)]
    for w in workers:
        reg.track(w, resolver=True)

    def finish(w):
        try:
            w.running = False
            if reg.release(w):
                w.deleteLater()
        except Exception as exc:                      # pragma: no cover
            errors.append(exc)

    def switch():
        try:
            for _ in range(200):
                reg.stop_resolver()
                bool(reg)
                reg.running("u1", FakeWorker)
        except Exception as exc:                      # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=finish, args=(w,)) for w in workers] + [threading.Thread(target=switch)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors and not reg


# ---- structure of the window (it cannot run here)
def window_source():
    return (ROOT / "gui" / "main_window.py").read_text(encoding="utf-8")


def test_settings_get_takes_a_single_argument_everywhere_in_the_gui():
    from config.settings import Settings
    import inspect
    assert len(inspect.signature(Settings.get).parameters) == 2           # self, key
    for path in (ROOT / "gui").glob("*.py"):
        for line in path.read_text(encoding="utf-8").splitlines():
            assert not re.search(r"\bsettings\.get\(\s*[\"'][a-z_]+[\"']\s*,", line), f"{path.name}: {line.strip()}"


def test_window_never_uses_a_worker_after_delete_later():
    src = window_source()
    assert "_info_workers" not in src and "_resolve_worker" not in src
    body = src[src.index("def _on_worker_finished"):src.index("def _refresh_summary")]
    assert body.index("self._workers.release(worker)") < body.index("worker.deleteLater()")
    assert body.count("worker.deleteLater()") == 1
    assert "self._workers.wait_all(" in src and "self._analyze(force=True)" in src
    assert "analyze_on_paste" in src and "_analyze_timer.start(120 if pasted else 600)" in src


def test_auto_analysis_default_and_debounce():
    from config.settings import DEFAULTS
    assert DEFAULTS["analyze_on_paste"] is True
    src = window_source()
    assert "self._analyze_timer.setInterval(600)" in src
