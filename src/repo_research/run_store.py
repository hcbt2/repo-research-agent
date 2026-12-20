from contextlib import contextmanager
from hashlib import sha256
import json
from pathlib import Path
import re
import sqlite3
import time
from uuid import uuid4

from . import tracing, planning
from .contracts import Conflict, ContextOptions, PlanDraft, ResearchDraft, RunInput, SchedulingOptions, SpecifiedDraft
from .snapshot_store import EXCLUDED_REASONS, Snapshot, SnapshotError, is_authoritative_path


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


MODEL_PHASES = {"WAIT_SPEC", "DISCOVER", "SKIM", "WAIT_PLAN", "RESEARCH", "VERIFY", "SYNTHESIZE"}


def new_id():
    return uuid4().hex


def is_complete_zero_hit(result):
    coverage = result.get("coverage")
    excluded = result.get("excluded_summary")
    if not isinstance(coverage, dict) or not isinstance(excluded, dict):
        return False
    blobs, files = coverage.get("scanned_blobs"), coverage.get("scanned_files")
    return (
        result.get("complete") is True and "next_cursor" in result and result["next_cursor"] is None
        and result.get("hits") == [] and result.get("total_hits") == 0
        and bool(result.get("query")) and isinstance(result.get("path_prefix"), str)
        and coverage.get("path_prefix") == result["path_prefix"]
        and type(blobs) is int and type(files) is int and 0 < blobs <= files
        and excluded.keys() == set(EXCLUDED_REASONS)
        and all(type(count) is int and count == 0 for count in excluded.values())
    )


TERMINAL_RUNS = ("DONE", "PARTIAL", "FAILED")
ACTIVE_WORKERS = ("DISCOVER", "SKIM", "RESEARCH")
PLAN_LIMITS = ("budget_micro", "verify_floor_micro", "synthesize_floor_micro", "token_limit")


class StaleGeneration(Conflict):
    pass


class ReservationBusy(Exception):
    pass


