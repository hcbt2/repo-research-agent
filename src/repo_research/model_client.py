import asyncio
import json

import httpx
from pydantic import ValidationError

from . import tracing
from .run_store import ReservationBusy, encode, new_id
from .scheduler import RequestRate


MAX_OUTPUT_TOKENS = 1024
MAX_EVENT_BYTES = 512 * 1024
MAX_STRUCTURED_INPUT_BYTES = 64 * 1024


class ModelError(Exception):
    pass


class BudgetExhausted(ModelError):
    pass


def structured_output(output, schema):
    if any(not isinstance(item, dict) or item.get("type") not in {"message", "reasoning"}
           for item in output):
        raise ModelError("unexpected output item for structured extraction")
    parts = []
    for item in output:
        if item["type"] != "message":
            continue
        content = item.get("content")
        if not isinstance(content, list):
            raise ModelError("invalid assistant message")
        for part in content:
            if not isinstance(part, dict):
                raise ModelError("invalid assistant content part")
            if part.get("type") == "output_text":
                if not isinstance(part.get("text"), str):
                    raise ModelError("invalid assistant output text")
                parts.append(part["text"])
    try:
        return schema.model_validate_json("".join(parts))
    except ValidationError as exc:
        details = sorted({
            f"{'.'.join(str(part) for part in error['loc']) or '<root>'}:{error['type']}"
            for error in exc.errors(include_input=False)[:4]
        })
        raise ModelError(f"invalid structured extraction for {schema.__name__} ({', '.join(details)})") from exc


def usage_from(response):
    usage = response.get("usage")
    if not isinstance(usage, dict):
        return None
    details = usage.get("input_tokens_details") or {}
    if not isinstance(details, dict):
        return None
    input_tokens = usage.get("input_tokens")
    hit = details.get("cached_tokens", 0)
    output = usage.get("output_tokens")
    if any(type(value) is not int or not 0 <= value <= 2**31 - 1
           for value in (input_tokens, hit, output)) or hit > input_tokens:
        return None
    return {"known": True, "hit_tokens": hit, "miss_tokens": input_tokens - hit,
            "output_tokens": output}


async def sse_events(response):
    fields = []
    size = 0
    async for line in response.aiter_lines():
        if line.startswith("data:"):
            payload = line[5:].removeprefix(" ")
            size += len(payload.encode("utf-8"))
            if size > MAX_EVENT_BYTES:
                raise ModelError("oversized SSE event")
            fields.append(payload)
        elif not line and fields:
            payload = "\n".join(fields)
            fields.clear()
            size = 0
            if payload == "[DONE]":
                return
            event = json.loads(payload)
            if not isinstance(event, dict):
                raise ModelError("invalid SSE event")
            yield event


def text_bytes(value):
    return len(value.encode("utf-8")) if isinstance(value, str) else 0


def item_output_bytes(item):
    if not isinstance(item, dict):
        return 0
    count = text_bytes(item.get("arguments"))
    for field in ("content", "summary"):
        parts = item.get(field)
        if isinstance(parts, list):
            count += sum(text_bytes(part.get("text")) + text_bytes(part.get("refusal"))
                         for part in parts if isinstance(part, dict))
    return count


class OutputEstimate:
    def __init__(self):
        self.deltas = {}
        self.items = {}

    def receive(self, event):
        index = event.get("output_index")
        if type(index) is not int:
            index = -1
        delta = text_bytes(event.get("delta"))
        if delta:
            self.deltas[index] = self.deltas.get(index, 0) + delta
        if event.get("type") in {"response.output_item.added", "response.output_item.done"}:
            size = item_output_bytes(event.get("item"))
            self.items[index] = max(self.items.get(index, 0), size)

    def total(self, terminal):
        received = sum(max(self.deltas.get(index, 0), self.items.get(index, 0))
                       for index in self.deltas.keys() | self.items.keys())
        output = terminal.get("output") if terminal is not None else None
        if isinstance(output, list):
            received = max(received, sum(map(item_output_bytes, output)))
        return received


