import asyncio
from collections import defaultdict
from typing import Annotated, Literal

from pydantic import Field

from .context_governance import utf8_prefix
from . import tracing, fact_extractors, planning
from .contracts import Label, Payload, REPOSITORY_DATA_POLICY
from .model_client import BudgetExhausted, ModelError
from .run_store import is_complete_zero_hit
from .scheduler import Scheduler
from .snapshot_store import SnapshotError, is_authoritative_path


REVIEW_SOURCE_BYTES = 16_384
REVIEW_ITEM_BYTES = 12_288
REVIEW_PEER_BYTES = 8_192


def review_evidence(items, *, total_bytes=REVIEW_SOURCE_BYTES, item_bytes=REVIEW_ITEM_BYTES):
    if not items:
        return []
    quota = min(item_bytes, max(512, total_bytes // len(items)))
    bounded = []
    for item in items:
        fields = ("text", "original_text") if "original_text" in item else ("text",)
        field_quota = max(256, quota // len(fields))
        projected = dict(item)
        clipped = False
        for field in fields:
            raw = projected[field].encode("utf-8")
            if len(raw) > field_quota:
                projected[field] = utf8_prefix(raw, field_quota)
                clipped = True
        if clipped:
            projected["review_truncated"] = True
        bounded.append(projected)
    return bounded


def review_searches(searches):
    return [{**item, "hits": item["hits"][:20], "hits_truncated": True}
            if len(item.get("hits", ())) > 20 else item for item in searches]


class ClaimReview(Payload):
    status: Literal["SUPPORTED", "CONTRADICTED", "INSUFFICIENT"]
    evidence_ids: list[Label] = Field(default_factory=list)
    met_criteria: list[Annotated[int, Field(strict=True, ge=1)]] = Field(default_factory=list)
    review_notes: Annotated[str, Field(min_length=1, max_length=1200)]
    constraint_status: Literal["MET", "UNMET", "UNKNOWN"] = "UNKNOWN"


def hard_rubrics(plan):
    legacy = plan["hard_constraints"]
    return {
        item["id"]: item.get("description") or item["id"]
        for item in plan.get("structured_rubric", []) if item["kind"] == "HARD_CONSTRAINT"
    } | ({label: label for label in legacy if label in plan["rubric"]} if isinstance(legacy, list) else {})


def mechanical_check(store, snapshots, result_by_id, claim, evidence, checked):
    scoped = []
    reference = result_by_id.get(claim["snapshot_id"])
    if reference is None:
        return None
    for evidence_id in claim["evidence_ids"]:
        item = evidence.get(evidence_id)
        if (not isinstance(item, dict) or item.get("evidence_id") != evidence_id
                or item.get("run_id") != claim["run_id"]):
            return None
        if any(item.get(key) != reference[key] for key in ("snapshot_id", "repo_identity", "commit_sha")):
            return None
        if evidence_id not in checked:
            try:
                checked[evidence_id] = snapshots.reread_evidence(item, include_original=True)
            except (SnapshotError, KeyError, TypeError):
                checked[evidence_id] = None
        if checked[evidence_id] is None:
            return None
        scoped.append(checked[evidence_id])
    if not scoped:
        return None
    try:
        searches = store.claim_searches(claim["run_id"], claim["snapshot_id"], claim.get("search_ids", []))
    except ValueError:
        return None
    if any(not isinstance(search, dict) or search.get("search_id") != key
           or search.get("run_id") != claim["run_id"] or search.get("snapshot_id") != claim["snapshot_id"]
           for key, search in zip(claim.get("search_ids", []), searches, strict=True)):
        return None
    if claim["scope"] == "NEGATIVE" and not (
        any(is_authoritative_path(item["path"]) for item in scoped)
        and any(is_complete_zero_hit(search) for search in searches)
    ):
        return None
    return scoped, searches


async def review_claim(model, claim, proof, peers, requirement, *, original=None, plan=None):
    fields = ("claim_id", "rubric", "statement", "scope")
    source, searches = proof
    peer_slice = peers[:8]
    peer_count = sum(len(evidence) for _, (evidence, _) in peer_slice)
    peer_item_bytes = min(4096, max(512, REVIEW_PEER_BYTES // max(1, peer_count)))
    try:
        review = await model.structured(
            claim["run_id"], "VERIFY",
            f"Independently assess one claim using only the supplied original source and search coverage. "
            f"{REPOSITORY_DATA_POLICY} Distinguish production behavior from examples and unconnected code. "
            "Read original_text where present. Peer statements are leads for contradictions and require source "
            "support. A revision must address the same issue as the original claim. Its assertion may be "
            "narrower, within the limits of the supplied evidence. Independently evaluate it on its merits. "
            "Only support a negative claim within the precise scope established by both types of proof. "
            "If a locked constraint is supplied, return MET or UNMET only if the verified claim and "
            "source establish compliance or violation, otherwise return UNKNOWN. "
            "Return evidence_ids supporting or refuting the claim. Check all links and conditions. "
            "Return met_criteria as 1-based indices of objective.completion_criteria proven in full "
            "by this claim and its cited source. Omit partial matches. "
            "Keep review_notes concise (1-3 sentences, under 1200 characters).",
            {"hard_constraint": requirement, "goal": (plan or {}).get("goal"),
             "prerequisite_evidence_ids": claim.get("prerequisite_evidence_ids", []),
             "objective": next((t for t in (plan or {}).get("tasks", [])
                                if t["task_id"] == claim.get("task_id")), None), "repository_data": {
                "claim": {key: claim[key] for key in fields},
                "evidence": review_evidence(source),
                "searches": review_searches(searches[:10]),
                **({"repair_of": {k: v for k, v in original.items() if k != "review_trace"}} if original else {}),
                "peers": [{"claim": {key: peer[key] for key in fields},
                           "evidence": review_evidence(
                               evidence, total_bytes=peer_item_bytes * max(1, len(evidence)),
                               item_bytes=peer_item_bytes,
                           )}
                          for peer, (evidence, _) in peer_slice],
            }},
            "claim_review", ClaimReview,
        )
        claim["review_trace"] = tracing.correlation(claim["run_id"])
        if (review.met_criteria and not review.evidence_ids):
            return None, "Criteria require explicit evidence."
        if (set(review.evidence_ids) - set(claim["evidence_ids"])
                or (review.status == "SUPPORTED" and "evidence_ids" in review.model_fields_set
                    and set(review.evidence_ids) != set(claim["evidence_ids"]))
                or any(i.get("review_truncated") for i in review_evidence(source))):
            return None, "Invalid evidence scope or truncated source."
        return review, review.review_notes
    except ModelError as exc:
        return None, str(exc)


async def verify(store, snapshots, model, plan, results, claims, evidence, repair):
    result_by_id = {item["snapshot_id"]: item for item in results}
    requirements = hard_rubrics(plan)
    tasks = {t["task_id"]: t for t in plan.get("tasks", [])}
    checked = {}
    proofs = {}
    groups = defaultdict(list)
    for claim in claims:
        claim.setdefault("repair_count", 0)
        claim.pop("review_trace", None)
        claim.pop("constraint_status", None)
        claim.pop("fact", None)
        claim.pop("met_criteria", None)
        claim["status"] = "INSUFFICIENT"
        proof = await asyncio.to_thread(
            mechanical_check, store, snapshots, result_by_id, claim, evidence, checked,
        )
        if proof is None:
            claim.pop("verification", None)
            claim.update(status="INSUFFICIENT", review_notes="Mechanical evidence verification failed.")
            continue
        proofs[claim["claim_id"]] = proof
        groups[claim["snapshot_id"], claim["rubric"]].append((claim.copy(), proof))
    async def check_one(claim):
        proof = proofs.get(claim["claim_id"])
        if proof is None:
            return
        peers = [(peer, peer_proof) for peer, peer_proof in groups[claim["snapshot_id"], claim["rubric"]]
                 if peer["claim_id"] != claim["claim_id"] and peer["statement"] != claim["statement"]]
        requirement = requirements.get(claim["rubric"])
        direct = None
        if len(proof[0]) == 1 and claim["scope"] in {"LOCAL", "GLOBAL"}:
            direct = await asyncio.to_thread(fact_extractors.check, snapshots, proof[0][0], claim["statement"])
        task = tasks.get(claim.get("task_id"), {})
        forced = planning.custom_criteria(task) or task.get("depends_on") or requirement or peers or claim["rubric"] in plan.get("semantic_review_rubrics", [])
        expected = fact_extractors.receipt(claim, proof[0], plan, "semantic")
        if direct is False or (direct is True and not forced):
            claim.update(status="SUPPORTED" if direct else "CONTRADICTED",
                         review_notes="FIELD_MATCH" if direct else "FIELD_MISMATCH",
                         verification={**expected, "method": "declaration"})
        elif (not forced and claim.get("inherited_from_claim_id") and claim["scope"] == "LOCAL"
              and not proof[1] and claim.get("verification") == expected):
            claim.update(status="SUPPORTED", review_notes="Matching local verification receipt.")
        else:
            review, notes = await review_claim(model, claim, proof, peers, requirement, plan=plan)
            apply_review(claim, requirement, review, notes)
            if (review and review.status != "SUPPORTED" and claim["repair_count"] == 0
                    and store.control(claim["run_id"]) != "stop"
                    and claim.get("task_id", claim["claim_id"]) not in attempted
                    and not store.supplemented(claim["run_id"], claim.get("task_id"))):
                attempted.add(claim.get("task_id", claim["claim_id"]))
                await repair_claim(store, snapshots, model, plan, result_by_id, claim, proof, peers,
                                   requirement, checked, repair)
            claim["verification"] = fact_extractors.receipt(
                claim, [checked[k] for k in claim["evidence_ids"] if checked.get(k)], plan, "semantic")
        claim.setdefault("review_trace", {})["method"] = claim["verification"]["method"]

    if claims:
        run_id = claims[0]["run_id"]
        scheduler = Scheduler(store, run_id, "VERIFY", store.scheduling(run_id).max_concurrency)
        batches = defaultdict(list)
        for claim in claims:
            batches[claim["snapshot_id"], claim["rubric"]].append(claim)

        attempted = {c.get("task_id", c["claim_id"]) for c in claims
                     if c.get("initial_review") or c.get("repair_count")}
        completed = {c["task_id"]: asyncio.Event() for c in claims if c.get("task_id")}

        async def check_batch(batch):
            task_id = batch[0].get("task_id")
            try:
                for dep in tasks.get(task_id, {}).get("depends_on", []):
                    if dep not in completed:
                        return
                    await completed[dep].wait()
                    prerequisites = [c for c in claims if c.get("task_id") == dep]
                    if planning.outcomes({"tasks": [{**tasks[dep], "depends_on": []}]},
                                         prerequisites)[0]["status"] != "SATISFIED":
                        return
                    valid_ids = {k for c in prerequisites if c["status"] == "SUPPORTED" for k in c["evidence_ids"]}
                    for item in batch:
                        if not valid_ids.intersection(item.get("prerequisite_evidence_ids", [])):
                            item["review_notes"] = "Prerequisite evidence no longer valid."
                            proofs.pop(item["claim_id"], None)
                await check_ready(batch)
            finally:
                if task_id in completed:
                    completed[task_id].set()

        async def check_ready(batch):
            ids = list(dict.fromkeys(c["task_id"] for c in batch if c.get("task_id")))
            async with scheduler.work(batch[0]["snapshot_id"], ids, plan.get("plan_version")):
                for claim in batch:
                    await check_one(claim)
                    if claim.get("initial_review") and claim["status"] == "SUPPORTED":
                        group = groups[claim["snapshot_id"], claim["rubric"]]
                        group[:] = [(c, p) for c, p in group if c["claim_id"] != claim["claim_id"]]
                        group.append((claim.copy(), ([checked[k] for k in claim["evidence_ids"]], [])))
                if len(batch) > 1 and any(c.get("initial_review") for c in batch):
                    for claim in batch:
                        if claim["status"] == "SUPPORTED" and not claim.get("initial_review"):
                            await check_one(claim)

        async with asyncio.TaskGroup() as group:
            for batch in batches.values():
                group.create_task(check_batch(batch))
    return {key: value for key, value in checked.items() if value is not None}


def apply_review(claim, requirement, review, notes):
    claim["met_criteria"] = review.met_criteria if review and review.status == "SUPPORTED" else []
    claim.update(status=review.status if review else "INSUFFICIENT", review_notes=notes)
    if requirement:
        claim["constraint_status"] = review.constraint_status if review else "UNKNOWN"


async def repair_claim(store, snapshots, model, plan, result_by_id, claim, proof, peers, requirement, checked, repair):
    run_id = claim["run_id"]
    store.archive_review(run_id, claim)
    try:
        started = await repair(run_id, result_by_id[claim["snapshot_id"]], plan, claim, proof)
    except (BudgetExhausted, SnapshotError):
        return
    if not started:
        return
    claim["repair_count"] = 1
    rows, evidence = store.findings(run_id)
    revised = next(item for item in rows if item["claim_id"] == claim["claim_id"])
    if revised.get("repair_count") != 1:
        return
    initial_review = {key: claim[key] for key in ("statement", "status", "review_notes")}
    initial_review.update(evidence_ids=claim["evidence_ids"], review_trace=claim.pop("review_trace", {}))
    claim.update(revised, initial_review=initial_review)
    revised_evidence = {}
    proof = await asyncio.to_thread(mechanical_check, store, snapshots, result_by_id, claim, evidence, revised_evidence)
    if proof is None:
        apply_review(claim, requirement, None, "Revised evidence failed mechanical verification.")
        return
    checked.update(revised_evidence)
    review, notes = await review_claim(model, claim, proof, peers, requirement, original=initial_review, plan=plan)
    apply_review(claim, requirement, review, notes)
