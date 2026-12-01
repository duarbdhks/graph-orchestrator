#!/usr/bin/env python3
"""Publish a read-only local HTML view of graph-orchestrator runs."""

from __future__ import annotations

import argparse
from collections import Counter
import json
import math
from pathlib import Path
import re
from shutil import copyfile
import tempfile
import time
from typing import NamedTuple

import run_registry
from run_graph import (
    Snapshot, atomic_write, awaiting_reconciliation, conflicts, declared_write_locks,
    dependencies, digest, frontier, graph_order, load_snapshot, path_claims, valid_output,
)


REFRESH_SECONDS = 0.25
IDLE_REFRESH_SECONDS = 0.75
HISTORY_REFRESH_SECONDS = 60
UNKNOWN = "작업 상태를 확인할 수 없습니다."
READ_ERRORS = (OSError, ValueError, KeyError, TypeError, AttributeError, RuntimeError, OverflowError)
GITHUB_EVIDENCE = re.compile(
    r"https://github\.com/[A-Za-z0-9][A-Za-z0-9_-]*/([A-Za-z0-9_.-]+)/(pull|actions/runs)/([1-9][0-9]*)"
)


class Observation(NamedTuple):
    stamp: tuple
    plan_path: Path | None
    refresh_at: float
    snapshot: Snapshot | None
    view: dict


def label(value: str | None, fallback: str) -> str:
    clean = "".join(char if char.isprintable() else " " for char in (value or ""))
    return " ".join(clean.split()) or fallback


def project_name(root: Path) -> str:
    return label((root.parent if root.name == ".git" else root).name, "프로젝트")


def file_stamp(path: Path | None) -> tuple | None:
    if path is not None:
        try:
            info = path.stat()
        except OSError:
            return None
        return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns
    return None


def evidence_links(refs) -> list[dict]:
    if not isinstance(refs, list):
        return []
    links = {}
    has_ci = False
    for ref in refs:
        match = GITHUB_EVIDENCE.fullmatch(ref) if isinstance(ref, str) else None
        if match is None or match[1] in (".", ".."):
            continue
        _, kind, number = match.groups()
        if kind == "actions/runs":
            if has_ci:
                continue
            has_ci = True
        caption = "CI 결과" if kind == "actions/runs" else f"PR #{number}"
        links.setdefault(ref.lower(), {"url": ref, "label": caption})
        if len(links) == 3:
            break
    return list(links.values())


def project_run(root: Path, snapshot: Snapshot, now: float) -> tuple[dict, float]:
    header, plan, items = snapshot
    nodes = {node["id"]: node for node in plan["nodes"]}
    names = {node["id"]: label(node.get("description"), f"작업 {i}") for i, node in enumerate(plan["nodes"], 1)}
    reservations = {key: item for item in header["reservations"].values() for key in item["items"]}
    order, _ = graph_order(plan)
    lifecycle = header["lifecycle"]
    ready_ids, waiting = set(), {}
    rows = items
    if lifecycle not in ("completed", "failed"):
        rows = {key: row.copy() for key, row in items.items()}
        ready, waiting, _ = frontier(root, Snapshot(header, plan, rows), nodes)
        ready_ids = {node["id"] for node, _ in ready}
    observation = header.get("observed_at")
    elapsed = now - observation if type(observation) in (int, float) and math.isfinite(observation) else None
    fresh = elapsed is not None and 0 <= elapsed < 60
    stale_reason = ("최근 1분 동안 새 진행 기록이 없습니다." if elapsed is not None and elapsed >= 60
                    else "작업의 진행 기록을 확인할 수 없습니다.")
    levels, tasks = {}, []
    for key in order:
        parents = dependencies(nodes[key])
        levels[key] = 1 + max((levels[parent] for parent in parents), default=-1)
        row, reservation = rows[key], reservations.get(key, {})
        state, reason = "waiting", ""
        if reservation and awaiting_reconciliation(reservation):
            state, reason = "unknown", "배정된 작업의 시작 또는 종료 여부를 확인해야 합니다."
        elif row["status"] == "done":
            state = "done" if valid_output(root, row) else "unknown"
            if state == "unknown":
                reason = "완료 결과를 읽을 수 없거나 기존 기록과 일치하지 않습니다."
        elif row["status"] == "failed":
            state, reason = "failed", "작업이 실패했습니다."
        elif row["status"] == "blocked":
            reason = "진행에 필요한 조건을 충족하지 못했습니다."
        elif row["status"] == "running" and reservation.get("state") == "attached":
            state, reason = ("running", "") if fresh else ("unknown", stale_reason)
        elif row["status"] == "running" and reservation.get("executor") == "inline":
            state, reason = ("assigned", "") if fresh else ("unknown", stale_reason)
        elif waiting.get(key, "").startswith("gate:"):
            reason = "검증 또는 승인을 기다리고 있습니다."
        elif key in waiting:
            reason = "선행 작업의 결과를 기다리고 있습니다."
        task = {"id": key, "title": names[key], "state": state, "reason": reason,
                "level": levels[key], "parents": parents}
        if state == "done":
            links = evidence_links(row.get("evidence_refs"))
            if links:
                task["links"] = links
        tasks.append(task)

    done = sum(task["state"] == "done" for task in tasks)
    unknown_reasons = [task["reason"] for task in tasks if task["state"] == "unknown"]
    if unknown_reasons:
        state, reason = "unknown", unknown_reasons[0] if len(unknown_reasons) == 1 else UNKNOWN
    elif lifecycle == "completed":
        state, reason = "done", ""
    elif lifecycle == "failed":
        state, reason = "failed", "완료하지 못한 작업이 있습니다."
    elif lifecycle == "paused":
        state, reason = "waiting", "작업이 일시정지되어 있습니다."
    elif any(task["state"] == "running" for task in tasks):
        state = "running"
        reason = "완료하지 못한 작업이 있습니다." if any(task["state"] == "failed" for task in tasks) else ""
    elif any(task["state"] == "assigned" for task in tasks):
        state, reason = "assigned", ""
    else:
        state = "waiting"
        reason = "" if ready_ids else next((task["reason"] for task in tasks if task["reason"]), "")
    project = header["project_id"]
    title = label(plan.get("goal"), next((names[key] for key in order if nodes[key].get("description")), "작업 묶음"))
    view = {"id": header["run_id"], "projectKey": digest(project.encode("utf-8")), "project": project_name(Path(project)),
            "title": title, "state": state, "reason": reason, "done": done, "total": len(tasks), "nodes": tasks}
    return view, min(now + 30, observation + 60) if fresh else now + 30


