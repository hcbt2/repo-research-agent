from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from hmac import compare_digest
from http.cookiejar import CookieJar, DefaultCookiePolicy
import json
import re
from urllib.parse import quote
from uuid import uuid4
import zlib

import anyio
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import StreamingResponse
import httpx

from .contracts import PriceBook, default_price_book
from .eval_protocol import ResponseObservation, project_request
from .run_store import charge


DEFAULT_UPSTREAM = "https://api.deepseek.com/v1"
CHAT_NOTE = "same_model_different_transport_protocol"
PROTOCOLS = {"responses": "responses", "responses/compact": "responses",
             "chat/completions": "chat_completions"}
TOKEN_FIELDS = ("hit_tokens", "miss_tokens", "output_tokens", "reasoning_tokens")
HOP_HEADERS = {
    b"connection", b"keep-alive", b"proxy-authenticate", b"proxy-authorization",
    b"proxy-connection", b"te", b"trailer", b"transfer-encoding", b"upgrade",
}
LINE_END = re.compile(rb"\r\n|\r|\n")
MAX_SSE_EVENT_BYTES = 512 * 1024
MAX_JSON_BYTES = 32 * 1024 * 1024
DEFAULT_BUDGET_OUTPUT_TOKENS = 4096


@dataclass(frozen=True)
class ExternalMeterAccess:
    case_id: str
    harness_id: str
    model: str
    client_token: str = field(repr=False)
    ledger_token: str = field(repr=False)
    upstream_api_key: str = field(repr=False)
    max_attempts: int = 12
    max_budget_micro: int | None = None

    def __post_init__(self):
        if (min(len(self.client_token), len(self.ledger_token)) < 32
                or len({self.client_token, self.ledger_token, self.upstream_api_key}) != 3
                or not self.upstream_api_key or self.max_attempts < 1):
            raise ValueError("external metering requires separate credentials and a positive attempt limit")
        validate_budget(self.max_budget_micro)

    @staticmethod
    def authenticate(request, token):
        authorization = request.headers.getlist("authorization")
        if len(authorization) != 1 or not compare_digest(authorization[0].encode(), f"Bearer {token}".encode()):
            raise HTTPException(403, "invalid meter authorization")


class RejectCookies(DefaultCookiePolicy):
    def set_ok(self, cookie, request):
        return False


def validate_budget(value):
    if value is not None and (type(value) is not int or value < 1):
        raise ValueError("max_budget_micro must be a positive integer")


def budget_summary(attempts, limit):
    totals = summary(attempts)
    if limit is not None:
        reserved = sum(item["reserved_micro"] for item in attempts if item["usage_known"] is not True)
        bound_breached = any(
            item["usage_known"] and (
                item["hit_tokens"] + item["miss_tokens"] > item["reserved_input_tokens"]
                or item["output_tokens"] > item["reserved_output_tokens"]
                or item["spent_micro"] > item["reserved_micro"]
            )
            for item in attempts
        )
        reached = totals["spent_micro"] + reserved >= limit or bound_breached
        totals.update(max_budget_micro=limit, reserved_micro=reserved,
                      budget_remaining_micro=max(0, limit - totals["spent_micro"] - reserved),
                      budget_limit_reached=reached, budget_exhausted=reached,
                      budget_overrun=totals["spent_micro"] > limit,
                      reservation_bound_breached=bound_breached)
    return totals


def plain_reasoning(item):
    if (item.keys() - {"type", "id", "status", "summary", "content", "encrypted_content"}
            or item.get("encrypted_content") is not None
            or any(item.get(key) is not None and not isinstance(item[key], str) for key in ("id", "status"))):
        return False
    has_text = False
    for field, part_type in (("summary", "summary_text"), ("content", "reasoning_text")):
        parts = item.get(field)
        if parts is None:
            continue
        if not isinstance(parts, list) or any(
            not isinstance(part, dict) or part.keys() != {"type", "text"}
            or part["type"] != part_type or not isinstance(part["text"], str) for part in parts
        ):
            return False
        has_text |= any(bool(part["text"]) for part in parts)
    return has_text


