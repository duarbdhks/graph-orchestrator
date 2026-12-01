"""Exercise the execution plan and result contracts shared with the runner."""

from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

from graph_contract import normalize_plan, validate_results


class GraphContractTests(unittest.TestCase):
    def test_v2_normalizes_concrete_nodes_and_preserves_execution_fields(self):
        producer = {"id": "work.01", "writes": ["out/report.json"], "resources": ["api"], "batch": "work"}
        consumer = {
            "id": "publish.01", "executor": "inline", "tier": "strongest",
            "description": "Publish the current report", "reads": ["out/report.json"],
            "requires": [{"id": "work.01", "reason": "Publish the completed report"}],
        }
        plan = {
            "schema_version": 2,
            "nodes": [producer, consumer],
            "edges": [{"from": "publish.01", "to": "work.01"}],
            "phases": [{"phase": 0, "nodes": ["publish.01"]}],
            "gates": [
                {"type": "verify", "before": "publish.01"},
                {"type": "approval", "before": "publish.01"},
            ],
            "constraints": [
                {"type": "concurrency", "resource": "api", "limit": 2},
                {"type": "write_lock", "resource": "out/report.json", "limit": 1},
            ],
        }
        normalized = normalize_plan(plan)
        self.assertEqual(normalized, {
            "schema_version": 2,
            "nodes": [
                {**producer, "executor": "subagent", "tier": "standard", "requires": [], "reads": []},
                {**consumer, "writes": [], "resources": []},
            ],
            "gates": plan["gates"],
            "constraints": plan["constraints"],
        })
        self.assertEqual(normalize_plan(normalized), normalized)
        normalized["nodes"][0]["resources"].append("other")
        self.assertEqual(producer["resources"], ["api"])

    def test_v2_rejects_malformed_nodes_and_dependencies(self):
        invalid_fields = (
            {"id": " work.01"}, {"id": "bad\x00id"}, {"id": "producer.01"},
            {"executor": None}, {"tier": []}, {"reads": "path"}, {"writes": [42]},
            {"resources": [" api"]}, {"resources": ["api", "api"]},
            {"batch": " "}, {"batch": 1}, {"cardinality": 2}, {"description": 1},
            {"requires": None}, {"requires": ["producer.01"]},
            {"requires": [{"id": "producer.01.output"}]},
            {"requires": [{"id": "producer.01", "reason": " "}]},
            {"requires": [{"id": "producer.01"}, {"id": "producer.01"}]},
        )
        for fields in invalid_fields:
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                normalize_plan({"schema_version": 2, "nodes": [
                    {"id": "producer.01"}, {"id": "work.01", **fields},
                ]})

    def test_v2_rejects_cycles(self):
        with self.assertRaises(ValueError):
            normalize_plan({"schema_version": 2, "nodes": [
                {"id": "a.01", "requires": [{"id": "b.01"}]},
                {"id": "b.01", "requires": [{"id": "a.01"}]},
            ]})

    def test_v2_rejects_invalid_gates_constraints_and_version(self):
        verify = {"type": "verify", "before": "worker.01"}
        limit = {"type": "concurrency", "resource": "api", "limit": 2}
        invalid_fields = (
            {"schema_version": 2.0}, {"schema_version": True},
            {"gates": None}, {"gates": [{**verify, "type": "publish"}]},
            {"gates": [{**verify, "before": "other"}]},
            {"gates": [{**verify, "type": "approval"}]}, {"gates": [verify, verify]},
            {"constraints": None}, {"constraints": [{**limit, "type": []}]},
            {"constraints": [{**limit, "resource": "api "}]},
            {"constraints": [{**limit, "limit": True}]},
            {"constraints": [{**limit, "type": "write_lock"}]},
            {"constraints": [limit, {**limit, "limit": 3}]},
        )
        for fields in invalid_fields:
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                normalize_plan({"schema_version": 2, "nodes": [{"id": "worker.01"}], **fields})
        with self.assertRaises(ValueError):
            normalize_plan({"schema_version": 2, "nodes": [{"id": "worker.01"}]}, {"worker.01": ["other"]})

    def test_v1_imports_either_dependency_source_and_keeps_edge_reason(self):
        producer = {"id": "a", "executor": None, "tier": None}
        consumer = {"id": "b", "requires": ["a.output"]}
        edges = [{"from": "a", "to": "b", "reason": "b reads a"}]
        cases = (
            ({"nodes": [producer, consumer]}, {"id": "a"}),
            ({"nodes": [producer, {"id": "b"}], "edges": edges}, {"id": "a", "reason": "b reads a"}),
            ({"nodes": [producer, consumer], "edges": edges}, {"id": "a", "reason": "b reads a"}),
        )
        for plan, dependency in cases:
            with self.subTest(plan=plan):
                nodes = normalize_plan(plan)["nodes"]
                self.assertEqual(nodes[1]["requires"], [dependency])
                self.assertEqual((nodes[0]["executor"], nodes[0]["tier"]), ("subagent", "standard"))

        for plan in (
            {"nodes": [producer, consumer], "edges": []},
            {"nodes": [producer, {**consumer, "requires": []}], "edges": edges},
        ):
            with self.subTest(plan=plan), self.assertRaises(ValueError):
                normalize_plan(plan)

    def test_v1_group_inputs_and_gates_expand_to_all_explicit_ids(self):
        plan = {
            "schema_version": 1,
            "nodes": [
                {"id": "scan", "cardinality": 2},
                {"id": "report", "cardinality": 2, "requires": ["scan"]},
            ],
            "gates": [{"type": "verify", "before": "report"}],
        }
        item_ids = {"scan": ["scan.a", "scan.b"], "report": ["report.a", "report.b"]}
        normalized = normalize_plan(plan, item_ids)
        self.assertEqual([node["id"] for node in normalized["nodes"]], [
            "scan.a", "scan.b", "report.a", "report.b",
        ])
        for node in normalized["nodes"][2:]:
            self.assertEqual(node["requires"], [{"id": "scan.a"}, {"id": "scan.b"}])
        self.assertEqual(normalized["gates"], [
            {"type": "verify", "before": "report.a"}, {"type": "verify", "before": "report.b"},
        ])
        for invalid_ids in (
            None,
            {**item_ids, "scan": ["scan.a"]},
            {**item_ids, "report": ["scan.a", "report.b"]},
            {**item_ids, "unknown": ["other"]},
        ):
            with self.subTest(item_ids=invalid_ids), self.assertRaises(ValueError):
                normalize_plan(plan, invalid_ids)

    def test_v2_documented_example_passes_plan_cli(self):
        document = (ROOT / "references" / "plan-schema.md").read_text(encoding="utf-8")
        example = re.findall(r"```json\s*(.*?)\s*```", document, flags=re.DOTALL)[1]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "plan.json"
            path.write_text(example, encoding="utf-8")
            process = subprocess.run(
                [sys.executable, ROOT / "scripts" / "validate-plan.py", path],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(process.returncode, 0, process.stderr)
            self.assertEqual(process.stdout, f"ok: {path}\n")

    def test_runner_result_validation_can_skip_cli_reporting(self):
        item = {
            "item_id": "work.01", "status": "failed", "findings": [], "evidence": [],
            "confidence": "high", "errors": ["source unavailable"],
        }
        with redirect_stdout(StringIO()) as output:
            self.assertEqual(validate_results(["work.01"], [item], report=False), [])
            self.assertTrue(validate_results(["work.01"], [item], require_ok=True, report=False))
        self.assertEqual(output.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
