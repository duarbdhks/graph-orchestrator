#!/usr/bin/env python3
"""Publish a read-only local HTML view of graph-orchestrator runs."""

from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
from shutil import copyfile
import tempfile
import time
from typing import NamedTuple

from run_graph import Snapshot, atomic_write, dependencies, digest, frontier, graph_order, load_snapshot, valid_output


REFRESH_SECONDS = 0.25
UNKNOWN = "작업 상태를 확인할 수 없습니다."
READ_ERRORS = (OSError, ValueError, KeyError, TypeError, AttributeError, RuntimeError, OverflowError)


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


def project_run(root: Path, snapshot: Snapshot, now: float) -> tuple[dict, float]:
    header, plan, items = snapshot
    nodes = {node["id"]: node for node in plan["nodes"]}
    names = {node["id"]: label(node.get("description"), f"작업 {i}") for i, node in enumerate(plan["nodes"], 1)}
    reservations = {key: item for item in header["reservations"].values() for key in item["items"]}
    order, _ = graph_order(plan)
    rows = {key: row.copy() for key, row in items.items()}
    ready, waiting, _ = frontier(root, Snapshot(header, plan, rows), nodes)
    ready_ids = {node["id"] for node, _ in ready}
    observation = header.get("observed_at")
    fresh = (type(observation) in (int, float) and math.isfinite(observation)
             and 0 <= now - observation < 60)
    levels, tasks = {}, []
    for key in order:
        parents = dependencies(nodes[key])
        levels[key] = 1 + max((levels[parent] for parent in parents), default=-1)
        row, reservation = rows[key], reservations.get(key, {})
        state, reason = "waiting", ""
        if reservation.get("state") == "uncertain" or (reservation.get("state") == "finished" and reservation.get("error")):
            state, reason = "unknown", UNKNOWN
        elif row["status"] == "done":
            state = "done" if valid_output(root, row) else "unknown"
            if state == "unknown":
                reason = "완료 결과를 확인할 수 없습니다."
        elif row["status"] == "failed":
            state, reason = "failed", "작업이 실패했습니다."
        elif row["status"] == "blocked":
            reason = "진행에 필요한 조건을 충족하지 못했습니다."
        elif row["status"] == "running" and reservation.get("state") == "attached":
            state, reason = ("running", "") if fresh else ("unknown", UNKNOWN)
        elif waiting.get(key, "").startswith("gate:"):
            reason = "검증 또는 승인을 기다리고 있습니다."
        elif key in waiting:
            reason = "선행 작업의 결과를 기다리고 있습니다."
        tasks.append({"id": key, "title": names[key], "state": state, "reason": reason,
                      "level": levels[key], "parents": parents})

    lifecycle = header["lifecycle"]
    done = sum(task["state"] == "done" for task in tasks)
    if any(task["state"] == "unknown" for task in tasks):
        state, reason = "unknown", UNKNOWN
    elif lifecycle == "completed":
        state, reason = "done", ""
    elif lifecycle == "failed":
        state, reason = "failed", "완료하지 못한 작업이 있습니다."
    elif lifecycle == "paused":
        state, reason = "waiting", "작업이 일시정지되어 있습니다."
    elif any(task["state"] == "running" for task in tasks):
        state = "running"
        reason = "완료하지 못한 작업이 있습니다." if any(task["state"] == "failed" for task in tasks) else ""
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
    return {**base, "state": "unknown", "reason": UNKNOWN,
            "nodes": [{**node, "state": "unknown", "reason": UNKNOWN} for node in base["nodes"]]}


def observe(root: Path, previous: Observation | None = None, run_id: str | None = None) -> Observation:
    now = time.time()
    ledger_stamp = file_stamp(root / "ledger.jsonl")
    prior_plan = previous.plan_path if previous else None
    stamp = (ledger_stamp, file_stamp(prior_plan))
    if previous is not None and stamp == previous.stamp and now < previous.refresh_at:
        return previous
    try:
        snapshot = load_snapshot(root)
        plan_path = root / "plans" / (snapshot.header["plan_revision"] + ".json")
        plan_stamp = file_stamp(plan_path)
        view, refresh_at = project_run(root, snapshot, now)
        return Observation((ledger_stamp, plan_stamp), plan_path, refresh_at, snapshot, view)
    except READ_ERRORS:
        return Observation(stamp, prior_plan, now + 1, None, unavailable(root, previous.view if previous else None, run_id))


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
            state = json.dumps(snapshot, ensure_ascii=True, separators=(",", ":"), allow_nan=False)
            version = digest(state.encode("utf-8"))
            atomic_write(folder / "dashboard-data.js", f'window.graphDashboard("{version}",{state});\n'.encode("utf-8"))
            if previous is None:
                print(page, flush=True)
            previous = snapshot
        if not watch:
            return page
        time.sleep(REFRESH_SECONDS)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_root", metavar="run-root", type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true", help="Write one dashboard snapshot (default).")
    mode.add_argument("--watch", action="store_true", help="Refresh the dashboard while this command runs.")
    args = parser.parse_args(argv)
    root = args.run_root.resolve()
    previous = None

    def current():
        nonlocal previous
        previous = observe(root, previous)
        return {"runs": [previous.view]}

    try:
        publish(current, args.watch)
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
