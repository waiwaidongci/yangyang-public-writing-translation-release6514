"""Late proof revocations and the handling orders that adjudicate engraving receipts.

A revocation record (撤权记录) arrives after the business clock has moved past the
slice it declares invalid.  Registering one opens exactly one handling order
(处置单) keyed by the revocation identifier: retries with the same record return
the stored order and never insert a second one.

The order resolves the exact immutable evidence revisions that are withdrawn,
removes them from every new retrieval (see :mod:`service.domain.index`), finds
the already-issued engraving receipt(s) whose delivered proof cites them, and
rules on each receipt:

* ``stop_and_reissue`` — the receipt's proof carries revoked fragments, so the
  receipt is stopped (``evidence_copies.status='stopped'``) and a fresh proof and
  copy must be re-signed from non-revoked evidence;
* ``continue_with_exception`` — only when an authoritative exception grant is
  supplied for the already-started physical work.  The receipt stays issued, but
  revoked fragments still never enter any new proof or re-issuance.

The order response is the read-back entry: it carries the ruling (``verdict``),
the receipt destination (``destination`` / ``status``) and the structured basis
(``basis``) with the clock ordering  effective-from <= issued-at < received-at.
"""
import json
import re

from ..codec import encode, payload_hash
from ..errors import ServiceError
from . import decisions, releases

#: Rulings available inside a handling order.
STOP_AND_REISSUE = "stop_and_reissue"
CONTINUE_WITH_EXCEPTION = "continue_with_exception"
UNAFFECTED = "unaffected"

VERDICTS = (STOP_AND_REISSUE, CONTINUE_WITH_EXCEPTION, UNAFFECTED)

#: Where a ruled receipt ends up in the handoff lifecycle.
DESTINATION = {
    STOP_AND_REISSUE: "stopped_pending_reissue",
    CONTINUE_WITH_EXCEPTION: "exception_continued",
    UNAFFECTED: "unchanged",
}

ORDER_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}\Z")
TEXT_MAX = 280
CLOCK_MAX = 10 ** 9


def configure(db):
    db.execute("""CREATE TABLE IF NOT EXISTS proof_revocation_orders (
        order_id TEXT PRIMARY KEY,
        shelf TEXT NOT NULL REFERENCES live_shelf(id),
        request_digest TEXT NOT NULL,
        record TEXT NOT NULL,
        result TEXT NOT NULL,
        verdict TEXT NOT NULL,
        received_clock INTEGER NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS revoked_evidence (
        shelf TEXT NOT NULL REFERENCES live_shelf(id),
        document TEXT NOT NULL,
        digest TEXT NOT NULL,
        order_id TEXT NOT NULL REFERENCES proof_revocation_orders(order_id),
        effective_from INTEGER NOT NULL,
        received_clock INTEGER NOT NULL,
        PRIMARY KEY(shelf,document,digest)
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS revocation_targets (
        order_id TEXT NOT NULL REFERENCES proof_revocation_orders(order_id),
        shelf TEXT NOT NULL,
        document TEXT NOT NULL,
        digest TEXT NOT NULL,
        snapshot TEXT NOT NULL,
        PRIMARY KEY(order_id,shelf,document,digest)
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS revocation_dispositions (
        order_id TEXT NOT NULL REFERENCES proof_revocation_orders(order_id),
        receipt_id TEXT NOT NULL,
        file TEXT NOT NULL,
        turn INTEGER NOT NULL,
        verdict TEXT NOT NULL,
        destination TEXT NOT NULL,
        copy_status TEXT NOT NULL,
        overlap TEXT NOT NULL,
        basis TEXT NOT NULL,
        exception TEXT,
        PRIMARY KEY(order_id,receipt_id)
    )""")
    # Older databases created evidence_copies with only pending/issued/withdrawn.
    row = db.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='evidence_copies'").fetchone()
    if row is not None and "stopped" not in row["sql"]:
        db.execute("""CREATE TABLE evidence_copies_revocation_migrated (
            id TEXT PRIMARY KEY, file TEXT NOT NULL, turn INTEGER NOT NULL,
            status TEXT NOT NULL CHECK(status IN ('pending','issued','withdrawn','stopped')),
            proof TEXT NOT NULL,
            FOREIGN KEY(file,turn) REFERENCES saved_questions(file,turn)
        )""")
        db.execute("""INSERT INTO evidence_copies_revocation_migrated
                      SELECT id,file,turn,status,proof FROM evidence_copies""")
        db.execute("DROP TABLE evidence_copies")
        db.execute("ALTER TABLE evidence_copies_revocation_migrated RENAME TO evidence_copies")