def reserve_request(body, wire, path, price):
    # Estimate a conservative admission bound with room for provider framing
    # and tool serialization. Compare the provider's actual counts at settlement.
    # Stored history, opaque reasoning, media and hosted tools can expand off wire.
    allowed = {"model", "input", "instructions", "tools", "tool_choice", "stream",
               "store", "max_output_tokens", "reasoning", "temperature", "top_p",
               "parallel_tool_calls", "prompt_cache_key"}
    items = body.get("input")
    if (path != "responses" or body.keys() - allowed
            or not isinstance(items, (str, list))
            or any(tool.get("type") != "function" for tool in body.get("tools", []))):
        raise HTTPException(400, "budgeted meter requires self-contained text Responses")
    for item in items if isinstance(items, list) else ():
        if isinstance(item, dict) and item.get("type") == "reasoning" and plain_reasoning(item):
            continue
        if not isinstance(item, dict) or item.get("type", "message") not in {
            "message", "function_call", "function_call_output",
        }:
            raise HTTPException(400, "budgeted meter requires self-contained text Responses")
        content = item.get("content") if item.get("type", "message") == "message" else item.get("output", "")
        if not isinstance(content, str) and (not isinstance(content, list) or any(
            not isinstance(part, dict) or part.get("type") not in {"input_text", "output_text"}
            or not isinstance(part.get("text"), str) for part in content
        )):
            raise HTTPException(400, "budgeted meter requires self-contained text Responses")
    if "max_output_tokens" not in body:
        body["max_output_tokens"] = DEFAULT_BUDGET_OUTPUT_TOKENS
        wire = json.dumps(body, ensure_ascii=True, separators=(",", ":")).encode("ascii")
    output = body["max_output_tokens"]
    if type(output) is not int or output < 1:
        raise HTTPException(400, "invalid max_output_tokens")
    canonical = json.dumps(body, ensure_ascii=True, separators=(",", ":"))
    input_bound = 1024 + 2 * max(len(wire), len(canonical))
    return wire, {
        "reserved_input_tokens": input_bound,
        "reserved_output_tokens": output,
        "reserved_micro": charge(input_bound * max(price.p_hit, price.p_miss) + output * price.p_out),
    }


def end_to_end_headers(headers, *, request=False):
    excluded = HOP_HEADERS | ({b"host", b"content-length"} if request else set())
    for name, value in headers:
        if name.lower() == b"connection":
            excluded.update(token.strip().lower() for token in value.split(b","))
    return [(name, value) for name, value in headers if name.lower() not in excluded]


def unique_json_members(pairs):
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError("duplicate JSON member")
    return value


def json_object(data, *, unique_members=False):
    try:
        value = json.loads(data, object_pairs_hook=unique_json_members if unique_members else None)
    except (ValueError, RecursionError):
        return {}
    return value if isinstance(value, dict) else {}


def token_details(usage, field):
    details = usage.get(field)
    return details if isinstance(details, dict) else {}


def parse_usage(usage, protocol):
    if not isinstance(usage, dict):
        return None
    if protocol == "responses":
        total = usage.get("input_tokens")
        hit = token_details(usage, "input_tokens_details").get("cached_tokens", 0)
        miss = None
        output = usage.get("output_tokens")
        reasoning = token_details(usage, "output_tokens_details").get("reasoning_tokens", 0)
    elif protocol == "chat_completions":
        total = usage.get("prompt_tokens")
        hit = usage.get("prompt_cache_hit_tokens",
                        token_details(usage, "prompt_tokens_details").get("cached_tokens", 0))
        miss = usage.get("prompt_cache_miss_tokens")
        if total is None and type(hit) is int and type(miss) is int:
            total = hit + miss
        output = usage.get("completion_tokens")
        reasoning = token_details(usage, "completion_tokens_details").get("reasoning_tokens", 0)
    else:
        return None
    if any(type(value) is not int or value < 0 for value in (total, hit, output, reasoning)):
        return None
    if hit > total or reasoning > output:
        return None
    if miss is not None and (type(miss) is not int or miss != total - hit):
        return None
    return dict(zip(TOKEN_FIELDS, (hit, total - hit, output, reasoning)))