class ModelClient:
    def __init__(self, client: httpx.AsyncClient, store, model, reasoning_effort=None):
        self.client = client
        self.store = store
        self.model = model
        self.reasoning_effort = reasoning_effort
        self.rates = {}

    async def structured(self, run_id, phase, instructions, packet, name, schema):
        content = encode(packet)
        if len(content.encode("utf-8")) > MAX_STRUCTURED_INPUT_BYTES:
            raise ModelError("structured review or synthesis input exceeds the safe size")
        worker_id = new_id()
        generation = self.store.start_worker(run_id, {"snapshot_id": worker_id, "purpose": name}, [
            {"role": "system", "content": instructions},
            {"role": "user", "content": content},
        ], phase)
        output = await self.request(run_id, worker_id, generation=generation, text_format={
            "type": "json_schema", "name": name, "schema": schema.model_json_schema(),
        })
        result = structured_output(output, schema)
        self.store.commit_turn(run_id, worker_id, phase, output, generation=generation)
        return result

    def payload(self, history, *, tools=(), text_format=None, max_output=MAX_OUTPUT_TOKENS):
        payload = {
            "model": self.model, "input": history, "stream": True, "store": False,
            "max_output_tokens": max_output,
        }
        if self.reasoning_effort is not None:
            payload["reasoning"] = {"effort": self.reasoning_effort}
        if tools:
            payload["tools"] = list(tools)
            payload["parallel_tool_calls"] = False
        else:
            payload["tool_choice"] = "none"
        if text_format:
            payload["text"] = {"format": text_format}

        return payload

    @staticmethod
    def input_estimate(payload):
        # Half a token per UTF-8 byte stays conservative across code/JSON while avoiding 4x inflation.
        return (len(encode(payload).encode("utf-8")) + 1) // 2

    async def request(self, run_id, worker_id, *, generation, history=None, ledger=None, **options):
        ledger = self.store if ledger is None else ledger
        if history is None:
            history = self.store.history(run_id, worker_id)
        payload = self.payload(history, **options)
        request_body = encode(payload).encode("utf-8")
        input_estimate = (len(request_body) + 1) // 2
        max_output = payload["max_output_tokens"]
        if ledger is self.store and run_id not in self.rates:
            self.rates[run_id] = RequestRate(self.store.scheduling(run_id).max_requests_per_second)
        tracing.request.set(None)
        tracing.purpose.set({"purpose": (options.get("text_format") or {}).get("name", "tools"),
                             "model": self.model})

        def reserve():
            return ledger.reserve(run_id, worker_id, input_estimate, max_output, generation=generation)

        while True:
            try:
                attempt = await self.rates[run_id].admit(reserve) if ledger is self.store else reserve()
                break
            except ReservationBusy:
                await asyncio.sleep(0.05)
        if attempt is None:
            raise BudgetExhausted("model attempt exceeds available budget or token limit")

        tracing.request.set((run_id, worker_id, attempt))
        terminal = None
        usage = None
        estimate = OutputEstimate()
        observed = (max_output + 1) // 2
        terminal_kind = None
        try:
            async with self.client.stream("POST", "responses", content=request_body,
                                          headers={"Content-Type": "application/json"}) as response:
                response.raise_for_status()
                async for event in sse_events(response):
                    kind = event.get("type")
                    if kind in {"response.completed", "response.incomplete", "response.failed"}:
                        terminal_kind = kind
                        terminal = event.get("response")
                        if not isinstance(terminal, dict):
                            raise ModelError("invalid terminal response")
                        usage = usage_from(terminal)
                    else:
                        estimate.receive(event)
                    output_estimate = estimate.total(terminal)
                    if output_estimate > observed:
                        ledger.observe_output(run_id, attempt, output_estimate, generation=generation)
                        observed = output_estimate
                    if terminal_kind is not None:
                        break
                    if kind == "error":
                        raise ModelError("upstream stream error")
        except (httpx.HTTPError, ValueError) as exc:
            raise ModelError("upstream stream interrupted") from exc
        finally:
            ledger.settle(run_id, attempt, usage, estimate.total(terminal), generation=generation)

        if usage is None or terminal is None:
            raise ModelError("stream ended without terminal usage")
        if (terminal_kind != "response.completed" or terminal.get("status", "completed") != "completed"
                or not isinstance(terminal.get("output"), list)):
            raise ModelError("upstream response did not complete")
        return terminal["output"]
