import asyncio

from pydantic import ValidationError

from . import planning, tracing
from .context_governance import Artifacts, ContextGovernance, INLINE_BYTES, INLINE_LINES, page, raw_output
from .contracts import REPOSITORY_DATA_POLICY, ClaimInput, ListInput, ReadInput, RetrieveInput, SearchInput
from .model_client import BudgetExhausted, ModelError
from .run_store import encode
from .scheduler import Scheduler
from .snapshot_store import Snapshot, SnapshotError
from .synthesis import synthesize
from .verification import review_evidence, review_searches, verify


TOOL_SCHEMAS = {
    "list": (ListInput, "List paths below a repository-relative directory. Omit directory for the root."),
    "search": (SearchInput, "Search text for a case-sensitive literal, one first match per file. "
               "Use path_prefix to restrict coverage and next_cursor to continue."),
    "read": (ReadInput, "Read a text file with inclusive 1-based LF line numbers. Returns an evidence ID. "
             "After locating relevant code, perform a narrow read covering only the minimal lines that prove the claim."),
    "retrieve": (RetrieveInput, ("Reread evidence or an offloaded handle in this Run and Snapshot. "
                 "Use next_offset to continue: text offsets are UTF-8 bytes and limit counts lines; "
                 "list and search offsets and limits count entries.")),
    "record_claim": (ClaimInput, "Register a locked rubric claim using tightly scoped, bound evidence IDs "
                     "(avoid citing wide 100-line windows or unrelated manifest headers for implementation claims). "
                     "NEGATIVE claims also require authoritative evidence and a complete zero-hit search with no exclusions."),
}
TOOLS = tuple({
    "type": "function", "name": name, "description": description,
    "parameters": schema.model_json_schema(),
} for name, (schema, description) in TOOL_SCHEMAS.items())
CLAIM_TOOLS = TOOLS[-1:]
CLAIM_PROMPT = {"role": "user", "content": "Finish research now. Submit any remaining supported "
                                        "findings using record_claim and the evidence already gathered."}

COVERAGE_LABELS = {
    "UNRESOLVED": "待补证", "EVIDENCED": "已取证", "SKIM_ONLY": "仅速览",
    "BUDGET_EXHAUSTED": "预算不足", "ACQUISITION_FAILED": "获取失败",
}


def coverage(status):
    return {"coverage_status": status, "coverage_label": COVERAGE_LABELS[status]}


def reread_verified(snapshots, evidence):
    verified = {}
    for key, item in evidence.items():
        try:
            verified[key] = snapshots.reread_evidence(item, include_original=True)
        except (SnapshotError, KeyError, TypeError):
            continue
    return verified


