import asyncio
import json
from typing import Literal

from pydantic import Field, ValidationError

from .context_governance import utf8_prefix
from .contracts import Label, ListInput, Payload, ReadInput, REPOSITORY_DATA_POLICY, RetrieveInput, SearchInput
from .model_client import BudgetExhausted, ModelError, structured_output
from .run_store import bill_usage, charge, encode, new_id
from .snapshot_store import Snapshot, SnapshotError


class Lookup(Payload):
    snapshot_id: Label
    tool: Literal["list", "search", "read", "retrieve"]
    arguments: dict


class FollowUpAnswer(Payload):
    answer: str = Field(min_length=1, max_length=8000)
    cited_evidence_ids: list[Label] = Field(max_length=30)
    cited_claim_ids: list[Label] = Field(max_length=30)
    cited_verdict_ids: list[Label] = Field(max_length=30)
    requests: list[Lookup] = Field(default_factory=list, max_length=2)


class FollowUpLedger:
    def __init__(self, store, prices):
        self.store = store
        self.prices = prices

    @staticmethod
    def totals(db, followup_id):
        return db.execute("""
            SELECT COALESCE(SUM(COALESCE(spent_micro, reserved_micro)), 0),
                   COALESCE(SUM(COALESCE(spent_tokens, input_estimate + max_output)), 0)
            FROM followup_attempts WHERE followup_id = ?
        """, (followup_id,)).fetchone()

    def reserve(self, followup_id, worker_id, input_estimate, max_output, *, generation):
        cost = charge(input_estimate * max(self.prices["p_hit"], self.prices["p_miss"])
                      + max_output * self.prices["p_out"])
        attempt = new_id()
        with self.store.transaction() as db:
            followup = db.execute("SELECT * FROM followups WHERE id = ?", (followup_id,)).fetchone()
            spent, tokens = self.totals(db, followup_id)
            if (followup["status"] != "PENDING" or cost > followup["budget_micro"] - spent
                    or input_estimate + max_output > followup["token_limit"] - tokens):
                return None
            db.execute("""
                INSERT INTO followup_attempts(id, followup_id, input_estimate, max_output, reserved_micro)
                VALUES (?, ?, ?, ?, ?)
            """, (attempt, followup_id, input_estimate, max_output, cost))
        return attempt

    def observe_output(self, followup_id, attempt, output_estimate, *, generation):
        with self.store.transaction() as db:
            db.execute("""
                UPDATE followup_attempts SET output_estimate = MAX(output_estimate, ?)
                WHERE followup_id = ? AND id = ? AND usage IS NULL
            """, (output_estimate, followup_id, attempt))

    @staticmethod
    def settle_attempt(db, prices, row, usage=None, output_estimate=0):
        usage, cost, tokens = bill_usage(prices, row, usage, output_estimate)
        db.execute("""
            UPDATE followup_attempts SET usage = ?, spent_micro = ?, spent_tokens = ? WHERE id = ?
        """, (encode(usage), cost, tokens, row["id"]))

    def settle(self, followup_id, attempt, usage, output_estimate, *, generation):
        with self.store.transaction() as db:
            row = db.execute("""
                SELECT * FROM followup_attempts WHERE followup_id = ? AND id = ? AND usage IS NULL
            """, (followup_id, attempt)).fetchone()
            if row is not None:
                self.settle_attempt(db, self.prices, row, usage, output_estimate)

    @classmethod
    def recover(cls, store):
        with store.transaction() as db:
            for row in db.execute("""
                SELECT a.*, r.price_book FROM followup_attempts a
                JOIN followups f ON f.id = a.followup_id JOIN runs r ON r.id = f.run_id
                WHERE a.usage IS NULL
            """).fetchall():
                cls.settle_attempt(db, json.loads(row["price_book"]), row)
            db.execute("UPDATE followups SET status = 'FAILED' WHERE status = 'PENDING'")

    def save(self, followup_id, record):
        with self.store.transaction() as db:
            if record is None:
                db.execute("UPDATE followups SET status = 'FAILED' WHERE id = ?", (followup_id,))
                return
            spent, tokens = self.totals(db, followup_id)
            record.update(spent_micro=spent, spent_tokens=tokens)
            db.execute("UPDATE followups SET status = 'DONE', answer = ? WHERE id = ?",
                       (encode(record), followup_id))
            return record


