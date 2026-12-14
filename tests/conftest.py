import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def data_dir():
    root = Path(__file__).resolve().parents[1] / ".data"
    root.mkdir(exist_ok=True)
    with TemporaryDirectory(dir=root) as directory:
        yield Path(directory)


@pytest.fixture
def client(data_dir):
    from repo_research.app import create_app

    with TestClient(create_app(data_dir)) as session:
        yield session

@pytest.fixture
def remote(data_dir):
    source = data_dir / "source"
    source.mkdir()
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
    env.update(
        GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
        GIT_AUTHOR_DATE="2020-01-01T00:00:00Z", GIT_COMMITTER_DATE="2020-01-01T00:00:00Z",
        TMP=str(data_dir), TEMP=str(data_dir), TMPDIR=str(data_dir),
    )

    def git(*args):
        return subprocess.check_output(
            ["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
             "-c", "core.autocrlf=false", *args],
            cwd=source, env=env, stderr=subprocess.PIPE,
        ).decode().strip()

    git("init", "--initial-branch=main", "--template=", "--object-format=sha1")
    (source / "README.md").write_bytes(b"# Fixture\r\n\r\nhello\r\n\r\nsecond paragraph\r\n")
    (source / "pyproject.toml").write_bytes(b"[project]\n")
    (source / "module.py").write_bytes(
        b"first\r\nsecond\r\nthird\r\n" + b"ctx\r\n" * 22
        + b"X" * 4095 + "界".encode() + b"z" * 100 + b"\r\n" + b"ctx\r\n" * 25
    )
    git("add", ".")
    git("commit", "-m", "fixture")
    commit = git("rev-parse", "HEAD")
    bare = data_dir / "fixture.git"
    git("clone", "--bare", "--template=", ".", str(bare))
    return bare, commit
