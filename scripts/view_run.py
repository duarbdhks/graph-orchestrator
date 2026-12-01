#!/usr/bin/env python3
"""Read-only terminal view of a single graph-orchestrator run."""

from __future__ import annotations

import argparse
from collections import Counter
import os
from pathlib import Path
import shutil
import sys
import textwrap
import time
from unicodedata import east_asian_width

from run_graph import Snapshot, dependencies, frontier, gated, graph_order, load_snapshot


READ_ERRORS = (OSError, ValueError, KeyError, TypeError, AttributeError, RuntimeError)
REFRESH_SECONDS = 0.25


def _snapshot_lines(root: Path, snapshot: Snapshot) -> list[str]:
    header, plan, rows = snapshot
    nodes = {node["id"]: node for node in plan["nodes"]}
    order, _ = graph_order(plan)
    ready, waiting, _ = frontier(root, snapshot, nodes)
    ready_ids = {node["id"] for node, _ in ready}
    gates = gated(plan)
    reservations = header["reservations"].values()
    assigned = {key: reservation for reservation in reservations for key in reservation.get("items", ())}

    dependencies_by_id = {key: dependencies(node) for key, node in nodes.items()}
    depths, levels = {}, {}
    for key in order:
        depth = 1 + max((depths[upstream] for upstream in dependencies_by_id[key]), default=-1)
        depths[key] = depth
        levels.setdefault(depth, []).append(key)

    counts = Counter()
    graph = []
    for depth, keys in sorted(levels.items()):
        graph.extend(["", f"Depth {depth}"])
        for key in keys:
            row = rows[key]
            state = row["status"]
            if state == "running":
                state = "assigned"
            elif key in ready_ids:
                state = "ready"
            counts[state] += 1
            graph.append(f"  {key} [{state}] attempt {row['attempt']}")
            if dependencies_by_id[key]:
                graph.append(f"    depends on {', '.join(dependencies_by_id[key])}")
            if key in waiting:
                graph.append(f"    waiting for {waiting[key]}")
            elif key in gates:
                graph.append(f"    gates {', '.join(gates[key])}")
            reason = row.get("error")
            if key in assigned:
                reservation = assigned[key]
                child = (reservation.get("agent_id") or "")[:12]
                graph.append(f"    reservation {reservation['state']} {child}".rstrip())
                reason = reason or reservation.get("error")
            if reason:
                graph.append(f"    error: {reason}")

    lifecycle = header["lifecycle"]
    if any(reservation["state"] == "uncertain" for reservation in reservations):
        lifecycle = f"unknown (ledger {lifecycle})"
    slots = sum(reservation["slot"] for reservation in reservations)
    return [
        f"Run {header['run_id']} [{lifecycle}]",
        f"Revision {header['plan_revision'][:12]}  seq {header['seq']}",
        f"Session {header['session_id']}  slots in use {slots}",
        "  ".join(f"{state} {count}" for state, count in sorted(counts.items())),
        *graph,
    ]


def _wrap_lines(lines: list[str], width: int) -> list[str]:
    width = max(1, width)
    wrapped = []
    for line in lines:
        clean = "".join(char if char.isprintable() else " " for char in line)
        wide = sum(east_asian_width(char) in ("F", "W") for char in clean if not char.isascii())
        if width == 1 and wide:
            clean = "".join("?" if east_asian_width(char) in ("F", "W") else char for char in clean)
        columns = width - min(width // 2, wide)
        indent = "  " if clean.startswith("  ") and columns > 4 else ""
        wrapped.extend(textwrap.wrap(clean, columns, subsequent_indent=indent, break_on_hyphens=False) or [""])
    return wrapped


def _read_run(root: Path) -> tuple[Path, list[str]]:
    snapshot = load_snapshot(root)
    plan = root / "plans" / f"{snapshot.header['plan_revision']}.json"
    return plan, _snapshot_lines(root, snapshot)


def render_run(root: Path, width: int) -> str:
    """Return the run's current snapshot as terminal-safe plain text."""
    _, lines = _read_run(Path(root))
    return "\n".join(_wrap_lines(lines, width))


def _file_stamp(path: Path) -> tuple | None:
    try:
        stat = path.stat()
    except OSError:
        return None
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def _terminal_size() -> tuple[int, int]:
    columns, rows = shutil.get_terminal_size()
    return columns or 80, rows or 24


def _watch(root: Path) -> None:
    ledger = root / "ledger.jsonl"
    plan = stamp = shown = error = None
    lines = []
    redraw = sys.stdout.isatty() and os.environ.get("TERM") != "dumb"
    while True:
        current = (_file_stamp(ledger), _file_stamp(plan) if plan is not None else None)
        if current != stamp or error is not None:
            try:
                plan, lines = _read_run(root)
                stamp = current
                error = None
            except READ_ERRORS as exc:
                error = f"Snapshot read error: {exc}"

        columns, rows = _terminal_size()
        frame = (columns, rows, error, lines)
        if frame != shown:
            visible = lines
            if error is not None:
                visible = ["Status unknown", error]
                if lines:
                    visible += ["Last readable snapshot", *lines]
            visible = _wrap_lines(visible, columns)
            if redraw:
                if len(visible) > rows:
                    more = f"+{len(visible) - rows + 1} lines (--once)"
                    visible = [*visible[:rows - 1], more[:columns]]
                print("\x1b[H\x1b[J" + "\n".join(visible), end="", flush=True)
            else:
                print("\n".join(visible), flush=True)
            shown = frame
        time.sleep(REFRESH_SECONDS)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_root", metavar="run-root", type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true", help="Print one snapshot (default).")
    mode.add_argument("--watch", action="store_true", help="Refresh when the run changes.")
    args = parser.parse_args(argv)

    try:
        if args.watch:
            _watch(args.run_root)
        else:
            print(render_run(args.run_root, _terminal_size()[0]))
    except KeyboardInterrupt:
        return 0
    except READ_ERRORS as exc:
        lines = _wrap_lines([f"Snapshot read error: {exc}"], _terminal_size()[0])
        print("\n".join(lines), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