def _order_id(raw):
    value = None
    for name in ("revocation_id", "order_id", "record_id", "id"):
        if raw.get(name) is not None:
            value = raw[name]
            break
    if not isinstance(value, str) or not ORDER_ID.fullmatch(value):
        raise ValueError("Expected a revocation/order identifier of 1–128 identifier characters")
    return value


def _clock(raw, names, default=None):
    for name in names:
        if raw.get(name) is not None:
            return releases.integer(raw[name], 0, CLOCK_MAX)
    if default is not None:
        return default
    raise ValueError(f"Expected an integer clock for one of {', '.join(names)}")


def _text(raw, names, default=None, maximum=TEXT_MAX):
    for name in names:
        if raw.get(name) is not None:
            return releases.text(raw[name], maximum)
    if default is not None:
        return default
    raise ValueError(f"Expected text for one of {', '.join(names)}")


def _string_list(raw, names):
    for name in names:
        value = raw.get(name)
        if value is None:
            continue
        if isinstance(value, str):
            value = [value]
        if not isinstance(value, list) or not 1 <= len(value) <= 32:
            raise ValueError(f"Field {name} must be one to 32 identifiers")
        result = []
        for item in value:
            if not isinstance(item, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,47}", item):
                raise ValueError(f"Field {name} contains an invalid document identifier")
            if item not in result:
                result.append(item)
        return result
    return []


def _bool(raw, names, default=False):
    for name in names:
        if raw.get(name) is not None:
            value = raw[name]
            if type(value) is not bool:
                raise ValueError(f"Field {name} must be a boolean")
            return value
    return default


def _exception(raw):
    nested = raw.get("exception") if isinstance(raw.get("exception"), dict) else {}
    granted = nested.get("granted", raw.get("exception_granted", raw.get("granted", False)))
    if type(granted) is not bool:
        raise ValueError("exception.granted must be a boolean")
    authority = nested.get("authority", raw.get("exception_authority", raw.get("authority")))
    if authority is not None:
        authority = releases.text(authority, 160)
    requested_by = nested.get("requested_by", raw.get("exception_requested_by"))
    if requested_by is not None:
        requested_by = releases.text(requested_by, 160)
    rationale = nested.get("rationale", raw.get("exception_reason", raw.get("rework_note")))
    if rationale is not None:
        rationale = releases.text(rationale, TEXT_MAX)
    if granted and not authority:
        raise ValueError("An exception continuation requires an authorizing authority")
    if not nested and not any(raw.get(name) is not None for name in
                             ("exception_granted", "exception_authority", "authority",
                              "exception_reason", "rework_note")):
        return None
    return {"requested_by": requested_by, "granted": granted, "authority": authority,
            "rationale": rationale}


