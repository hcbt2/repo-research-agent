from contextlib import ExitStack, contextmanager
import ctypes as c
from ctypes import wintypes as w
import json
import msvcrt
import os
from pathlib import Path
import shutil
import socket
import subprocess
from tempfile import TemporaryDirectory
from threading import Thread
from time import monotonic, sleep
from uuid import uuid4

from windows_eval_network import restrict_package_network


class SecurityCapabilities(c.Structure):
    _fields_ = [("package", c.c_void_p), ("capabilities", c.c_void_p), ("count", w.DWORD), ("reserved", w.DWORD)]


class SidAttributes(c.Structure):
    _fields_ = [("sid", c.c_void_p), ("attributes", w.DWORD)]


class Startup(c.Structure):
    _fields_ = [("size", w.DWORD), ("reserved", w.LPWSTR), ("desktop", w.LPWSTR), ("title", w.LPWSTR),
                *[(name, w.DWORD) for name in ("x", "y", "width", "height", "columns", "rows", "fill", "flags")],
                ("show", w.WORD), ("reserved_size", w.WORD), ("reserved_data", c.c_void_p),
                ("stdin", w.HANDLE), ("stdout", w.HANDLE), ("stderr", w.HANDLE), ("attributes", c.c_void_p)]


class ProcessInfo(c.Structure):
    _fields_ = [("process", w.HANDLE), ("thread", w.HANDLE), ("pid", w.DWORD), ("tid", w.DWORD)]


class JobLimits(c.Structure):
    _fields_ = [("process_user_time", c.c_int64), ("job_user_time", c.c_int64), ("flags", w.DWORD),
                ("working_set_min", c.c_size_t), ("working_set_max", c.c_size_t), ("active", w.DWORD),
                ("affinity", c.c_size_t), ("priority", w.DWORD), ("scheduling", w.DWORD)]


class ExtendedJobLimits(c.Structure):
    _fields_ = [("basic", JobLimits), ("io", c.c_uint64 * 6), ("process_memory", c.c_size_t),
                ("job_memory", c.c_size_t), ("process_peak", c.c_size_t), ("job_peak", c.c_size_t)]


class JobAccounting(c.Structure):
    _fields_ = [("times", c.c_int64 * 4), ("page_faults", w.DWORD), ("total_processes", w.DWORD),
                ("active_processes", w.DWORD), ("terminated_processes", w.DWORD)]


def load_api(dll, functions):
    api = c.WinDLL(dll, use_last_error=True)
    for name, result, arguments in functions:
        method = getattr(api, name)
        method.argtypes, method.restype = arguments, result
    return api


@contextmanager
def appcontainer_profile():
    sid = c.c_void_p()
    name = "RepoResearchProbe" + uuid4().hex
    api = load_api("userenv.dll", [
        ("CreateAppContainerProfile", w.DWORD, (w.LPCWSTR, w.LPCWSTR, w.LPCWSTR, c.c_void_p, w.DWORD,
                                               c.POINTER(c.c_void_p))),
        ("DeleteAppContainerProfile", w.DWORD, (w.LPCWSTR,)),
        ("GetAppContainerFolderPath", w.DWORD, (w.LPCWSTR, c.POINTER(w.LPWSTR))),
    ])
    acl = load_api("advapi32.dll", [
        ("FreeSid", c.c_void_p, (c.c_void_p,)),
        ("ConvertSidToStringSidW", w.BOOL, (c.c_void_p, c.POINTER(w.LPWSTR))),
    ])
    code = api.CreateAppContainerProfile(name, name, "Temporary repository evaluation probe", None, 0, c.byref(sid))
    if code:
        raise OSError(f"CreateAppContainerProfile failed (0x{code:08x})")
    try:
        text = w.LPWSTR()
        if not acl.ConvertSidToStringSidW(sid, c.byref(text)):
            raise c.WinError(c.get_last_error())
        try:
            folder = w.LPWSTR()
            code = api.GetAppContainerFolderPath(text, c.byref(folder))
            if code:
                raise OSError(f"GetAppContainerFolderPath failed (0x{code:08x})")
            try:
                yield sid.value, text.value, Path(folder.value)
            finally:
                load_api("ole32.dll", [("CoTaskMemFree", None, (c.c_void_p,))]).CoTaskMemFree(c.cast(folder, c.c_void_p))
        finally:
            load_api("kernel32.dll", [("LocalFree", c.c_void_p, (c.c_void_p,))]).LocalFree(c.cast(text, c.c_void_p))
    finally:
        acl.FreeSid(sid)
        code = api.DeleteAppContainerProfile(name)
        if code:
            raise OSError(f"DeleteAppContainerProfile failed (0x{code:08x})")


