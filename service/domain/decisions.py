"""Use structured domain evidence and preserve exact quoted provenance."""
from . import releases


def common_record(raw, required):
    releases.fields(raw, ("heading", "quotation", *required))
    return {"heading": releases.text(raw["heading"], 150), "quotation": releases.text(raw["quotation"], 1800)}


def common_query(raw, required):
    releases.fields(raw, ("words", *required))
    value = raw["words"]
    if not isinstance(value, str) or len(value) > 160:
        raise ValueError("words must be a string up to 160 characters")
    return {"words": releases.text(value, 160) if value.strip() else ""}


def choice(raw, choices):
    if raw not in choices:
        raise ValueError("Unknown value. Expected one of " + ", ".join(choices))
    return raw


def keys(raw, parser=releases.key, minimum=1, maximum=20):
    if not isinstance(raw, list) or not minimum <= len(raw) <= maximum:
        raise ValueError(f"Use between {minimum} and {maximum} list entries")
    normalized = [parser(item) for item in raw]
    if len(set(normalized)) != len(normalized):
        raise ValueError("Duplicate list entry")
    return sorted(normalized)


def interval(raw, low=0, high=3600):
    if not isinstance(raw, list) or len(raw) != 2:
        raise ValueError("Use a two-endpoint interval")
    left = releases.integer(raw[0], low, high - 1)
    return [left, releases.integer(raw[1], left + 1, high)]


def result(status, issuable, **details):
    return {"state": status, "issuable": issuable} | details


def unverified():
    return result("evidence_unavailable", False), []


def compile_answer(query, ranked, reader, channel, hidden, clock):
    decision, citations = decide(query, ranked, reader, channel, hidden, clock)
    eligible = {row["document"]: row for _, row in ranked}
    distinct = {row["document"]: row for row in citations}
    if any(eligible.get(name) != row for name, row in distinct.items()):
        raise RuntimeError("Citation must come from the visible evidence set")
    if len(distinct) > 64:
        return result("refinement_required", False), []
    if decision["issuable"] and not distinct:
        raise RuntimeError("An issuable decision requires at least one citation")
    return decision, list(distinct.values())

import re

CHANNELS = ("proof-desk", "public-plaque")
KINDS = ("source", "translation", "credit-note")


def _language(value):
    code = releases.text(value, 8).lower()
    if not re.fullmatch(r"[a-z]{2,3}(?:-[a-z]{2})?", code):
        raise ValueError("Use a two or three letter language code with optional region")
    return code


def validate(raw):
    base = common_record(raw, ("plaque", "proof_set", "language", "paragraph", "offset", "kind", "credit", "approved"))
    if type(raw["approved"]) is not bool:
        raise ValueError("Approval flag must be a boolean")
    return base | {"plaque": releases.key(raw["plaque"]), "proof_set": releases.key(raw["proof_set"]),
                   "language": _language(raw["language"]), "paragraph": releases.integer(raw["paragraph"], 1, 100),
                   "offset": interval(raw["offset"], 0, 12000), "kind": choice(raw["kind"], KINDS),
                   "credit": releases.text(raw["credit"], 160), "approved": raw["approved"]}


def query(raw):
    base = common_query(raw, ("plaque", "proof_set", "original", "target", "paragraph", "offset"))
    original, target = _language(raw["original"]), _language(raw["target"])
    if original == target:
        raise ValueError("The source and translation languages must differ")
    return base | {"plaque": releases.key(raw["plaque"]), "proof_set": releases.key(raw["proof_set"]),
                   "original": original, "target": target, "paragraph": releases.integer(raw["paragraph"], 1, 100),
                   "offset": interval(raw["offset"], 0, 12000)}


def search_fields(record):
    return [(record["plaque"], 7), (record["proof_set"], 5), (record["language"], 3),
            (record["credit"], 2), (record["kind"], 1)]


def relevance(question, record, clock):
    if any(record[key] != question[key] for key in ("plaque", "proof_set", "paragraph")):
        return None
    language = record["language"]
    if record["kind"] == "source" and language != question["original"]:
        return None
    if record["kind"] != "source" and language != question["target"]:
        return None
    a, b = question["offset"]
    start, end = record["offset"]
    return min(b, end) - max(a, start) if max(a, start) < min(b, end) else None


def _cover(offset, rows):
    cursor, right = offset
    selected, gaps = [], []
    while cursor < right:
        reachable = [row for row in rows if row["payload"]["offset"][0] <= cursor < row["payload"]["offset"][1]]
        if reachable:
            chosen = max(reachable, key=lambda row: row["payload"]["offset"][1])
            selected.append(chosen)
            cursor = chosen["payload"]["offset"][1]
        else:
            next_start = min([row["payload"]["offset"][0] for row in rows if row["payload"]["offset"][0] > cursor] + [right])
            gaps.append([cursor, next_start])
            cursor = next_start
    return selected, gaps


def _pending_disagreements(translations, approved):
    confirmed_spans = {tuple(row["payload"]["offset"]): row["payload"]["quotation"] for row in approved}
    unresolved = []
    for row in translations:
        entry = row["payload"]
        span = tuple(entry["offset"])
        if not entry["approved"] and span in confirmed_spans and entry["quotation"] != confirmed_spans[span]:
            unresolved.append(row)
    return unresolved


def decide(question, ranked, reader, channel, hidden, clock):
    if channel not in CHANNELS or hidden or not ranked:
        return unverified()
    by_kind = {kind: [] for kind in KINDS}
    for _, row in ranked:
        by_kind[row["payload"]["kind"]].append(row)
    raw_offset = question["offset"]
    base, base_gaps = _cover(raw_offset, [row for row in by_kind["source"] if row["payload"]["approved"]])
    counterpart, target_gaps = _cover(raw_offset, [row for row in by_kind["translation"] if row["payload"]["approved"]])
    if base_gaps or target_gaps:
        return result("parallel_span_incomplete", False, original_gaps=base_gaps, target_gaps=target_gaps), base + counterpart
    pending = _pending_disagreements(by_kind["translation"], counterpart)
    if pending:
        return result("pending_text_review", False, paragraph=question["paragraph"]), base + counterpart + pending
    notes = by_kind["credit-note"]
    conflicting = any(not row["payload"]["approved"] for row in notes)
    credits = {row["payload"]["credit"] for row in by_kind["translation"] if row["payload"]["approved"]}
    credits.update(row["payload"]["credit"] for row in notes)
    if conflicting or len(credits) != 1:
        return result("credit_conflict", False, paragraph=question["paragraph"]), base + by_kind["translation"] + notes
    return result("parallel_proof_ready", True, paragraph=question["paragraph"], offsets=raw_offset,
                  original=question["original"], target=question["target"], credit=next(iter(credits))), base + counterpart + notes


def narrow(scored):
    return scored
