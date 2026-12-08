"""Late proof revocation handling orders, receipt adjudication and query exclusion."""
import json
import sqlite3
import subprocess
import sys
import unittest
from http.client import HTTPConnection
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread

from service.application import Application
from service.domain import workflow
from service.http_api import ApiServer
from service.scenario import load_steps, play
from tests.test_cycle import EvidenceCase

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURES = REPO_ROOT / "fixtures"

SHELF = "reading-room"
ACTOR = "lead-reader"
FILE = "plaque-engraving-file-2"
COPY = "engraving-receipt-60"
ORDER_ID = "rev-fr-from-50-arrived-80"

QUERY = {
    "words": "bateaux apprentis",
    "plaque": "boatwrights-square",
    "proof_set": "review-6",
    "original": "zh",
    "target": "fr",
    "paragraph": 2,
    "offset": [6, 38],
}

REVOCATION = {
    "shelf": SHELF,
    "revocation_id": ORDER_ID,
    "revoked_by": "Équipe Place des Voiles",
    "received_clock": 80,
    "effective_from": 50,
    "reason": "晚到的撤权记录：法文校样自业务刻度 50 起失效",
    "target": {"plaque": "boatwrights-square", "proof_set": "review-6",
               "language": "fr", "paragraph": 2, "kind": "translation"},
    "receipt_id": COPY,
    "issued_clock": 60,
    "work_started": True,
    "exception": {"requested_by": "engraving-desk", "granted": False,
                  "rationale": "刻字台不愿已投入的工序返工"},
}

CORRECTED_ROWS = [
    {"operation": "upsert", "scope": "published", "starts": 10, "until": 100,
     "document": "bulletin-fr-v2-left",
     "record": {"heading": "法文重签校样左半段",
                "quotation": "Les apprentis remettaient en état les bateaux du port.",
                "plaque": "boatwrights-square", "proof_set": "review-6", "language": "fr",
                "paragraph": 2, "offset": [0, 21], "kind": "translation",
                "credit": "Atelier du Quai", "approved": True}},
    {"operation": "upsert", "scope": "published", "starts": 10, "until": 100,
     "document": "bulletin-fr-v2-right",
     "record": {"heading": "法文重签校样右半段",
                "quotation": "Ils oeuvraient aux côtés des charpentiers du quai.",
                "plaque": "boatwrights-square", "proof_set": "review-6", "language": "fr",
                "paragraph": 2, "offset": [21, 44], "kind": "translation",
                "credit": "Atelier du Quai", "approved": True}},
]


