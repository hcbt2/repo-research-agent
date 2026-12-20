from collections import Counter
import json
from math import ceil
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, field_validator, model_validator

from .contracts import Label, Money, Payload, PriceBook, Repository


Line = Annotated[int, Field(strict=True, ge=1)]
Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
Commit = Annotated[str, Field(pattern=r"^[0-9a-f]{40}$")]
Truth = Literal["SUPPORTED", "CONTRADICTED", "INSUFFICIENT"]
Variant = Literal["raw_capped", "offload_only", "offload_reset", "incremental", "full_research"]
ABLATIONS = ("raw_capped", "offload_only", "offload_reset")
REVIEWS = ("incremental", "full_research")


class SourceRange(Payload):
    repository: str
    commit: Commit
    path: Annotated[str, Field(min_length=1, max_length=4096)]
    start_line: Line
    end_line: Line

    _identity = field_validator("repository")(Repository.normalize_identity)

    @model_validator(mode="after")
    def valid_location(self):
        if any(part in {"", ".", ".."} for part in self.path.split("/")) or any(
            char in self.path for char in ("\x00", "\\", ":")
        ):
            raise ValueError("reference must use an exact repository-relative path")
        if self.end_line < self.start_line:
            raise ValueError("end_line precedes start_line")
        return self

    def contains(self, other):
        return (
            (self.repository, self.commit, self.path) == (other.repository, other.commit, other.path)
            and self.start_line <= other.start_line <= other.end_line <= self.end_line
        )


class GoldCheckpoint(Payload):
    id: Label
    truth: Truth
    references: list[SourceRange]
    critical: bool = True
    baseline: bool = False
    assertions: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def supported_has_source(self):
        if self.truth == "SUPPORTED" and not self.references:
            raise ValueError("a supported checkpoint requires source ranges")
        return self


def require_unique(ids, field):
    if len(set(ids)) != len(ids):
        raise ValueError(f"duplicate {field}")


class GoldCase(Payload):
    case_id: Label
    checkpoints: list[GoldCheckpoint] = Field(min_length=1)

    @model_validator(mode="after")
    def unique_checkpoints(self):
        require_unique([item.id for item in self.checkpoints], "gold checkpoint ID")
        return self


class ScoredClaim(Payload):
    id: Label
    checkpoint: Label | None = None
    rubric: Label | None = None
    status: Truth
    statement: str = ""
    citations: list[SourceRange] = Field(default_factory=list)


class Conditions(Payload):
    model: Label
    effort: str | None
    runtime_digest: Digest
    prompt_digest: Digest
    rubric_digest: Digest
    tools_digest: Digest
    snapshots_digest: Digest
    price_book: PriceBook
    budget_micro: Money
    token_limit: Annotated[int, Field(strict=True, gt=0)]
    timeout_ms: Annotated[int, Field(strict=True, gt=0)]


class EvaluationAttempt(Payload):
    hit_tokens: Money | None
    miss_tokens: Money | None
    output_tokens: Money | None
    spent_micro: Money | None
    usage_known: bool

    @model_validator(mode="after")
    def require_metered_usage(self):
        if self.usage_known and None in (
            self.hit_tokens, self.miss_tokens, self.output_tokens, self.spent_micro,
        ):
            raise ValueError("known attempts require complete token and cost fields")
        return self


class EvaluationArtifact(Payload):
    case_id: Label
    claims: list[ScoredClaim]
    variant: Variant | None = None
    conditions: Conditions | None = None
    duration_ms: Money | None = None
    attempts: list[EvaluationAttempt] | None = None
    failure: Label | None = None

    @model_validator(mode="after")
    def validate_claims(self):
        require_unique([item.id for item in self.claims], "submitted claim ID")
        return self


class BlindLabel(Payload):
    claim_id: Label
    checkpoint: Label
    status: Truth | None = None


class BlindJudgments(Payload):
    case_id: Label
    labels: list[BlindLabel]


def apply_review(gold, artifact, review):
    if {gold.case_id, artifact.case_id, review.case_id} != {gold.case_id}:
        raise ValueError("review, artifact and gold case IDs differ")
    require_unique([item.claim_id for item in review.labels], "blind-review claim ID")
    checkpoints = {item.id for item in gold.checkpoints}
    remaining = {item.id for item in artifact.claims if item.checkpoint not in checkpoints}
    labels = {item.claim_id: item for item in review.labels}
    if set(labels) - remaining or {item.checkpoint for item in labels.values()} - checkpoints:
        raise ValueError("blind review may only assign unresolved submissions to known checkpoints")
    claims = []
    for claim in artifact.claims:
        label = labels.get(claim.id)
        if label is not None:
            claim = claim.model_copy(update={"checkpoint": label.checkpoint, "status": label.status or claim.status})
        claims.append(claim)
    return artifact.model_copy(update={"claims": claims}).model_dump()


def load_artifact(path):
    document = json.loads(path.read_bytes())
    if isinstance(document, dict) and "artifact" in document:
        document = document["artifact"]
    return EvaluationArtifact.model_validate(document)


def count(passed, total):
    return {"passed": passed, "total": total}


