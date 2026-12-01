#!/usr/bin/env python3
"""Persist a graph and calculate the parent's next dispatches."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from collections import Counter
from contextlib import contextmanager, nullcontext
from pathlib import Path
from typing import NamedTuple

from graph_contract import normalize_plan, validate_results
import run_registry


class Snapshot(NamedTuple):
    header: dict
    plan: dict
    items: dict


def json_bytes(value) -> bytes:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False).encode("utf-8")


def digest(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def sync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def atomic_write(path: Path, content: bytes) -> None:
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", delete=False) as tmp:
        temp = Path(tmp.name)
        try:
            tmp.write(content)
            tmp.flush()
            os.fsync(tmp.fileno())
            tmp.close()
            os.replace(temp, path)
            sync_dir(path.parent)
        finally:
            temp.unlink(missing_ok=True)


@contextmanager
def locked(path: Path):
    import fcntl

    with path.open("a", encoding="utf-8") as fp:
        fcntl.flock(fp, fcntl.LOCK_EX)
        yield


def inside(root: Path, path: Path) -> Path:
    resolved = path.resolve()
    if not resolved.is_relative_to(root):
        raise ValueError(f"path outside {root}: {path}")
    return resolved


def canonical_project(directory: Path) -> tuple[str, str]:
    directory = directory.resolve(strict=True)
    if not directory.is_dir():
        raise ValueError("project root must be a directory")
    try:
        git = subprocess.run(
            ["git", "-C", str(directory), "rev-parse", "--path-format=absolute", "--git-common-dir", "--show-toplevel"],
            capture_output=True, text=True, check=False,
        )
    except FileNotFoundError:
        return str(directory), str(directory)
    if git.returncode == 0:
        common, checkout = git.stdout.splitlines()
        return str(Path(common).resolve()), str(Path(checkout).resolve())
    return str(directory), str(directory)


def identifier(value, label: str) -> str:
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise ValueError(f"{label} must be a non-blank string")
    return value


def number(value, label: str, minimum: int = 0) -> int:
    if type(value) is not int or value < minimum:
        raise ValueError(f"{label} must be an integer >= {minimum}")
    return value


def read_header(line: str) -> dict:
    header = json.loads(line)
    if not isinstance(header, dict) or header.get("schema_version") != 2:
        raise ValueError("expected a v2 ledger header")
    for key in ("run_id", "session_id", "project_id", "checkout", "owner"):
        identifier(header.get(key), key)
    for key in ("seq", "owner_epoch"):
        number(header.get(key), key)
    if header.get("lifecycle") not in ("active", "paused", "completed", "failed"):
        raise ValueError("invalid run lifecycle")
    if not isinstance(header.get("gates"), dict) or not isinstance(header.get("reservations"), dict):
        raise ValueError("invalid ledger gates or reservations")
    if "registry_root" in header and not Path(identifier(header["registry_root"], "registry root")).is_absolute():
        raise ValueError("registry root must be absolute")
    for reservation in header["reservations"].values():
        if (
            not isinstance(reservation, dict)
            or type(reservation.get("slot")) is not bool
            or not isinstance(reservation.get("claims"), list)
            or reservation.get("state") not in ("prepared", "attached", "finished", "uncertain")
            or reservation.get("executor") not in ("inline", "subagent")
            or not isinstance(reservation.get("items"), list)
            or not reservation["items"] or any(not isinstance(key, str) for key in reservation["items"])
            or not isinstance(reservation.get("resources"), list)
            or any(not isinstance(key, str) for key in reservation["resources"])
        ):
            raise ValueError("invalid ledger reservation")
        if (
            reservation["executor"] == "inline" and reservation["slot"]
            or reservation["executor"] == "subagent" and reservation["state"] in ("prepared", "attached")
            and not reservation["slot"]
        ):
            raise ValueError("reservation has inconsistent slot ownership")
        for claim in reservation["claims"]:
            if (
                not isinstance(claim, dict) or type(claim.get("write")) is not bool
                or not isinstance(claim.get("path"), str) or not Path(claim["path"]).is_absolute()
            ):
                raise ValueError("invalid write or read claim")
    return header


def load_header(root: Path) -> dict:
    with (root / "ledger.jsonl").open(encoding="utf-8") as fp:
        return read_header(fp.readline())


def load_snapshot(root: Path) -> Snapshot:
    root = root.resolve()
    with (root / "ledger.jsonl").open(encoding="utf-8") as fp:
        header = read_header(fp.readline())
        rows = {}
        for line in fp:
            item = json.loads(line)
            if not isinstance(item, dict):
                raise ValueError("invalid ledger item")
            item_id = identifier(item.get("item_id"), "ledger item ID")
            if item_id in rows or item.get("status") not in ("pending", "running", "done", "failed", "blocked"):
                raise ValueError(f"invalid or duplicate ledger item: {item_id}")
            number(item.get("attempt"), "attempt")
            rows[item_id] = item
    revision = identifier(header.get("plan_revision"), "plan revision")
    if len(revision) != 64 or any(c not in "0123456789abcdef" for c in revision):
        raise ValueError("invalid plan revision")
    raw = inside(root, root / "plans" / f"{revision}.json").read_bytes()
    if digest(raw) != revision:
        raise ValueError("plan revision hash mismatch")
    plan = json.loads(raw)
    if not isinstance(plan, dict) or plan.get("schema_version") != 2:
        raise ValueError("invalid ledger plan version")
    if any(node["id"] not in rows for node in plan["nodes"]):
        raise ValueError("plan items missing from ledger")
    return Snapshot(header, plan, rows)


def store_plan(root: Path, plan: dict) -> str:
    raw = json_bytes(plan)
    revision = digest(raw)
    path = inside(root, root / "plans" / f"{revision}.json")
    if not path.exists():
        atomic_write(path, raw)
    elif path.read_bytes() != raw:
        raise ValueError("existing plan revision hash mismatch")
    return revision


def store_ledger(root: Path, header: dict, items: dict) -> None:
    records = [json_bytes(header)]
    records.extend(json_bytes(row) for row in items.values())
    atomic_write(root / "ledger.jsonl", b"\n".join(records) + b"\n")


def new_item(item_id: str, attempt: int = 0) -> dict:
    return {
        "item_id": item_id, "status": "pending", "attempt": attempt,
        "input_refs": [], "output_ref": None, "output_hash": None,
        "evidence_refs": [], "error": None, "ready_seq": None,
    }


def initialize(plan: dict, root: Path | None, project: Path, session: str, owner: str, registry: Path | None = None) -> dict:
    session = identifier(session, "session ID")
    owner = identifier(owner, "owner")
    project_id, checkout = canonical_project(project)
    run_id = str(uuid.uuid4())
    root = (root if root is not None else Path(checkout) / "artifacts" / "graph-orchestrator" / run_id).resolve()
    root.mkdir(parents=True, exist_ok=True)
    registry = run_registry.open_root(registry) if registry is not None else None
    with (locked(registry / "admission.lock") if registry is not None else nullcontext()), locked(root / ".lock"):
        if (root / "ledger.jsonl").exists():
            existing = load_snapshot(root)
            header = existing.header
            if existing.plan != plan or any(header[k] != v for k, v in (
                ("owner", owner), ("session_id", session), ("checkout", checkout),
            )):
                raise ValueError("run root already contains a different run")
            current_registry = header.get("registry_root")
            if current_registry != (str(registry) if registry is not None else None):
                if current_registry is not None or header["reservations"]:
                    raise ValueError("cannot change the registry of an existing shared run or held attempt")
                header.update(registry_root=str(registry), seq=header["seq"] + 1, updated_at=time.time())
                store_ledger(root, header, existing.items)
            if registry is not None:
                register(root, header, registry)
            return receipt(root, header)
        (root / "plans").mkdir(exist_ok=True)
        (root / "items").mkdir(exist_ok=True)
        header = {
            "schema_version": 2, "run_id": run_id, "session_id": session,
            "project_id": project_id, "checkout": checkout, "owner": owner, "owner_epoch": 1,
            "plan_revision": store_plan(root, plan), "seq": 0, "updated_at": time.time(),
            "lifecycle": "active", "observed_at": None, "reservations": {}, "gates": {},
        }
        if registry is not None:
            header["registry_root"] = str(registry)
        store_ledger(root, header, {node["id"]: new_item(node["id"]) for node in plan["nodes"]})
        if registry is not None:
            register(root, header, registry)
    return receipt(root, header)


def receipt(root: Path, header: dict) -> dict:
    return {
        "run_root": str(root), "run_id": header["run_id"], "session_id": header["session_id"],
        "seq": header["seq"], "owner_epoch": header["owner_epoch"], "lifecycle": header["lifecycle"],
    }


def registered(root: Path, header: dict, registry: Path) -> Path | None:
    found = [p for group in ("open", "history")
             if (p := run_registry.ref_path(registry, header["run_id"], group)).exists()]
    if len(found) > 1:
        raise ValueError("run has more than one registry reference")
    if not found:
        return None
    ref = run_registry.read_ref(found[0])
    run_registry.match(ref, header, registry)
    if ref["run_root"] != str(root):
        raise ValueError("registry run root disagrees with ledger location")
    if found[0].parent.name == "history" and header["reservations"]:
        raise ValueError("historical reference has live reservations")
    return found[0]


def register(root: Path, header: dict, registry: Path) -> None:
    if registered(root, header, registry) is None:
        if header["reservations"]:
            raise ValueError("missing reference for a run with reservations")
        path = run_registry.ref_path(registry, header["run_id"], "open")
        atomic_write(path, json_bytes(run_registry.make_ref(root, header)))


def move_ref(path: Path, group: str) -> Path:
    if path.parent.name == group:
        return path
    target = path.parent.parent / group / path.name
    os.replace(path, target)
    sync_dir(target.parent)
    sync_dir(path.parent)
    return target


def shared_capacity(registry: Path, header: dict) -> tuple[int, list[dict]]:
    total, per_session = run_registry.limits(registry, header["session_id"])
    reservations = []
    other_total = other_session = 0
    for path in run_registry.paths(registry, ("open",)):
        if path.stem == header["run_id"]:
            continue
        ref = run_registry.read_ref(path)
        other = load_header(Path(ref["run_root"]))
        run_registry.match(ref, other, registry)
        slots = sum(entry["slot"] for entry in other["reservations"].values())
        other_total += slots
        if other["session_id"] == header["session_id"]:
            other_session += slots
        reservations.extend({**entry, "holder": ref["run_id"]} for entry in other["reservations"].values())
    return min(total - other_total, per_session - other_session), reservations


def artifact_ref(item_id: str, attempt: int) -> str:
    return f"items/attempt-{attempt}/{digest(item_id.encode('utf-8'))}.json"


def read_artifact(root: Path, ref: str) -> bytes:
    _, attempt, filename = Path(ref).parts
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    items = os.open(root / "items", flags)
    try:
        directory = os.open(attempt, flags, dir_fd=items)
        try:
            fd = os.open(filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            with os.fdopen(fd, "rb") as fp:
                if not stat.S_ISREG(os.fstat(fp.fileno()).st_mode):
                    raise ValueError("item result must be a regular file")
                return fp.read()
        finally:
            os.close(directory)
    finally:
        os.close(items)


def valid_output(root: Path, row: dict) -> bool:
    if row["status"] != "done" or not row.get("output_ref") or not row.get("output_hash"):
        return False
    try:
        ref = artifact_ref(row["item_id"], row["attempt"])
        return row["output_ref"] == ref and digest(read_artifact(root, ref)) == row["output_hash"]
    except (OSError, ValueError):
        return False


def dependencies(node: dict) -> list[str]:
    return [ref["id"] for ref in node["requires"]]


def graph_order(plan: dict) -> tuple[list[str], dict]:
    remaining = {node["id"]: len(node["requires"]) for node in plan["nodes"]}
    successors = {key: [] for key in remaining}
    for node in plan["nodes"]:
        for upstream in dependencies(node):
            successors[upstream].append(node["id"])
    order = [key for key, count in remaining.items() if count == 0]
    for key in order:
        for successor in successors[key]:
            remaining[successor] -= 1
            if remaining[successor] == 0:
                order.append(successor)
    if len(order) != len(remaining):
        raise ValueError("ledger plan contains a cycle")
    return order, successors


def claim_for(path: Path, write: bool) -> dict:
    try:
        stat = path.stat()
        inode = [stat.st_dev, stat.st_ino]
    except FileNotFoundError:
        inode = None
    return {"path": str(path), "write": write, "inode": inode}


def path_claims(node: dict, header: dict, write_locks=()) -> list[dict]:
    checkout = Path(header["checkout"])
    claims = [
        claim_for(Path(header["project_id"]) if value == "@git" else inside(checkout, checkout / value), write)
        for key, write in (("reads", False), ("writes", True))
        for value in node[key]
    ]
    return claims + [lock for lock in write_locks if lock not in claims and
                     any(claim["write"] and conflicts(lock, claim) for claim in claims)]


def declared_write_locks(plan: dict, header: dict) -> list[dict]:
    return path_claims({
        "reads": [], "writes": [rule["resource"] for rule in plan["constraints"] if rule["type"] == "write_lock"],
    }, header)


def conflicts(a: dict, b: dict) -> bool:
    if not a["write"] and not b["write"]:
        return False
    if a.get("inode") and a["inode"] == b.get("inode"):
        return True
    first, second = a["path"], b["path"]
    if sys.platform == "darwin":
        first, second = first.casefold(), second.casefold()
    common = os.path.commonpath((first, second))
    return common == first or common == second


def inputs(root: Path, rows: dict, node: dict, checked: dict) -> list[dict] | None:
    refs = []
    for key in dependencies(node):
        row = rows[key]
        if key not in checked:
            checked[key] = valid_output(root, row)
        if not checked[key]:
            return None
        refs.append({"id": key, "path": row["output_ref"], "hash": row["output_hash"]})
    return refs


def gate_signature(node: dict, refs: list[dict]) -> str:
    return digest(json_bytes([node, refs]))


def gate_key(kind: str, before: str) -> str:
    return f"{kind}:{before}"


def gated(plan: dict) -> dict:
    result = {}
    for gate in plan["gates"]:
        result.setdefault(gate["before"], []).append(gate["type"])
    return result


def gate_value(header: dict, node: dict, refs: list[dict], kind: str):
    record = header["gates"].get(gate_key(kind, node["id"]), {})
    if record.get("signature") == gate_signature(node, refs):
        return record.get("verdict")
    return None


def revise(root: Path, snap: Snapshot, event: dict) -> bool:
    header, old_plan, rows = snap
    if event.get("expected_revision") != header["plan_revision"]:
        raise ValueError("stale plan revision")
    _, old_successors = graph_order(old_plan)
    if event["type"] == "retry":
        ids = event.get("items")
        if not isinstance(ids, list) or not ids:
            raise ValueError("retry needs a non-empty item list")
        changed = {identifier(key, "retry item ID") for key in ids}
        if any(key not in old_successors or rows[key]["attempt"] >= 3 for key in changed):
            raise ValueError("unknown item or retry limit reached")
        next_plan, new_successors = old_plan, old_successors
    else:
        next_plan = normalize_plan(event.get("plan"))
        if next_plan == old_plan:
            return False
        _, new_successors = graph_order(next_plan)
        before = {node["id"]: node for node in old_plan["nodes"]}
        after = {node["id"]: node for node in next_plan["nodes"]}
        changed = {key for key in before.keys() | after.keys() if before.get(key) != after.get(key)}
        old_gates, new_gates = gated(old_plan), gated(next_plan)
        changed.update(key for key in old_gates.keys() | new_gates.keys() if old_gates.get(key) != new_gates.get(key))

    affected = set(changed)
    queue = list(changed)
    for key in queue:
        for child in set(old_successors.get(key, ())) | set(new_successors.get(key, ())):
            if child not in affected:
                affected.add(child)
                queue.append(child)
    if any(key in affected for reservation in header["reservations"].values() for key in reservation["items"]):
        raise ValueError("affected attempt still owns a reservation")
    for key in affected:
        attempt = rows[key]["attempt"] if key in rows else 0
        rows[key] = new_item(key, attempt)
        if attempt >= 3:
            rows[key].update(status="failed", error="dispatch limit reached")
        for kind in ("verify", "approval"):
            header["gates"].pop(gate_key(kind, key), None)
    if next_plan is not old_plan:
        header["plan_revision"] = store_plan(root, next_plan)
        old_plan.clear()
        old_plan.update(next_plan)
    if header["lifecycle"] in ("completed", "failed"):
        header["lifecycle"] = "active"
    return True


def awaiting_reconciliation(reservation: dict) -> bool:
    return reservation["state"] == "uncertain" or (
        reservation["state"] == "finished" and reservation.get("error") is not None
    )


def reconcile(root: Path, snap: Snapshot, nodes: dict, event: dict) -> bool:
    header, _, rows = snap
    rid = identifier(event.get("reservation_id"), "reservation ID")
    reservation = header["reservations"].get(rid)
    if reservation is None:
        return False
    identifier(event.get("evidence"), "host observation")
    if reservation["state"] != "prepared" and not awaiting_reconciliation(reservation):
        raise ValueError("reservation is not awaiting reconciliation")
    outcome = event.get("outcome")
    child = event.get("agent_id")
    if reservation["agent_id"] is not None and child != reservation["agent_id"]:
        raise ValueError("host observation does not match the agent")
    if reservation["state"] == "finished":
        if outcome != "stopped":
            raise ValueError("finished attempt needs a stopped observation")
        changed = False
        if event.get("closed") is True and reservation["slot"]:
            reservation["slot"] = False
            changed = True
        if event.get("effects_verified") is True and reservation["claims"]:
            reservation["claims"] = []
            changed = True
        if not (reservation["slot"] or reservation["claims"]):
            del header["reservations"][rid]
        return changed
    if outcome == "not_started":
        if reservation["agent_id"] is not None or child is not None or reservation.get("operation_id") is not None:
            raise ValueError("an accepted host action needs a stopped observation")
        reservation["state"] = "prepared"
        return fold_event(root, snap, nodes, {
            "type": "refused", "reservation_id": rid, "error": event["evidence"], "capacity": True,
        })
    if outcome not in ("stopped", "running"):
        raise ValueError("unknown reconciliation outcome")
    if child is not None:
        child = identifier(child, "agent ID")
    if outcome == "running" and (not reservation["slot"] or not child):
        raise ValueError("running observation needs a child ID")
    if outcome == "stopped" and reservation["slot"] and child is None and event.get("closed") is not True:
        raise ValueError("unidentified stopped child also requires verified slot release")
    reservation.update(agent_id=child, error=None, state="attached" if reservation["slot"] else "prepared")
    if outcome == "stopped":
        fold_event(root, snap, nodes, {**event, "type": "complete"})
        if event.get("closed") is True and rid in header["reservations"]:
            reservation["slot"] = False
            if not reservation["claims"]:
                del header["reservations"][rid]
    return True


def control(root: Path, snap: Snapshot, nodes: dict, event: dict) -> bool:
    if not isinstance(event, dict):
        raise ValueError("event must be an object")
    header = snap.header
    kind = event.get("type")
    if kind in ("retry", "amend"):
        return revise(root, snap, event)
    if kind == "reconcile":
        return reconcile(root, snap, nodes, event)
    if kind == "worktree_operation":
        reservation = header["reservations"].get(identifier(event.get("reservation_id"), "reservation ID"))
        if reservation is None or reservation["executor"] != "inline" or reservation["state"] != "prepared":
            raise ValueError("worktree operation needs a prepared inline reservation")
        if not any(claim["write"] and claim["path"] == header["project_id"] for claim in reservation["claims"]):
            raise ValueError("worktree operation needs a shared Git write claim")
        operation = identifier(event.get("operation_id"), "worktree operation ID")
        previous = reservation.get("operation_id")
        if previous is not None and previous != operation:
            raise ValueError("reservation already has a different worktree operation")
        reservation["operation_id"] = operation
        return previous != operation
    if kind == "takeover":
        owner = identifier(event.get("new_owner"), "new owner")
        identifier(event.get("evidence"), "evidence previous owner stopped")
        if owner == header["owner"]:
            raise ValueError("takeover requires a different owner")
        header.update(owner=owner, owner_epoch=header["owner_epoch"] + 1, observed_at=None)
        if header["lifecycle"] == "active":
            header["lifecycle"] = "paused"
        for reservation in header["reservations"].values():
            if reservation["state"] != "finished":
                reservation.update(state="uncertain", error="previous owner stopped")
        return True
    if kind == "pause" and header["lifecycle"] == "active":
        header["lifecycle"] = "paused"
        return True
    if kind == "resume" and header["lifecycle"] == "paused":
        header["lifecycle"] = "active"
        return True
    if kind in ("pause", "resume"):
        return False
    return fold_event(root, snap, nodes, event)


def fold_event(root: Path, snap: Snapshot, nodes: dict, event: dict) -> bool:
    if not isinstance(event, dict):
        raise ValueError("event must be an object")
    event_type = event.get("type")
    header, plan, rows = snap
    if event_type == "gate":
        key = identifier(event.get("before"), "gate target")
        kind, verdict = event.get("kind"), event.get("verdict")
        if key not in nodes or kind not in gated(plan).get(key, ()) or verdict not in ("pass", "fail"):
            raise ValueError("unknown gate or verdict")
        if rows[key]["status"] not in ("pending", "blocked"):
            raise ValueError("gate target has already been dispatched")
        evidence = identifier(event.get("evidence"), "gate evidence")
        refs = inputs(root, rows, nodes[key], {})
        if refs is None:
            raise ValueError("gate inputs are not current")
        if kind == "approval" and "verify" in gated(plan)[key] and gate_value(header, nodes[key], refs, "verify") != "pass":
            raise ValueError("verification must pass before approval")
        gate_id = gate_key(kind, key)
        record = {"signature": gate_signature(nodes[key], refs), "verdict": verdict, "evidence": evidence}
        if header["gates"].get(gate_id) == record:
            return False
        header["gates"][gate_id] = record
        return True
    if event_type not in ("spawned", "running", "complete", "closed", "effects_verified", "refused", "uncertain"):
        raise ValueError(f"unknown event type: {event_type!r}")
    rid = identifier(event.get("reservation_id"), "reservation ID")
    reservation = header["reservations"].get(rid)
    if reservation is None:
        return False
    state = reservation["state"]
    child = reservation["agent_id"]
    if event_type == "spawned":
        if not reservation["slot"] or state not in ("prepared", "attached"):
            raise ValueError("spawn response does not describe a pending child")
        agent_id = identifier(event.get("agent_id"), "agent ID")
        if child == agent_id:
            return False
        if child is not None:
            raise ValueError("reservation already belongs to another agent")
        reservation.update(agent_id=agent_id, state="attached")
    elif event_type == "running":
        if state != "attached" or not child or child != event.get("agent_id"):
            raise ValueError("running observation does not match the attached child")
    elif event_type == "refused":
        if state != "prepared" or child is not None or reservation.get("operation_id") is not None:
            raise ValueError("cannot release an accepted or uncertain spawn as refused")
        error = identifier(event.get("error"), "refusal reason")
        for key in reservation["items"]:
            row = rows[key]
            if event.get("capacity") is True and row["attempt"] < 3:
                row.update(status="pending", error=None)
            else:
                row.update(status="failed", error=error)
        del header["reservations"][rid]
    elif event_type == "uncertain":
        reason = identifier(event.get("error"), "uncertainty reason")
        if awaiting_reconciliation(reservation) and reservation.get("error") == reason:
            return False
        reservation.update(state="finished" if state == "finished" else "uncertain", error=reason)
    elif event_type == "complete":
        if state == "finished":
            return False
        if (reservation["slot"] and (state != "attached" or child != event.get("agent_id"))) or state == "uncertain":
            raise ValueError("completion does not match an observed current attempt")
        if reservation.get("operation_id") is not None and event.get("operation_id") != reservation["operation_id"]:
            raise ValueError("worktree completion does not match the recorded operation")
        checked = {}
        for key in reservation["items"]:
            row = rows[key]
            error = event.get("error")
            if inputs(root, rows, nodes[key], checked) != row["input_refs"]:
                error = "dispatched inputs are no longer current"
            settle(root, row, error)
        reservation.update(state="finished", error=None)
        if event.get("effects_verified") is True or not any(claim["write"] for claim in reservation["claims"]):
            reservation["claims"] = []
    elif event_type == "closed":
        if not child or child != event.get("agent_id") or state != "finished":
            raise ValueError("close requires the matching completed child")
        if not reservation["slot"]:
            return False
        reservation["slot"] = False
    elif event_type == "effects_verified":
        if state != "finished":
            raise ValueError("cannot release path claims until the attempt settles")
        if not reservation["claims"]:
            return False
        reservation["claims"] = []
    if rid in header["reservations"] and reservation["state"] == "finished" and not (reservation["slot"] or reservation["claims"]):
        del header["reservations"][rid]
    return True


def settle(root: Path, row: dict, error) -> None:
    if error is not None:
        row.update(status="failed", error=identifier(error, "worker error"))
        return
    ref = artifact_ref(row["item_id"], row["attempt"])
    try:
        raw = read_artifact(root, ref)
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("item result must be an object")
        problems = validate_results([row["item_id"]], [data], report=False)
        if problems:
            raise ValueError("; ".join(problems))
    except (OSError, ValueError) as exc:
        row.update(status="failed", output_ref=None, output_hash=None, error=str(exc))
        return
    row.update(
        status={"ok": "done", "failed": "failed", "blocked": "blocked"}[data["status"]],
        output_ref=ref, output_hash=digest(raw), evidence_refs=[e["source"] for e in data["evidence"]],
        error="; ".join(data["errors"]) or None,
    )


def frontier(root: Path, snap: Snapshot, nodes: dict) -> tuple[list, dict, bool]:
    header, plan, rows = snap
    order, successors = graph_order(plan)
    gates = gated(plan)
    rank = {}
    for key in reversed(order):
        rank[key] = 1 + max((rank[successor] for successor in successors[key] if rows[successor]["status"] == "pending"), default=0)
    checked, ready, waiting = {}, [], {}
    changed = False
    for key in order:
        row, node = rows[key], nodes[key]
        if row["status"] != "pending":
            continue
        failed = next((dep for dep in dependencies(node) if rows[dep]["status"] in ("failed", "blocked")), None)
        refs = None if failed is not None else inputs(root, rows, node, checked)
        decisions = [gate_value(header, node, refs, kind) for kind in gates.get(key, ())] if refs is not None else []
        if failed is not None or "fail" in decisions:
            row.update(status="blocked", error=f"required input {failed} failed" if failed else "gate failed")
            changed = True
        elif refs is not None and all(decision == "pass" for decision in decisions):
            if row.get("ready_seq") is None:
                row["ready_seq"] = header["seq"] + 1
                changed = True
            ready.append((node, refs))
        else:
            if row.get("ready_seq") is not None:
                row["ready_seq"] = None
                changed = True
            missing = [dep for dep in dependencies(node) if not checked.get(dep)]
            waiting[key] = "inputs: " + ", ".join(missing) if refs is None else "gate: " + ", ".join(
                kind for kind, decision in zip(gates[key], decisions) if decision != "pass"
            )
    ready.sort(key=lambda candidate: (
        -rank[candidate[0]["id"]], rows[candidate[0]["id"]]["ready_seq"], candidate[0]["id"],
    ))
    return ready, waiting, changed


def allocate(root: Path, snap: Snapshot, ready: list, limit: int, other=()) -> tuple[list, dict]:
    header, plan, rows = snap
    reservations = header["reservations"]
    occupied = list(reservations.values())
    paths = [(claim, "/".join(filter(None, (res.get("holder"), res["items"][0]))))
             for res in (*occupied, *other) for claim in res["claims"]]
    slots = sum(res["slot"] for res in occupied)
    inlines = any(res["executor"] == "inline" for res in occupied)
    limits = {rule["resource"]: rule["limit"] for rule in plan["constraints"] if rule["type"] == "concurrency"}
    write_locks = declared_write_locks(plan, header)
    usage = Counter(name for res in occupied for name in res["resources"])
    consumers = {key: set() for key in rows}
    for successor in plan["nodes"]:
        for producer in dependencies(successor):
            consumers[producer].add(successor["id"])
    blocked, dispatches, taken, directories = {}, [], set(), set()
    for index, (node, refs) in enumerate(ready):
        key = node["id"]
        if key in taken:
            continue
        slot = node["executor"] == "subagent"
        if (slot and slots >= limit) or (not slot and inlines):
            blocked[key] = "subagent slots" if slot else "inline slot"
            continue
        resources = node["resources"]
        if any(usage[name] >= limits[name] for name in resources if name in limits):
            blocked[key] = "resource limit"
            continue
        claims = path_claims(node, header, write_locks)
        holder = next((owner for claim in claims for held, owner in paths if conflicts(claim, held)), None)
        if holder is not None:
            blocked[key] = f"path held by {holder}"
            continue
        group = [(node, refs)]
        if slot and node.get("batch"):
            same_fields = ("batch", "tier", "executor", "requires", "reads", "writes", "resources")
            for other_node, other_refs in ready[index + 1:]:
                if len(group) == 4:
                    break
                if (other_node["id"] not in taken and consumers[other_node["id"]] == consumers[key]
                        and all(other_node.get(k) == node.get(k) for k in same_fields)):
                    group.append((other_node, other_refs))
        rid = str(uuid.uuid4())
        ids = [member["id"] for member, _ in group]
        taken.update(ids)
        reservations[rid] = {
            "items": ids, "state": "prepared", "agent_id": None, "executor": node["executor"],
            "slot": slot, "claims": claims, "resources": resources, "error": None,
        }
        paths.extend((claim, key) for claim in claims)
        slots += slot
        inlines |= not slot
        usage.update(resources)
        bundle = []
        for member, member_refs in group:
            item_id = member["id"]
            row = rows[item_id]
            row.update(new_item(item_id, row["attempt"] + 1))
            row.update(status="running", input_refs=member_refs)
            ref = artifact_ref(item_id, row["attempt"])
            directory = (root / ref).parent
            if directory not in directories:
                if directory.resolve() != directory:
                    raise ValueError("item directory must stay in the run root")
                directory.mkdir(parents=True, exist_ok=True)
                directories.add(directory)
            bundle.append({
                "item_id": item_id, "attempt": row["attempt"], "artifact_ref": str(root / ref),
                "input_refs": member_refs, "description": member.get("description", ""),
            })
        dispatches.append({
            "reservation_id": rid, "executor": node["executor"], "tier": node["tier"],
            "workdir": header["checkout"], "items": bundle,
        })
    return dispatches, blocked


def step(root: Path, request: dict) -> dict:
    root = root.resolve(strict=True)
    if not isinstance(request, dict) or not isinstance(request.get("events", []), list):
        raise ValueError("step requires an object with an events array")
    limit = min(8, number(request.get("limit", 2), "limit", 1))
    reserve = request.get("reserve", True)
    if type(reserve) is not bool:
        raise ValueError("reserve must be a boolean")
    bound = load_header(root).get("registry_root")
    registry = Path(bound) if bound is not None else None
    with (locked(registry / "admission.lock") if registry is not None else nullcontext()), locked(root / ".lock"):
        snap = load_snapshot(root)
        header, plan, rows = snap
        if header.get("registry_root") != bound:
            raise ValueError("registry binding changed; read the current run")
        ref = registered(root, header, registry) if registry is not None else None
        if registry is not None and ref is None:
            raise ValueError("missing run registry reference")
        if (
            request.get("run_id") != header["run_id"] or request.get("owner") != header["owner"]
            or number(request.get("owner_epoch"), "owner epoch", 1) != header["owner_epoch"]
            or number(request.get("expected_seq"), "expected sequence") != header["seq"]
        ):
            raise ValueError("stale run, owner epoch or sequence")
        nodes = {node["id"]: node for node in plan["nodes"]}
        changed = False
        capacity_refused = False
        events = request.get("events", [])
        if any(isinstance(event, dict) and event.get("type") == "takeover" for event in events) and len(events) != 1:
            raise ValueError("takeover must be the only event in its step")
        for event in events:
            event_changed = control(root, snap, nodes, event)
            changed |= event_changed
            capacity_refused |= event_changed and event["type"] == "refused" and event.get("capacity") is True
            if event["type"] == "amend":
                nodes = {node["id"]: node for node in plan["nodes"]}
        ready, waiting, propagated = frontier(root, snap, nodes)
        dispatches, blocked = [], {}
        if capacity_refused:
            blocked = {node["id"]: "host capacity refusal" for node, _ in ready}
        elif reserve and header["lifecycle"] == "active":
            other = []
            if registry is not None:
                try:
                    capacity, other = shared_capacity(registry, header)
                except (OSError, ValueError) as exc:
                    blocked = {node["id"]: f"shared registry unresolved: {exc}" for node, _ in ready}
                else:
                    ref = move_ref(ref, "open")
                    limit = min(limit, capacity)
            if not blocked:
                dispatches, blocked = allocate(root, snap, ready, limit, other)
                if registry is not None and limit <= sum(res["slot"] for res in header["reservations"].values()):
                    blocked = {key: "shared or run slots" if why == "subagent slots" else why for key, why in blocked.items()}
        changed |= propagated or bool(dispatches)
        active = header["reservations"]
        active_rows = [rows[key] for key in nodes]
        if header["lifecycle"] in ("active", "paused") and not active and all(
            row["status"] in ("done", "failed", "blocked") for row in active_rows
        ):
            header["lifecycle"] = "completed" if all(valid_output(root, row) for row in active_rows) else "failed"
            changed = True
        if changed:
            header["seq"] += 1
            header["updated_at"] = time.time()
            if header["lifecycle"] == "active" and (request.get("events") or dispatches):
                header["observed_at"] = header["updated_at"]
            store_ledger(root, header, rows)
        if ref is not None and header["lifecycle"] != "active" and not active:
            move_ref(ref, "history")
    return {
        **receipt(root, header), "dispatch": dispatches, "waiting": {**waiting, **blocked},
        "wait_ids": [entry["agent_id"] for entry in active.values() if entry["state"] == "attached"],
        "close": {rid: entry["agent_id"] for rid, entry in active.items()
                  if entry["state"] == "finished" and entry["slot"] and not awaiting_reconciliation(entry)},
        "reconcile": {rid: entry["error"] for rid, entry in active.items() if awaiting_reconciliation(entry)},
        "operations": {rid: entry["operation_id"] for rid, entry in active.items() if entry.get("operation_id")},
    }


def step_with_wait(root: Path, request: dict, seconds: int) -> dict:
    if seconds == 0:
        return step(root, request)
    deadline = time.monotonic() + seconds
    result = step(root, request)
    while (result["lifecycle"] == "active" and not (result["dispatch"] or result["wait_ids"] or result["close"])
           and any(reason == "shared or run slots" or reason.startswith("path held by ") for reason in result["waiting"].values())
           and time.monotonic() < deadline):
        time.sleep(min(0.25, max(0, deadline - time.monotonic())))
        result = step(root, {**request, "expected_seq": result["seq"], "events": []})
    return result


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    init = commands.add_parser("init")
    init.add_argument("plan", type=Path)
    init.add_argument("--run-root", type=Path)
    init.add_argument("--project-root", type=Path, default=Path.cwd())
    init.add_argument("--owner", required=True)
    init.add_argument("--session-id", required=True)
    init.add_argument("--item-ids", type=Path, help="v1 node ID to explicit item IDs JSON")
    shared = init.add_mutually_exclusive_group()
    shared.add_argument("--shared", action="store_true", help="register under the user home")
    shared.add_argument("--registry-root", type=Path, help="use this shared registry")
    advance = commands.add_parser("step")
    advance.add_argument("run_root", type=Path)
    advance.add_argument("request", nargs="?", default="-")
    advance.add_argument("--wait", type=int, default=0, choices=range(0, 31), metavar="SECONDS")
    export = commands.add_parser("export-ledger")
    export.add_argument("run_root", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.action == "init":
            plan = normalize_plan(read_json(args.plan), read_json(args.item_ids) if args.item_ids else None)
            registry = run_registry.default_root() if args.shared else args.registry_root
            out = initialize(plan, args.run_root, args.project_root, args.session_id, args.owner, registry)
        elif args.action == "step":
            request = json.load(sys.stdin) if args.request == "-" else read_json(Path(args.request))
            out = step_with_wait(args.run_root, request, args.wait)
        else:
            root = args.run_root.resolve()
            snap = load_snapshot(root)
            for node in snap.plan["nodes"]:
                row = snap.items[node["id"]]
                if row["status"] == "done" and not valid_output(root, row):
                    row = {**row, "status": "failed", "output_ref": None, "evidence_refs": [],
                           "error": "current result missing or digest mismatch"}
                fields = ("item_id", "status", "attempt", "output_ref", "evidence_refs", "error")
                print(json.dumps({**{field: row[field] for field in fields},
                                  "input_refs": [ref["path"] for ref in row["input_refs"]]}))
            return 0
        print(json.dumps(out, ensure_ascii=False))
        return 0
    except (OSError, ValueError, ImportError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