def normalize(raw):
    """Validate and canonicalize a revocation record, accepting common aliases."""
    if not isinstance(raw, dict):
        raise ValueError("Expected a revocation object")
    shelf = releases.key(raw["shelf"])
    order_id = _order_id(raw)

    target_raw = {}
    for container in ("target", "filter", "criteria", "selector", "scope_filter"):
        if isinstance(raw.get(container), dict):
            target_raw = raw[container]
            break
    target = {}
    for key in ("plaque", "proof_set", "language", "paragraph", "kind"):
        if key in target_raw and target_raw[key] is not None:
            target[key] = target_raw[key]
        if raw.get(key) is not None:
            target[key] = raw[key]
    if "plaque" in target:
        target["plaque"] = releases.key(target["plaque"])
    if "proof_set" in target:
        target["proof_set"] = releases.key(target["proof_set"])
    if "language" in target:
        target["language"] = decisions._language(target["language"])
    if "paragraph" in target:
        target["paragraph"] = releases.integer(target["paragraph"], 1, 100)
    if "kind" in target:
        target["kind"] = decisions.choice(target["kind"], decisions.KINDS)

    documents = _string_list(raw, ("documents", "document", "docs"))
    digests = []
    for name in ("digests", "digest", "revisions"):
        value = raw.get(name)
        if value is None:
            continue
        if isinstance(value, str):
            value = [value]
        if not isinstance(value, list) or not 1 <= len(value) <= 32:
            raise ValueError(f"Field {name} must be one to 32 revision digests")
        for item in value:
            if not isinstance(item, str) or not re.fullmatch(r"[0-9a-f]{64}", item):
                raise ValueError("Revision digests must use 64 lower-case hexadecimal characters")
            if item not in digests:
                digests.append(item)
        break

    receipt_id = None
    for name in ("receipt_id", "receipt", "copy_id", "copy", "receipt_ref", "copy_ref"):
        if raw.get(name) is not None:
            receipt_id = releases.key(raw[name])
            break
    receipt_ids = _string_list(raw, ("receipt_ids", "receipts", "copies"))
    if receipt_id and receipt_id not in receipt_ids:
        receipt_ids.insert(0, receipt_id)

    effective_from = _clock(raw, ("effective_from", "from_clock", "invalid_from", "effective_at",
                                  "valid_from", "valid_from_clock", "since", "from"))
    received_clock = None
    for name in ("received_clock", "received_at_clock", "at_clock", "clock"):
        if raw.get(name) is not None:
            received_clock = releases.integer(raw[name], 0, CLOCK_MAX)
            break
    issued_clock = None
    for name in ("issued_clock", "issued_at_clock", "receipt_clock"):
        if raw.get(name) is not None:
            issued_clock = releases.integer(raw[name], 0, CLOCK_MAX)
            break

    return {
        "shelf": shelf,
        "order_id": order_id,
        "revoked_by": _text(raw, ("revoked_by", "source", "revoking_party", "actor"), default="unknown-rights-holder", maximum=160),
        "reason": _text(raw, ("reason", "statement", "description", "note", "memo"),
                        default=f"撤权记录：目标法文校样自业务刻度 {effective_from} 起失效"),
        "target": target,
        "documents": documents,
        "digests": digests,
        "receipt_ids": receipt_ids,
        "effective_from": effective_from,
        "received_clock": received_clock,
        "issued_clock": issued_clock,
        "work_started": _bool(raw, ("work_started", "engraving_started", "started")),
        "exception": _exception(raw),
    }


def _fragment(row):
    payload = json.loads(row["record"])
    return {
        "document": row["document"],
        "digest": row["digest"],
        "scope": row["scope"],
        "language": payload.get("language"),
        "kind": payload.get("kind"),
        "paragraph": payload.get("paragraph"),
        "offset": payload.get("offset"),
        "heading": payload.get("heading"),
        "starts": row["starts"],
        "until": row["until"],
    }


def _resolve_targets(db, shelf, data):
    if not data["target"] and not data["documents"] and not data["digests"]:
        raise ValueError("Specify a revocation target selector or explicit documents/digests")
    rows = db.execute("SELECT * FROM document_revisions WHERE shelf=? ORDER BY document,digest",
                     (shelf["id"],)).fetchall()
    matches = []
    for row in rows:
        payload = json.loads(row["record"])
        if data["documents"] and row["document"] not in data["documents"]:
            continue
        if data["digests"] and row["digest"] not in data["digests"]:
            continue
        for key, wanted in data["target"].items():
            got = payload.get(key)
            if key == "language":
                got = str(got or "").lower()
                wanted = str(wanted).lower()
            if got != wanted:
                break
        else:
            matches.append(_fragment(row))
    # Deterministic order and de-duplication by revision key.
    unique = {(item["document"], item["digest"]): item for item in matches}
    return [unique[key] for key in sorted(unique)]


