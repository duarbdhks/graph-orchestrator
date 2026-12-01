"""Exercise the single-run viewer through its renderer and terminal CLI."""

from __future__ import annotations

from contextlib import contextmanager
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import pty
import select
import signal
import struct
import subprocess
import sys
import tempfile
import termios
import time
import unittest
from unicodedata import east_asian_width

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))

from graph_contract import normalize_plan
from run_graph import atomic_write, initialize, load_snapshot, new_item, step, store_ledger, store_plan
from view_run import render_run


def node(key, *requires, **fields):
    return {"id": key, "requires": [{"id": item} for item in requires], **fields}


def plan(*nodes, **fields):
    return normalize_plan({"schema_version": 2, "nodes": list(nodes), **fields})


class ViewRunTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.root = self.base / "run"

    def hashes(self):
        return {path.relative_to(self.root): sha256(path.read_bytes()).hexdigest()
                for path in self.root.rglob("*") if path.is_file()}

    def tick(self, *events, **fields):
        header = load_snapshot(self.root).header
        return step(self.root, {"run_id": header["run_id"], "owner": header["owner"],
                                "owner_epoch": header["owner_epoch"], "expected_seq": header["seq"],
                                "events": list(events), **fields})

    @contextmanager
    def tty(self, *arguments, columns=60, rows=40, registry=None):
        master, slave = pty.openpty()
        try:
            fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", rows, columns, 0, 0))
            env = {**os.environ, "TERM": "xterm"}
            env.pop("COLUMNS", None)
            env.pop("LINES", None)
            target = [self.root] if registry is None else ["--registry-root", registry]
            process = subprocess.Popen([sys.executable, "-B", SCRIPTS / "view_run.py", *target, *arguments],
                                       stdin=subprocess.DEVNULL if registry is None else slave,
                                       stdout=slave, stderr=slave, env=env)
            try:
                yield process, master
            finally:
                if process.poll() is None:
                    process.kill()
                process.wait(timeout=5)
        finally:
            os.close(slave)
            os.close(master)

    def read_until(self, fd, marker):
        deadline = time.monotonic() + 5
        output = bytearray()
        while marker not in output:
            remaining = max(0, deadline - time.monotonic())
            if not select.select([fd], [], [], remaining)[0]:
                self.fail(f"Missing {marker!r} in terminal output {output!r}")
            output.extend(os.read(fd, 65536))
        return output.decode("utf-8").replace("\r\n", "\n")

    def test_renderer_shows_actual_edges_and_frontier(self):
        initialize(plan(node("report", "collect", "inspect"), node("inspect"), node("collect"),
                        node("publish", executor="inline"), node("unrelated"),
                        gates=[{"before": "publish", "type": "approval"}]),
                   self.root, self.base, "session", "driver")
        self.tick(limit=1)
        before = self.hashes()

        output = render_run(self.root, 90)

        roots, descendants = output.split("Depth 1\n")
        self.assertIn("Depth 0\n", roots)
        self.assertIn("collect [assigned] attempt 1", roots)
        self.assertIn("inspect [ready] attempt 0", roots)
        self.assertIn("unrelated [ready] attempt 0", roots)
        self.assertIn("publish [pending] attempt 0\n    waiting for gate: approval", roots)
        self.assertEqual(descendants.splitlines(), [
            "  report [pending] attempt 0",
            "    depends on collect, inspect",
            "    waiting for inputs: collect, inspect",
        ])
        self.assertEqual(self.hashes(), before)

    def test_narrow_once_shows_completed_run_without_control_characters(self):
        initialize(plan(node("한글검사", executor="inline", description="private work instructions")),
                   self.root, self.base, "session\x1b[31m\x9d한글", "driver")
        job, = self.tick()["dispatch"]
        item, = job["items"]
        Path(item["artifact_ref"]).write_text(json.dumps({
            "item_id": item["item_id"], "status": "ok", "findings": [], "evidence": [],
            "confidence": "high", "errors": [],
        }), encoding="utf-8")
        self.tick({"type": "complete", "reservation_id": job["reservation_id"]})
        before = self.hashes()

        for columns in (32, 0):
            with self.subTest(columns=columns), self.tty("--once", columns=columns) as (process, terminal):
                output = self.read_until(terminal, b"[done] attempt 1")
                self.assertEqual(process.wait(timeout=5), 0)
                self.assertIn("[completed]", output)
                self.assertIn("한글검사", output)
                self.assertNotIn("private work instructions", output)
                self.assertTrue(all(char.isprintable() or char == "\n" for char in output), output)
                for line in output.splitlines():
                    cells = sum(2 if east_asian_width(char) in ("F", "W") else 1 for char in line)
                    self.assertLessEqual(cells, columns or 80, line)
        self.assertEqual(self.hashes(), before)

    def test_worker_error_cannot_inject_terminal_controls(self):
        initialize(plan(node("collect"), node("report", "collect")), self.root, self.base, "session", "driver")
        job, = self.tick()["dispatch"]
        self.tick({"type": "refused", "reservation_id": job["reservation_id"],
                   "error": "host\x1b[31merror\nnext\x9dline"})

        output = render_run(self.root, 80)

        self.assertIn("collect [failed] attempt 1\n    error: host [31merror next line", output)
        self.assertIn("report [blocked] attempt 0", output)

    def test_watch_recovers_and_shows_only_the_new_revisions_edges(self):
        initialize(plan(node("old-source"), node("report", "old-source")),
                   self.root, self.base, "session", "driver")
        header = load_snapshot(self.root).header
        old_plan = self.root / "plans" / f"{header['plan_revision']}.json"
        original = old_plan.read_bytes()
        before = self.hashes()
        old_marker = b"waiting for inputs: old-source"

        with self.tty("--watch") as (process, terminal):
            first = self.read_until(terminal, old_marker)
            self.assertIn(f"Revision {header['plan_revision'][:12]}  seq 0", first)
            self.assertIn("depends on old-source", first)
            self.assertFalse(select.select([terminal], [], [], 0.6)[0], "unchanged run was redrawn")

            atomic_write(old_plan, b"unreadable revision")
            degraded = self.read_until(terminal, old_marker)
            self.assertIn("Status unknown", degraded)
            self.assertIn("Snapshot read error: plan revision hash mismatch", degraded)
            self.assertIn("Last readable snapshot", degraded)
            self.assertIn("depends on old-source", degraded)

            atomic_write(old_plan, original)
            recovered = self.read_until(terminal, old_marker)
            self.assertNotIn("Snapshot read error", recovered)
            self.assertEqual(self.hashes(), before)

            updated = plan(node("new-source"), node("report", "new-source"))
            revision = store_plan(self.root, updated)
            store_ledger(self.root, {**header, "plan_revision": revision, "seq": 1},
                         {key: new_item(key) for key in ("new-source", "report")})
            committed = self.hashes()
            changed = self.read_until(terminal, b"waiting for inputs: new-source")
            self.assertIn(f"Revision {revision[:12]}  seq 1", changed)
            self.assertIn("depends on new-source", changed)
            self.assertNotIn("old-source", changed)
            process.send_signal(signal.SIGINT)
            self.assertEqual(process.wait(timeout=5), 0)

        self.assertEqual(self.hashes(), committed)

    def test_missing_snapshot_fails_one_shot(self):
        result = subprocess.run([sys.executable, "-B", SCRIPTS / "view_run.py", self.root],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, "")
        self.assertIn("Snapshot read error", result.stderr)
        self.assertFalse(self.root.exists())

    def make_registered(self, name, project, registry, status):
        root = self.base / name
        initial = initialize(plan(node(name, executor="inline")), root, project, name, "driver", registry)
        request = {"run_id": initial["run_id"], "owner": "driver", "owner_epoch": 1, "expected_seq": 0}
        active = step(root, request)
        reservation, = active["dispatch"]
        kind = {"failed": "complete", "completed": "complete", "unknown": "uncertain"}.get(status)
        if kind:
            extras = {"error": "lost status"} if status == "unknown" else {}
            if status == "completed":
                output = Path(reservation["items"][0]["artifact_ref"])
                output.write_text(json.dumps({"item_id": name, "status": "ok", "findings": [],
                                              "evidence": [], "confidence": "high", "errors": []}))
            step(root, {**request, "expected_seq": active["seq"], "events": [
                {"type": kind, "reservation_id": reservation["reservation_id"], **extras},
            ]})
        return initial["run_id"]

    def test_shared_overview_and_tty_navigation_leave_files_unchanged(self):
        registry = self.base / "registry"
        alpha, beta = self.base / "alpha", self.base / "beta"
        alpha.mkdir()
        beta.mkdir()
        active_id = self.make_registered("active-demo", alpha, registry, "running")
        self.make_registered("done-demo", alpha, registry, "completed")
        self.make_registered("bad-demo", beta, registry, "failed")
        self.make_registered("lost-demo", beta, registry, "unknown")
        before = {path: sha256(path.read_bytes()).hexdigest()
                  for path in self.base.rglob("*") if path.is_file()}
        with self.tty("--watch", registry=registry, columns=100, rows=50) as (process, terminal):
            listing = self.read_until(terminal, b"'q' quit")
            self.assertIn("Global slots observed", listing)
            self.assertIn("Project / session / run", listing)
            for status in ("running", "completed", "failed", "unknown"):
                self.assertIn("[" + status, listing)
            os.write(terminal, (active_id[:12] + "\n").encode())
            detail = self.read_until(terminal, b"'back' for runs")
            self.assertIn(f"Run {active_id} [running]", detail)
            os.write(terminal, b"back\n")
            self.assertIn("Project / session / run", self.read_until(terminal, b"'q' quit"))
            os.write(terminal, b"q\n")
            self.assertEqual(process.wait(timeout=5), 0)
        result = subprocess.run([sys.executable, "-B", SCRIPTS / "view_run.py", "--registry-root",
                                 registry, "--run", active_id, "--once"], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"Run {active_id} [running]", result.stdout)
        self.assertEqual({path: sha256(path.read_bytes()).hexdigest()
                          for path in self.base.rglob("*") if path.is_file()}, before)

    def test_overview_marks_unlistable_registry_unknown(self):
        registry = self.base / "registry"
        project = self.base / "project"
        project.mkdir()
        self.make_registered("demo", project, registry, "running")
        directory = registry / "runs" / "open"
        mode = directory.stat().st_mode & 0o777
        try:
            directory.chmod(0o300)
            if os.access(directory, os.R_OK):
                self.skipTest("test process can still list the directory")
            proc = subprocess.run([sys.executable, "-B", SCRIPTS / "view_run.py",
                                   "--registry-root", registry, "--once"], capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("open registry", proc.stdout)
            self.assertIn("unknown", proc.stdout)
            self.assertIn("Slot totals are incomplete", proc.stdout)
        finally:
            directory.chmod(mode)


if __name__ == "__main__":
    unittest.main()
