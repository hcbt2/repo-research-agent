"""Local correlation only. Never forward these values to a provider."""
from contextvars import ContextVar
from hashlib import sha256
import json
import time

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


def now():
    return time.time_ns() // 1_000_000