def _receipt_rows(db, shelf, data):
    if data["receipt_ids"]:
        rows = []
        for receipt_id in data["receipt_ids"]:
            row = db.execute("""SELECT c.id AS id, c.file AS file, c.turn AS turn, c.status AS status,
                                      c.proof AS proof, f.actor AS actor, f.channel AS channel
                               FROM evidence_copies c JOIN question_files f ON f.id=c.file
                               WHERE c.id=? AND f.shelf=?""", (receipt_id, shelf["id"])).fetchone()
            if row is None:
                raise ServiceError(404, "receipt_unknown",
                                   f"Engraving receipt {receipt_id} is unavailable on shelf {shelf['id']}")
            rows.append(dict(row))
        return rows
    return [dict(row) for row in db.execute("""SELECT c.id AS id, c.file AS file, c.turn AS turn,
                                                      c.status AS status, c.proof AS proof,
                                                      f.actor AS actor, f.channel AS channel
                                               FROM evidence_copies c JOIN question_files f ON f.id=c.file
                                               WHERE f.shelf=? AND c.status='issued' ORDER BY c.id""",
                                            (shelf["id"],)).fetchall()]


def _overlap(db, shelf, receipt, revoked_keys):
    saved = db.execute("SELECT request, edition FROM saved_questions WHERE file=? AND turn=?",
                       (receipt["file"], receipt["turn"])).fetchone()
    if saved is None:
        return []
    query = json.loads(saved["request"])
    rows = db.execute("""SELECT d.* FROM edition_contents c
                         JOIN document_revisions d
                           ON d.shelf=c.shelf AND d.document=c.document AND d.digest=c.digest
                         WHERE c.shelf=? AND c.edition=?""", (shelf["id"], saved["edition"])).fetchall()
    hits = []
    for row in rows:
        if (row["document"], row["digest"]) not in revoked_keys:
            continue
        payload = json.loads(row["record"])
        if decisions.relevance(query, payload, shelf["clock"]) is None:
            continue
        hits.append(_fragment(row))
    return sorted(hits, key=lambda item: (item["document"], item["digest"]))


def _basis_common(data):
    basis = [{
        "code": "revocation_record_received",
        "statement": f"撤权记录 {data['order_id']} 于业务刻度 {data['received_clock']} 送达，撤权方为 {data['revoked_by']}。",
        "facts": {"order_id": data["order_id"], "received_clock": data["received_clock"],
                  "revoked_by": data["revoked_by"], "reason": data["reason"]},
    }, {
        "code": "withdrawal_effective_slice",
        "statement": f"记录声明目标法文校样自刻度 {data['effective_from']} 起失效，撤回范围以解析出的证据版本为准。",
        "facts": {"effective_from": data["effective_from"], "target": data["target"],
                  "documents": data["documents"], "digests": data["digests"]},
    }, {
        "code": "new_queries_exclude_revoked_fragments",
        "statement": "撤权登记后，所有新的并行校样查询只从在架且未被撤回的证据版本组装，被撤回片段不会进入任何新证明或引文。",
        "facts": {"policy": "revoked_revision_excluded_from_retrieval"},
    }]
    if data["work_started"]:
        basis.append({
            "code": "engraving_work_started",
            "statement": "刻字台报告工序已经投入；返工成本属于执行影响，不构成恢复撤回片段效力的授权。",
            "facts": {"work_started": True},
        })
    return basis