class RevocationStoryTests(EvidenceCase):
    def start_story(self, copy=COPY, file=FILE):
        """Seed the morning edition, sign the engraving receipt at clock 60, reach clock 80."""
        self.seed()
        # The demo grant expires at 80; renew it so reads at clock 80 stay permitted.
        self.call("register-audience", self.sample["grant"] | {"expected_epoch": 1, "expires": 200})
        self.assertEqual(self.call("advance-evidence-clock",
                                   {"shelf": SHELF, "expected": 10, "clock": 60})["clock"], 60)
        self.call("open-plaque-proof-file", self.sample["request"] | {"file": file})
        self.call("prepare-evidence-copy",
                  {"file": file, "actor": ACTOR, "copy": copy, "turn": 1})
        issued = self.call("issue-evidence-copy",
                           {"file": file, "actor": ACTOR, "copy": copy})
        self.assertEqual(issued["status"], "issued")
        self.assertEqual(self.call("advance-evidence-clock",
                                   {"shelf": SHELF, "expected": 60, "clock": 80})["clock"], 80)
        return copy, file

    def revocation_for(self, **overrides):
        payload = json.loads(json.dumps(REVOCATION, ensure_ascii=False))
        payload.update(overrides)
        return payload

    def test_late_revocation_adjudicates_stop_and_reissue_and_is_idempotent(self):
        copy, file = self.start_story()
        order = self.call("register-proof-revocation", REVOCATION)

        # The handling order carries the ruling and the read-back destination/basis.
        self.assertEqual(order["order_id"], ORDER_ID)
        self.assertEqual(order["revocation_id"], ORDER_ID)
        self.assertEqual(order["status"], "adjudicated")
        self.assertFalse(order["replayed"])
        self.assertEqual(order["verdict"], "stop_and_reissue")
        self.assertEqual(order["decision"], "stop_and_reissue")
        self.assertEqual(order["destination"], "stopped_pending_reissue")
        self.assertEqual(order["revoked_count"], 2)
        self.assertEqual({f["document"] for f in order["revoked_fragments"]},
                         {"bulletin-2", "bulletin-3"})

        disposition = order["dispositions"][0]
        self.assertEqual(disposition["receipt_id"], copy)
        self.assertEqual(disposition["file"], file)
        self.assertEqual(disposition["verdict"], "stop_and_reissue")
        self.assertEqual(disposition["destination"], "stopped_pending_reissue")
        self.assertEqual(disposition["status"], "stopped")
        self.assertTrue(disposition["reissue_required"])
        self.assertEqual({h["document"] for h in disposition["overlap"]},
                         {"bulletin-2", "bulletin-3"})
        codes = {item["code"] for item in disposition["basis"]}
        self.assertIn("revoked_fragment_in_receipt_proof", codes)
        self.assertIn("receipt_issued_within_revoked_slice", codes)
        self.assertIn("stop_and_reissue_required", codes)
        timing = next(item for item in disposition["basis"]
                      if item["code"] == "receipt_issued_within_revoked_slice")
        self.assertEqual(timing["facts"]["effective_from"], 50)
        self.assertEqual(timing["facts"]["issued_clock"], 60)
        self.assertEqual(timing["facts"]["received_clock"], 80)
        self.assertTrue(any(item["code"] == "engraving_work_started" for item in order["basis"]))

        with self.app.storage.connection() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM proof_revocation_orders").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM revocation_dispositions").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM revocation_targets").fetchone()[0], 2)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM revoked_evidence").fetchone()[0], 2)
            self.assertEqual(
                db.execute("SELECT status FROM evidence_copies WHERE id=?", (copy,)).fetchone()[0],
                "stopped")

        # Retrying the same revocation returns the same order and creates no new order.
        retry = self.call("register-proof-revocation", REVOCATION)
        self.assertTrue(retry["replayed"])
        self.assertEqual(retry["order_id"], ORDER_ID)
        self.assertEqual(retry["verdict"], order["verdict"])
        self.assertEqual(retry["dispositions"], order["dispositions"])
        with self.app.storage.connection() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM proof_revocation_orders").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM revocation_dispositions").fetchone()[0], 1)

        # A reused identifier with a different record is a conflict, not a second order.
        self.expect_error("register-proof-revocation",
                          self.revocation_for(reason="a different late record"),
                          409, "revocation_conflict")

        # The entry read-back returns the persisted destination and basis.
        readback = self.call("read-revocation-order",
                             {"shelf": SHELF, "order_id": ORDER_ID})
        self.assertEqual(readback["verdict"], order["verdict"])
        self.assertEqual(readback["destination"], order["destination"])
        self.assertEqual(readback["dispositions"][0]["basis"], disposition["basis"])

        # New queries no longer recall the withdrawn French fragments.
        answer = self.call("reconcile-parallel-proof", self.sample["request"])
        self.assertEqual(answer["decision"]["state"], "parallel_span_incomplete")
        self.assertFalse(answer["decision"]["issuable"])
        self.assertEqual(answer["decision"]["target_gaps"], [[6, 38]])
        self.assertEqual([citation["document"] for citation in answer["citations"]], ["bulletin-1"])
        revoked_digests = {f["digest"] for f in order["revoked_fragments"]}
        self.assertTrue(all(c["revision"] not in revoked_digests for c in answer["citations"]))
        rendered = json.dumps(answer, ensure_ascii=False)
        self.assertNotIn("Les apprentis restauraient", rendered)
        self.assertNotIn("Ils travaillaient aux côtés", rendered)

        # The stopped receipt cannot be re-issued through the old copy.
        self.expect_error("issue-evidence-copy",
                          {"file": file, "actor": ACTOR, "copy": copy},
                          410, "copy_revoked")
        # The old turn no longer verifies against live evidence, so re-preparing it
        # is refused; the stopped destination is read back from the handling order.
        self.expect_error("prepare-evidence-copy",
                          {"file": file, "actor": ACTOR, "copy": copy, "turn": 1},
                          409, "review_required")
        self.assertEqual(
            self.call("read-revocation-order", {"shelf": SHELF, "order_id": ORDER_ID})
            ["dispositions"][0]["status"], "stopped")

    def test_revoked_fragments_can_never_be_assembled_into_a_new_proof(self):
        copy, file = self.start_story()
        order = self.call("register-proof-revocation", REVOCATION)
        revoked_digests = {f["digest"] for f in order["revoked_fragments"]}

        # A corrected French edition replaces the withdrawn fragments.
        staged = self.call("stage-plaque-proof-sheets",
                           {"shelf": SHELF, "edition": "french-resign-edition",
                            "expected_generation": 1, "rows": CORRECTED_ROWS})
        self.assertEqual(staged["accepted"], 2)
        published = self.call("publish-plaque-proof-sheets",
                              {"shelf": SHELF, "edition": "french-resign-edition",
                               "expected_generation": 1})
        self.assertEqual(published["generation"], 2)

        request = {**self.sample["request"],
                   "query": {**QUERY, "words": "bateaux remettraient"}}
        answer = self.call("reconcile-parallel-proof", request)
        self.assertEqual(answer["edition"], "french-resign-edition")
        self.assertEqual(answer["decision"]["state"], "parallel_proof_ready")
        self.assertTrue(answer["decision"]["issuable"])
        self.assertEqual(answer["decision"]["credit"], "Atelier du Quai")
        self.assertEqual([c["document"] for c in answer["citations"]],
                         ["bulletin-1", "bulletin-fr-v2-left", "bulletin-fr-v2-right"])
        self.assertTrue(all(c["revision"] not in revoked_digests for c in answer["citations"]))

        # Re-sign on a fresh turn and a fresh copy identifier.
        follow = self.call("refine-evidence-question",
                           {"file": file, "actor": ACTOR, "expected_turn": 1,
                            "change": {"words": "bateaux remettraient"}})
        self.assertEqual(follow["turn"], 2)
        self.call("prepare-evidence-copy",
                  {"file": file, "actor": ACTOR, "copy": "engraving-receipt-80-resign", "turn": 2})
        reissued = self.call("issue-evidence-copy",
                             {"file": file, "actor": ACTOR, "copy": "engraving-receipt-80-resign"})
        self.assertEqual(reissued["status"], "issued")
        self.assertEqual(reissued["edition"], "french-resign-edition")
        self.assertTrue(all(c["revision"] not in revoked_digests for c in reissued["citations"]))
        # The original handling order remains a single adjudication of the old receipt.
        listing = self.call("list-revocation-orders", {"shelf": SHELF})
        self.assertEqual(listing["count"], 1)
        fragments = self.call("list-revoked-fragments", {"shelf": SHELF})
        self.assertEqual(fragments["count"], 2)

    def test_exception_continuation_needs_authority_and_still_excludes_revoked_fragments(self):
        copy, file = self.start_story(copy="receipt-exception", file="file-exception")
        exception_rev = self.revocation_for(
            revocation_id="rev-exception-granted", receipt_id=copy,
            exception={"requested_by": "engraving-desk", "granted": True,
                       "authority": "rights-council-deviation-7",
                       "rationale": "已经凿刻的工序无法返工"})
        order = self.call("register-proof-revocation", exception_rev)
        self.assertEqual(order["verdict"], "continue_with_exception")
        self.assertEqual(order["destination"], "exception_continued")
        disposition = order["dispositions"][0]
        self.assertEqual(disposition["status"], "issued")
        self.assertFalse(disposition["reissue_required"])
        self.assertTrue(any(b["code"] == "exception_authority_accepted" for b in disposition["basis"]))
        with self.app.storage.connection() as db:
            self.assertEqual(
                db.execute("SELECT status FROM evidence_copies WHERE id=?", (copy,)).fetchone()[0],
                "issued")

        # The exception only covers the already-started physical work: new proofs still
        # cannot assemble the withdrawn French fragments.
        answer = self.call("reconcile-parallel-proof", self.sample["request"])
        self.assertEqual(answer["decision"]["state"], "parallel_span_incomplete")
        self.assertEqual([c["document"] for c in answer["citations"]], ["bulletin-1"])
        # Re-validating the old copy against the changed live proof is refused as stale.
        self.expect_error("issue-evidence-copy",
                          {"file": file, "actor": ACTOR, "copy": copy}, 410, "copy_stale")

        # A claimed exception without an authorizing authority is rejected at admission.
        self.expect_error(
            "register-proof-revocation",
            self.revocation_for(revocation_id="rev-exception-bad", receipt_id=copy,
                                exception={"granted": True}),
            422, "invalid_action_input")

    def test_revocation_without_named_receipt_discovers_issued_receipt(self):
        copy, file = self.start_story(copy="receipt-12", file="counter-question-12")
        order = self.call("register-proof-revocation", {
            "shelf": SHELF, "revocation_id": "rev-auto-discovery",
            "target": {"language": "fr", "paragraph": 2},
            "effective_from": 50, "received_clock": 80})
        self.assertEqual(len(order["dispositions"]), 1)
        self.assertEqual(order["dispositions"][0]["receipt_id"], "receipt-12")
        self.assertEqual(order["verdict"], "stop_and_reissue")

    def test_revocation_admission_and_action_aliases(self):
        self.seed()
        # Selector that matches no stored fragment is a 422 domain rejection.
        self.expect_error("register-proof-revocation", {
            "shelf": SHELF, "revocation_id": "rev-empty-target",
            "target": {"language": "de"}, "effective_from": 1, "received_clock": 10},
            422, "revocation_target_empty")
        # Malformed digest is an input validation failure.
        self.expect_error("register-proof-revocation", {
            "shelf": SHELF, "revocation_id": "rev-bad-digest",
            "digests": ["not-a-digest"], "effective_from": 1},
            422, "invalid_action_input")
        # Unknown shelf.
        self.expect_error("register-proof-revocation", {
            "shelf": "missing-shelf", "revocation_id": "rev-ghost-shelf",
            "target": {"language": "fr"}, "effective_from": 1},
            404, "shelf_unknown")
        # Unknown explicitly named receipt.
        self.expect_error("register-proof-revocation", {
            "shelf": SHELF, "revocation_id": "rev-ghost-receipt",
            "target": {"language": "fr"}, "receipt_id": "no-such-receipt",
            "effective_from": 50, "received_clock": 80},
            404, "receipt_unknown")

        # Alternate entry-point vocabulary reaches the same handler and read-back.
        aliased = self.call("register-revocation", {
            "shelf": SHELF, "revocation_id": "rev-alias-entry",
            "target": {"language": "fr"}, "effective_from": 10})
        self.assertEqual(aliased["order_id"], "rev-alias-entry")
        self.assertEqual(aliased["verdict"], "revocation_recorded")
        shown = self.call("show-revocation-order",
                          {"shelf": SHELF, "order_id": "rev-alias-entry"})
        self.assertEqual(shown["order_id"], "rev-alias-entry")
        listed = self.call("list-revocations", {"shelf": SHELF})
        self.assertEqual(listed["count"], 1)
        fragments = self.call("list-revoked-fragments", {"shelf": SHELF})
        self.assertEqual({f["document"] for f in fragments["revoked_fragments"]},
                         {"bulletin-2", "bulletin-3"})