class UsageObserver:
    """Decode a private copy of upstream bytes without affecting the response stream."""

    def __init__(self, response, protocol, *, stream_requested=False):
        self.protocol = protocol
        media_type = response.headers.get("content-type", "").split(";")[0].strip().lower()
        # A successful streaming response may omit its media type.
        self.sse = media_type == "text/event-stream" or (
            not media_type and stream_requested and response.is_success
        )
        self.buffer = b""
        self.body = bytearray()
        self.fields = []
        self.event_size = 0
        self.event_type = b""
        self.first_line = True
        self.usage = None
        self.error = None
        self.trace = ResponseObservation(protocol)
        self.decoder = None
        encoding = response.headers.get("content-encoding", "").strip().lower()
        if encoding == "gzip":
            self.decoder = zlib.decompressobj(16 + zlib.MAX_WBITS)
        elif encoding == "deflate":
            self.decoder = zlib.decompressobj()
        elif encoding not in {"", "identity"}:
            self.error = "unsupported_content_encoding"

    def feed(self, chunk):
        if self.error:
            return
        if self.decoder:
            try:
                chunk = self.decoder.decompress(chunk, MAX_JSON_BYTES + 1)
            except zlib.error:
                self.error = "invalid_content_encoding"
                return
            if self.decoder.unconsumed_tail:
                self.error = "usage_observation_limit"
                return
        self.consume(chunk)

    def consume(self, chunk, *, eof=False):
        if not self.sse:
            if len(self.body) + len(chunk) > MAX_JSON_BYTES:
                self.error = "usage_observation_limit"
                self.body.clear()
            else:
                self.body.extend(chunk)
            return
        data = self.buffer + chunk
        start = 0
        for match in LINE_END.finditer(data):
            if match.group() == b"\r" and match.end() == len(data) and not eof:
                break
            self.read_line(data[start:match.start()])
            start = match.end()
        self.buffer = data[start:]
        if len(self.buffer) > MAX_SSE_EVENT_BYTES:
            self.error = "usage_observation_limit"
            self.buffer = b""

    def read_line(self, line):
        if self.first_line:
            line = line.removeprefix(b"\xef\xbb\xbf")
            self.first_line = False
        field, _, value = line.partition(b":")
        value = value.removeprefix(b" ")
        if field == b"data":
            self.event_size += len(value) + 1
            if self.event_size <= MAX_SSE_EVENT_BYTES:
                self.fields.append(value)
        elif field == b"event":
            self.event_type = value
        elif not line:
            if self.fields and self.event_size <= MAX_SSE_EVENT_BYTES:
                event = json_object(b"\n".join(self.fields))
                if self.protocol == "chat_completions":
                    self.observe(event)
                elif event.get("type", self.event_type.decode("ascii", errors="replace")) in (
                    "response.completed", "response.incomplete", "response.failed",
                ):
                    self.observe(event.get("response"))
            self.fields.clear()
            self.event_size = 0
            self.event_type = b""

    def observe(self, response):
        try:
            self.trace.observe(response, streaming=self.sse)
        except (ValueError, RecursionError):
            pass
        if isinstance(response, dict) and response.get("usage") is not None:
            usage = parse_usage(response["usage"], self.protocol)
            if usage is not None:
                self.usage = usage
            elif self.usage is None:
                self.error = "invalid_usage"

    def finish(self):
        if self.error:
            return
        if self.decoder and not self.decoder.eof:
            self.error = "invalid_content_encoding"
        elif self.sse:
            self.consume(b"", eof=True)
        else:
            self.observe(json_object(self.body))


def summary(attempts):
    totals = {field: sum(attempt[field] or 0 for attempt in attempts)
              for field in (*TOKEN_FIELDS, "spent_micro")}
    inputs = totals["hit_tokens"] + totals["miss_tokens"]
    protocols = sorted({attempt["transport_protocol"] for attempt in attempts})
    return {
        **totals,
        "attempt_count": len(attempts),
        "unknown_usage_count": sum(attempt["usage_known"] is False for attempt in attempts),
        "pending_count": sum(attempt["usage_known"] is None for attempt in attempts),
        "anomaly_count": sum(attempt["error"] is not None for attempt in attempts),
        "cache_hit_rate": totals["hit_tokens"] / inputs if inputs else None,
        "transport_protocols": protocols,
        "protocol_note": CHAT_NOTE if "chat_completions" in protocols else None,
    }


def settle(attempt, price, usage=None, error=None):
    attempt.update(usage_known=usage is not None, error=error)
    if usage is not None:
        attempt.update(usage, spent_micro=charge(
            usage["hit_tokens"] * price.p_hit + usage["miss_tokens"] * price.p_miss
            + usage["output_tokens"] * price.p_out,
        ))


