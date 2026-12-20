from fnmatch import fnmatchcase
from pathlib import PurePosixPath
import re

from .fact_extractors import VERSION
from .snapshot_store import Snapshot, SnapshotError, is_authoritative_path


ENTRY_AND_CONFIG = (
    "requirements*.txt", "pipfile*", "tsconfig*.json", ".env*", "config*", "settings*",
    "main.*", "index.*", "app.*", "cli.*", "dockerfile*", "*.lock", "*lock.json",
    "manage.py", "bootstrap.*", "entrypoint.*", "*.config.*", "compose*.y*ml", ".gitmodules",
    "gemfile*", "build.gradle*", "gradle.properties", "webpack*", "vite.config.*",
)


def global_path(path):
    parts = PurePosixPath(path.lower()).parts
    return (is_authoritative_path(path) or bool({"config", "configs", "settings"} & set(parts[:-1]))
            or any(fnmatchcase(parts[-1], pattern) for pattern in ENTRY_AND_CONFIG))


def dirty_lead(claim, references, changed, read_set, global_change):
    paths = sorted({item["path"] for item in references})
    changed_set = set(changed)
    direct = sorted(set(paths) & changed_set)
    directories = {PurePosixPath(path).parent for path in paths}
    imports = set(re.findall(
        r"(?:\b(?:import|from|require|use)\s*\(?[ \"']*)([a-zA-Z_]\w*)",
        "\n".join(item["text"] for item in references),
    ))
    dependencies = [path for path in changed if PurePosixPath(path).stem in imports]
    nearby = [path for path in changed if PurePosixPath(path).parent in directories]
    previously_read = sorted(changed_set & read_set)
    if direct:
        priority, focus, reason = 0, direct, "referenced_path_changed"
    elif dependencies:
        priority, focus, reason = 1, dependencies, "dependency_path_changed"
    elif nearby:
        priority, focus, reason = 2, nearby, "nearby_path_changed"
    elif previously_read:
        priority, focus, reason = 3, previously_read, "previous_read_changed"
    elif global_change:
        priority, focus, reason = 4, [path for path in changed if global_path(path)], "entry_or_configuration_changed"
    else:
        priority, focus, reason = 5, changed, "claim_requires_reverification"
    return {
        "baseline_claim_id": claim["claim_id"], "rubric": claim["rubric"], "scope": claim["scope"],
        "statement": claim["statement"], "path": paths[0] if paths else None, "evidence_paths": paths[:10],
        "focus_paths": focus[:20], "priority": priority, "reason": reason,
    }


def prepare_revision(store, snapshots, run_id, baseline_id, old_item, snapshot, context):
    progress = store.worker_progress(run_id, snapshot.snapshot_id)
    if progress and progress["result"] and "reuse_mode" in progress["result"]:
        return progress["result"]
    if old_item is None or old_item["skim"] is None or old_item["repo_identity"] != snapshot.repo_identity:
        return {"reuse_mode": "FULL_RESEARCH"}
    old = Snapshot(old_item["snapshot_id"], old_item["repo_identity"], old_item["commit_sha"])
    same = old == snapshot
    changed = []
    if not same:
        try:
            if snapshots.status(old) != "READY":
                snapshots.import_snapshot(old.repo_identity, old.commit_sha)
            changed = snapshots.changed_paths(old, snapshot)
        except SnapshotError as exc:
            return {"reuse_mode": "FULL_RESEARCH", "depth": "DEEP", "reuse_reason": str(exc)}
    evidence = {key: item for key, item in context["evidence"].items() if item["snapshot_id"] == old.snapshot_id}
    claims = [item for item in context["claims"].values() if item["snapshot_id"] == old.snapshot_id]
    global_change = any(global_path(path) for path in changed)
    read_set = {item["path"] for item in evidence.values()}
    carried, dirty, verified = [], [], {}
    for claim in claims:
        sources = [evidence[key] for key in claim["evidence_ids"] if key in evidence]
        eligible = claim.get("verification", {}).get("version") == VERSION and claim["status"] == "SUPPORTED" and (
            same or (claim["scope"] == "LOCAL" and not global_change and not set(changed) & read_set and not claim.get("search_ids"))
        )
        if eligible and sources and len(sources) == len(claim["evidence_ids"]):
            try:
                for item in sources:
                    key = item["evidence_id"]
                    if key not in verified:
                        snapshots.reread_evidence({**item, **snapshot.public()})
                        verified[key] = {**item, **snapshot.public()}
            except SnapshotError:
                eligible = False
        else:
            eligible = False
        if eligible:
            carried.append(claim)
        elif not same or claim["status"] == "SUPPORTED":
            dirty.append(dirty_lead(claim, sources, changed, read_set, global_change))
    dirty.sort(key=lambda item: (item["priority"], item["baseline_claim_id"]))
    if not same and not carried and not dirty:
        return {"reuse_mode": "FULL_RESEARCH"}
    result = {
        "status": "SKIMMED",
        "reuse_mode": "DIRTY_REVERIFY" if dirty else "UNCHANGED_CLONED" if same else "INCREMENTAL_CARRYOVER",
        "depth": "DEEP" if dirty else old_item["depth"],
        "inherited_claim_count": len(carried),
        "needs_research": bool(dirty),
        "changed_paths": changed[:100],
        "dirty_leads": dirty,
        "skim": old_item["skim"] if same else {
            "information_gaps": [item["rubric"] for item in dirty],
        },
    }
    store.inherit_findings(run_id, baseline_id, snapshot, carried, verified, result)
    return result
