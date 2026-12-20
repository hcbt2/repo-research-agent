from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha1, sha256
import json
import ntpath
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
from tempfile import TemporaryDirectory
from threading import Lock
from time import monotonic, sleep
from typing import Callable

from .contracts import Repository
from .git_process import run_git

RemoteSource = Callable[[str], str]
MAX_BLOB_BYTES = 2 * 1024 * 1024
MAX_TREE_BYTES = 8 * 1024 * 1024
EXCLUDED_REASONS = (
    "invalid_path_encoding", "non_regular", "symlink", "submodule",
    "binary", "unsupported_encoding", "oversized_blob",
)
EVIDENCE_IDENTITY_FIELDS = (
    "snapshot_id", "repo_identity", "commit_sha", "path", "blob_oid",
    "start_line", "end_line", "byte_start", "byte_end", "sha256",
)
MANIFESTS = {
    "cargo.toml", "cargo.lock", "cmakelists.txt", "composer.json", "gemfile", "go.mod",
    "go.sum", "gradle.lockfile", "build.gradle", "build.gradle.kts", "makefile", "package.json",
    "package-lock.json", "pnpm-lock.yaml", "poetry.lock", "pom.xml", "pyproject.toml",
    "requirements.txt", "setup.cfg", "setup.py", "uv.lock", "yarn.lock",
}
ENTRY_STEMS = {"main", "app", "index", "lib", "__main__", "__init__", "mod"}
SOURCE_SUFFIXES = {
    ".py", ".go", ".rs", ".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts",
    ".c", ".cc", ".cpp", ".cs", ".java", ".kt", ".rb", ".php", ".swift", ".ex", ".exs",
}
NON_PRODUCTION_DIRECTORIES = {
    "test", "tests", "__tests__", "testdata", "fixture", "fixtures", "example", "examples",
    "docs", "samples", "vendor", "node_modules", "third_party",
}


def evidence_matches(stored, actual):
    return all(stored[key] == actual[key] for key in EVIDENCE_IDENTITY_FIELDS)


def is_authoritative_path(path):
    path = PurePosixPath(path.lower())
    if NON_PRODUCTION_DIRECTORIES.intersection(path.parts[:-1]):
        return False
    return path.name in MANIFESTS or (path.stem in ENTRY_STEMS and path.suffix in SOURCE_SUFFIXES)


class SnapshotError(Exception):
    pass


@dataclass(frozen=True)
class SnapshotLimits:
    timeout_seconds: float = 120.0
    max_bare_repo_bytes: int = 512 * 1024 * 1024
    max_objects: int = 250_000
    max_unpacked_bytes: int = 1024 * 1024 * 1024
    max_blob_bytes: int = MAX_BLOB_BYTES
    max_line_bytes: int = 4096


def github_remote(identity: str) -> str:
    return f"https://github.com/{identity}.git"


@dataclass(frozen=True)
class Entry:
    path: str
    oid: str
    mode: str
    skipped_reason: str | None = None


@dataclass(frozen=True)
class Snapshot:
    snapshot_id: str
    repo_identity: str
    commit_sha: str

    @classmethod
    def for_commit(cls, identity, commit):
        key = sha256(f"{identity}@{commit}".encode()).hexdigest()
        return cls(key, identity, commit)

    def public(self):
        return vars(self).copy()


