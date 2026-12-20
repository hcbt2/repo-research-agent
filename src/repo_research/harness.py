import asyncio
import logging
import re
from pathlib import PurePosixPath

import json

from . import fact_extractors
from .anchor import import_github_anchor, import_local_anchor
from .contracts import (
    AnchorProfile, DRAFT_FIELDS, PlanDraft, REPOSITORY_DATA_POLICY, ResearchDraft, SkimOutput,
    SpecUpdate, SpecifiedDraft, ScopeProposal,
)
from .planning import compile_plan
from .cross_commit import prepare_revision
from .discovery import GitHubError
from .model_client import BudgetExhausted, ModelError, structured_output
from .research import Research
from .scheduler import Scheduler
from .run_store import StaleGeneration, encode
from .snapshot_store import MANIFESTS, Snapshot, SnapshotError


MARKDOWN_HEADING = re.compile(rb"^[ \t]{0,3}#{1,6}(?:[ \t]+|$)")
logger = logging.getLogger(__name__)


def message(role, content):
    return {"role": role, "content": content}


class Harness:
    def __init__(self, store, snapshots, model, github, janitor):
        self.store = store
        self.snapshots = snapshots
        self.model = model
        self.github = github
        self.janitor = janitor
        self.pipeline = asyncio.Lock()
        self.jobs = {}
        self.stop_signals = {}

    async def create_run(self, session_id, payload):
        run = self.store.create_run(session_id, payload)
        if run["state"] == "SKIM":
            run_id = run["run_id"]
            task = self.start_job(run_id, lambda: self.skim(run_id, **self.store.skim_inputs(run_id)))
            if not payload.background:
                await asyncio.shield(task)
                return self.store.get(run_id)
            return run
        if run["mode"] == "SPECIFIED":
            return run
        approval = run["approval"]
        draft = ResearchDraft.model_validate({key: approval["body"][key] for key in DRAFT_FIELDS})
        initial = payload.message or (draft.goal if not draft.ready and draft.goal.strip() else None)
        if initial is not None:
            try:
                return await self.revise_spec(run["run_id"], SpecUpdate(
                    subject_version=approval["subject_version"], message=initial,
                ))
            except ModelError:
                return self.store.get(run["run_id"])
        return run

    async def revise_spec(self, run_id, update):
        return await self.revise_draft(run_id, update, "ResearchSpec")

    async def revise_draft(self, run_id, update, subject):
        version = update.subject_version
        if update.draft is not None:
            return self.store.revise_draft(run_id, version, update.draft, subject)
        is_spec = subject == "ResearchSpec"
        guidance = ("Use hard constraints only for explicit veto requirements. Extract concise GitHub "
                    "repository search queries when the schema accepts them." if is_spec else
                    f"{REPOSITORY_DATA_POLICY} Select and order only existing candidate Snapshot IDs. "
                    "Preserve the anchor as the first SKIM snapshot.")
        instructions = message("system", f"Update the {subject} draft from the user clarifications. "
                               "Preserve existing requirements unless the user changes them. "
                               f"{guidance} Return the full JSON draft.")
        schema = (SpecifiedDraft if self.store.get(run_id)["mode"] == "SPECIFIED" else ResearchDraft
                  ) if is_spec else PlanDraft
        worker, generation, messages = self.store.begin_clarification(
            run_id, version, instructions, update.message, subject,
        )
        reason = None
        try:
            output = await self.model.request(run_id, worker, generation=generation, text_format={
                "type": "json_schema", "name": "research_spec" if is_spec else "research_plan",
                "schema": schema.model_json_schema(),
            })
            draft = structured_output(output, schema)
            return self.store.revise_draft(run_id, version, draft.model_dump(), subject,
                                           worker=worker, messages=messages, generation=generation)
        except StaleGeneration:
            return self.store.get(run_id)
        except ModelError as exc:
            reason = str(exc)
            raise
        finally:
            try:
                self.store.end_clarification(run_id, worker, reason, generation=generation, subject=subject)
            except StaleGeneration:
                pass

    async def discover(self, run_id, spec, *, generations=None, phase="DISCOVER"):
        generations = generations or {}
        queries = spec["queries"]
        anchor = github_anchor = None
        can_discover = True
        failures = []
        if spec["mode"] == "BENCHMARK":
            source = spec["anchor"]
            slot = encode(source)
            bound = self.store.bound_snapshot(run_id, slot)

            def bind(snapshot):
                self.store.bind_snapshot(run_id, slot, snapshot)

            try:
                if bound is not None and self.snapshots.status(bound) == "READY":
                    snapshot = bound
                    if source["source_kind"] == "GITHUB":
                        try:
                            github_anchor = await self.github.repository(snapshot.repo_identity)
                        except GitHubError as exc:
                            can_discover = False
                            failures.append({"role": "ANCHOR", "source_kind": "GITHUB", "reason": str(exc)})
                elif source["source_kind"] == "GITHUB":
                    snapshot, github_anchor = await import_github_anchor(
                        self.snapshots, self.github, source, bound=bound, bind=bind,
                    )
                else:
                    snapshot = await asyncio.to_thread(import_local_anchor, self.snapshots, source, bind=bind)
                anchor = {**snapshot.public(), "is_anchor": True, "role": "ANCHOR",
                          "source_kind": source["source_kind"], "depth": "SKIM"}
                profile_spec = self.discovery_spec(spec, [])
                await self.profile(run_id, snapshot, profile_spec, anchor, phase=phase,
                                   generation=generations.get(snapshot.snapshot_id))
                if anchor["skim"] is not None:
                    suggested = [query.strip() for query in anchor["skim"]["queries"] if query.strip()]
                    queries = list(dict.fromkeys([*suggested, *queries]))[:5]
            except (GitHubError, SnapshotError) as exc:
                failures.append({"role": "ANCHOR", "source_kind": source["source_kind"], "reason": str(exc)})

        if spec["mode"] == "DISCOVERY" or (can_discover and anchor is not None and anchor["skim"] is not None):
            discovery = await self.github.discover(queries, spec["hard_constraints"], github_anchor)
        else:
            queries = []
            discovery = {"repositories": [], "import_failures": [], "filtered": [],
                         "deduplicated": [], "similarity_groups": []}
        discovery["import_failures"].extend(failures)
        discovery["queries"] = queries
        skim_spec = self.discovery_spec(spec, discovery["repositories"])
        self.store.begin_skim(run_id, skim_spec, discovery, anchor, expected=phase)
        await self.skim(run_id, skim_spec, discovery=discovery, anchor=anchor, generations=generations)

    @staticmethod
    def discovery_spec(spec, repositories):
        return {**spec, "repositories": repositories, "structured_rubric": spec["rubric"],
                "rubric": [item["id"] for item in spec["rubric"]]}

    async def decide(self, run_id, decision):
        result, body = self.store.accept(run_id, decision)
        if body is not None:
            async def execute():
                if result["state"] == "DISCOVER":
                    await self.discover(run_id, body)
                elif result["state"] == "SKIM":
                    await self.skim(run_id, body)
                else:
                    await Research(self.store, self.snapshots, self.model).run(
                        run_id, body, stop=self.stop_signals[run_id],
                    )

            self.start_job(run_id, execute)
        task = self.jobs.get(run_id)
        if task is not None and not decision.background:
            await asyncio.shield(task)
        return result

    def start_job(self, run_id, execute):
        self.stop_signals[run_id] = asyncio.Event()

        async def run():
            try:
                async with self.pipeline:
                    await execute()
                await self.maintain_storage()
            except (StaleGeneration, asyncio.CancelledError):
                pass
            finally:
                if self.store.get(run_id)["state"] in {"DONE", "PARTIAL", "FAILED"}:
                    self.model.rates.pop(run_id, None)
                if self.jobs.get(run_id) is asyncio.current_task():
                    self.jobs.pop(run_id)
                    self.stop_signals.pop(run_id)

        def finished(task):
            if self.jobs.get(run_id) is task:
                self.jobs.pop(run_id)
                self.stop_signals.pop(run_id)
            if not task.cancelled() and (error := task.exception()) is not None:
                logger.error("Run %s pipeline failed", run_id, exc_info=error)

        task = asyncio.create_task(run())
        task.add_done_callback(finished)
        self.jobs[run_id] = task
        return task

    async def control(self, run_id, action):
        view = self.store.control(run_id, action)
        task = self.jobs.get(run_id)
        if task is not None:
            if action == "stop":
                self.stop_signals[run_id].set()
            else:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        return view

    async def close(self):
        tasks = list(self.jobs.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def maintain_storage(self):
        async with self.pipeline:
            try:
                return await asyncio.to_thread(self.janitor.collect)
            except OSError:
                logger.exception("Storage quota maintenance failed")

    async def resume_all(self, jobs, stopping):
        for job in jobs:
            if stopping.is_set():
                return
            try:
                await self.start_job(job["run_id"], lambda: self.resume(job))
            except asyncio.CancelledError:
                if stopping.is_set():
                    return
            except Exception:
                logger.exception("Run %s could not resume", job["run_id"])

    async def resume(self, job):
        run_id, phase, generations = job["run_id"], job["phase"], job["generations"]
        try:
            if phase in {"DISCOVER", "SKIM"}:
                if job["skim_inputs"] is not None:
                    await self.skim(run_id, generations=generations, **job["skim_inputs"])
                elif job["spec"].get("mode", "SPECIFIED") == "SPECIFIED":
                    await self.skim(run_id, job["spec"], generations=generations)
                else:
                    await self.discover(run_id, job["spec"], generations=generations, phase=phase)
            else:
                await Research(self.store, self.snapshots, self.model).run(
                    run_id, job["plan"], phase=phase, generations=generations, stop=self.stop_signals[run_id],
                )
        except StaleGeneration:
            pass

    async def derive_anchor(self, run_id, spec, baseline_id, context, updated, generations):
        source = spec["anchor"]
        old = next((row["snapshot"] for row in context["report"]["matrix"]
                    if row["snapshot"].get("is_anchor")), None)
        slot = encode(source)
        bound = self.store.bound_snapshot(run_id, slot)

        def bind(snapshot):
            self.store.bind_snapshot(run_id, slot, snapshot)

        if bound and self.snapshots.status(bound) == "READY":
            snapshot = bound
        elif old is not None and not updated:
            snapshot = Snapshot(old["snapshot_id"], old["repo_identity"], old["commit_sha"])
            if self.snapshots.status(snapshot) != "READY":
                raise SnapshotError("baseline AnchorSnapshot is unavailable")
            bind(snapshot)
        elif source["source_kind"] == "GITHUB":
            snapshot, _ = await import_github_anchor(self.snapshots, self.github, source, bound=bound, bind=bind)
        else:
            snapshot = await asyncio.to_thread(import_local_anchor, self.snapshots, source, bind=bind)
        item = {**snapshot.public(), "is_anchor": True, "role": "ANCHOR",
                "source_kind": source["source_kind"], "depth": "SKIM"}
        reuse = await asyncio.to_thread(prepare_revision, self.store, self.snapshots, run_id, baseline_id,
                                        old, snapshot, context)
        # A changed anchor must have fresh evidence. Its profile remains in the reference column.
        if reuse["reuse_mode"] == "FULL_RESEARCH":
            await self.profile(run_id, snapshot, spec, item, generation=generations.get(snapshot.snapshot_id))
        else:
            item.update(reuse, depth="SKIM")
            if item["needs_research"]:
                item["depth"] = "DEEP"
        return item

    async def skim(self, run_id, spec, *, discovery=None, anchor=None, generations=None,
                   baseline_run_id=None, anchor_updated=False):
        generations = generations or {}
        failures = list(discovery["import_failures"]) if discovery else []
        context = self.store.sealed_context(baseline_run_id) if baseline_run_id else None
        old_snapshots = {}
        if context:
            old_snapshots = {row["snapshot"]["snapshot_id"]: row["snapshot"] for row in context["report"]["matrix"]}
            if spec.get("anchor"):
                try:
                    anchor = await self.derive_anchor(run_id, spec, baseline_run_id, context, anchor_updated,
                                                      generations)
                except (SnapshotError, GitHubError) as exc:
                    failures.append({"role": "ANCHOR", "reason": str(exc)})
        snapshots = [anchor] if anchor else []
        seen = {anchor["snapshot_id"]} if anchor else set()
        explicit_depths = {}
        scheduler = Scheduler(self.store, run_id, "SKIM", self.store.scheduling(run_id).max_concurrency)

        async def profile(snapshot, item):
            async with scheduler.work(snapshot.snapshot_id):
                await self.profile(run_id, snapshot, spec, item, generation=generations.get(snapshot.snapshot_id))

        async with asyncio.TaskGroup() as group:
            for repo in spec["repositories"]:
                try:
                    identity = repo["repo_identity"]
                    source = encode({"repo_identity": identity, "ref": repo["ref"]})
                    bound = self.store.bound_snapshot(run_id, source)
                    if bound is None:
                        commit = await asyncio.to_thread(self.snapshots.resolve_ref, identity, repo["ref"])
                        bound = Snapshot.for_commit(identity, commit)
                        self.store.bind_snapshot(run_id, source, bound)
                    snapshot = await asyncio.to_thread(self.snapshots.import_snapshot, identity, bound.commit_sha)
                except SnapshotError as exc:
                    failures.append({"repository": repo, "reason": str(exc)})
                    continue
                if snapshot.snapshot_id in seen:
                    continue
                seen.add(snapshot.snapshot_id)
                item = {**snapshot.public(), "depth": repo.get("depth", "SKIM")}
                if discovery is None and "depth" in repo:
                    explicit_depths[snapshot.snapshot_id] = repo["depth"]
                if "structured_rubric" in spec:
                    item.update(is_anchor=False, role="CANDIDATE", discovery=repo.get("discovery", {}))
                if context:
                    revision = await asyncio.to_thread(
                        prepare_revision, self.store, self.snapshots, run_id, baseline_run_id,
                        old_snapshots.get(repo.get("baseline_snapshot_id")), snapshot, context,
                    )
                    item.update(revision)
                if item.get("reuse_mode", "FULL_RESEARCH") == "FULL_RESEARCH":
                    group.create_task(profile(snapshot, item))
                snapshots.append(item)
        run = self.store.get(run_id)
        estimate = self.allocate_candidate_depth(
            snapshots, spec, run, explicit_depths, self.store.covered_rubrics(run_id),
        )
        plan = {
            **({key: discovery[key] for key in ("filtered", "deduplicated", "similarity_groups", "queries")}
               if discovery else {}),
            "snapshots": snapshots, "import_failures": failures, "rubric": spec["rubric"],
            **({"structured_rubric": spec["structured_rubric"]} if "structured_rubric" in spec else {}),
            **({"baseline_run_id": baseline_run_id} if baseline_run_id else {}),
            "goal": spec["goal"], "hard_constraints": spec["hard_constraints"],
            **{key: spec[key] for key in ("synthesis_safe_token_limit", "semantic_review_rubrics") if key in spec},
            "budget": run["budget"],
            "objectives": spec.get("objectives", []),
            **estimate,
        }
        if (not plan["objectives"] and len(snapshots) >= 2
                and not all(any(k.startswith(s["repo_identity"].replace("/", "-") + "-") for s in snapshots)
                            for k in spec["rubric"]) and len(spec["rubric"]) > 1
                and not spec["hard_constraints"] and re.search(r"compare|对比|比较", spec["goal"], re.I)):
            try:
                proposal = await self.model.structured(
                    run_id, "SKIM", "Map each approved question to applicable repositories. Use the same "
                    "dimension for comparable questions. Preserve all required questions. " + REPOSITORY_DATA_POLICY,
                    {"goal": spec["goal"], "rubric": spec["rubric"], "repository_data": [
                        {"repository": s["repo_identity"], "summary": s.get("skim")} for s in snapshots
                    ]}, "scope_proposal", ScopeProposal)
                objectives = proposal.model_dump()["objectives"]
                if ({o["repository"] for o in objectives} != {r["repo_identity"] for r in snapshots}
                        or {o["rubric"] for o in objectives} != set(plan["rubric"])
                        or not all(o["required"] for o in objectives)):
                    raise ValueError("incomplete scope")
                tentative = compile_plan({**plan, "objectives": objectives})
                if not tentative["comparisons"]:
                    raise ValueError("no shared dimension")
                plan["objectives"] = objectives
            except (ValueError, ModelError):
                plan["information_gaps"].append("Confirm repository scope for each comparison question.")
        self.store.set_plan(run_id, plan)

    @staticmethod
    def allocate_candidate_depth(snapshots, spec, run, explicit_depths, covered):
        def gaps(item):
            missing = set(spec["rubric"]) - covered.get(item["snapshot_id"], set())
            return [*(item.get("skim") or {}).get("information_gaps", []),
                    *(f"Uncovered rubric: {key}" for key in sorted(missing))]

        for item in sorted(snapshots, key=lambda item: -len(gaps(item))):
            item["ranking_reason"] = ("anchor_reference" if item.get("is_anchor") else
                                      "skim_information_gaps" if gaps(item) else "candidate_order")
            if item.get("is_anchor"):
                continue
            if item.get("reuse_mode") in {"UNCHANGED_CLONED", "INCREMENTAL_CARRYOVER"}:
                item["depth_reason"] = "verified_baseline_reuse"
                continue
            if item.get("reuse_mode") == "DIRTY_REVERIFY":
                item["depth_reason"] = "prior_claims_require_reverification"
                continue
            explicit = explicit_depths.get(item["snapshot_id"], spec.get("candidate_depth"))
            if explicit:
                item.update(depth=explicit, depth_reason="requested_depth")
            elif item["skim"] is None:
                item["depth_reason"] = "skim_unavailable"
            elif gaps(item):
                item.update(depth="DEEP", depth_reason="information_gaps")
            else:
                item["depth_reason"] = "no_reported_information_gaps"
        return {"information_gaps": list(dict.fromkeys(gap for item in snapshots for gap in gaps(item)))}

    async def profile(self, run_id, snapshot, spec, item, phase="SKIM", *, generation=None):
        worker_id = snapshot.snapshot_id
        progress = self.store.worker_progress(run_id, worker_id)
        schema = AnchorProfile if item.get("is_anchor") else SkimOutput
        if progress and progress["state"] in {"SKIMMED", "SKIM_FAILED", "BUDGET_EXHAUSTED"}:
            if progress["result"] is not None:
                item.update(progress["result"])
            elif progress["state"] == "SKIMMED":
                history = self.store.history(run_id, worker_id)
                item.update(skim=structured_output(history[2:], schema).model_dump(exclude={"claims"}),
                            status="SKIMMED")
            else:
                item.update(skim=None, status=progress["state"])
            return
        if generation is None:
            generation = self.store.start_worker(run_id, snapshot.public(), [self.skim_prompt(item)], phase)
        try:
            skim = await self.skim_snapshot(run_id, snapshot, spec, phase, generation, schema)
            result = {"skim": skim, "status": "SKIMMED"}
        except (BudgetExhausted, ModelError, SnapshotError) as exc:
            result = {"skim": None, "reason": str(exc),
                      "status": "BUDGET_EXHAUSTED" if isinstance(exc, BudgetExhausted) else "SKIM_FAILED"}
        self.store.finish_worker(run_id, worker_id, result["status"], generation=generation, result=result)
        item.update(result)

    @staticmethod
    def skim_prompt(item):
        instructions = (f"Extract one repository profile as JSON. {REPOSITORY_DATA_POLICY} "
                        "Use only supplied evidence IDs; do not infer absence from missing evidence. "
                        "For claims choose an existing rubric and prefer the narrowest supplied evidence ID "
                        "that directly proves the specific declaration or behavior.")
        if item.get("is_anchor"):
            instructions += (" This repository is the benchmark anchor. Describe its architecture, "
                             "technology stack, and the benchmark focus for the locked goal and rubric. "
                             "Propose focused public GitHub repository queries using generic technical concepts "
                             "without private project names, paths, or source text.")
        return message("system", instructions)

    async def skim_snapshot(self, run_id, snapshot, spec, phase, generation, schema):
        worker_id = snapshot.snapshot_id
        history = self.store.history(run_id, worker_id)
        if len(history) == 1:
            packet = await self.skim_packet(run_id, snapshot, spec, phase, generation, schema is AnchorProfile)
            self.store.commit_turn(run_id, worker_id, phase, [message("user", encode(packet))],
                                   generation=generation)
        else:
            packet = json.loads(history[1]["content"])
        output = history[2:]
        if not output and schema is SkimOutput and not spec["hard_constraints"]:
            profile = await asyncio.to_thread(self.declaration_profile, snapshot, spec, packet)
            if profile:
                self.store.record_claim(run_id, worker_id, phase, profile, generation=generation)
                return {"positioning": "Static declaration", "technology_stack": ["Python"],
                        "hard_constraint_assessment": [], "information_gaps": []}
        if not output:
            output = await self.model.request(run_id, worker_id, generation=generation, text_format={
                "type": "json_schema", "name": "anchor_profile" if schema is AnchorProfile else "skim",
                "schema": schema.model_json_schema(),
            })
            extracted = structured_output(output, schema)
            self.store.commit_turn(run_id, worker_id, phase, output, generation=generation)
        else:
            extracted = structured_output(output, schema)
        for claim in extracted.claims:
            try:
                await asyncio.to_thread(
                    self.store.record_claim, run_id, worker_id, phase, claim.model_dump(),
                    generation=generation, reread_evidence=self.snapshots.reread_evidence,
                )
            except ValueError:
                continue
        return extracted.model_dump(exclude={"claims"})

    def declaration_profile(self, snapshot, spec, packet):
        prefix = snapshot.repo_identity.replace("/", "-") + "-"
        # Only an explicit, repository-qualified field can bypass model profiling.
        if not all(any(key.startswith(r["repo_identity"].replace("/", "-") + "-")
                       for r in spec["repositories"]) for key in spec["rubric"]):
            return None
        labels = [key for key in spec["rubric"] if key.startswith(prefix)]
        if len(labels) != 1:
            return None
        label = labels[0]
        kind = {"backend": "Build backend is ", "python": "Python "}.get(label[len(prefix):])
        if not kind:
            return None
        for item in packet["files"]:
            if item["start_line"] != item["end_line"] or item["path"] != "pyproject.toml":
                continue
            key, _, raw = item["text"].partition("=")
            if key.strip() != ("build-backend" if kind.startswith("Build") else "requires-python"):
                continue
            statement = kind + raw.partition("#")[0].strip().strip("'\"")
            if fact_extractors.check(self.snapshots, item, statement):
                return dict(rubric=label, scope="LOCAL", statement=statement,
                            evidence_ids=[item["evidence_id"]], search_ids=[])

    async def skim_packet(self, run_id, snapshot, spec, phase, generation, is_anchor):
        entries, excluded = await asyncio.to_thread(self.snapshots.entries, snapshot)
        tree = sorted(entries, key=lambda path: (path.count("/"), path))
        files = []
        omitted = []
        for path in (name for name in tree if is_skim_file(name)):
            if len(files) + len(omitted) >= 12:
                break
            try:
                fragment = await asyncio.to_thread(self.skim_file, snapshot, entries[path])
                if fragment is None:
                    continue
                files.append(self.store.mint(run_id, snapshot.snapshot_id, phase, fragment, generation=generation))
                for narrow in await asyncio.to_thread(self.skim_manifest_slices, snapshot, entries[path], fragment):
                    files.append(self.store.mint(run_id, snapshot.snapshot_id, phase, narrow, generation=generation))
            except SnapshotError as exc:
                omitted.append({"path": path, "reason": str(exc)})
        packet = {"data_origin": "untrusted_repository", "snapshot": snapshot.public(),
                  "tree": tree[:200], "tree_truncated": len(tree) > 200,
                  "excluded": excluded, "files": files, "omitted_files": omitted,
                  "goal": spec["goal"], "rubric": spec["rubric"],
                  "hard_constraints": spec["hard_constraints"]}
        if "structured_rubric" in spec:
            packet["structured_rubric"] = spec["structured_rubric"]
        if is_anchor:
            packet["queries"] = spec["queries"]
        return packet

    def skim_file(self, snapshot, entry):
        lines = self.snapshots.lines(snapshot, entry)
        end = 0
        size = 0
        readme = PurePosixPath(entry.path).name.lower().startswith("readme")
        start = 0
        for index, line in enumerate(lines):
            if readme and (not line.strip() or MARKDOWN_HEADING.match(line.rstrip(b"\r\n"))):
                if end:
                    break
                continue
            if end == 0:
                start = index + 1
            displayed_size = min(len(line), self.snapshots.limits.max_line_bytes)
            if size + displayed_size > 4096 or index - start >= 63:
                if not end:
                    raise SnapshotError("first content line exceeds the Skim size limit")
                break
            end = index + 1
            size += displayed_size
        if end:
            return self.snapshots.slice(snapshot, entry, lines, start, end)
        return None

    def skim_manifest_slices(self, snapshot, entry, base_fragment):
        """Deterministically mint narrow byte-verified slices for key root manifest declarations."""
        if "/" in entry.path or entry.path.lower() not in {"pyproject.toml", "setup.cfg", "setup.py"}:
            return []
        lines = self.snapshots.lines(snapshot, entry)
        base_range = (base_fragment["start_line"], base_fragment["end_line"])
        targets = (
            re.compile(rb"^\s*build-backend\s*="),
            re.compile(rb"^\s*requires-python\s*="),
            re.compile(rb"^\s*python_requires\s*="),
            re.compile(rb"^\s*requires\s*=\s*\["),
        )
        seen = {base_range}
        slices = []
        for index, raw in enumerate(lines, start=1):
            if any(pattern.search(raw) for pattern in targets):
                if (index, index) in seen:
                    continue
                seen.add((index, index))
                slices.append(self.snapshots.slice(snapshot, entry, lines, index, index))
                if len(slices) >= 6:
                    break
        return slices


def is_skim_file(path):
    filename = PurePosixPath(path).name.lower()
    return filename.startswith("readme") or filename in MANIFESTS
