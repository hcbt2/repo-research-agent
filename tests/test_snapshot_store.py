import os
from pathlib import Path
import stat
import subprocess

import pytest

from repo_research.snapshot_store import Snapshot, SnapshotError, SnapshotLimits, SnapshotStore


def test_snapshot_default_limits():
    limits = SnapshotLimits()
    assert limits.timeout_seconds == 120.0
    assert limits.max_bare_repo_bytes == 536870912
    assert limits.max_unpacked_bytes == 1073741824
    assert limits.max_objects > 0
    assert limits.max_blob_bytes == 2097152
    assert limits.max_line_bytes == 4096


@pytest.mark.parametrize(("limit", "reason"), [
    ("max_bare_repo_bytes", "bare_repo_bytes"),
    ("max_unpacked_bytes", "unpacked_bytes"),
    ("max_objects", "objects"),
])
def test_import_quota_never_publishes_failed_snapshot(data_dir, remote, limit, reason):
    from hashlib import sha256

    bare, commit = remote
    identity = "example/project"
    store = SnapshotStore(data_dir, lambda _: str(bare), limits=SnapshotLimits(**{limit: 1}))
    with pytest.raises(SnapshotError, match=reason):
        store.import_snapshot(identity, commit)
    snapshot = Snapshot(sha256(f"{identity}@{commit}".encode()).hexdigest(), identity, commit)
    assert store.status(snapshot) == "FAILED"
    with pytest.raises(SnapshotError, match="READY"):
        store.entries(snapshot)
    assert not list((data_dir / "snapshots").glob("tmp*"))


def test_fixed_commit_import_rejects_bad_identity_and_sha_before_resolving_remote(data_dir):
    def remote_source(identity):
        pytest.fail(f"remote resolution attempted for {identity}")

    store = SnapshotStore(data_dir, remote_source)
    with pytest.raises(SnapshotError, match="GitHub"):
        store.import_snapshot("https://example.test/owner/repo", "a" * 40)
    with pytest.raises(SnapshotError, match="full commit SHA"):
        store.import_snapshot("owner/repo", "main")


def test_snapshot_publish_retries_transient_windows_rename(data_dir, remote, monkeypatch):
    bare, commit = remote
    store = SnapshotStore(data_dir, lambda _: str(bare))
    rename = Path.rename
    attempts = []

    def briefly_locked(staging, destination):
        if staging.name == "repo.git" and destination.parent == store.directory:
            attempts.append(destination)
            if len(attempts) == 1:
                interrupted = PermissionError("temporary Windows sharing denial")
                interrupted.winerror = 32
                raise interrupted
        return rename(staging, destination)

    monkeypatch.setattr(Path, "rename", briefly_locked)
    snapshot = store.import_snapshot("example/project", commit)
    assert len(attempts) == 2
    assert store.read(snapshot, "README.md", 1, 1)["sha256"]


def test_reads_raw_git_paths_and_classifies_excluded_files(data_dir, object_remote):
    bare, commit = object_remote
    store = SnapshotStore(data_dir, lambda _: str(bare), limits=SnapshotLimits(max_blob_bytes=5000))
    snapshot = store.import_snapshot("Example/Project", commit.upper())
    entries, excluded = store.entries(snapshot)
    assert set(entries) == {"CON", "NUL", "AUX", "README.md", "Readme.md", "long.py"}
    assert {reason: count for reason, count in excluded.items() if count} == {
        "symlink": 1, "submodule": 1, "binary": 1,
        "unsupported_encoding": 1, "oversized_blob": 1,
    }
    assert store.read(snapshot, "Readme.md", 1, 1)["text"] == "mixed case\n"
    assert store.read(snapshot, "README.md", 1, 1)["text"] == "uppercase\n"
    for name in ("CON", "NUL", "AUX"):
        assert store.read(snapshot, name, 1, 1)["text"] == name
    for path, reason in {"a-link": "symlink", "sub": "submodule", "binary": "binary",
                         "unknown": "unsupported_encoding", "big": "oversized_blob"}.items():
        result = store.read(snapshot, path, 1, 1)
        assert result["skipped_reason"] == reason
        assert result["excluded_summary"] == excluded
    line = store.read(snapshot, "long.py", 2, 2)
    assert line["text"] == "X" * 4095
    assert line["truncated"] is True
    assert line["truncated_lines"] == [2]
    assert (line["byte_start"], line["byte_end"]) == (7, 4207)
    assert line["sha256"] == "466d8bc9b98ee98d3f825600be0f5e73c80e3a75dd76c4c0107c508c0e9c403d"


def test_missing_blob_is_unavailable_with_source_still_present(data_dir, remote):
    bare, commit = remote
    store = SnapshotStore(data_dir, lambda _: str(bare))
    snapshot = store.import_snapshot("example/project", commit)
    entries, _ = store.entries(snapshot)
    entry = entries["module.py"]
    destination = data_dir / "snapshots" / snapshot.snapshot_id
    pack, = (destination / "objects" / "pack").glob("*.pack")
    content = pack.read_bytes()
    for path in (pack.with_suffix(".idx"), pack):
        path.chmod(stat.S_IREAD | stat.S_IWRITE)
        path.unlink()
    git = ["git", "--git-dir", str(destination)]
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    subprocess.run([*git, "unpack-objects"], input=content, env=env, check=True)
    subprocess.run([*git, "config", "remote.origin.url", bare.as_uri()], env=env, check=True)
    subprocess.run([*git, "config", "remote.origin.promisor", "true"], env=env, check=True)
    subprocess.run([*git, "config", "extensions.partialClone", "origin"], env=env, check=True)
    missing = destination / "objects" / entry.oid[:2] / entry.oid[2:]
    missing.chmod(stat.S_IREAD | stat.S_IWRITE)
    missing.unlink()

    with pytest.raises(SnapshotError, match="blob is unavailable"):
        store.read(snapshot, "module.py", 1, 1)
    assert not missing.exists()


