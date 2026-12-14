"""Exact actor receipts for site adapters; this does not prove whole-tree closure."""

from __future__ import annotations

import ctypes
import math
import os
import re
import select
import signal
import subprocess
import sys
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Protocol

from .errors import OperationError


@dataclass(frozen=True)
class ProcessIdentity:
    instance_id: str
    pid: int
    start_identity: str

    def __post_init__(self) -> None:
        if type(self.pid) is not int or not 1 <= self.pid <= 0xFFFFFFFF:
            raise ValueError("An actual positive process PID is required")
        if any(
            not isinstance(v, str) or not v or len(v) > 512 or "\0" in v
            for v in (self.instance_id, self.start_identity)
        ):
            raise ValueError("An exact process creation identity is required")


@dataclass(frozen=True)
class ProcessStop:
    identity: ProcessIdentity
    result: Literal["terminated", "already_stopped"]
    verified: Literal[True] = True


def _unverified() -> OperationError:
    return OperationError("OWNERSHIP_UNVERIFIED", "The original process receipt is unverified")


class _Handle(Protocol):
    identity: ProcessIdentity

    def wait(self, timeout: float) -> bool: ...
    def kill(self) -> None: ...
    def close(self) -> None: ...


class _FileTime(ctypes.Structure):
    _fields_ = [("low", ctypes.c_uint32), ("high", ctypes.c_uint32)]


class _WindowsHandle:
    def __init__(self, pid: int, instance_id: str, *, terminate: bool) -> None:
        load = getattr(ctypes, "WinDLL", None)
        if load is None:
            raise _unverified()
        self.kernel: Any = load("kernel32", use_last_error=True)
        self.kernel.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        self.kernel.OpenProcess.restype = ctypes.c_void_p
        self.kernel.GetProcessTimes.argtypes = [ctypes.c_void_p] + [ctypes.POINTER(_FileTime)] * 4
        self.kernel.GetProcessTimes.restype = ctypes.c_int
        self.kernel.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        self.kernel.WaitForSingleObject.restype = ctypes.c_uint32
        self.kernel.TerminateProcess.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        self.kernel.TerminateProcess.restype = ctypes.c_int
        self.kernel.CloseHandle.argtypes = [ctypes.c_void_p]
        self.kernel.CloseHandle.restype = ctypes.c_int
        self.handle = self.kernel.OpenProcess(0x1000 | 0x100000 | int(terminate), False, pid)
        if not self.handle:
            read_error = getattr(ctypes, "get_last_error", None)
            if read_error is not None and read_error() == 87:
                raise ProcessLookupError(pid)
            raise _unverified()
        try:
            created, exited, kernel_time, user_time = (_FileTime() for _ in range(4))
            if not self.kernel.GetProcessTimes(
                self.handle,
                ctypes.byref(created),
                ctypes.byref(exited),
                ctypes.byref(kernel_time),
                ctypes.byref(user_time),
            ):
                raise _unverified()
            value = (int(created.high) << 32) | int(created.low)
            if value <= 0:
                raise _unverified()
            self.identity = ProcessIdentity(instance_id, pid, f"win32-filetime:{value}")
        except BaseException:
            self.close()
            raise

    def wait(self, timeout: float) -> bool:
        result = int(self.kernel.WaitForSingleObject(self.handle, int(timeout * 1000)))
        if result not in (0, 258):
            raise _unverified()
        return result == 0

    def kill(self) -> None:
        if not self.kernel.TerminateProcess(self.handle, 1) and not self.wait(0):
            raise _unverified()

    def close(self) -> None:
        if self.handle:
            self.kernel.CloseHandle(self.handle)
            self.handle = None


class _LinuxHandle:
    def __init__(self, pid: int, instance_id: str) -> None:
        open_pid = getattr(os, "pidfd_open", None)
        self.send = getattr(signal, "pidfd_send_signal", None)
        if open_pid is None or self.send is None:
            raise _unverified()
        self.descriptor = int(open_pid(pid, 0))
        try:
            raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
            ticks = int(raw[raw.rindex(")") + 1 :].split()[19])
            boot = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
            if ticks < 0 or not boot:
                raise _unverified()
            self.identity = ProcessIdentity(instance_id, pid, f"linux-boot:{boot}:ticks:{ticks}")
            # A reused /proc PID may already describe a successor while this
            # pidfd still points at the exited original. Such a snapshot cannot
            # establish the creation identity of the retained kernel handle.
            if self.wait(0):
                raise _unverified()
        except BaseException:
            self.close()
            raise

    def wait(self, timeout: float) -> bool:
        ready, _, _ = select.select([self.descriptor], [], [], timeout)
        return bool(ready)

    def kill(self) -> None:
        if self.send is None:
            raise _unverified()
        self.send(self.descriptor, 9, None, 0)

    def close(self) -> None:
        if self.descriptor >= 0:
            os.close(self.descriptor)
            self.descriptor = -1


def _open(pid: int, instance_id: str, *, terminate: bool) -> _Handle:
    ProcessIdentity(instance_id, pid, "inspection")
    if sys.platform == "win32":
        return _WindowsHandle(pid, instance_id, terminate=terminate)
    if sys.platform == "linux":
        return _LinuxHandle(pid, instance_id)
    raise _unverified()


def inspect_process(pid: int, instance_id: str) -> ProcessIdentity:
    try:
        handle = _open(pid, instance_id, terminate=False)
        try:
            if handle.wait(0):
                raise _unverified()
            return handle.identity
        finally:
            handle.close()
    except (OSError, ValueError, IndexError):
        raise _unverified() from None


