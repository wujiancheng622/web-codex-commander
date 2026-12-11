"""Create a Windows process in a kill-on-close Job before any user code runs."""
from __future__ import annotations

import ctypes as C
from ctypes import wintypes as W
import subprocess
import time


class BasicLimit(C.Structure):
    _fields_ = [('process_time', C.c_longlong), ('job_time', C.c_longlong), ('flags', W.DWORD),
                ('min_working_set', C.c_size_t), ('max_working_set', C.c_size_t), ('active_limit', W.DWORD),
                ('affinity', C.c_size_t), ('priority', W.DWORD), ('scheduling', W.DWORD)]


class ExtendedLimit(C.Structure):
    _fields_ = [('basic', BasicLimit), ('io', C.c_ulonglong * 6), ('process_limit', C.c_size_t),
                ('job_limit', C.c_size_t), ('peak_process', C.c_size_t), ('peak_job', C.c_size_t)]


class Accounting(C.Structure):
    _fields_ = [('times', C.c_longlong * 4), ('faults', W.DWORD), ('total', W.DWORD),
                ('active', W.DWORD), ('terminated', W.DWORD)]


class Startup(C.Structure):
    _fields_ = [('size', W.DWORD), ('reserved', W.LPWSTR), ('desktop', W.LPWSTR), ('title', W.LPWSTR),
                ('geometry', W.DWORD * 7), ('flags', W.DWORD), ('show', W.WORD), ('reserved_bytes', W.WORD),
                ('reserved_data', W.LPVOID), ('stdin', W.HANDLE), ('stdout', W.HANDLE), ('stderr', W.HANDLE)]


class StartupEx(C.Structure):
    _fields_ = [('startup', Startup), ('attributes', W.LPVOID)]


class ProcessInfo(C.Structure):
    _fields_ = [('process', W.HANDLE), ('thread', W.HANDLE), ('pid', W.DWORD), ('tid', W.DWORD)]


def checked(result):
    if not result:
        raise C.WinError(C.get_last_error())
    return result


def kernel_api():
    k = C.WinDLL('kernel32', use_last_error=True)
    specs = {
        'CreateJobObjectW': (W.HANDLE, W.LPVOID, W.LPCWSTR),
        'SetInformationJobObject': (W.BOOL, W.HANDLE, C.c_int, W.LPVOID, W.DWORD),
        'QueryInformationJobObject': (W.BOOL, W.HANDLE, C.c_int, W.LPVOID, W.DWORD, W.LPVOID),
        'TerminateJobObject': (W.BOOL, W.HANDLE, W.UINT),
        'CloseHandle': (W.BOOL, W.HANDLE),
        'InitializeProcThreadAttributeList': (W.BOOL, W.LPVOID, W.DWORD, W.DWORD, C.POINTER(C.c_size_t)),
        'UpdateProcThreadAttribute': (W.BOOL, W.LPVOID, W.DWORD, C.c_size_t, W.LPVOID, C.c_size_t,
                                      W.LPVOID, W.LPVOID),
        'DeleteProcThreadAttributeList': (None, W.LPVOID),
        'CreateProcessW': (W.BOOL, W.LPCWSTR, W.LPWSTR, W.LPVOID, W.LPVOID, W.BOOL, W.DWORD,
                           W.LPVOID, W.LPCWSTR, C.POINTER(StartupEx), C.POINTER(ProcessInfo)),
        'WaitForSingleObject': (W.DWORD, W.HANDLE, W.DWORD),
        'GetExitCodeProcess': (W.BOOL, W.HANDLE, C.POINTER(W.DWORD)),
        'GetCurrentProcess': (W.HANDLE,),
        'DuplicateHandle': (W.BOOL, W.HANDLE, W.HANDLE, W.HANDLE, C.POINTER(W.HANDLE), W.DWORD, W.BOOL, W.DWORD),
    }
    for name, (result, *arguments) in specs.items():
        fn = getattr(k, name)
        fn.restype, fn.argtypes = result, arguments
    return k