@contextmanager
def loopback_exemption(sid):
    command = [str(Path(os.environ["SystemRoot"]) / "System32" / "CheckNetIsolation.exe"), "LoopbackExempt"]
    subprocess.run([*command, "-a", f"-p={sid}"], check=True, capture_output=True, timeout=10)
    try:
        yield
    finally:
        subprocess.run([*command, "-d", f"-p={sid}"], check=True, capture_output=True, timeout=10)


def run_appcontainer(package_sid, command, directory, state, profile, *,
                     environment=None, timeout_seconds=15, label="probe", exchange=None):
    pointer = c.c_void_p
    kernel = load_api("kernel32.dll", [
        ("InitializeProcThreadAttributeList", w.BOOL, (pointer, w.DWORD, w.DWORD, c.POINTER(c.c_size_t))),
        ("UpdateProcThreadAttribute", w.BOOL, (pointer, w.DWORD, c.c_size_t, pointer, c.c_size_t, pointer, pointer)),
        ("DeleteProcThreadAttributeList", None, (pointer,)),
        ("CreateProcessW", w.BOOL, (w.LPCWSTR, w.LPWSTR, pointer, pointer, w.BOOL, w.DWORD, pointer, w.LPCWSTR,
                                    c.POINTER(Startup), c.POINTER(ProcessInfo))),
        ("ResumeThread", w.DWORD, (w.HANDLE,)),
        ("CreateJobObjectW", w.HANDLE, (pointer, w.LPCWSTR)),
        ("SetInformationJobObject", w.BOOL, (w.HANDLE, c.c_int, pointer, w.DWORD)),
        ("AssignProcessToJobObject", w.BOOL, (w.HANDLE, w.HANDLE)),
        ("TerminateJobObject", w.BOOL, (w.HANDLE, w.UINT)),
        ("WaitForSingleObject", w.DWORD, (w.HANDLE, w.DWORD)),
        ("TerminateProcess", w.BOOL, (w.HANDLE, w.UINT)),
        ("GetExitCodeProcess", w.BOOL, (w.HANDLE, c.POINTER(w.DWORD))),
        ("LocalFree", pointer, (pointer,)),
        ("CloseHandle", w.BOOL, (w.HANDLE,)),
    ])
    security = load_api("advapi32.dll", [
        ("ConvertStringSidToSidW", w.BOOL, (w.LPCWSTR, c.POINTER(pointer))),
        ("OpenProcessToken", w.BOOL, (w.HANDLE, w.DWORD, c.POINTER(w.HANDLE))),
        ("GetTokenInformation", w.BOOL, (w.HANDLE, c.c_int, pointer, w.DWORD, c.POINTER(w.DWORD))),
        ("EqualSid", w.BOOL, (pointer, pointer)),
    ])

    def require(ok):
        if not ok:
            raise c.WinError(c.get_last_error())

    with ExitStack() as cleanup:
        capability_sid = pointer()
        require(security.ConvertStringSidToSidW("S-1-15-3-1", c.byref(capability_sid)))
        cleanup.callback(kernel.LocalFree, capability_sid)
        capability = SidAttributes(capability_sid, 4)
        attributes = SecurityCapabilities(package_sid, c.cast(c.byref(capability), pointer), 1, 0)
        stdout_path = state / f"{label}.stdout"
        output_file = cleanup.enter_context(stdout_path.open("wb"))
        if exchange is None:
            stdin_file = cleanup.enter_context(open(os.devnull, "rb"))
            stdout_file = output_file
        else:
            child_read, host_write = os.pipe()
            host_read, child_write = os.pipe()
            stdin_file = cleanup.enter_context(os.fdopen(child_read, "rb"))
            stdout_file = cleanup.enter_context(os.fdopen(child_write, "wb"))
            host_input = cleanup.enter_context(os.fdopen(host_write, "wb"))
            host_output = cleanup.enter_context(os.fdopen(host_read, "rb"))
        std_handles = (w.HANDLE * 3)(*(msvcrt.get_osfhandle(stream.fileno()) for stream in
                                      (stdin_file, stdout_file, output_file)))
        inherited = (w.HANDLE * len(set(std_handles)))(*dict.fromkeys(std_handles))
        def clear_inheritance(stream):
            if not stream.closed:
                os.set_handle_inheritable(msvcrt.get_osfhandle(stream.fileno()), False)

        for stream in dict.fromkeys((stdin_file, stdout_file, output_file)):
            os.set_handle_inheritable(msvcrt.get_osfhandle(stream.fileno()), True)
            cleanup.callback(clear_inheritance, stream)
        size = c.c_size_t()
        kernel.InitializeProcThreadAttributeList(None, 2, 0, c.byref(size))
        attribute_list = c.create_string_buffer(size.value)
        require(kernel.InitializeProcThreadAttributeList(attribute_list, 2, 0, c.byref(size)))
        cleanup.callback(kernel.DeleteProcThreadAttributeList, attribute_list)
        require(kernel.UpdateProcThreadAttribute(attribute_list, 0, 0x00020009, c.byref(attributes),
                                                 c.sizeof(attributes), None, None))
        require(kernel.UpdateProcThreadAttribute(attribute_list, 0, 0x00020002, c.byref(inherited),
                                                 c.sizeof(inherited), None, None))
        startup = Startup(size=c.sizeof(Startup), attributes=c.cast(attribute_list, pointer), flags=0x100,
                          stdin=std_handles[0], stdout=std_handles[1], stderr=std_handles[2])
        info = ProcessInfo()
        command_line = c.create_unicode_buffer(subprocess.list2cmdline(command))
        variables = {**(environment or {}), "LOCALAPPDATA": str(profile),
                     "SystemRoot": os.environ["SystemRoot"], "TEMP": str(state), "TMP": str(state)}
        env = c.create_unicode_buffer("\0".join(f"{key}={value}" for key, value in
                                               sorted(variables.items(), key=lambda pair: pair[0].upper())) + "\0")
        require(kernel.CreateProcessW(command[0], command_line, None, None, True, 0x08080404,
                                      env, str(directory), c.byref(startup), c.byref(info)))
        cleanup.callback(kernel.CloseHandle, info.process)
        cleanup.callback(kernel.CloseHandle, info.thread)
        cleanup.callback(kernel.TerminateProcess, info.process, 1)
        token, is_container, written = w.HANDLE(), w.DWORD(), w.DWORD()
        require(security.OpenProcessToken(info.process, 8, c.byref(token)))
        cleanup.callback(kernel.CloseHandle, token)
        require(security.GetTokenInformation(token, 29, c.byref(is_container), c.sizeof(is_container), c.byref(written)))
        if not is_container.value:
            raise RuntimeError("Windows did not assign an AppContainer token")
        security.GetTokenInformation(token, 31, None, 0, c.byref(written))
        sid_info = c.create_string_buffer(written.value)
        require(security.GetTokenInformation(token, 31, sid_info, written, c.byref(written)))
        actual_sid = c.cast(sid_info, c.POINTER(pointer)).contents
        if not actual_sid or not security.EqualSid(actual_sid, package_sid):
            raise RuntimeError("the process AppContainer SID differs from the filter scope")
        job = kernel.CreateJobObjectW(None, None)
        require(job)
        cleanup.callback(kernel.CloseHandle, job)
        limits = ExtendedJobLimits(basic=JobLimits(flags=0x2000))
        require(kernel.SetInformationJobObject(job, 9, c.byref(limits), c.sizeof(limits)))
        require(kernel.AssignProcessToJobObject(job, info.process))
        require(kernel.ResumeThread(info.thread) != 0xFFFFFFFF)
        errors = []
        if exchange is not None:
            for stream in (stdin_file, stdout_file):
                os.set_handle_inheritable(msvcrt.get_osfhandle(stream.fileno()), False)
                stream.close()

            def communicate():
                try:
                    exchange(host_input, host_output)
                except Exception as error:
                    errors.append(error)
                finally:
                    host_input.close()

            worker = Thread(target=communicate, daemon=True)
            worker.start()
        wait_result = kernel.WaitForSingleObject(info.process, round(timeout_seconds * 1000))
        if wait_result == 258:
            require(kernel.TerminateJobObject(job, 1))
            kernel.WaitForSingleObject(info.process, 5000)
            with stdout_path.open("rb") as diagnostics:
                diagnostics.seek(max(0, stdout_path.stat().st_size - 4096))
                detail = diagnostics.read(4096).decode("utf-8", errors="replace").strip()
            raise TimeoutError(f"AppContainer command exceeded its {timeout_seconds}s deadline: {detail}")
        if wait_result:
            raise c.WinError(c.get_last_error())
        if exchange is not None:
            worker.join(timeout=5)
            if worker.is_alive():
                raise TimeoutError("AppContainer protocol exchange did not terminate")
            if errors:
                with stdout_path.open("rb") as diagnostics:
                    detail = diagnostics.read(4096).decode("utf-8", errors="replace").strip()
                raise OSError(f"AppContainer protocol exchange failed: {errors[0]}\n{detail}") from errors[0]
        exit_code = w.DWORD()
        require(kernel.GetExitCodeProcess(info.process, c.byref(exit_code)))
        if exit_code.value:
            with stdout_path.open("rb") as diagnostics:
                detail = diagnostics.read(4096).decode("utf-8", errors="replace").strip()
            raise OSError(f"AppContainer command exited with 0x{exit_code.value:08x}: {detail}")
        return stdout_path


