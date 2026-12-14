import pytest
from pydantic import ValidationError

from repo_research.contracts import CheckpointOutput
from repo_research.harness import Harness
from repo_research.model_client import ModelClient
from repo_research.snapshot_store import SnapshotStore
from repo_research.synthesis import VerdictReview
from repo_research.verification import ClaimReview


def test_review_notes_and_open_questions_allow_over_200_chars_and_enforce_upper_bound():
    note_201 = "a" * 201
    assert ClaimReview(status="SUPPORTED", review_notes=note_201).review_notes == note_201
    assert VerdictReview(status="SUPPORTED", review_notes=note_201).review_notes == note_201
    with pytest.raises(ValidationError):
        ClaimReview(status="SUPPORTED", review_notes="a" * 1201)
    with pytest.raises(ValidationError):
        VerdictReview(status="SUPPORTED", review_notes="a" * 1201)

    q_250 = "q" * 250
    out = CheckpointOutput(summary="Summary.", open_questions=[q_250])
    assert out.open_questions == [q_250]
    with pytest.raises(ValidationError):
        CheckpointOutput(summary="Summary.", open_questions=["q" * 401])


def test_input_estimate_avoids_fourfold_inflation():
    sample = {"model": "deepseek-flash", "input": [{"role": "user", "content": "x" * 1000}]}
    est = ModelClient.input_estimate(sample)
    assert 500 <= est <= 600


def test_skim_manifest_slices_extracts_narrow_lines_beyond_64(data_dir):
    import subprocess
    work = data_dir / "manifest-work"
    bare = data_dir / "manifest.git"
    work.mkdir()
    (work / "pyproject.toml").write_text(
        "[build-system]\nrequires = [\"flit_core\"]\nbuild-backend = \"flit_core.buildapi\"\n",
        encoding="utf-8",
    )
    setup_lines = ["# padding\n"] * 95 + ["setup(\n", "    python_requires=\">=3.8\",\n", ")\n"]
    (work / "setup.py").write_text("".join(setup_lines), encoding="utf-8")

    def git(*args):
        subprocess.check_output(
            ["git", "-c", "user.name=T", "-c", "user.email=t@t", *args],
            cwd=work, stderr=subprocess.STDOUT,
        )

    git("init")
    git("add", ".")
    git("commit", "-m", "init")
    commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=work, text=True).strip()
    git("clone", "--bare", "--template=", ".", str(bare))

    snapshots = SnapshotStore(data_dir / "repos", remote_source=lambda _: str(bare))
    snap = snapshots.import_snapshot("example/pkg", commit)
    entries, _ = snapshots.entries(snap)

    harness = object.__new__(Harness)
    harness.snapshots = snapshots

    py_entry = entries["pyproject.toml"]
    py_base = harness.skim_file(snap, py_entry)
    py_narrow = harness.skim_manifest_slices(snap, py_entry, py_base)
    assert any(item["start_line"] == 3 and item["end_line"] == 3 and "flit_core.buildapi" in item["text"]
               for item in py_narrow)

    setup_entry = entries["setup.py"]
    setup_base = harness.skim_file(snap, setup_entry)
    assert setup_base["end_line"] == 64
    setup_narrow = harness.skim_manifest_slices(snap, setup_entry, setup_base)
    assert any(item["start_line"] == 97 and item["end_line"] == 97 and "python_requires" in item["text"]
               for item in setup_narrow)
