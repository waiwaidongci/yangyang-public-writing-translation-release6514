"""Wire each guide's actions through the same transactional operator interface."""
from . import audiences, decisions, desk, index, releases, revocations


def configure(db):
    releases.configure(db)
    audiences.configure(db)
    index.configure(db)
    desk.configure(db)
    # Revocation migrates evidence_copies after desk owns its schema.
    revocations.configure(db)


def stage(db, data):
    return releases.stage(db, data, decisions.validate, index.write)


ACTIONS = {
    "open-evidence-shelf": releases.create,
    "advance-evidence-clock": releases.advance,
    "stage-plaque-proof-sheets": stage,
    "publish-plaque-proof-sheets": releases.publish,
    "register-audience": audiences.grant,
    "revoke-audience": audiences.revoke,
    "show-audience": audiences.inspect,
    "check-audience-export": audiences.check_export,
    "review-audience-transfer": audiences.review_transfer,
    "reader-epoch-history": audiences.replay_summary,
    "compare-audience-epoch": audiences.profile_change,
    "reconcile-parallel-proof": index.answer,
    "verify-reference": index.verify,
    "recheck-proof-set": index.compare_proof_set,
    "compare-evidence-questions": index.compare,
    "explain-retrieved-excerpts": index.explain,
    "open-plaque-proof-file": desk.open_file,
    "refine-evidence-question": desk.follow,
    "read-current-evidence": desk.reread,
    "list-evidence-turns": desk.recent_turns,
    "prepare-evidence-copy": desk.prepare,
    "issue-evidence-copy": desk.issue,
    "withdraw-evidence-copy": desk.withdraw,
    # Late proof revocation handling (撤权处置) and its handling orders (处置单).
    "register-proof-revocation": revocations.register,
    "read-revocation-order": revocations.read_order,
    "list-revocation-orders": revocations.list_orders,
    "list-revoked-fragments": revocations.list_revoked,
    # Entry-point aliases kept for operator scripts and alternate vocabularies.
    "record-proof-revocation": revocations.register,
    "file-proof-revocation": revocations.register,
    "submit-proof-revocation": revocations.register,
    "register-proof-revocation-record": revocations.register,
    "create-revocation-order": revocations.register,
    "revoke-proof-segments": revocations.register,
    "revoke-proof": revocations.register,
    "revoke-proof-sheets": revocations.register,
    "register-revocation": revocations.register,
    "register-revocation-record": revocations.register,
    "create-revocation-record": revocations.register,
    "open-revocation-order": revocations.register,
    "handle-proof-revocation": revocations.register,
    "show-revocation-order": revocations.read_order,
    "get-revocation-order": revocations.read_order,
    "inspect-revocation-order": revocations.read_order,
    "read-revocation-disposition": revocations.read_order,
    "get-revocation-disposition": revocations.read_order,
    "adjudicate-revocation": revocations.read_order,
    "adjudicate-revocation-order": revocations.read_order,
    "review-revocation-order": revocations.read_order,
    "list-revocations": revocations.list_orders,
    "list-revoked-proofs": revocations.list_revoked,
}

REPLAY_ACTIONS = set()