def unavailable(root: Path, previous: dict | None, run_id: str | None = None) -> dict:
    base = previous or {"id": run_id or digest(str(root).encode("utf-8")), "projectKey": digest(str(root.parent).encode("utf-8")),
                        "project": project_name(root.parent), "title": "작업 묶음", "done": 0, "total": 0, "nodes": []}
    reason = "실행 기록을 읽을 수 없어 작업 상태를 확인할 수 없습니다."
    tasks = [{**node, "state": "unknown", "reason": reason} for node in base["nodes"]]
    for task in tasks:
        task.pop("links", None)
    return {**base, "state": "unknown", "reason": reason, "nodes": tasks}


def observe(root: Path, previous: Observation | None = None, run_id: str | None = None) -> Observation:
    now = time.time()
    ledger_stamp = file_stamp(root / "ledger.jsonl")
    prior_plan = previous.plan_path if previous else None
    stamp = (ledger_stamp, file_stamp(prior_plan))
    if previous is not None and stamp == previous.stamp and now < previous.refresh_at:
        return previous
    try:
        cached = previous.snapshot if previous is not None and stamp == previous.stamp else None
        snapshot = cached or load_snapshot(root)
        plan_path = root / "plans" / (snapshot.header["plan_revision"] + ".json")
        plan_stamp = file_stamp(plan_path)
        view, refresh_at = project_run(root, snapshot, now)
        return Observation((ledger_stamp, plan_stamp), plan_path, refresh_at, snapshot, view)
    except READ_ERRORS:
        return Observation(stamp, prior_plan, now + 1, None, unavailable(root, previous.view if previous else None, run_id))


def shared_blockers(record: Observation, claims: list[dict], slots_full: bool) -> dict:
    if record.snapshot is None or record.snapshot.header["lifecycle"] != "active":
        return record.view
    header, plan, rows = record.snapshot
    by_id = {node["id"]: node for node in plan["nodes"]}
    candidates = [task for task in record.view["nodes"] if rows[task["id"]]["status"] == "pending"
                  and task["state"] == "waiting" and not task["reason"]]
    if not candidates:
        return record.view
    reasons = {}
    try:
        declared = declared_write_locks(plan, header)
        for task in candidates:
            node = by_id[task["id"]]
            paths = path_claims(node, header, declared)
            if any(conflicts(path, held) for path in paths for held in claims):
                reasons[task["id"]] = "같은 파일을 사용하는 다른 작업을 기다리는 중입니다."
            elif node["executor"] == "subagent" and slots_full:
                reasons[task["id"]] = "실행할 자리가 비기를 기다리고 있습니다."
    except READ_ERRORS:
        return unavailable(Path(header["checkout"]), record.view)
    if not reasons:
        return record.view
    view = {**record.view, "nodes": [
        {**task, "reason": reasons[task["id"]]} if task["id"] in reasons else task
        for task in record.view["nodes"]
    ]}
    if len(reasons) == len(candidates) and view["state"] == "waiting":
        view["reason"] = next(iter(reasons.values()))
    return view


