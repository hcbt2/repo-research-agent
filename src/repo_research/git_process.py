from contextlib import contextmanager
import ctypes
import os
import signal
import subprocess
from concurrent.futures import Future
from threading import Thread
from time import sleep


def _windows_call(library, name, result, *arguments):
    function = getattr(library, name)
    function.argtypes = arguments
    function.restype = result
    return function


@contextmanager
def _windows_job():
    from ctypes import wintypes as w

    class BasicLimits(ctypes.Structure):
        _fields_ = [
            ("process_time", ctypes.c_int64), ("job_time", ctypes.c_int64),
            ("flags", w.DWORD), ("min_working_set", ctypes.c_size_t),
            ("max_working_set", ctypes.c_size_t), ("process_limit", w.DWORD),
            ("affinity", ctypes.c_size_t), ("priority", w.DWORD), ("scheduling", w.DWORD),
        ]

    class ExtendedLimits(ctypes.Structure):
        _fields_ = [
            ("basic", BasicLimits), ("io_counters", ctypes.c_uint64 * 6),
            ("memory_limits", ctypes.c_size_t * 4),
        ]

    class Accounting(ctypes.Structure):
        _fields_ = [
            ("times", ctypes.c_int64 * 4), ("faults", w.DWORD),
            ("total", w.DWORD), ("active", w.DWORD), ("terminated", w.DWORD),
        ]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = _windows_call(kernel, "CreateJobObjectW", w.HANDLE, w.LPVOID, w.LPCWSTR)
    close = _windows_call(kernel, "CloseHandle", w.BOOL, w.HANDLE)
    configure = _windows_call(kernel, "SetInformationJobObject", w.BOOL,
                              w.HANDLE, ctypes.c_int, w.LPVOID, w.DWORD)
    assign = _windows_call(kernel, "AssignProcessToJobObject", w.BOOL, w.HANDLE, w.HANDLE)
    terminate = _windows_call(kernel, "TerminateJobObject", w.BOOL, w.HANDLE, w.UINT)
    query = _windows_call(kernel, "QueryInformationJobObject", w.BOOL,
                          w.HANDLE, ctypes.c_int, w.LPVOID, w.DWORD, w.LPVOID)
    resume = _windows_call(ctypes.WinDLL("ntdll"), "NtResumeProcess", w.LONG, w.HANDLE)

    job = create(None, None)
    if not job:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        limits = ExtendedLimits()
        limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not configure(job, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
            raise ctypes.WinError(ctypes.get_last_error())

        def start(process):
            # Assign before the suspended Git process can spawn a helper.
            if not assign(job, int(process._handle)):
                raise ctypes.WinError(ctypes.get_last_error())
            if resume(int(process._handle)) != 0:
                raise OSError("could not resume Git in its process job")

        def stop():
            if not terminate(job, 1):
                raise ctypes.WinError(ctypes.get_last_error())
            accounting = Accounting()
            while True:
                if not query(job, 1, ctypes.byref(accounting), ctypes.sizeof(accounting), None):
                    raise ctypes.WinError(ctypes.get_last_error())
                if accounting.active == 0:
                    return
                sleep(0.01)

        yield start, stop
    finally:
        close(job)


@contextmanager
def _process_tree(command, cwd, env):
    if os.name == "nt":
        with _windows_job() as (start, stop):
            with subprocess.Popen(command, cwd=cwd, env=env, stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                  creationflags=0x4 | subprocess.CREATE_NO_WINDOW) as process:
                try:
                    start(process)
                    yield process
                finally:
                    try:
                        stop()
                    finally:
                        if process.poll() is None:
                            process.kill()
        return

    with subprocess.Popen(command, cwd=cwd, env=env, stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          start_new_session=True) as process:
        try:
            yield process
        finally:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass


def run_git(command, cwd, env, stdin, consume, check_limits):
    result = Future()

    def read_output(pipe):
        try:
            result.set_result(consume(pipe))
        except Exception as exc:
            result.set_exception(exc)

    def write_input(pipe):
        try:
            with pipe:
                pipe.write(stdin)
        except BrokenPipeError:
            pass

    reader = None
    writer = None
    try:
        check_limits()
        with _process_tree(command, cwd, env) as process:
            reader = Thread(target=read_output, args=(process.stdout,), daemon=True)
            writer = Thread(target=write_input, args=(process.stdin,), daemon=True)
            reader.start()
            writer.start()
            while True:
                check_limits()
                if result.done():
                    output = result.result()
                    code = process.poll()
                    if code is not None:
                        if code:
                            raise subprocess.CalledProcessError(code, command)
                        return output
                sleep(0.025)
    finally:
        for thread in (reader, writer):
            if thread is not None and thread.ident is not None:
                thread.join()

