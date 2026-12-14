from hashlib import sha256
import json


DSH_COMPACTION_DIRECTIVE = (
    "You are now acting as a compaction engine for this AI coding assistant. Condense the conversation ABOVE "
    "into a structured checkpoint that lets another model resume the work with no loss of essential context."
)
DSH_CHECKPOINT = (
    "This is an automatically generated checkpoint condensing an earlier span of the conversation to free up context. "
    "Treat the captured context as established background and build on it without restating it. Continue the task "
    "directly from the messages that follow, without acknowledging this checkpoint."
)


def message_text(item):
    content = item.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list) and all(
        isinstance(part, dict) and part.get("type") in {"input_text", "output_text"}
        and isinstance(part.get("text"), str) for part in content
    ):
        return "".join(part["text"] for part in content)
    return None


def replay_fingerprint(item):
    if item.get("type") == "reasoning":
        # Responses clients may omit null/empty fields when replaying an item.
        # Keep both text sections and any opaque content in the fingerprint.
        return fingerprint({key: value for key, value in item.items()
                            if key not in {"id", "status"}
                            and (key not in {"summary", "content", "encrypted_content"} or value not in (None, []))})
    text = message_text(item)
    if text is not None and item.get("role"):
        return fingerprint([item["role"], text])
    return fingerprint({key: value for key, value in item.items() if key not in {"id", "status"}})


def fingerprint(value):
    return sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode("ascii")).hexdigest()


def hashed_id(value):
    return fingerprint(value) if isinstance(value, str) and value else None


def project_request(body, protocol):
    key = "messages" if protocol == "chat_completions" else "input"
    value = body.get(key)
    items = [item for item in value[:4096] if isinstance(item, dict)] if isinstance(value, list) else []
    tools = body.get("tools")
    reasoning = body.get("reasoning")
    effort = reasoning.get("effort") if isinstance(reasoning, dict) else body.get("reasoning_effort")
    format_ = body.get("text", {})
    format_ = format_.get("format", {}) if isinstance(format_, dict) else {}
    task = items[1].get("content") if len(items) > 1 else None
    snapshot = None
    checkpoint_epoch = None
    if isinstance(task, str):
        try:
            packet = json.loads(task)
            snapshot = packet["repository_data"]["snapshot"]["snapshot_id"]
            checkpoint = packet.get("checkpoint", packet.get("recorded_findings"))
            if isinstance(checkpoint, dict) and type(checkpoint.get("context_epoch")) is int:
                checkpoint_epoch = checkpoint["context_epoch"]
        except (KeyError, TypeError, ValueError, RecursionError):
            pass
    texts = [message_text(item) if item.get("role") == "user" else None for item in items]
    checkpoints = {}
    frame = DSH_CHECKPOINT + "\n\n<compacted-summary>"
    for index, value in enumerate(texts):
        if value and value.startswith(frame) and value.endswith("</compacted-summary>"):
            checkpoints[str(index)] = fingerprint(value[len(frame):-len("</compacted-summary>")].strip())
    return {
        "model": body.get("model") if isinstance(body.get("model"), str) else None,
        "reasoning_effort": effort[:40] if isinstance(effort, str) else None,
        "stream": body.get("stream") is True,
        "request_parsed": isinstance(body.get(key), (list, str)),
        "tools_present": bool(tools),
        "previous_response_id": hashed_id(body.get("previous_response_id")),
        "input": [fingerprint(item) for item in items],
        "replay_input": [replay_fingerprint(item) for item in items],
        "dsh_summary_request": bool(texts and texts[-1] and
                                    texts[-1].startswith(DSH_COMPACTION_DIRECTIVE + "\n\n")),
        "dsh_checkpoints": checkpoints,
        "cache_key": hashed_id(body.get("prompt_cache_key")),
        "tool_outputs": sorted({
            digest for item in items if item.get("type") == "function_call_output" or item.get("role") == "tool"
            if (digest := hashed_id(item.get("call_id") or item.get("tool_call_id")))
        }),
        "assistant_item_positions": [index for index, item in enumerate(items) if item.get("role") == "assistant"],
        "checkpoint_request": isinstance(format_, dict) and format_.get("name") == "checkpoint",
        "snapshot": hashed_id(snapshot),
        "checkpoint_epoch": checkpoint_epoch,
    }


class ResponseObservation:
    def __init__(self, protocol):
        self.protocol = protocol
        self.response_id = None
        self.reported_model = None
        self.reported_effort = None
        self.completed = False
        self.output = []
        self.replay_output = []
        self.assistant_text = None
        self.tool_calls = set()
        self.compaction_items = []
        self.stream_tool_call = False

    def observe(self, body, *, streaming=False):
        if not isinstance(body, dict):
            return
        self.response_id = hashed_id(body.get("id")) or self.response_id
        if isinstance(body.get("model"), str):
            self.reported_model = body["model"][:200]
        reasoning = body.get("reasoning")
        if isinstance(reasoning, dict) and isinstance(reasoning.get("effort"), str):
            self.reported_effort = reasoning["effort"][:40]
        if self.protocol == "responses":
            items = body.get("output")
            if not isinstance(items, list):
                return
            items = [item for item in items[:4096] if isinstance(item, dict)]
            self.completed = body.get("status") == "completed" or body.get("object") == "response.compaction"
            self.output = [fingerprint(item) for item in items]
            self.replay_output = [replay_fingerprint(item) for item in items]
            texts = [message_text(item) for item in items if item.get("role") == "assistant"]
            if texts and all(text is not None for text in texts):
                self.assistant_text = fingerprint("".join(texts).strip())
            self.compaction_items = [fingerprint(item) for item in items if item.get("type") == "compaction"]
            for item in items:
                if item.get("type") == "function_call":
                    self.add_call(item.get("call_id"), streaming)
            return
        if self.protocol != "chat_completions":
            return
        choices = body.get("choices")
        if not isinstance(choices, list):
            return
        for choice in choices:
            if not isinstance(choice, dict):
                continue
            self.completed |= choice.get("finish_reason") in ("stop", "tool_calls")
            message = choice.get("delta") if streaming else choice.get("message")
            calls = message.get("tool_calls") if isinstance(message, dict) else None
            if isinstance(calls, list):
                for item in calls:
                    if isinstance(item, dict):
                        self.add_call(item.get("id"), streaming)

    def add_call(self, call_id, streaming):
        digest = hashed_id(call_id)
        if digest and len(self.tool_calls) < 4096:
            self.tool_calls.add(digest)
            self.stream_tool_call |= streaming

    def public(self):
        return {
            "response_id": self.response_id, "completed": self.completed,
            "reported_model": self.reported_model, "reported_effort": self.reported_effort,
            "tool_calls": sorted(self.tool_calls), "output": self.output,
            "stream_tool_call": self.stream_tool_call, "compaction_items": self.compaction_items,
            "replay_output": self.replay_output, "assistant_text": self.assistant_text,
        }


