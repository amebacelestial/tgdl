"""A Windows Job Object around a hook, so that ending the hook ends what it started.

On Windows, ending a process does not end the processes it started: a hook's ``.cmd`` that
runs a program, or a Python that starts another, would outlive its time limit. A job holds
the hook and every process started inside it (and inside jobs nested in it), and the system
can end them all at once.

How `tgdl.hooks.process` uses it (kernel32 through `ctypes`, nothing else):

1. `Job.create()` — a job that ends its processes when its last handle is closed
   (``JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE``). Only tgdl holds that handle (it is not
   inherited), so when tgdl dies — killed, crashed — the system closes it and ends the hook
   and what it started.
2. The hook is started suspended (``CREATE_SUSPENDED``), put in the job (`Job.adopt`, before it
   ran a single instruction, so nothing it starts can escape), then `resume`\\ d.
3. At the time limit or on Ctrl+C, `Job.terminate` ends every process of the job.
4. When the hook ended by itself, `Job.release` clears the kill-on-close limit, then closes
   the handle: a program the hook started and left running on purpose keeps running.

Breakaway is not allowed (no ``JOB_OBJECT_LIMIT_BREAKAWAY_OK``): a program that wants to
outlive the hook's time limit or tgdl itself cannot; one the hook leaves behind when it ends
by itself can (step 4). A process that already runs inside a job (a terminal, a scheduler,
an IDE put tgdl in one) gets a nested job, which Windows 8 and later allow; if the job cannot
be made or the process cannot be put in it, the caller runs the hook without one.
"""

from __future__ import annotations

import ctypes
import sys
from ctypes import wintypes

CREATE_SUSPENDED = 0x00000004
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
_PROCESS_TERMINATE = 0x0001
_PROCESS_SET_QUOTA = 0x0100
_THREAD_SUSPEND_RESUME = 0x0002
_TH32CS_SNAPTHREAD = 0x00000004
_INVALID_HANDLE = ctypes.c_void_p(-1).value


