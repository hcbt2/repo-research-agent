import csv
from hashlib import file_digest, sha256
import os
from pathlib import Path
import re
import stat
import subprocess
from tempfile import TemporaryDirectory

from pydantic import Field, model_validator

from .evaluation import Commit, require_unique
from .contracts import Payload, Repository
from .run_store import encode
from .snapshot_store import Snapshot


class SourceSnapshot(Payload):
    repository: str
    commit: Commit


class ExportManifest(Payload):
    snapshots: list[SourceSnapshot] = Field(min_length=1, max_length=30)

    @model_validator(mode="after")
    def unique_snapshots(self):
        for item in self.snapshots:
            item.repository = Repository.normalize_identity(item.repository)
        require_unique([(item.repository, item.commit) for item in self.snapshots], "Snapshot")
        return self


def workspace(data_dir, name):
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,99}", name):
        raise ValueError("invalid evaluation workspace name")
    data = data_dir.resolve()
    root = data / "eval-workspaces"
    target = root / name
    manifest = data / "eval-audit" / (name + ".json")
    for path in (root, target, manifest.parent, manifest):
        if path.resolve() != path:
            raise ValueError("evaluation directory must not resolve through a link")
        if path.exists() and is_link(path.lstat()):
            raise ValueError("evaluation path must not be a reparse point")
    return target, manifest


def is_link(info):
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def tree_digest(root):
    if not root.is_dir():
        raise ValueError("evaluation workspace is missing")
    digest = sha256()

    def visit(directory):
        for path in sorted(directory.iterdir(), key=lambda item: item.name):
            info = path.lstat()
            if is_link(info):
                raise ValueError("evaluation tree contains a link or reparse point")
            kind = "directory" if stat.S_ISDIR(info.st_mode) else "file"
            if kind == "file" and not stat.S_ISREG(info.st_mode):
                raise ValueError("evaluation tree contains a non-regular item")
            entry = [path.relative_to(root).as_posix(), kind, stat.S_IMODE(info.st_mode)]
            if kind == "file":
                with path.open("rb") as stream:
                    entry.extend((info.st_size, file_digest(stream, "sha256").hexdigest()))
            digest.update((encode(entry) + "\n").encode("utf-8"))
            if kind == "directory":
                visit(path)

    visit(root)
    return digest.hexdigest()


def windows_acl(path, *, readonly):
    if os.name != "nt":
        raise ValueError("evaluation workspace ACLs require Windows")
    # The current user's explicit permissions avoid depending on localized names.
    identity = subprocess.check_output(["whoami", "/user", "/fo", "csv", "/nh"],
                                       text=True, encoding="ascii", errors="replace")
    sid = next(csv.reader(identity.splitlines()))[-1]
    if not re.fullmatch(r"S-\d+(?:-\d+)+", sid):
        raise ValueError("could not determine the current Windows SID")
    principal = f"*{sid}"
    permission = "(OI)(CI)(RX)" if readonly else "(OI)(CI)(F)"
    # Project folders can carry an explicit OWNER RIGHTS grant. Deny data
    # changes separately so that grant cannot make the export writable.
    restricted = ("/deny", f"{principal}:(OI)(CI)(WD,AD,WEA,WA,DE,DC)")
    restored = ("/remove:d", principal)
    grant = ("/grant:r", f"{principal}:{permission}", "/inheritance:r")
    for action in (grant, restricted) if readonly else (grant, restored):
        process = subprocess.run(["icacls", str(path), *action], capture_output=True, check=False)
        if process.returncode:
            raise OSError("could not change the evaluation workspace ACL")


def export_workspace(snapshots, data_dir, name, manifest):
    if os.name != "nt":
        raise ValueError("evaluation workspace ACLs require Windows")
    target, record = workspace(data_dir, name)
    if target.exists() or record.exists():
        raise ValueError("evaluation workspace already exists")
    target.parent.mkdir(parents=True, exist_ok=True)
    results = []
    with TemporaryDirectory(dir=target.parent) as temporary:
        staged = Path(temporary) / "workspace"
        staged.mkdir()
        for source in manifest.snapshots:
            snapshot = Snapshot.for_commit(source.repository, source.commit)
            if snapshots.status(snapshot) != "READY":
                snapshot = snapshots.import_snapshot(source.repository, source.commit)
            results.append({**snapshot.public(), **snapshots.export(snapshot, staged / snapshot.snapshot_id)})
        staged.rename(target)
    windows_acl(target, readonly=True)
    result = {"workspace": name, "tree_sha256": tree_digest(target), "snapshots": results}
    record.parent.mkdir(exist_ok=True)
    with record.open("x", encoding="utf-8") as output:
        output.write(encode(result))
    return result


def audit_workspace(data_dir, name):
    import json

    target, record = workspace(data_dir, name)
    before = json.loads(record.read_bytes())["tree_sha256"]
    try:
        after = tree_digest(target)
    except ValueError as exc:
        return {"expected_tree_sha256": before, "unchanged": False, "reason": str(exc)}
    return {"expected_tree_sha256": before, "tree_sha256": after, "unchanged": before == after}


def release_workspace(data_dir, name):
    target, _ = workspace(data_dir, name)
    tree_digest(target)  # Reject links before changing inherited rights.
    windows_acl(target, readonly=False)
    return {"workspace": name, "released": True}