def _adjudicate(data, receipt, overlap):
    """Pure ruling over one receipt; returns the disposition dict."""
    exception = data["exception"]
    time_facts = {}
    if data["issued_clock"] is not None:
        time_facts["issued_clock"] = data["issued_clock"]
        time_facts["effective_from"] = data["effective_from"]
        time_facts["received_clock"] = data["received_clock"]
        if data["issued_clock"] >= data["effective_from"]:
            timing = {
                "code": "receipt_issued_within_revoked_slice",
                "statement": (f"回执签发刻度 {data['issued_clock']} 不早于撤权生效刻度 "
                              f"{data['effective_from']}（记录于 {data['received_clock']} 才送达）："
                              "晚到记录的失效切片溯及签发时点，回执交付的法文在签发时已落入失效区间。"),
                "facts": time_facts,
            }
        else:
            timing = {
                "code": "receipt_issued_before_revocation_slice",
                "statement": (f"回执签发刻度 {data['issued_clock']} 早于撤权生效刻度 "
                              f"{data['effective_from']}；但撤回登记后该证据版本对新证明一律不可用。"),
                "facts": time_facts,
            }
    else:
        timing = None

    overlap_basis = {
        "code": "revoked_fragment_in_receipt_proof",
        "statement": f"回执 {receipt['id']} 的签发证明命中 {len(overlap)} 个被撤回法文证据版本。",
        "facts": {"receipt_id": receipt["id"], "file": receipt["file"], "turn": receipt["turn"],
                  "proof": receipt["proof"],
                  "overlap": [{"document": h["document"], "digest": h["digest"], "offset": h["offset"]}
                              for h in overlap]},
    }

    if not overlap:
        verdict = UNAFFECTED
        destination = DESTINATION[verdict]
        basis = [{"code": "receipt_unaffected",
                  "statement": "该回执的签发版次与查询区间均未命中被撤回片段，回执维持原状态。",
                  "facts": {"receipt_id": receipt["id"]}}]
        if timing:
            basis.insert(1, timing)
        return {
            "receipt_id": receipt["id"], "copy": receipt["id"], "copy_id": receipt["id"],
            "file": receipt["file"], "turn": receipt["turn"], "actor": receipt.get("actor"),
            "channel": receipt.get("channel"), "issued_clock": data["issued_clock"],
            "proof": receipt["proof"], "previous_status": receipt["status"], "status": receipt["status"],
            "verdict": verdict, "decision": verdict, "disposition": verdict,
            "destination": destination, "route": destination, "reissue_required": False,
            "work_started": data["work_started"], "overlap": overlap, "overlap_count": len(overlap),
            "basis": basis, "grounds": basis, "exception": exception,
        }

    if exception and exception["granted"] and exception["authority"]:
        verdict = CONTINUE_WITH_EXCEPTION
        destination = DESTINATION[verdict]
        basis = [overlap_basis]
        if timing:
            basis.append(timing)
        basis.append({
            "code": "exception_authority_accepted",
            "statement": f"已登记权威例外授权（{exception['authority']}），允许已开工刻字工序带例外继续；"
                         "该例外不改变检索禁令，撤回片段仍不得拼入任何新证明或重新签发。",
            "facts": {"authority": exception["authority"], "requested_by": exception["requested_by"],
                      "rationale": exception["rationale"]},
        })
        return {
            "receipt_id": receipt["id"], "copy": receipt["id"], "copy_id": receipt["id"],
            "file": receipt["file"], "turn": receipt["turn"], "actor": receipt.get("actor"),
            "channel": receipt.get("channel"), "issued_clock": data["issued_clock"],
            "proof": receipt["proof"], "previous_status": receipt["status"], "status": receipt["status"],
            "verdict": verdict, "decision": verdict, "disposition": verdict,
            "destination": destination, "route": destination, "reissue_required": False,
            "work_started": data["work_started"], "overlap": overlap, "overlap_count": len(overlap),
            "basis": basis, "grounds": basis, "exception": exception,
        }

    basis = [overlap_basis]
    if timing:
        basis.append(timing)
    basis.append({
        "code": "stop_and_reissue_required",
        "statement": ("撤回片段构成该回执证明的适用译片，且没有权威例外授权；按交付闸门与"
                      "“撤回片段不得拼进任何新证明”的硬约束，回执停用并须以未撤回证据重签。"
                      "刻字台的返工成本主张仅记录在案，不能替代撤权方或有权机关的例外授权。"),
        "facts": {"rule": "revoked_fragments_may_not_enter_any_new_proof",
                  "exception_requested": bool(exception and not exception["granted"]),
                  "exception_rationale": exception["rationale"] if exception else None},
    })
    return {
        "receipt_id": receipt["id"], "copy": receipt["id"], "copy_id": receipt["id"],
        "file": receipt["file"], "turn": receipt["turn"], "actor": receipt.get("actor"),
        "channel": receipt.get("channel"), "issued_clock": data["issued_clock"],
        "proof": receipt["proof"], "previous_status": receipt["status"], "status": "stopped",
        "verdict": STOP_AND_REISSUE, "decision": STOP_AND_REISSUE, "disposition": STOP_AND_REISSUE,
        "destination": DESTINATION[STOP_AND_REISSUE], "route": DESTINATION[STOP_AND_REISSUE],
        "receipt_status": "stopped", "copy_status": "stopped", "reissue_required": True,
        "work_started": data["work_started"], "overlap": overlap, "overlap_count": len(overlap),
        "basis": basis, "grounds": basis, "exception": exception,
        "next_steps": [
            "stage-plaque-proof-sheets",
            "publish-plaque-proof-sheets",
            "refine-evidence-question",
            "prepare-evidence-copy",
            "issue-evidence-copy",
        ],
    }


