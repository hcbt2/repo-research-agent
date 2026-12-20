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
    text = atom.removeprefix(fact["subject"].casefold() + " ")
    text = re.sub(r"^requires[-_]python\s*(?:is|=|:)\s*(?=[<>=!~])", "python", text)
    text = re.sub(r"^python\s+(?:version\s+)?(?:requirement|constraint)\s*(?:is|:)\s*", "python", text)
    text = re.sub(r"^build[-_]backend\s*=\s*", "build backend is ", text)
    value = re.fullmatch(patterns[key], text.replace('"', "").replace("'", ""))
    if value:
        return value[1] == normalize(fact["value"])
    return None


def covers(citation, ref):
    return (all(citation[k] == ref[k] for k in ("repository", "commit", "path"))
            and citation["start_line"] <= ref["start_line"] <= ref["end_line"] <= citation["end_line"])


def atoms(statement):
    # Do not split dependency environment markers or decimal version numbers.
    return re.split(r";(?!\s*(?:python_version|sys_platform|platform_|extra\b))\s*|"
                    r"(?<=\.)\s+(?=[A-Z])|[。；]|\n+|\s+and\s+(?=(?:requires )?Python\s*[>=<])",
                    statement)


def evaluate(facts, claims, labels=None, *, artifact_digest=None):
    """Labels are keyed by the immutable digest of each anonymous submission."""
    positive = {f["checkpoint_id"] for f in facts if f["polarity"] == "SUPPORTED"}
    covered, errors, pending, seen = set(), set(), {}, set()
    correct = supported = 0
    seen_facts = set()
    stale = {f["checkpoint_id"]: "unanswered" for f in facts if f["stale"]}
    for claim in claims:
        if claim["status"] != "SUPPORTED":
            continue
        rubric = claim.get("rubric") or claim.get("checkpoint")
        for part in atoms(claim["statement"]):
            atom = normalize(part)
            scope = claim.get("repository")
            identity = (scope, rubric, atom)
            if not atom or identity in seen:
                continue
            seen.add(identity)
            packet = dict(statement=part, citations=claim["citations"], rubric=rubric)
            token = digest([artifact_digest, digest(claim), packet])
            if not facts or claim.get("verdict"):
                label = (labels or {}).get(token)
                if label:
                    correct += label.get("correct") is True
                    supported += label.get("supported") is True and bool(packet["citations"])
                else:
                    pending[token] = packet
                continue
            label = (labels or {}).get(token)
            candidates = [f for f in facts if rubric in {f["checkpoint_id"], f["dimension"]}]
            exact = [f for f in facts if atom in map(normalize, f["assertions"])]
            if exact:
                candidates = exact
            if len(candidates) == 1:
                target = candidates[0]
                candidates += [f for f in facts if f != target and f["attribute"] == target["attribute"]
                               and f["subject"] == target["subject"]]
            candidates = [f for f in candidates if not scope or f["subject"] == scope]
            hits = [f for f in candidates if match(atom, f)]
            if label:
                if label.get("checkpoint") is None:
                    correct += label.get("correct") is True
                    supported += label.get("supported") is True and bool(packet["citations"])
                    continue
                hits = [f for f in facts if f["checkpoint_id"] == label["checkpoint"]
                        and (not scope or f["subject"] == scope)]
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
            if (key, valid) in seen_facts:
                seen.remove(identity)
                continue
            seen_facts.add((key, valid))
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
                covered_ids=sorted(covered), pending=pending, facts_digest=digest(facts), scorer="v3",
                scorer_digest=sha256(Path(__file__).read_bytes()).hexdigest())


def submissions(record):
    """Rebuild claims from original reports even if a v2 adapter lost the rubric."""
    report = record.get("report")
    if not report:
        return record["artifact"]["claims"]
    sources = report["evidence"]

    def citations(keys):
        return [dict(repository=sources[k]["repo_identity"], commit=sources[k]["commit_sha"],
                     path=sources[k]["path"], start_line=sources[k]["start_line"],
                     end_line=sources[k]["end_line"]) for k in keys if k in sources]

    claims = [dict(id=c["claim_id"], supplemented=c.get("supplemented", False), rubric=c["rubric"], statement=c["statement"], status=c["status"],
                   repository=row["snapshot"]["repo_identity"], citations=citations(c["evidence_ids"]))
              for row in report["matrix"] for cell in row["cells"].values() for c in cell["claims"]]
    claims.extend(dict(id=v["verdict_id"], verdict=True, rubric=v["rubric"], statement=v["conclusion"],
                       status=v["status"], citations=citations(k for side in v["sides"] for k in side["evidence_ids"]))
                  for v in report["verdicts"] if v["status"] == "SUPPORTED")
    return claims
