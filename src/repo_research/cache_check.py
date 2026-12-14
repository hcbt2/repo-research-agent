import json
import re

import httpx


SYSTEM_PROMPT = "Review the supplied repository notes and answer the final request in one short sentence."
TOOLS = [{
    "type": "function", "name": "read_notes", "description": "Read a repository notes section.",
    "parameters": {
        "type": "object", "properties": {"section": {"type": "string"}},
        "required": ["section"], "additionalProperties": False,
    },
}]


def message(role, content):
    return {"type": "message", "role": role, "content": content}


def notes_pair(section, paragraphs):
    call_id = "call_" + section
    observations = [
        f"{section} observation {index:03d}. The adapter checks configuration, records the state "
        f"transition and passes the validated item to worker slot {index % 17}."
        for index in range(paragraphs)
    ]
    return [
        {"type": "function_call", "call_id": call_id, "name": "read_notes",
         "arguments": json.dumps({"section": section})},
        {"type": "function_call_output", "call_id": call_id,
         "output": "original\n" + "\n".join(observations)},
    ]


def controlled_histories(experiment):
    system = message("system", SYSTEM_PROMPT)
    question = message("user", "Identify the responsibility shared by these observations.")
    follow_up = message("user", "Name one state transition relevant to that responsibility.")
    old_pair = notes_pair("archive", 220)
    latest_pair = notes_pair("current", 100)
    for scenario in ("append", "rewrite", "reset"):
        initial = message("user", f"Inspect the repository notes for experiment {experiment}, {scenario}.")
        baseline = [system, initial, *old_pair, *latest_pair, question]
        rounds = [("baseline", baseline)]
        if scenario == "append":
            rounds.append(("append", [*baseline, follow_up]))
        elif scenario == "rewrite":
            revised_output = {**old_pair[1], "output": old_pair[1]["output"].replace("original", "revision", 1)}
            rounds.append(("rewrite", [system, initial, old_pair[0], revised_output, *latest_pair,
                                       question, follow_up]))
        else:
            checkpoint = message("user", json.dumps({
                "summary": f"Experiment {experiment}. Repository observations trace validated items through adapters.",
                "open_questions": ["Which state transition marks the handoff?"],
            }))
            reset = [system, checkpoint, *latest_pair, question]
            rounds.extend([("reheat", reset), ("follow_up", [*reset, follow_up])])
        yield scenario, rounds


def measurement(phase, attempt, previous_rate, request_error):
    hit, miss = attempt["hit_tokens"], attempt["miss_tokens"]
    rate = hit / (hit + miss) if attempt["usage_known"] and hit + miss else None
    return {
        "phase": phase, **attempt, "cache_hit_rate": rate,
        "hit_rate_delta": rate - previous_rate if rate is not None and previous_rate is not None else None,
        "request_error": request_error,
    }


async def check_cache(proxy_url, eval_case_id, harness_id, model, *, api_key=None, transport=None):
    """Send fixed replay histories through the proxy and read the measured result of each round."""
    if any(not re.fullmatch(r"[A-Za-z0-9_-]+", part) for part in (eval_case_id, harness_id)):
        raise ValueError("route identifiers must contain only letters, digits, underscores or hyphens")
    base = httpx.URL(proxy_url)
    if base.scheme not in {"http", "https"} or not base.host or base.query or base.fragment:
        raise ValueError("proxy_url must be an HTTP(S) base without query or fragment")
    route = f"{str(base).rstrip('/')}/meter/{eval_case_id}/{harness_id}"
    headers = {"authorization": f"Bearer {api_key}"} if api_key else {}
    skeleton = {
        "model": model, "stream": True, "store": False, "max_output_tokens": 128,
        "tools": TOOLS, "tool_choice": "none", "parallel_tool_calls": False,
    }
    scenarios = {}
    observed = []

    async with httpx.AsyncClient(
        headers=headers, timeout=120, transport=transport, trust_env=False,
    ) as client:
        async def get_ledger():
            response = await client.get(route + "/ledger")
            response.raise_for_status()
            return response.json()

        ledger = await get_ledger()
        if ledger["attempts"]:
            raise ValueError("cache-check requires a fresh evaluation route")

        for scenario, rounds in controlled_histories(f"{eval_case_id}/{harness_id}"):
            results = []
            previous_rate = None
            for phase, history in rounds:
                request_error = None
                try:
                    async with client.stream("POST", route + "/v1/responses",
                                             json={**skeleton, "input": history}) as response:
                        async for _ in response.aiter_raw():
                            pass
                        if not response.is_success:
                            request_error = f"http_{response.status_code}"
                except httpx.RequestError as exc:
                    request_error = type(exc).__name__
                ledger = await get_ledger()
                attempts = ledger["attempts"]
                if ([attempt["attempt_id"] for attempt in attempts[:-1]] != observed
                        or len(attempts) != len(observed) + 1):
                    raise ValueError("expected one new metered attempt per cache-check round")
                attempt = attempts[-1]
                observed.append(attempt["attempt_id"])
                result = measurement(phase, attempt, previous_rate, request_error)
                previous_rate = result["cache_hit_rate"]
                results.append(result)
            scenarios[scenario] = {"rounds": results}
            if scenario == "reset":
                scenarios[scenario]["first_reheat"] = results[1]

    measured = [round_ for scenario in scenarios.values() for round_ in scenario["rounds"]]
    return {
        "eval_case_id": eval_case_id, "harness_id": harness_id, "model": model,
        "price_book": ledger["price_book"], "scenarios": scenarios,
        "spent_micro": ledger["summary"]["spent_micro"],
        "unknown_usage_count": ledger["summary"]["unknown_usage_count"],
        "complete": all(row["usage_known"] and not row["error"] and not row["request_error"] for row in measured),
    }