def run_user_job(command, directory, state, *, environment, timeout_seconds=90, label="host"):
    """Run as the current Windows user, with a kill-on-close job and hard deadline."""
    kernel = load_api("kernel32.dll", [
        ("CreateJobObjectW", w.HANDLE, (c.c_void_p, w.LPCWSTR)),
        ("SetInformationJobObject", w.BOOL, (w.HANDLE, c.c_int, c.c_void_p, w.DWORD)),
        ("AssignProcessToJobObject", w.BOOL, (w.HANDLE, w.HANDLE)),
        ("TerminateJobObject", w.BOOL, (w.HANDLE, w.UINT)),
        ("TerminateProcess", w.BOOL, (w.HANDLE, w.UINT)),
        ("QueryInformationJobObject", w.BOOL, (w.HANDLE, c.c_int, c.c_void_p, w.DWORD, c.c_void_p)),
        ("ResumeThread", w.DWORD, (w.HANDLE,)),
        ("CreateProcessW", w.BOOL, (w.LPCWSTR, w.LPWSTR, c.c_void_p, c.c_void_p, w.BOOL,
                                    w.DWORD, c.c_void_p, w.LPCWSTR, c.POINTER(Startup), c.POINTER(ProcessInfo))),
        ("WaitForSingleObject", w.DWORD, (w.HANDLE, w.DWORD)),
        ("GetExitCodeProcess", w.BOOL, (w.HANDLE, c.POINTER(w.DWORD))),
        ("CloseHandle", w.BOOL, (w.HANDLE,)),
    ])
    output = state / f"{label}.stdout"
    with output.open("wb") as stream:
        with open(os.devnull, "rb") as null:
            handles = [msvcrt.get_osfhandle(null.fileno()), msvcrt.get_osfhandle(stream.fileno())]
            for handle in handles:
                os.set_handle_inheritable(handle, True)
            startup = Startup(size=c.sizeof(Startup), flags=0x100, stdin=handles[0],
                              stdout=handles[1], stderr=handles[1])
            info = ProcessInfo()
            env = c.create_unicode_buffer("\0".join(f"{key}={value}" for key, value in
                                                         sorted(environment.items(), key=lambda item: item[0].upper())) + "\0")
            line = c.create_unicode_buffer(subprocess.list2cmdline(command))
            created = kernel.CreateProcessW(command[0], line, None, None, True, 0x08000404,
                                            env, str(directory), c.byref(startup), c.byref(info))
            for handle in handles:
                os.set_handle_inheritable(handle, False)
            if not created:
                raise c.WinError(c.get_last_error())
        job = kernel.CreateJobObjectW(None, None)
        assigned = False
        try:
            if not job:
                raise c.WinError(c.get_last_error())
            limits = ExtendedJobLimits(basic=JobLimits(flags=0x2000))
            if not kernel.SetInformationJobObject(job, 9, c.byref(limits), c.sizeof(limits)):
                raise c.WinError(c.get_last_error())
            if not kernel.AssignProcessToJobObject(job, info.process):
                raise c.WinError(c.get_last_error())
            assigned = True
            if kernel.ResumeThread(info.thread) == 0xFFFFFFFF:
                raise c.WinError(c.get_last_error())
            status = kernel.WaitForSingleObject(info.process, round(timeout_seconds * 1000))
            if status == 258:
                raise TimeoutError(f"user job exceeded its {timeout_seconds}s deadline")
            if status:
                raise c.WinError(c.get_last_error())
            exit_code = w.DWORD()
            if not kernel.GetExitCodeProcess(info.process, c.byref(exit_code)):
                raise c.WinError(c.get_last_error())
            if exit_code.value:
                raise OSError(f"user job exited with 0x{exit_code.value:08x}: "
                              + output.read_text(encoding="utf-8", errors="replace")[-4096:])
            return output
        finally:
            try:
                if assigned:
                    accounting = JobAccounting()
                    if not kernel.TerminateJobObject(job, 1):
                        raise c.WinError(c.get_last_error())
                    deadline = monotonic() + 5
                    while True:
                        if not kernel.QueryInformationJobObject(job, 1, c.byref(accounting), c.sizeof(accounting), None):
                            raise c.WinError(c.get_last_error())
                        if not accounting.active_processes:
                            break
                        if monotonic() >= deadline:
                            raise TimeoutError("user job still has active processes after termination")
                        sleep(0.01)
                else:
                    # Assignment failure leaves a suspended process outside the job.
                    if not kernel.TerminateProcess(info.process, 1):
                        raise c.WinError(c.get_last_error())
                    if kernel.WaitForSingleObject(info.process, 5000):
                        raise RuntimeError("suspended user process could not be reaped")
            finally:
                if job:
                    kernel.CloseHandle(job)
                kernel.CloseHandle(info.thread)
                kernel.CloseHandle(info.process)