class MeteredResponse(StreamingResponse):
    def __init__(self, upstream, attempt, price):
        self.upstream = upstream
        self.attempt = attempt
        self.price = price
        self.observer = UsageObserver(upstream, attempt["transport_protocol"],
                                      stream_requested=attempt["protocol_request"].get("stream") is True)
        self.error = "downstream_disconnected"
        super().__init__(self.forward(), status_code=upstream.status_code)
        self.raw_headers = end_to_end_headers(upstream.headers.raw)

    async def forward(self):
        try:
            # A transport can also supply an already buffered response.
            if self.upstream.is_stream_consumed:
                self.observer.consume(self.upstream.content)
                self.observer.decoder = None
                yield self.upstream.content
            else:
                async for chunk in self.upstream.aiter_raw():
                    self.observer.feed(chunk)
                    yield chunk
        except httpx.HTTPError:
            self.error = "upstream_stream_interrupted"
            raise
        else:
            self.observer.finish()
            self.error = self.observer.error
            if self.upstream.is_error:
                self.error = "upstream_http_error"
            elif self.observer.usage is None:
                self.error = self.error or "missing_terminal_usage"
            # Make settlement visible before the downstream client receives end-of-stream.
            self.attempt["protocol_response"] = self.observer.trace.public()
            settle(self.attempt, self.price, self.observer.usage, self.error)

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            if self.attempt["usage_known"] is None:
                settle(self.attempt, self.price, self.observer.usage, self.error)
            with anyio.CancelScope(shield=True):
                await self.upstream.aclose()