class Research:
    def __init__(self, store, snapshots, model):
        self.store = store
        self.snapshots = snapshots
        self.model = model
        self.artifacts = Artifacts(store.path.parent / "artifacts", store)

    async def run(self, run_id, plan, *, phase="RESEARCH", generations=None, stop=None):
        generations = generations or {}
        stop = stop if stop is not None else asyncio.Event()
        if self.store.control(run_id) == "stop":
            stop.set()
        options = self.store.scheduling(run_id)
        scheduler = Scheduler(self.store, run_id, phase, options.max_concurrency)
        finished = {row["snapshot_id"]: asyncio.Event() for row in plan["snapshots"]}
        owners = {t["task_id"]: t for t in plan.get("tasks", [])}
        results = [item.copy() for item in plan["snapshots"]]

        async def research(item, result):
            snapshot = Snapshot(item["snapshot_id"], item["repo_identity"], item["commit_sha"])
            if item.get("needs_research") is False:
                if item["depth"] == "DEEP":
                    result["status"] = "DEEP_COMPLETE"
                return
            if item["depth"] != "DEEP":
                return
            progress = self.store.worker_progress(run_id, snapshot.snapshot_id)
            if progress["state"] in {"DEEP_COMPLETE", "DEEP_FAILED"} or (
                    progress["state"] == "BUDGET_EXHAUSTED" and progress["has_research"]):
                result.update(progress["result"] or {"status": progress["state"]})
                return
            if phase != "RESEARCH":
                result["status"] = progress["state"]
                return
            sid = snapshot.snapshot_id
            targets = [t for t in owners.values() if t["snapshot_id"] == sid]
            inputs = [owners[k] for t in targets for k in t["depends_on"] if owners[k]["snapshot_id"] != sid]
            if inputs:
                for dep in inputs:
                    await finished[dep["snapshot_id"]].wait()
                candidates, _ = self.store.findings(run_id, phase="RESEARCH")
                missing = [dep["task_id"] for dep in inputs if not any(
                    c["rubric"] == dep["rubric"] and c["snapshot_id"] == dep["snapshot_id"] for c in candidates)]
                if missing:
                    result.update(status="BLOCKED", reason="Missing prerequisite evidence")
                    self.store.trace(run_id, "TASK_BLOCKED", snapshot_id=sid, links=missing,
                                     reason_code="MISSING_PREREQUISITE", status="BLOCKED")
                    return
                result["prerequisite_evidence_ids"] = [key for c in candidates for key in c["evidence_ids"]
                    if any(c["snapshot_id"] == x["snapshot_id"] and c["rubric"] == x["rubric"] for x in inputs)]
            async with scheduler.work(sid, [t["task_id"] for t in targets], plan.get("plan_version")):
                if stop.is_set():
                    result.update(status="BUDGET_EXHAUSTED", reason="Exploration stopped")
                    return
                await self.research_worker(run_id, snapshot, plan, result, generations.get(sid), options, stop)

        async def worker(item, result):
            try:
                await research(item, result)
            finally:
                finished[item["snapshot_id"]].set()

        tasks = [asyncio.create_task(worker(item, result)) for item, result in zip(plan["snapshots"], results)]
        if phase == "RESEARCH" and tasks:
            stopped = asyncio.create_task(stop.wait())
            workers = asyncio.gather(*tasks)
            try:
                ready, _ = await asyncio.wait((workers, stopped), return_when=asyncio.FIRST_COMPLETED)
                if workers in ready:
                    await workers
                else:
                    for task, item, result in zip(tasks, plan["snapshots"], results):
                        if not task.done() and item["depth"] == "DEEP":
                            result.update(status="BUDGET_EXHAUSTED", reason="Exploration stopped")
                            task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
                    if workers.done() and not workers.cancelled():
                        workers.exception()
            finally:
                stopped.cancel()
                await asyncio.gather(stopped, return_exceptions=True)
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(workers, *tasks, return_exceptions=True)
        else:
            await asyncio.gather(*tasks)
        for item in results:
            status = {
                "DEEP_COMPLETE": "EVIDENCED", "SKIMMED": "SKIM_ONLY",
                "BUDGET_EXHAUSTED": "BUDGET_EXHAUSTED",
            }.get(item["status"], "ACQUISITION_FAILED")
            item.update(coverage(status))
        plan = {**plan, "import_failures": [
            {**item, **coverage("ACQUISITION_FAILED")} for item in plan["import_failures"]
        ]}
        if phase == "RESEARCH":
            self.store.transition(run_id, "RESEARCH", "VERIFY")
            phase = "VERIFY"
        claims, evidence = self.store.findings(run_id, phase=phase)
        claims = [c for c in claims if planning.bind(plan, c)]
        order = {t["task_id"]: i for i, t in enumerate(plan.get("tasks", []))}
        claims.sort(key=lambda c: order.get(c.get("task_id"), 0))
        if phase == "VERIFY":
            verified = await verify(self.store, self.snapshots, self.model, plan, results, claims, evidence, self.repair)
            planning.outcomes(plan, claims)
            self.store.save_verification(run_id, claims)
        else:
            verified = await asyncio.to_thread(reread_verified, self.snapshots, evidence)
        for claim in claims:
            if claim.get("status") == "SUPPORTED" and (
                    not claim.get("verification") or not set(claim["evidence_ids"]) <= verified.keys()):
                claim.update(status="INSUFFICIENT", review_notes="Missing receipt or source on recovery.")
        outcomes = planning.outcomes(plan, claims)
        for item in results:
            required_gap = any(t["required"] and t["status"] != "SATISFIED"
                               for t in outcomes if t["snapshot_id"] == item["snapshot_id"])
            if item["coverage_status"] == "EVIDENCED" and (required_gap or not any(
                c["snapshot_id"] == item["snapshot_id"] and c["status"] == "SUPPORTED" for c in claims
            )):
                item.update(coverage("UNRESOLVED"))
        report, synthesis_incomplete = await synthesize(self.model, run_id, plan, results, claims, verified)
        report["tasks"] = outcomes
        report["baseline_reviews"] = []
        for item in results:
            for lead in item.get("dirty_leads", []):
                matches = [c for c in claims if c["snapshot_id"] == item["snapshot_id"]
                           and c["rubric"] == lead["rubric"] and c["status"] == "SUPPORTED"
                           and not c.get("inherited_from_claim_id")]
                siblings = [l for l in item["dirty_leads"] if l["rubric"] == lead["rubric"]]
                resolved = len(matches) == len(siblings) == 1
                report["baseline_reviews"].append({
                    "baseline_claim_id": lead["baseline_claim_id"],
                    "status": "RECHECKED" if resolved else "UNRESOLVED",
                    "claim_id": matches[0]["claim_id"] if resolved else None,
                })
        report["plan_version"] = plan.get("plan_version")
        report["baseline_reviews"].extend(
            {"baseline_claim_id": c["inherited_from_claim_id"], "claim_id": c["claim_id"],
             "status": "REUSED" if c["status"] == "SUPPORTED" else "INVALIDATED"}
            for c in claims if c.get("inherited_from_claim_id")
        )
        report["missing_comparisons"] = planning.required_comparisons(plan, report["verdicts"])
        report["claim_verification"] = [
            {key: claim[key] for key in ("claim_id", "snapshot_id", "rubric", "status", "repair_count", "evidence_ids",
                                        "verification", "review_trace", "review_notes", "initial_review", "constraint_status") if key in claim}
            for claim in claims
        ]
        fresh = {(claim["snapshot_id"], claim["rubric"]) for claim in claims
                 if claim["status"] == "SUPPORTED" and "inherited_from_claim_id" not in claim}
        degraded = (
            synthesis_incomplete
            or not any(c["status"] == "SUPPORTED" for c in claims)
            or any(t["required"] and t["status"] != "SATISFIED" for t in outcomes)
            or report["missing_comparisons"]
            or any(r["status"] == "UNRESOLVED" for r in report["baseline_reviews"])
            or any(a["unverified_constraints"] for a in report["candidate_screening"].values())
            or stop.is_set()
            or any((item["snapshot_id"], lead["rubric"]) not in fresh
                   for item in results for lead in item.get("dirty_leads", []))
            or plan["import_failures"]
            or (len(results) == 1 and results[0].get("is_anchor"))
            or any(item["status"] not in {"SKIMMED", "DEEP_COMPLETE"} or item["skim"] is None
                   for item in results)
            or any(claim["status"] != "SUPPORTED" for claim in claims)
        )
        state = "FAILED" if not results else "PARTIAL" if degraded else "DONE"
        self.store.seal(run_id, state, {**report, "state": state})

    async def research_worker(self, run_id, snapshot, plan, result, generation, options, stop):
        worker_id = snapshot.snapshot_id
        instructions = (
            f"Research this repository using the bound tools. {REPOSITORY_DATA_POLICY} "
            "Use search and read to locate the exact implementation, then make a narrow read covering only "
            "the minimal lines (typically 1-25 lines) that directly establish each finding before calling "
            "record_claim. Do not cite broad 100-line windows or unrelated manifest files (such as pyproject.toml) "
            "for code-behavior rubrics. "
            "Limit any absence claim to the literal and path coverage established by its search. "
            "Record prerequisite claims first. Use only new sources or a new search scope when supplementing. "
            "Finish when research is complete."
        )
        packet = {key: plan[key] for key in ("goal", "rubric", "hard_constraints")}
        if "tasks" in plan:
            packet["tasks"] = [t for t in plan["tasks"] if t["snapshot_id"] == snapshot.snapshot_id]
            packet["rubric"] = [t["rubric"] for t in packet["tasks"]]
        if result.get("prerequisite_evidence_ids"):
            packet["prerequisite_evidence_ids"] = result["prerequisite_evidence_ids"]
        dirty = result.get("dirty_leads", [])
        if dirty:
            instructions += (" Recheck dirty leads against the new commit. They are hypotheses. "
                             "Begin with the highest-priority focus paths and gather fresh proof.")
        if generation is None:
            generation = self.store.start_research(run_id, worker_id, [
                {"role": "system", "content": instructions},
                {"role": "user", "content": encode({
                    **packet, "repository_data": {
                        "snapshot": snapshot.public(), "skim": result["skim"],
                        **({"dirty_leads": dirty[:12]} if dirty else {}),
                    },
                })},
            ])
        status = {"status": "DEEP_COMPLETE"}
        try:
            if not self.store.worker_progress(run_id, worker_id)["research_done"]:
                seconds = self.store.research_remaining_seconds(run_id, worker_id, options.max_repo_seconds)
                async with asyncio.timeout(seconds):
                    await self.explore(run_id, snapshot, generation)
        except (BudgetExhausted, TimeoutError) as exc:
            if isinstance(exc, TimeoutError):
                self.store.trace(run_id, "BUDGET_DENIED", worker_id=worker_id, reason_code="TIME")
            status = {"status": "BUDGET_EXHAUSTED", "reason": str(exc) or "Repository time limit reached"}
        except asyncio.CancelledError:
            if not stop.is_set():
                raise
            status = {"status": "BUDGET_EXHAUSTED", "reason": "Exploration stopped"}
        except (ModelError, SnapshotError) as exc:
            status = {"status": "DEEP_FAILED", "reason": str(exc)}
        self.store.finish_worker(run_id, worker_id, status["status"], generation=generation,
                                 result=status)
        result.update(status)

    async def repair(self, run_id, snapshot_data, plan, claim, proof):
        snapshot = Snapshot(snapshot_data["snapshot_id"], snapshot_data["repo_identity"], snapshot_data["commit_sha"])
        repair_target = claim["claim_id"]
        worker_id = f"repair:{repair_target}"
        instructions = (
            f"Research this repository using the bound tools. {REPOSITORY_DATA_POLICY} "
            "Use read to gather evidence and record_claim to register each supported finding. "
            "Limit any absence claim to the literal and path coverage established by its search. "
            "Finish when research is complete. "
            "This is a targeted repair. Resolve the supplied review finding using new evidence. "
            "Use record_claim once to submit the revised claim in the same rubric and scope."
        )
        packet = {key: plan[key] for key in ("goal", "rubric", "hard_constraints")}
        if "tasks" in plan:
            packet["tasks"] = [t for t in plan["tasks"] if t["snapshot_id"] == snapshot.snapshot_id]
            packet["rubric"] = [t["rubric"] for t in packet["tasks"]]
        if snapshot_data.get("prerequisite_evidence_ids"):
            packet["prerequisite_evidence_ids"] = snapshot_data["prerequisite_evidence_ids"]
        history = [
            {"role": "system", "content": instructions},
            {"role": "user", "content": encode({
                **packet,
                "repository_data": {
                    "snapshot": snapshot.public(),
                    "skim": None,
                    "repair": {
                        "claim": {k: v for k, v in claim.items()
                                  if k not in {"review_trace", "verification", "initial_review"}},
                        "evidence": review_evidence(proof[0]),
                        "searches": review_searches(proof[1][:10]),
                        "review_notes": claim["review_notes"],
                    },
                },
            })},
        ]
        generation = self.store.start_worker(
            run_id,
            {"snapshot_id": worker_id, "purpose": "claim_repair", "target_snapshot_id": snapshot.snapshot_id},
            history, "VERIFY", once=True,
        )
        if generation is None:
            return False
        entries, excluded = await asyncio.to_thread(self.snapshots.entries, snapshot)
        options, _ = self.store.context_options(run_id)
        raw = options.context_strategy == "raw_capped"
        seen_calls = set()
        for _ in range(options.max_deep_turns):
            try:
                output = await self.model.request(run_id, worker_id, generation=generation, tools=TOOLS)
            except BudgetExhausted:
                if seen_calls:
                    return True
                raise
            except ModelError:
                return True
            try:
                calls = validated_calls(output, seen_calls)
            except ModelError:
                return True
            tool_outputs = []
            for call in calls:
                payload = await self.tool(
                    run_id, snapshot, entries, excluded, call,
                    raw=raw, generation=generation, phase="VERIFY",
                    repair_target=repair_target, actor_id=worker_id,
                )
                if call["name"] in {"list", "search", "read", "retrieve"} and "error" not in payload:
                    payload["data_origin"] = "untrusted_repository"
                    if not raw:
                        payload = await asyncio.to_thread(
                            self.artifacts.offload, run_id, snapshot.snapshot_id, call["name"], payload,
                            generation=generation, phase="VERIFY", actor_id=worker_id,
                        )
                tool_outputs.append({
                    "type": "function_call_output", "call_id": call["call_id"],
                    "output": raw_output(payload) if raw else encode(payload),
                })
            self.store.commit_turn(run_id, worker_id, "VERIFY", output, tool_outputs, generation=generation)
            if not calls:
                return True
        return True

    async def explore(self, run_id, snapshot, generation):
        worker_id = snapshot.snapshot_id
        entries, excluded = await asyncio.to_thread(self.snapshots.entries, snapshot)
        options, prices = self.store.context_options(run_id)
        governance = ContextGovernance(self.store, self.model, run_id, worker_id, generation,
                                       TOOLS, options, prices)
        raw = options.context_strategy == "raw_capped"
        seen_calls, retained = self.store.research_replay(run_id, worker_id)
        while True:
            history, task, epoch, completed = self.store.research_context(run_id, worker_id)
            if completed >= options.max_deep_turns:
                self.store.trace(run_id, "BUDGET_DENIED", worker_id=worker_id, reason_code="TURNS",
                                 available=0, required=1)
                raise BudgetExhausted("Deep turn limit reached")
            history = await governance.reset_if_needed(history, task, epoch, completed, retained)
            final = not governance.fits(history, TOOLS)
            if final:
                history = [*history, CLAIM_PROMPT]
                if not governance.fits(history, CLAIM_TOOLS):
                    # Use persisted findings for the final submission if the full epoch will not fit.
                    _, _, current_epoch, _ = self.store.research_context(run_id, worker_id)
                    _, _, packet = governance.projection(task, current_epoch)
                    packet["recorded_findings"] = packet.pop("checkpoint")
                    history = [history[0], {"role": "user", "content": encode(packet)}, CLAIM_PROMPT]
                if not governance.fits(history, CLAIM_TOOLS):
                    raise ModelError("Claim submission exceeds the context window")
            output = await self.model.request(run_id, worker_id, history=history, generation=generation,
                                              tools=CLAIM_TOOLS if final else TOOLS)
            calls = validated_calls(output, seen_calls)
            tool_outputs = []
            reads = {}
            batch = {}
            if not final:
                requested = {}
                for call in calls:
                    if call["name"] != "read":
                        continue
                    try:
                        path = ReadInput.model_validate_json(call["arguments"]).path
                    except ValidationError:
                        continue
                    if path in entries:
                        requested[call["arguments"]] = entries[path]
                if len(requested) > 1:
                    def reserve(amount):
                        if not self.store.reserve_research_bytes(run_id, worker_id, generation, amount):
                            raise BudgetExhausted("Repository source byte limit reached")
                    try:
                        batch = await asyncio.to_thread(self.snapshots.read_batch, snapshot,
                                                        list(requested.values()), reserve)
                    except SnapshotError as exc:
                        batch = {entry.oid: exc for entry in requested.values()}
            for call in calls:
                if final and call["name"] != "record_claim":
                    payload = {"error": "tool is unavailable"}
                elif call["name"] == "read" and call["arguments"] in reads:
                    payload = reads[call["arguments"]].copy()
                else:
                    payload = await self.tool(run_id, snapshot, entries, excluded, call,
                                              raw=raw, generation=generation, batch=batch)
                    if call["name"] == "read":
                        reads[call["arguments"]] = payload.copy()
                if call["name"] in {"list", "search", "read", "retrieve"} and "error" not in payload:
                    payload["data_origin"] = "untrusted_repository"
                    if not raw:
                        payload = await asyncio.to_thread(
                            self.artifacts.offload, run_id, worker_id, call["name"], payload,
                            generation=generation,
                        )
                tool_outputs.append({
                    "type": "function_call_output", "call_id": call["call_id"],
                    "output": raw_output(payload) if raw else encode(payload),
                })
            done = final or not calls
            if not calls and not final and completed + 1 < options.max_deep_turns:
                required = [t for t in task.get("tasks", []) if t["required"]]
                covered = self.store.covered_rubrics(run_id).get(worker_id, set())
                missing = [t for t in required if t["rubric"] not in covered]
                if missing and self.store.begin_supplement(run_id, worker_id, generation, output, missing):
                    retained = []
                    continue
            self.store.commit_turn(run_id, worker_id, "RESEARCH", output, tool_outputs,
                                   generation=generation, research_done=done)
            if done:
                return
            retained = output + tool_outputs

    async def tool(self, run_id, snapshot, entries, excluded, call, *, raw, generation,
                   phase="RESEARCH", repair_target=None, actor_id=None, batch=None):
        name = call["name"]
        if name not in TOOL_SCHEMAS:
            return {"error": "tool is unavailable"}
        schema = TOOL_SCHEMAS[name][0]

        def reserve_bytes(amount):
            if not self.store.reserve_research_bytes(run_id, snapshot.snapshot_id, generation, amount):
                raise BudgetExhausted("Repository source byte limit reached")

        reserve = reserve_bytes if phase == "RESEARCH" else None
        try:
            args = schema.model_validate_json(call["arguments"])
            if name == "list":
                prefix = args.directory.rstrip("/") + "/" if args.directory else ""
                paths = sorted(path for path in entries if path.startswith(prefix))
                return {"files": paths, "total": len(paths), "truncated": False,
                        "directory": args.directory, "excluded_scope": "snapshot",
                        "excluded": excluded, "excluded_summary": excluded}
            if name == "search":
                return await asyncio.to_thread(
                    self.store.search, run_id, snapshot.snapshot_id, args,
                    lambda query, prefix: self.snapshots.search(snapshot, query, prefix, reserve_bytes=reserve),
                    generation=generation, phase=phase, actor_id=actor_id,
                )
            if name == "read":
                entry = entries.get(args.path)
                if entry is None:
                    return await asyncio.to_thread(
                        self.snapshots.read, snapshot, args.path, args.start_line, args.end_line
                    )
                lines = (batch or {}).get(entry.oid)
                if isinstance(lines, SnapshotError):
                    raise lines
                if lines is None:
                    lines = await asyncio.to_thread(self.snapshots.lines, snapshot, entry, reserve_bytes=reserve)
                fragment = self.snapshots.slice(snapshot, entry, lines, args.start_line, args.end_line)
                evidence = self.store.mint(run_id, snapshot.snapshot_id, phase, fragment,
                                           generation=generation, actor_id=actor_id)
                return {**evidence, "excluded_summary": excluded, "eligible_files": len(entries)}
            if name == "retrieve":
                if args.handle_id is not None:
                    return await asyncio.to_thread(self.artifacts.retrieve, run_id, snapshot.snapshot_id, args)
                evidence = self.store.get_evidence(run_id, args.evidence_id, snapshot_id=snapshot.snapshot_id)
                if evidence is None:
                    return {"error": "evidence must belong to this Run and Snapshot", "code": "EVIDENCE_SCOPE"}
                result = await asyncio.to_thread(self.snapshots.reread_evidence, evidence, reserve_bytes=reserve)
                lines = result["end_line"] - result["start_line"] + 1
                oversized = lines > INLINE_LINES or len(result["text"].encode("utf-8")) > INLINE_BYTES
                if args.offset or args.limit is not None or (oversized and not raw):
                    return page(result, "text", args.offset, args.limit) | {"total_lines": lines}
                return result
            return {"claim_id": await asyncio.to_thread(
                self.store.record_claim, run_id, snapshot.snapshot_id, phase, args.model_dump(),
                generation=generation,
                reread_evidence=lambda evidence: self.snapshots.reread_evidence(evidence, reserve_bytes=reserve),
                repair_target=repair_target, actor_id=actor_id,
            )}
        except ValidationError:
            return {"error": "invalid tool arguments"}
        except (ValueError, SnapshotError) as exc:
            return {"error": str(exc)}


def validated_calls(output, seen_calls):
    if not output or any(not isinstance(item, dict) or item.get("type") not in {
        "message", "reasoning", "function_call",
    } for item in output):
        raise ModelError("unexpected Responses output item")
    calls = [item for item in output if item["type"] == "function_call"]
    for call in calls:
        if (any(not isinstance(call.get(key), str) or not call[key] for key in ("name", "call_id"))
                or not isinstance(call.get("arguments"), str) or call["call_id"] in seen_calls):
            raise ModelError("malformed or duplicate function call")
        seen_calls.add(call["call_id"])
    return calls