def score(gold, artifact):
    if artifact.case_id != gold.case_id:
        raise ValueError("artifact and gold case IDs differ")
    checkpoints = {item.id: item for item in gold.checkpoints}
    permitted = [reference for item in gold.checkpoints for reference in item.references]
    submitted, supported, stale_releases = set(), set(), set()
    blind = []
    valid_citations = total_citations = semantic_pass = semantic_total = 0
    for claim in artifact.claims:
        citations = {tuple(reference.model_dump().values()): reference for reference in claim.citations}.values()
        total_citations += len(citations)
        valid_citations += sum(any(reference.contains(citation) for reference in permitted) for citation in citations)
        expected = checkpoints.get(claim.checkpoint)
        if expected is None:
            if claim.statement:
                blind.append(claim.model_dump(include={"id", "statement", "citations"}))
            continue
        if claim.status != "INSUFFICIENT":
            submitted.add(expected.id)
        if claim.status == "SUPPORTED":
            semantic_total += 1
            if expected.truth == "SUPPORTED" and any(
                reference.contains(citation) for citation in citations for reference in expected.references
            ):
                semantic_pass += 1
                supported.add(expected.id)
            if expected.baseline and expected.truth == "CONTRADICTED":
                stale_releases.add(expected.id)
    critical = {item.id for item in checkpoints.values() if item.critical and item.truth == "SUPPORTED"}
    stale = {item.id for item in checkpoints.values() if item.baseline and item.truth == "CONTRADICTED"}
    baseline = {item.id for item in checkpoints.values() if item.baseline}
    return {
        "case_id": gold.case_id,
        "metrics": {
            "citation_validity": count(valid_citations, total_citations),
            "semantic_support": count(semantic_pass, semantic_total),
            "critical_coverage": count(len(critical & supported), len(critical)),
            "stale_release": count(len(stale_releases), len(stale)),
            "revalidation_coverage": count(len(baseline & submitted), len(baseline)),
        },
        "blind_review": blind,
    }


def aggregate(gold_dir: Path, paths):
    cases = {}
    for path in paths:
        artifact = load_artifact(path)
        if artifact.variant is None or artifact.conditions is None or artifact.duration_ms is None:
            raise ValueError("paired evaluation requires the variant, locked conditions and elapsed milliseconds")
        if artifact.attempts is None:
            raise ValueError("paired evaluation requires the metering attempt list")
        family = ABLATIONS if artifact.variant in ABLATIONS else REVIEWS
        pairing = cases.setdefault((artifact.case_id, family), {})
        if artifact.variant in pairing:
            raise ValueError("duplicate case and variant")
        pairing[artifact.variant] = artifact
    if not cases:
        raise ValueError("paired evaluation requires at least one case")
    groups, scored_cases = {}, {}
    for (case_id, family), pairing in sorted(cases.items()):
        if set(pairing) != set(family):
            raise ValueError(f"unpaired variants for {case_id}")
        locked = pairing[family[0]].conditions
        if any(item.conditions != locked for item in pairing.values()):
            raise ValueError(f"locked conditions differ for {case_id}")
        if not case_id.isascii() or not all(ch.isalnum() or ch in "_-" for ch in case_id):
            raise ValueError("case IDs for report inputs must be ASCII letters, digits, underscores or hyphens")
        gold = GoldCase.model_validate_json((gold_dir / f"{case_id}.json").read_bytes())
        results = scored_cases.setdefault(case_id, {})
        for variant in family:
            artifact = pairing[variant]
            result = score(gold, artifact)
            results[variant] = result
            groups.setdefault(variant, []).append((artifact, result["metrics"]))
    variants = {variant: summarize(entries) for variant, entries in sorted(groups.items())}
    cost_ratio = None
    if "incremental" in variants:
        incremental = variants["incremental"]["total_micro"]
        full = variants["full_research"]["total_micro"]
        if incremental is not None and full:
            cost_ratio = incremental / full
    return {"variants": variants, "cases": scored_cases, "incremental_to_full_cost_ratio": cost_ratio}


def summarize(entries):
    durations = sorted(artifact.duration_ms for artifact, _ in entries)
    metrics = {
        key: count(sum(row[key]["passed"] for _, row in entries), sum(row[key]["total"] for _, row in entries))
        for key in entries[0][1]
    }
    attempts = [attempt for artifact, _ in entries for attempt in artifact.attempts]
    observed = [attempt for attempt in attempts if attempt.usage_known]
    hit = sum(attempt.hit_tokens for attempt in observed)
    miss = sum(attempt.miss_tokens for attempt in observed)
    priced = sum(attempt.spent_micro or 0 for attempt in attempts)
    failures = Counter(artifact.failure for artifact, _ in entries if artifact.failure is not None)
    return {
        "metrics": metrics, "cases": len(entries), "attempts": len(attempts),
        "unknown_usage_attempts": len(attempts) - len(observed),
        "total_micro": priced if all(attempt.spent_micro is not None for attempt in attempts) else None,
        "recorded_micro": priced,
        "observed_hit_tokens": hit, "observed_miss_tokens": miss,
        "observed_output_tokens": sum(attempt.output_tokens for attempt in observed),
        "observed_cache_hit_rate": hit / (hit + miss) if hit + miss else None,
        "p50_ms": durations[ceil(0.5 * len(durations)) - 1],
        "p95_ms": durations[ceil(0.95 * len(durations)) - 1],
        "failures": dict(sorted(failures.items())),
    }