class _BasicLimit(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", wintypes.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    ]


class _IoCounters(ctypes.Structure):
    _fields_ = [
        (name, ctypes.c_uint64)
        for name in (
            "ReadOperationCount",
            "WriteOperationCount",
            "OtherOperationCount",
            "ReadTransferCount",
            "WriteTransferCount",
            "OtherTransferCount",
        )
    ]


class _ExtendedLimit(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _BasicLimit),
        ("IoInfo", _IoCounters),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


class _ThreadEntry(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ThreadID", wintypes.DWORD),
        ("th32OwnerProcessID", wintypes.DWORD),
        ("tpBasePri", wintypes.LONG),
        ("tpDeltaPri", wintypes.LONG),
        ("dwFlags", wintypes.DWORD),
    ]


def _kernel() -> ctypes.WinDLL:
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    handle, bool_ = wintypes.HANDLE, wintypes.BOOL
    for name, restype, argtypes in (
        ("CreateJobObjectW", handle, [ctypes.c_void_p, wintypes.LPCWSTR]),
        ("SetInformationJobObject", bool_, [handle, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]),
        ("AssignProcessToJobObject", bool_, [handle, handle]),
        ("TerminateJobObject", bool_, [handle, wintypes.UINT]),
        ("OpenProcess", handle, [wintypes.DWORD, bool_, wintypes.DWORD]),
        ("OpenThread", handle, [wintypes.DWORD, bool_, wintypes.DWORD]),
        ("ResumeThread", wintypes.DWORD, [handle]),
        ("CreateToolhelp32Snapshot", handle, [wintypes.DWORD, wintypes.DWORD]),
        ("Thread32First", bool_, [handle, ctypes.POINTER(_ThreadEntry)]),
        ("Thread32Next", bool_, [handle, ctypes.POINTER(_ThreadEntry)]),
        ("CloseHandle", bool_, [handle]),
    ):
        function = getattr(kernel, name)
        function.restype = restype
        function.argtypes = argtypes
    return kernel


def _error(what: str) -> str:
    code = ctypes.get_last_error()
    return f"{what} failed (Windows error {code}: {ctypes.FormatError(code).strip()})"


def _limit(kernel: ctypes.WinDLL, handle: int, flags: int) -> bool:
    info = _ExtendedLimit()
    info.BasicLimitInformation.LimitFlags = flags
    return bool(
        kernel.SetInformationJobObject(
            handle, _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION, ctypes.byref(info), ctypes.sizeof(info)
        )
    )


class Job:
    """One job object, owned by the code that made it: `terminate` / `release` / `close`."""

    def __init__(self, kernel: ctypes.WinDLL, handle: int) -> None:
        self._kernel = kernel
        self._handle: int | None = handle

    @classmethod
    def create(cls) -> tuple[Job | None, str]:
        """A new job that ends its processes when its handle is closed; (None, why) when the
        system refuses."""
        if sys.platform != "win32":  # pragma: no cover - Windows only
            return None, "job objects are a Windows thing"
        try:
            kernel = _kernel()
        except (OSError, AttributeError) as exc:
            return None, f"kernel32 could not be used: {exc}"
        handle = kernel.CreateJobObjectW(None, None)
        if not handle:
            return None, _error("CreateJobObject")
        if not _limit(kernel, handle, JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE):
            why = _error("SetInformationJobObject")
            kernel.CloseHandle(handle)
            return None, why
        return cls(kernel, handle), ""

    def adopt(self, pid: int) -> str:
        """Put the process `pid` (started suspended) in the job; "" when done, else why not."""
        if self._handle is None:
            return "the job is closed"
        process = self._kernel.OpenProcess(_PROCESS_SET_QUOTA | _PROCESS_TERMINATE, False, pid)
        if not process:
            return _error("OpenProcess")
        try:
            if not self._kernel.AssignProcessToJobObject(self._handle, process):
                return _error("AssignProcessToJobObject")
        finally:
            self._kernel.CloseHandle(process)
        return ""

    def terminate(self, code: int = 1) -> bool:
        """End every process of the job (the time limit, Ctrl+C)."""
        return self._handle is not None and bool(self._kernel.TerminateJobObject(self._handle, code))

    def release(self) -> None:
        """The hook ended by itself: what it left running keeps running. Then close."""
        if self._handle is not None:
            _limit(self._kernel, self._handle, 0)
        self.close()

    def close(self) -> None:
        """Close the handle (the processes still in the job end with it, unless `release`)."""
        handle, self._handle = self._handle, None
        if handle is not None:
            self._kernel.CloseHandle(handle)


def resume(pid: int) -> str:
    """Let the threads of `pid`, a process started suspended, run; "" when done, else why not."""
    kernel = _kernel()
    snapshot = kernel.CreateToolhelp32Snapshot(_TH32CS_SNAPTHREAD, 0)
    if not snapshot or snapshot == _INVALID_HANDLE:
        return _error("CreateToolhelp32Snapshot")
    resumed = 0
    try:
        entry = _ThreadEntry()
        entry.dwSize = ctypes.sizeof(entry)
        found = kernel.Thread32First(snapshot, ctypes.byref(entry))
        while found:
            if entry.th32OwnerProcessID == pid:
                thread = kernel.OpenThread(_THREAD_SUSPEND_RESUME, False, entry.th32ThreadID)
                if thread:
                    try:
                        if kernel.ResumeThread(thread) != 0xFFFFFFFF:
                            resumed += 1
                    finally:
                        kernel.CloseHandle(thread)
            found = kernel.Thread32Next(snapshot, ctypes.byref(entry))
    finally:
        kernel.CloseHandle(snapshot)
    return "" if resumed else f"no thread of process {pid} could be resumed"


__all__ = ["CREATE_SUSPENDED", "JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE", "Job", "resume"]