def acl(path, *options, timeout=10):
    subprocess.run(["icacls", str(path), *options], check=True, capture_output=True, timeout=timeout)


PROBE = r"""
const fs = require('node:fs');
const net = require('node:net');
const {spawn} = require('node:child_process');
function check(op) { try { op(); return 'allowed'; } catch (err) { return err.code; } }
function connect(host, port) {
  return new Promise(resolve => {
    const socket = net.createConnection({host, port: +port});
    const done = result => { socket.destroy(); resolve(result); };
    socket.setTimeout(1800);
    socket.once('connect', () => done('allowed'));
    socket.once('timeout', () => done('timeout'));
    socket.once('error', err => done(err.code));
  });
}
const [snapshot, privateFile, output, allowed, blocked, ipv6] = process.argv.slice(1);
async function main() {
  const result = {
    snapshot_read: check(() => fs.readFileSync(snapshot)),
    snapshot_write: check(() => fs.appendFileSync(snapshot, 'probe')),
    private_read: check(() => fs.readFileSync(privateFile)),
    meter_tcp: await connect('127.0.0.1', allowed),
    other_loopback_tcp: await connect('127.0.0.1', blocked),
    ipv6_tcp: await connect('::1', ipv6),
  };
  const childOutput = output + '.child';
  const child = `${connect.toString()}\nconst net = require('node:net');\n`
    + `connect('127.0.0.1', process.argv[1]).then(value => require('node:fs').writeFileSync(process.argv[2], value));`;
  await new Promise((resolve, reject) => {
    const childProcess = spawn(process.execPath, ['-e', child, blocked, childOutput], {stdio: 'inherit'});
    const timer = setTimeout(() => { childProcess.kill(); reject(Error('child probe timed out')); }, 6000);
    childProcess.once('error', error => { clearTimeout(timer); reject(error); });
    childProcess.once('exit', code => { clearTimeout(timer); if (code === 0) resolve(); else reject(Error(`child exit ${code}`)); });
  });
  result.child_other_loopback_tcp = fs.readFileSync(childOutput, 'utf8');
  fs.writeFileSync(output, JSON.stringify(result));
}
main().catch(err => { console.error(err.stack); process.exitCode = 1; });
"""