class LegacySchemaMigrationTests(unittest.TestCase):
    def test_old_evidence_copies_check_migrates_and_order_stops_receipt(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "legacy.sqlite3"
        app = Application(path, workflow.configure, workflow.ACTIONS)
        play(app, load_steps(FIXTURES / "demo.json")[:9])

        # Downgrade evidence_copies to the pre-revocation CHECK constraint.
        raw = sqlite3.connect(path)
        raw.execute("PRAGMA foreign_keys=OFF")
        raw.execute("""CREATE TABLE evidence_copies_legacy (
            id TEXT PRIMARY KEY, file TEXT NOT NULL, turn INTEGER NOT NULL,
            status TEXT NOT NULL CHECK(status IN ('pending','issued','withdrawn')),
            proof TEXT NOT NULL,
            FOREIGN KEY(file,turn) REFERENCES saved_questions(file,turn))""")
        raw.execute("INSERT INTO evidence_copies_legacy SELECT id,file,turn,status,proof FROM evidence_copies")
        raw.execute("DROP TABLE evidence_copies")
        raw.execute("ALTER TABLE evidence_copies_legacy RENAME TO evidence_copies")
        raw.commit()
        raw.close()

        # Reopening through the service runs the additive migration.
        reopened = Application(path, workflow.configure, workflow.ACTIONS)
        with reopened.storage.connection() as db:
            schema_sql = db.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name='evidence_copies'").fetchone()[0]
            self.assertIn("stopped", schema_sql)
            self.assertEqual(
                db.execute("SELECT status FROM evidence_copies WHERE id='receipt-12'").fetchone()[0],
                "issued")

        order = reopened.dispatch("register-proof-revocation", {
            "shelf": SHELF, "revocation_id": "legacy-rev-1",
            "target": {"language": "fr", "paragraph": 2},
            "receipt_id": "receipt-12",
            "effective_from": 50, "received_clock": 80, "issued_clock": 60})[0]
        self.assertEqual(order["verdict"], "stop_and_reissue")
        with reopened.storage.connection() as db:
            self.assertEqual(
                db.execute("SELECT status FROM evidence_copies WHERE id='receipt-12'").fetchone()[0],
                "stopped")


class RevocationFixtureAndTransportTests(unittest.TestCase):
    def test_revocation_fixture_plays_all_steps(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        app = Application(Path(directory.name) / "rev.sqlite3", workflow.configure, workflow.ACTIONS)
        result = play(app, load_steps(FIXTURES / "revocation.json"))
        self.assertEqual(result["passed"], 23)
        self.assertEqual(result["steps"][10]["result"]["verdict"], "stop_and_reissue")
        self.assertEqual(result["steps"][11]["result"]["replayed"], True)
        self.assertEqual(result["steps"][14]["result"]["error"]["code"], "copy_revoked")
        self.assertEqual(result["steps"][20]["result"]["status"], "issued")

    def test_cli_runs_revocation_fixture_and_lists_actions(self):
        with TemporaryDirectory() as directory:
            db = Path(directory) / "cli.sqlite3"
            demo = subprocess.run(
                [sys.executable, "-m", "service", "--db", str(db),
                 "demo", "--scenario", str(FIXTURES / "revocation.json")],
                cwd=REPO_ROOT, check=False, capture_output=True, text=True)
            self.assertEqual(demo.returncode, 0, demo.stderr)
            payload = json.loads(demo.stdout)
            self.assertEqual(payload["passed"], 23)

        actions = subprocess.run([sys.executable, "-m", "service", "actions"],
                                  cwd=REPO_ROOT, check=True, capture_output=True, text=True)
        names = json.loads(actions.stdout)["actions"]
        for name in ("register-proof-revocation", "read-revocation-order",
                     "list-revocation-orders", "list-revoked-fragments",
                     "register-revocation", "show-revocation-order"):
            self.assertIn(name, names)

    def test_http_entry_dispatches_revocation(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        app = Application(Path(directory.name) / "http.sqlite3", workflow.configure, workflow.ACTIONS)
        play(app, load_steps(FIXTURES / "demo.json")[:9])
        server = ApiServer(("127.0.0.1", 0), app)
        self.addCleanup(server.server_close)
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        worker.start()
        self.addCleanup(worker.join, 2)
        self.addCleanup(server.shutdown)

        conn = HTTPConnection(*server.server_address, timeout=5)
        self.addCleanup(conn.close)
        body = json.dumps({
            "shelf": SHELF, "revocation_id": "http-rev-1",
            "target": {"language": "fr", "paragraph": 2}, "receipt_id": "receipt-12",
            "effective_from": 50, "received_clock": 80, "issued_clock": 60})
        conn.request("POST", "/v1/actions/register-proof-revocation", body,
                     {"Content-Type": "application/json"})
        response = conn.getresponse()
        self.assertEqual(response.status, 200)
        envelope = json.loads(response.read())
        self.assertFalse(envelope["replayed"])
        self.assertEqual(envelope["result"]["verdict"], "stop_and_reissue")

        conn2 = HTTPConnection(*server.server_address, timeout=5)
        self.addCleanup(conn2.close)
        conn2.request("GET", "/v1/actions")
        listed = json.loads(conn2.getresponse().read())
        self.assertIn("register-proof-revocation", listed["actions"])


if __name__ == "__main__":
    unittest.main()
