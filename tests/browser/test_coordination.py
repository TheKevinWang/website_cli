import asyncio
import subprocess
import sys
from dataclasses import replace

import pytest

from website_cli.errors import OperationError
from website_cli.sessions.coordination import Coordinator, physical_keys
from website_cli.sessions.models import BrowserInstance, SessionKey
from website_cli.sessions.store import JsonSessionStore, SessionRecord


def test_aliases_and_pid_identity(tmp_path):
    instance = BrowserInstance("one", "chrome", profile=str(tmp_path / "profile"))
    alias = replace(instance, id="two", profile=str(tmp_path / "child" / ".." / "profile"))
    assert physical_keys(instance) == physical_keys(alias)
    with pytest.raises(OperationError) as error:
        physical_keys(BrowserInstance("other", "chrome", ownership="external"))
    assert error.value.code == "RESOURCE_IDENTITY_UNVERIFIED"


def test_profile_and_endpoint_aliases_share_every_known_identity(tmp_path):
    instance = BrowserInstance(
        "owned",
        "chrome",
        pid=123,
        start_identity="time-1",
        profile=str(tmp_path / "profile"),
        endpoint="ws://127.0.0.1:9234/devtools/browser/a",
    )
    borrowed = BrowserInstance(
        "external", "chrome", endpoint="http://localhost:9234", ownership="borrowed"
    )
    assert set(physical_keys(instance)) & set(physical_keys(borrowed))
    assert "process:123:time-1" in physical_keys(instance)
    assert "external:receipt" in physical_keys(instance, explicit="receipt")


def test_logical_sessions_are_scoped_to_their_store(tmp_path):
    coordinator = Coordinator(tmp_path / "coordination")
    key = SessionKey("site", "default")
    assert coordinator.logical_key(key, root=tmp_path / "one") != coordinator.logical_key(
        key, root=tmp_path / "two"
    )


async def test_cancelled_acquire_does_not_acquire_later(tmp_path):
    coordinator = Coordinator(tmp_path)
    started = asyncio.Event()

    async def contender():
        started.set()
        async with coordinator.hold(["one"]):
            raise AssertionError("Cancelled contender acquired the lock")

    async with coordinator.hold(["one"]):
        task = asyncio.create_task(contender())
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    async with coordinator.hold(["one"]):
        pass


async def test_lock_wait_budget_does_not_limit_successful_critical_section(tmp_path):
    coordinator = Coordinator(tmp_path)
    async with coordinator.hold(["one"], timeout=0.01):
        await asyncio.sleep(0.03)
    async with coordinator.hold(["one"], timeout=0.01):
        pass


async def test_timed_out_partial_acquisition_releases_only_its_locks(tmp_path):
    coordinator = Coordinator(tmp_path)

    async def contender():
        async with coordinator.hold(["a", "b"], timeout=0.01):
            raise AssertionError("Contender acquired held lock")

    async with coordinator.hold(["b"]):
        with pytest.raises(TimeoutError):
            await asyncio.create_task(contender())
        async with coordinator.hold(["a"], timeout=0.01):
            pass
    async with coordinator.hold(["a", "b"], timeout=0.01):
        pass


async def test_real_process_exclusion_and_independent_resources(tmp_path):
    script = """
import asyncio, sys
from pathlib import Path
from website_cli.sessions.coordination import Coordinator
async def main():
    async with Coordinator(Path(sys.argv[1])).hold([sys.argv[2]]):
        print('entered', flush=True)
asyncio.run(main())
"""
    coordinator = Coordinator(tmp_path)
    processes = []
    try:
        async with coordinator.hold(["profile:one"]):
            for name in ("profile:one", "profile:two"):
                process = subprocess.Popen(  # noqa: ASYNC220 - exact process receipt for cleanup
                    [sys.executable, "-c", script, str(tmp_path), name],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
                processes.append(process)
            independent = await asyncio.to_thread(processes[1].communicate, timeout=5)
            assert independent[0].strip() == b"entered", independent[1]
            assert processes[0].poll() is None
        same = await asyncio.to_thread(processes[0].communicate, timeout=5)
        assert same[0].strip() == b"entered", same[1]
    finally:
        for process in processes:
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=5)


def test_session_atomic_round_trip_and_version_rejection(tmp_path):
    store = JsonSessionStore(tmp_path)
    key = SessionKey("site", "../unsafe")
    record = SessionRecord(key, BrowserInstance("id", "chrome", profile=str(tmp_path / "profile")))
    store.save(record)
    assert store.load(key) == record
    assert store.path(key).is_relative_to(tmp_path)
    before = store.path(key).read_text()
    record.settings["invalid"] = object()
    with pytest.raises(TypeError):
        store.save(record)
    assert store.path(key).read_text() == before
    store.path(key).write_text(before.replace('"schema_version": 1', '"schema_version": 99'))
    with pytest.raises(OperationError):
        store.load(key)


def test_delete_is_idempotent_and_scoped_to_its_record(tmp_path):
    store = JsonSessionStore(tmp_path / "sessions")
    key = SessionKey("site", "../unsafe")
    others = [SessionKey("site", "other"), SessionKey("other", key.name)]
    for selected in [key, *others]:
        store.save(SessionRecord(selected))
    profile = tmp_path / "profiles" / "retained"
    profile.mkdir(parents=True)
    (profile / "cookie-fixture").write_text("retained")

    store.delete(key)
    store.delete(key)

    assert not store.path(key).exists()
    assert store.load(key) == SessionRecord(key)
    assert all(store.path(other).exists() for other in others)
    assert (profile / "cookie-fixture").read_text() == "retained"
