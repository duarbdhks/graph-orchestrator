"""Shared graph plan and worker item validation."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from typing import Any


NODE_EXECUTORS = {"inline", "subagent"}
NODE_TIERS = {"fast", "standard", "strongest"}
NODE_RISKS = {"low", "medium", "high"}
CONSTRAINT_TYPES = {"concurrency", "write_lock"}
GATE_TYPES = {"verify", "approval"}
STATUSES = {"ok", "failed", "blocked"}
CONFIDENCES = {"high", "medium", "low"}
REQUIRED = ("item_id", "status", "findings", "evidence", "confidence", "errors")


def node_id_from_ref(ref: Any) -> str | None:
    if not isinstance(ref, str) or not ref.strip():
        return None
    node, dot, suffix = ref.partition(".")
    if ref != ref.strip() or not node or (dot and suffix != "output"):
        return None
    return node


def _validate_constraints(constraints: Any, errors: list[str]) -> None:
    if not isinstance(constraints, list):
        errors.append("constraints must be an array")
    else:
        for i, c in enumerate(constraints):
            if not isinstance(c, dict):
                errors.append(f"constraints[{i}] must be an object")
                continue
            if not isinstance(c.get("type"), str) or c["type"] not in CONSTRAINT_TYPES:
                errors.append(f"constraints[{i}].type must be concurrency|write_lock")
            if not isinstance(c.get("resource"), str) or not c["resource"].strip():
                errors.append(f"constraints[{i}] missing resource")
            limit = c.get("limit")
            if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
                errors.append(f"constraints[{i}].limit must be a positive integer")
            elif c.get("type") == "write_lock" and limit != 1:
                errors.append(f"constraints[{i}]: write_lock limit must be 1")


def _validate_gates(gates: Any, ids: set[str], errors: list[str]) -> None:
    if not isinstance(gates, list):
        errors.append("gates must be an array")
    else:
        for i, g in enumerate(gates):
            if not isinstance(g, dict):
                errors.append(f"gates[{i}] must be an object")
                continue
            if not isinstance(g.get("type"), str) or g["type"] not in GATE_TYPES:
                errors.append(f"gates[{i}].type must be verify|approval")
            before = g.get("before")
            if not isinstance(before, str) or before not in ids:
                errors.append(f"gates[{i}].before unknown node: {before!r}")


def has_cycle(ids: set[str], edges: list[tuple[str, str]]) -> list[str]:
    """Find a directed cycle iteratively, even for graphs >1000 nodes."""
    graph: dict[str, list[str]] = defaultdict(list)
    for src, dst in edges:
        graph[src].append(dst)

    state = {node: 0 for node in ids}  # unseen, visiting, visited
    for root in sorted(ids):
        if state[root]:
            continue
        state[root] = 1
        stack = [(root, iter(graph[root]))]
        positions = {root: 0}
        while stack:
            current, neighbors = stack[-1]
            try:
                neighbor = next(neighbors)
            except StopIteration:
                state[current] = 2
                del positions[current]
                stack.pop()
                continue
            if neighbor not in state:
                continue
            if state[neighbor] == 1:
                path = [node for node, _ in stack]
                return [" -> ".join(path[positions[neighbor]:] + [neighbor])]
            if state[neighbor] == 0:
                state[neighbor] = 1
                positions[neighbor] = len(stack)
                stack.append((neighbor, iter(graph[neighbor])))
    return []


def _dependency_errors(
    requires: Iterable[tuple[str, str]], edges: Iterable[tuple[str, str]],
) -> list[str]:
    declared_requires, declared_edges = set(requires), set(edges)
    return [
        f"dependency {src} -> {dst} missing from edges"
        for src, dst in sorted(declared_requires - declared_edges)
    ] + [
        f"dependency {src} -> {dst} missing from requires of node {dst}"
        for src, dst in sorted(declared_edges - declared_requires)
    ]


def _validate_v1(plan: dict[str, Any], *, strict_dependencies: bool = False) -> list[str]:
    errors: list[str] = []
    nodes = plan.get("nodes")
    if not isinstance(nodes, list) or not nodes:
        errors.append("nodes must be a non-empty array")
        return errors

    ids: list[str] = []
    id_set: set[str] = set()
    for i, node in enumerate(nodes):
        if not isinstance(node, dict):
            errors.append(f"nodes[{i}] must be an object")
            continue
        nid = node.get("id")
        if not isinstance(nid, str) or not nid.strip():
            errors.append(f"nodes[{i}] missing string id")
            continue
        if "." in nid or nid != nid.strip():
            errors.append(f"node {nid}: node id must not contain a dot")
            continue
        if nid in id_set:
            errors.append(f"duplicate node id: {nid}")
            continue
        ids.append(nid)
        id_set.add(nid)

        executor = node.get("executor")
        if executor is not None and (not isinstance(executor, str) or executor not in NODE_EXECUTORS):
            errors.append(f"node {nid}: executor must be inline|subagent, got {executor!r}")
        tier = node.get("tier")
        if tier is not None and (not isinstance(tier, str) or tier not in NODE_TIERS):
            errors.append(f"node {nid}: tier must be fast|standard|strongest, got {tier!r}")
        risk = node.get("risk")
        if risk is not None and (not isinstance(risk, str) or risk not in NODE_RISKS):
            errors.append(f"node {nid}: risk must be low|medium|high, got {risk!r}")

        cardinality = node.get("cardinality")
        if cardinality is not None and (
            not isinstance(cardinality, int) or isinstance(cardinality, bool) or cardinality < 1
        ):
            errors.append(f"node {nid}: cardinality must be a positive integer")

        requires = node.get("requires", [])
        if not isinstance(requires, list):
            errors.append(f"node {nid}: requires must be an array")
        else:
            for ref in requires:
                if node_id_from_ref(ref) is None:
                    errors.append(f"node {nid}: invalid requires entry {ref!r}")

    # second pass for requires now that all ids are known
    requires_pairs: list[tuple[str, str]] = []
    for node in nodes:
        if not isinstance(node, dict):
            continue
        nid = node.get("id")
        if not isinstance(nid, str) or nid not in id_set:
            continue
        requires = node.get("requires", [])
        if not isinstance(requires, list):
            continue
        for ref in requires:
            dep = node_id_from_ref(ref)
            if dep is None:
                continue
            if dep in id_set:
                requires_pairs.append((dep, nid))
            else:
                errors.append(f"node {nid}: requires unknown node {dep}")

    edge_pairs: list[tuple[str, str]] = []
    edges = plan.get("edges", [])
    if edges is None and not strict_dependencies:
        edges = []
    if not isinstance(edges, list):
        errors.append("edges must be an array")
    else:
        for i, edge in enumerate(edges):
            if not isinstance(edge, dict):
                errors.append(f"edges[{i}] must be an object")
                continue
            src, dst = edge.get("from"), edge.get("to")
            if not isinstance(src, str) or src not in id_set:
                errors.append(f"edges[{i}].from unknown node: {src!r}")
            if not isinstance(dst, str) or dst not in id_set:
                errors.append(f"edges[{i}].to unknown node: {dst!r}")
            reason = edge.get("reason")
            if not isinstance(reason, str) or not reason.strip():
                errors.append(f"edges[{i}]: reason must be a non-empty string")
            if isinstance(src, str) and isinstance(dst, str) and src in id_set and dst in id_set:
                edge_pairs.append((src, dst))

    if strict_dependencies:
        errors.extend(_dependency_errors(requires_pairs, edge_pairs))
    edge_pairs.extend(requires_pairs)

    constraints = plan.get("constraints")
    gates = plan.get("gates")
    _validate_constraints([] if constraints is None else constraints, errors)
    _validate_gates([] if gates is None else gates, id_set, errors)

    phases = plan.get("phases", [])
    if phases is None:
        phases = []
    phase_positions: dict[str, int] = {}
    phase_numbers: set[int] = set()
    if not isinstance(phases, list):
        errors.append("phases must be an array")
    else:
        for i, phase in enumerate(phases):
            if not isinstance(phase, dict):
                errors.append(f"phases[{i}] must be an object")
                continue
            number = phase.get("phase")
            if not isinstance(number, int) or isinstance(number, bool) or number < 0:
                errors.append(f"phases[{i}].phase must be a non-negative integer")
            elif number in phase_numbers:
                errors.append(f"phases[{i}]: duplicate phase number {number}")
            else:
                phase_numbers.add(number)

            if phase.get("mode") not in ("inline", "parallel"):
                errors.append(f"phases[{i}].mode must be inline|parallel")
            batch_size = phase.get("batch_size")
            if batch_size is not None and (
                not isinstance(batch_size, int) or isinstance(batch_size, bool) or batch_size < 1
            ):
                errors.append(f"phases[{i}].batch_size must be a positive integer")

            raw_nodes = phase.get("nodes", [])
            if not isinstance(raw_nodes, list) or not all(isinstance(n, str) for n in raw_nodes):
                errors.append(f"phases[{i}].nodes must be an array of strings")
                continue
            for nid in raw_nodes:
                if nid not in id_set:
                    errors.append(f"phases[{i}] references unknown node: {nid}")
                elif nid in phase_positions:
                    errors.append(f"node {nid} appears in multiple phase entries")
                elif isinstance(number, int) and not isinstance(number, bool) and number >= 0:
                    phase_positions[nid] = number

        if phases:
            for nid in sorted(id_set - phase_positions.keys()):
                errors.append(f"node {nid} is missing from phases")
            for src, dst in sorted(set(edge_pairs)):
                if src in phase_positions and dst in phase_positions:
                    if phase_positions[src] >= phase_positions[dst]:
                        errors.append(
                            f"dependency {src} -> {dst} violates phase order "
                            f"({phase_positions[src]} >= {phase_positions[dst]})"
                        )

    cycles = has_cycle(id_set, edge_pairs)
    for cycle in cycles:
        errors.append(f"cycle detected: {cycle}")

    return errors


def _schema_version(data: Any) -> int:
    if not isinstance(data, dict):
        raise ValueError("plan must be a JSON object")
    version = data.get("schema_version", 1)
    if type(version) is not int or version not in (1, 2):
        raise ValueError("schema_version must be 1 or 2")
    return version


def _canonical_string(value: Any) -> bool:
    return isinstance(value, str) and bool(value) and value == value.strip() and value.isprintable()


def _normalize_v2(plan: dict[str, Any]) -> dict[str, Any]:
    raw_nodes = plan.get("nodes")
    if not isinstance(raw_nodes, list) or not raw_nodes:
        raise ValueError("nodes must be a non-empty array")
    nodes: dict[str, dict[str, Any]] = {}
    edges: list[tuple[str, str]] = []
    for i, node in enumerate(raw_nodes):
        if not isinstance(node, dict) or not _canonical_string(node.get("id")):
            raise ValueError(f"nodes[{i}] must have a non-blank, trimmed id")
        nid = node["id"]
        if nid in nodes:
            raise ValueError(f"duplicate node id: {nid}")
        if "cardinality" in node:
            raise ValueError(f"node {nid}: v2 needs concrete nodes instead of cardinality")

        executor = node.get("executor", "subagent")
        if not isinstance(executor, str) or executor not in NODE_EXECUTORS:
            raise ValueError(f"node {nid}: executor must be inline|subagent, got {executor!r}")
        tier = node.get("tier", "standard")
        if not isinstance(tier, str) or tier not in NODE_TIERS:
            raise ValueError(f"node {nid}: tier must be fast|standard|strongest, got {tier!r}")
        normalized: dict[str, Any] = {"id": nid, "executor": executor, "tier": tier}

        for field in ("reads", "writes", "resources"):
            values = node.get(field, [])
            if not isinstance(values, list) or not all(_canonical_string(value) for value in values):
                raise ValueError(f"node {nid}: {field} must be an array of non-blank, trimmed strings")
            if field == "resources" and len(set(values)) != len(values):
                raise ValueError(f"node {nid}: duplicate resources")
            normalized[field] = list(values)
        if "batch" in node:
            if not _canonical_string(node["batch"]):
                raise ValueError(f"node {nid}: batch must be a non-blank, trimmed string")
            normalized["batch"] = node["batch"]
        if "description" in node:
            if not isinstance(node["description"], str):
                raise ValueError(f"node {nid}: description must be a string")
            normalized["description"] = node["description"]

        raw_requires = node.get("requires", [])
        if not isinstance(raw_requires, list):
            raise ValueError(f"node {nid}: requires must be an array")
        requires: dict[str, dict[str, str]] = {}
        for ref in raw_requires:
            if not isinstance(ref, dict) or not _canonical_string(ref.get("id")):
                raise ValueError(f"node {nid}: requires entries must have a non-blank, trimmed id")
            dependency = ref["id"]
            if dependency in requires:
                raise ValueError(f"node {nid}: duplicate requires id {dependency}")
            entry = {"id": dependency}
            if "reason" in ref:
                reason = ref["reason"]
                if not isinstance(reason, str) or not reason.strip():
                    raise ValueError(f"node {nid}: requires reason must be a non-empty string")
                entry["reason"] = reason
            requires[dependency] = entry
            edges.append((dependency, nid))
        normalized["requires"] = list(requires.values())
        nodes[nid] = normalized

    for src, dst in edges:
        if src not in nodes:
            raise ValueError(f"node {dst}: requires unknown node {src}")
    cycles = has_cycle(set(nodes), edges)
    if cycles:
        raise ValueError(f"cycle detected: {cycles[0]}")

    raw_constraints = plan.get("constraints", [])
    raw_gates = plan.get("gates", [])
    errors: list[str] = []
    _validate_constraints(raw_constraints, errors)
    _validate_gates(raw_gates, set(nodes), errors)
    if errors:
        raise ValueError("\n".join(errors))

    constraints = {}
    for rule in raw_constraints:
        kind, resource = rule["type"], rule["resource"]
        if not _canonical_string(resource):
            raise ValueError(f"constraint resource must be a trimmed string: {resource!r}")
        if (kind, resource) in constraints:
            raise ValueError(f"duplicate constraint: {kind} on {resource}")
        constraints[kind, resource] = {"type": kind, "resource": resource, "limit": rule["limit"]}

    gates = {}
    for gate in raw_gates:
        kind, before = gate["type"], gate["before"]
        if kind == "approval" and nodes[before]["executor"] != "inline":
            raise ValueError(f"approval gate target {before} must be inline")
        if (kind, before) in gates:
            raise ValueError(f"duplicate gate: {kind} before {before}")
        gates[kind, before] = {"type": kind, "before": before}

    result = {
        "schema_version": 2,
        "nodes": list(nodes.values()),
        "gates": list(gates.values()),
        "constraints": list(constraints.values()),
    }
    if "goal" in plan:
        if not isinstance(plan["goal"], str) or not plan["goal"].strip():
            raise ValueError("goal must be non-blank text")
        result["goal"] = plan["goal"].strip()
    return result


def _import_v1(plan: dict[str, Any], item_ids: Any) -> dict[str, Any]:
    errors = _validate_v1(plan)
    if errors:
        raise ValueError("\n".join(errors))

    nodes = {node["id"]: node for node in plan["nodes"]}
    if item_ids is None:
        item_ids = {}
    if not isinstance(item_ids, dict):
        raise ValueError("item_ids must map v1 node ids to arrays of item ids")
    for group in item_ids:
        if group not in nodes:
            raise ValueError(f"item_ids specifies unknown v1 node {group!r}")

    concrete_ids: dict[str, list[str]] = {}
    requires_pairs: dict[tuple[str, str], None] = {}
    for group, node in nodes.items():
        cardinality = node.get("cardinality") or 1
        ids = item_ids.get(group, [group] if cardinality == 1 else None)
        if not isinstance(ids, list) or len(ids) != cardinality:
            raise ValueError(f"node {group}: expected {cardinality} explicit item_ids")
        concrete_ids[group] = ids
        for ref in node.get("requires", []):
            src = node_id_from_ref(ref)
            assert src is not None
            requires_pairs[src, group] = None

    edge_reasons: dict[tuple[str, str], str] = {}
    for edge in plan.get("edges") or []:
        edge_reasons.setdefault((edge["from"], edge["to"]), edge["reason"])
    if plan.get("edges") is not None and any("requires" in node for node in nodes.values()):
        errors = _dependency_errors(requires_pairs, edge_reasons)
        if errors:
            raise ValueError("\n".join(errors))

    dependencies: dict[str, list[dict[str, str]]] = defaultdict(list)
    for src, dst in requires_pairs or edge_reasons:
        reason = edge_reasons.get((src, dst))
        for item_id in concrete_ids[src]:
            entry = {"id": item_id}
            if reason is not None:
                entry["reason"] = reason
            dependencies[dst].append(entry)

    items = []
    for group, node in nodes.items():
        fields = {key: value for key, value in node.items() if key != "cardinality"}
        for field in ("executor", "tier"):
            if fields.get(field) is None:
                fields.pop(field, None)
        items.extend(
            {**fields, "id": item_id, "requires": dependencies[group]}
            for item_id in concrete_ids[group]
        )

    result = {
        "nodes": items,
        "gates": [
            {"type": gate["type"], "before": item_id}
            for gate in plan.get("gates") or []
            for item_id in concrete_ids[gate["before"]]
        ],
        "constraints": plan.get("constraints") or [],
    }
    if isinstance(plan.get("goal"), str) and plan["goal"].strip():
        result["goal"] = plan["goal"]
    return result


def normalize_plan(data: Any, item_ids: Any = None) -> dict[str, Any]:
    """Validate a plan and return a concrete v2 execution plan."""
    if _schema_version(data) == 1:
        return _normalize_v2(_import_v1(data, item_ids))
    if item_ids is not None:
        raise ValueError("item_ids is only supported for v1 plans")
    return _normalize_v2(data)


def validate_plan(plan: dict[str, Any], *, strict_dependencies: bool = False) -> list[str]:
    try:
        if _schema_version(plan) == 1:
            return _validate_v1(plan, strict_dependencies=strict_dependencies)
        _normalize_v2(plan)
    except ValueError as exc:
        return str(exc).splitlines()
    return []


def validate_results(
    expected: list[str], items: list[dict[str, Any]], *, require_ok: bool = False, report: bool = True,
) -> list[str]:
    errors: list[str] = []
    seen: dict[str, int] = {}
    received: list[str] = []

    for i, item in enumerate(items):
        loc = f"item[{i}]"
        if not isinstance(item, dict):
            errors.append(f"{loc} must be an object")
            continue
        for key in REQUIRED:
            if key not in item:
                errors.append(f"{loc} missing field {key}")
        item_id = item.get("item_id")
        if not isinstance(item_id, str) or not item_id.strip():
            errors.append(f"{loc} item_id must be a non-empty string")
            continue
        received.append(item_id)
        if item_id in seen:
            errors.append(f"duplicate item_id: {item_id} (rows {seen[item_id]} and {i})")
        else:
            seen[item_id] = i

        status = item.get("status")
        if not isinstance(status, str) or status not in STATUSES:
            errors.append(f"{item_id}: status must be ok|failed|blocked, got {status!r}")
        elif require_ok and status != "ok":
            errors.append(f"{item_id}: expected status ok, got {status}")
        confidence = item.get("confidence")
        if "confidence" in item and (not isinstance(confidence, str) or confidence not in CONFIDENCES):
            errors.append(f"{item_id}: confidence must be high|medium|low, got {confidence!r}")
        for field in ("findings", "evidence", "errors"):
            if field in item and not isinstance(item[field], list):
                errors.append(f"{item_id}: {field} must be an array")
        if isinstance(item.get("evidence"), list):
            for j, ev in enumerate(item["evidence"]):
                if not isinstance(ev, dict) or any(
                    not isinstance(ev.get(key), str) or not ev[key].strip()
                    for key in ("source", "claim")
                ):
                    errors.append(f"{item_id}: evidence[{j}] must have non-blank source and claim")
        item_errors = item.get("errors")
        if isinstance(item_errors, list):
            for j, error in enumerate(item_errors):
                if not isinstance(error, str) or not error.strip():
                    errors.append(f"{item_id}: errors[{j}] must be a non-blank string")
            if status == "ok" and item_errors:
                errors.append(f"{item_id}: ok status must have no errors")
            elif status in ("failed", "blocked") and not item_errors:
                errors.append(f"{item_id}: {status} status must include an error")

    expected_set = list(dict.fromkeys(expected))
    received_set = set(received)
    missing = [eid for eid in expected_set if eid not in received_set]
    extra = [rid for rid in received if rid not in set(expected_set)]
    if missing:
        errors.append("missing ids: " + ", ".join(missing))
    if extra:
        errors.append("unexpected ids: " + ", ".join(extra))

    if report:
        print(
            f"expected={len(expected_set)} received={len(received)} "
            f"missing={len(missing)} extra={len(extra)}"
        )
    return errors