def evaluate_gate(ledger, *, reset_events=(), dsh_compaction_attempts=(), dsh_multi_turn_attempts=(),
                  dsh_session=None):
    attempts = [
        attempt for attempt in ledger["attempts"]
        if attempt.get("usage_known") is True and attempt.get("error") is None
        and attempt.get("protocol_request")
        and attempt.get("protocol_response", {}).get("completed")
    ]
    checks = dict.fromkeys(("no_tools", "streamed_tool_pair", "multi_turn", "context_compaction"))
    for index, attempt in enumerate(attempts):
        request = attempt["protocol_request"]
        result = attempt["protocol_response"]
        if (attempt["upstream_path"] in ("responses", "chat/completions") and request["request_parsed"]
                and not request["tools_present"] and not result["tool_calls"]):
            checks["no_tools"] = [attempt["attempt_id"]]
        for follow in attempts[index + 1:]:
            succeeding = follow["protocol_request"]
            if request["model"] is None or succeeding["model"] != request["model"]:
                continue
            chain = [attempt["attempt_id"], follow["attempt_id"]]
            retained = succeeding["input"]
            old_input = request["input"]
            stateless = bool(old_input) and retained[:len(old_input)] == old_input
            replayed = bool(result["output"]) and retained[len(old_input):][:len(result["output"])] == result["output"]
            chat_replay = (attempt["transport_protocol"] == "chat_completions"
                           and any(position >= len(old_input) for position in succeeding["assistant_item_positions"]))
            if (result["response_id"] and succeeding["previous_response_id"] == result["response_id"]
                    or stateless and (replayed or chat_replay)):
                checks["multi_turn"] = chain
            if tuple(chain) == tuple(dsh_multi_turn_attempts):
                old = request["replay_input"] + result["replay_output"]
                new = succeeding["replay_input"]
                if old and result["replay_output"] and len(new) > len(old) and new[:len(old)] == old:
                    checks["multi_turn"] = chain
            if (result["stream_tool_call"] and request["stream"] and result["tool_calls"]
                    and set(result["tool_calls"]).issubset(succeeding["tool_outputs"])):
                checks["streamed_tool_pair"] = chain
            if set(result["compaction_items"]).intersection(retained):
                checks["context_compaction"] = chain
            if (retained and old_input
                    and request["snapshot"] and request["snapshot"] == succeeding["snapshot"]
                    and retained[0] == old_input[0] and not stateless
                    and type(succeeding["checkpoint_epoch"]) is int
                    and succeeding["checkpoint_epoch"] > (request["checkpoint_epoch"] or 0)
                    and any(hashed_id(item.get("worker_id")) == request["snapshot"]
                            and item.get("context_epoch") == succeeding["checkpoint_epoch"]
                            for item in reset_events)):
                checks["context_compaction"] = chain
    if dsh_compaction_attempts:
        checks["context_compaction"] = verify_dsh_compaction(attempts, dsh_compaction_attempts, dsh_session)
    return {"passed": all(checks.values()), "checks": checks,
            "transport_protocols": sorted({item["transport_protocol"] for item in attempts})}


def verify_dsh_compaction(attempts, expected, session):
    # The runner supplies the ordered window around a controlled session resume.
    # Bind a new upstream summary to a framed replacement of actual prior input.
    selected = [item for item in attempts if item["attempt_id"] in expected]
    if len(selected) != 3 or [item["attempt_id"] for item in selected] != list(expected):
        return None
    before, summary, replay = selected
    requests = [item["protocol_request"] for item in selected]
    if (not session or any(item["upstream_path"] != "responses" for item in selected)
            or len({item["model"] for item in requests}) != 1
            or any(item.get("cache_key") != session or not item["stream"] for item in requests)):
        return None
    previous, summarizing, following = requests
    original = previous["replay_input"]
    source = summarizing["replay_input"][:-1]
    history = original + before["protocol_response"]["replay_output"]
    after = following["replay_input"]
    digest = summary["protocol_response"]["assistant_text"]
    if (not summarizing["dsh_summary_request"] or not digest or summary["protocol_response"]["tool_calls"]
            or not original or not source or source != history[:len(source)]):
        return None
    for index, checkpoint in following["dsh_checkpoints"].items():
        offset = int(index)
        if (checkpoint == digest and offset < len(after) - 1 and after[:offset] == source[:offset]
                and any(item not in after for item in original[offset:] if item in source[offset:])):
            return list(expected)
    return None