def create_meter_app(upstream_url=DEFAULT_UPSTREAM, *, price_book=None, upstream_transport=None,
                     external_access: ExternalMeterAccess | None = None, max_budget_micro: int | None = None):
    """Create a local proxy with a fixed upstream /v1 base and a process-local ledger."""
    base = httpx.URL(upstream_url)
    validate_budget(max_budget_micro)
    if max_budget_micro is not None and external_access is None:
        raise ValueError("a budget requires external meter access")
    if external_access and external_access.max_budget_micro is not None:
        if max_budget_micro not in (None, external_access.max_budget_micro):
            raise ValueError("conflicting external meter budgets")
        max_budget_micro = external_access.max_budget_micro
    if base.scheme not in {"http", "https"} or not base.host or base.query or base.fragment:
        raise ValueError("upstream_url must be an HTTP(S) API base without query or fragment")
    if external_access and (base.scheme != "https" or base.username or base.password):
        raise ValueError("external metering requires an HTTPS upstream without embedded credentials")
    default_price = (price_book or default_price_book()).model_copy()
    prices = {}
    ledgers = {}

    @asynccontextmanager
    async def lifespan(app):
        async with httpx.AsyncClient(
            transport=upstream_transport, timeout=120, trust_env=False,
            cookies=CookieJar(policy=RejectCookies()),
        ) as client:
            app.state.upstream = client
            yield

    app = FastAPI(lifespan=lifespan)

    def project_ledger(eval_case_id, harness_id):
        key = (eval_case_id, harness_id)
        attempts = ledgers.get(key, [])
        return {
            "eval_case_id": eval_case_id, "harness_id": harness_id,
            "price_book": prices.get(key, default_price),
            "attempts": attempts, "summary": budget_summary(attempts, max_budget_micro),
        }

    @app.get("/meter/{eval_case_id}/{harness_id}/ledger")
    async def get_ledger(eval_case_id: str, harness_id: str, request: Request):
        if external_access:
            external_access.authenticate(request, external_access.ledger_token)
        return project_ledger(eval_case_id, harness_id)

    @app.get("/meter/ledgers")
    async def get_ledgers(request: Request):
        if external_access:
            external_access.authenticate(request, external_access.ledger_token)
        return {
            "ledgers": [project_ledger(*key) for key in sorted(prices)],
            "summary": budget_summary([attempt for attempts in ledgers.values() for attempt in attempts],
                                      max_budget_micro),
        }

    @app.put("/meter/{eval_case_id}/{harness_id}/config")
    async def configure(eval_case_id: str, harness_id: str, price_book: PriceBook):
        if external_access:
            raise HTTPException(403, "external meter PriceBook is fixed")
        bound = prices.setdefault((eval_case_id, harness_id), price_book)
        if bound != price_book:
            raise HTTPException(409, "route PriceBook is locked")
        return {"price_book": bound}

    @app.post("/meter/{eval_case_id}/{harness_id}/v1/{upstream_path:path}")
    async def forward(eval_case_id: str, harness_id: str, upstream_path: str, request: Request):
        if "\\" in upstream_path or any(part in {".", ".."} for part in upstream_path.split("/")):
            raise HTTPException(400, "invalid upstream path")
        key = (eval_case_id, harness_id)
        if external_access:
            external_access.authenticate(request, external_access.client_token)
            if key != (external_access.case_id, external_access.harness_id) or upstream_path not in PROTOCOLS:
                raise HTTPException(404, "external meter route not found")
            if request.scope["query_string"]:
                raise HTTPException(400, "external meter does not accept query parameters")
        if external_access:
            buffer = bytearray()
            async for chunk in request.stream():
                if len(buffer) + len(chunk) > MAX_JSON_BYTES:
                    raise HTTPException(413, "external meter request too large")
                buffer.extend(chunk)
            raw_body = bytes(buffer)
        else:
            raw_body = await request.body()
        raw_path = request.scope.get("raw_path")
        path_parts = raw_path.split(b"/", 5) if raw_path is not None else []
        suffix = path_parts[5] if len(path_parts) == 6 else quote(upstream_path, safe="/").encode("ascii")
        target = base.raw_path.rstrip(b"/") + b"/" + suffix
        if request.scope["query_string"]:
            target += b"?" + request.scope["query_string"]
        headers = end_to_end_headers(request.headers.raw, request=True)
        body = json_object(raw_body, unique_members=external_access is not None)
        reservation = None
        price = prices.get(key, default_price)
        if external_access:
            if body.get("model") != external_access.model:
                raise HTTPException(400, "external meter model is fixed")
            tools = body.get("tools", [])
            if not isinstance(tools, list) or any(
                not isinstance(tool, dict) or tool.get("type") not in ("function", "custom") for tool in tools
            ):
                raise HTTPException(400, "hosted tools are disabled for the external meter")
            attempts = ledgers.get(key, ())
            if max_budget_micro is not None:
                budget = budget_summary(attempts, max_budget_micro)
                if budget["budget_limit_reached"]:
                    raise HTTPException(429, "external meter budget limit reached")
                raw_body, reservation = reserve_request(body, raw_body, upstream_path, price)
                if reservation["reserved_micro"] > budget["budget_remaining_micro"]:
                    raise HTTPException(429, "external meter budget limit reached")
            if len(attempts) >= external_access.max_attempts:
                raise HTTPException(429, "external meter attempt limit reached")
            headers = [(k, v) for k, v in headers if k.lower() in {b"accept", b"content-type"}]
            headers.append((b"authorization", f"Bearer {external_access.upstream_api_key}".encode()))
            target = base.raw_path.rstrip(b"/") + b"/" + upstream_path.encode("ascii")
        upstream_request = httpx.Request(request.method, base.copy_with(raw_path=target), headers=headers,
                                         content=raw_body)
        prices.setdefault(key, price)
        protocol = PROTOCOLS.get(upstream_path, "other")
        try:
            request_trace = project_request(body, protocol)
        except (ValueError, RecursionError):
            request_trace = {}
        attempt = {
            "attempt_id": uuid4().hex, "eval_case_id": eval_case_id, "harness_id": harness_id,
            "upstream_path": upstream_path, "transport_protocol": protocol,
            "protocol_note": CHAT_NOTE if protocol == "chat_completions" else None,
            "price_book": price.model_dump(), "status_code": None, "usage_known": None,
            "protocol_request": request_trace,
            **dict.fromkeys((*TOKEN_FIELDS, "spent_micro", "error")),
        }
        if reservation is not None:
            attempt.update(reservation)
        ledgers.setdefault(key, []).append(attempt)
        try:
            response = await app.state.upstream.send(upstream_request, stream=True)
        except httpx.RequestError as exc:
            settle(attempt, price, error="upstream_request_failed")
            raise HTTPException(502, "upstream request failed") from exc
        except BaseException:
            settle(attempt, price, error="upstream_request_interrupted")
            raise
        attempt["status_code"] = response.status_code
        return MeteredResponse(response, attempt, price)

    return app