def _order_payload(data, targets, dispositions, basis):
    if dispositions:
        named = next((d for d in dispositions if d["receipt_id"] in data["receipt_ids"]), None)
        head = named or dispositions[0]
        verdict = head["verdict"]
        destination = head["destination"]
    else:
        verdict = "revocation_recorded"
        destination = "order_open_without_receipt"
    return {
        "order_id": data["order_id"],
        "revocation_id": data["order_id"],
        "kind": "proof_revocation_handling_order",
        "status": "adjudicated",
        "state": "adjudicated",
        "shelf": data["shelf"],
        "revoked_by": data["revoked_by"],
        "reason": data["reason"],
        "target": data["target"],
        "effective_from": data["effective_from"],
        "received_clock": data["received_clock"],
        "issued_clock": data["issued_clock"],
        "work_started": data["work_started"],
        "revoked_fragments": targets,
        "revoked_count": len(targets),
        "verdict": verdict,
        "decision": verdict,
        "disposition": verdict,
        "ruling": verdict,
        "destination": destination,
        "outcome": destination,
        "basis": basis,
        "grounds": basis,
        "dispositions": dispositions,
        "affected_receipts": dispositions,
        "receipts": dispositions,
        "query_policy": "new_queries_exclude_revoked_fragments",
        "entry_action": "register-proof-revocation",
        "read_back_action": "read-revocation-order",
    }


def register(db, raw):
    data = normalize(raw)
    shelf = releases.head(db, data["shelf"])
    if data["received_clock"] is None:
        data["received_clock"] = shelf["clock"]
    request_digest = payload_hash(data)

    former = db.execute("SELECT request_digest, result FROM proof_revocation_orders WHERE order_id=?",
                        (data["order_id"],)).fetchone()
    if former is not None:
        if former["request_digest"] != request_digest:
            raise ServiceError(409, "revocation_conflict",
                               "Same revocation identifier was used for a different revocation record")
        return json.loads(former["result"]) | {"replayed": True}

    targets = _resolve_targets(db, shelf, data)
    if not targets:
        raise ServiceError(422, "revocation_target_empty",
                           "No stored proof fragment matches the revocation target")

    revoked_keys = {(item["document"], item["digest"]) for item in targets}
    dispositions = []
    for receipt in _receipt_rows(db, shelf, data):
        overlap = _overlap(db, shelf, receipt, revoked_keys)
        disposition = _adjudicate(data, receipt, overlap)
        if disposition["verdict"] == STOP_AND_REISSUE:
            # 停用回执：evidence_copies 生命周期转入 stopped，重签必须走新副本。
            db.execute("UPDATE evidence_copies SET status='stopped' WHERE id=? AND file=?",
                       (receipt["id"], receipt["file"]))
        dispositions.append(disposition)

    basis = _basis_common(data)
    order = _order_payload(data, targets, dispositions, basis)

    # Parent order first so every child row satisfies its foreign key.
    db.execute("""INSERT INTO proof_revocation_orders
                   (order_id,shelf,request_digest,record,result,verdict,received_clock)
                   VALUES(?,?,?,?,?,?,?)""",
               (data["order_id"], shelf["id"], request_digest, encode(data), encode(order),
                order["verdict"], data["received_clock"]))
    for fragment in targets:
        db.execute("""INSERT OR IGNORE INTO revoked_evidence
                      (shelf,document,digest,order_id,effective_from,received_clock)
                      VALUES(?,?,?,?,?,?)""",
                   (shelf["id"], fragment["document"], fragment["digest"], data["order_id"],
                    data["effective_from"], data["received_clock"]))
        db.execute("""INSERT OR IGNORE INTO revocation_targets
                      (order_id,shelf,document,digest,snapshot) VALUES(?,?,?,?,?)""",
                   (data["order_id"], shelf["id"], fragment["document"], fragment["digest"],
                    encode(fragment)))
    for disposition in dispositions:
        db.execute("""INSERT INTO revocation_dispositions
                      (order_id,receipt_id,file,turn,verdict,destination,copy_status,overlap,basis,exception)
                      VALUES(?,?,?,?,?,?,?,?,?,?)""",
                   (data["order_id"], disposition["receipt_id"], disposition["file"], disposition["turn"],
                    disposition["verdict"], disposition["destination"], disposition["status"],
                    encode(disposition["overlap"]), encode(disposition["basis"]),
                    encode(disposition["exception"]) if disposition["exception"] else None))
    return order | {"replayed": False}