def lookup(snapshots, allowed, evidence, request):
    snapshot = allowed.get(request.snapshot_id)
    if snapshot is None:
        return {"error": "Snapshot is outside the sealed Run"}
    schema = {"list": ListInput, "search": SearchInput, "read": ReadInput, "retrieve": RetrieveInput}
    try:
        args = schema[request.tool].model_validate(request.arguments)
        if request.tool == "list":
            entries, excluded = snapshots.entries(snapshot)
            prefix = args.directory.rstrip("/") + "/" if args.directory else ""
            matches = sorted(path for path in entries if path.startswith(prefix))
            return {"files": matches[:40], "total": len(matches), "excluded_summary": excluded}
        if request.tool == "search":
            result = snapshots.search(snapshot, args.query, args.path_prefix)
            return {**result, "hits": result["hits"][:40], "total_hits": len(result["hits"])}
        if request.tool == "read":
            result = snapshots.read(snapshot, args.path, args.start_line, min(args.end_line, args.start_line + 39))
        else:
            source = evidence.get(args.evidence_id)
            if source is None or source["snapshot_id"] != request.snapshot_id:
                return {"error": "Evidence is outside this sealed Snapshot"}
            result = snapshots.reread_evidence(source, include_original=True)
        return bounded_evidence(result)
    except (SnapshotError, ValidationError, ValueError) as exc:
        return {"error": str(exc)}


def bounded_evidence(item):
    if "text" not in item:
        return item
    text = item.get("original_text", item["text"])
    return {
        **{key: value for key, value in item.items() if key not in {"original_text", "text"}},
        "text": utf8_prefix(text.encode("utf-8"), 2048),
    }


async def ask_followup(store, snapshots, model, run_id, payload):
    context = store.sealed_context(run_id)
    report = context["report"]
    evidence, claims = context["evidence"], context["claims"]
    claims = {claim["claim_id"]: claim for row in report["matrix"] for cell in row["cells"].values()
              for claim in cell["claims"] if claim["status"] == "SUPPORTED" and claim.get("verification")}
    evidence = {k: evidence[k] for claim in claims.values() for k in claim["evidence_ids"] if k in evidence}
    verdicts = {item["verdict_id"]: item for item in report["verdicts"] if item["status"] == "SUPPORTED"
                and all(k in claims for side in item["sides"] for k in side["claim_ids"])}
    allowed = {}
    for row in report["matrix"]:
        item = row["snapshot"]
        snapshot = Snapshot(item["snapshot_id"], item["repo_identity"], item["commit_sha"])
        allowed[snapshot.snapshot_id] = snapshot

    followup_id = new_id()
    ledger = FollowUpLedger(store, context["price_book"])
    with store.transaction() as db:
        db.execute("""
            INSERT INTO followups(id, run_id, question, budget_micro, token_limit) VALUES (?, ?, ?, ?, ?)
        """, (followup_id, run_id, payload.question, payload.budget_micro, payload.token_limit))

    packet = {
        "question": payload.question,
        "repository_data": {
            "snapshots": [item.public() for item in allowed.values()],
            "evidence": [bounded_evidence(item) for item in list(evidence.values())[:12]],
            "claims": [item for item in claims.values() if item["status"] == "SUPPORTED"][:20],
            "verdicts": list(verdicts.values())[:8],
        },
    }
    instructions = (
        f"{REPOSITORY_DATA_POLICY} Answer the question using the sealed report and cite existing IDs. "
        "If you need more source, request up to two read-only lookups at a time. Use list with directory, "
        "search with query and optional path_prefix, read with path/start_line/end_line, or retrieve with "
        "evidence_id. Report gaps explicitly. Lookups cannot create new citations."
    )
    try:
        for _ in range(4):
            history = [{"role": "system", "content": instructions},
                       {"role": "user", "content": encode(packet)}]
            output = await model.request(followup_id, followup_id, generation=0, history=history,
                                         ledger=ledger, text_format={
                                             "type": "json_schema", "name": "followup",
                                             "schema": FollowUpAnswer.model_json_schema(),
                                         })
            answer = structured_output(output, FollowUpAnswer)
            if not answer.requests:
                break
            packet["repository_data"]["lookup_results"] = [
                await asyncio.to_thread(lookup, snapshots, allowed, evidence, item) for item in answer.requests
            ]
        else:
            raise BudgetExhausted("FollowUp reached its lookup limit")
        result = answer.model_dump(exclude={"requests"})
        for key, valid in (("cited_evidence_ids", evidence), ("cited_claim_ids", claims),
                           ("cited_verdict_ids", verdicts)):
            if set(result[key]) - valid.keys():
                raise ModelError("FollowUp cites an unknown ID")
        if evidence and not any(result[key] for key in (
                "cited_evidence_ids", "cited_claim_ids", "cited_verdict_ids")):
            raise ModelError("FollowUp must cite the sealed findings it used")
        return ledger.save(followup_id, {
            "followup_id": followup_id, "run_id": run_id, "session_id": context["session_id"],
            "question": payload.question, **result,
        })
    except BaseException:
        ledger.save(followup_id, None)
        raise
