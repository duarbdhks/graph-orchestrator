#!/usr/bin/env python3
"""Read-only terminal view of registered runs and their graphs."""

from __future__ import annotations

import argparse
from collections import Counter
import math
import os
from pathlib import Path
import select
import shutil
import sys
import textwrap
import time
from unicodedata import east_asian_width

import run_registry
from run_graph import (
    Snapshot, awaiting_reconciliation, dependencies, digest, frontier, gated,
    graph_order, load_header, load_snapshot,
)


READ_ERRORS = (OSError, ValueError, KeyError, TypeError, AttributeError, RuntimeError)
REFRESH_SECONDS = 0.25


def recent_observation(header: dict) -> float | None:
    observed = header.get("observed_at")
    return observed if type(observed) in (int, float) and math.isfinite(observed) else None


def run_status(header: dict, now: float) -> str:
    lifecycle = header["lifecycle"]
    active = header["reservations"]
    if any(awaiting_reconciliation(entry) for entry in active.values()):
        return "unknown"
    if lifecycle in ("completed", "failed"):
        return lifecycle
    observed = recent_observation(header)
    if not active and (lifecycle == "paused" or observed is None):
        return "waiting"
    if observed is not None and 0 <= now - observed <= 60:
        return "running"
    return "unknown"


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
                if reservation["claims"]:
                    graph.append("    claims " + ", ".join(claim["path"] for claim in reservation["claims"]))
                reason = reason or reservation.get("error")
            if reason:
                graph.append(f"    error: {reason}")

    lifecycle = run_status(header, time.time())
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


def _read_run(root: Path) -> tuple[Path, list[str], float | None]:
    snapshot = load_snapshot(root)
    plan = root / "plans" / f"{snapshot.header['plan_revision']}.json"
    observed = recent_observation(snapshot.header)
    expires = observed + 60 if observed is not None and run_status(snapshot.header, time.time()) == "running" else None
    return plan, _snapshot_lines(root, snapshot), expires


def render_run(root: Path, width: int) -> str:
    """Return the run's current snapshot as terminal-safe plain text."""
    _, lines, _ = _read_run(Path(root))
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
    plan = stamp = shown = error = expiry = None
    lines = []
    redraw = sys.stdout.isatty() and os.environ.get("TERM") != "dumb"
    while True:
        current = (_file_stamp(ledger), _file_stamp(plan) if plan is not None else None)
        if current != stamp or error is not None or (expiry is not None and time.time() >= expiry):
            try:
                plan, lines, expiry = _read_run(root)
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


def entries(registry: Path, groups=("open", "history")) -> dict:
    rows = {}
    paths = []
    for group in groups:
        try:
            paths.extend(run_registry.paths(registry, (group,), missing_ok=True))
        except OSError as exc:
            key = f"{group} registry"
            rows[key] = ({"run_id": key, "project_id": "?", "session_id": "?", "run_root": None}, None, str(exc))
    for path in paths:
        key = path.stem
        ref = {"run_id": key, "project_id": "?", "session_id": "?", "run_root": None}
        header = None
        error = None
        try:
            ref = run_registry.read_ref(path)
            root = Path(ref["run_root"])
            loaded = load_header(root)
            run_registry.match(ref, loaded, registry)
            if path.parent.name == "history" and loaded["reservations"]:
                raise ValueError("history entry still has reservations")
            revision = loaded.get("plan_revision")
            if not isinstance(revision, str) or len(revision) != 64 or any(c not in "0123456789abcdef" for c in revision):
                raise ValueError("invalid plan revision")
            if digest((root / "plans" / f"{revision}.json").read_bytes()) != revision:
                raise ValueError("plan revision hash mismatch")
            header = loaded
        except FileNotFoundError as exc:
            if not path.exists():
                continue
            error = str(exc)
        except READ_ERRORS as exc:
            error = str(exc)
        rows[key] = (ref, header, error)
    return rows


def overview(rows: dict, registry: Path) -> list[str]:
    if not rows:
        return ["No registered runs"]
    session_used = Counter()
    for ref, header, _ in rows.values():
        if header is not None:
            session_used[ref["session_id"]] += sum(item["slot"] for item in header["reservations"].values())
    try:
        cap, _ = run_registry.limits(registry, "")
    except READ_ERRORS:
        cap = "?"
    lines = [f"Global slots observed {sum(session_used.values())}/{cap}", "Project / session / run"]
    order = sorted(rows.values(), key=lambda row: (row[0]["project_id"], row[0]["session_id"], row[0]["run_id"]))
    for ref, header, error in order:
        project, session, run_id = (ref[key] for key in ("project_id", "session_id", "run_id"))
        if header is None:
            status = f"unknown  {error or 'unreadable ledger'}"
        else:
            status = run_status(header, time.time())
            slots = sum(item["slot"] for item in header["reservations"].values())
            status += f"  {slots} slots (session {session_used[session]})  seq {header['seq']}"
            observed = recent_observation(header)
            if observed is not None:
                status += "  last seen " + time.strftime("%H:%M:%S", time.localtime(observed))
        lines.append(f"{project} / {session} / {run_id}  [{status}]")
    if any(header is None for _, header, _ in order):
        lines.append("Slot totals are incomplete")
    return lines


