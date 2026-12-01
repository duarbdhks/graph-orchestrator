"""Locate shared runs and read their common limits."""

from __future__ import annotations

import json
from pathlib import Path
from uuid import UUID


def default_root() -> Path:
    return Path.home() / ".local" / "state" / "graph-orchestrator"


def open_root(root: Path) -> Path:
    root = root.resolve()
    for name in ("open", "history"):
        (root / "runs" / name).mkdir(parents=True, exist_ok=True, mode=0o700)
    return root


def ref_path(root: Path, run_id: str, group: str) -> Path:
    if str(UUID(run_id)) != run_id:
        raise ValueError("invalid run ID")
    return root / "runs" / group / f"{run_id}.json"


def paths(root: Path, groups=("open", "history"), *, missing_ok=False):
    for group in groups:
        try:
            listed = sorted((root / "runs" / group).iterdir())
        except FileNotFoundError:
            if missing_ok:
                continue
            raise
        yield from (path for path in listed if path.suffix == ".json")


def make_ref(run_root: Path, header: dict) -> dict:
    return {**{key: header[key] for key in ("run_id", "session_id", "project_id")},
            "schema_version": 1, "run_root": str(run_root)}


def read_ref(path: Path) -> dict:
    ref = json.loads(path.read_text(encoding="utf-8"))
    if (
        not isinstance(ref, dict) or ref.get("schema_version") != 1
        or ref.get("run_id") != path.stem or str(UUID(path.stem)) != path.stem
    ):
        raise ValueError(f"invalid registry reference {path.name}")
    for key in ("session_id", "project_id", "run_root"):
        if not isinstance(ref.get(key), str) or not ref[key]:
            raise ValueError(f"invalid registry {key}")
    if not Path(ref["run_root"]).is_absolute():
        raise ValueError("registered run root must be absolute")
    return ref


def match(ref: dict, header: dict, registry: Path) -> None:
    if header.get("registry_root") != str(registry) or any(
        ref[key] != header[key] for key in ("run_id", "session_id", "project_id")
    ):
        raise ValueError(f"registry reference disagrees with ledger {ref['run_id']}")


def limits(root: Path, session_id: str) -> tuple[int, int]:
    path = root / "limits.json"
    try:
        values = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        values = {}
    if not isinstance(values, dict) or not isinstance(values.get("sessions", {}), dict):
        raise ValueError("invalid shared limits")
    sessions = values.get("sessions", {})
    total, per_session = values.get("global", 8), values.get("session", 2)
    if any(type(value) is not int or value < 1 for value in (total, per_session, *sessions.values())):
        raise ValueError("shared limits must be positive integers")
    return total, sessions.get(session_id, per_session)