class RunStore:
    def __init__(self, directory: Path):
        directory.mkdir(parents=True, exist_ok=True)
        self.path = directory / "runs.sqlite3"
        with self.transaction() as db:
            db.executescript("""
                PRAGMA journal_mode = WAL;
                CREATE TABLE IF NOT EXISTS settings (id INTEGER PRIMARY KEY, budget_micro INTEGER);
                CREATE TABLE IF NOT EXISTS sessions (id TEXT PRIMARY KEY);
                CREATE TABLE IF NOT EXISTS runs (
                    id TEXT PRIMARY KEY, session_id TEXT NOT NULL REFERENCES sessions(id),
                    state TEXT NOT NULL, spec TEXT NOT NULL, price_book TEXT NOT NULL,
                    budget_micro INTEGER NOT NULL, verify_floor_micro INTEGER NOT NULL,
                    synthesize_floor_micro INTEGER NOT NULL, token_limit INTEGER NOT NULL,
                    spent_micro INTEGER NOT NULL DEFAULT 0, reserved_micro INTEGER NOT NULL DEFAULT 0,
                    spent_tokens INTEGER NOT NULL DEFAULT 0, reserved_tokens INTEGER NOT NULL DEFAULT 0,
                    report TEXT
                );
                CREATE TABLE IF NOT EXISTS followups (
                    id TEXT PRIMARY KEY, run_id TEXT NOT NULL REFERENCES runs(id),
                    question TEXT NOT NULL, budget_micro INTEGER NOT NULL, token_limit INTEGER NOT NULL,
                    status TEXT NOT NULL DEFAULT 'PENDING', answer TEXT
                );
                CREATE TABLE IF NOT EXISTS followup_attempts (
                    id TEXT PRIMARY KEY, followup_id TEXT NOT NULL REFERENCES followups(id),
                    input_estimate INTEGER NOT NULL, max_output INTEGER NOT NULL,
                    reserved_micro INTEGER NOT NULL, output_estimate INTEGER NOT NULL DEFAULT 0,
                    usage TEXT, spent_micro INTEGER, spent_tokens INTEGER
                );
                CREATE INDEX IF NOT EXISTS followups_run ON followups(run_id);
                CREATE INDEX IF NOT EXISTS followup_attempts_parent ON followup_attempts(followup_id);
                CREATE TABLE IF NOT EXISTS approvals (
                    id TEXT PRIMARY KEY, run_id TEXT NOT NULL REFERENCES runs(id),
                    subject TEXT NOT NULL, subject_version INTEGER NOT NULL,
                    subject_hash TEXT NOT NULL, body TEXT NOT NULL,
                    decision_id TEXT, result TEXT, UNIQUE(run_id, subject, subject_version),
                    UNIQUE(run_id, decision_id)
                );
                CREATE TABLE IF NOT EXISTS events (
                    run_id TEXT NOT NULL REFERENCES runs(id), seq INTEGER NOT NULL,
                    type TEXT NOT NULL, body TEXT NOT NULL, PRIMARY KEY(run_id, seq)
                );
                CREATE TABLE IF NOT EXISTS workers (
                    run_id TEXT NOT NULL REFERENCES runs(id), id TEXT NOT NULL,
                    snapshot TEXT NOT NULL, history TEXT NOT NULL, state TEXT NOT NULL,
                    research_history TEXT,
                    PRIMARY KEY(run_id, id)
                );
                CREATE TABLE IF NOT EXISTS worker_context (
                    run_id TEXT NOT NULL, worker_id TEXT NOT NULL, task TEXT NOT NULL,
                    context_epoch INTEGER NOT NULL DEFAULT 0, completed_turns INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY(run_id, worker_id),
                    FOREIGN KEY(run_id, worker_id) REFERENCES workers(run_id, id)
                );
                CREATE TABLE IF NOT EXISTS checkpoints (
                    id TEXT PRIMARY KEY, run_id TEXT NOT NULL, worker_id TEXT NOT NULL,
                    context_epoch INTEGER NOT NULL, body TEXT NOT NULL,
                    UNIQUE(run_id, worker_id, context_epoch),
                    FOREIGN KEY(run_id, worker_id) REFERENCES workers(run_id, id)
                );
                CREATE TABLE IF NOT EXISTS attempts (
                    id TEXT PRIMARY KEY, run_id TEXT NOT NULL, worker_id TEXT NOT NULL,
                    input_estimate INTEGER NOT NULL, max_output INTEGER NOT NULL,
                    reserved_micro INTEGER NOT NULL, usage TEXT, spent_micro INTEGER,
                    FOREIGN KEY(run_id, worker_id) REFERENCES workers(run_id, id)
                );
                CREATE TABLE IF NOT EXISTS evidence (
                    run_id TEXT NOT NULL, worker_id TEXT NOT NULL, id TEXT NOT NULL, body TEXT NOT NULL,
                    PRIMARY KEY(run_id, id),
                    FOREIGN KEY(run_id, worker_id) REFERENCES workers(run_id, id)
                );
                CREATE TABLE IF NOT EXISTS claims (
                    run_id TEXT NOT NULL, worker_id TEXT NOT NULL, id TEXT NOT NULL, body TEXT NOT NULL,
                    PRIMARY KEY(run_id, id),
                    FOREIGN KEY(run_id, worker_id) REFERENCES workers(run_id, id)
                );
                CREATE TABLE IF NOT EXISTS search_scans (
                    id TEXT PRIMARY KEY, run_id TEXT NOT NULL, worker_id TEXT NOT NULL,
                    query TEXT NOT NULL, path_prefix TEXT NOT NULL, body TEXT NOT NULL,
                    UNIQUE(run_id, worker_id, query, path_prefix),
                    FOREIGN KEY(run_id, worker_id) REFERENCES workers(run_id, id)
                );
                CREATE TABLE IF NOT EXISTS search_results (
                    run_id TEXT NOT NULL, worker_id TEXT NOT NULL, id TEXT NOT NULL,
                    scan_id TEXT NOT NULL REFERENCES search_scans(id),
                    page_offset INTEGER NOT NULL, page_limit INTEGER NOT NULL,
                    next_offset INTEGER, body TEXT NOT NULL,
                    PRIMARY KEY(run_id, id), UNIQUE(scan_id, page_offset, page_limit),
                    FOREIGN KEY(run_id, worker_id) REFERENCES workers(run_id, id)
                );
            """)  # executescript commits first so WAL can be enabled on a new file

        with self.transaction() as db:
            self._add_column(db, "sessions", "mode", "TEXT NOT NULL DEFAULT 'SPECIFIED'")
            self._add_column(db, "approvals", "superseded", "INTEGER NOT NULL DEFAULT 0")
            self._add_column(db, "runs", "spec_messages", "TEXT NOT NULL DEFAULT '[]'")
            self._add_column(db, "runs", "plan_messages", "TEXT NOT NULL DEFAULT '[]'")
            self._add_column(db, "runs", "control", "TEXT")
            if self._add_column(db, "runs", "revision", "INTEGER NOT NULL DEFAULT 0"):
                db.execute("""
                    UPDATE runs SET revision = (SELECT COUNT(*) FROM approvals
                    WHERE run_id = runs.id AND decision_id IS NOT NULL)
                """)
            if self._add_column(db, "workers", "generation", "INTEGER NOT NULL DEFAULT 0"):
                db.execute("""
                    UPDATE workers SET generation = CASE WHEN research_history IS NULL THEN 1 ELSE 2 END
                """)
            self._add_column(db, "workers", "result", "TEXT")
            self._add_column(db, "workers", "research_started_ms", "INTEGER")
            self._add_column(db, "workers", "research_bytes", "INTEGER NOT NULL DEFAULT 0")
            if self._add_column(db, "workers", "research_done", "INTEGER NOT NULL DEFAULT 0"):
                db.execute("""
                    UPDATE workers SET research_done = 1
                    WHERE state = 'RESEARCH' AND json_array_length(research_history) > 2
                    AND json_extract(research_history, '$[#-1].type') IN ('message', 'reasoning')
                """)
            self._add_column(db, "attempts", "generation", "INTEGER NOT NULL DEFAULT 0")
            self._add_column(db, "attempts", "output_estimate", "INTEGER NOT NULL DEFAULT 0")
            self._add_column(db, "attempts", "phase", "TEXT")
            db.execute("CREATE INDEX IF NOT EXISTS attempts_worker ON attempts(run_id, worker_id, phase)")
            self._add_column(db, "runs", "skim_inputs", "TEXT")
            self._add_column(db, "runs", "baseline_run_id", "TEXT REFERENCES runs(id)")
            self._add_column(db, "events", "created_ms", "INTEGER")
            db.execute("""
                CREATE TABLE IF NOT EXISTS run_snapshots (
                    run_id TEXT NOT NULL REFERENCES runs(id), source TEXT NOT NULL,
                    snapshot TEXT NOT NULL, PRIMARY KEY(run_id, source)
                )
            """)

    @staticmethod
    def _add_column(db, table, name, declaration):
        if any(row["name"] == name for row in db.execute(f"PRAGMA table_info({table})")):
            return False
        db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {declaration}")
        return True

    @contextmanager
    def transaction(self, *, write=True):
        db = sqlite3.connect(self.path)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys = ON")
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            with db:
                yield db
        finally:
            db.close()

    def settings(self, update=None):
        with self.transaction(write=update is not None) as db:
            if update is not None:
                db.execute("INSERT OR REPLACE INTO settings VALUES (1, ?)", (update.budget_micro,))
            row = db.execute("SELECT budget_micro FROM settings WHERE id=1").fetchone()
            return {"budget_micro": row[0] if row else None}

    def create_session(self, mode="SPECIFIED"):
        session_id = new_id()
        with self.transaction() as db:
            db.execute("INSERT INTO sessions(id, mode) VALUES (?, ?)", (session_id, mode))
        return {"session_id": session_id, "mode": mode}

    def create_run(self, session_id: str, payload: RunInput):
        run_id = new_id()
        with self.transaction() as db:
            session = db.execute("SELECT mode FROM sessions WHERE id = ?", (session_id,)).fetchone()
            if session is None:
                raise KeyError(session_id)
            configured = db.execute("SELECT budget_micro FROM settings WHERE id=1").fetchone()
            cap = configured[0] if configured else None
            limits = {}
            if cap is not None:
                limits["budget_micro"] = min(payload.budget_micro, cap) if "budget_micro" in payload.model_fields_set else cap
            if payload.baseline_run_id:
                parent = self._run(db, payload.baseline_run_id)
                for key in ("budget_micro", "token_limit"):
                    if key not in payload.model_fields_set:
                        limits[key] = min(parent[key], limits.get(key, getattr(payload, key)))
            automatic = not {"verify_floor_micro", "synthesize_floor_micro"} & payload.model_fields_set
            payload = payload.model_copy(update=limits)
            payload.validate_limits()
            inputs = None
            if payload.baseline_run_id is None:
                spec = payload.spec(session["mode"])
            else:
                spec, inputs = self._derived_inputs(db, session_id, payload)
            spec["automatic_reserve"] = automatic
            state = "SKIM" if inputs is not None else "WAIT_SPEC"
            db.execute("""
                INSERT INTO runs(id, session_id, state, spec, price_book, budget_micro,
                                 verify_floor_micro, synthesize_floor_micro, token_limit, baseline_run_id, skim_inputs)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (run_id, session_id, state, encode(spec), encode(payload.price_book.model_dump()),
                  payload.budget_micro, payload.verify_floor_micro, payload.synthesize_floor_micro,
                  payload.token_limit, payload.baseline_run_id, encode(inputs) if inputs is not None else None))
            if state == "WAIT_SPEC":
                self._approval(db, run_id, "ResearchSpec", spec)
            self._event(db, run_id, state)
            return self._view(db, run_id)

    def _derived_inputs(self, db, session_id, payload):
        baseline = self._run(db, payload.baseline_run_id)
        if baseline["session_id"] != session_id or baseline["state"] not in {"DONE", "PARTIAL"}:
            raise Conflict("baseline must be a sealed Run in this Session")
        spec = json.loads(baseline["spec"])
        options = payload.model_dump(exclude_unset=True)
        mode = spec.get("mode", "SPECIFIED")
        semantic_fields = {"mode", "goal", "rubric", "hard_constraints", "queries", "candidate_depth"}
        explicitly_changed = any(options[key] != spec.get(key) for key in semantic_fields & options.keys())
        if explicitly_changed:
            fields = {"goal", "rubric", "hard_constraints", "queries", "anchor", "candidate_depth", "repositories"}
            inherited = {key: spec[key] for key in fields if key in spec}
            if options.get("mode", mode) != mode:
                inherited = {}
            replacement = RunInput.model_validate({**inherited, **options})
            return replacement.spec(mode), None
        limits = payload.model_dump(include=set(PLAN_LIMITS))
        option_fields = {*SchedulingOptions.model_fields, *ContextOptions.model_fields,
                         "semantic_review_rubrics", "synthesis_safe_token_limit"}
        limits.update({key: options[key] for key in option_fields & options.keys()})
        spec.update(limits)
        report = json.loads(baseline["report"])
        candidates = [row["snapshot"] for row in report["matrix"] if not row["snapshot"].get("is_anchor")]
        updates = {}
        for repo in payload.repositories:
            if repo.repo_identity in updates:
                raise ValueError("each candidate version update requires a distinct repository")
            updates[repo.repo_identity] = repo.model_dump(exclude_unset=True)
        if any(sum(item["repo_identity"] == identity for item in candidates) > 1 for identity in updates):
            raise ValueError("candidate version update is ambiguous for a repository with multiple snapshots")
        repositories = []
        for item in candidates:
            identity = item["repo_identity"]
            change = updates.pop(identity, {})
            repositories.append({
                "repo_identity": identity, "ref": item["commit_sha"], "depth": item["depth"],
                "baseline_snapshot_id": item["snapshot_id"], **change,
                **({"discovery": item.get("discovery", {})} if mode != "SPECIFIED" else {}),
            })
        scheduled = {item["repo_identity"] for item in repositories}
        for failure in report.get("import_failures", []):
            repository = failure.get("repository")
            if repository and repository["repo_identity"] not in scheduled:
                identity = repository["repo_identity"]
                repositories.append({**repository, **updates.pop(identity, {})})
                scheduled.add(identity)
        repositories.extend(updates.values())
        if payload.anchor is not None:
            if mode != "BENCHMARK":
                raise ValueError("only benchmark mode can update the anchor")
            spec["anchor"] = payload.anchor.model_dump()
        skim_spec = {**spec, "repositories": repositories}
        if mode == "SPECIFIED":
            spec["repositories"] = [{key: item[key] for key in ("repo_identity", "ref", "depth") if key in item}
                                    for item in repositories]
        else:
            skim_spec.update(structured_rubric=spec["rubric"], rubric=[item["id"] for item in spec["rubric"]])
        return spec, {
            "spec": skim_spec, "discovery": None, "anchor": None,
            "baseline_run_id": payload.baseline_run_id, "anchor_updated": payload.anchor is not None,
        }

    def skim_inputs(self, run_id):
        with self.transaction(write=False) as db:
            return json.loads(self._run(db, run_id)["skim_inputs"])

    @staticmethod
    def _approval(db, run_id, subject, body, version=1):
        encoded = encode(body)
        db.execute("""
            INSERT INTO approvals(id, run_id, subject, subject_version, subject_hash, body)
            VALUES (?, ?, ?, ?, ?, ?)
        """, (new_id(), run_id, subject, version, sha256(encoded.encode()).hexdigest(), encoded))

    @staticmethod
    def _event(db, event_run_id, kind, **body):
        body.setdefault("trace_id", event_run_id)
        body.setdefault("span_id", body.get("attempt_id") if kind.startswith("ATTEMPT_") else new_id())
        body.setdefault("parent_span_id", body.get("attempt_id") if not kind.startswith("ATTEMPT_") and
                        body.get("attempt_id") else tracing.parent.get() or event_run_id)
        if tracing.tasks.get():
            body.setdefault("task_ids", list(tracing.tasks.get()))
        db.execute("""
            INSERT INTO events(run_id, seq, type, body, created_ms)
            SELECT ?, COALESCE(MAX(seq), 0) + 1, ?, ?, ? FROM events WHERE run_id = ?
        """, (event_run_id, kind, encode(tracing.project(kind, body)), time.time_ns() // 1_000_000, event_run_id))

    @staticmethod
    def _run(db, run_id):
        row = db.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
        if row is None:
            raise KeyError(run_id)
        return row

    def _view(self, db, run_id):
        row = self._run(db, run_id)
        approvals = []
        approval = None
        for record in db.execute("""
            SELECT id AS approval_id, subject, subject_version, subject_hash, body, decision_id, superseded
            FROM approvals WHERE run_id = ? ORDER BY rowid
        """, (run_id,)):
            item = dict(record)
            item["body"] = json.loads(item["body"])
            item["status"] = ("SUPERSEDED" if item.pop("superseded") else
                              "ACCEPTED" if item["decision_id"] is not None else "PENDING")
            if item["status"] == "PENDING":
                approval = item
            approvals.append(item)
        spec = json.loads(row["spec"])
        return {
            "mode": spec.get("mode", "SPECIFIED"),
            "research_spec": spec if row["state"] != "WAIT_SPEC" else None,
            "run_id": row["id"], "session_id": row["session_id"], "state": row["state"],
            "baseline_run_id": row["baseline_run_id"],
            "price_book": json.loads(row["price_book"]),
            "budget": {key: row[key] for key in (
                "budget_micro", "verify_floor_micro", "synthesize_floor_micro", "token_limit",
                "spent_micro", "reserved_micro", "spent_tokens", "reserved_tokens",
            )},
            "revision": row["revision"], "approval": approval, "approvals": approvals,
            "last_event_seq": db.execute("SELECT COALESCE(MAX(seq), 0) FROM events WHERE run_id = ?",
                                         (run_id,)).fetchone()[0],
            "report": json.loads(row["report"]) if row["report"] else None,
            "followups": self._followups(db, run_id),
        }

    @staticmethod
    def _followups(db, run_id):
        return [json.loads(row["answer"]) for row in db.execute("""
            SELECT answer FROM followups WHERE run_id = ? AND answer IS NOT NULL ORDER BY rowid
        """, (run_id,))]

    def followups(self, run_id):
        with self.transaction(write=False) as db:
            self._run(db, run_id)
            return self._followups(db, run_id)

    def sealed_context(self, run_id):
        with self.transaction(write=False) as db:
            run = self._run(db, run_id)
            if run["state"] not in {"DONE", "PARTIAL"} or run["report"] is None:
                raise Conflict("a sealed report is required")
            return {
                "session_id": run["session_id"],
                "price_book": json.loads(run["price_book"]),
                "report": json.loads(run["report"]),
                "evidence": {row["id"]: json.loads(row["body"]) for row in db.execute(
                    "SELECT id, body FROM evidence WHERE run_id = ? ORDER BY rowid", (run_id,),
                )},
                "claims": {row["id"]: json.loads(row["body"]) for row in db.execute(
                    "SELECT id, body FROM claims WHERE run_id = ? ORDER BY rowid", (run_id,),
                )},
            }

    def inherit_findings(self, run_id, baseline_id, snapshot, claims, evidence, result):
        with self.transaction() as db:
            self._require(db, run_id, "SKIM")
            run = self._run(db, run_id)
            if run["baseline_run_id"] != baseline_id:
                raise Conflict("inheritance requires this Run's baseline")
            db.execute("""
                INSERT INTO workers(run_id, id, snapshot, history, state, generation, result)
                VALUES (?, ?, ?, '[]', 'SKIMMED', 1, ?)
            """, (run_id, snapshot.snapshot_id, encode(snapshot.public()), encode(result)))
            mapped_sources, mapped_searches, mapped_scans = {}, {}, {}
            for claim in claims:
                for old_id in claim["evidence_ids"]:
                    if old_id not in mapped_sources:
                        key = new_id()
                        mapped_sources[old_id] = key
                        item = {**evidence[old_id], "evidence_id": key, "run_id": run_id,
                                "inherited_from_evidence_id": old_id}
                        db.execute("INSERT INTO evidence VALUES (?, ?, ?, ?)",
                                   (run_id, snapshot.snapshot_id, key, encode(item)))
                for old_id in claim.get("search_ids", []):
                    if old_id not in mapped_searches:
                        mapped_searches[old_id] = self._inherit_search(
                            db, run_id, baseline_id, snapshot, old_id, mapped_scans,
                        )
                key = new_id()
                body = {
                    **claim, "claim_id": key, "run_id": run_id, "snapshot_id": snapshot.snapshot_id,
                    "inherited_from_claim_id": claim["claim_id"],
                    "evidence_ids": [mapped_sources[old] for old in claim["evidence_ids"]],
                    "search_ids": [mapped_searches[old] for old in claim.get("search_ids", [])],
                }
                for field in ("review_trace", "task_id", "dimension", "initial_review", "repair_count"):
                    body.pop(field, None)
                self._event(db, run_id, "CLAIM_RECORDED", snapshot_id=snapshot.snapshot_id, claim_id=key,
                            evidence_ids=body["evidence_ids"], source_run_id=baseline_id, links=[claim["claim_id"]])
                db.execute("INSERT INTO claims VALUES (?, ?, ?, ?)", (run_id, snapshot.snapshot_id, key, encode(body)))
            self._event(db, run_id, "SNAPSHOT_REVIEW_PLANNED", snapshot_id=snapshot.snapshot_id,
                        reuse_mode=result["reuse_mode"], inherited_claims=len(claims),
                        dirty_claims=len(result["dirty_leads"]))

    @staticmethod
    def _inherit_search(db, run_id, baseline_id, snapshot, old_id, scans):
        row = db.execute("""
            SELECT p.*, s.query, s.path_prefix, s.body AS scan_body
            FROM search_results p JOIN search_scans s ON s.id = p.scan_id
            WHERE p.run_id = ? AND p.id = ? AND p.worker_id = ?
        """, (baseline_id, old_id, snapshot.snapshot_id)).fetchone()
        if row is None:
            raise Conflict("source search must belong to the unchanged baseline Snapshot")
        if row["scan_id"] not in scans:
            scans[row["scan_id"]] = new_id()
            db.execute("INSERT INTO search_scans VALUES (?, ?, ?, ?, ?, ?)",
                       (scans[row["scan_id"]], run_id, snapshot.snapshot_id, row["query"],
                        row["path_prefix"], row["scan_body"]))
        scan = scans[row["scan_id"]]
        key = new_id()
        body = {**json.loads(row["body"]), "search_id": key, "run_id": run_id,
                "next_cursor": f"{scan}:{row['next_offset']}" if row["next_offset"] is not None else None}
        db.execute("INSERT INTO search_results VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                   (run_id, snapshot.snapshot_id, key, scan, row["page_offset"], row["page_limit"],
                    row["next_offset"], encode(body)))
        return key

    def get(self, run_id):
        with self.transaction(write=False) as db:
            return self._view(db, run_id)

    def control(self, run_id, action=None):
        with self.transaction(write=action is not None) as db:
            run = self._run(db, run_id)
            if action is None:
                return run["control"]
            if run["control"] == action:
                return self._view(db, run_id)
            if run["state"] in TERMINAL_RUNS or (action == "stop" and run["state"] != "RESEARCH"):
                raise Conflict(f"cannot {action} a Run in {run['state']}")
            db.execute("UPDATE runs SET control = ? WHERE id = ?", (action, run_id))
            if action == "stop":
                self._event(db, run_id, "STOP_REQUESTED")
            else:
                self._settle_pending(db, run)
                db.execute("UPDATE workers SET generation = generation + 1 WHERE run_id = ?", (run_id,))
                db.execute("UPDATE approvals SET superseded = 1 WHERE run_id = ? AND decision_id IS NULL",
                           (run_id,))
                self._event(db, run_id, "RUN_CANCELLED")
                self._transition(db, run_id, run["state"], "FAILED")
            return self._view(db, run_id)

    def trace(self, run_id, kind, **details):
        with self.transaction() as db:
            if self._run(db, run_id)["state"] not in TERMINAL_RUNS:
                self._event(db, run_id, kind, **details)

    def events(self, run_id, after=0):
        return self.event_batch(run_id, after)[0]

    def event_batch(self, run_id, after=0, limit=-1):
        with self.transaction(write=False) as db:
            state = self._run(db, run_id)["state"]
            events = [
                {"seq": row["seq"], "created_ms": row["created_ms"], "type": row["type"], **tracing.project(row["type"], json.loads(row["body"]))}
                for row in db.execute("""
                    SELECT seq, type, body, created_ms FROM events WHERE run_id = ? AND seq > ? ORDER BY seq LIMIT ?
                """, (run_id, after, limit))
            ]
            return events, state in TERMINAL_RUNS

    def telemetry(self, run_id):
        with self.transaction(write=False) as db:
            view = self._view(db, run_id)
            rows = db.execute("SELECT * FROM events WHERE run_id = ? ORDER BY seq", (run_id,)).fetchall()
            ledger = db.execute("SELECT * FROM attempts WHERE run_id = ? ORDER BY rowid", (run_id,)).fetchall()
        timeline = [{"seq": row["seq"], "type": row["type"], "created_ms": row["created_ms"],
                     **tracing.project(row["type"], json.loads(row["body"]))} for row in rows]
        attempts = {}
        offloads, resets, alerts = [], [], []
        durations = {}
        phase = None
        started = None
        tokens = dict.fromkeys(("hit_tokens", "miss_tokens", "output_tokens"), 0)
        for event in timeline:
            kind, timestamp = event["type"], event["created_ms"]
            if kind in MODEL_PHASES or kind in TERMINAL_RUNS:
                if started is not None and timestamp is not None:
                    durations[phase] = max(0, timestamp - started)
                phase, started = kind, timestamp
            elif kind == "ATTEMPT_RESERVED":
                attempts[event["attempt_id"]] = {**event, "phase": phase, "usage": None}
            elif kind in {"ATTEMPT_SETTLED", "ATTEMPT_USAGE_UNKNOWN"}:
                attempt = attempts.get(event["attempt_id"])
                if not attempt or attempt["usage"] is not None:
                    continue
                attempt.update(usage=event["usage"], spent_micro=event["spent_micro"],
                               settled_ms=timestamp, duration_ms=max(0, timestamp - attempt["created_ms"]))
                if event["usage"]["known"]:
                    for key in tokens:
                        tokens[key] += event["usage"][key]
                else:
                    alerts.append(event)
            elif kind == "ARTIFACT_OFFLOADED":
                offloads.append(event)
            elif kind == "CONTEXT_RESET":
                resets.append(event)
        if started is not None and phase not in TERMINAL_RUNS:
            durations[phase] = max(0, time.time_ns() // 1_000_000 - started)
        groups = {}
        for row in ledger:
            event = attempts.get(row["id"], {})
            identity = event.get("snapshot_id") or "shared"
            key = (row["phase"], identity)
            group = groups.setdefault(key, dict(phase=row["phase"], snapshot_id=identity,
                                                measured_micro=0, estimated_micro=0, reserved_micro=0,
                                                tokens=0, requests=0))
            group["requests"] += 1
            if row["usage"] is None:
                group["reserved_micro"] += row["reserved_micro"]
                continue
            usage = json.loads(row["usage"])
            group["measured_micro" if usage["known"] else "estimated_micro"] += row["spent_micro"]
            group["tokens"] += sum(usage[k] for k in tokens)
        inputs = tokens["hit_tokens"] + tokens["miss_tokens"]
        return {
            **{key: view[key] for key in ("run_id", "state", "budget", "price_book")},
            "total_cost_micro": view["budget"]["spent_micro"], "breakdown": list(groups.values()),
            "cache_hit_rate": tokens["hit_tokens"] / inputs if inputs else None,
            "tokens": {**tokens, "total_input_tokens": inputs}, "phase_durations_ms": durations,
            "attempts": list(attempts.values()), "offloads": offloads, "resets": resets,
            "unknown_usage_alerts": alerts,
        }

    @staticmethod
    def _draft_worker(approval_id):
        return f"draft:{approval_id}"

    def _pending_draft(self, db, run_id, version, subject):
        self._require(db, run_id, "WAIT_SPEC" if subject == "ResearchSpec" else "WAIT_PLAN")
        approval = db.execute("""
            SELECT * FROM approvals WHERE run_id = ? AND subject = ?
            AND decision_id IS NULL AND superseded = 0 AND subject_version = ?
        """, (run_id, subject, version)).fetchone()
        if approval is None:
            raise Conflict(f"{subject} draft version is no longer pending")
        return approval

    @staticmethod
    def _worker(db, run_id, worker_id):
        return db.execute("SELECT * FROM workers WHERE run_id = ? AND id = ?",
                          (run_id, worker_id)).fetchone()

    def _fence(self, db, run_id, worker_id, generation, state=None):
        worker = self._worker(db, run_id, worker_id)
        if (worker is None or type(generation) is not int or worker["generation"] != generation
                or (state is not None and worker["state"] != state)):
            raise StaleGeneration("Worker generation or assignment expired")
        return worker

    def worker_progress(self, run_id, worker_id):
        with self.transaction(write=False) as db:
            worker = self._worker(db, run_id, worker_id)
            if worker is None:
                return None
            return {"state": worker["state"], "generation": worker["generation"],
                    "result": json.loads(worker["result"]) if worker["result"] else None,
                    "has_research": worker["research_history"] is not None,
                    "research_done": bool(worker["research_done"])}

    def _require_draft_idle(self, db, run_id, approval_id):
        if db.execute("SELECT 1 FROM workers WHERE run_id = ? AND id = ? AND state = 'CLARIFYING'",
                      (run_id, self._draft_worker(approval_id))).fetchone():
            raise Conflict("Draft clarification is in progress")

    def begin_clarification(self, run_id, version, instructions, message, subject="ResearchSpec"):
        with self.transaction() as db:
            approval = self._pending_draft(db, run_id, version, subject)
            self._require_draft_idle(db, run_id, approval["id"])
            body = json.loads(approval["body"])
            if subject == "ResearchSpec":
                schema = SpecifiedDraft if body.get("mode", "SPECIFIED") == "SPECIFIED" else ResearchDraft
                draft = {key: body[key] for key in schema.model_fields}
                message_field = "spec_messages"
            else:
                draft = {k: v for k, v in body.items() if k != "budget"}
                message_field = "plan_messages"
            messages = [*json.loads(self._run(db, run_id)[message_field]), message][-12:]
            packet = {"draft": draft, "messages": messages}
            worker = self._draft_worker(approval["id"])
            history = [instructions, {"role": "user", "content": encode(packet)}]
            generation = db.execute("""
                INSERT INTO workers(run_id, id, snapshot, history, state, generation)
                VALUES (?, ?, '{}', ?, 'CLARIFYING', 1)
                ON CONFLICT(run_id, id) DO UPDATE SET history = excluded.history, state = excluded.state,
                    generation = workers.generation + 1
                RETURNING generation
            """, (run_id, worker, encode(history))).fetchone()[0]
            return worker, generation, messages

    def end_clarification(self, run_id, worker, reason=None, *, generation, subject):
        with self.transaction() as db:
            self._fence(db, run_id, worker, generation, "CLARIFYING")
            db.execute("UPDATE workers SET state = 'FINISHED' WHERE run_id = ? AND id = ?",
                       (run_id, worker))
            if reason is not None:
                kind = "SPEC_CLARIFICATION_FAILED" if subject == "ResearchSpec" else "PLAN_CLARIFICATION_FAILED"
                self._event(db, run_id, kind, reason_code="CLARIFICATION_FAILED")

    @staticmethod
    def _plan_budget(run, limits):
        budget = {key: run[key] for key in (*PLAN_LIMITS, "spent_micro", "reserved_micro",
                                           "spent_tokens", "reserved_tokens")}
        budget.update({key: limits[key] for key in PLAN_LIMITS if key in limits})
        available = budget["budget_micro"] - sum(budget[key] for key in (
            "spent_micro", "reserved_micro", "verify_floor_micro", "synthesize_floor_micro",
        ))
        if available < 0 or budget["token_limit"] < budget["spent_tokens"] + budget["reserved_tokens"]:
            raise Conflict("plan limits cannot cover spent usage and phase floors")
        return budget, available

    def revise_draft(self, run_id, version, draft, subject, *, worker=None, messages=None, generation=None):
        with self.transaction() as db:
            if worker is not None:
                self._fence(db, run_id, worker, generation, "CLARIFYING")
            approval = self._pending_draft(db, run_id, version, subject)
            if worker is None:
                self._require_draft_idle(db, run_id, approval["id"])
            body = json.loads(approval["body"])
            if subject == "ResearchSpec":
                schema = SpecifiedDraft if body.get("mode", "SPECIFIED") == "SPECIFIED" else ResearchDraft
                editable = {key: body[key] for key in schema.model_fields}
                if isinstance(draft.get("hard_constraints"), dict) and schema is ResearchDraft:
                    draft = {**draft, "hard_constraints": {**editable["hard_constraints"], **draft["hard_constraints"]}}
                body.update(schema.model_validate({**editable, **draft}).model_dump(
                    exclude_unset=schema is SpecifiedDraft,
                ))
                db.execute("UPDATE runs SET spec = ?, spec_messages = COALESCE(?, spec_messages) WHERE id = ?",
                           (encode(body), encode(messages) if messages is not None else None, run_id))
                updated = "SPEC_DRAFT_UPDATED"
            else:
                pool = db.execute("""
                    SELECT body FROM approvals WHERE run_id = ? AND subject = 'ResearchPlan'
                    ORDER BY subject_version LIMIT 1
                """, (run_id,)).fetchone()
                initial = json.loads(pool["body"])
                candidates = {item["snapshot_id"]: item for item in initial["snapshots"]}
                selections = draft.get("snapshots", body["snapshots"])
                if isinstance(selections, list):
                    selections = [{key: item[key] for key in ("snapshot_id", "depth") if key in item}
                                  if isinstance(item, dict) else item for item in selections]
                revision = PlanDraft.model_validate({"goal": body["goal"], **draft, "snapshots": selections})
                if any(getattr(revision, key) is not None for key in PLAN_LIMITS):
                    raise ValueError("resource limits are locked at creation")
                ids = [entry.snapshot_id for entry in revision.snapshots]
                if len(set(ids)) != len(ids) or set(ids) - candidates.keys():
                    raise ValueError("plan must select distinct Snapshots from the candidate pool")
                anchor = next((item["snapshot_id"] for item in candidates.values() if item.get("is_anchor")), None)
                if anchor and (not ids or ids[0] != anchor or revision.snapshots[0].depth != candidates[anchor]["depth"]):
                    raise ValueError("the anchor must remain first with its assigned depth")
                new_rubric = revision.rubric or body["rubric"]
                required = {item["id"] for item in initial.get("structured_rubric", [])
                            if item["kind"] == "HARD_CONSTRAINT"} | (
                                set(initial["hard_constraints"]) if isinstance(initial["hard_constraints"], list)
                                else set()
                            )
                if len(set(new_rubric)) != len(new_rubric) or (required & set(initial["rubric"])) - set(new_rubric):
                    raise ValueError("plan rubric must keep mandatory dimensions and have unique entries")
                limits = {key: body["budget"][key] for key in PLAN_LIMITS}
                limits.update({key: getattr(revision, key) for key in PLAN_LIMITS
                               if getattr(revision, key) is not None})
                run = self._run(db, run_id)
                budget, available = self._plan_budget(run, limits)
                snapshots = []
                for selection in revision.snapshots:
                    item = {**candidates[selection.snapshot_id], "depth": selection.depth}
                    item["depth_reason"] = "requested_depth"
                    if item["skim"] is not None:
                        item["status"] = "SKIMMED"
                    item.pop("estimated_next_attempt_micro", None)
                    snapshots.append(item)
                body.update(goal=revision.goal, snapshots=snapshots, rubric=new_rubric, budget=budget,
                            information_gaps=list(dict.fromkeys(
                                gap for item in snapshots
                                for gap in (item["skim"] or {}).get("information_gaps", [])
                            )))
                if "structured_rubric" in body:
                    dimensions = {item["id"]: item for item in body["structured_rubric"]}
                    body["structured_rubric"] = [
                        dimensions.get(key, {"id": key, "kind": "COMPARISON", "description": ""})
                        for key in new_rubric
                    ]
                if messages is not None:
                    db.execute("UPDATE runs SET plan_messages = ? WHERE id = ?", (encode(messages), run_id))
                if "tasks" in body:
                    body.update(planning.compile_plan(body, version + 1))
                updated = "PLAN_DRAFT_UPDATED"
            db.execute("UPDATE approvals SET superseded = 1 WHERE id = ?", (approval["id"],))
            self._event(db, run_id, "APPROVAL_SUPERSEDED", approval_id=approval["id"],
                        subject_version=version, status="SUPERSEDED")
            self._approval(db, run_id, subject, body, version + 1)
            self._event(db, run_id, updated, subject_version=version + 1)
            return self._view(db, run_id)

    def accept(self, run_id, decision):
        with self.transaction() as db:
            run = self._run(db, run_id)
            approval = db.execute(
                "SELECT * FROM approvals WHERE run_id = ? AND id = ?", (run_id, decision.approval_id)
            ).fetchone()
            if (approval is None or approval["subject_version"] != decision.subject_version
                    or approval["subject_hash"] != decision.subject_hash):
                raise Conflict("approval version or hash does not match")
            if approval["decision_id"] == decision.decision_id:
                return json.loads(approval["result"]), None
            reused = db.execute("SELECT 1 FROM approvals WHERE run_id = ? AND decision_id = ?",
                                (run_id, decision.decision_id)).fetchone()
            expected, following = {
                "ResearchSpec": ("WAIT_SPEC", "SKIM"),
                "ResearchPlan": ("WAIT_PLAN", "RESEARCH"),
            }[approval["subject"]]
            if reused or approval["superseded"] or approval["decision_id"] is not None or run["state"] != expected:
                raise Conflict("approval is no longer pending or decision ID was reused")
            body = json.loads(approval["body"])
            self._require_draft_idle(db, run_id, approval["id"])
            if approval["subject"] == "ResearchSpec" and body.get("mode", "SPECIFIED") != "SPECIFIED":
                if not ResearchDraft.model_validate({key: body[key] for key in ResearchDraft.model_fields}).ready:
                    raise Conflict("ResearchSpec requires a goal, comparison rubric, and discovery queries")
                following = "DISCOVER"
            if approval["subject"] == "ResearchPlan" and "budget" in body:
                budget, _ = self._plan_budget(run, body["budget"])
                db.execute("""
                    UPDATE runs SET budget_micro = ?, verify_floor_micro = ?, synthesize_floor_micro = ?,
                                    token_limit = ? WHERE id = ?
                """, (*(budget[key] for key in PLAN_LIMITS), run_id))
            result = {"run_id": run_id, "approval_id": approval["id"],
                      "decision_id": decision.decision_id, "state": following, "revision": run["revision"] + 1}
            db.execute("UPDATE approvals SET decision_id = ?, result = ? WHERE id = ?",
                       (decision.decision_id, encode(result), approval["id"]))
            db.execute("UPDATE runs SET revision = revision + 1 WHERE id = ?", (run_id,))
            self._transition(db, run_id, expected, following)
            return result, body

    def _transition(self, db, run_id, expected, following):
        self._require(db, run_id, expected)
        db.execute("UPDATE runs SET state = ? WHERE id = ?", (following, run_id))
        self._event(db, run_id, following)

    def _require(self, db, run_id, expected):
        state = self._run(db, run_id)["state"]
        if state != expected:
            raise Conflict(f"Run is in {state}, expected {expected}")

    def set_plan(self, run_id, plan):
        with self.transaction() as db:
            self._transition(db, run_id, "SKIM", "WAIT_PLAN")
            if {"snapshots", "rubric", "hard_constraints"} <= plan.keys():
                plan.update(planning.compile_plan(plan))
            self._approval(db, run_id, "ResearchPlan", plan)

    def begin_skim(self, run_id, spec, discovery, anchor, *, expected):
        with self.transaction() as db:
            if expected == "DISCOVER":
                self._transition(db, run_id, "DISCOVER", "SKIM")
            else:
                self._require(db, run_id, "SKIM")
            db.execute("UPDATE runs SET skim_inputs = ? WHERE id = ?",
                       (encode({"spec": spec, "discovery": discovery, "anchor": anchor}), run_id))

    def recover(self):
        with self.transaction() as db:
            jobs = []
            runs = db.execute("SELECT * FROM runs WHERE state NOT IN (?, ?, ?) ORDER BY rowid",
                              TERMINAL_RUNS).fetchall()
            for run in runs:
                run_id, phase = run["id"], run["state"]
                interrupted = []
                for row in db.execute("""
                    SELECT body, created_ms FROM events
                    WHERE run_id=? AND type='TASK_STARTED' AND json_extract(body, '$.span_id') NOT IN (
                        SELECT json_extract(body, '$.span_id') FROM events
                        WHERE run_id=? AND type='TASK_FINISHED' AND json_extract(body, '$.span_id') IS NOT NULL
                    )
                """, (run_id, run_id)).fetchall():
                    start = json.loads(row["body"])
                    interrupted.append(start["span_id"])
                    self._event(db, run_id, "TASK_FINISHED", status="INTERRUPTED",
                                duration_ms=max(0, tracing.now() - row["created_ms"]),
                                **{k: start[k] for k in ("span_id", "snapshot_id", "phase", "task_ids",
                                                         "plan_version") if k in start})
                settled = self._settle_pending(db, run)
                generations = {
                    row["id"]: row["generation"] for row in db.execute("""
                        UPDATE workers SET generation = generation + 1
                        WHERE run_id = ? AND state IN (?, ?, ?) RETURNING id, generation
                    """, (run_id, *ACTIVE_WORKERS))
                }
                db.execute("""
                    UPDATE workers SET state = 'FINISHED', generation = generation + 1
                    WHERE run_id = ? AND state IN ('CLARIFYING', 'VERIFY', 'SYNTHESIZE')
                """, (run_id,))
                waiting = phase in {"WAIT_SPEC", "WAIT_PLAN"}
                if settled or generations or not waiting:
                    self._event(db, run_id, "RUN_RESUMED", run_id=run_id,
                                settled_attempts=settled, worker_ids=sorted(generations), links=interrupted)
                if not waiting:
                    job = {"run_id": run_id, "phase": phase, "generations": generations}
                    if phase in {"DISCOVER", "SKIM"}:
                        job["spec"] = json.loads(run["spec"])
                        job["skim_inputs"] = json.loads(run["skim_inputs"]) if run["skim_inputs"] else None
                    else:
                        plan = db.execute("""
                            SELECT body FROM approvals WHERE run_id = ? AND subject = 'ResearchPlan'
                            AND decision_id IS NOT NULL ORDER BY subject_version DESC LIMIT 1
                        """, (run_id,)).fetchone()
                        job["plan"] = json.loads(plan["body"])
                    jobs.append(job)
            return jobs

    def bound_snapshot(self, run_id, source):
        with self.transaction(write=False) as db:
            binding = db.execute("SELECT snapshot FROM run_snapshots WHERE run_id = ? AND source = ?",
                                 (run_id, source)).fetchone()
            return Snapshot(**json.loads(binding["snapshot"])) if binding is not None else None

    def bind_snapshot(self, run_id, source, snapshot):
        with self.transaction() as db:
            if self._run(db, run_id)["state"] not in {"DISCOVER", "SKIM"}:
                raise Conflict("Run cannot bind a Snapshot in this phase")
            db.execute("""
                INSERT INTO run_snapshots(run_id, source, snapshot) VALUES (?, ?, ?)
                ON CONFLICT(run_id, source) DO NOTHING
            """, (run_id, source, encode(snapshot.public())))
            bound = db.execute("SELECT snapshot FROM run_snapshots WHERE run_id = ? AND source = ?",
                               (run_id, source)).fetchone()
            if json.loads(bound["snapshot"]) != snapshot.public():
                raise SnapshotError("Snapshot source changed since it was bound to this Run")

    @contextmanager
    def storage_protection(self):
        with self.transaction() as db:
            terminal, pinned = set(), set()
            for row in db.execute("SELECT id, state, spec, skim_inputs FROM runs"):
                if row["state"] in TERMINAL_RUNS:
                    terminal.add(row["id"])
                    continue
                spec = json.loads(row["spec"])
                repositories = list(spec.get("repositories", []))
                if row["skim_inputs"]:
                    repositories.extend(json.loads(row["skim_inputs"])["spec"]["repositories"])
                if (anchor := spec.get("anchor")) and anchor["source_kind"] == "GITHUB":
                    repositories.append(anchor)
                for repo in repositories:
                    ref = repo.get("ref")
                    if isinstance(ref, str) and re.fullmatch(r"[0-9a-fA-F]{40}", ref):
                        pinned.add(Snapshot.for_commit(repo["repo_identity"], ref.lower()).snapshot_id)
            pinned.update(row[0] for row in db.execute("""
                SELECT worker_id FROM evidence
                UNION SELECT json_extract(body, '$.snapshot_id') FROM evidence
                UNION SELECT workers.id FROM workers JOIN runs ON runs.id = workers.run_id
                    WHERE runs.state NOT IN (?, ?, ?)
                UNION SELECT json_extract(run_snapshots.snapshot, '$.snapshot_id')
                    FROM run_snapshots JOIN runs ON runs.id = run_snapshots.run_id
                    WHERE runs.state NOT IN (?, ?, ?)
                UNION SELECT value FROM runs, json_tree(runs.report) WHERE key = 'snapshot_id'
                UNION SELECT value FROM approvals JOIN runs ON runs.id = approvals.run_id,
                    json_tree(approvals.body)
                    WHERE runs.state NOT IN (?, ?, ?) AND key = 'snapshot_id'
            """, (*TERMINAL_RUNS, *TERMINAL_RUNS, *TERMINAL_RUNS)))
            yield terminal, pinned

    def start_worker(self, run_id, snapshot, history, phase="SKIM", *, once=False):
        worker_id = snapshot["snapshot_id"]
        with self.transaction() as db:
            self._require(db, run_id, phase)
            if once and self._worker(db, run_id, worker_id) is not None:
                return None
            self._settle_pending(db, self._run(db, run_id), worker_id)
            return db.execute("""
                INSERT INTO workers(run_id, id, snapshot, history, state, generation)
                VALUES (?, ?, ?, ?, ?, 1)
                ON CONFLICT(run_id, id) DO UPDATE SET state = excluded.state,
                    generation = workers.generation + 1, result = NULL
                RETURNING generation
            """, (run_id, worker_id, encode(snapshot), encode(history), phase)).fetchone()[0]

    def history(self, run_id, worker_id):
        with self.transaction(write=False) as db:
            value = db.execute("SELECT COALESCE(research_history, history) AS history FROM workers WHERE run_id = ? AND id = ?",
                               (run_id, worker_id)).fetchone()
            return json.loads(value["history"])

    def commit_turn(self, run_id, worker_id, phase, output, tool_outputs=(), *, generation, research_done=False):
        with self.transaction() as db:
            self._fence(db, run_id, worker_id, generation, phase)
            self._require(db, run_id, phase)
            calls = [item["call_id"] for item in output if item.get("type") == "function_call"]
            returned = [item["call_id"] for item in tool_outputs if item.get("type") == "function_call_output"]
            if calls != returned or len(returned) != len(tool_outputs) or len(set(calls)) != len(calls):
                raise ValueError("Responses tool protocol items must be committed in pairs")
            for metadata in tracing.tools(output, tool_outputs):
                self._event(db, run_id, "TOOL_FINISHED", worker_id=worker_id, generation=generation,
                            phase=phase, **metadata, **tracing.correlation(run_id, worker_id))
            column = "research_history" if phase == "RESEARCH" else "history"
            row = db.execute(f"SELECT {column} FROM workers WHERE run_id = ? AND id = ?",
                             (run_id, worker_id)).fetchone()
            history = json.loads(row[column])
            db.execute(f"UPDATE workers SET {column} = ? WHERE run_id = ? AND id = ?",
                       (encode(history + output + list(tool_outputs)), run_id, worker_id))
            if phase == "RESEARCH":
                if research_done:
                    db.execute("UPDATE workers SET research_done = 1 WHERE run_id = ? AND id = ?",
                               (run_id, worker_id))
                db.execute("""
                    UPDATE worker_context SET completed_turns = completed_turns + 1
                    WHERE run_id = ? AND worker_id = ?
                """, (run_id, worker_id))

    @contextmanager
    def artifact_offloaded(self, run_id, worker_id, handle_id, tool, original_bytes, totals, *,
                           generation, phase="RESEARCH", actor_id=None):
        with self.transaction() as db:
            self._fence(db, run_id, actor_id or worker_id, generation, phase)
            self._require(db, run_id, phase)
            yield
            self._event(db, run_id, "ARTIFACT_OFFLOADED", worker_id=actor_id or worker_id,
                        snapshot_id=worker_id, handle_id=handle_id, tool=tool,
                        original_bytes=original_bytes, **totals)

    def mint(self, run_id, worker_id, phase, body, *, generation, actor_id=None):
        evidence_id = new_id()
        evidence = {"evidence_id": evidence_id, "run_id": run_id, **body}
        with self.transaction() as db:
            self._fence(db, run_id, actor_id or worker_id, generation, phase)
            self._require(db, run_id, phase)
            if phase != "RESEARCH":
                for row in db.execute("SELECT body FROM evidence WHERE run_id = ? AND worker_id = ?",
                                      (run_id, worker_id)):
                    existing = json.loads(row["body"])
                    if all(existing.get(key) == value for key, value in body.items()):
                        return existing
            db.execute("INSERT INTO evidence VALUES (?, ?, ?, ?)",
                       (run_id, worker_id, evidence_id, encode(evidence)))
            self._event(db, run_id, "EVIDENCE_RECORDED", worker_id=actor_id or worker_id,
                        snapshot_id=worker_id, generation=generation, phase=phase, evidence_id=evidence_id,
                        **tracing.correlation(run_id, actor_id or worker_id))
        return evidence

    def search(self, run_id, worker_id, args, scan_snapshot, *, generation, phase="RESEARCH", actor_id=None):
        fence_id = actor_id or worker_id
        key = (run_id, worker_id, args.query, args.path_prefix)
        lookup = """SELECT id, body FROM search_scans
                    WHERE run_id = ? AND worker_id = ? AND query = ? AND path_prefix = ?"""
        with self.transaction(write=False) as db:
            self._fence(db, run_id, fence_id, generation, phase)
            self._require(db, run_id, phase)
            scan = db.execute(lookup, key).fetchone()
        if scan is None:
            if args.cursor is not None:
                raise ValueError("cursor does not belong to this search")
            body = encode(scan_snapshot(args.query, args.path_prefix))
            with self.transaction() as db:
                self._fence(db, run_id, fence_id, generation, phase)
                self._require(db, run_id, phase)
                db.execute("""
                    INSERT INTO search_scans VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(run_id, worker_id, query, path_prefix) DO NOTHING
                """, (new_id(), *key, body))
                scan = db.execute(lookup, key).fetchone()
        body = json.loads(scan["body"])
        offset = 0
        if args.cursor is not None:
            scan_id, position = args.cursor.split(":")
            offset = int(position)
            if scan_id != scan["id"] or offset >= len(body["hits"]):
                raise ValueError("cursor does not belong to this search")
        with self.transaction() as db:
            self._fence(db, run_id, fence_id, generation, phase)
            self._require(db, run_id, phase)
            if offset and not db.execute("""
                SELECT 1 FROM search_results WHERE scan_id = ? AND next_offset = ?
            """, (scan["id"], offset)).fetchone():
                raise ValueError("cursor was not issued for this search")
            page_key = (scan["id"], offset, args.limit)
            cached = db.execute("""SELECT body FROM search_results
                                   WHERE scan_id = ? AND page_offset = ? AND page_limit = ?""",
                                page_key).fetchone()
            if cached is not None:
                return json.loads(cached["body"])
            hits = body["hits"][offset:offset + args.limit]
            end = offset + len(hits)
            complete = end == len(body["hits"])
            search_id = new_id()
            result = {
                **body, "search_id": search_id, "run_id": run_id, "snapshot_id": worker_id,
                "query": args.query, "path_prefix": args.path_prefix, "hits": hits,
                "total_hits": len(body["hits"]), "complete": complete,
                "next_cursor": None if complete else f"{scan['id']}:{end}",
            }
            if not db.execute("SELECT 1 FROM search_results WHERE scan_id=?", (scan["id"],)).fetchone():
                self._event(db, run_id, "SEARCH_RECORDED", search_id=search_id, snapshot_id=worker_id,
                            generation=generation, phase=phase, **tracing.correlation(run_id, fence_id))
            db.execute("INSERT INTO search_results VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                       (run_id, worker_id, search_id, *page_key, None if complete else end, encode(result)))
            return result

    @staticmethod
    def _claim_searches(db, run_id, worker_id, search_ids):
        searches = []
        for search_id in search_ids:
            row = db.execute("""
                SELECT body FROM search_results WHERE run_id = ? AND worker_id = ? AND id = ?
            """, (run_id, worker_id, search_id)).fetchone()
            if row is None:
                raise ValueError("search must belong to this Run and Snapshot")
            searches.append(json.loads(row["body"]))
        return searches

    def claim_searches(self, run_id, worker_id, search_ids):
        with self.transaction(write=False) as db:
            return self._claim_searches(db, run_id, worker_id, search_ids)

    def record_claim(self, run_id, worker_id, phase, claim, *, generation,
                     reread_evidence=None, repair_target=None, actor_id=None):
        fence_id = actor_id or worker_id
        with self.transaction(write=False) as db:
            self._fence(db, run_id, fence_id, generation, phase)
            self._require(db, run_id, phase)
            subject = "ResearchSpec" if phase in {"DISCOVER", "SKIM"} else "ResearchPlan"
            locked = db.execute("""
                SELECT body FROM approvals
                WHERE run_id = ? AND subject = ? AND decision_id IS NOT NULL
                ORDER BY subject_version DESC LIMIT 1
            """, (run_id, subject)).fetchone()
            if locked is None and phase == "SKIM":
                run = self._run(db, run_id)
                if run["baseline_run_id"] is not None:
                    locked = {"body": run["spec"]}
            allowed_rubrics = (
                {item["id"] if isinstance(item, dict) else item for item in json.loads(locked["body"])["rubric"]}
                if locked is not None else set()
            )
            # A skim response may include a guessed task ID before the plan exists.
            # Bind only after plan approval, by the actual snapshot and rubric.
            if subject == "ResearchSpec":
                claim = {k: v for k, v in claim.items() if k != "task_id"}
            bound = {**claim, "snapshot_id": worker_id}
            if locked and not planning.bind(json.loads(locked["body"]), bound):
                raise ValueError("rubric is not part of the approved plan")
            if bound.get("task_id") and locked is not None:
                claim = bound
                plan = json.loads(locked["body"])
                if not plan.get("tasks"):
                    raise ValueError("task is not part of the approved plan")
                task = next(t for t in plan["tasks"] if t["task_id"] == claim["task_id"])
                if task["depends_on"] and phase == "RESEARCH":
                    candidates = [json.loads(r[0]) for r in db.execute(
                        "SELECT body FROM claims WHERE run_id=?", (run_id,))]
                    by_task = {}
                    for candidate in candidates:
                        if planning.bind(plan, candidate):
                            by_task.setdefault(candidate["task_id"], []).extend(candidate["evidence_ids"])
                    if any(not by_task.get(dep) for dep in task["depends_on"]):
                        raise ValueError("record prerequisite evidence first")
                    claim["prerequisite_evidence_ids"] = list(dict.fromkeys(
                        key for dep in task["depends_on"] for key in by_task[dep]))
                if phase == "RESEARCH":
                    supplement = db.execute("""
                        SELECT seq FROM events, json_each(events.body, '$.task_ids') AS t
                        WHERE events.run_id=? AND events.type='SUPPLEMENT_STARTED' AND t.value=?
                    """, (run_id, claim["task_id"])).fetchone()
                    if supplement:
                        claim["supplemented"] = True
            if claim["rubric"] not in allowed_rubrics:
                raise ValueError("rubric is not part of the approved plan")
            evidence = []
            for evidence_id in claim["evidence_ids"]:
                row = db.execute("""
                    SELECT body FROM evidence WHERE run_id = ? AND worker_id = ? AND id = ?
                """, (run_id, worker_id, evidence_id)).fetchone()
                if row is None:
                    raise ValueError("evidence must belong to this Run and Snapshot")
                evidence.append(json.loads(row["body"]))
            searches = self._claim_searches(db, run_id, worker_id, claim.get("search_ids", []))

            if claim.get("supplemented"):
                earlier = {r[0] for r in db.execute("""
                    SELECT json_extract(body, '$.evidence_id') FROM events
                    WHERE run_id=? AND seq<? AND type='EVIDENCE_RECORDED'
                """, (run_id, supplement["seq"]))}
                def location(item):
                    return (item["path"], item["start_line"], item["end_line"])
                previous = {location(json.loads(row["body"])) for row in db.execute(
                    "SELECT id, body FROM evidence WHERE run_id=? AND worker_id=?", (run_id, worker_id))
                    if row["id"] in earlier}
                fresh_search = any(r[0] in claim.get("search_ids", []) for r in db.execute("""
                    SELECT json_extract(body, '$.search_id') FROM events
                    WHERE run_id=? AND seq>? AND type='SEARCH_RECORDED'
                """, (run_id, supplement["seq"])))
                if not fresh_search and all(location(item) in previous for item in evidence):
                    raise ValueError("supplement requires a new source or search scope")

        if claim["scope"] == "NEGATIVE":
            if not any(is_complete_zero_hit(result) for result in searches):
                raise ValueError("negative claim requires a complete zero-hit search without coverage gaps")
            for item in evidence:
                if reread_evidence is None or not is_authoritative_path(item["path"]):
                    continue
                try:
                    reread_evidence(item)
                except SnapshotError:
                    continue
                break
            else:
                raise ValueError("negative claim requires byte-verified authoritative entry or manifest evidence")

        with self.transaction() as db:
            self._fence(db, run_id, fence_id, generation, phase)
            self._require(db, run_id, phase)
            if phase == "VERIFY":
                return self._revise_claim(db, run_id, worker_id, repair_target, claim, evidence)
            if phase != "RESEARCH":
                for row in db.execute("SELECT body FROM claims WHERE run_id = ? AND worker_id = ?",
                                      (run_id, worker_id)):
                    existing = json.loads(row["body"])
                    if all(existing.get(key) == value for key, value in claim.items()):
                        return existing["claim_id"]
            claim_id = new_id()
            db.execute("INSERT INTO claims VALUES (?, ?, ?, ?)", (
                run_id, worker_id, claim_id, encode({
                    **claim, "claim_id": claim_id, "run_id": run_id, "snapshot_id": worker_id,
                    "source": "DEEP" if phase == "RESEARCH" else "SKIM",
                }),
            ))
            self._event(db, run_id, "CLAIM_RECORDED", claim_id=claim_id, revision=1, snapshot_id=worker_id,
                        evidence_ids=claim["evidence_ids"], generation=generation, phase=phase,
                        **tracing.correlation(run_id, fence_id))
            return claim_id

    @staticmethod
    def _revise_claim(db, run_id, worker_id, claim_id, claim, evidence):
        key = (run_id, worker_id, claim_id)
        row = db.execute("SELECT body FROM claims WHERE run_id = ? AND worker_id = ? AND id = ?", key).fetchone()
        if row is None:
            raise ValueError("unknown repair target")
        original = json.loads(row["body"])
        if original.get("repair_count", 0):
            raise ValueError("this claim already has a revision")
        if any(claim[field] != original[field] for field in ("rubric", "scope")):
            raise ValueError("repair must preserve the target rubric and scope")
        previous = {tuple(row) for row in db.execute("""
            SELECT json_extract(body, '$.path'), json_extract(body, '$.start_line'),
                   json_extract(body, '$.end_line'), json_extract(body, '$.sha256')
            FROM evidence WHERE run_id = ? AND worker_id = ?
            AND id IN (SELECT value FROM json_each(?))
        """, (run_id, worker_id, encode(original["evidence_ids"])))}
        new_source = any(tuple(item[field] for field in ("path", "start_line", "end_line", "sha256"))
                         not in previous for item in evidence)
        if not new_source and not set(claim["search_ids"]) - set(original.get("search_ids", [])):
            raise ValueError("repair requires new source evidence or search coverage")
        revised = {**original, **claim, "source": "DEEP", "repair_count": 1, "status": "INSUFFICIENT"}
        for field in ("verification", "review_trace", "constraint_status", "review_notes"):
            revised.pop(field, None)
        db.execute("UPDATE claims SET body = ? WHERE run_id = ? AND worker_id = ? AND id = ?",
                   (encode(revised), *key))
        RunStore._event(db, run_id, "REPAIR_FINISHED", claim_id=claim_id, revision=2, snapshot_id=worker_id,
                        evidence_ids=claim["evidence_ids"], **tracing.correlation(run_id, "repair:" + claim_id))
        return claim_id

    def reserve(self, run_id, worker_id, input_estimate, max_output, *, generation):
        with self.transaction() as db:
            worker = self._fence(db, run_id, worker_id, generation)
            run = self._run(db, run_id)
            if run["state"] not in MODEL_PHASES:
                raise Conflict("Run cannot start model requests in this phase")
            if worker["state"] != ("CLARIFYING" if run["state"] in {"WAIT_SPEC", "WAIT_PLAN"} else run["state"]):
                raise StaleGeneration("Worker assignment expired")
            prices = json.loads(run["price_book"])
            input_price = max(prices["p_hit"], prices["p_miss"])
            cost = charge(input_estimate * input_price + max_output * prices["p_out"])
            tokens = input_estimate + max_output
            available = run["budget_micro"] - run["spent_micro"] - run["reserved_micro"]
            remaining = run["token_limit"] - run["spent_tokens"] - run["reserved_tokens"]
            spec = json.loads(run["spec"])
            if db.execute("SELECT 1 FROM events WHERE run_id=? AND type='ATTEMPT_EXCEEDED_RESERVATION'",
                          (run_id,)).fetchone():
                self._event(db, run_id, "BUDGET_DENIED", worker_id=worker_id, reason_code="OVERRUN")
                return None
            if spec.get("automatic_reserve"):
                # One compact review and, for comparisons, one compact synthesis.
                short = charge(2048 * input_price + 1024 * prices["p_out"])
                count = int(run["state"] not in {"VERIFY", "SYNTHESIZE"})
                count += int(run["state"] != "SYNTHESIZE" and len(spec.get("repositories", [])) != 1)
                available -= count * short
                remaining -= count * 3072
            else:
                if run["state"] != "SYNTHESIZE":
                    available -= run["synthesize_floor_micro"]
                if run["state"] not in {"VERIFY", "SYNTHESIZE"}:
                    available -= run["verify_floor_micro"]
            if run["state"] == "RESEARCH":
                options = json.loads(run["spec"])
                spent = db.execute("""
                    SELECT COUNT(*), COALESCE(SUM(COALESCE(spent_micro, reserved_micro)), 0)
                    FROM attempts WHERE run_id = ? AND worker_id = ? AND phase = 'RESEARCH'
                """, (run_id, worker_id)).fetchone()
                if (run["control"] == "stop"
                        or spent[0] >= options.get("max_repo_turns", 32)
                        or cost > options.get("max_repo_micro", 2**63 - 1) - spent[1]):
                    reason = "STOP" if run["control"] == "stop" else (
                        "TURNS" if spent[0] >= options.get("max_repo_turns", 32) else "REPO_COST")
                    self._event(db, run_id, "BUDGET_DENIED", worker_id=worker_id, reason_code=reason)
                    return None
            if cost > available or tokens > remaining:
                if (run["reserved_tokens"] and cost <= available + run["reserved_micro"]
                        and tokens <= remaining + run["reserved_tokens"]):
                    raise ReservationBusy
                money = cost > available
                self._event(db, run_id, "BUDGET_DENIED", worker_id=worker_id,
                            reason_code="COST" if money else "TOKENS",
                            required=cost if money else tokens, available=max(0, available if money else remaining))
                return None
            attempt = new_id()
            db.execute("""
                INSERT INTO attempts(id, run_id, worker_id, input_estimate, max_output, reserved_micro, generation, phase)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """, (attempt, run_id, worker_id, input_estimate, max_output, cost, generation, run["state"]))
            db.execute("""
                UPDATE runs SET reserved_micro = reserved_micro + ?, reserved_tokens = reserved_tokens + ?
                WHERE id = ?
            """, (cost, tokens, run_id))
            previous = db.execute("""
                SELECT id FROM attempts WHERE run_id=? AND worker_id=? AND generation < ?
                ORDER BY rowid DESC LIMIT 1
            """, (run_id, worker_id, generation)).fetchone()
            self._event(db, run_id, "ATTEMPT_RESERVED", snapshot_id=tracing.snapshot.get(),
                        links=[previous[0]] if previous else [], attempt_id=attempt, worker_id=worker_id,
                        reserved_micro=cost, input_estimate=input_estimate, max_output_tokens=max_output,
                        generation=generation, phase=run["state"], **tracing.purpose.get())
            return attempt

    def _attempt(self, db, run_id, attempt_id, generation):
        attempt = db.execute("SELECT * FROM attempts WHERE run_id = ? AND id = ?",
                             (run_id, attempt_id)).fetchone()
        if attempt is None or attempt["generation"] != generation:
            raise StaleGeneration("Attempt generation expired")
        self._fence(db, run_id, attempt["worker_id"], generation)
        return attempt

    def observe_output(self, run_id, attempt_id, output_estimate, *, generation):
        with self.transaction() as db:
            attempt = self._attempt(db, run_id, attempt_id, generation)
            if attempt["usage"] is None and output_estimate > attempt["output_estimate"]:
                db.execute("UPDATE attempts SET output_estimate = ? WHERE id = ?",
                           (output_estimate, attempt_id))

    def settle(self, run_id, attempt_id, usage, output_estimate, *, generation):
        with self.transaction() as db:
            attempt = self._attempt(db, run_id, attempt_id, generation)
            if attempt["usage"] is None:
                self._settle(db, self._run(db, run_id), attempt, usage, output_estimate)

    def _settle_pending(self, db, run, worker_id=None):
        pending = db.execute("""
            SELECT * FROM attempts WHERE run_id = ? AND usage IS NULL
            AND (? IS NULL OR worker_id = ?) ORDER BY rowid
        """, (run["id"], worker_id, worker_id)).fetchall()
        for attempt in pending:
            self._settle(db, run, attempt, None, 0)
        return len(pending)

    def _settle(self, db, run, attempt, usage, output_estimate):
        run_id = run["id"]
        reserved_tokens = attempt["input_estimate"] + attempt["max_output"]
        usage, cost, tokens = bill_usage(json.loads(run["price_book"]), attempt, usage, output_estimate)
        db.execute("UPDATE attempts SET usage = ?, spent_micro = ? WHERE id = ?",
                   (encode(usage), cost, attempt["id"]))
        db.execute("""
            UPDATE runs SET reserved_micro = reserved_micro - ?, reserved_tokens = reserved_tokens - ?,
                            spent_micro = spent_micro + ?, spent_tokens = spent_tokens + ?
            WHERE id = ?
        """, (attempt["reserved_micro"], reserved_tokens, cost, tokens, run_id))
        self._event(db, run_id, "ATTEMPT_SETTLED" if usage["known"] else "ATTEMPT_USAGE_UNKNOWN",
                    attempt_id=attempt["id"], worker_id=attempt["worker_id"],
                    spent_micro=cost, usage=usage)
        if cost > attempt["reserved_micro"] or tokens > reserved_tokens:
            self._event(db, run_id, "ATTEMPT_EXCEEDED_RESERVATION", attempt_id=attempt["id"])

    def start_research(self, run_id, worker_id, history):
        with self.transaction() as db:
            self._require(db, run_id, "RESEARCH")
            self._settle_pending(db, self._run(db, run_id), worker_id)
            worker = db.execute("""
                UPDATE workers SET state = 'RESEARCH', generation = generation + 1,
                    research_history = COALESCE(research_history, ?), result = NULL,
                    research_started_ms = COALESCE(research_started_ms, ?)
                WHERE run_id = ? AND id = ? RETURNING generation
            """, (encode(history), time.time_ns() // 1_000_000, run_id, worker_id)).fetchone()
            if worker is None:
                raise Conflict("Worker must be assigned before research starts")
            db.execute("""
                INSERT INTO worker_context(run_id, worker_id, task) VALUES (?, ?, ?)
                ON CONFLICT(run_id, worker_id) DO NOTHING
            """, (run_id, worker_id, history[1]["content"]))
            return worker["generation"]

    def scheduling(self, run_id):
        with self.transaction(write=False) as db:
            spec = json.loads(self._run(db, run_id)["spec"])
        return SchedulingOptions.model_validate({
            key: spec[key] for key in SchedulingOptions.model_fields if key in spec
        })

    def research_remaining_seconds(self, run_id, worker_id, max_seconds):
        with self.transaction(write=False) as db:
            started = self._worker(db, run_id, worker_id)["research_started_ms"]
        elapsed = (time.time_ns() // 1_000_000 - started) / 1000 if started is not None else 0
        return max_seconds - max(0, elapsed)

    def reserve_research_bytes(self, run_id, worker_id, generation, amount):
        with self.transaction() as db:
            self._require(db, run_id, "RESEARCH")
            worker = self._fence(db, run_id, worker_id, generation, "RESEARCH")
            run = self._run(db, run_id)
            limit = json.loads(run["spec"]).get("max_repo_bytes", 64 * 1024 * 1024)
            if amount > limit - worker["research_bytes"] or run["control"] == "stop":
                self._event(db, run_id, "BUDGET_DENIED", reason_code="BYTES" if not run["control"] else "STOP",
                            worker_id=worker_id, required=amount, available=limit - worker["research_bytes"])
                return False
            db.execute("UPDATE workers SET research_bytes = research_bytes + ? WHERE run_id = ? AND id = ?",
                       (amount, run_id, worker_id))
            return True

    def context_options(self, run_id):
        with self.transaction(write=False) as db:
            row = self._run(db, run_id)
            spec = json.loads(row["spec"])
            options = ContextOptions.model_validate({key: spec[key] for key in ContextOptions.model_fields
                                                     if key in spec})
            return options, json.loads(row["price_book"])

    def research_context(self, run_id, worker_id):
        with self.transaction(write=False) as db:
            row = db.execute("""
                SELECT research_history, task, context_epoch, completed_turns
                FROM workers JOIN worker_context
                    ON worker_context.run_id = workers.run_id AND worker_context.worker_id = workers.id
                WHERE workers.run_id = ? AND workers.id = ?
            """, (run_id, worker_id)).fetchone()
            return (
                json.loads(row["research_history"]), json.loads(row["task"]),
                row["context_epoch"], row["completed_turns"],
            )

    def research_replay(self, run_id, worker_id):
        with self.transaction(write=False) as db:
            worker = self._worker(db, run_id, worker_id)
            history = json.loads(worker["research_history"])
            checkpoint = db.execute("""
                SELECT body FROM checkpoints WHERE run_id = ? AND worker_id = ?
                ORDER BY context_epoch DESC LIMIT 1
            """, (run_id, worker_id)).fetchone()
        # Both the rendered checkpoint and each subsequent paired turn are committed atomically.
        committed = history[2:]
        retained = json.loads(checkpoint["body"])["retained_protocol_items"] if checkpoint else []
        tail = committed[len(retained):]
        seen = {item["call_id"] for item in committed if item.get("type") == "function_call"}
        if not tail or tail[-1].get("type") != "function_call_output":
            return seen, []
        end = len(tail)
        start = end - 1
        while start and tail[start].get("type") == "function_call_output":
            start -= 1
        while start and tail[start - 1].get("type") != "function_call_output":
            start -= 1
        return seen, tail[start:end]

    def checkpoint_findings(self, run_id, worker_id):
        with self.transaction(write=False) as db:
            scoped = (run_id, worker_id)
            ids = {
                f"{kind}_ids": [row["id"] for row in db.execute(
                    f"SELECT id FROM {table} WHERE run_id = ? AND worker_id = ? ORDER BY rowid", scoped)]
                for kind, table in (("evidence", "evidence"), ("claim", "claims"), ("search", "search_results"))
            }
            recent = {
                table: [json.loads(row["body"]) for row in db.execute(
                    f"SELECT body FROM {table} WHERE run_id = ? AND worker_id = ? ORDER BY rowid DESC LIMIT 4",
                    scoped)]
                for table in ("evidence", "claims", "search_results")
            }
            return ids, recent

    def reset_context(self, run_id, worker_id, epoch, completed_turns, findings, summary,
                      retained, history, reason, *, generation, before_tokens=None, after_tokens=None):
        with self.transaction() as db:
            self._fence(db, run_id, worker_id, generation, "RESEARCH")
            self._require(db, run_id, "RESEARCH")
            update = db.execute("""
                UPDATE worker_context SET context_epoch = context_epoch + 1
                WHERE run_id = ? AND worker_id = ? AND context_epoch = ? AND completed_turns = ?
            """, (run_id, worker_id, epoch, completed_turns))
            if not update.rowcount:
                raise Conflict("Worker context changed before reset")
            seq = db.execute("SELECT MAX(seq) FROM events WHERE run_id = ?", (run_id,)).fetchone()[0]
            checkpoint_id = new_id()
            checkpoint = {
                "checkpoint_id": checkpoint_id, "run_id": run_id, "worker_id": worker_id,
                "snapshot_id": worker_id, "context_epoch": epoch + 1, "generation": generation,
                **findings, **summary,
                "retained_protocol_items": retained, "last_committed_event_seq": seq,
            }
            db.execute("INSERT INTO checkpoints VALUES (?, ?, ?, ?, ?)",
                       (checkpoint_id, run_id, worker_id, epoch + 1, encode(checkpoint)))
            db.execute("UPDATE workers SET research_history = ? WHERE run_id = ? AND id = ?",
                       (encode(history), run_id, worker_id))
            self._event(db, run_id, "CONTEXT_RESET", checkpoint_id=checkpoint_id, worker_id=worker_id,
                        before_tokens=before_tokens, after_tokens=after_tokens, generation=generation,
                        context_epoch=epoch + 1, fallback=reason != "structured", reason=reason,
                        last_committed_event_seq=seq, retained_protocol_items=len(retained))

    def finish_worker(self, run_id, worker_id, state, *, generation, result=None):
        with self.transaction() as db:
            run = self._run(db, run_id)
            self._fence(db, run_id, worker_id, generation, run["state"])
            if run["state"] not in {"WAIT_SPEC", "DISCOVER", "SKIM", "RESEARCH"}:
                raise Conflict("Run cannot update Worker in this phase")
            db.execute("UPDATE workers SET state = ?, result = ? WHERE run_id = ? AND id = ?",
                       (state, encode(result) if result is not None else None, run_id, worker_id))
            self._event(db, run_id, "WORKER_FINISHED", worker_id=worker_id, state=state, generation=generation)

    def transition(self, run_id, expected, following):
        with self.transaction() as db:
            self._transition(db, run_id, expected, following)

    def get_evidence(self, run_id, evidence_id, *, snapshot_id=None):
        with self.transaction(write=False) as db:
            row = db.execute("""
                SELECT body FROM evidence WHERE run_id = ? AND id = ? AND (? IS NULL OR worker_id = ?)
            """, (run_id, evidence_id, snapshot_id, snapshot_id)).fetchone()
        return json.loads(row["body"]) if row is not None else None

    def findings(self, run_id, *, phase="VERIFY"):
        with self.transaction(write=False) as db:
            self._require(db, run_id, phase)
            claims = [json.loads(row["body"]) for row in db.execute(
                "SELECT body FROM claims WHERE run_id = ? ORDER BY rowid", (run_id,)
            )]
            evidence = {row["id"]: json.loads(row["body"]) for row in db.execute(
                "SELECT id, body FROM evidence WHERE run_id = ?", (run_id,)
            )}
        return claims, evidence

    def supplemented(self, run_id, task_id):
        with self.transaction(write=False) as db:
            return db.execute("""
                SELECT 1 FROM events, json_each(events.body, '$.task_ids') AS t
                WHERE events.run_id=? AND events.type='SUPPLEMENT_STARTED' AND t.value=?
            """, (run_id, task_id)).fetchone() is not None

    def begin_supplement(self, run_id, worker_id, generation, output, missing):
        with self.transaction() as db:
            self._fence(db, run_id, worker_id, generation, "RESEARCH")
            if self._run(db, run_id)["control"] == "stop" or db.execute("""
                SELECT 1 FROM events WHERE run_id=? AND type='SUPPLEMENT_STARTED'
                AND json_extract(body, '$.worker_id')=?
            """, (run_id, worker_id)).fetchone():
                return False
            history = json.loads(self._worker(db, run_id, worker_id)["research_history"])
            known = [r[0] for r in db.execute(
                "SELECT id FROM evidence WHERE run_id=? AND worker_id=?", (run_id, worker_id))]
            prompt = {"role": "user", "content": encode({
                "instruction": "Required questions remain unanswered. Search new scope or read new sources once.",
                "missing": missing, "existing_evidence_ids": known[-30:],
            })}
            db.execute("UPDATE workers SET research_history=? WHERE run_id=? AND id=?",
                       (encode(history + output + [prompt]), run_id, worker_id))
            db.execute("UPDATE worker_context SET completed_turns=completed_turns+1 WHERE run_id=? AND worker_id=?",
                       (run_id, worker_id))
            self._event(db, run_id, "SUPPLEMENT_STARTED", worker_id=worker_id, generation=generation,
                        task_ids=[t["task_id"] for t in missing], **tracing.correlation(run_id, worker_id))
            return True

    def covered_rubrics(self, run_id):
        with self.transaction(write=False) as db:
            rows = db.execute("""
                SELECT DISTINCT worker_id, json_extract(body, '$.rubric') AS rubric
                FROM claims WHERE run_id = ?
            """, (run_id,)).fetchall()
        covered = {}
        for row in rows:
            covered.setdefault(row["worker_id"], set()).add(row["rubric"])
        return covered

    def archive_review(self, run_id, claim):
        with self.transaction() as db:
            self._require(db, run_id, "VERIFY")
            initial = {k: claim[k] for k in ("statement", "status", "review_notes", "evidence_ids", "review_trace")
                       if k in claim}
            changed = db.execute("""
                UPDATE claims SET body=json_set(body, '$.initial_review', json(?))
                WHERE run_id=? AND id=? AND json_extract(body, '$.initial_review') IS NULL
            """, (encode(initial), run_id, claim["claim_id"]))
            if changed.rowcount:
                self._event(db, run_id, "CLAIM_REVIEWED", claim_id=claim["claim_id"], revision=1,
                            status=claim["status"], snapshot_id=claim["snapshot_id"], method="semantic",
                            evidence_ids=claim["evidence_ids"], **claim.get("review_trace", {}))

    def save_verification(self, run_id, claims):
        with self.transaction() as db:
            self._require(db, run_id, "VERIFY")
            db.executemany("UPDATE claims SET body = ? WHERE run_id = ? AND id = ?",
                           [(encode(claim), run_id, claim["claim_id"]) for claim in claims])
            for claim in claims:
                self._event(db, run_id, "CLAIM_REVIEWED", claim_id=claim["claim_id"],
                            task_ids=[claim["task_id"]] if claim.get("task_id") else [],
                            snapshot_id=claim["snapshot_id"], evidence_ids=claim["evidence_ids"],
                            revision=1 + int("initial_review" in claim), status=claim["status"],
                            **claim.get("review_trace", {}))
            self._transition(db, run_id, "VERIFY", "SYNTHESIZE")

    def seal(self, run_id, state, report):
        with self.transaction() as db:
            for task in report.get("tasks", []):
                self._event(db, run_id, "TASK_EVALUATED", task_ids=[task["task_id"]],
                            snapshot_id=task["snapshot_id"], status=task["status"],
                            plan_version=report.get("plan_version"), links=task["claim_ids"],
                            reason_code="PREREQUISITE" if task["blocked_by"] else
                            "MISSING_CRITERIA" if task["missing_criteria"] else task["status"])
            for verdict in report.get("verdicts", []):
                self._event(db, run_id, "VERDICT_REVIEWED", verdict_id=verdict["verdict_id"],
                            status=verdict["status"], links=[key for side in verdict["sides"]
                                                            for key in side["claim_ids"]],
                            **verdict.get("review_trace", {}))
            self._transition(db, run_id, "SYNTHESIZE", state)
            db.execute("UPDATE runs SET report = ? WHERE id = ?", (json.dumps(report, ensure_ascii=False, separators=(",", ":")), run_id))


def charge(numerator):
    return (numerator + 999_999) // 1_000_000


def bill_usage(prices, attempt, usage, output_estimate):
    if usage is None:
        usage = {"known": False, "hit_tokens": 0, "miss_tokens": attempt["input_estimate"],
                 "output_tokens": max(output_estimate, attempt["output_estimate"], (attempt["max_output"] + 1) // 2)}
    cost = charge(usage["hit_tokens"] * prices["p_hit"] + usage["miss_tokens"] * prices["p_miss"]
                  + usage["output_tokens"] * prices["p_out"])
    return usage, cost, usage["hit_tokens"] + usage["miss_tokens"] + usage["output_tokens"]