class SnapshotStore:
    def __init__(self, directory: Path, remote_source: RemoteSource | None = None, *,
                 limits: SnapshotLimits = SnapshotLimits()):
        self.directory = directory.resolve() / "snapshots"
        self.directory.mkdir(parents=True, exist_ok=True)
        self.remote_source = remote_source or github_remote
        self.protocol = "file" if remote_source is not None else "https"
        self.limits = limits
        self.staging_lock = Lock()
        git_environment = {"PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "LANG", "LC_ALL"}
        self.env = {key: value for key, value in os.environ.items() if key.upper() in git_environment}
        self.env.update(
            GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
            GIT_TERMINAL_PROMPT="0", GIT_CEILING_DIRECTORIES=str(self.directory.parent),
            TMP=str(self.directory), TEMP=str(self.directory), TMPDIR=str(self.directory),
        )

    def _git(self, directory, *args, stdin=b"", online=False, local=False, monitor=None, consume=None,
             git_dir=".", extra_env=None):
        deadline = monotonic() + self.limits.timeout_seconds

        def check_limits():
            if monotonic() >= deadline:
                raise SnapshotError("snapshot timeout")
            if monitor is not None:
                monitor()

        def capture(pipe):
            raw = pipe.read(MAX_TREE_BYTES + 1)
            if len(raw) > MAX_TREE_BYTES:
                raise SnapshotError("Git output exceeds the size limit")
            return raw

        command = ["git", "--no-lazy-fetch", "--no-replace-objects",
                   "-c", "core.hooksPath=" + os.devnull, "-c", "gc.auto=0",
                   "-c", "maintenance.auto=false", "-c", "http.followRedirects=false",
                   "-c", "fetch.fsckObjects=true", "-c", "transfer.fsckObjects=true"]
        if args[0] != "ls-remote":
            command.append(f"--git-dir={git_dir}")
        protocol = "file" if local else self.protocol if online else ""
        env = self.env | {"GIT_ALLOW_PROTOCOL": protocol} | (extra_env or {})
        if monitor is not None:
            env.update(TMP=str(directory), TEMP=str(directory), TMPDIR=str(directory))
        try:
            return run_git([*command, *args], directory, env, stdin, consume or capture, check_limits)
        except (subprocess.SubprocessError, OSError) as exc:
            raise SnapshotError(f"Git {args[0]} failed") from exc

    def _path(self, snapshot):
        key = sha256(f"{snapshot.repo_identity}@{snapshot.commit_sha}".encode()).hexdigest()
        if snapshot.snapshot_id != key:
            raise SnapshotError("invalid snapshot ID")
        return self.directory / snapshot.snapshot_id

    def status(self, snapshot):
        destination = self._path(snapshot)
        if destination.is_dir():
            return "READY"
        if destination.with_suffix(".failed").is_file():
            return "FAILED"
        return None

    def _ready_path(self, snapshot):
        if self.status(snapshot) != "READY":
            raise SnapshotError("snapshot is not READY")
        directory = self._path(snapshot)
        self._check_ref(directory, snapshot)
        # Directory access time is disabled on some filesystems, including common Windows setups.
        try:
            os.utime(directory)
        except OSError:
            pass
        return directory

    def resolve_ref(self, identity, ref):
        try:
            identity = Repository.normalize_identity(identity)
            ref = Repository.validate_ref(ref)
        except ValueError as exc:
            raise SnapshotError(str(exc)) from exc
        if re.fullmatch(r"[0-9a-f]{40}", ref):
            return ref
        branch = f"refs/heads/{ref}".encode()
        remote_refs = self._git(self.directory, "ls-remote", "--exit-code", "--refs",
                                "--", self.remote_source(identity), branch.decode(), online=True)
        matches = [line.split(b"\t", 1)[0] for line in remote_refs.splitlines()
                   if line.endswith(b"\t" + branch)]
        if len(matches) != 1 or not re.fullmatch(rb"[0-9a-f]{40}", matches[0]):
            raise SnapshotError("branch did not resolve to a full commit SHA")
        return matches[0].decode("ascii")

    def import_snapshot(self, identity, commit):
        try:
            identity = Repository.normalize_identity(identity)
        except ValueError as exc:
            raise SnapshotError(str(exc)) from exc
        if not isinstance(commit, str) or not re.fullmatch(r"[0-9a-fA-F]{40}", commit):
            raise SnapshotError("expected full commit SHA")
        commit = commit.lower()

        snapshot = Snapshot.for_commit(identity, commit)
        destination = self._path(snapshot)
        if self.status(snapshot) != "READY":
            try:
                self._import(snapshot)
            except (OSError, SnapshotError) as exc:
                if self.status(snapshot) != "READY":
                    destination.with_suffix(".failed").touch()
                if isinstance(exc, OSError):
                    raise SnapshotError("snapshot staging failed") from exc
                raise
        self._ready_path(snapshot)
        return snapshot

    def changed_paths(self, old, new):
        before = self._ready_path(old)
        after = self._ready_path(new)
        raw = self._git(before, "diff", "--name-only", "-z", "--no-renames", "--no-ext-diff",
                        "--no-textconv", old.commit_sha, new.commit_sha, "--",
                        extra_env={"GIT_ALTERNATE_OBJECT_DIRECTORIES": str(after / "objects")})
        try:
            return sorted(path.decode("utf-8") for path in raw.split(b"\0") if path)
        except UnicodeDecodeError as exc:
            raise SnapshotError("changed path is not valid UTF-8") from exc

    def _import(self, snapshot):
        with self.staging() as (staging, monitor):
            self.fetch_commit(staging, self.remote_source(snapshot.repo_identity), snapshot.commit_sha, monitor)
            self.publish(staging, snapshot, monitor)

    @contextmanager
    def staging(self):
        deadline = monotonic() + self.limits.timeout_seconds
        try:
            with self.staging_lock, TemporaryDirectory(dir=self.directory) as temporary:
                staging = Path(temporary) / "repo.git"
                staging.mkdir()

                def monitor():
                    if monotonic() >= deadline:
                        raise SnapshotError("snapshot timeout")
                    size = 0
                    for root, _, files in os.walk(staging):
                        for name in files:
                            try:
                                size += (Path(root) / name).stat().st_size
                            except FileNotFoundError:
                                continue
                            if size > self.limits.max_bare_repo_bytes:
                                raise SnapshotError("snapshot exceeds bare_repo_bytes quota")

                self._git(staging, "init", "--bare", "--template=", "--object-format=sha1", monitor=monitor)
                yield staging, monitor
        except OSError as exc:
            raise SnapshotError("snapshot staging failed") from exc

    def fetch_commit(self, staging, source, commit, monitor, *, local=False):
        self._git(staging, "fetch", "--no-tags", "--depth=1", "--no-write-fetch-head",
                  "--no-recurse-submodules", "--no-auto-maintenance", "--no-filter",
                  "--", source, f"{commit}:refs/snapshots/{commit}",
                  online=not local, local=local, monitor=monitor)

    def publish(self, staging, snapshot, monitor):
        self._git(staging, "cat-file", "--batch-all-objects", "--batch-check=%(objectsize)",
                  "--unordered", monitor=monitor, consume=self._check_objects)
        self._check_ref(staging, snapshot, monitor=monitor)
        self._git(staging, "fsck", "--connectivity-only", "--no-reflogs", "--no-dangling",
                  monitor=monitor)
        tree, _ = self._tree(staging, snapshot, monitor)
        reasons = self._classify(staging, tree, monitor)
        (staging / "snapshot-coverage.json").write_text(
            json.dumps({"max_blob_bytes": self.limits.max_blob_bytes, "reasons": reasons}),
            encoding="utf-8",
        )
        destination = self._path(snapshot)
        for delay in (0.05, 0.15, 0.4, None):
            monitor()
            try:
                staging.rename(destination)
                break
            except OSError as exc:
                if destination.is_dir():
                    break
                if delay is None or getattr(exc, "winerror", None) not in {5, 32, 33}:
                    raise
                # Windows can briefly deny renaming a verified staging tree.
                sleep(delay)

    def _check_objects(self, pipe):
        size = 0
        for count, line in enumerate(pipe, 1):
            size += int(line)
            if count > self.limits.max_objects:
                raise SnapshotError("snapshot exceeds objects quota")
            if size > self.limits.max_unpacked_bytes:
                raise SnapshotError("snapshot exceeds unpacked_bytes quota")

    def _check_ref(self, directory, snapshot, monitor=None):
        if not re.fullmatch(r"[0-9a-f]{40}", snapshot.commit_sha):
            raise SnapshotError("invalid snapshot commit")
        ref = f"refs/snapshots/{snapshot.commit_sha}"
        actual = self._git(directory, "rev-parse", "--verify", f"{ref}^{{commit}}", monitor=monitor).strip()
        if actual != snapshot.commit_sha.encode():
            raise SnapshotError("snapshot commit does not match its locked ref")

    def _tree(self, directory, snapshot, monitor=None):
        raw = self._git(directory, "ls-tree", "-r", "-z", "--full-tree", snapshot.commit_sha, monitor=monitor)
        entries = {}
        invalid_paths = []
        for item in raw.split(b"\0"):
            if not item:
                continue
            header, name = item.split(b"\t", 1)
            mode, kind, oid = header.decode("ascii").split()
            reason = None
            if mode not in {"100644", "100755"} or kind != "blob":
                reason = {"120000": "symlink", "160000": "submodule"}.get(mode, "non_regular")
            try:
                path = name.decode("utf-8")
            except UnicodeDecodeError:
                invalid_paths.append(name)
                continue
            entries[path] = Entry(path, oid, mode, reason)
        return entries, invalid_paths

    def _blob_sizes(self, directory, oids, monitor=None):
        def consume(pipe):
            sizes = {}
            for oid in oids:
                metadata = pipe.readline(128).split()
                if (len(metadata) != 3 or metadata[:2] != [oid.encode("ascii"), b"blob"]
                        or not metadata[2].isdigit()):
                    raise SnapshotError("blob is unavailable")
                sizes[oid] = int(metadata[2])
            return sizes

        query = "".join(f"{oid}\n" for oid in oids).encode("ascii")
        return self._git(directory, "cat-file", "--batch-check", stdin=query, consume=consume, monitor=monitor)

    def _blobs(self, directory, sizes, consume_blob, monitor=None):
        def consume(pipe):
            return {oid: consume_blob(self._read_blob(pipe, oid, size)) for oid, size in sizes.items()}

        if not sizes:
            return {}
        query = "".join(f"{oid}\n" for oid in sizes).encode("ascii")
        return self._git(directory, "cat-file", "--batch", stdin=query, consume=consume, monitor=monitor)

    @staticmethod
    def _read_blob(pipe, oid, size):
        header = f"{oid} blob {size}".encode("ascii")
        if pipe.readline(128) != header + b"\n":
            raise SnapshotError("blob is unavailable")
        data = pipe.read(size)
        digest = sha1(f"blob {size}\0".encode("ascii"), usedforsecurity=False)
        digest.update(data)
        if len(data) != size or pipe.read(1) != b"\n" or digest.hexdigest() != oid:
            raise SnapshotError("blob is corrupt")
        return data

    @staticmethod
    def _blob_reason(data):
        if b"\0" in data:
            return "binary"
        try:
            data.decode("utf-8")
        except UnicodeDecodeError:
            return "unsupported_encoding"
        return None

    def _classify(self, directory, tree, monitor=None):
        oids = dict.fromkeys(entry.oid for entry in tree.values() if entry.skipped_reason is None)
        sizes = self._blob_sizes(directory, oids, monitor)
        eligible = {oid: size for oid, size in sizes.items() if size <= self.limits.max_blob_bytes}
        reasons = self._blobs(directory, eligible, self._blob_reason, monitor)
        reasons.update({oid: "oversized_blob" for oid in sizes.keys() - eligible.keys()})
        return {oid: reason for oid, reason in reasons.items() if reason is not None}

    def _catalog(self, directory, snapshot):
        tree, invalid_paths = self._tree(directory, snapshot)
        manifest = directory / "snapshot-coverage.json"
        try:
            coverage = json.loads(manifest.read_text(encoding="utf-8")) if manifest.is_file() else {}
        except (OSError, ValueError) as exc:
            raise SnapshotError("snapshot coverage is unavailable") from exc
        reasons = (coverage["reasons"] if coverage.get("max_blob_bytes") == self.limits.max_blob_bytes
                   else self._classify(directory, tree))
        skipped = {path: entry.skipped_reason or reasons.get(entry.oid) for path, entry in tree.items()
                   if entry.skipped_reason or entry.oid in reasons}
        excluded = dict.fromkeys(EXCLUDED_REASONS, 0)
        excluded["invalid_path_encoding"] = len(invalid_paths)
        for reason in skipped.values():
            excluded[reason] += 1
        return {path: entry for path, entry in tree.items() if path not in skipped}, skipped, excluded

    def entries(self, snapshot):
        entries, _, excluded = self._catalog(self._ready_path(snapshot), snapshot)
        return entries, excluded

    def export(self, snapshot, destination):
        """Materialize eligible blobs in a new directory, without checkout or filters."""
        repository = self._ready_path(snapshot)
        entries, excluded = self.entries(snapshot)
        paths, by_oid = {}, {}
        for name, entry in entries.items():
            parts = name.split("/")
            if any(part in {"", ".", ".."} or part.casefold() == ".git"
                   or "\\" in part or ":" in part or ntpath.isreserved(part)
                   for part in parts):
                raise SnapshotError("snapshot has paths that cannot be safely exported on Windows")
            for length in range(1, len(parts) + 1):
                prefix = "/".join(parts[:length])
                if paths.setdefault(prefix.casefold(), prefix) != prefix:
                    raise SnapshotError("snapshot paths collide on a case-insensitive filesystem")
            by_oid.setdefault(entry.oid, []).append(entry)
        sizes = self._blob_sizes(repository, list(by_oid))
        if sum(sizes[oid] * len(items) for oid, items in by_oid.items()) > self.limits.max_unpacked_bytes:
            raise SnapshotError("snapshot export exceeds the unpacked byte quota")
        destination.mkdir()
        if not sizes:
            return {"file_count": 0, "excluded": excluded}

        def write_files(pipe):
            for oid, size in sizes.items():
                blob = self._read_blob(pipe, oid, size)
                for entry in by_oid[oid]:
                    path = destination.joinpath(*entry.path.split("/"))
                    path.parent.mkdir(parents=True, exist_ok=True)
                    with path.open("xb") as target:
                        target.write(blob)
                    if entry.mode == "100755":
                        path.chmod(0o755)

        query = "".join(f"{oid}\n" for oid in sizes).encode("ascii")
        self._git(repository, "cat-file", "--batch", stdin=query, consume=write_files)
        return {"file_count": len(entries), "excluded": excluded}

    def search(self, snapshot, query, path_prefix="", *, reserve_bytes=None):
        directory = self._ready_path(snapshot)
        tree, invalid_paths = self._tree(directory, snapshot)
        prefix = path_prefix.encode("utf-8")
        needle = query.encode("utf-8")
        excluded = dict.fromkeys(EXCLUDED_REASONS, 0)
        excluded["invalid_path_encoding"] = sum(path.startswith(prefix) for path in invalid_paths)
        candidates = []
        for path, entry in sorted(tree.items()):
            if not path.startswith(path_prefix):
                continue
            if entry.skipped_reason:
                excluded[entry.skipped_reason] += 1
            else:
                candidates.append(entry)
        sizes = self._blob_sizes(directory, list(dict.fromkeys(entry.oid for entry in candidates)))
        eligible = {oid: size for oid, size in sizes.items() if size <= self.limits.max_blob_bytes}
        if reserve_bytes is not None:
            reserve_bytes(sum(eligible.values()))

        def scan(blob):
            reason = self._blob_reason(blob)
            if reason:
                return reason, None
            offset = blob.find(needle)
            return None, (blob.count(b"\n", 0, offset) + 1, offset) if offset >= 0 else None

        scanned = self._blobs(directory, eligible, scan)
        hits = []
        scanned_files = 0
        for entry in candidates:
            reason, match = scanned.get(entry.oid, ("oversized_blob", None))
            if reason:
                excluded[reason] += 1
                continue
            scanned_files += 1
            if match:
                line, offset = match
                hits.append({"path": entry.path, "blob_oid": entry.oid, "line": line, "byte_offset": offset})
        return {
            "hits": hits, "excluded_summary": excluded,
            "coverage": {"path_prefix": path_prefix, "scanned_files": scanned_files,
                         "scanned_blobs": sum(reason is None for reason, _ in scanned.values())},
        }

    def _lines(self, directory, entry, reserve_bytes=None):
        sizes = self._blob_sizes(directory, [entry.oid])
        if sizes[entry.oid] > self.limits.max_blob_bytes:
            raise SnapshotError("oversized_blob")
        if reserve_bytes is not None:
            reserve_bytes(sizes[entry.oid])
        data = self._blobs(directory, sizes, lambda blob: blob)[entry.oid]
        reason = self._blob_reason(data)
        if reason:
            raise SnapshotError(reason)
        return self._split_lines(data)

    @staticmethod
    def _split_lines(data):
        parts = data.split(b"\n")
        return [line + b"\n" for line in parts[:-1]] + ([parts[-1]] if parts[-1] else [])

    def read_batch(self, snapshot, entries, reserve_bytes):
        """Read unique blobs once, before minting evidence in caller order."""
        directory = self._ready_path(snapshot)
        tree, _ = self._tree(directory, snapshot)
        for entry in entries:
            actual = tree.get(entry.path)
            if not actual or actual.oid != entry.oid or actual.skipped_reason:
                raise SnapshotError("path or blob is unavailable")
        sizes = self._blob_sizes(directory, dict.fromkeys(e.oid for e in entries))
        if any(size > self.limits.max_blob_bytes for size in sizes.values()):
            raise SnapshotError("oversized_blob")
        reserve_bytes(sum(sizes.values()))

        def decode(data):
            reason = self._blob_reason(data)
            if reason:
                return SnapshotError(reason)
            return self._split_lines(data)

        return self._blobs(directory, sizes, decode)

    def lines(self, snapshot, entry, *, reserve_bytes=None):
        directory = self._ready_path(snapshot)
        tree, _ = self._tree(directory, snapshot)
        actual = tree.get(entry.path)
        if actual is None or actual.oid != entry.oid:
            raise SnapshotError("path or blob is unavailable")
        if actual.skipped_reason:
            raise SnapshotError(actual.skipped_reason)
        return self._lines(directory, actual, reserve_bytes)

    def read(self, snapshot, path, start, end):
        directory = self._ready_path(snapshot)
        entries, skipped, excluded = self._catalog(directory, snapshot)
        entry = entries.get(path)
        if entry is None:
            return {"path": path, "skipped_reason": skipped.get(path, "path_not_found"),
                    "excluded_summary": excluded, "eligible_files": len(entries)}
        return {**self.slice(snapshot, entry, self._lines(directory, entry), start, end),
                "excluded_summary": excluded, "eligible_files": len(entries)}

    def _evidence_slice(self, evidence, reserve_bytes=None):
        snapshot = Snapshot(evidence["snapshot_id"], evidence["repo_identity"], evidence["commit_sha"])
        entry = Entry(evidence["path"], evidence["blob_oid"], "")
        lines = self.lines(snapshot, entry, reserve_bytes=reserve_bytes)
        start, end = evidence["start_line"], evidence["end_line"]
        actual = self.slice(snapshot, entry, lines, start, end)
        if not evidence_matches(evidence, actual):
            raise SnapshotError("evidence bytes do not match the snapshot")
        return actual, lines

    def reread_evidence(self, evidence, *, include_original=False, reserve_bytes=None):
        actual, lines = self._evidence_slice(evidence, reserve_bytes)
        if include_original and actual["truncated"]:
            start, end = actual["start_line"], actual["end_line"]
            actual["original_text"] = b"".join(lines[start - 1:end]).decode("utf-8")
        audit = {key: evidence[key] for key in ("inherited_from_evidence_id",) if key in evidence}
        return {**actual, **audit, "evidence_id": evidence["evidence_id"], "run_id": evidence["run_id"]}

    def evidence_context(self, evidence, before, after):
        actual, lines = self._evidence_slice(evidence)
        start, end = actual["start_line"], actual["end_line"]
        return {
            **actual,
            "evidence_id": evidence["evidence_id"],
            "repo_at_sha": f"{actual['repo_identity']}@{actual['commit_sha']}",
            "highlight": [start, end],
            "target": self.display_lines(lines, start, end),
            "before": self.display_lines(lines, max(1, start - before), start - 1),
            "after": self.display_lines(lines, end + 1, min(len(lines), end + after)),
        }

    def display_lines(self, lines, start, end):
        limit = self.limits.max_line_bytes
        return [
            {"line": number, "text": line[:limit].decode("utf-8", errors="ignore"),
             "truncated": len(line) > limit}
            for number, line in enumerate(lines[start - 1:end], start)
        ]

    def slice(self, snapshot, entry, lines, start, end):
        if self.status(snapshot) != "READY":
            raise SnapshotError("snapshot is not READY")
        if not 1 <= start <= end <= len(lines):
            raise SnapshotError("line interval outside blob")
        selected = lines[start - 1:end]
        raw = b"".join(selected)
        limit = self.limits.max_line_bytes
        truncated = [number for number, line in enumerate(selected, start) if len(line) > limit]
        text = ("".join(line[:limit].decode("utf-8", errors="ignore") for line in selected)
                if truncated else raw.decode("utf-8", errors="ignore"))
        return {
            **snapshot.public(), "path": entry.path, "blob_oid": entry.oid,
            "start_line": start, "end_line": end,
            "byte_start": sum(map(len, lines[:start - 1])),
            "byte_end": sum(map(len, lines[:end])),
            "sha256": sha256(raw).hexdigest(), "text": text,
            "truncated": bool(truncated), "truncated_lines": truncated,
        }
