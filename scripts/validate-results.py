#!/usr/bin/env python3
"""Validate worker item JSONL against expected ids (stdlib only)."""

from __future__ import annotations

import json
import sys
from typing import Any


from graph_contract import validate_results as validate


def load_expected(path: str) -> list[str]:
    with open(path, encoding="utf-8") as fh:
        stripped = fh.read().strip()
    if stripped.startswith("[") or stripped.startswith("{"):
        data = json.loads(stripped)
        if isinstance(data, dict) and "ids" in data:
            data = data["ids"]
    else:
        data = [
            line.strip() for line in stripped.splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        ]
    if not isinstance(data, list) or not data or not all(
        isinstance(value, str) and value.strip() and value == value.strip()
        for value in data
    ):
        raise ValueError("expected ids must be a non-empty array of non-blank strings")
    if len(data) != len(set(data)):
        raise ValueError("expected ids contain duplicates")
    return data

def load_results(path: str) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    with open(path, encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, 1):
            text = line.strip()
            if not text:
                continue
            try:
                row = json.loads(text)
            except json.JSONDecodeError as exc:
                raise ValueError(f"{path}:{lineno}: invalid JSON ({exc})") from exc
            if not isinstance(row, dict):
                raise ValueError(f"{path}:{lineno}: each line must be a JSON object")
            items.append(row)
    return items


def main(argv: list[str]) -> int:
    require_ok = argv[1:2] == ["--require-ok"]
    args = argv[2:] if require_ok else argv[1:]
    if len(args) != 2:
        print(
            "usage: validate-results.py [--require-ok] <expected-ids.json|txt> <results.jsonl>",
            file=sys.stderr,
        )
        return 2
    expected_path, results_path = args
    try:
        expected = load_expected(expected_path)
        items = load_results(results_path)
        errors = validate(expected, items, require_ok=require_ok)
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if errors:
        for err in errors:
            print(err, file=sys.stderr)
        print(f"{len(errors)} error(s)", file=sys.stderr)
        return 1
    print(f"ok: {results_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