def verify_process_receipt(expected: ProcessIdentity) -> ProcessIdentity:
    """Validate native or old enhanced Windows timestamps on a retained OS handle.

    The legacy codec was psutil's six-decimal Unix creation time. Only Windows
    FILETIME can establish that encoding here; an arbitrary string never grants
    stop authority. stop_process subsequently rechecks the resulting native receipt.
    """
    try:
        handle = _open(expected.pid, expected.instance_id, terminate=False)
        try:
            actual = handle.identity
            if handle.wait(0):
                raise _unverified()
            if actual == expected:
                return actual
            if sys.platform == "win32" and re.fullmatch(r"\d+\.\d{6}", expected.start_identity):
                if actual.start_identity.startswith("win32-filetime:"):
                    ticks = int(actual.start_identity.removeprefix("win32-filetime:"))
                    legacy = f"{(ticks - 116444736000000000) / 10000000:.6f}"
                    if legacy == expected.start_identity:
                        return actual
            raise _unverified()
        finally:
            handle.close()
    except (OSError, ValueError, IndexError):
        raise _unverified() from None


# Windows can take several seconds to finish closing Chrome's mapped files.
# Wait on the retained kernel handle throughout, including after termination.
_STOP_TIMEOUT = 20 if sys.platform == "win32" else 5


def launch_detached(
    arguments: list[str],
    *,
    inspector: Callable[[int, str], ProcessIdentity] = inspect_process,
) -> ProcessIdentity:
    """Capture the actor receipt while Popen still retains its original handle."""
    if sys.platform == "linux":
        # Probe the kernel and /proc before creating an independent child.
        try:
            inspect_process(os.getpid(), "preflight")
        except OperationError:
            raise OperationError(
                "PLATFORM_UNSUPPORTED", "Browser launch requires Linux pidfd and procfs support"
            ) from None
    elif sys.platform != "win32":
        raise OperationError(
            "PLATFORM_UNSUPPORTED", "Owned browser launch requires Windows or Linux"
        )
    process = subprocess.Popen(
        arguments,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=(subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP)
        if sys.platform == "win32"
        else 0,
        start_new_session=sys.platform != "win32",
    )
    try:
        return inspector(process.pid, uuid.uuid4().hex)
    except BaseException:
        try:
            if process.poll() is None:
                if sys.platform == "win32":
                    # Popen retains the original kernel handle.
                    process.terminate()
                else:
                    # Obtain a pidfd while the child is still ours. Never send
                    # a signal by numeric PID if inspection failed.
                    open_pid = getattr(os, "pidfd_open", None)
                    send = getattr(signal, "pidfd_send_signal", None)
                    if open_pid is None or send is None:
                        raise OSError("Linux process handles unavailable")
                    descriptor = open_pid(process.pid, 0)
                    try:
                        if process.poll() is None:
                            send(descriptor, 9, None, 0)
                    finally:
                        os.close(descriptor)
                process.wait(timeout=_STOP_TIMEOUT)
        except (OSError, subprocess.TimeoutExpired):
            if process.poll() is None:
                raise OperationError(
                    "PROCESS_STOP_UNVERIFIED", "Could not confirm failed launch cleanup",
                    details={"cleanup_unverified": True}, outcome="unknown",
                ) from None
        raise


async def stop_owned_actor(
    expected: ProcessIdentity,
    disconnect: Callable[[], Awaitable[None]] | None = None,
    *,
    inspector: Callable[[int, str], ProcessIdentity] = inspect_process,
    stopper: Callable[[ProcessIdentity], ProcessStop] | None = None,
) -> ProcessStop:
    """Verify before controller teardown, then stop against the same saved receipt."""
    import asyncio

    if inspector(expected.pid, expected.instance_id) != expected:
        raise _unverified()
    if disconnect is not None:
        try:
            await disconnect()
        except Exception:
            pass  # A failed transport teardown cannot replace native stop proof.
    return await asyncio.to_thread(stopper or stop_process, expected)


def is_process_absent(pid: int) -> bool:
    """Prove a recorded PID is not running, without creating stop authority."""
    try:
        handle = _open(pid, "absence-check", terminate=False)
    except ProcessLookupError:
        return True
    except (OperationError, OSError, ValueError, IndexError):
        return False
    try:
        try:
            absent = handle.wait(0)
        finally:
            handle.close()
    except (OperationError, OSError, ValueError):
        return False
    return absent


def stop_process(
    expected: ProcessIdentity, *, timeout: float = _STOP_TIMEOUT
) -> ProcessStop:
    if (
        expected.pid == os.getpid()
        or not math.isfinite(timeout)
        or not 0 < timeout <= _STOP_TIMEOUT
    ):
        raise _unverified()
    try:
        handle = _open(expected.pid, expected.instance_id, terminate=True)
    except ProcessLookupError:
        return ProcessStop(expected, "already_stopped")
    except (OSError, ValueError, IndexError):
        raise _unverified() from None
    try:
        if handle.identity != expected:
            raise _unverified()
        if handle.wait(0):
            return ProcessStop(expected, "already_stopped")
        handle.kill()
        if not handle.wait(timeout):
            raise OperationError(
                "PROCESS_STOP_UNVERIFIED", "Original actor stop is unconfirmed", outcome="unknown"
            )
        return ProcessStop(expected, "terminated")
    except OSError:
        raise OperationError(
            "PROCESS_STOP_UNVERIFIED", "Original actor stop is unconfirmed", outcome="unknown"
        ) from None
    finally:
        handle.close()
