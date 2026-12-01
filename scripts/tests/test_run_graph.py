"""Exercise the run directory and the host's dispatch contract."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))

from graph_contract import normalize_plan
from run_graph import initialize, load_snapshot, step


def node(key, *requires, **fields):
    return {"id": key, "requires": [{"id": item} for item in requires], **fields}


def plan(*nodes, **fields):
    return {"schema_version": 2, "nodes": list(nodes), **fields}


def event(job, kind, **fields):
    return {"type": kind, "reservation_id": job["reservation_id"], **fields}


def write_item(item, *, key=None, status="ok"):
    data = {
        "item_id": item["item_id"] if key is None else key,
        "status": status, "findings": [], "evidence": [], "confidence": "high",
        "errors": [] if status == "ok" else ["failed fixture"],
    }
    Path(item["artifact_ref"]).write_text(json.dumps(data), encoding="utf-8")


class RunCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.root = self.base / "run"
        self.owner = "test-driver"

    def initialize(self, raw):
        self.state = initialize(normalize_plan(raw), self.root, self.base, "session", self.owner)
        return self.state

    def request(self, *events, **fields):
        auth = {key: self.state[key] for key in ("run_id", "owner_epoch")}
        return {**auth, "owner": self.owner, "expected_seq": self.state["seq"], "events": list(events), **fields}

    def tick(self, *events, **fields):
        self.state = step(self.root, self.request(*events, **fields))
        return self.state

    def snapshot(self):
        return load_snapshot(self.root)

    def cli(self, *args, payload=None):
        result = subprocess.run(
            [sys.executable, SCRIPTS / "run_graph.py", *args], check=False,
            input=None if payload is None else json.dumps(payload), capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)


class DispatchTests(RunCase):
    def test_zero_child_slots_still_allow_inline_work(self):
        self.initialize(plan(node("child"), node("local", executor="inline")))
        result = self.tick(limit=0)
        job, = result["dispatch"]
        self.assertEqual(job["items"][0]["item_id"], "local")
        self.assertEqual(result["waiting"], {"child": "subagent slots"})

    def test_cli_refills_only_after_current_result_and_close(self):
        source = self.base / "plan.json"
        source.write_text(json.dumps(plan(node("a"), node("b"), node("c", "a"))))
        self.state = self.cli("init", source, "--run-root", self.root, "--project-root", self.base,
                              "--owner", self.owner, "--session-id", "session")
        self.state = self.cli("step", self.root, payload=self.request())
        a, b = self.state["dispatch"]
        self.assertEqual([job["items"][0]["item_id"] for job in (a, b)], ["a", "b"])
        write_item(a["items"][0])
        done = event(a, "complete", agent_id="A")
        self.state = self.cli("step", self.root, payload=self.request(
            event(a, "spawned", agent_id="A"), event(b, "spawned", agent_id="B"), done,
        ))
        self.assertEqual(self.state["dispatch"], [])
        self.assertEqual(self.state["close"], {a["reservation_id"]: "A"})
        self.state = self.cli("step", self.root, payload=self.request(event(a, "closed", agent_id="A")))
        job, = self.state["dispatch"]
        self.assertEqual(job["items"][0]["item_id"], "c")
        self.assertEqual(self.state["wait_ids"], ["B"])
        self.assertEqual(self.snapshot().items["b"]["status"], "running")
        before = (self.root / "ledger.jsonl").read_bytes()
        self.tick(done)
        self.assertEqual((self.root / "ledger.jsonl").read_bytes(), before)

    def test_missing_result_blocks_only_consumers(self):
        self.initialize(plan(node("a"), node("b", "a"), node("c")))
        first, second = self.tick()["dispatch"]
        self.assertEqual(second["items"][0]["item_id"], "c")
        self.tick(event(first, "spawned", agent_id="A"), event(first, "complete", agent_id="A"),
                  event(first, "closed", agent_id="A"))
        rows = self.snapshot().items
        self.assertEqual([rows[key]["status"] for key in "abc"], ["failed", "blocked", "running"])

    def test_gate_order_and_exact_target(self):
        self.initialize(plan(node("send", executor="inline"), gates=[
            {"before": "send", "type": "verify"}, {"before": "send", "type": "approval"},
        ]))
        approval = {"type": "gate", "before": "send", "kind": "approval", "verdict": "pass", "evidence": "user reply"}
        with self.assertRaisesRegex(ValueError, "verification"):
            self.tick(approval)
        self.assertEqual(self.tick()["dispatch"], [])
        result = self.tick({**approval, "kind": "verify", "evidence": "exact result"}, approval)
        self.assertEqual(result["dispatch"][0]["executor"], "inline")
        self.assertEqual(result["dispatch"][0]["items"][0]["item_id"], "send")

    def test_write_effect_proof_keeps_path_after_slot_closes(self):
        self.initialize(plan(node("a", writes=["src"]), node("b", reads=["src/a.py"]), node("c", writes=["docs"])))
        a, c = self.tick()["dispatch"]
        self.assertEqual(c["items"][0]["item_id"], "c")
        write_item(a["items"][0])
        self.tick(event(a, "spawned", agent_id="A"), event(a, "complete", agent_id="A"),
                  event(a, "closed", agent_id="A"))
        self.assertEqual(self.state["waiting"]["b"], "path held by a")
        b, = self.tick(event(a, "effects_verified"))["dispatch"]
        self.assertEqual(b["items"][0]["item_id"], "b")

    def test_group_shares_one_slot_and_has_distinct_results(self):
        self.initialize(plan(*(node(key, batch="audit") for key in ("a/b", "a__b", "c", "d", "e"))))
        a, = self.tick(limit=1)["dispatch"]
        self.assertEqual(len(a["items"]), 4)
        self.assertEqual(len({item["artifact_ref"] for item in a["items"]}), 4)
        for item in a["items"]:
            write_item(item)
        remaining, = self.tick(event(a, "spawned", agent_id="A"), event(a, "complete", agent_id="A"),
                               event(a, "closed", agent_id="A"), limit=1)["dispatch"]
        self.assertEqual(len(remaining["items"]), 1)

    def test_artifact_symlink_cannot_publish_a_stale_result(self):
        self.initialize(plan(node("a", executor="inline")))
        a, = self.tick()["dispatch"]
        item, = a["items"]
        outside = self.base / "old-result.json"
        write_item({**item, "artifact_ref": str(outside)})
        Path(item["artifact_ref"]).symlink_to(outside)
        self.assertEqual(self.tick(event(a, "complete"))["lifecycle"], "failed")
        self.assertIsNone(self.snapshot().items["a"]["output_ref"])

    def test_declared_directory_write_lock_covers_child_paths(self):
        self.initialize(plan(node("a", writes=["src/a"]), node("b", writes=["src/b"]),
                             constraints=[{"type": "write_lock", "resource": "src", "limit": 1}]))
        state = self.tick()
        job, = state["dispatch"]
        self.assertEqual(job["items"][0]["item_id"], "a")
        self.assertEqual(state["waiting"]["b"], "path held by a")

    def test_legacy_export_does_not_publish_a_replaced_result(self):
        self.initialize(plan(node("a", executor="inline")))
        job, = self.tick()["dispatch"]
        item, = job["items"]
        write_item(item)
        self.tick(event(job, "complete"))
        self.assertEqual(self.cli("export-ledger", self.root)["status"], "done")
        output = Path(item["artifact_ref"])
        output.write_text(output.read_text() + " ")
        ledger = (self.root / "ledger.jsonl").read_bytes()
        row = self.cli("export-ledger", self.root)
        self.assertEqual(row["status"], "failed")
        self.assertIsNone(row["output_ref"])
        self.assertEqual((self.root / "ledger.jsonl").read_bytes(), ledger)


class RecoveryTests(RunCase):
    def finish_inline(self, job):
        item, = job["items"]
        write_item(item)
        return self.tick(event(job, "complete"))

    def test_redo_diamond_keeps_sibling_and_clears_gate(self):
        raw = plan(
            node("a", executor="inline"), node("b", "a", executor="inline"),
            node("c", "a", executor="inline"), node("d", "b", "c", executor="inline"),
            gates=[{"type": "verify", "before": "d"}, {"type": "approval", "before": "d"}],
        )
        self.initialize(raw)
        self.tick()
        for key in "abc":
            job, = self.state["dispatch"]
            self.assertEqual(job["items"][0]["item_id"], key)
            self.finish_inline(job)
        verify = {"type": "gate", "kind": "verify", "before": "d", "verdict": "pass", "evidence": "verified old inputs"}
        approve = {**verify, "kind": "approval", "evidence": "approved old inputs"}
        join, = self.tick(verify, approve)["dispatch"]
        self.assertEqual(self.finish_inline(join)["lifecycle"], "completed")
        before = self.snapshot()
        raw["nodes"][1]["description"] = "revised rubric"
        job, = self.tick({"type": "amend", "expected_revision": before.header["plan_revision"], "plan": raw})["dispatch"]
        self.assertEqual(job["items"][0]["item_id"], "b")
        self.assertEqual(job["items"][0]["attempt"], 2)
        self.assertEqual(self.snapshot().items["c"], before.items["c"])
        self.assertFalse(self.finish_inline(job)["dispatch"])
        self.assertIn("approval", self.state["waiting"]["d"])
        self.assertEqual(self.snapshot().header["gates"], {})

    def test_amend_adds_independent_branch_without_changing_running_attempts(self):
        raw = plan(node("a"), node("b"))
        self.initialize(raw)
        a, b = self.tick()["dispatch"]
        previous = self.snapshot()
        raw["nodes"][0]["description"] = "new"
        with self.assertRaisesRegex(ValueError, "still owns"):
            self.tick({"type": "amend", "expected_revision": previous.header["plan_revision"], "plan": raw})
        del raw["nodes"][0]["description"]
        raw["nodes"].append(node("new"))
        added, = self.tick({"type": "amend", "expected_revision": previous.header["plan_revision"], "plan": raw}, limit=3)["dispatch"]
        self.assertEqual(added["items"][0]["item_id"], "new")
        now = self.snapshot()
        for job in (a, b):
            ref = job["reservation_id"]
            self.assertEqual(now.header["reservations"][ref], previous.header["reservations"][ref])

    def test_takeover_rejects_stale_driver_and_retains_unknown_claim(self):
        self.initialize(plan(node("a", writes=["src"]), node("b", writes=["src/y"])))
        job, = self.tick()["dispatch"]
        old = self.request(event(job, "spawned", agent_id="old-child"))
        self.tick(event(job, "uncertain", error="lost response"))
        self.tick({"type": "takeover", "new_owner": "new", "evidence": "verified old driver exit"})
        self.assertEqual(self.state["owner_epoch"], 2)
        self.assertEqual(self.state["lifecycle"], "paused")
        with self.assertRaisesRegex(ValueError, "stale"):
            step(self.root, old)
        self.owner = "new"
        resumed = self.tick({"type": "resume"})
        self.assertEqual(resumed["dispatch"], [])
        self.assertIn(job["reservation_id"], resumed["reconcile"])
        self.assertEqual(resumed["waiting"]["b"], "path held by a")
        result, = job["items"]
        write_item(result)
        next_job, = self.tick(event(job, "reconcile", outcome="stopped", agent_id="old-child",
                                    evidence="matching child stop and close", closed=True, effects_verified=True))["dispatch"]
        self.assertEqual(next_job["items"][0]["item_id"], "b")
        self.assertEqual(self.snapshot().items["a"]["attempt"], 1)

    def test_failed_ledger_replace_leaves_previous_plan_readable(self):
        raw = plan(node("a"))
        self.initialize(raw)
        before = self.snapshot()
        raw["nodes"].append(node("b"))
        request = self.request({"type": "amend", "expected_revision": before.header["plan_revision"], "plan": raw})
        with patch("run_graph.store_ledger", side_effect=OSError("interrupted before ledger replace")):
            with self.assertRaises(OSError):
                step(self.root, request)
        self.assertEqual(self.snapshot(), before)
        amended = step(self.root, request)
        self.assertEqual({j["items"][0]["item_id"] for j in amended["dispatch"]}, {"a", "b"})

    def test_uncertain_close_preserves_recorded_failure(self):
        self.initialize(plan(node("a")))
        job, = self.tick()["dispatch"]
        write_item(job["items"][0])
        self.tick(event(job, "spawned", agent_id="A"), event(job, "complete", agent_id="A", error="host failed"))
        self.assertEqual(self.snapshot().items["a"]["error"], "host failed")
        state = self.tick(event(job, "uncertain", error="close response lost"))
        self.assertEqual(state["close"], {})
        self.assertIn(job["reservation_id"], state["reconcile"])
        state = self.tick(event(job, "reconcile", outcome="stopped", agent_id="A",
                                evidence="observed closure", closed=True))
        self.assertEqual(state["lifecycle"], "failed")
        self.assertEqual(self.snapshot().items["a"]["error"], "host failed")
