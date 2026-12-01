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
from run_graph import initialize, load_snapshot, read_artifact, step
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
        assigned = observe(self.run, initial).view
        self.assertEqual((assigned["state"], assigned["nodes"][0]["state"]), ("assigned", "assigned"))
        item, = job["items"]
        Path(item["artifact_ref"]).write_text(json.dumps({"item_id": "group-key", "status": "ok",
            "findings": [], "evidence": [], "confidence": "high", "errors": []}), encoding="utf-8")
        next_job, = self.tick({"type": "complete", "reservation_id": job["reservation_id"]})["dispatch"]
        observed_at = load_snapshot(self.run).header["observed_at"]
        with patch("view_run.time.time", return_value=observed_at + 60):
            prepared = observe(self.run).view
        self.assertEqual((prepared["nodes"][1]["state"], prepared["nodes"][1]["reason"]), ("waiting", ""))
        self.tick({"type": "spawned", "reservation_id": next_job["reservation_id"], "agent_id": "private-child"})
        ledger = (self.run / "ledger.jsonl").read_bytes()
        current = observe(self.run, initial)
        self.assertEqual((current.view["done"], current.view["state"]), (1, "running"))
        self.assertEqual(current.view["nodes"][1]["state"], "running")
        self.assertNotIn("private-child", json.dumps(current.view))
        with patch("view_run.time.time", return_value=current.snapshot.header["observed_at"] + 61):
            stale = observe(self.run, current).view
        self.assertEqual([node["state"] for node in stale["nodes"]], ["done", "unknown"])
        self.assertEqual(stale["reason"], "최근 1분 동안 새 진행 기록이 없습니다.")
        self.assertEqual(stale["reason"], stale["nodes"][1]["reason"])
        self.assertEqual((self.run / "ledger.jsonl").read_bytes(), ledger)

    def test_stale_or_missing_progress_does_not_invent_an_outcome(self):
        job, = self.tick()["dispatch"]
        snapshot = load_snapshot(self.run)
        observed_at = snapshot.header["observed_at"]
        with patch("view_run.time.time", return_value=observed_at + 59):
            fresh = observe(self.run)
        self.assertEqual(fresh.view["state"], "assigned")

        with patch("view_run.time.time", return_value=observed_at + 60):
            reports = [(observe(self.run, fresh).view, "최근 1분 동안 새 진행 기록이 없습니다.")]
            with patch("view_run.load_snapshot", return_value=snapshot):
                for observation in (None, "invalid", float("inf"), observed_at + 61):
                    with patch.dict(snapshot.header, observed_at=observation):
                        reports.append((observe(self.run).view, "작업의 진행 기록을 확인할 수 없습니다."))
        for report, reason in reports:
            task = report["nodes"][0]
            self.assertEqual((report["state"], task["state"]), ("unknown", "unknown"))
            self.assertEqual((report["reason"], task["reason"]), (reason, reason))

        self.tick({"type": "complete", "reservation_id": job["reservation_id"], "error": "worker failed"})
        with patch("view_run.time.time", return_value=observed_at + 61):
            failed = observe(self.run).view
        self.assertEqual((failed["state"], failed["nodes"][0]["state"]), ("failed", "failed"))

    def test_uncertain_reservation_explains_what_needs_confirmation(self):
        job, = self.tick()["dispatch"]
        self.tick({"type": "uncertain", "reservation_id": job["reservation_id"], "error": "private detail"})
        report = observe(self.run).view
        self.assertEqual(report["state"], "unknown")
        self.assertEqual(report["reason"], "배정된 작업의 시작 또는 종료 여부를 확인해야 합니다.")
        self.assertEqual(report["reason"], report["nodes"][0]["reason"])

    def test_unreadable_run_keeps_names_and_marks_unknown(self):
        previous = observe(self.run)
        (self.run / "ledger.jsonl").unlink()
        report = observe(self.run, previous).view
        self.assertEqual((report["id"], report["title"], report["state"]),
                         (previous.view["id"], "교재 구성 점검", "unknown"))
        self.assertEqual(report["reason"], "실행 기록을 읽을 수 없어 작업 상태를 확인할 수 없습니다.")
        self.assertTrue(all((node["state"], node["reason"]) == ("unknown", report["reason"])
                            for node in report["nodes"]))

    def test_periodic_refresh_checks_result_with_unchanged_ledger(self):
        job, = self.tick()["dispatch"]
        output = Path(job["items"][0]["artifact_ref"])
        output.write_text(json.dumps({"item_id": "group-key", "status": "ok", "findings": [],
                                      "evidence": [{"source": "https://github.com/octo/repo/pull/123", "claim": "PR"}],
                                      "confidence": "high", "errors": []}), encoding="utf-8")
        self.tick({"type": "complete", "reservation_id": job["reservation_id"]})
        previous = observe(self.run)
        self.assertEqual(previous.view["nodes"][0]["state"], "done")
        self.assertIn("links", previous.view["nodes"][0])
        with patch("view_run.time.time", return_value=previous.refresh_at + 1):
            with patch("view_run.load_snapshot", side_effect=AssertionError("unchanged plan and ledger")):
                output.write_text("{}", encoding="utf-8")
                changed = observe(self.run, previous).view
                output.unlink()
                missing = observe(self.run, previous).view
        for report in (changed, missing):
            task = report["nodes"][0]
            self.assertEqual((report["state"], task["state"]), ("unknown", "unknown"))
            self.assertEqual(report["reason"], "완료 결과를 읽을 수 없거나 기존 기록과 일치하지 않습니다.")
            self.assertEqual(report["reason"], task["reason"])
            self.assertNotIn("links", task)

    def test_verified_result_links_use_only_allowlisted_ledger_evidence(self):
        pr = "https://github.com/Octo/graph.repo/pull/123"
        ci = "https://github.com/Octo/graph.repo/actions/runs/456"
        next_pr = "https://github.com/octo/graph.repo/pull/124"
        refs = [
            "src/private.py:17", "PR #123", "javascript:alert(1)",
            "http://github.com/octo/graph.repo/pull/123",
            "https://github.com.example.com/octo/graph.repo/pull/123",
            "https://github.com:443/octo/graph.repo/pull/123",
            "https://user:secret@github.com/octo/graph.repo/pull/123",
            "https://github.com/octo/../pull/123", "https://github.com/octo/%2e%2e/pull/123",
            f"{pr}?token=private", f"{pr}#discussion", f"{pr}/", f"{pr}/files", f"{pr}\n",
            f"{ci}/attempts/1", "https://github.com/octo/graph.repo/pull/１２３",
            pr, pr.lower(), ci, "https://github.com/octo/graph.repo/actions/runs/457", next_pr,
            "https://github.com/octo/graph.repo/pull/125",
        ]
        job, = self.tick()["dispatch"]
        output = Path(job["items"][0]["artifact_ref"])
        output.write_text(json.dumps({"item_id": "group-key", "status": "ok", "findings": [],
                                      "evidence": [{"source": ref, "claim": "evidence"} for ref in refs],
                                      "confidence": "high", "errors": []}), encoding="utf-8")
        self.tick({"type": "complete", "reservation_id": job["reservation_id"]})
        with patch("run_graph.read_artifact", wraps=read_artifact) as read:
            current = observe(self.run)
        read.assert_called_once()
        task, waiting = current.view["nodes"]
        self.assertEqual(task["links"], [
            {"url": pr, "label": "PR #123"}, {"url": ci, "label": "CI 결과"}, {"url": next_pr, "label": "PR #124"},
        ])
        self.assertNotIn("links", waiting)

        (self.run / "ledger.jsonl").unlink()
        unavailable = observe(self.run, current).view
        self.assertNotIn("links", unavailable["nodes"][0])
        self.assertIn("links", task)

    def test_publish_copies_assets_and_writes_only_the_derived_snapshot(self):
        output = self.base / "dashboard"
        output.mkdir()
        data_path = output / "dashboard-data.js"
        ledger = (self.run / "ledger.jsonl").read_bytes()
        view = observe(self.run).view
        view["title"] = '</script><img onerror="alert(1)">'
        with patch("view_run.tempfile.mkdtemp", return_value=str(output)), redirect_stdout(StringIO()):
            page = publish(lambda: {"runs": [view]}, False)
            once = data_path.read_text(encoding="utf-8")
            with patch("view_run.time.sleep", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
                publish(lambda: {"runs": [view]}, True)
        self.assertEqual(page, output / "dashboard.html")
        self.assertTrue((output / "dashboard.js").is_file())
        data = data_path.read_text(encoding="utf-8")
        self.assertTrue(data.startswith('window.graphDashboard("'))
        once_payload, watch_payload = (json.loads(js[js.index(",") + 1:-3]) for js in (once, data))
        for payload, watch in ((once_payload, False), (watch_payload, True)):
            self.assertIs(payload.get("live"), watch)
        self.assertEqual(once_payload["runs"][0]["title"], view["title"])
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
        original_scan = viewer.scan

        def move_during_scan(group, records):
            if group == "open":
                advance(first, active, {"type": "complete", "reservation_id": job["reservation_id"],
                                        "effects_verified": True})
            return original_scan(group, records)

        with patch.object(viewer, "scan", side_effect=move_during_scan):
            self.assertEqual(viewer.read(), view)
        updated = viewer.read()
        self.assertEqual(len(updated["runs"]), 2)
        self.assertEqual({run["id"] for run in updated["runs"]}, {meta["run_id"], other["run_id"]})
        self.assertEqual(next(run for run in updated["runs"] if run["id"] == other["run_id"])["reason"], "")
        self.assertEqual((second / "ledger.jsonl").read_bytes(), before)

    def test_mixed_ledger_reads_cannot_invent_a_full_slot_budget(self):
        registry = self.base / "registry"
        plan = normalize_plan({"schema_version": 2, "nodes": [
            {"id": "first"}, {"id": "later", "requires": [{"id": "first"}]},
        ]})
        pairs = [initialize(plan, self.base / key, self.project, key, "driver", registry)
                 for key in ("left", "right")]
        holder, next_run = sorted(pairs, key=lambda run: run["run_id"])
        observer = initialize(plan, self.base / "other", self.project, "other", "driver", registry)
        (registry / "limits.json").write_text('{"global":2,"session":2}', encoding="utf-8")

        def advance(meta, events=(), reserve=True):
            root = Path(meta["run_root"])
            header = load_snapshot(root).header
            return step(root, {"run_id": header["run_id"], "owner": "driver", "owner_epoch": 1,
                               "expected_seq": header["seq"], "events": list(events), "reserve": reserve})

        job, = advance(holder)["dispatch"]
        viewer = RegistryDashboard(registry)
        before = viewer.read()
        first, = job["items"]
        Path(first["artifact_ref"]).write_text(json.dumps({"item_id": "first", "status": "ok", "findings": [],
                                       "evidence": [], "confidence": "high", "errors": []}), encoding="utf-8")
        changed = False

        def observe_then_move(root, previous=None, run_id=None):
            nonlocal changed
            record = observe(root, previous, run_id)
            if run_id == holder["run_id"] and not changed:
                events = [{"type": kind, "reservation_id": job["reservation_id"], "agent_id": "child"}
                          for kind in ("spawned", "complete", "closed")]
                advance(holder, events, reserve=False)
                self.assertEqual(len(advance(next_run)["dispatch"]), 1)
                changed = True
            return record

        with patch("view_run.observe", side_effect=observe_then_move):
            self.assertEqual(viewer.read(), before)
        self.assertTrue(changed)
        updated = viewer.read()
        waiting = next(run for run in updated["runs"] if run["id"] == observer["run_id"])
        self.assertEqual(waiting["reason"], "")