class Job:
    def __init__(self):
        self.k = kernel_api()
        self.handle = checked(self.k.CreateJobObjectW(None, None))
        self.process = None
        self.pid = None
        self.returncode = None
        limit = ExtendedLimit()
        limit.basic.flags = 0x2000  # KILL_ON_JOB_CLOSE, without any breakaway flag
        try:
            checked(self.k.SetInformationJobObject(self.handle, 9, C.byref(limit), C.sizeof(limit)))
        except BaseException:
            self.k.CloseHandle(self.handle)
            raise

    def close(self):
        if self.process:
            self.k.CloseHandle(self.process)
            self.process = None
        if self.handle:
            self.k.CloseHandle(self.handle)
            self.handle = None

    def start(self, argv, cwd, env, stdin, stdout, stderr):
        import msvcrt

        attributes_size = C.c_size_t()
        self.k.InitializeProcThreadAttributeList(None, 2, 0, C.byref(attributes_size))
        attributes = C.create_string_buffer(attributes_size.value)
        checked(self.k.InitializeProcThreadAttributeList(attributes, 2, 0, C.byref(attributes_size)))
        handles = (W.HANDLE * 3)()
        current = self.k.GetCurrentProcess()
        try:
            for idx, stream in enumerate((stdin, stdout, stderr)):
                duplicate = W.HANDLE()
                checked(self.k.DuplicateHandle(current, msvcrt.get_osfhandle(stream.fileno()), current,
                                               C.byref(duplicate), 0, True, 2))
                handles[idx] = duplicate.value
            jobs = (W.HANDLE * 1)(self.handle)
            checked(self.k.UpdateProcThreadAttribute(attributes, 0, 0x0002000D, jobs, C.sizeof(jobs), None, None))
            checked(self.k.UpdateProcThreadAttribute(attributes, 0, 0x00020002, handles, C.sizeof(handles), None, None))
            startup = StartupEx()
            startup.startup.size = C.sizeof(startup)
            startup.startup.flags = 0x101  # STARTF_USESTDHANDLES | STARTF_USESHOWWINDOW
            startup.startup.stdin, startup.startup.stdout, startup.startup.stderr = handles
            startup.attributes = C.cast(attributes, W.LPVOID)
            pi = ProcessInfo()
            command = C.create_unicode_buffer(subprocess.list2cmdline(argv))
            environment = C.create_unicode_buffer('\0'.join(
                f'{key}={env[key]}' for key in sorted(env, key=str.upper)) + '\0')
            checked(self.k.CreateProcessW(None, command, None, None, True, 0x08080400,
                                         environment, str(cwd) if cwd else None, C.byref(startup), C.byref(pi)))
            self.process, self.pid = pi.process, pi.pid
            self.k.CloseHandle(pi.thread)
        finally:
            for handle in handles:
                if handle:
                    self.k.CloseHandle(handle)
            self.k.DeleteProcThreadAttributeList(attributes)

    def wait_slice(self, seconds):
        outcome = self.k.WaitForSingleObject(self.process, min(0xfffffffe, max(0, int(seconds * 1000))))
        if outcome == 258:
            return False
        if outcome != 0:
            raise C.WinError(C.get_last_error())
        code = W.DWORD()
        checked(self.k.GetExitCodeProcess(self.process, C.byref(code)))
        self.returncode = code.value
        return True

    def active(self):
        info = Accounting()
        checked(self.k.QueryInformationJobObject(self.handle, 1, C.byref(info), C.sizeof(info), None))
        return info.active

    def verify_empty(self, timeout=5):
        try:
            if self.active():
                checked(self.k.TerminateJobObject(self.handle, 1))
                deadline = time.monotonic() + timeout
                while self.active() and time.monotonic() < deadline:
                    time.sleep(min(0.02, max(0, deadline - time.monotonic())))
            return self.active() == 0
        except OSError:
            return False
