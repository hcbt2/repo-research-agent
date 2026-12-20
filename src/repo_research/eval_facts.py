"""Offline only. An undecided atom never contributes to the lower bound."""
from hashlib import sha256
import json
from pathlib import Path
import re


def digest(data):
    return sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def normalize(text):
    text = " ".join(text.casefold().replace(chr(96), "").split()).rstrip(".。!")
    text = re.sub(r"\s*(>=|<=|==|!=|~=|>|<)\s*", r"\1", text)
    text = re.sub(r"(?:a )?minimum werkzeug version of ", "werkzeug>=", text)
    return re.sub(r"\b(?:requires|needs|declares) python", "python", text)


def match(atom, fact):
    if atom in map(normalize, fact["assertions"]):
        return True
    key = fact["attribute"]
    if key not in {"build_backend", "requires_python", "werkzeug"}:
        return None
    patterns = {
        "build_backend": r"(?:the )?(?:build[-_ ]backend(?: is|:|=)?\s*|uses )([\w.:-]+)(?: for builds)?",
        "requires_python": r"(?:requires[-_])?python([<>=!~.,\d*]+)",
        "werkzeug": r"(?:flask (?:requires |depends on )?)?werkzeug([<>=!~.,\d*]+)",
    }
    value = re.fullmatch(patterns[key], atom.removeprefix(fact["subject"] + " "))
    if value:
        return value[1] == normalize(fact["value"])
    return None


def covers(citation, ref):
    return (all(citation[k] == ref[k] for k in ("repository", "commit", "path"))
            and citation["start_line"] <= ref["start_line"] <= ref["end_line"] <= citation["end_line"])


def evaluate(facts, claims, labels=None):
    """Labels are keyed by the immutable digest of each anonymous submission."""
    positive = {f["checkpoint_id"] for f in facts if f["polarity"] == "SUPPORTED"}
    covered, errors, pending, seen = set(), set(), {}, set()
    correct = supported = 0
    stale = {f["checkpoint_id"]: "unanswered" for f in facts if f["stale"]}
    for claim in claims:
        if claim["status"] != "SUPPORTED":
            continue
        rubric = claim.get("rubric") or claim.get("checkpoint")
        for part in re.split(r";\s*|(?<=\.)\s+(?=[A-Z])|。", claim["statement"]):
            atom = normalize(part)
            if not atom or (rubric, atom) in seen:
                continue
            seen.add((rubric, atom))
            packet = dict(statement=part, citations=claim["citations"], rubric=rubric)
            token = digest(packet)
            label = (labels or {}).get(token)
            candidates = [f for f in facts if rubric in {f["checkpoint_id"], f["dimension"]}]
            if len(candidates) == 1:
                target = candidates[0]
                candidates += [f for f in facts if f != target and f["attribute"] == target["attribute"]
                               and f["subject"] == target["subject"]]
            hits = [f for f in candidates if match(atom, f)]
            if label:
                hits = [f for f in facts if f["checkpoint_id"] == label["checkpoint"]]
            if len(hits) != 1:
                if not any(match(atom, f) is False for f in candidates):
                    pending[token] = packet
                for f in candidates:
                    if f["stale"] and stale[f["checkpoint_id"]] == "unanswered":
                        stale[f["checkpoint_id"]] = "pending"
                continue
            f, = hits
            key = f["checkpoint_id"]
            valid = key in positive if not label else label["correct"] is True
            proof = bool(f["groups"]) and all(
                any(covers(c, r) for r in group for c in claim["citations"]) for group in f["groups"]
            )
            proof = proof and (label["supported"] is True if label else valid)
            correct += valid
            supported += proof
            if valid and proof and key in positive:
                covered.add(key)
            if key not in positive and not valid:
                errors.add(key)
            if f["stale"]:
                stale[key] = "retained" if not valid else "corrected"
            elif valid:
                for other in facts:
                    if other["stale"] and other["subject"] == f["subject"] and (
                        other["attribute"] == f["attribute"] or len(positive) == 1
                    ) and stale[other["checkpoint_id"]] != "retained":
                        stale[other["checkpoint_id"]] = "corrected"
    return dict(coverage=[len(covered), len(positive)], correctness=[correct, len(seen)],
                support=[supported, len(seen)], stale=stale, adversarial=sorted(errors - stale.keys()),
                pending=pending, facts_digest=digest(facts), scorer="v3",
                scorer_digest=sha256(Path(__file__).read_bytes()).hexdigest())
