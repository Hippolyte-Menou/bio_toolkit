"""Worker entry point: one OpenDataLoader conversion, then exit.

Run as `python -m bio_toolkit.pdf._odl_worker <input_pdf> <output_dir>` so a caller
can bound it with a timeout and kill the whole tree (the converter shells out to
`java -jar`, and the JVM is what actually burns the time on a pathological PDF).

A subprocess is used rather than multiprocessing: `spawn` re-imports the parent's
__main__, which recursively re-runs any caller that lacks a main guard.

The caller redirects this process's output to a file rather than a pipe — a pipe is
inherited by the JVM and keeps the parent blocked on drain after the kill.
"""
import ctypes
import logging
import sys

from bio_toolkit.pdf.pdf_to_md import _odl_convert

logger = logging.getLogger(__name__)

_JOB_HANDLE = None                              # kept open for the process lifetime
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000


def _join_kill_on_close_job() -> None:
    """Put this process in a Windows job that dies with it.

    `taskkill /F /T` alone does not reliably reap the JVM the converter launches —
    measured: two java.exe survived at ~500s CPU each after the worker was killed.
    Job membership is inherited by child processes, so when this process is killed
    the handle closes and Windows terminates the whole job, JVM included.
    """
    global _JOB_HANDLE
    if sys.platform != "win32":
        return                                  # POSIX callers use a process group
    try:
        import ctypes.wintypes as wt

        class _BASIC(ctypes.Structure):
            _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64),
                        ("PerJobUserTimeLimit", ctypes.c_int64),
                        ("LimitFlags", wt.DWORD),
                        ("MinimumWorkingSetSize", ctypes.c_size_t),
                        ("MaximumWorkingSetSize", ctypes.c_size_t),
                        ("ActiveProcessLimit", wt.DWORD),
                        ("Affinity", ctypes.c_size_t),          # ULONG_PTR
                        ("PriorityClass", wt.DWORD),
                        ("SchedulingClass", wt.DWORD)]

        class _IO(ctypes.Structure):
            _fields_ = [(n, ctypes.c_ulonglong) for n in
                        ("ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                         "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

        class _EXTENDED(ctypes.Structure):
            _fields_ = [("BasicLimitInformation", _BASIC), ("IoInfo", _IO),
                        ("ProcessMemoryLimit", ctypes.c_size_t),
                        ("JobMemoryLimit", ctypes.c_size_t),
                        ("PeakProcessMemoryUsed", ctypes.c_size_t),
                        ("PeakJobMemoryUsed", ctypes.c_size_t)]

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        # Declare the signatures: without them ctypes truncates the 64-bit HANDLE
        # to int and AssignProcessToJobObject fails with ERROR_INVALID_HANDLE.
        k32.CreateJobObjectW.restype = wt.HANDLE
        k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wt.LPCWSTR]
        k32.GetCurrentProcess.restype = wt.HANDLE
        k32.GetCurrentProcess.argtypes = []
        k32.SetInformationJobObject.argtypes = [wt.HANDLE, ctypes.c_int,
                                                ctypes.c_void_p, wt.DWORD]
        k32.AssignProcessToJobObject.argtypes = [wt.HANDLE, wt.HANDLE]
        handle = k32.CreateJobObjectW(None, None)
        if not handle:
            raise OSError(ctypes.get_last_error(), "CreateJobObjectW failed")
        info = _EXTENDED()
        info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not k32.SetInformationJobObject(
                handle, _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
                ctypes.byref(info), ctypes.sizeof(info)):
            raise OSError(ctypes.get_last_error(), "SetInformationJobObject failed")
        if not k32.AssignProcessToJobObject(handle, k32.GetCurrentProcess()):
            raise OSError(ctypes.get_last_error(), "AssignProcessToJobObject failed")
        _JOB_HANDLE = handle
    except Exception as e:                      # never block a conversion over this
        logger.warning("could not join a kill-on-close job: %s", e)


def main(argv: list[str] | None = None) -> int:
    _join_kill_on_close_job()
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 2:
        print("usage: python -m bio_toolkit.pdf._odl_worker <input_pdf> <output_dir>",
              file=sys.stderr)
        return 2
    _odl_convert(args[0], args[1])
    return 0


if __name__ == "__main__":
    sys.exit(main())
