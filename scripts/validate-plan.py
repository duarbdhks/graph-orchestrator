#!/usr/bin/env python3
"""Validate a graph-orchestrator machine-readable plan (stdlib only)."""

from __future__ import annotations

import json
import sys
from typing import Any

from graph_contract import has_cycle as has_cycle
from graph_contract import validate_plan as validate


def load_plan(path: str) -> dict[str, Any]:
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise ValueError("plan must be a JSON object")
    return data


def main(argv: list[str]) -> int:
    strict_dependencies = argv[1:2] == ["--strict-dependencies"]
    args = argv[2:] if strict_dependencies else argv[1:]
    if len(args) != 1:
        print("usage: validate-plan.py [--strict-dependencies] <plan.json>", file=sys.stderr)
        return 2
    path = args[0]
    try:
        plan = load_plan(path)
        errors = validate(plan, strict_dependencies=strict_dependencies)
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if errors:
        for err in errors:
            print(err, file=sys.stderr)
        print(f"{len(errors)} error(s) in {path}", file=sys.stderr)
        return 1
    print(f"ok: {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
