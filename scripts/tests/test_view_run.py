"""Exercise the local dashboard publication against real runner state."""

from __future__ import annotations

from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))

from graph_contract import normalize_plan
from run_graph import initialize, load_snapshot, step
from view_run import RegistryDashboard, observe, publish


class DashboardTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.project = self.base / "교재 개편"
        self.project.mkdir()
        self.run = self.base / "run"
        self.plan = normalize_plan({"schema_version": 2, "goal": "교재 구성 점검", "nodes": [
            {"id": "group-key", "executor": "inline", "description": "교재 살펴보기"},
            {"id": "report-key", "description": "검토 결과 정리", "requires": [{"id": "group-key"}]},
        ]})
        self.receipt = initialize(self.plan, self.run, self.project, "private-session", "private-owner")

    def tick(self, *events):
        header = load_snapshot(self.run).header
        return step(self.run, {"run_id": header["run_id"], "owner": header["owner"],
                               "owner_epoch": header["owner_epoch"], "expected_seq": header["seq"],
                               "events": list(events)})

    def test_projection_uses_human_labels_and_real_dependency(self):
        report = observe(self.run).view
        self.assertEqual((report["project"], report["title"], report["done"], report["total"]),
                         ("교재 개편", "교재 구성 점검", 0, 2))
        collect, summarize = report["nodes"]
        self.assertEqual(collect["title"], "교재 살펴보기")
        self.assertEqual(summarize["parents"], [collect["id"]])
        self.assertIn("선행 작업", summarize["reason"])
        self.assertNotIn("private-session", json.dumps(report))
        self.assertNotIn("private-owner", json.dumps(report))
        self.assertEqual(normalize_plan({"goal": "사람이 읽는 제목", "nodes": [{"id": "task"}]})["goal"],
                         "사람이 읽는 제목")

    def test_running_writes_change_progress_without_mutating_the_ledger(self):
        initial = observe(self.run)
        job, = self.tick()["dispatch"]
        item, = job["items"]
        Path(item["artifact_ref"]).write_text(json.dumps({"item_id": "group-key", "status": "ok",
            "findings": [], "evidence": [], "confidence": "high", "errors": []}), encoding="utf-8")
        next_job, = self.tick({"type": "complete", "reservation_id": job["reservation_id"]})["dispatch"]
        self.tick({"type": "spawned", "reservation_id": next_job["reservation_id"], "agent_id": "private-child"})
        ledger = (self.run / "ledger.jsonl").read_bytes()
        current = observe(self.run, initial)
        self.assertEqual((current.view["done"], current.view["state"]), (1, "running"))
        self.assertEqual(current.view["nodes"][1]["state"], "running")
        self.assertNotIn("private-child", json.dumps(current.view))
        self.assertEqual((self.run / "ledger.jsonl").read_bytes(), ledger)

    def test_unreadable_run_keeps_names_and_marks_unknown(self):
        previous = observe(self.run)
        (self.run / "ledger.jsonl").unlink()
        report = observe(self.run, previous).view
        self.assertEqual((report["id"], report["title"], report["state"]),
                         (previous.view["id"], "교재 구성 점검", "unknown"))
        self.assertTrue(all(node["state"] == "unknown" for node in report["nodes"]))

    def test_publish_copies_assets_and_writes_only_the_derived_snapshot(self):
        output = self.base / "dashboard"
        output.mkdir()
        ledger = (self.run / "ledger.jsonl").read_bytes()
        view = observe(self.run).view
        view["title"] = '</script><img onerror="alert(1)">'
        with patch("view_run.tempfile.mkdtemp", return_value=str(output)), redirect_stdout(StringIO()):
            page = publish(lambda: {"runs": [view]}, False)
        self.assertEqual(page, output / "dashboard.html")
        self.assertTrue((output / "dashboard.js").is_file())
        data = (output / "dashboard-data.js").read_text(encoding="utf-8")
        self.assertTrue(data.startswith('window.graphDashboard("'))
        self.assertEqual(json.loads(data[data.index(",") + 1:-3])["runs"][0]["title"], view["title"])
        self.assertEqual((self.run / "ledger.jsonl").read_bytes(), ledger)

    def test_shared_view_reports_a_real_path_blocker_and_tracks_release(self):
        registry = self.base / "registry"
        second_project = self.project / "배포 검토"
        second_project.mkdir()
        shared_file = second_project / "안내문.md"
        shared_file.write_text("검토 대기", encoding="utf-8")

        def shared_run(directory, session, name):
            run = self.base / session
            plan = normalize_plan({"schema_version": 2, "goal": name, "nodes": [
                {"id": "publish", "executor": "inline", "description": name,
                 "writes": [str(shared_file.relative_to(directory))]},
            ]})
            initialized = initialize(plan, run, directory, session, "driver", registry)
            return run, initialized

        def advance(run, reply, *events):
            return step(run, {"run_id": reply["run_id"], "owner": "driver", "owner_epoch": reply["owner_epoch"],
                              "expected_seq": reply["seq"], "events": list(events)})

        first, meta = shared_run(self.project, "technical-metadata-a", "교재 안내 작성")
        second, other = shared_run(second_project, "technical-metadata-b", "공유 안내 검토")
        active = advance(first, meta)
        job, = active["dispatch"]
        waiting = advance(second, other)
        self.assertEqual(waiting["dispatch"], [])
        before = (second / "ledger.jsonl").read_bytes()

        viewer = RegistryDashboard(registry)
        view = viewer.read()
        self.assertEqual({run["project"] for run in view["runs"]}, {"교재 개편", "배포 검토"})
        affected = next(run for run in view["runs"] if run["title"] == "공유 안내 검토")
        self.assertIn("같은 파일", affected["reason"])
        self.assertIn("같은 파일", affected["nodes"][0]["reason"])
        self.assertNotIn("technical-metadata", json.dumps(view))

        item, = job["items"]
        Path(item["artifact_ref"]).write_text(json.dumps({"item_id": "publish", "status": "ok",
             "findings": [], "evidence": [], "confidence": "high", "errors": []}), encoding="utf-8")
        advance(first, active, {"type": "complete", "reservation_id": job["reservation_id"], "effects_verified": True})
        updated = viewer.read()
        self.assertEqual(len(updated["runs"]), 2)
        self.assertEqual({run["id"] for run in updated["runs"]}, {meta["run_id"], other["run_id"]})
        self.assertEqual(next(run for run in updated["runs"] if run["id"] == other["run_id"])["reason"], "")
        self.assertEqual((second / "ledger.jsonl").read_bytes(), before)