def test_import_ignores_inherited_git_rewrite_and_hides_staging(data_dir, remote, monkeypatch):
    from hashlib import sha256

    bare, commit = remote
    identity = "example/project"
    pending = Snapshot(sha256(f"{identity}@{commit}".encode()).hexdigest(), identity, commit)
    redirect = (data_dir / "nonexistent.git").as_uri()
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", f"url.{redirect}.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", bare.as_uri())
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "")

    def source(_):
        with pytest.raises(SnapshotError, match="READY"):
            store.read(pending, "module.py", 1, 1)
        return bare.as_uri()

    store = SnapshotStore(data_dir, source)
    assert store.resolve_ref(identity, "main") == commit
    assert store.import_snapshot(identity, commit) == pending
    assert store.status(pending) == "READY"


@pytest.mark.skipif(os.name != "nt", reason="Windows process job acceptance")
def test_fetch_timeout_kills_windows_descendant_before_removing_staging(data_dir, remote, monkeypatch):
    import ctypes
    from ctypes import wintypes
    from hashlib import sha256
    import io
    import platform
    import shutil
    import sys
    from zipfile import ZipFile

    # Use the existing Python console launcher to occupy the system-Git process boundary.
    from pip._vendor import distlib

    real_git = shutil.which("git")
    bare, commit = remote
    bin_dir = data_dir / "bin"
    bin_dir.mkdir()
    child_pid = data_dir / "child.pid"
    identity = "example/project"
    base_python = sys._base_executable
    child = (
        "from pathlib import Path\n"
        "import os, time\n"
        "with open('held-by-child', 'wb'):\n"
        f"    Path({str(child_pid)!r}).write_text(str(os.getpid()))\n"
        "    time.sleep(60)\n"
    )
    shim = (
        "import subprocess, sys, time\n"
        "if 'fetch' in sys.argv[1:]:\n"
        f"    subprocess.Popen([{base_python!r}, '-c', {child!r}])\n"
        "    time.sleep(60)\n"
        f"sys.exit(subprocess.call([{real_git!r}, *sys.argv[1:]]))\n"
    )
    archive = io.BytesIO()
    with ZipFile(archive, "w") as zipped:
        zipped.writestr("__main__.py", shim)
    architecture = {"ARM64": "64-arm", "AMD64": "64", "X86": "32"}[platform.machine().upper()]
    stub = Path(distlib.__file__).parent / f"t{architecture}.exe"
    (bin_dir / "git.exe").write_bytes(
        stub.read_bytes() + f'#!"{base_python}"\r\n'.encode("utf-8") + archive.getvalue()
    )
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ["PATH"])
    store = SnapshotStore(data_dir, lambda _: str(bare), limits=SnapshotLimits(timeout_seconds=3.0))
    snapshot = Snapshot(sha256(f"{identity}@{commit}".encode()).hexdigest(), identity, commit)
    with pytest.raises(SnapshotError, match="timeout"):
        store.import_snapshot(identity, commit)
    pid = int(child_pid.read_text())

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
    if handle:
        try:
            assert kernel.WaitForSingleObject(handle, 0) == 0  # WAIT_OBJECT_0
        finally:
            kernel.CloseHandle(handle)
    else:
        assert ctypes.get_last_error() == 87  # PID no longer exists
    assert store.status(snapshot) == "FAILED"
    assert not list((data_dir / "snapshots").glob("tmp*"))


@pytest.fixture
def object_remote(data_dir, remote):
    bare, parent = remote
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
               TMP=str(data_dir), TEMP=str(data_dir), TMPDIR=str(data_dir))

    def git(*args, raw=b""):
        return subprocess.check_output(
            ["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test", *args],
            cwd=bare, env=env, input=raw,
        ).strip()

    specs = {
        "README.md": b"uppercase\n", "Readme.md": b"mixed case\n",
        "CON": b"CON", "AUX": b"AUX", "NUL": b"NUL", "a-link": b"/tmp/fixture",
        "binary": b"hi\0", "unknown": b"\xff", "big": b"x" * 5001,
        "long.py": b"first\r\n" + b"X" * 4095 + "界".encode() + b"z" * 100 + b"\r\n",
    }
    tree = []
    for name, content in specs.items():
        oid = git("hash-object", "-w", "--stdin", raw=content)
        mode = b"120000" if name == "a-link" else b"100755" if name == "CON" else b"100644"
        tree.append(mode + b" blob " + oid + b"\t" + name.encode() + b"\0")
    tree.append(b"160000 commit " + parent.encode() + b"\tsub\0")
    tree_oid = git("mktree", "-z", raw=b"".join(tree))
    commit = git("commit-tree", tree_oid.decode(), "-m", "object fixture").decode()
    git("update-ref", "refs/heads/objects", commit)
    return bare, commit
