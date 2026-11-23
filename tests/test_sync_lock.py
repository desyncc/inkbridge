"""
Only one sync runs at a time. The background daemon, `sync` run by hand, a
scheduled job and the dashboard can all start one, and two overlapping would
transcribe the same pages twice and race to rewrite the same daily note. A sync
that finds another running waits for it, then picks up what that one recorded.
"""

import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

import viwoods.sync as sync_module
from viwoods.runlock import sync_run_lock
from viwoods.sync import SyncEngine

from test_sync_mirroring import QuietOCR, TreeClient, notebook

REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(sync_module, "STATE_FILE", tmp_path / "sync_state.json")
    monkeypatch.setattr(sync_module, "LOCAL_CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(sync_module, "RUN_LOCK_FILE", tmp_path / "sync_run.lock")


@pytest.fixture
def lock_file(tmp_path):
    return tmp_path / "sync_run.lock"


def engine_for(config, vault, client):
    return SyncEngine(config, client=client, ocr=QuietOCR(), vault=vault)


class CountingClient(TreeClient):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.downloads = 0

    def download_file(self, url, target_path):
        self.downloads += 1
        return super().download_file(url, target_path)


def run_in_thread(fn):
    """Runs `fn` on another thread; returns (thread, done event)."""
    done = threading.Event()

    def target():
        fn()
        done.set()

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    return thread, done


# --- the lock itself ---------------------------------------------------------


def test_nested_use_on_one_thread_does_not_deadlock(lock_file):
    # sync_all calls sync_daily_app: the inner call must not wait on the outer one.
    def nested():
        with sync_run_lock(lock_file):
            with sync_run_lock(lock_file):
                pass

    thread, done = run_in_thread(nested)
    assert done.wait(5), "a nested acquire on the same thread hung"
    thread.join()


def test_a_second_holder_waits_for_the_first_and_says_so(lock_file):
    waited = []
    entered = threading.Event()

    def second():
        with sync_run_lock(lock_file, on_wait=lambda: waited.append(True)):
            entered.set()

    with sync_run_lock(lock_file):
        thread, _ = run_in_thread(second)
        assert not entered.wait(0.5), "the second holder got in while the first held the lock"
        assert waited == [True]
    assert entered.wait(5), "the second holder never got in after the first released"
    thread.join()


def test_waits_for_a_lock_held_by_another_process(lock_file):
    holder = subprocess.Popen(
        [sys.executable, "-c",
         "import sys; sys.path.insert(0, sys.argv[1])\n"
         "from pathlib import Path\n"
         "from viwoods.runlock import sync_run_lock\n"
         "with sync_run_lock(Path(sys.argv[2])):\n"
         "    print('locked', flush=True)\n"
         "    sys.stdin.read()\n",
         str(REPO_ROOT), str(lock_file)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
    )
    try:
        assert holder.stdout.readline().strip() == "locked"
        release = threading.Timer(0.6, holder.stdin.close)
        release.start()

        waited = []
        started = time.monotonic()
        with sync_run_lock(lock_file, on_wait=lambda: waited.append(True)):
            elapsed = time.monotonic() - started
        assert waited == [True]
        assert elapsed >= 0.5, f"got the lock after {elapsed:.2f}s, while the other process held it"
    finally:
        holder.stdin.close()
        holder.wait(timeout=10)


# --- the sync engine uses it --------------------------------------------------


def test_sync_all_waits_for_a_sync_already_running(config, vault, lock_file):
    engine = engine_for(config, vault, TreeClient({"": [notebook("A")]}))
    messages = []

    with sync_run_lock(lock_file):
        thread, done = run_in_thread(
            lambda: engine.sync_all(progress_cb=lambda msg, pct: messages.append(msg)))
        assert not done.wait(0.5), "sync_all ran while another sync held the lock"
        assert any("waiting" in m.lower() for m in messages), messages
    assert done.wait(10), "sync_all never ran after the lock was released"
    thread.join()


@pytest.mark.parametrize("call", [
    lambda e: e.sync_resource(1, "some-folder"),
    lambda e: e.sync_recent_journals(),
    lambda e: e.sync_daily_app(),
], ids=["sync_resource", "sync_recent_journals", "sync_daily_app"])
def test_every_writing_entry_point_waits(config, vault, lock_file, call):
    engine = engine_for(config, vault, TreeClient({"": [notebook("A")]}))

    with sync_run_lock(lock_file):
        thread, done = run_in_thread(lambda: call(engine))
        assert not done.wait(0.5), "ran while another sync held the lock"
    assert done.wait(10)
    thread.join()


def test_a_dry_run_does_not_wait(config, vault, lock_file):
    engine = engine_for(config, vault, TreeClient({"": [notebook("A")]}))

    with sync_run_lock(lock_file):
        thread, done = run_in_thread(lambda: engine.sync_all(dry_run=True))
        assert done.wait(5), "a dry run, which writes nothing, was held up by a running sync"
    thread.join()


def test_a_waiting_sync_picks_up_what_the_first_one_recorded(config, vault):
    # The daemon keeps one engine for weeks, so its copy of the state can be old by the
    # time its turn comes. It must reload, or it redoes everything the other sync did.
    client = CountingClient({"": [notebook("A")]})
    daemon = engine_for(config, vault, client)   # built first, so it holds an empty state
    other = engine_for(config, vault, client)

    other.sync_all()
    downloaded_by_other = client.downloads
    assert downloaded_by_other > 0

    daemon.sync_all()
    assert client.downloads == downloaded_by_other, "the second sync downloaded the same pages again"
