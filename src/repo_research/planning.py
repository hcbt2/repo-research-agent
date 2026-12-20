"""Compile the scope visible at approval. Online code never loads evaluation data."""
from collections import defaultdict
from graphlib import TopologicalSorter
from hashlib import sha256


def validate(tasks):
    graph = {t["task_id"]: set(t["depends_on"]) for t in tasks}
    if len(graph) != len(tasks) or any(deps - graph.keys() for deps in graph.values()):
        raise ValueError("duplicate task ID or missing dependency")
    list(TopologicalSorter(graph).static_order())
    owners = {t["task_id"]: t.get("snapshot_id", t.get("repository")) for t in tasks}
    workers = defaultdict(set)
    for key, dependencies in graph.items():
        workers[owners[key]].update(owners[k] for k in dependencies if owners[k] != owners[key])
    list(TopologicalSorter(workers).static_order())


def compile_plan(plan, version=1):
    rows, labels = plan["snapshots"], plan["rubric"]
    scopes = plan.get("objectives", [])
    hard = plan["hard_constraints"] if isinstance(plan["hard_constraints"], list) else []
    hard = set(hard) | {x["id"] for x in plan.get("structured_rubric", []) if x["kind"] == "HARD_CONSTRAINT"}
    tasks = []
    by_dimension = defaultdict(list)
    descriptions = {x["id"]: x.get("description") for x in plan.get("structured_rubric", [])}
    for row in rows:
        sid, repo = row["snapshot_id"], row["repo_identity"]
        for label in labels:
            if row.get("is_anchor") and label in hard:
                continue
            defined = [o for o in scopes if o["rubric"] == label]
            if defined and label not in hard:
                matches = [o for o in defined if o["repository"] == repo]
                if not matches:
                    continue
                if len(matches) != 1:
                    raise ValueError("ambiguous repository objective")
                task = {**matches[0], "snapshot_id": sid}
            else:
                owners = [r["repo_identity"] for r in rows
                          if label.startswith(r["repo_identity"].replace("/", "-") + "-")]
                if owners and repo not in owners and label not in hard:
                    continue
                dimension = label
                if owners:
                    suffix = label.removeprefix(repo.replace("/", "-") + "-")
                    dimension = {"backend": "build_backend", "python": "requires_python"}.get(suffix, suffix)
                task = dict(task_id=sha256(f"{sid}:{label}".encode()).hexdigest()[:20],
                            snapshot_id=sid, rubric=label, dimension=dimension, required=True,
                            objective=descriptions.get(label) or label, depends_on=[],
                            completion_criteria=["Verify against bound source evidence"])
            if any(t["snapshot_id"] == sid for t in by_dimension[task["dimension"]]):
                raise ValueError("ambiguous dimension for snapshot")
            tasks.append(task)
            by_dimension[task["dimension"]].append(task)
    validate(tasks)
    comparisons = [dict(dimension=key, requires=[t["task_id"] for t in group], required=True)
                   for key, group in by_dimension.items() if len(group) >= 2 and (len(rows) == 2 or scopes)
                   and all(t["required"] and t["rubric"] not in hard for t in group)]
    return dict(plan_version=version, tasks=tasks, comparisons=comparisons)


def bind(plan, claim):
    if "tasks" not in plan:
        return True
    for task in plan["tasks"]:
        if (task["snapshot_id"] == claim["snapshot_id"] and task["rubric"] == claim["rubric"]
                and claim.get("task_id") in (None, task["task_id"])):
            claim.update(task_id=task["task_id"], dimension=task["dimension"])
            return True
    return False


def custom_criteria(task):
    criteria = task.get("completion_criteria", [])
    if criteria in (["Cite direct source evidence"], ["Verify against bound source evidence"]):
        return []
    return criteria


def required_comparisons(plan, verdicts):
    missing = []
    for group in plan.get("comparisons", []):
        if not group["required"]:
            continue
        required = set(group["requires"])
        sides = {t["snapshot_id"]: t["task_id"] for t in plan["tasks"] if t["task_id"] in required}
        covered = set()
        for v in verdicts:
            if (v["status"] == "SUPPORTED" and v["rubric"] == group["dimension"]
                    and v["kind"] in {"COMPARISON", "ANCHOR_GAP"}):
                covered.update(sides[s["snapshot_id"]] for s in v["sides"]
                               if s["snapshot_id"] in sides and s["claim_ids"] and s["evidence_ids"])
        if required - covered:
            missing.append({**group, "missing_task_ids": sorted(required - covered)})
    return missing


def outcomes(plan, claims):
    tasks = plan.get("tasks", [])
    by_id = {t["task_id"]: t for t in tasks}
    states, details = {}, {}
    for key in TopologicalSorter({k: t["depends_on"] for k, t in by_id.items()}).static_order():
        task = by_id[key]
        matches = [c for c in claims if c.get("task_id") == key]
        blocked = [k for k in task["depends_on"] if states[k] != "SATISFIED"]
        if blocked:
            for claim in matches:
                claim.update(status="INSUFFICIENT", review_notes="Unverified prerequisite")
        supported = [c for c in matches if c["status"] == "SUPPORTED"]
        met = {i for c in supported for i in c.get("met_criteria", [])}
        missing = [text for i, text in enumerate(custom_criteria(task), 1) if i not in met]
        states[key] = ("BLOCKED" if blocked else "SATISFIED" if supported and not missing
                       else "UNVERIFIED" if matches else "UNANSWERED")
        details[key] = dict(status=states[key], blocked_by=blocked, missing_criteria=missing,
                            claim_ids=[c["claim_id"] for c in supported])
    return [{**t, **details[t["task_id"]]} for t in tasks]
