"""Exercise shared admission and recovery through the run graph CLI."""

import hashlib
import json
import os
import select
import subprocess
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path

RUN_GRAPH = Path(__file__).resolve().parents[1] / "run_graph.py"
RACE_STEP = """\
import sys
sys.path.insert(0, sys.argv.pop(1))
from run_graph import main

print("ready", flush=True)
sys.stdin.read()
raise SystemExit(main())
"""


def event(job, kind, **fields):
    return {"type": kind, "reservation_id": job["reservation_id"], **fields}


def publish_ok(job):
    item, = job["items"]
    output = Path(item["artifact_ref"])
    output.write_text(json.dumps({
        "item_id": item["item_id"], "status": "ok", "findings": [],
        "evidence": [], "confidence": "high", "errors": [],
    }), encoding="utf-8")
    return output


class RegistryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.registry = self.base / "registry"
        self.registry.mkdir()
        self.process_options = {"cwd": self.base, "text": True}

    def limits(self, total, session):
        (self.registry / "limits.json").write_text(json.dumps({"global": total, "session": session}), encoding="utf-8")

    def cli(self, *args, request=None, returncode=0):
        result = subprocess.run(
            [sys.executable, "-B", RUN_GRAPH, *args], capture_output=True, timeout=10,
            input=json.dumps(request) if request is not None else None, **self.process_options,
        )
        self.assertEqual(result.returncode, returncode, result.stderr)
        if returncode == 0:
            return json.loads(result.stdout)

    def init(self, name, *nodes, session=None, checkout=None):
        checkout = checkout or self.base / name
        checkout.mkdir(exist_ok=True)
        plan = self.base / f"{name}.json"
        plan.write_text(json.dumps({"schema_version": 2, "nodes": nodes or [{"id": name}]}), encoding="utf-8")
        return self.cli("init", plan, "--run-root", self.base / "runs" / name, "--project-root", checkout,
                        "--registry-root", self.registry, "--owner", "driver", "--session-id", session or name)

    def request(self, run, *events, owner="driver", **fields):
        return {
            "run_id": run["run_id"], "expected_seq": run["seq"], "owner_epoch": run["owner_epoch"],
            "owner": owner, "events": list(events), **fields,
        }

    def step(self, run, *events, returncode=0, **fields):
        return self.cli("step", run["run_root"], request=self.request(run, *events, **fields), returncode=returncode)

    def ref(self, run, group):
        return self.registry / "runs" / group / f"{run['run_id']}.json"

    def dispatched(self, reply, item_id):
        self.assertEqual(len(reply["dispatch"]), 1, reply)
        job = reply["dispatch"][0]
        self.assertEqual([item["item_id"] for item in job["items"]], [item_id])
        return job

    def test_two_processes_contend_for_last_global_slot(self):
        self.limits(2, 2)
        self.dispatched(self.step(self.init("holder", session="left")), "holder")
        runs = [self.init("left"), self.init("right")]
        with ExitStack() as cleanup:
            read_fd, write_fd = os.pipe()
            start = cleanup.enter_context(os.fdopen(read_fd, "rb"))
            release = cleanup.enter_context(os.fdopen(write_fd, "wb"))
            contenders = []
            for run in runs:
                root = Path(run["run_root"])
                request = root / "request.json"
                request.write_text(json.dumps(self.request(run)), encoding="utf-8")
                process = cleanup.enter_context(subprocess.Popen(
                    [sys.executable, "-B", "-c", RACE_STEP, RUN_GRAPH.parent, "step", root, request],
                    stdin=start, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **self.process_options,
                ))
                cleanup.callback(process.kill)
                contenders.append(process)
            for process in contenders:
                self.assertTrue(select.select([process.stdout], [], [], 10)[0], "contender did not reach the start gate")
                self.assertEqual(process.stdout.readline(), "ready\n")
            release.close()
            replies = []
            for process in contenders:
                output, error = process.communicate(timeout=10)
                self.assertEqual(process.returncode, 0, error)
                replies.append(json.loads(output))

        self.assertCountEqual([len(reply["dispatch"]) for reply in replies], [0, 1], replies)
        for reply in replies:
            status = "running" if reply["dispatch"] else "pending"
            self.assertEqual(self.cli("export-ledger", reply["run_root"])["status"], status)

    def test_session_limit_spans_distinct_projects(self):
        self.limits(3, 1)
        first = self.step(self.init("first", session="common"))
        held = self.dispatched(first, "first")
        second = self.step(self.init("second", session="common"))
        self.assertEqual(second["dispatch"], [])
        self.assertIn("second", second["waiting"])
        self.dispatched(self.step(self.init("other-session")), "other-session")

        self.step(first, event(held, "refused", error="host confirmed no launch"))
        admitted = self.dispatched(self.step(second), "second")
        self.assertEqual(admitted["workdir"], str(self.base / "second"))
        self.assertNotEqual(held["workdir"], admitted["workdir"])

    def test_inline_write_claim_blocks_overlaps_until_effects_are_verified(self):
        checkout = self.base / "checkout"
        (checkout / "src").mkdir(parents=True)
        (checkout / "alias").symlink_to("src", target_is_directory=True)
        holder = self.step(self.init("holder", {"id": "tree", "executor": "inline", "writes": ["src"]}, checkout=checkout))
        held = self.dispatched(holder, "tree")
        peer = self.step(self.init(
            "peer", {"id": "child", "writes": ["src/a.py"]},
            {"id": "inline", "executor": "inline", "writes": ["alias/b.py"]},
            {"id": "docs", "writes": ["docs"]}, checkout=checkout,
        ))
        self.dispatched(peer, "docs")
        self.assertEqual(set(peer["waiting"]), {"child", "inline"})
        for reason in peer["waiting"].values():
            self.assertIn(f"{holder['run_id']}/tree", reason)

        publish_ok(held)
        settled = self.step(holder, event(held, "complete"))
        peer = self.step(peer)
        self.assertEqual(peer["dispatch"], [])
        self.assertEqual(set(peer["waiting"]), {"child", "inline"})
        self.step(settled, event(held, "effects_verified"))
        admitted = self.step(peer)["dispatch"]
        self.assertCountEqual([(job["items"][0]["item_id"], job["executor"]) for job in admitted],
                              [("child", "subagent"), ("inline", "inline")])
        self.assertEqual({job["workdir"] for job in admitted}, {str(checkout)})

    def test_takeover_preserves_unknown_slot_until_reconciled(self):
        self.limits(1, 1)
        old = self.step(self.init("interrupted"))
        held = self.dispatched(old, "interrupted")
        current = self.step(old, {"type": "takeover", "new_owner": "replacement", "evidence": "driver exited"})
        self.assertEqual(current["owner_epoch"], old["owner_epoch"] + 1)
        self.assertEqual(current["lifecycle"], "paused")
        self.assertTrue(self.ref(current, "open").is_file())
        self.step(current, event(held, "spawned", agent_id="late-child"), owner="replacement",
                  owner_epoch=old["owner_epoch"], returncode=1)

        current = self.step(current, {"type": "resume"}, owner="replacement")
        self.assertEqual(current["dispatch"], [])
        self.assertIn(held["reservation_id"], current["reconcile"])
        self.step(current, event(held, "refused", error="response lost"), owner="replacement", returncode=1)
        waiter = self.step(self.init("waiter"))
        self.assertEqual(waiter["dispatch"], [])
        self.assertIn("waiter", waiter["waiting"])
        self.step(current, event(held, "reconcile", outcome="not_started", evidence="host confirmed no child"),
                  owner="replacement", reserve=False)
        self.dispatched(self.step(waiter), "waiter")

    def test_unreadable_open_ledger_blocks_admission_until_restored(self):
        unavailable = self.init("unavailable")
        ledger = Path(unavailable["run_root"]) / "ledger.jsonl"
        moved = ledger.rename(ledger.with_suffix(".offline"))
        waiting = self.step(self.init("waiting"))
        self.assertEqual(waiting["dispatch"], [])
        self.assertIn("shared registry unresolved", waiting["waiting"]["waiting"])
        moved.rename(ledger)
        self.dispatched(self.step(waiting), "waiting")

    def test_unlistable_open_registry_blocks_admission(self):
        self.limits(1, 1)
        self.dispatched(self.step(self.init("holder")), "holder")
        waiter = self.init("waiter")
        directory = self.registry / "runs" / "open"
        original = directory.stat().st_mode & 0o777
        try:
            directory.chmod(0o300)
            if os.access(directory, os.R_OK):
                self.skipTest("test process can read this directory without read permission")
            result = self.step(waiter)
            self.assertEqual(result["dispatch"], [])
            self.assertIn("shared registry unresolved", result["waiting"]["waiter"])
        finally:
            directory.chmod(original)

    def test_paused_run_moves_to_history_and_resumes_with_verified_output(self):
        state = self.step(self.init(
            "run", {"id": "producer"},
            {"id": "consumer", "requires": [{"id": "producer"}]},
        ))
        producer = self.dispatched(state, "producer")
        draining = self.step(state, event(producer, "spawned", agent_id="child"), {"type": "pause"})
        self.assertEqual(draining["lifecycle"], "paused")
        self.assertEqual(draining["wait_ids"], ["child"])
        output = publish_ok(producer)
        output_hash = hashlib.sha256(output.read_bytes()).hexdigest()
        finished = self.step(draining, event(producer, "complete", agent_id="child"))
        self.assertEqual(finished["close"], {producer["reservation_id"]: "child"})
        self.assertTrue(self.ref(finished, "open").is_file())
        paused = self.step(finished, event(producer, "closed", agent_id="child"))
        self.assertEqual(paused["lifecycle"], "paused")
        self.assertEqual(paused["dispatch"], [])
        self.assertFalse(self.ref(paused, "open").exists())
        self.assertTrue(self.ref(paused, "history").is_file())

        resumed = self.step(paused, {"type": "resume"})
        self.assertEqual(resumed["run_id"], state["run_id"])
        self.assertEqual(resumed["lifecycle"], "active")
        self.assertTrue(self.ref(resumed, "open").is_file())
        self.assertFalse(self.ref(resumed, "history").exists())
        consumer = self.dispatched(resumed, "consumer")
        self.assertEqual(consumer["items"][0]["input_refs"], [{
            "id": "producer", "path": str(output.relative_to(state["run_root"])), "hash": output_hash,
        }])
