from pydantic import Field

from .contracts import Label, Payload, Repository
from .evaluation import Commit, GoldCase, SourceRange, Truth
from .snapshot_store import SnapshotError


class SourceAnchor(Payload):
    repository: str
    commit: Commit
    path: Label
    first: Label
    last: Label | None = None


class SeedCheckpoint(Payload):
    id: Label
    truth: Truth
    assertions: list[str] = Field(default_factory=list)
    critical: bool = True
    baseline: bool = False
    anchors: list[SourceAnchor]


class GoldSeed(Payload):
    case_id: Label
    checkpoints: list[SeedCheckpoint] = Field(min_length=1)


def calibrate_gold(store, case, seed):
    if seed.case_id != case.case_id:
        raise ValueError("case and source seed IDs differ")
    rubric = set(case.research.rubric)
    allowed = {(repo.repo_identity, repo.ref) for repo in case.research.repositories}
    cache, result = {}, []
    for item in seed.checkpoints:
        if item.id not in rubric:
            raise ValueError(f"source seed checkpoint is outside the case rubric: {item.id}")
        references = []
        for anchor in item.anchors:
            repository = Repository.normalize_identity(anchor.repository)
            key = (repository, anchor.commit)
            if key not in allowed:
                raise ValueError("gold anchor is outside the case Snapshots")
            source_key = (*key, anchor.path)
            if source_key not in cache:
                snapshot = store.import_snapshot(*key)
                entries, _ = store.entries(snapshot)
                if anchor.path not in entries:
                    raise SnapshotError(f"gold source path is not readable: {anchor.path}")
                cache[source_key] = [line.decode("utf-8").strip() for line in store.lines(snapshot, entries[anchor.path])]
            lines = cache[source_key]
            starts = [i for i, line in enumerate(lines, 1) if line == anchor.first.strip()]
            if len(starts) != 1:
                raise ValueError(f"gold start anchor must match exactly once in {anchor.path}")
            first, = starts
            last = first
            if anchor.last is not None:
                ends = [i for i, line in enumerate(lines[first - 1:first + 79], first)
                        if line == anchor.last.strip()]
                if len(ends) != 1:
                    raise ValueError(f"gold end anchor must match exactly once in range in {anchor.path}")
                last, = ends
            references.append(SourceRange(repository=repository, commit=anchor.commit, path=anchor.path,
                                          start_line=first, end_line=last))
        result.append(item.model_dump(exclude={"anchors"}) | {"references": references})
    return GoldCase.model_validate({"case_id": case.case_id, "checkpoints": result})