class RegistryDashboard:
    def __init__(self, root: Path):
        self.root = root
        self.cache = {}
        self.history = {}
        self.history_stamp = None
        self.history_check = 0
        self.history_incomplete = False
        self.open = {}
        self.display = {"runs": [], "warning": "작업 상태를 확인하고 있습니다."}

    def scan(self, group: str, previous: dict) -> tuple[dict, bool]:
        try:
            missing_ok = not self.display["runs"] and not (self.root / "runs").exists()
            paths = list(run_registry.paths(self.root, (group,), missing_ok=missing_ok))
        except OSError:
            return {key: item._replace(snapshot=None, view=unavailable(self.root, item.view))
                    for key, item in previous.items()}, True
        records = {}
        incomplete = False
        for path in paths:
            try:
                try:
                    ref = run_registry.read_ref(path)
                except FileNotFoundError:
                    sibling = "history" if group == "open" else "open"
                    path = run_registry.ref_path(self.root, path.stem, sibling)
                    ref = run_registry.read_ref(path)
                location = Path(ref["run_root"]).resolve()
                record = observe(location, self.cache.get(location), ref["run_id"])
                if record.snapshot is not None:
                    run_registry.match(ref, record.snapshot.header, self.root)
                    if path.parent.name == "history" and record.snapshot.header["reservations"]:
                        raise ValueError("history entry still has reservations")
                else:
                    incomplete = True
                    if location not in self.cache:
                        record.view.update(project=project_name(Path(ref["project_id"])),
                                           projectKey=digest(ref["project_id"].encode("utf-8")))
                self.cache[location] = record
                records[ref["run_id"]] = record
            except READ_ERRORS:
                incomplete = True
                old = previous.get(path.stem)
                if old is not None:
                    records[path.stem] = old._replace(snapshot=None, view=unavailable(self.root, old.view))
        return records, incomplete

    def read(self) -> dict:
        directories = self.root / "runs"
        before = (file_stamp(directories / "open"), file_stamp(directories / "history"))
        stamp = before[1]
        now = time.monotonic()
        if stamp != self.history_stamp or now >= self.history_check:
            self.history, self.history_incomplete = self.scan("history", self.history)
            self.history_stamp, self.history_check = stamp, now + HISTORY_REFRESH_SECONDS
        self.open, open_incomplete = self.scan("open", self.open)
        # A move or changed ledger can make separate reads disagree about the same instant.
        after = (file_stamp(directories / "open"), file_stamp(directories / "history"))
        if before != after or any(
            file_stamp(record.plan_path.parent.parent / "ledger.jsonl") != record.stamp[0]
            for record in self.open.values() if record.snapshot is not None
        ):
            return self.display
        slots = Counter()
        claims = []
        for record in self.open.values():
            if record.snapshot is None:
                continue
            header = record.snapshot.header
            for reservation in header["reservations"].values():
                slots[header["session_id"]] += int(reservation["slot"])
                claims.extend(reservation["claims"])
        output = {key: record.view for key, record in self.history.items()}
        incomplete = self.history_incomplete or open_incomplete
        for key, record in self.open.items():
            view = record.view
            if record.snapshot is not None and not open_incomplete:
                session = record.snapshot.header["session_id"]
                try:
                    total, session_limit = run_registry.limits(self.root, session)
                    view = shared_blockers(record, claims, sum(slots.values()) >= total or slots[session] >= session_limit)
                except READ_ERRORS:
                    incomplete = True
            output[key] = view
        result = {"runs": sorted(output.values(), key=lambda view: (view["project"], view["title"], view["id"]))}
        if incomplete:
            result["warning"] = "일부 작업의 상태를 확인할 수 없습니다."
        self.display = result
        return result


def publish(read, watch: bool) -> Path:
    folder = Path(tempfile.mkdtemp(prefix="graph-dashboard-"))
    assets = Path(__file__).resolve().parent
    page = folder / "dashboard.html"
    copyfile(assets / page.name, page)
    copyfile(assets / "dashboard.js", folder / "dashboard.js")
    previous = None
    while True:
        snapshot = read()
        if snapshot != previous:
            state = json.dumps({**snapshot, "live": watch}, ensure_ascii=True, separators=(",", ":"), allow_nan=False)
            version = digest(state.encode("utf-8"))
            atomic_write(folder / "dashboard-data.js", f'window.graphDashboard("{version}",{state});\n'.encode("utf-8"))
            if previous is None:
                print(page, flush=True)
            previous = snapshot
        if not watch:
            return page
        active = any(
            run["state"] in ("running", "waiting", "assigned")
            or any(task["state"] == "running" for task in run["nodes"])
            for run in snapshot["runs"]
        )
        time.sleep(REFRESH_SECONDS if active else IDLE_REFRESH_SECONDS)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_root", metavar="run-root", nargs="?", type=Path)
    parser.add_argument("--registry-root", type=Path, default=run_registry.default_root())
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true", help="Write one dashboard snapshot (default).")
    mode.add_argument("--watch", action="store_true", help="Refresh the dashboard while this command runs.")
    args = parser.parse_args(argv)
    root = args.run_root.resolve() if args.run_root else None
    previous = None

    def current():
        nonlocal previous
        previous = observe(root, previous)
        return {"runs": [previous.view]}

    source = current if root is not None else RegistryDashboard(args.registry_root.resolve()).read
    try:
        publish(source, args.watch)
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
