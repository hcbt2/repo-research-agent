import asyncio
from contextlib import contextmanager
from hashlib import sha256
import os
from pathlib import Path, PurePosixPath
import re
import stat

from .discovery import GitHubError
from .snapshot_store import Snapshot, SnapshotError


SYNTHETIC_ENV = {
    "GIT_AUTHOR_NAME": "Repo Research",
    "GIT_AUTHOR_EMAIL": "snapshot@repo-research.invalid",
    "GIT_COMMITTER_NAME": "Repo Research",
    "GIT_COMMITTER_EMAIL": "snapshot@repo-research.invalid",
    "GIT_AUTHOR_DATE": "2000-01-01T00:00:00Z",
    "GIT_COMMITTER_DATE": "2000-01-01T00:00:00Z",
}


async def import_github_anchor(snapshots, github, source, *, bound=None, bind=None):
    repo = await github.repository(source["repo_identity"])
    if not repo.public:
        raise GitHubError("Anchor repository must be public")
    commit = bound.commit_sha if bound else await github.resolve_commit(repo, source["ref"])
    if bind is not None:
        bind(Snapshot.for_commit(repo.identity, commit))
    return await asyncio.to_thread(snapshots.import_snapshot, repo.identity, commit), repo


def import_local_anchor(store, source, *, bind=None):
    try:
        root = Path(source["path"]).resolve(strict=True)
    except (OSError, RuntimeError, ValueError) as exc:
        raise SnapshotError("local Anchor path is not available") from exc
    if not root.is_dir():
        raise SnapshotError("local Anchor path must be a directory")
    if store.directory.is_relative_to(root) or root.is_relative_to(store.directory):
        raise SnapshotError("local Anchor and snapshot storage must be separate directories")
    kind = source["source_kind"]
    namespace = "synthetic" if kind == "LOCAL_SYNTHETIC" else "commit"
    identity = f"local/{namespace}-{sha256(os.fsencode(root)).hexdigest()}"

    with store.staging() as (staging, monitor):
        if kind == "LOCAL_COMMIT":
            commit = source["commit_sha"].lower()
            if not re.fullmatch(r"[0-9a-f]{40}", commit):
                raise SnapshotError("expected full commit SHA")
            dot_git = root / ".git"
            git_dir = dot_git if dot_git.exists() else root
            if store._git(staging, "cat-file", "-t", commit, git_dir=git_dir,
                          monitor=monitor).strip() != b"commit":
                raise SnapshotError("local object is not the requested commit")
            snapshot = Snapshot.for_commit(identity, commit)
            if bind is not None:
                bind(snapshot)
            if store.status(snapshot) != "READY":
                store.fetch_commit(staging, str(root), commit, monitor, local=True)
                store.publish(staging, snapshot, monitor)
        else:
            commit = synthetic_commit(store, staging, root, monitor)
            snapshot = Snapshot.for_commit(identity, commit)
            if bind is not None:
                bind(snapshot)
            if store.status(snapshot) != "READY":
                store.publish(staging, snapshot, monitor)
    store._ready_path(snapshot)
    return snapshot


def synthetic_commit(store, staging, root, monitor):
    raw = store._git(staging, f"--work-tree={root}", "ls-files", "--others",
                     "--exclude=.git", "--exclude-per-directory=.gitignore", "-z", monitor=monitor)
    total = 0
    index = []
    for name in sorted(set(raw.split(b"\0")) - {b""}):
        try:
            relative = name.decode("utf-8")
        except UnicodeDecodeError:
            continue
        path = PurePosixPath(relative)
        if (relative.endswith("/") or str(path) != relative or path.is_absolute()
                or any(part.casefold() in {".git", ".."} for part in path.parts)
                or (os.name == "nt" and any("\\" in part or ":" in part for part in path.parts))):
            continue
        byte_limit = min(store.limits.max_blob_bytes, store.limits.max_unpacked_bytes - total)
        try:
            file = read_regular(root, path.parts, byte_limit)
        except OSError as exc:
            raise SnapshotError("local Anchor file changed or became unreadable during import") from exc
        if file is None:
            continue
        data, mode = file
        total += len(data)
        if len(index) >= store.limits.max_objects:
            raise SnapshotError("local Anchor exceeds objects quota")
        oid = store._git(staging, "hash-object", "-w", "--stdin", stdin=data, monitor=monitor).strip()
        index.append(mode + b" " + oid + b"\t" + name + b"\0")
    if index:
        store._git(staging, "update-index", "-z", "--index-info", stdin=b"".join(index), monitor=monitor)
    tree = store._git(staging, "write-tree", monitor=monitor).strip().decode("ascii")
    commit = store._git(staging, "commit-tree", tree, stdin=b"Repo Research snapshot\n",
                        monitor=monitor, extra_env=SYNTHETIC_ENV).strip().decode("ascii")
    store._git(staging, "update-ref", f"refs/snapshots/{commit}", commit, monitor=monitor)
    return commit


def file_signature(info):
    return info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def read_regular(root, parts, limit):
    path = root.joinpath(*parts)
    for relative in (path, *path.parents):
        if relative == root:
            break
        info = relative.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            return None
    expected = path.lstat()
    if not stat.S_ISREG(expected.st_mode) or expected.st_size > limit:
        return None
    with open_regular(root, parts) as file:
        opened = os.fstat(file.fileno())
        if not stat.S_ISREG(opened.st_mode) or opened.st_size > limit:
            return None
        # Windows may return cached metadata for a path. Verify stability on the open handle.
        data = file.read(limit + 1)
        if len(data) != opened.st_size or file_signature(os.fstat(file.fileno())) != file_signature(opened):
            raise SnapshotError("local Anchor file changed during import")
    return data, b"100755" if opened.st_mode & stat.S_IXUSR else b"100644"


@contextmanager
def open_regular(root, parts):
    if os.name == "nt":
        path = root.joinpath(*parts)
        with path.open("rb") as file:
            verify_windows_path(file, path)
            yield file
        return

    folder_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(root, folder_flags)
    try:
        for part in parts[:-1]:
            child = os.open(part, folder_flags, dir_fd=fd)
            os.close(fd)
            fd = child
        leaf = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        with os.fdopen(leaf, "rb") as file:
            yield file
    finally:
        os.close(fd)


def verify_windows_path(file, expected):
    from ctypes import WinDLL, WinError, create_unicode_buffer, get_last_error, wintypes
    from msvcrt import get_osfhandle

    kernel = WinDLL("kernel32", use_last_error=True)
    final_path = kernel.GetFinalPathNameByHandleW
    final_path.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD]
    final_path.restype = wintypes.DWORD
    handle = get_osfhandle(file.fileno())
    size = final_path(handle, None, 0, 0)
    if not size:
        raise WinError(get_last_error())
    buffer = create_unicode_buffer(size)
    if not 0 < final_path(handle, buffer, size, 0) < size:
        raise WinError(get_last_error())
    actual = buffer.value
    if actual.startswith("\\\\?\\UNC\\"):
        actual = "\\\\" + actual[8:]
    else:
        actual = actual.removeprefix("\\\\?\\")
    if os.path.normcase(actual) != os.path.normcase(str(expected)):
        raise SnapshotError("local Anchor file resolved outside its expected path")

