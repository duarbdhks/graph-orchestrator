"""Exercise cleanup against a disposable registry and real runner receipts."""

from __future__ import annotations

from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import clean_runs
import run_registry as registry
from graph_contract import normalize_plan
from run_graph import initialize, load_header, step
from view_run import RegistryDashboard


NOW = 30 * 24 * 60 * 60


class CleanRunsTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.root = self.base / "registry"
        self.project = self.base / "project"
        self.project.mkdir()
        self.trash = self.base / "trash"
        self.trash.mkdir()

    def run_path(self, name, *, when, managed=True, writes=(), path=None, finish=True, fail=False):
        path = path or (self.root / "artifacts" / name if managed else self.base / name)
        path.mkdir(parents=True, mode=0o700)
        plan = normalize_plan({"schema_version": 2, "goal": name, "nodes": [
            {"id": "task", "executor": "inline", "writes": list(writes)},
        ]})
        with patch("run_graph.time.time", return_value=when):
            initialize(plan, path, self.project, name, "parent", self.root)
            job, = self.advance(path)["dispatch"]
            if finish:
                event = {"type": "complete", "reservation_id": job["reservation_id"]}
                if fail:
                    event["error"] = "fixture failed"
                else:
                    item, = job["items"]
                    Path(item["artifact_ref"]).write_text(json.dumps({
                        "item_id": item["item_id"], "status": "ok", "findings": [],
                        "evidence": [], "confidence": "high", "errors": [],
                    }))
                self.advance(path, event)
        return path

    def advance(self, path, *events):
        header = load_header(path)
        return step(path, {"run_id": header["run_id"], "owner": header["owner"],
                           "owner_epoch": header["owner_epoch"], "expected_seq": header["seq"],
                           "events": list(events)})

    def candidate(self, path):
        header = load_header(path)
        group = "history" if header["lifecycle"] in ("failed", "completed") else "open"
        ref = registry.ref_path(self.root, header["run_id"], group)
        return clean_runs.load_run(self.root, ref, NOW)

    def move_fixture(self, path):
        path.rename(self.trash / path.name)
        return True

    def menu(self, *inputs, all_finished=False):
        output = StringIO()
        with redirect_stdout(output), patch("builtins.input", side_effect=inputs) as prompt:
            status = clean_runs.interactive(self.root, all_finished=all_finished)
        return status, output.getvalue(), prompt

    def test_bulk_only_removes_settled_records_at_or_past_72_hours(self):
        boundary = self.run_path("three days", when=NOW - clean_runs.THREE_DAYS)
        failed = self.run_path("early failure", when=NOW - clean_runs.THREE_DAYS - 1, fail=True)
        recent = self.run_path("still recent", when=NOW - clean_runs.THREE_DAYS + 1)
        stale = self.run_path("needs owner confirmation", when=NOW - clean_runs.THREE_DAYS - 1, finish=False)
        viewer = RegistryDashboard(self.root)
        self.assertEqual(len(viewer.read()["runs"]), 4)
        with patch("clean_runs.time.time", return_value=NOW):
            with patch("clean_runs.trash", side_effect=self.move_fixture) as trash:
                status, output, _ = self.menu("2", "")
                self.assertIn("정리할 실행 2건", output)
                self.assertEqual(status, 0)
                trash.assert_not_called()
                status, output, _ = self.menu("2", "y")
        self.assertEqual(status, 0)
        self.assertIn("목록에서 제거 2건", output)
        self.assertFalse(boundary.exists() or failed.exists())
        self.assertTrue(recent.exists() and stale.exists())
        self.assertEqual({run["title"] for run in viewer.read()["runs"]},
                         {"still recent", "needs owner confirmation"})

    def test_all_previews_recent_finished_records_and_preserves_unconfirmed_runs(self):
        recent = self.run_path("recent completion", when=NOW - 5)
        failed = self.run_path("recent failure", when=NOW - 5, fail=True)
        unconfirmed = self.run_path("needs owner confirmation", when=NOW - 120, finish=False)
        unreadable_result = self.run_path("needs result confirmation", when=NOW - 5)
        next((unreadable_result / "items").glob("*/*.json")).unlink()

        with patch("clean_runs.time.time", return_value=NOW):
            with patch("clean_runs.trash", side_effect=self.move_fixture) as trash:
                status, output, prompt = self.menu("", all_finished=True)
                self.assertEqual(status, 0)
                self.assertEqual(prompt.call_count, 1)
                self.assertIn("정리할 실행 2건", output)
                self.assertIn("recent completion", output)
                self.assertIn("recent failure", output)
                self.assertNotIn("needs owner confirmation", output)
                self.assertNotIn("needs result confirmation", output)
                trash.assert_not_called()
                status, output, _ = self.menu("y", all_finished=True)

        self.assertEqual(status, 0)
        self.assertIn("목록에서 제거 2건", output)
        self.assertFalse(recent.exists() or failed.exists())
        self.assertTrue(unconfirmed.is_dir() and unreadable_result.is_dir())

    def test_manual_confirmation_keeps_files_for_a_custom_run_root(self):
        path = self.run_path("custom QA", when=NOW - 120, managed=False, finish=False)
        before = (path / "ledger.jsonl").read_bytes()
        with patch("clean_runs.time.time", return_value=NOW):
            with patch("clean_runs.trash", side_effect=self.move_fixture) as trash:
                preview = self.candidate(path)
                status, output, prompts = self.menu("1", "1", "예")
        self.assertEqual(status, 0)
        self.assertIn("이 세션이 종료됐고", prompts.call_args.args[0])
        self.assertIn("목록에서 제거 · 파일 유지", output)
        trash.assert_called_once_with(preview.ref)
        self.assertFalse(preview.ref.exists())
        self.assertEqual((path / "ledger.jsonl").read_bytes(), before)

    def test_file_claim_protects_a_stale_run(self):
        path = self.run_path("file in use", when=NOW - 120, writes=("shared.txt",), finish=False)
        with patch("clean_runs.time.time", return_value=NOW):
            with patch("clean_runs.trash") as trash:
                status, output, _ = self.menu("1")
        self.assertEqual(status, 0)
        self.assertIn("정리할 수 있는 실행이 없습니다", output)
        trash.assert_not_called()
        self.assertTrue(self.candidate(path).ref.exists())

    def test_run_updated_after_preview_is_skipped(self):
        path = self.run_path("resumed QA", when=NOW - 120, finish=False)
        preview = self.candidate(path)
        with patch("run_graph.time.time", return_value=NOW):
            self.advance(path, {"type": "pause"}, {"type": "resume"})
        with patch("clean_runs.trash") as trash:
            outcome = clean_runs.clean_run(self.root, preview, mode="one", move_files=True)
        trash.assert_not_called()
        self.assertFalse(outcome.removed)
        self.assertTrue(preview.ref.exists())

    def test_trash_failures_report_which_files_remain(self):
        path = self.run_path("settled QA", when=NOW - 300)
        preview = self.candidate(path)
        with patch("clean_runs.trash", return_value=False) as trash:
            outcome = clean_runs.clean_run(self.root, preview, mode="one", move_files=True)
        trash.assert_called_once_with(preview.ref)
        self.assertTrue(outcome.failed)
        self.assertFalse(outcome.removed)
        self.assertTrue(path.is_dir() and preview.ref.is_file())

        def fail_folder(target):
            return self.move_fixture(target) if target == preview.ref else False

        with patch("clean_runs.trash", side_effect=fail_folder):
            outcome = clean_runs.clean_run(self.root, preview, mode="one", move_files=True)
        self.assertTrue(outcome.failed and outcome.removed)
        self.assertIn(str(path), outcome.message)
        self.assertTrue(path.is_dir())
        self.assertFalse(preview.ref.exists())

    def test_managed_folder_keeps_a_nested_registered_run(self):
        path = self.run_path("settled QA", when=NOW - 300)
        nested = self.run_path("nested run", when=NOW, path=path / "nested", finish=False)
        preview = self.candidate(path)
        other = self.candidate(nested)
        with patch("clean_runs.trash", side_effect=self.move_fixture) as trash:
            outcome = clean_runs.clean_run(self.root, preview, mode="one", move_files=True)
        trash.assert_called_once_with(preview.ref)
        self.assertTrue(outcome.failed and outcome.removed)
        self.assertTrue(other.ref.is_file() and nested.is_dir())

    def test_bulk_removal_does_not_expand_a_folder_action_after_preview(self):
        folder = self.run_path("Z settled parent", when=NOW - clean_runs.THREE_DAYS - 1)
        nested = self.run_path("A nested run", when=NOW - clean_runs.THREE_DAYS - 1, path=folder / "nested")
        refs = [self.candidate(nested).ref, self.candidate(folder).ref]
        with patch("clean_runs.time.time", return_value=NOW):
            with patch("clean_runs.trash", side_effect=self.move_fixture) as trash:
                status, output, _ = self.menu("2", "y")
        self.assertEqual(status, 0)
        self.assertIn("목록에서 제거 2건", output)
        self.assertEqual([call.args[0] for call in trash.call_args_list], refs)
        self.assertTrue(nested.is_dir())

    def test_custom_files_in_managed_namespace_are_preserved(self):
        path = self.run_path("mixed files", when=NOW - 300)
        notes = path / "personal.txt"
        notes.write_text("keep")
        preview = self.candidate(path)
        with patch("clean_runs.trash", side_effect=self.move_fixture) as trash:
            status, output, _ = self.menu("1", "1", "y")
        self.assertEqual(status, 0)
        self.assertIn("목록에서 제거 · 파일 유지", output)
        trash.assert_called_once_with(preview.ref)
        self.assertEqual(notes.read_text(), "keep")

    def test_indistinguishable_titles_show_run_ids_for_selection(self):
        first = self.run_path("same title", when=NOW - 300, path=self.base / "first")
        second = self.run_path("same title", when=NOW - 300, path=self.base / "second")
        first_id = load_header(first)["run_id"]
        second_id = load_header(second)["run_id"]
        with patch("clean_runs.trash") as trash:
            status, output, _ = self.menu("1", "1", "")
        self.assertEqual(status, 0)
        self.assertIn(first_id, output)
        self.assertIn(second_id, output)
        self.assertEqual(output.count(min(first_id, second_id)), 2)
        trash.assert_not_called()

    def test_path_overlap_recognizes_the_same_directory_through_an_alias(self):
        directory = self.base / "project"
        alias = self.base / "alias"
        alias.symlink_to(directory, target_is_directory=True)
        self.assertTrue(clean_runs.overlaps(directory, alias))


if __name__ == "__main__":
    unittest.main()
