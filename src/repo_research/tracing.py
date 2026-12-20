"""Local correlation only. Never forward these values to a provider."""
from contextvars import ContextVar
from hashlib import sha256
import json
import time
from uuid import uuid4

snapshot = ContextVar("snapshot", default=None)
parent = ContextVar("parent", default=None)


def new_span():
    return uuid4().hex


request = ContextVar("request", default=None)
purpose = ContextVar("purpose", default={})
tasks = ContextVar("tasks", default=())


def correlation(run, worker=None):
    current = request.get()
    if current and current[0] == run and worker in (None, current[1]):
        return {"attempt_id": current[2], "turn_id": current[2]}
    return {}


def tools(output, results):
    calls = (item for item in output if item.get("type") == "function_call")
    for call, result in zip(calls, results, strict=True):
        raw = result["output"]
        try:
            payload = json.loads(raw)
        except ValueError:
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        name = call.get("name")
        yield {
            "call_id": sha256(call["call_id"].encode()).hexdigest()[:24],
            "tool": name if name in {"list", "search", "read", "retrieve", "record_claim"} else "unknown",
            "result_bytes": len(raw.encode()),
            "status": "ERROR" if "error" in payload else "OK",
            **{k: payload[k] for k in ("claim_id", "search_id", "evidence_id", "handle_id") if k in payload},
        }


FIELDS = frozenset("""
    trace_id span_id parent_span_id links phase snapshot_id worker_id generation plan_version task_ids
    turn_id attempt_id call_id tool result_bytes claim_id search_id evidence_id handle_id status
    evidence_ids revision verdict_id source_run_id method reason_code required available model purpose
    reserved_micro input_estimate max_output_tokens spent_micro usage queue_ms duration_ms state
    subject_version approval_id run_id settled_attempts worker_ids reuse_mode inherited_claims dirty_claims
    original_bytes total_entries total_lines checkpoint_id context_epoch fallback reason
    last_committed_event_seq retained_protocol_items before_tokens after_tokens
""".split())


def project(kind, body):
    result = {k: v for k, v in body.items() if k in FIELDS}
    if kind != "CONTEXT_RESET":
        result.pop("reason", None)
    return result


def now():
    return time.time_ns() // 1_000_000