def select_run(rows: dict, selection: str) -> Path:
    hits = [key for key in rows if key.startswith(selection)]
    if len(hits) != 1:
        raise ValueError("provide a unique run ID or prefix")
    ref, header, error = rows[hits[0]]
    if header is None:
        raise ValueError(f"run status unknown: {error}")
    return Path(ref["run_root"])


def watch_registry(registry: Path) -> None:
    selected = None
    rows, old, last_detail = {}, None, []
    history, history_stamp, history_check = {}, None, 0.0
    detail_plan = detail_stamp = detail_expiry = detail_error = None
    wrapped_key, visible = None, []
    error = ""
    page = 0
    now = 0.0
    tty = sys.stdout.isatty() and sys.stdin.isatty() and os.environ.get("TERM") != "dumb"

    def poll():
        nonlocal history, history_stamp, history_check
        stamp = _file_stamp(registry / "runs" / "history")
        instant = time.monotonic()
        if stamp != history_stamp or instant >= history_check:
            history = entries(registry, ("history",))
            history_stamp = stamp
            history_check = instant + 30
        return {**history, **entries(registry, ("open",))}

    if os.name != "posix" or not tty:
        while True:
            frame = overview(poll(), registry)
            if frame != old:
                print("\n".join(_wrap_lines(frame, _terminal_size()[0])), flush=True)
                old = frame
            time.sleep(1)
    while True:
        size = shutil.get_terminal_size()
        if selected is None:
            if time.monotonic() >= now:
                rows = poll()
                now = time.monotonic() + 1
            lines = overview(rows, registry)
            prompt = "Run ID or prefix, 'n'/'p' page, 'q' quit"
        else:
            stamp = (_file_stamp(selected / "ledger.jsonl"), _file_stamp(detail_plan) if detail_plan else None)
            if stamp != detail_stamp or detail_error is not None or (detail_expiry is not None and time.time() >= detail_expiry):
                try:
                    detail_plan, last_detail, detail_expiry = _read_run(selected)
                    detail_stamp, detail_error = stamp, None
                except READ_ERRORS as exc:
                    detail_error = str(exc)
            lines = ["Status unknown", detail_error, *last_detail] if detail_error else last_detail
            prompt = "'back' for runs, 'n'/'p' page, 'q' quit"
        current_key = (size.columns, lines)
        if current_key != wrapped_key:
            visible = _wrap_lines(lines, size.columns)
            wrapped_key = current_key
        height = max(1, size.lines - 3)
        pages = max(1, (len(visible) + height - 1) // height)
        page = min(page, pages - 1)
        screen = [*visible[page * height:(page + 1) * height], f"{page + 1}/{pages}",
                  *_wrap_lines([error] if error else [], size.columns), *_wrap_lines([prompt], size.columns)]
        if screen != old:
            print("\x1b[H\x1b[J" + "\n".join(screen), end="", flush=True)
            old = screen
        timeout = REFRESH_SECONDS if selected is not None else 1.0
        readable, _, _ = select.select([sys.stdin], [], [], timeout)
        if not readable:
            continue
        raw = sys.stdin.readline()
        command = raw.strip()
        error = ""
        if not raw or command == "q":
            return
        if command in ("n", "p"):
            page = max(0, page + (1 if command == "n" else -1))
        elif command == "back":
            selected, last_detail, page, now = None, [], 0, 0.0
        elif command:
            try:
                selected, last_detail, page = select_run(rows, command), [], 0
                detail_plan = detail_stamp = detail_expiry = detail_error = None
            except ValueError as exc:
                error = str(exc)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_root", metavar="run-root", type=Path, nargs="?")
    parser.add_argument("--run", metavar="ID", help="Open a registered run by ID or unique prefix.")
    parser.add_argument("--registry-root", type=Path, default=run_registry.default_root())
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true", help="Print one snapshot (default).")
    mode.add_argument("--watch", action="store_true", help="Refresh when the run changes.")
    args = parser.parse_args(argv)
    if args.run_root is not None and args.run is not None:
        parser.error("choose a run root or --run")

    try:
        registry = args.registry_root.resolve()
        root = args.run_root
        if args.run is not None:
            root = select_run(entries(registry), args.run)
        if root is None and args.watch:
            watch_registry(registry)
        elif root is None:
            print("\n".join(_wrap_lines(overview(entries(registry), registry), _terminal_size()[0])))
        elif args.watch:
            _watch(root)
        else:
            print(render_run(root, _terminal_size()[0]))
    except KeyboardInterrupt:
        return 0
    except READ_ERRORS as exc:
        lines = _wrap_lines([f"Snapshot read error: {exc}"], _terminal_size()[0])
        print("\n".join(lines), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