def main():
    data = (Path(__file__).resolve().parents[1] / ".data").resolve()
    node = shutil.which("node.exe")
    if node is None:
        raise RuntimeError("the pinned baseline requires Node.js")
    with TemporaryDirectory(prefix="isolation-probe-", dir=data) as temporary, ExitStack() as stack:
        root = Path(temporary)
        inputs, state = root / "inputs", root / "state"
        inputs.mkdir()
        state.mkdir()
        snapshot, private = inputs / "source.txt", root / "private.txt"
        snapshot.write_text("test data\n", encoding="ascii")
        private.write_text("synthetic private fixture\n", encoding="ascii")
        executable = shutil.copyfile(node, inputs / "node.exe")
        listeners = []
        for family, host in ((socket.AF_INET, "127.0.0.1"), (socket.AF_INET, "127.0.0.1"), (socket.AF_INET6, "::1")):
            listener = stack.enter_context(socket.socket(family, socket.SOCK_STREAM))
            listener.bind((host, 0))
            listener.listen()
            listeners.append(str(listener.getsockname()[1]))
        package, sid, profile = stack.enter_context(appcontainer_profile())
        acl(root, "/grant", f"*{sid}:(RX)")
        acl(inputs, "/grant", f"*{sid}:(OI)(CI)(RX)")
        acl(state, "/grant", f"*{sid}:(OI)(CI)(M)")
        acl(state, "/setintegritylevel", "(OI)(CI)L")
        rules = stack.enter_context(restrict_package_network(package, int(listeners[0])))
        stack.enter_context(loopback_exemption(sid))
        output = state / "probe.json"
        # An eval entry point avoids the module loader walking unshared parent directories.
        run_appcontainer(package, [str(executable), "-e", PROBE, str(snapshot), str(private), str(output),
                                   *listeners], inputs, state, profile)
        observations = json.loads(output.read_bytes())
        expected_deny = {"EACCES", "EPERM"}
        passed = (observations["snapshot_read"] == observations["meter_tcp"] == "allowed"
                  and all(observations[key] in expected_deny for key in
                          ("snapshot_write", "private_read", "other_loopback_tcp", "ipv6_tcp",
                           "child_other_loopback_tcp")))
    print(json.dumps({"checks": observations, "dynamic_filters": len(rules), "probe_passed": passed}, indent=2))
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
