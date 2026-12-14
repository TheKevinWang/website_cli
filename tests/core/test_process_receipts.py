import os
import subprocess
import sys
import uuid
from dataclasses import replace

import pytest

from website_cli import OperationError, processes
from website_cli.processes import inspect_process, stop_process, verify_process_receipt


@pytest.fixture
def actor():
    process = subprocess.Popen(
        [sys._base_executable, "-c", "import time; time.sleep(60)"],
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    try:
        yield process
    finally:
        if process.poll() is None:
            process.kill()  # The original Popen owns its creation handle.
        process.wait(timeout=5)


def test_saved_receipt_stops_exact_owned_actor_and_replays_absence(actor):
    receipt = inspect_process(actor.pid, uuid.uuid4().hex)
    assert inspect_process(receipt.pid, receipt.instance_id) == receipt
    stopped = stop_process(receipt)
    assert stopped.identity == receipt and stopped.verified and stopped.result == "terminated"
    actor.wait(timeout=5)
    assert stop_process(receipt).result == "already_stopped"


def test_wrong_creation_identity_never_stops_reused_pid(actor):
    actual = inspect_process(actor.pid, uuid.uuid4().hex)
    with pytest.raises(OperationError):
        stop_process(replace(actual, start_identity=actual.start_identity + "-old"))
    assert actor.poll() is None


def test_saved_native_receipt_verifies_only_the_original_actor(actor):
    receipt = inspect_process(actor.pid, uuid.uuid4().hex)
    assert verify_process_receipt(receipt) == receipt
    with pytest.raises(OperationError):
        verify_process_receipt(replace(receipt, start_identity="1.000000"))
    assert actor.poll() is None


def test_legacy_validator_closes_retained_handle_and_rejects_unknown_or_exited(monkeypatch):
    from types import SimpleNamespace

    receipt = processes.ProcessIdentity("one", 123, "win32-filetime:133000000000000000")
    closed = []
    handle = SimpleNamespace(
        identity=receipt, wait=lambda timeout: False, close=lambda: closed.append(True)
    )
    monkeypatch.setattr(processes, "_open", lambda *args, **kwargs: handle)
    with pytest.raises(OperationError):
        verify_process_receipt(replace(receipt, start_identity="unknown"))
    handle.wait = lambda timeout: True
    with pytest.raises(OperationError):
        verify_process_receipt(receipt)
    assert closed == [True, True]


def test_current_process_is_not_a_recovery_target():
    with pytest.raises(OperationError):
        stop_process(inspect_process(os.getpid(), uuid.uuid4().hex))


def test_absence_check_never_mints_a_receipt_or_stops_a_live_actor(actor):
    assert processes.is_process_absent(actor.pid) is False
    receipt = inspect_process(actor.pid, uuid.uuid4().hex)
    stop_process(receipt)
    actor.wait(timeout=5)
    assert processes.is_process_absent(actor.pid) is True


@pytest.mark.parametrize(
    "failure", [PermissionError(), OperationError("OWNERSHIP_UNVERIFIED", "race")]
)
def test_unverifiable_process_is_not_reported_absent(monkeypatch, failure):
    def unavailable(*args, **kwargs):
        raise failure

    monkeypatch.setattr(processes, "_open", unavailable)
    assert processes.is_process_absent(123) is False


@pytest.mark.parametrize("exited", [False, True])
def test_absence_check_uses_only_a_read_handle_and_closes_it(monkeypatch, exited):
    from types import SimpleNamespace

    calls = []
    handle = SimpleNamespace(wait=lambda timeout: exited, close=lambda: calls.append("closed"))

    def opened(pid, instance, *, terminate):
        assert pid == 123 and terminate is False
        return handle

    monkeypatch.setattr(processes, "_open", opened)
    assert processes.is_process_absent(123) is exited
    assert calls == ["closed"]


def test_kernel_missing_pid_is_positive_absence_without_opening_stop_rights(monkeypatch):
    def missing(pid, instance, *, terminate):
        assert terminate is False
        raise ProcessLookupError(pid)

    monkeypatch.setattr(processes, "_open", missing)
    assert processes.is_process_absent(123) is True


@pytest.mark.parametrize("pid", [0, -1, True, None])
def test_invalid_or_missing_pid_cannot_prove_absence(pid):
    assert processes.is_process_absent(pid) is False


@pytest.mark.skipif(sys.platform != "linux", reason="native Linux pidfd race fixture")
def test_pid_reuse_between_open_and_stat_cannot_prove_success(actor, monkeypatch):
    original = inspect_process(actor.pid, uuid.uuid4().hex)
    open_pid = os.pidfd_open
    read_text = processes.Path.read_text
    old_pid = actor.pid
    # Simulate /proc already describing a reused PID while the retained pidfd
    # belongs to the exited original. The replacement is this live test process.
    replacement_stat = processes.Path(f"/proc/{os.getpid()}/stat").read_text()

    def exit_after_open(pid, flags):
        descriptor = open_pid(pid, flags)
        actor.kill()
        actor.wait(timeout=5)
        return descriptor

    def replaced_stat(path, *args, **kwargs):
        if str(path) == f"/proc/{old_pid}/stat":
            return replacement_stat
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(os, "pidfd_open", exit_after_open)
    monkeypatch.setattr(processes.Path, "read_text", replaced_stat)
    ticks = int(replacement_stat[replacement_stat.rindex(")") + 1 :].split()[19])
    expected = replace(
        original, start_identity=original.start_identity.rsplit(":", 1)[0] + f":{ticks}"
    )
    with pytest.raises(OperationError):
        stop_process(expected)


@pytest.mark.parametrize("platform", ["darwin", "linux"])
def test_unsupported_receipts_are_rejected_before_launch(monkeypatch, platform):
    monkeypatch.setattr(processes.sys, "platform", platform)
    monkeypatch.delattr(processes.os, "pidfd_open", raising=False)
    monkeypatch.setattr(processes.subprocess, "Popen", lambda *a, **k: pytest.fail("launched"))
    with pytest.raises(OperationError) as error:
        processes.launch_detached(["fake"])
    assert error.value.code == "PLATFORM_UNSUPPORTED"


@pytest.mark.parametrize("platform", ["win32", "linux"])
def test_failed_receipt_cleans_up_only_original_child(monkeypatch, platform):
    from types import SimpleNamespace

    events = []

    def rejected(pid, name):
        raise OperationError("OWNERSHIP_UNVERIFIED", "No receipt")

    process = SimpleNamespace(
        pid=123, poll=lambda: None, terminate=lambda: events.append("terminate"),
        wait=lambda timeout: events.append("wait"),
    )
    monkeypatch.setattr(processes.sys, "platform", platform)
    monkeypatch.setattr(processes, "inspect_process", lambda *args: None)
    monkeypatch.setattr(processes.subprocess, "Popen", lambda *args, **kwargs: process)
    if platform == "linux":
        monkeypatch.setattr(processes.os, "pidfd_open", lambda *args: 456, raising=False)
        monkeypatch.setattr(processes.signal, "pidfd_send_signal",
                            lambda fd, *args: events.append(fd), raising=False)
        monkeypatch.setattr(processes.os, "close", lambda fd: events.append("close"))
    else:
        monkeypatch.setattr(processes.subprocess, "DETACHED_PROCESS", 8, raising=False)
        monkeypatch.setattr(processes.subprocess, "CREATE_NEW_PROCESS_GROUP", 512, raising=False)
    with pytest.raises(OperationError, match="No receipt"):
        processes.launch_detached(["fake"], inspector=rejected)
    expected = ["terminate", "wait"] if platform == "win32" else [456, "close", "wait"]
    assert events == expected