def read_order(db, raw):
    if not isinstance(raw, dict):
        raise ValueError("Expected an object")
    shelf_id = releases.key(raw["shelf"])
    shelf = releases.head(db, shelf_id)
    order_id = _order_id(raw)
    row = db.execute("SELECT result FROM proof_revocation_orders WHERE shelf=? AND order_id=?",
                     (shelf["id"], order_id)).fetchone()
    if row is None:
        raise ServiceError(404, "revocation_order_unknown", "Revocation handling order is unavailable")
    return json.loads(row["result"])


def list_orders(db, raw):
    releases.fields(raw, ("shelf",), ("limit", "verdict"))
    shelf = releases.head(db, raw["shelf"])
    limit = releases.integer(raw.get("limit", 25), 1, 100)
    rows = db.execute("""SELECT order_id, verdict, received_clock, created_at, result
                         FROM proof_revocation_orders WHERE shelf=?
                         ORDER BY rowid DESC LIMIT ?""", (shelf["id"], limit)).fetchall()
    orders = []
    for row in rows:
        summary = json.loads(row["result"])
        orders.append({
            "order_id": row["order_id"], "revocation_id": row["order_id"],
            "verdict": row["verdict"], "destination": summary["destination"],
            "received_clock": row["received_clock"], "created_at": row["created_at"],
            "revoked_count": summary["revoked_count"],
            "disposition_count": len(summary["dispositions"]),
        })
    return {"shelf": shelf["id"], "count": len(orders), "orders": orders}


def list_revoked(db, raw):
    releases.fields(raw, ("shelf",), ("order_id",))
    shelf = releases.head(db, raw["shelf"])
    if raw.get("order_id") is not None:
        order_id = _order_id({"order_id": raw["order_id"]})
        rows = db.execute("""SELECT r.document, r.digest, r.order_id, r.effective_from, r.received_clock,
                                    t.snapshot
                             FROM revoked_evidence r JOIN revocation_targets t
                               ON t.order_id=r.order_id AND t.shelf=r.shelf
                              AND t.document=r.document AND t.digest=r.digest
                             WHERE r.shelf=? AND r.order_id=? ORDER BY r.document,r.digest""",
                          (shelf["id"], order_id)).fetchall()
    else:
        rows = db.execute("""SELECT document, digest, order_id, effective_from, received_clock, NULL AS snapshot
                             FROM revoked_evidence WHERE shelf=? ORDER BY order_id,document,digest""",
                          (shelf["id"],)).fetchall()
    fragments = []
    for row in rows:
        item = {"document": row["document"], "digest": row["digest"], "order_id": row["order_id"],
                "effective_from": row["effective_from"], "received_clock": row["received_clock"]}
        if row["snapshot"]:
            snapshot = json.loads(row["snapshot"])
            item.update({key: snapshot.get(key) for key in
                         ("language", "kind", "paragraph", "offset", "heading", "starts", "until")})
        fragments.append(item)
    return {"shelf": shelf["id"], "count": len(fragments), "revoked_fragments": fragments}
