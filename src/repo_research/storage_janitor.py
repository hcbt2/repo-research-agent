from contextlib import contextmanager
import logging
import os
from pathlib import Path
import re
import shutil
import stat
from uuid import uuid4


DEFAULT_MAX_STORAGE_BYTES = 2 * 1024**3
logger = logging.getLogger(__name__)


@contextmanager
def own_storage(directory: Path):
    """Keep startup recovery and janitor work exclusive to one service process."""
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / ".service.lock").open("a+b") as stream:
        stream.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise RuntimeError("Data directory is already in use by another service") from exc
        yield


def local_stat(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        return None
    return info


def directory_children(path, info):
    if info is not None and stat.S_ISDIR(info.st_mode):
        yield from path.iterdir()


def storage_bytes(root):
    total = 0
    pending = [root]
    while pending:
        path = pending.pop()
        info = local_stat(path)
        if info is None:
            continue
        if stat.S_ISREG(info.st_mode):
            total += info.st_size
        else:
            pending.extend(directory_children(path, info))
    return total


def remove_readonly_file(operation, filename, error):
    if os.name == "nt" and operation is os.unlink and isinstance(error, PermissionError):
        info = local_stat(Path(filename))
        if info is not None and stat.S_ISREG(info.st_mode) and (
                info.st_file_attributes & stat.FILE_ATTRIBUTE_READONLY):
            # Git marks pack and index files read-only on Windows.
            os.chmod(filename, stat.S_IWRITE)
            operation(filename)
            return
    raise error


class StorageJanitor:
    def __init__(self, store, snapshots, max_storage_bytes):
        if type(max_storage_bytes) is not int or max_storage_bytes < 0:
            raise ValueError("max_storage_bytes must be a nonnegative integer")
        self.store = store
        self.snapshots = snapshots
        self.root = store.path.parent.resolve()
        self.max_storage_bytes = max_storage_bytes

    def collect(self):
        with self.snapshots.staging_lock, self.store.storage_protection() as (terminal, pinned):
            used = storage_bytes(self.root)
            if used <= self.max_storage_bytes:
                return used
            candidates = []
            for kind in ("snapshots", "artifacts"):
                directory = self.root / kind
                for path in directory_children(directory, local_stat(directory)):
                    info = local_stat(path)
                    if info is None:
                        continue
                    priority = self.priority(kind, path.name, info, terminal, pinned)
                    if priority is not None:
                        # The stores touch directory mtime on access. Directory scans may change atime.
                        candidates.append((priority, info.st_mtime_ns, path, info))
            for priority, _, path, info in sorted(candidates):
                if used <= self.max_storage_bytes:
                    break
                try:
                    if path.resolve(strict=True).parent != path.parent:
                        continue
                    size = storage_bytes(path)
                    if stat.S_ISDIR(info.st_mode):
                        if priority == 2:
                            # Once deletion starts, a partially removed bare repo must never appear READY.
                            path = path.rename(path.with_name(f"tmp-reclaim-{uuid4().hex}"))
                        shutil.rmtree(path, onexc=remove_readonly_file)
                    else:
                        path.unlink()
                    used -= size
                except OSError:
                    logger.exception("Could not reclaim %s", path)
                    used = storage_bytes(self.root)
            return used

    @staticmethod
    def priority(kind, name, info, terminal, pinned):
        directory = stat.S_ISDIR(info.st_mode)
        if kind == "artifacts":
            return 1 if name in terminal and directory else None
        if directory and name.startswith("tmp"):
            return 0
        snapshot_id = name if directory else name.removesuffix(".failed")
        if re.fullmatch(r"[0-9a-f]{64}", snapshot_id) and snapshot_id not in pinned:
            if directory or (name.endswith(".failed") and stat.S_ISREG(info.st_mode)):
                return 2
        return None
